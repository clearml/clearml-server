import random
import re
import string
from functools import partial
from typing import Sequence

from packaging import version

from apiserver.apierrors import errors
from apiserver.apimodels.pipelines import (
    StartPipelineRequest,
    DeleteRunsRequest,
    CheckNewRunRequest,
)
from apiserver.bll.organization import OrgBLL
from apiserver.bll.project import ProjectBLL
from apiserver.bll.project.project_bll import pipelines_project_name, pipeline_tag
from apiserver.bll.project.sub_projects import _get_writable_project_from_name
from apiserver.bll.queue import QueueBLL
from apiserver.bll.task import TaskBLL
from apiserver.bll.task.task_operations import enqueue_task, delete_task
from apiserver.bll.util import run_batch_operation
from apiserver.database.model import EntityVisibility
from apiserver.database.model.project import Project
from apiserver.database.model.task.task import Task, TaskType
from apiserver.service_repo import APICall, endpoint
from apiserver.utilities.dicts import nested_get
from .tasks import _delete_task_events

org_bll = OrgBLL()
project_bll = ProjectBLL()
task_bll = TaskBLL()
queue_bll = QueueBLL()


def _update_task_name(company_id: str, task: Task):
    if not task or not task.project:
        return

    project = Project.objects(id=task.project, company=company_id).only("name").first()
    if not project:
        return

    _, _, name_prefix = project.name.rpartition("/")
    name_mask = re.compile(rf"{re.escape(name_prefix)}( #\d+)?$")
    run_number = Task.objects(
        project=task.project, company=company_id, system_tags__in=["pipeline"], name=name_mask
    ).count()
    new_name = f"{name_prefix} #{run_number}" if run_number > 0 else name_prefix
    task.update(name=new_name)


@endpoint("pipelines.delete_runs")
def delete_runs(call: APICall, company_id: str, request: DeleteRunsRequest):
    existing_runs = set(
        Task.objects(project=request.project, type=TaskType.controller).scalar("id")
    )
    if not existing_runs.difference(request.ids):
        raise errors.bad_request.CannotRemoveAllRuns(project=request.project)

    # make sure that only controller tasks are deleted
    ids = existing_runs.intersection(request.ids)
    if not ids:
        return dict(succeeded=[], failed=[])

    results, failures = run_batch_operation(
        func=partial(
            delete_task,
            company_id=company_id,
            identity=call.identity,
            move_to_trash=False,
            force=True,
            delete_output_models=True,
            status_message="",
            status_reason="Pipeline run deleted",
            include_pipeline_steps=True,
        ),
        ids=list(ids),
    )

    succeeded = []
    tasks = {}
    if results:
        for _id, (deleted, task, cleanup_res) in results:
            if deleted:
                tasks[_id] = cleanup_res
            succeeded.append(
                dict(id=_id, deleted=bool(deleted), **cleanup_res.to_res_dict(False))
            )

        if tasks:
            _delete_task_events(
                company_id=company_id,
                user_id=call.identity.user,
                tasks=tasks,
                delete_external_artifacts=True,
                sync_delete=True,
                entity_deleted=True,
            )

    call.result.data = dict(succeeded=succeeded, failed=failures)


def _validate_controller_task(
    company: str, task: str, only_fields: Sequence[str] = None
) -> Task:
    controller_task = (
        Task.objects(company__in=[company, "", None], id=task, type=TaskType.controller)
        .only(*only_fields)
        .first()
    )
    if not controller_task:
        raise errors.bad_request.InvalidTaskId(
            "Invalid pipeline controller task", task=task
        )

    return controller_task


def _get_target_project_name(company: str, task_name: str, project_name: str, pipeline_name: str = None) -> str:
    """
    Check the following requirements:
    1. If pipeline name is present then it should be a valid project name
    2. The project is writable by the calling user
    3. The project is not a pipeline project
    If all the above requirements met then return the pipeline project name under the passed project
    """
    min_name_length = max(Project.min_name_length, Task.min_name_length)
    if pipeline_name:
        pipeline_name = pipeline_name.strip()
        if len(pipeline_name) < min_name_length or "/" in pipeline_name:
            raise errors.bad_request.ValidationError(
                f"Pipeline name should be at least {min_name_length} characters and cannot contain '/'"
            )
    else:
        pipeline_name = task_name.replace("/", "|").strip()
        missing_chars = min_name_length - len(pipeline_name)
        if missing_chars > 0:
            pipeline_name += ''.join(random.choices(string.ascii_lowercase, k=missing_chars))

    _get_writable_project_from_name(
        company=company,
        name=project_name,
        _only=["id"],
    )
    if f"/{pipelines_project_name}/" in project_name:
        raise errors.bad_request.ProjectAlreadyPipeline(project_name=project_name)

    target_project_name = project_name.rstrip("/")
    if not target_project_name.endswith(pipelines_project_name):
        target_project_name += "/" + pipelines_project_name

    return target_project_name + "/" + pipeline_name


@endpoint("pipelines.check_new_run")
def check_new_run(call: APICall, company: str, request: CheckNewRunRequest):
    controller_task = _validate_controller_task(
        company=company, task=request.task, only_fields=["name"]
    )
    target_project_name = _get_target_project_name(
        company=company,
        task_name=controller_task.name,
        project_name=request.new_project_name,
        pipeline_name=request.new_pipeline_name,
    )
    existing_project = (
        Project.objects(company=company, name=target_project_name)
        .only("id", "name")
        .first()
    )
    call.result.data = {
        "existing_project": (
            {"id": existing_project.id, "name": existing_project.name}
            if existing_project
            else None
        )
    }


@endpoint("pipelines.start_pipeline")
def start_pipeline(call: APICall, company_id: str, request: StartPipelineRequest):
    runtime = {}
    hyperparams_overrides = {}
    if request.new_pipeline_version:
        try:
            version.parse(request.new_pipeline_version)
        except Exception as ex:
            raise errors.bad_request.ValidationError(f"Invalid pipeline version: {str(ex)}")

        runtime["version"] = request.new_pipeline_version
        hyperparams_overrides["properties"] = {
            "version": {
                "section": "properties",
                "name": "version",
                "value": request.new_pipeline_version,
            }
        }

    if request.args:
        hyperparams_overrides["Args"] = {
            str(arg.name): {
                "section": "Args",
                "name": str(arg.name),
                "value": str(arg.value),
            }
            for arg in request.args or []
        }

    controller_task = _validate_controller_task(
        company=company_id, task=request.task, only_fields=["name"]
    )

    target_project_name = None
    new_project_system_tags = None
    if request.new_project_name:
        target_project_name = _get_target_project_name(
            company=company_id,
            task_name=controller_task.name,
            project_name=request.new_project_name,
            pipeline_name=request.new_pipeline_name,
        )
        new_project_system_tags = [EntityVisibility.hidden.value, pipeline_tag]

    task, new_project = task_bll.clone_task(
        company_id=company_id,
        user_id=call.identity.user,
        task_id=request.task,
        runtime=runtime or None,
        hyperparams_overrides=hyperparams_overrides or None,
        new_project_name=target_project_name,
        new_project_system_tags=new_project_system_tags,
    )

    _update_task_name(company_id, task)

    queued, res = enqueue_task(
        task_id=task.id,
        company_id=company_id,
        identity=call.identity,
        queue_id=request.queue,
        status_message="Starting pipeline",
        status_reason="",
    )
    extra = {}
    if request.verify_watched_queue and queued:
        res_queue = nested_get(res, ("fields", "execution.queue"))
        if res_queue:
            extra["queue_watched"] = queue_bll.check_for_workers(company_id, res_queue)

    if new_project:
        extra["new_project"] = new_project

    call.result.data = dict(
        pipeline=task.id,
        enqueued=bool(queued),
        **extra,
    )
