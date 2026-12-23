from datetime import datetime
from itertools import chain
from operator import attrgetter
from typing import Sequence, Set, Tuple, Union, Optional

import attr
from boltons.iterutils import partition, bucketize, first, chunked_iter
from furl import furl
from mongoengine import NotUniqueError
from pymongo.errors import DuplicateKeyError

from apiserver.apierrors import errors
from apiserver.bll.event import EventBLL
from apiserver.bll.event.event_bll import PlotFields, max_entities_per_delete
from apiserver.bll.event.event_common import EventsCutoff
from apiserver.bll.task.utils import deleted_prefix
from apiserver.config_repo import config
from apiserver.database.model.model import Model
from apiserver.database.model.task.task import Task, TaskStatus, ArtifactModes
from apiserver.database.model.task_events_to_delete import TaskEventsToDelete
from apiserver.database.model.url_to_delete import (
    StorageType,
    UrlToDelete,
    FileType,
    DeletionStatus,
)
from apiserver.database.utils import id as db_id
from apiserver.redis_manager import redman

log = config.logger(__file__)
event_bll = EventBLL()

# written by the async_urls_delete service while it runs, see
# mark_async_delete_service_alive
async_delete_heartbeat_key = "async_urls_delete_alive"
_warned_queued_without_service = False
_warned_inline_without_service = False


def async_delete_heartbeat_ttl_sec() -> int:
    ttl = config.get("services.async_urls_delete.heartbeat_ttl_sec", 300)
    return ttl if ttl and ttl > 0 else 300


def mark_async_delete_service_alive():
    """
    Called by the async_urls_delete service as it goes: the key expires
    heartbeat_ttl_sec after the last call, so its absence means that no instance of the
    service has run for that long
    """
    redman.connection("apiserver").set(
        async_delete_heartbeat_key,
        datetime.utcnow().isoformat(),
        ex=async_delete_heartbeat_ttl_sec(),
    )


def async_delete_service_alive() -> bool:
    """
    Whether an instance of the async_urls_delete service has run recently. A redis
    failure reads as no: the callers then fall back to what they did before the
    heartbeat existed
    """
    try:
        return bool(redman.connection("apiserver").exists(async_delete_heartbeat_key))
    except Exception as ex:
        log.warning(f"Failed reading the async_urls_delete heartbeat: {ex}")
        return False


@attr.s(auto_attribs=True)
class TaskUrls:
    model_urls: Sequence[str]
    artifact_urls: Sequence[str]
    event_urls: Sequence[str] = []  # left here is in order not to break the api

    def __add__(self, other: "TaskUrls"):
        if not other:
            return self

        return TaskUrls(
            model_urls=list(set(self.model_urls) | set(other.model_urls)),
            artifact_urls=list(set(self.artifact_urls) | set(other.artifact_urls)),
        )


@attr.s(auto_attribs=True)
class CleanupResult:
    """
    Counts of objects modified in task cleanup operation
    """

    updated_children: int
    updated_models: int
    deleted_models: int
    deleted_model_ids: Set[str]
    urls: TaskUrls = None
    # The pipeline steps deleted along with the task. Their urls and model ids
    # are merged into this result; the ids are needed to delete their events
    deleted_task_ids: Set[str] = attr.Factory(set)

    def to_res_dict(self, return_file_urls: bool) -> dict:
        remove_fields = ["deleted_model_ids", "deleted_task_ids"]
        if not return_file_urls:
            remove_fields.append("urls")

        # noinspection PyTypeChecker
        res = attr.asdict(
            self, filter=lambda attrib, value: attrib.name not in remove_fields
        )
        if not return_file_urls:
            res["urls"] = None

        return res

    def __add__(self, other: "CleanupResult"):
        if not other:
            return self

        return CleanupResult(
            updated_children=self.updated_children + other.updated_children,
            updated_models=self.updated_models + other.updated_models,
            deleted_models=self.deleted_models + other.deleted_models,
            urls=self.urls + other.urls if self.urls else other.urls,
            deleted_model_ids=self.deleted_model_ids | other.deleted_model_ids,
            deleted_task_ids=self.deleted_task_ids | other.deleted_task_ids,
        )

    @staticmethod
    def empty():
        return CleanupResult(
            updated_children=0,
            updated_models=0,
            deleted_models=0,
            deleted_model_ids=set(),
        )


def collect_plot_image_urls(
    company: str,
    task_or_model: Union[str, Sequence[str]],
    cutoff: Optional[EventsCutoff] = None,
) -> Set[str]:
    urls = set()
    task_ids = task_or_model if isinstance(task_or_model, list) else [task_or_model]
    for tasks in chunked_iter(task_ids, 100):
        next_scroll_id = None
        while True:
            events, next_scroll_id = event_bll.get_plot_image_urls(
                company_id=company,
                task_ids=tasks,
                scroll_id=next_scroll_id,
                cutoff=cutoff,
            )
            if not events:
                break
            for event in events:
                event_urls = event.get(PlotFields.source_urls)
                if event_urls:
                    urls.update(set(event_urls))

    return urls


def collect_debug_image_urls(
    company: str,
    task_or_model: Union[str, Sequence[str]],
    cutoff: Optional[EventsCutoff] = None,
) -> Set[str]:
    """
    Return the set of unique image urls
    Uses DebugImagesIterator to make sure that we do not retrieve recycled urls
    """
    urls = set()
    task_ids = task_or_model if isinstance(task_or_model, list) else [task_or_model]
    for tasks in chunked_iter(task_ids, 100):
        after_key = None
        while True:
            res, after_key = event_bll.get_debug_image_urls(
                company_id=company,
                task_ids=tasks,
                after_key=after_key,
                cutoff=cutoff,
            )
            urls.update(res)
            if not after_key:
                break

    return urls


def collect_event_urls(
    company: str, task_ids: Sequence[str], cutoff: Optional[EventsCutoff] = None
) -> Set[str]:
    """
    Return the debug image and plot urls of the events of task_ids that the cutoff
    does not exclude. The urls that the events written after the cutoff still use are
    left out: a task re-run after the cutoff can write its files to the same urls
    """
    urls = collect_debug_image_urls(
        company, task_ids, cutoff
    ) | collect_plot_image_urls(company, task_ids, cutoff)
    limited = [t for t in task_ids if cutoff and t in cutoff.entity_ids]
    if urls and limited:
        newer = attr.evolve(cutoff, after=True)
        urls -= collect_debug_image_urls(
            company, limited, newer
        ) | collect_plot_image_urls(company, limited, newer)

    return urls


def split_by_existence(
    entity_ids: Sequence[str], model: bool = False
) -> Tuple[Set[str], Set[str]]:
    """
    Split the task or model ids into the ones that exist and the ones that do not
    """
    cls = Model if model else Task
    existing = set()
    for ids in chunked_iter(entity_ids, 1000):
        existing.update(cls.objects(id__in=ids).scalar("id"))

    return existing, set(entity_ids) - existing


supported_storage_types = {
    "s3://": StorageType.s3,
    "azure://": StorageType.azure,
    "gs://": StorageType.gs,
}

supported_storage_types.update(
    {
        p: StorageType.fileserver
        for p in config.get(
            "services.async_urls_delete.fileserver.url_prefixes",
            ["https://", "http://"],
        )
    }
)


def schedule_for_delete(
    company: str,
    user: str,
    task_id: str,
    urls: Set[str],
    can_delete_folders: bool,
) -> Set[str]:
    urls_per_storage = bucketize(
        urls,
        key=lambda u: first(
            type_
            for prefix, type_ in supported_storage_types.items()
            if u.startswith(prefix)
        ),
    )
    urls_per_storage.pop(None, None)

    processed_urls = set()
    for storage_type, storage_urls in urls_per_storage.items():
        delete_folders = (storage_type == StorageType.fileserver) and can_delete_folders
        scheduled_to_delete = set()
        for url in storage_urls:
            folder = None
            if delete_folders:
                try:
                    parsed = furl(url)
                    if parsed.path and len(parsed.path.segments) > 1:
                        folder = parsed.remove(
                            args=True, fragment=True, path=parsed.path.segments[-1]
                        ).url.rstrip("/")
                except Exception as ex:
                    log.warning(f"Could not parse url: {url}. {str(ex)}")

            to_delete = folder or url
            if to_delete in scheduled_to_delete:
                processed_urls.add(url)
                continue

            try:
                UrlToDelete(
                    id=db_id(),
                    company=company,
                    user=user,
                    url=to_delete,
                    task=task_id,
                    created=datetime.utcnow(),
                    storage_type=storage_type,
                    type=FileType.folder if folder else FileType.file,
                ).save()
            except (DuplicateKeyError, NotUniqueError):
                existing = UrlToDelete.objects(company=company, url=to_delete).first()
                if existing:
                    existing.update(
                        user=user,
                        task=task_id,
                        created=datetime.utcnow(),
                        retry_count=0,
                        unset__last_failure_time=1,
                        unset__last_failure_reason=1,
                        status=DeletionStatus.created,
                    )
            processed_urls.add(url)
            scheduled_to_delete.add(to_delete)

    return processed_urls


def should_schedule_events_delete(
    entity_ids: Sequence[str], delete_external_artifacts: bool
) -> bool:
    """
    Whether the events deletion of these entities is to be handed to the
    async_urls_delete service instead of being done inline.

    Two reasons to hand it over, and the second one is not about the urls at all: an
    inline deletion of a large batch issues its delete_by_query calls in a single pass,
    each throttled and all of them running at once. Through the service the batch is
    split into records of max_entities_per_delete entities and the in flight ceiling of
    the service applies.

    Never when the service is turned off, whichever reason applies: nothing would come
    back for a record that no worker is going to read.

    The service may also be configured but not running, which the heartbeat it keeps in
    redis tells. A large batch queued only for its size is then deleted inline, as it
    was before: queueing it would trade a burst of load for events that stay in ES for
    as long as the service is down. When the external artifacts are to be deleted the
    deletion is queued all the same: the files of the entities are queued for the same
    service in any case, so nothing is gained by deleting the events inline, and the
    records wait for the service to start. Both cases are logged once per process
    """
    global _warned_queued_without_service, _warned_inline_without_service

    if not config.get("services.async_urls_delete.enabled", True) or not config.get(
        "services.async_urls_delete.events_async", True
    ):
        return False

    if delete_external_artifacts:
        if not _warned_queued_without_service and not async_delete_service_alive():
            _warned_queued_without_service = True
            log.warning(
                "The async_urls_delete service has not run for the last "
                f"{async_delete_heartbeat_ttl_sec()}s: the events and files of the "
                "deleted entities are queued and are removed only once it runs"
            )
        return True

    if len(entity_ids) <= max_entities_per_delete:
        return False

    if async_delete_service_alive():
        return True

    if not _warned_inline_without_service:
        _warned_inline_without_service = True
        log.warning(
            "The async_urls_delete service has not run for the last "
            f"{async_delete_heartbeat_ttl_sec()}s: large events deletions are done "
            "inline, without the pacing of the service, until it runs"
        )
    return False


def schedule_task_events_for_delete(
    company: str,
    user: str,
    entity_ids: Sequence[str],
    model: bool = False,
    collect_urls: bool = True,
):
    """Schedule event collection and deletion to be performed async by
    the async_urls_delete service.

    `collect_urls` says whether the worker is also to collect the event
    urls (the expensive ES scroll) and schedule them for file deletion.
    False when the caller did not ask for the external artifacts to be
    deleted and this is queued only because the batch was too large to
    delete inline: collecting there would delete files that the caller
    asked to keep.

    The entities are split over several records of
    max_entities_per_delete, the same constant that bounds one
    delete_by_query, so that a record is exactly one ES task. That is
    what lets the service hold the number of deletions it runs at once
    to its ceiling: one record for the whole call would instead put
    every chunk of a large purge in flight in a single pass, each one
    throttled but all of them at once.
    """
    if not entity_ids:
        return

    now = datetime.utcnow()
    records = [
        TaskEventsToDelete(
            id=db_id(),
            company=company,
            user=user,
            entity_ids=list(ids),
            model=model,
            created=now,
            collect_urls=collect_urls,
        )
        for ids in chunked_iter(entity_ids, max_entities_per_delete)
    ]
    try:
        TaskEventsToDelete.objects.insert(records, load_bulk=False)
    except Exception:
        # the insert is ordered, so a failure part way through leaves the later slices
        # out - and the entities are already gone from mongo by the time this runs, so
        # those events are left in ES with nothing that will ever come back for them.
        # The error goes to the caller as before, this only makes the loss nameable
        try:
            queued = set(
                TaskEventsToDelete.objects(id__in=[r.id for r in records]).scalar("id")
            )
            lost = list(
                chain.from_iterable(
                    r.entity_ids for r in records if r.id not in queued
                )
            )
            reason = "not queued"
        except Exception as ex:
            # the lookup failed too, so any of them may be missing
            lost = list(entity_ids)
            reason = f"possibly not queued, the check failed: {ex}"
        log.error(
            f"Failed scheduling the events deletion of {len(lost)} entities "
            f"({reason}): {lost[:20]}{' ...' if len(lost) > 20 else ''}"
        )
        # the error of the insert, not of the lookup
        raise


def delete_task_events_and_collect_urls(
    company: str,
    task_ids: Sequence[str],
    wait_for_delete: bool,
    collect_urls: bool,
    model=False,
    *,
    entity_deleted: bool,
) -> Set[str]:
    """Always deletes events from ES (cheap bulk delete-by-query).
    Only scrolls debug-image + plot events to collect their URLs when
    `collect_urls=True` - the scroll is the heavy step, and its only consumer is the
    scheduling of those urls for deletion, so skip it whenever the external artifacts
    are not going to be deleted. The urls are never returned to the api caller.

    Returns the collected URL set, or an empty set when collect_urls
    is False.
    """
    event_urls: Set[str] = set()
    if collect_urls:
        event_urls = collect_event_urls(company, task_ids)

    event_bll.delete_task_events(
        company,
        task_ids,
        model=model,
        wait_for_delete=wait_for_delete,
        entity_deleted=entity_deleted,
    )

    return event_urls


def cleanup_task(
    company: str,
    user: str,
    task: Task,
    force: bool = False,
    update_children=True,
    delete_output_models=True,
) -> CleanupResult:
    """
    Validate task deletion and delete/modify all its output.
    :param task: task object
    :param force: whether to delete task with published outputs
    :return: count of delete and modified items
    """
    published_models, draft_models, in_use_model_ids = verify_task_children_and_ouptuts(
        company, task, force
    )
    artifact_urls = (
        {
            a.uri
            for a in task.execution.artifacts.values()
            if a.mode == ArtifactModes.output and a.uri
        }
        if task.execution and task.execution.artifacts
        else {}
    )
    model_urls = {m.uri for m in draft_models if m.uri and m.id not in in_use_model_ids}

    deleted_task_id = f"{deleted_prefix}{task.id}"
    updated_children = 0
    now = datetime.utcnow()
    if update_children:
        updated_children = Task.objects(parent=task.id).update(
            parent=deleted_task_id,
            last_change=now,
            last_changed_by=user,
        )

    deleted_models = 0
    updated_models = 0
    deleted_model_ids = set()
    for models, allow_delete in ((draft_models, True), (published_models, False)):
        if not models:
            continue
        if delete_output_models and allow_delete:
            model_ids = list({m.id for m in models if m.id not in in_use_model_ids})
            if model_ids:
                deleted_models += Model.objects(id__in=model_ids, company=company).delete()
                deleted_model_ids.update(model_ids)

            if in_use_model_ids:
                Model.objects(id__in=list(in_use_model_ids), company=company).update(
                    unset__task=1,
                    set__last_change=now,
                    set__last_changed_by=user,
                )
            continue

        if update_children:
            updated_models += Model.objects(id__in=[m.id for m in models], company=company).update(
                task=deleted_task_id,
                last_change=now,
                last_changed_by=user,
            )
        else:
            Model.objects(id__in=[m.id for m in models], company=company).update(
                unset__task=1,
                set__last_change=now,
                set__last_changed_by=user,
            )

    return CleanupResult(
        deleted_models=deleted_models,
        updated_children=updated_children,
        updated_models=updated_models,
        urls=TaskUrls(
            artifact_urls=list(artifact_urls),
            model_urls=list(model_urls),
        ),
        deleted_model_ids=deleted_model_ids,
    )


def verify_task_children_and_ouptuts(
    company, task, force: bool
) -> Tuple[Sequence[Model], Sequence[Model], Set[str]]:
    if not force:
        published_children_count = Task.objects(
            parent=task.id, status=TaskStatus.published
        ).count()
        if published_children_count:
            raise errors.bad_request.TaskCannotBeDeleted(
                "has children, use force=True",
                task=task.id,
                children=published_children_count,
            )

    model_fields = ["id", "ready", "uri"]
    published_models, draft_models = partition(
        Model.objects(task=task.id, company=company).only(*model_fields),
        key=attrgetter("ready"),
    )
    if not force and published_models:
        raise errors.bad_request.TaskCannotBeDeleted(
            "has output models, use force=True",
            task=task.id,
            models=len(published_models),
        )

    if task.models and task.models.output:
        model_ids = [m.model for m in task.models.output]
        for output_model in Model.objects(id__in=model_ids, company=company).only(
            *model_fields
        ):
            if output_model.ready:
                if not force:
                    raise errors.bad_request.TaskCannotBeDeleted(
                        "has output model, use force=True",
                        task=task.id,
                        model=output_model.id,
                    )
                published_models.append(output_model)
            else:
                draft_models.append(output_model)

    in_use_model_ids = {}
    if draft_models:
        model_ids = {m.id for m in draft_models}
        dependent_tasks = Task.objects(models__input__model__in=list(model_ids)).only(
            "id", "models"
        )
        in_use_model_ids = model_ids & {
            m.model
            for m in chain.from_iterable(
                t.models.input for t in dependent_tasks if t.models
            )
        }

    return published_models, draft_models, in_use_model_ids
