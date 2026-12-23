from mongoengine import StringField, DateTimeField, IntField, ListField, BooleanField

from apiserver.database import Database, strict
from apiserver.database.model import AttributedDocument


class TaskEventsToDelete(AttributedDocument):
    """
    Represents a pending async task for collecting event URLs and deleting
    events from ES. Created during task/project/model deletion and processed by
    the async_urls_delete worker.
    """

    meta = {
        "db_alias": Database.backend,
        "strict": strict,
        "indexes": [
            ("company", "status"),
        ],
    }

    id = StringField(primary_key=True)
    entity_ids = ListField(StringField(), required=True)
    model = BooleanField(default=False)
    created = DateTimeField(required=True)
    retry_count = IntField(default=0)
    last_failure_time = DateTimeField()
    last_failure_reason = StringField()
    status = StringField(default="created", choices=["created", "failed"])
