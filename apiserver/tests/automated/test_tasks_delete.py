from time import sleep, monotonic
from typing import Set, Tuple

from apiserver.apierrors import errors
from apiserver.es_factory import es_factory
from apiserver.tests.automated import TestService


def _ensure_db_initialized():
    """
    Some tests below query MongoEngine documents directly to verify async
    cleanup state. Tests in this repo normally run in pure-HTTP mode and
    don't initialize MongoEngine connections in their own process. Call
    DatabaseFactory.initialize() once if not already done, so .objects()
    queries on apiserver models work from the test process.
    """
    from mongoengine.connection import get_connection, ConnectionFailure
    from apiserver.database import DatabaseFactory, Database

    try:
        get_connection(Database.backend)
    except (ConnectionFailure, KeyError):
        DatabaseFactory.initialize()


class TestTasksResetDelete(TestService):
    def setUp(self, **kwargs):
        super().setUp(version="2.13")

    def test_delete(self):
        # draft task can be deleted
        task = self.new_task()
        res = self.assert_delete_task(task)
        self.assertIsNone(res.get("urls"))
        # published task can be deleted only with force flag
        task = self.new_task()
        self.publish_task(task)
        with self.api.raises(errors.bad_request.TaskCannotBeDeleted):
            self.assert_delete_task(task)
        self.assert_delete_task(task, force=True)

        # task with published children can only be deleted with force flag
        task = self.new_task()
        child = self.new_task(parent=task)
        self.publish_task(child)
        with self.api.raises(errors.bad_request.TaskCannotBeDeleted):
            self.assert_delete_task(task)
        res = self.assert_delete_task(task, force=True)
        self.assertEqual(res.updated_children, 1)
        # make sure that the child model is valid after the parent deletion
        self.api.tasks.validate(**self.api.tasks.get_by_id(task=child).task)

        # task with published model can only be deleted with force flag
        task = self.new_task()
        model = self.new_model()
        self.api.models.edit(model=model, task=task, ready=True)
        with self.api.raises(errors.bad_request.TaskCannotBeDeleted):
            self.assert_delete_task(task)
        res = self.assert_delete_task(task, force=True)
        self.assertEqual(res.updated_models, 1)

    def test_return_file_urls(self):
        # empty task
        task = self.new_task()
        res = self.assert_delete_task(task, return_file_urls=True)
        self.assertEqual(res.urls.model_urls, [])
        self.assertEqual(res.urls.event_urls, [])
        self.assertEqual(res.urls.artifact_urls, [])

        task = self.new_task()
        (_, published_model_urls), (model, draft_model_urls) = self.create_task_models(
            task
        )
        artifact_urls = self.send_artifacts(task)
        event_urls = self.send_debug_image_events(task)
        event_urls.update(self.send_plot_events(task))
        event_urls.update(self.send_model_events(model))
        res = self.assert_delete_task(task, force=True, return_file_urls=True)
        self.assertEqual(set(res.urls.model_urls), draft_model_urls)
        self.assertFalse(set(res.urls.event_urls))  # event urls are not returned anymore
        self.assertEqual(set(res.urls.artifact_urls), artifact_urls)

    def test_reset(self):
        # draft task can be deleted
        task = self.new_task()
        res = self.api.tasks.reset(task=task)
        self.assertFalse(res.get("urls"))

        # published task can be reset only with force flag
        task = self.new_task()
        self.publish_task(task)
        with self.api.raises(errors.bad_request.InvalidTaskStatus):
            self.api.tasks.reset(task=task)
        self.api.tasks.reset(task=task, force=True)

        # test urls
        (
            task,
            (published_model_urls, draft_model_urls),
            artifact_urls,
            event_urls,
        ) = self.create_task_with_data()
        res = self.api.tasks.reset(task=task, force=True, return_file_urls=True)
        self.assertEqual(set(res.urls.model_urls), draft_model_urls)
        self.assertFalse(res.urls.event_urls)  # event urls are not returned anymore
        self.assertEqual(set(res.urls.artifact_urls), artifact_urls)

    def test_model_delete(self):
        model = self.new_model(uri="test")
        res = self.api.models.delete(model=model)
        self.assertEqual(res.url, "test")

    def test_project_delete(self):
        # without delete_contents flag
        project = self.new_project()
        task = self.new_task(project=project)
        res = self.api.tasks.get_by_id(task=task)
        self.assertEqual(res.task.get("project"), project)

        res = self.api.projects.delete(project=project, force=True)
        self.assertEqual(res.deleted, 1)
        self.assertEqual(res.disassociated_tasks, 1)
        self.assertEqual(res.deleted_tasks, 0)
        res = self.api.tasks.get_by_id(task=task)
        self.assertEqual(res.task.get("project"), None)

        # with delete_contents flag
        project = self.new_project()
        (
            task,
            (published_model_urls, draft_model_urls),
            artifact_urls,
            event_urls,
        ) = self.create_task_with_data(project=project)
        res = self.api.projects.delete(
            project=project, force=True, delete_contents=True
        )
        self.assertEqual(
            set(res.urls.model_urls), published_model_urls | draft_model_urls
        )
        self.assertEqual(res.deleted, 1)
        self.assertEqual(res.disassociated_tasks, 0)
        self.assertEqual(res.deleted_tasks, 1)
        self.assertEqual(res.deleted_models, 2)
        self.assertFalse(set(res.urls.event_urls))  # event urls are not returned anymore
        self.assertEqual(set(res.urls.artifact_urls), artifact_urls)
        with self.api.raises(errors.bad_request.InvalidTaskId):
            self.api.tasks.get_by_id(task=task)

    # ----- async event-collection tests -----

    def test_delete_schedules_async_event_record(self):
        """
        With services.async_urls_delete.events_async=true (default),
        tasks.delete must NOT inline-collect event URLs; it must instead
        create a TaskEventsToDelete record for the worker. Sync hint:
        existing tests already assert event_urls=[] in the response —
        this test verifies that the work moved to the new collection.
        """
        _ensure_db_initialized()
        from apiserver.database.model.task_events_to_delete import TaskEventsToDelete

        task = self.new_task()
        self.send_debug_image_events(task)
        self.send_plot_events(task)

        # Snapshot pending records before
        before = TaskEventsToDelete.objects(entity_ids=task).count()
        self.assertEqual(before, 0)

        # Delete with delete_external_artifacts (the async path requires it)
        res = self.api.tasks.delete(task=task, force=True, return_file_urls=True)
        self.assertTrue(res.deleted)
        self.assertFalse(set(res.urls.event_urls))  # async path: empty in response

        # A TaskEventsToDelete record for this task must now exist
        records = list(TaskEventsToDelete.objects(entity_ids=task))
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.entity_ids, [task])
        self.assertFalse(record.model)              # task, not model
        self.assertEqual(record.status, "created")
        self.assertEqual(record.retry_count, 0)
        # Cleanup
        record.delete()

    def test_worker_consumes_pending_record_and_schedules_urls(self):
        """
        process_task_events_to_delete picks up a pending TaskEventsToDelete
        record, deletes its events from ES, schedules the discovered URLs
        for storage cleanup via UrlToDelete, then removes the record.
        """
        _ensure_db_initialized()
        from apiserver.database.model.task_events_to_delete import TaskEventsToDelete
        from apiserver.database.model.url_to_delete import UrlToDelete
        from apiserver.jobs.async_urls_delete import process_task_events_to_delete

        task = self.new_task()
        # s3 urls are always scheduled. Fileserver urls are scheduled only when they
        # match services.async_urls_delete.fileserver.url_prefixes, empty by default
        url_prefix = f"s3://test-bucket/{task}/"
        debug_urls = self.send_debug_image_events(task, url_prefix=url_prefix)
        plot_urls = self.send_plot_events(task, url_prefix=url_prefix)
        expected_event_urls = debug_urls | plot_urls

        # Trigger the scheduling
        self.api.tasks.delete(task=task, force=True, return_file_urls=True)
        record = TaskEventsToDelete.objects(entity_ids=task).first()
        self.assertIsNotNone(record)

        # Run worker iterations directly until the record is released. It is kept
        # until ES reports the deletion finished, and asked about again once per
        # services.async_urls_delete.es_task_poll_interval_sec. A running service may
        # take the record or others in between, so an iteration may process nothing
        deadline = monotonic() + 90
        while TaskEventsToDelete.objects(entity_ids=task).count():
            self.assertLess(monotonic(), deadline, "record not released in time")
            if not process_task_events_to_delete():
                sleep(1)

        # URLs scheduled for storage deletion
        scheduled = set(UrlToDelete.objects(task=task).scalar("url"))
        self.assertTrue(
            scheduled.issuperset(expected_event_urls),
            f"missing scheduled URLs: {expected_event_urls - scheduled}",
        )
        # Cleanup the UrlToDelete rows we just created
        UrlToDelete.objects(task=task).delete()

    def test_worker_returns_false_when_nothing_to_do(self):
        """process_task_events_to_delete returns False when no pending records."""
        _ensure_db_initialized()
        from apiserver.database.model.task_events_to_delete import TaskEventsToDelete
        from apiserver.jobs.async_urls_delete import process_task_events_to_delete

        # Drain anything left over from prior test runs in this DB
        TaskEventsToDelete.objects(status="created").delete()
        self.assertFalse(process_task_events_to_delete())

    def test_delete_without_external_artifacts_uses_sync_path_and_skips_async_queue(self):
        """
        Regression for the (async=True, delete_external_artifacts=False)
        hole, plus the optimization that followed: when the caller does
        NOT want external artifacts deleted, the request takes the SYNC
        path (no TaskEventsToDelete record is created — the async queue
        is reserved for the "delete external artifacts" workload). Events
        are still deleted from ES inline.
        """
        _ensure_db_initialized()
        from apiserver.database.model.task_events_to_delete import TaskEventsToDelete

        task = self.new_task()
        self.send_debug_image_events(task)
        self.send_plot_events(task)

        before = TaskEventsToDelete.objects(entity_ids=task).count()
        self.assertEqual(before, 0)

        # delete_external_artifacts=False AND return_file_urls=False —
        # sync path, no URL collection, no async queue, events still gone.
        res = self.api.tasks.delete(
            task=task,
            force=True,
            return_file_urls=False,
            delete_external_artifacts=False,
        )
        self.assertTrue(res.deleted)

        # No record was queued — the async path is opt-in via
        # delete_external_artifacts=True.
        self.assertEqual(
            TaskEventsToDelete.objects(entity_ids=task).count(),
            0,
            "async queue should not be touched when delete_external_artifacts=False",
        )

    def test_delete_with_return_file_urls_but_no_external_artifacts_returns_urls(self):
        """
        When return_file_urls=True with delete_external_artifacts=False,
        the sync path runs and DOES collect URLs (so the caller gets
        them back in the response), but does NOT schedule any external
        file deletion.
        """
        _ensure_db_initialized()
        from apiserver.database.model.task_events_to_delete import TaskEventsToDelete
        from apiserver.database.model.url_to_delete import UrlToDelete

        task = self.new_task()
        debug_urls = self.send_debug_image_events(task)
        plot_urls = self.send_plot_events(task)
        expected = debug_urls | plot_urls

        res = self.api.tasks.delete(
            task=task,
            force=True,
            return_file_urls=True,
            delete_external_artifacts=False,
        )
        self.assertTrue(res.deleted)

        # URLs come back in the response.
        returned = set(res.urls.event_urls or [])
        self.assertTrue(
            returned.issuperset(expected),
            f"expected event URLs in response when return_file_urls=True "
            f"and delete_external_artifacts=False; got {returned}",
        )
        # But nothing was scheduled for external deletion.
        self.assertEqual(
            UrlToDelete.objects(task=task).count(),
            0,
            "should not schedule URLs for external deletion when "
            "delete_external_artifacts=False",
        )
        # Sync path — no async record either.
        self.assertEqual(
            TaskEventsToDelete.objects(entity_ids=task).count(), 0
        )

    def test_delete_with_external_artifacts_uses_async_path(self):
        """
        When delete_external_artifacts=True (async_events_collection
        defaults to True), the request creates a TaskEventsToDelete
        record and returns fast. The async record no longer carries a
        per-record flag; the worker always collects + schedules.
        """
        _ensure_db_initialized()
        from apiserver.database.model.task_events_to_delete import TaskEventsToDelete

        task = self.new_task()
        self.send_debug_image_events(task)
        self.send_plot_events(task)

        res = self.api.tasks.delete(
            task=task,
            force=True,
            return_file_urls=True,
            delete_external_artifacts=True,
        )
        self.assertTrue(res.deleted)

        records = list(TaskEventsToDelete.objects(entity_ids=task))
        self.assertEqual(len(records), 1)
        record = records[0]
        # Field has been removed from the model entirely.
        self.assertFalse(hasattr(record, "delete_external_artifacts"))
        record.delete()

    def test_reset_keeps_the_events_of_the_next_run(self):
        """
        A reset that deletes the external artifacts hands the deletion of the task
        events to the async_urls_delete service. The task can run again before the
        service gets to it: the service deletes only the events of the run before the
        reset and leaves the ones of the next run alone
        """
        task = self.new_task()
        url_prefix = f"s3://test-bucket/{task}/"
        self.send_debug_image_events(task, url_prefix=url_prefix)
        self.send_batch(
            [
                self.create_event(task, "training_stats_scalar", i, value=i)
                for i in range(3)
            ]
        )
        old_run = {
            ("training_debug_image", i, f"{url_prefix}url_{i}.txt") for i in range(5)
        } | {("training_stats_scalar", i, "") for i in range(3)}
        self._wait_for_event_keys(
            task,
            lambda keys: keys == old_run,
            timeout_sec=10,
            message="The events of the first run are not searchable",
        )

        # the next run overwrites the debug image of iteration 0 with a new url, so
        # that its key shows the event of the next run, and reports a scalar with the
        # oldest client timestamp: the events are kept by the time the server wrote
        # them
        next_run = {
            ("training_debug_image", 0, f"{url_prefix}next_run_0.txt"),
            ("training_debug_image", 5, f"{url_prefix}next_run_5.txt"),
            ("training_stats_scalar", 10, ""),
        }
        deleted = old_run - next_run

        self.api.tasks.reset(task=task)
        if not (self._event_keys(task) & deleted):
            self.skipTest(
                "The events of the run before the reset were deleted before the next "
                "run could be sent (inline deletion, or events_async disabled)"
            )

        self.send_batch(
            [
                self.create_event(
                    task, "training_debug_image", 0, url=f"{url_prefix}next_run_0.txt"
                ),
                self.create_event(
                    task, "training_debug_image", 5, url=f"{url_prefix}next_run_5.txt"
                ),
                self.create_event(
                    task, "training_stats_scalar", 10, value=1, timestamp=0
                ),
            ]
        )

        keys = self._wait_for_event_keys(
            task,
            lambda keys: not (keys & deleted),
            timeout_sec=self.reset_events_deletion_timeout_sec,
            message=(
                "The events of the run before the reset were not deleted. Needs the "
                "async_urls_delete service running with "
                "services.async_urls_delete.events_async enabled, or a backlog of "
                "queued deletions"
            ),
        )
        self.assertEqual(keys, next_run)

    def test_short_events_deletions_are_not_held_by_the_poll_interval(self):
        """
        Measured: the events of 20 reset tasks are all gone within 60s of the last reset.

        The events go when their deletion starts. The async_urls_delete service runs up
        to max_deletions_in_flight (5) deletions at a time, and a deletion keeps its
        place until the service finds it finished. Asked about only every
        es_task_poll_interval_sec (30s), the places come free once per round, so the
        fourth round of starts cannot begin until about 90s after the first. Asked
        about soon after they start, deletions that take ES a second free their places
        within seconds
        """
        tasks = [self.new_task() for _ in range(20)]
        for task in tasks:
            self.send_batch(
                [
                    self.create_event(task, "training_stats_scalar", i, value=i)
                    for i in range(3)
                ]
            )
        for task in tasks:
            self._wait_for_event_keys(
                task,
                lambda keys: len(keys) == 3,
                timeout_sec=10,
                message=f"The events of task {task} were not indexed",
            )

        self.api.tasks.reset(task=tasks[0])
        if not self._event_keys(tasks[0]):
            self.skipTest(
                "The events were deleted by the reset itself (inline deletion, or "
                "events_async disabled)"
            )
        for task in tasks[1:]:
            self.api.tasks.reset(task=task)
        last_reset = monotonic()

        # the first deletion alone tells whether the service is there to do them at all,
        # and free to take them: a service that is down, or still busy with a backlog
        # queued by someone else, is not what this test is about
        try:
            self._wait_for_event_keys(
                tasks[0],
                lambda keys: not keys,
                timeout_sec=60,
                message="The events of the first reset task were not deleted",
            )
        except self.failureException as ex:
            self.skipTest(
                f"This test needs the async_urls_delete service running with "
                f"services.async_urls_delete.events_async enabled and an empty queue. "
                f"{ex}"
            )

        deadline = last_reset + 60
        for task in tasks[1:]:
            self._wait_for_event_keys(
                task,
                lambda keys: not keys,
                timeout_sec=max(0.0, deadline - monotonic()),
                message=(
                    f"Not all the events of the {len(tasks)} reset tasks were deleted "
                    f"60s after the last reset (a backlog of other queued deletions "
                    f"can also cause this). The events of task {task} were not deleted"
                ),
            )

    def _event_keys(self, task) -> Set[Tuple[str, int, str]]:
        events = self.api.events.get_task_events(task=task, batch_size=1000).events
        return {(ev["type"], ev["iter"], ev.get("url", "")) for ev in events}

    def _wait_for_event_keys(
        self, task, condition, timeout_sec: float, message: str
    ) -> Set[Tuple[str, int, str]]:
        deadline = monotonic() + timeout_sec
        while True:
            keys = self._event_keys(task)
            if condition(keys):
                return keys
            if monotonic() > deadline:
                self.fail(f"{message}. The events found: {sorted(keys)}")
            sleep(1)

    # ----- end async event-collection tests -----

    def create_task_with_data(
        self, **kwargs
    ) -> Tuple[str, Tuple[Set[str], Set[str]], Set[str], Set[str]]:
        task = self.new_task(**kwargs)
        (_, published_model_urls), (model, draft_model_urls) = self.create_task_models(
            task, **kwargs
        )
        artifact_urls = self.send_artifacts(task)
        event_urls = self.send_debug_image_events(task)
        event_urls.update(self.send_plot_events(task))
        event_urls.update(self.send_model_events(model))
        return task, (published_model_urls, draft_model_urls), artifact_urls, event_urls

    def assert_delete_task(self, task_id, force=False, return_file_urls=False):
        tasks = self.api.tasks.get_all_ex(id=[task_id]).tasks
        self.assertEqual(tasks[0].id, task_id)
        res = self.api.tasks.delete(
            task=task_id, force=force, return_file_urls=return_file_urls
        )
        self.assertTrue(res.deleted)
        tasks = self.api.tasks.get_all_ex(id=[task_id]).tasks
        self.assertEqual(tasks, [])
        return res

    def create_task_models(self, task, **kwargs) -> Tuple:
        """
        Update models from task and return only non public models
        """
        ready_uri = "ready"
        not_ready_uri = "not_ready"
        model_ready = self.new_model(uri=ready_uri, **kwargs)
        model_not_ready = self.new_model(uri=not_ready_uri, ready=False, **kwargs)
        self.api.models.edit(model=model_not_ready, task=task)
        self.api.models.edit(model=model_ready, task=task)
        return (model_ready, {ready_uri}), (model_not_ready, {not_ready_uri})

    def send_artifacts(self, task) -> Set[str]:
        """
        Add input and output artifacts and return output artifact names
        """
        artifacts = [
            dict(key="a", type="str", uri="test1", mode="input"),
            dict(key="b", type="int", uri="test2"),
        ]
        # test create/get and get_all
        self.api.tasks.add_or_update_artifacts(task=task, artifacts=artifacts)
        return {"test2"}

    def send_model_events(self, model) -> Set[str]:
        url1 = "http://link1"
        url2 = "http://link2"
        events = [
            self.create_event(
                model, "training_debug_image", 0, url=url1, model_event=True
            ),
            self.create_event(
                model, "plot", 0, plot_str=f'{{"source": "{url2}"}}', model_event=True
            ),
        ]
        self.send_batch(events)
        return {url1, url2}

    def send_debug_image_events(self, task, url_prefix: str = "") -> Set[str]:
        url_pattern = url_prefix + "url_{num}.txt"
        events = [
            self.create_event(
                task,
                "training_debug_image",
                iteration,
                url=url_pattern.format(num=iteration),
            )
            for iteration in range(5)
        ]
        self.send_batch(events)
        return set(ev["url"] for ev in events)

    def send_plot_events(
        self, task, url_prefix: str = "https://files.example.com/"
    ) -> Set[str]:
        image_urls = [
            url_prefix + "examples/XGBoost%20simple%20example.35abd481a6ea4a6a976c217e80191dcd/metrics/Feature%20importance/plot%20image/Feature%20importance_plot%20image_00000000.png",
            url_prefix + "examples/XGBoost%20simple%20example.35abd481a6ea4a6a976c217e80191dcd/metrics/untitled%2000/plot%20image/untitled%2000_plot%20image_00000000.jpeg",
        ]
        plots = [
            '{"data": [], "layout": {"xaxis": {"visible": false, "range": [0, 640]}, "yaxis": {"visible": false, "range": [0, 514], "scaleanchor": "x"}, "margin": {"l": 0, "r": 0, "t": 64, "b": 0}, "images": [{"sizex": 640, "sizey": 514, "xref": "x", "yref": "y", "opacity": 1.0, "x": 0, "y": 514, "sizing": "contain", "layer": "below", "source": "' + image_urls[0] + '"}], "showlegend": false, "title": "Feature importance/plot image", "name": null}}',
            '{"data": [], "layout": {"xaxis": {"visible": false, "range": [0, 640]}, "yaxis": {"visible": false, "range": [0, 200], "scaleanchor": "x"}, "margin": {"l": 0, "r": 0, "t": 64, "b": 0}, "images": [{"sizex": 640, "sizey": 200, "xref": "x", "yref": "y", "opacity": 1.0, "x": 0, "y": 200, "sizing": "contain", "layer": "below", "source": "' + image_urls[1] + '"}], "showlegend": false, "title": "untitled 00/plot image", "name": null}}',
            '{"data": [{"y": ["lying", "sitting", "standing", "people", "backgroun"], "x": ["lying", "sitting", "standing", "people", "backgroun"], "z": [[758, 163, 0, 0, 23], [63, 858, 3, 0, 0], [0, 50, 188, 21, 35], [0, 22, 8, 40, 4], [12, 91, 26, 29, 368]], "type": "heatmap"}], "layout": {"title": "Confusion Matrix for iter 100", "xaxis": {"title": "Predicted value"}, "yaxis": {"title": "Real value"}}}',
        ]
        events = [
            self.create_event(task, "plot", iteration, plot_str=plot_str)
            for iteration, plot_str in enumerate(plots)
        ]
        self.send_batch(events)
        return set(image_urls)

    def create_event(self, task, type_, iteration, **kwargs) -> dict:
        return {
            "worker": "test",
            "type": type_,
            "task": task,
            "iter": iteration,
            "timestamp": es_factory.get_timestamp_millis(),
            "metric": "Metric1",
            "variant": "Variant1",
            **kwargs,
        }

    def send_batch(self, events):
        _, data = self.api.send_batch("events.add_batch", events)
        return data

    name = "test task delete"
    delete_params = dict(can_fail=True, force=True)
    # the async_urls_delete service sleeps up to 10s when idle, runs at most
    # max_deletions_in_flight deletions at once and polls a deletion first after 1s and
    # then at a growing interval. Deletions queued earlier in the run may be ahead of the
    # reset's one, and a failed one is retried only after 60s
    reset_events_deletion_timeout_sec = 180

    def new_task(self, **kwargs):
        self.update_missing(
            kwargs, name=self.name, type="testing"
        )
        return self.create_temp("tasks", delete_params=self.delete_params, **kwargs,)

    def new_model(self, **kwargs):
        self.update_missing(kwargs, name=self.name, uri="file:///a/b", labels={})
        return self.create_temp("models", delete_params=self.delete_params, **kwargs,)

    def new_project(self, **kwargs):
        self.update_missing(kwargs, name=self.name, description="")
        return self.create_temp("projects", delete_params=self.delete_params, **kwargs)

    def publish_task(self, task_id):
        self.api.tasks.started(task=task_id)
        self.api.tasks.stopped(task=task_id)
        self.api.tasks.publish(task=task_id)
