from typing import Mapping, Sequence, Tuple

from pymongo import IndexModel
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import OperationFailure

from apiserver.config_repo import config
from apiserver.database.distinct_tags import TAGS_PARTIAL_FILTER, TAGS_PARTIAL_INDEX

log = config.logger(__file__)

_IndexKeys = Sequence[Tuple[str, int]]


def _index_name(keys: _IndexKeys) -> str:
    """The name that pymongo (and so MongoEngine) gives an index with these keys"""
    return "_".join(f"{field}_{direction}" for field, direction in keys)


def _index(keys: _IndexKeys, **kwargs) -> IndexModel:
    return IndexModel(keys, **{"name": _index_name(keys), **kwargs})


# AttributedDocument._numeric_locale
_NUMERIC_LOCALE = {"locale": "en_US", "numericOrdering": True}

# The company-wide tags distinct runs against this one (see distinct_tags). The
# full company_1_tags_1 is kept on purpose: it still serves the entity queries
# filtered by tag
_TAGS_PARTIAL = IndexModel(
    [("company", 1), ("tags", 1)],
    name=TAGS_PARTIAL_INDEX,
    partialFilterExpression=TAGS_PARTIAL_FILTER,
)


# The indexes that `meta["indexes"]` of the models declare and the drops below rely
# on. Keys, names and options must match what MongoEngine builds for those
# declarations exactly: mongo refuses an index whose keys and options match an
# existing one under another name, so `ensure_indexes` would fail on it
_INDEXES: Mapping[str, Sequence[IndexModel]] = {
    "task": (
        _index([("company", 1), ("started", 1)]),
        _index([("company", 1), ("status_changed", 1)]),
        _index([("company", 1), ("last_update", -1), ("_id", 1)]),
        _index([("company", 1), ("project", 1), ("last_update", -1), ("_id", 1)]),
        IndexModel(
            [("company", 1), ("project", 1), ("last_update", -1), ("_id", 1)],
            name="company_1_project_1_last_update_-1__id_1_numeric",
            collation=_NUMERIC_LOCALE,
        ),
        # already declared, built here so that the company_1_system_tags_1 drop
        # does not leave the system tags queries of an older db without an index
        _index([("company", 1), ("system_tags", 1), ("type", 1), ("last_update", 1)]),
        _TAGS_PARTIAL,
    ),
    "model": (
        IndexModel(
            [("company", 1), ("project", 1), ("created", -1), ("_id", 1)],
            name="company_1_project_1_created_-1__id_1_numeric",
            collation=_NUMERIC_LOCALE,
        ),
        _index([("company", 1), ("created", -1), ("_id", 1)]),
        _index([("company", 1), ("project", 1), ("created", -1), ("_id", 1)]),
        _index([("company", 1), ("last_update", -1), ("_id", 1)]),
        _index([("company", 1), ("project", 1), ("last_update", -1), ("_id", 1)]),
        _TAGS_PARTIAL,
    ),
    "project": (
        _index([("company", 1), ("featured", 1), ("last_update", -1), ("_id", 1)]),
        _index(
            [
                ("company", 1),
                ("parent", 1),
                ("featured", 1),
                ("last_update", -1),
                ("_id", 1),
            ]
        ),
    ),
    "queue": (_index([("company", 1), ("entries.task", 1)]),),
}

# The indexes that are no longer declared. Each is either unused or covered by an
# index above. MongoEngine never drops an undeclared index
_DROPPED: Mapping[str, Sequence[str]] = {
    "task": (
        # replaced by company_1_started_1
        "started_1",
        # the workloads aggregation reads its tasks through company_1_status_changed_1
        "completed_1",
        # its users all have the company: company_1_status_changed_1
        "status_changed_1",
        "active_duration_1",
        # replaced by company_1_last_update_-1__id_1
        "last_update_1",
        "company_1_last_update_1",
        # a prefix of company_1_system_tags_1_type_1_last_update_1
        "company_1_system_tags_1",
        # declared before company_1_system_tags_1_type_1_last_update_1 and replaced
        # by it, may still linger on older dbs
        "company_1_system_tags_1_last_update_1",
        # dropped by 2_5_0, recreated where an older version ran after it
        "company_1_last_update_1_system_tags_1",
        # the collated (company, project), a prefix of the collated
        # company_1_project_1_last_update_-1__id_1_numeric
        "company_1_project_1",
    ),
    "model": (
        # replaced by company_1_last_update_-1__id_1
        "company_1_last_update_1",
        "last_update_1",
        "parent_1",
    ),
}


def _plain_index_keys(info: dict) -> Tuple[Tuple[str, int], ...]:
    """
    The keys of an existing index, or an empty tuple for an index that a plain
    one with the same keys does not conflict with (collated, partial, or text)
    """
    if info.get("collation") or info.get("partialFilterExpression"):
        return ()
    keys = info["key"]
    if not all(isinstance(direction, (int, float)) for _, direction in keys):
        return ()
    return tuple((field, int(direction)) for field, direction in keys)


def _drop_index(collection: Collection, name: str):
    """
    Tolerates an index that is already gone: a build of a large collection can outlast
    the migration lock, so another apiserver may run this migration at the same time
    """
    try:
        collection.drop_index(name)
    except OperationFailure as ex:
        # IndexNotFound
        if ex.code != 27:
            raise


def _same_index(info: dict, index: IndexModel) -> bool:
    """
    Whether an existing index is the one described. Mongo normalizes the collation
    it stores, so only the fields that the declarations set are compared
    """
    document = index.document
    keys = tuple((field, direction) for field, direction in info["key"])
    if keys != tuple(document["key"].items()):
        return False
    if info.get("partialFilterExpression") != document.get("partialFilterExpression"):
        return False
    collation = info.get("collation")
    expected = document.get("collation")
    if not (collation or expected):
        return True
    return bool(collation and expected) and all(
        collation.get(field) == value for field, value in expected.items()
    )


def _ensure_indexes(collection: Collection, indexes: Sequence[IndexModel]):
    """
    Clear the conflicts that would fail the build, then build all the indexes
    """
    if not indexes:
        return

    existing = collection.index_information()
    names_by_keys = {_plain_index_keys(info): name for name, info in existing.items()}

    for index in indexes:
        name = index.document["name"]
        if name in existing:
            if not _same_index(existing[name], index):
                # the name of a different index, e.g. a plain one built by hand
                # under the name of a collated declaration. MongoEngine would fail
                # on it
                log.info(
                    f"Rebuilding index {name} of {collection.name}: {existing[name]}"
                )
                _drop_index(collection, name)
            continue

        # the same keys under another name, e.g. built by hand.
        # MongoEngine would fail creating its own on top of it
        if not {"partialFilterExpression", "collation"} & index.document.keys():
            keys = tuple(index.document["key"].items())
            if other_name := names_by_keys.get(keys):
                log.info(
                    f"Rebuilding index {other_name} of {collection.name} as {name}: "
                    f"{existing[other_name]}"
                )
                _drop_index(collection, other_name)

    # All of them, including the ones listed already: index_information also lists
    # an index whose build is still in progress (e.g. started by another apiserver
    # after the init lock expired, or by a run that was restarted). createIndexes
    # is a no-op for a ready identical index and waits for an identical build in
    # progress, so the drops that follow never run before the replacements are
    # usable. One call, so that mongo builds the missing ones in a single
    # collection scan
    collection.create_indexes(list(indexes))


def migrate_backend(db: Database):
    """
    Build the indexes that serve the default sorts of the task, model and project
    lists (including the numeric collation ones) and the queue lookup by task, and
    drop the task and model indexes that are no longer declared or used.

    Also build the partial (company, tags) index of task and model that serves
    the company-wide tags distinct.

    get_many appends the id to every ordering so that paging is stable, so only
    an index that ends with the id can return the entities in the requested
    order. Without one, every candidate plan reads and sorts all the matching
    documents before returning the first one, and with large documents the sort
    spills to disk.

    Built here rather than left to MongoEngine: MongoEngine creates a declared
    index in the foreground of the first request that touches the collection,
    and on a large collection that scan is a stall a user pays for.

    The drops run after the builds, so the queries that a dropped index served
    are never left without the index that covers them.

    Safe to re-run, also while a build of a previous run is still in progress:
    every declared index is passed to createIndexes, which skips a ready
    identical index and waits for an identical build in progress, and an index
    that is already gone is not dropped.
    """
    collection_names = set(db.list_collection_names())
    for collection_name in set(_INDEXES) | set(_DROPPED):
        # a collection that was never used gets its indexes from MongoEngine
        # when it is created
        if collection_name not in collection_names:
            continue
        collection = db[collection_name]
        _ensure_indexes(collection, _INDEXES.get(collection_name, ()))

        existing = collection.index_information()
        for name in _DROPPED.get(collection_name, ()):
            if name in existing:
                _drop_index(collection, name)
