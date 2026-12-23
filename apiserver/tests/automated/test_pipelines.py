from typing import Sequence, Tuple
from uuid import uuid4

from apiserver.apierrors import errors
from apiserver.tests.automated import TestService


class TestPipelines(TestService):
    task_hyperparams = {
        "properties": {
            "version": {
                "section": "properties",
                "name": "version",
                "type": "str",
                "value": "3.2",
            }
        }
    }

    def test_controller_operations(self):
        task_name = "pipelines test"
        project, task = self._temp_project_and_task(name=task_name)
        steps = self._create_steps(project=project, controller=task)
        ids = [task, *steps]
        res = self.api.tasks.get_all_ex(id=ids, search_hidden=True)
        self.assertEqual(len(res.tasks), len(ids))

        # stop
        partial_ids = [task, steps[0]]
        self.api.tasks.enqueue_many(ids=partial_ids)
        res = self.api.tasks.get_all_ex(id=partial_ids, search_hidden=True)
        self.assertTrue(t.stats == "in_progress" for t in res.tasks)
        self.api.tasks.stop(task=task, include_pipeline_steps=True)
        res = self.api.tasks.get_all_ex(id=ids, search_hidden=True)
        self.assertTrue(t.stats == "created" for t in res.tasks)

        # archive/unarchive
        self.api.tasks.archive(tasks=[task], include_pipeline_steps=True)
        res = self.api.tasks.get_all_ex(
            id=ids, search_hidden=True, system_tags=["-archived"]
        )
        self.assertEqual(len(res.tasks), 0)
        self.api.tasks.unarchive_many(ids=[task], include_pipeline_steps=True)
        res = self.api.tasks.get_all_ex(
            id=ids, search_hidden=True, system_tags=["-archived"]
        )
        self.assertEqual(len(res.tasks), len(ids))

        # delete, the steps with their events
        self._send_events(ids)
        self.api.tasks.delete(task=task, force=True, include_pipeline_steps=True)
        res = self.api.tasks.get_all_ex(id=ids, search_hidden=True)
        self.assertEqual(len(res.tasks), 0)

        # delete_many
        task = self.api.tasks.create(
            name=task_name, type="controller", project=project, system_tags=["pipeline"]
        ).id
        steps = self._create_steps(project=project, controller=task)
        ids = [task, *steps]
        self._send_events(ids)
        res = self.api.tasks.delete_many(
            ids=[task],
            force=True,
            include_pipeline_steps=True,
            delete_external_artifacts=False,
        )
        self.assertEqual([r.id for r in res.succeeded], [task])
        res = self.api.tasks.get_all_ex(id=ids, search_hidden=True)
        self.assertEqual(len(res.tasks), 0)

    def test_delete_runs(self):
        queue = self.api.queues.get_default().id
        task_name = "pipelines test"
        project, task = self._temp_project_and_task(name=task_name)
        args = [{"name": "hello", "value": "test"}]
        pipeline_tasks = [
            self.api.pipelines.start_pipeline(
                task=task, queue=queue, args=args
            ).pipeline
            for _ in range(2)
        ]
        tasks = self.api.tasks.get_all_ex(project=project).tasks
        self.assertEqual({task, *pipeline_tasks}, {t.id for t in tasks})
        steps = [
            step
            for run in pipeline_tasks
            for step in self._create_steps(project=project, controller=run)
        ]
        self._send_events([*pipeline_tasks, *steps])

        # cannot delete all runs
        with self.api.raises(errors.bad_request.CannotRemoveAllRuns):
            self.api.pipelines.delete_runs(project=project, ids=[task, *pipeline_tasks])

        # successful deletion
        res = self.api.pipelines.delete_runs(project=project, ids=pipeline_tasks)
        self.assertEqual({r.id for r in res.succeeded}, set(pipeline_tasks))
        tasks = self.api.tasks.get_all_ex(project=project).tasks
        self.assertEqual([task], [t.id for t in tasks])
        # the runs' steps are deleted with them
        res = self.api.tasks.get_all_ex(id=steps, search_hidden=True)
        self.assertEqual(len(res.tasks), 0)

    def test_start_in_project(self):
        queue = self.api.queues.get_default().id
        task_name = "pipelines test"
        project, task = self._temp_project_and_task(name=task_name)
        # make sure that ./pipelines is added to the project name if missing
        new_project_name = f"pipelines test: {uuid4().hex}"
        res = self.api.pipelines.check_new_run(
            task=task, new_project_name=new_project_name
        )
        self.assertIsNone(res.existing_project)
        res = self.api.pipelines.start_pipeline(
            task=task, queue=queue, new_project_name=new_project_name
        )
        expected_project_name = new_project_name + "/.pipelines/" + task_name
        self.assertEqual(expected_project_name, res.new_project.name)
        project = self.api.projects.get_by_id(project=res.new_project.id).project
        self.assertEqual(expected_project_name, project.name)
        self.assertEqual(set(project.system_tags), {"hidden", "pipeline"})

        # no need to create a new project
        res = self.api.pipelines.check_new_run(
            task=task, new_project_name=new_project_name
        )
        self.assertEqual(expected_project_name, res.existing_project.name)
        new_pipeline_version = "1.5.3"
        new_pipeline_name = "new name"
        expected_project_name = new_project_name + "/.pipelines/" + new_pipeline_name
        # cannot use name with "/"
        with self.api.raises(errors.bad_request.ValidationError):
            self.api.pipelines.start_pipeline(
                task=task,
                queue=queue,
                new_project_name=new_project_name,
                new_pipeline_name=new_pipeline_name + "/",
                new_pipeline_version=new_pipeline_version,
            )
        res = self.api.pipelines.start_pipeline(
            task=task,
            queue=queue,
            new_project_name=new_project_name,
            new_pipeline_name=new_pipeline_name,
            new_pipeline_version=new_pipeline_version,
        )
        self.assertEqual(expected_project_name, res.new_project.name)
        pipeline_id = res.pipeline
        pipeline_task = self.api.tasks.get_by_id(task=pipeline_id).task
        self.assertEqual(pipeline_task.name, new_pipeline_name)
        self.assertEqual(pipeline_task.runtime.version, new_pipeline_version)
        self.assertEqual(
            pipeline_task.hyperparams.properties.version.value, new_pipeline_version
        )

        # cannot create a pipeline under another pipeline
        with self.api.raises(errors.bad_request.ProjectAlreadyPipeline):
            self.api.pipelines.start_pipeline(
                task=task, queue=queue, new_project_name=expected_project_name
            )

    def test_start_pipeline(self):
        queue = self.api.queues.get_default().id
        task_name = "pipelines test"
        project, task = self._temp_project_and_task(name=task_name)
        args = [{"name": "hello", "value": "test"}]

        res = self.api.pipelines.start_pipeline(task=task, queue=queue, args=args)
        pipeline_task = res.pipeline
        self.assertTrue(res.enqueued)
        pipeline = self.api.tasks.get_all_ex(id=[pipeline_task]).tasks[0]
        self.assertTrue(pipeline.name.startswith(task_name))
        self.assertEqual(pipeline.status, "queued")
        self.assertEqual(pipeline.project.id, project)
        self.assertEqual(
            pipeline.hyperparams,
            {
                "Args": {
                    a["name"]: {
                        "section": "Args",
                        "name": a["name"],
                        "value": a["value"],
                    }
                    for a in args
                },
                **self.task_hyperparams,
            },
        )

        # watched queue
        queue = self._temp_queue("test pipelines")
        project, task = self._temp_project_and_task(name="pipelines test1")
        res = self.api.pipelines.start_pipeline(
            task=task, queue=queue, verify_watched_queue=True
        )
        self.assertEqual(res.queue_watched, False)

        self.api.workers.register(worker="test pipelines", queues=[queue])
        project, task = self._temp_project_and_task(name="pipelines test2")
        res = self.api.pipelines.start_pipeline(
            task=task, queue=queue, verify_watched_queue=True
        )
        self.assertEqual(res.queue_watched, True)

    def _create_steps(self, project: str, controller: str) -> Sequence[str]:
        return [
            self.api.tasks.create(
                name=f"Pipeline step {i}",
                project=project,
                type="training",
                system_tags=["pipeline"],
                parent=controller,
            ).id
            for i in range(2)
        ]

    def _send_events(self, tasks: Sequence[str]):
        """
        A scalar and a log line per task, so that deleting the tasks goes
        through deleting their events. Once a task is deleted its events cannot
        be read through the api any more, so the test can only make sure that
        they exist before it
        """
        events = []
        for task in tasks:
            common = dict(worker="test", task=task, iter=1)
            events.append(
                dict(
                    type="training_stats_scalar",
                    metric="loss",
                    variant="train",
                    value=1.0,
                    **common,
                )
            )
            events.append(dict(type="log", msg="hello", level="info", **common))
        self.api.send_batch("events.add_batch", events)

        for task in tasks:
            res = self.api.events.get_task_log(task=task)
            self.assertEqual(len(res.events), 1)

    def _temp_project_and_task(self, name) -> Tuple[str, str]:
        project = self.create_temp(
            "projects",
            name=name,
            description="test",
            delete_params=dict(force=True, delete_contents=True),
        )

        return (
            project,
            self.create_temp(
                "tasks",
                name=name,
                type="controller",
                project=project,
                system_tags=["pipeline"],
                hyperparams=self.task_hyperparams,
            ),
        )

    def _temp_queue(self, queue_name, **kwargs):
        return self.create_temp("queues", name=queue_name, **kwargs)
