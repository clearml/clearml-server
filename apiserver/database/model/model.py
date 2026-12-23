from mongoengine import (
    StringField,
    DateTimeField,
    BooleanField,
    EmbeddedDocumentField,
    IntField,
    ListField,
)

from apiserver.database import Database, strict
from apiserver.database.fields import (
    StrippedStringField,
    SafeDictField,
    SafeSortedListField,
    SafeMapField,
)
from apiserver.database.model import AttributedDocument
from apiserver.database.model.base import GetMixin
from apiserver.database.model.metadata import MetadataItem
from apiserver.database.model.model_labels import ModelLabels
from apiserver.database.model.project import Project
from apiserver.database.model.task.metrics import MetricEvent
from apiserver.database.model.task.task import Task


class Model(AttributedDocument):
    _field_collation_overrides = {
        "metadata.": AttributedDocument._numeric_locale,
        "last_metrics.": AttributedDocument._numeric_locale,
    }

    meta = {
        "db_alias": Database.backend,
        "strict": strict,
        "indexes": [
            "project",
            "task",
            # metadata and last_metrics sorts and filters run with the numeric
            # collation, which only a collated index can serve. This one bounds them
            # by the company and project, and gives the default sort of the model
            # lists. Named, since the plain index has the same keys
            {
                "name": "company_1_project_1_created_-1__id_1_numeric",
                "fields": ["company", "project", "-created", "id"],
                "collation": AttributedDocument._numeric_locale,
            },
            # The default sorts of the model lists. get_many appends the id to
            # any ordering, so only an index that ends with the id can return
            # the models in that order without sorting all the matching ones
            ("company", "-created", "id"),
            ("company", "project", "-created", "id"),
            ("company", "-last_update", "id"),
            ("company", "project", "-last_update", "id"),
            ("company", "name"),
            ("company", "uri"),
            # distinct queries support
            ("company", "tags"),
            ("company", "system_tags"),
            ("company", "project", "tags"),
            ("company", "project", "system_tags"),
            ("company", "user"),
            ("company", "project", "user"),
            ("company", "framework"),
            ("company", "project", "framework"),
            {
                "name": "%s.model.main_text_index" % Database.backend,
                "fields": ["$name", "$id", "$comment", "$parent", "$task", "$project"],
                "default_language": "english",
                "weights": {
                    "name": 10,
                    "id": 10,
                    "comment": 10,
                    "parent": 5,
                    "task": 3,
                    "project": 3,
                },
            },
        ],
    }
    get_all_query_options = GetMixin.QueryParameterOptions(
        pattern_fields=("name", "comment"),
        fields=("ready",),
        list_fields=(
            "tags",
            "system_tags",
            "framework",
            "uri",
            "id",
            "user",
            "project",
            "task",
            "parent",
            "metadata.*",
        ),
        range_fields=("created", "last_metrics.*", "last_iteration"),
        datetime_fields=("last_update", "last_change"),
    )

    id = StringField(primary_key=True)
    name = StrippedStringField(user_set_allowed=True, min_length=3)
    parent = StringField(reference_field="Model", required=False)
    project = StringField(reference_field=Project, user_set_allowed=True)
    created = DateTimeField(required=True, user_set_allowed=True)
    task = StringField(reference_field=Task)
    comment = StringField(user_set_allowed=True)
    tags = SafeSortedListField(StringField(required=True), user_set_allowed=True)
    system_tags = SafeSortedListField(StringField(required=True), user_set_allowed=True)
    uri = StrippedStringField(default="", user_set_allowed=True)
    framework = StringField()
    design = SafeDictField()
    labels = ModelLabels()
    ready = BooleanField(required=True)
    last_update = DateTimeField()
    last_change = DateTimeField()
    last_changed_by = StringField()
    ui_cache = SafeDictField(
        default=dict, user_set_allowed=True, exclude_by_default=True
    )
    company_origin = StringField(exclude_by_default=True)
    metadata = SafeMapField(
        field=EmbeddedDocumentField(MetadataItem), user_set_allowed=True
    )
    last_iteration = IntField(default=0)
    last_metrics = SafeMapField(field=SafeMapField(EmbeddedDocumentField(MetricEvent)))
    unique_metrics = ListField(StringField(required=True), exclude_by_default=True)

    def get_index_company(self) -> str:
        return self.company or self.company_origin or ""
