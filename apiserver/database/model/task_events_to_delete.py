from enum import StrEnum

from mongoengine import (
    StringField,
    DateTimeField,
    IntField,
    ListField,
    BooleanField,
    EnumField,
)

from apiserver.database import Database, strict
from apiserver.database.model import AttributedDocument


class TaskEventsDeleteStatus(StrEnum):
    created = "created"
    processing = "processing"
    failed = "failed"


class TaskEventsToDelete(AttributedDocument):
    """
    Represents a pending async task for collecting event URLs and deleting
    events from ES. Created during task/project/model deletion and task reset and
    processed by the async_urls_delete worker. For the entities that still exist
    when it is processed (reset tasks) only the events written up to `created` are
    deleted. The record is kept until ES reports the deletion finished.
    """

    meta = {
        "db_alias": Database.backend,
        "strict": strict,
        "indexes": [
            ("company", "status"),
            # the worker selects on status and retry_count and orders by retry_count
            # and then by created, so without this the ordering is an in memory sort
            # over every pending record. Also serves what a (status, retry_count)
            # index would, as on UrlToDelete
            ("status", "retry_count", "created"),
            # the in flight ceiling counts the records that hold an ES task before every
            # drain. Sparse, so it holds only the records with an ES task - the running
            # ones and the failed ones, which keep theirs - rather than the whole backlog
            {"fields": ["es_task_started"], "sparse": True},
        ],
    }

    id = StringField(primary_key=True)
    entity_ids = ListField(StringField(), required=True)
    model = BooleanField(default=False)
    created = DateTimeField(required=True)
    retry_count = IntField(default=0)
    # when the record was claimed. A claim that outlives processing_timeout_sec is taken
    # to belong to a worker that died and is given back
    processing_since = DateTimeField()
    # whether the event urls are to be collected and scheduled for file deletion. False
    # for a record queued only because the batch was too large to delete inline, where
    # the caller did not ask for the external artifacts to be deleted. Defaults to true:
    # a record written by the previous version has no such field and always meant yes
    collect_urls = BooleanField(default=True)
    # the urls of the events were collected and scheduled for deletion. Set before the
    # events are deleted, so that a record picked up again does not repeat the two
    # unbounded scrolls, and cannot lose the urls to an index whose events are gone
    urls_scheduled = BooleanField(default=False)
    # the ES tasks doing the deletion, kept so that a record picked up again polls them
    # instead of starting the deletion a second time over the same events
    es_task_ids = ListField(StringField())
    es_task_started = DateTimeField()
    # the poll schedule: the record is asked about again once this is older than
    # es_task_poll_interval_sec. Not necessarily the time of the last poll: it is set
    # back from that when the next poll is to come sooner, as it does early in a
    # deletion
    es_task_checked = DateTimeField()
    # how far the ES tasks of this record had got at the last poll, and when that last
    # advanced. The watch gives up on a deletion that stopped making progress rather than
    # on one that is merely taking long: at the configured rate a deletion of tens of
    # millions of events is legitimately hours of work
    es_task_progress = IntField()
    es_task_progressed = DateTimeField()
    # how many events the deletion matched when it was counted before being started.
    # A deletion of fewer than small_deletion_max_events runs outside the in flight
    # ceiling. Kept on a large record given back at the ceiling, so that it is left out
    # of the selection until a place is free instead of being counted again
    es_task_events = IntField()
    # es_task_ids do not cover all the events of the record: the start failed after ES
    # accepted some of the chunks, or ES lost track of some of the tasks. Once the ones
    # it holds are finished the deletion is started over instead of the record released
    es_task_incomplete = BooleanField(default=False)
    last_failure_time = DateTimeField()
    last_failure_reason = StringField()
    status = EnumField(TaskEventsDeleteStatus, default=TaskEventsDeleteStatus.created)
