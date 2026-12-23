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
    deleted.
    """

    meta = {
        "db_alias": Database.backend,
        "strict": strict,
        "indexes": [
            ("company", "status"),
            # the worker selects on status and retry_count and orders by retry_count,
            # so without this the ordering is an in memory sort over every pending
            # record. Same shape as the equivalent index on UrlToDelete
            ("status", "retry_count"),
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
    last_failure_time = DateTimeField()
    last_failure_reason = StringField()
    status = EnumField(TaskEventsDeleteStatus, default=TaskEventsDeleteStatus.created)
