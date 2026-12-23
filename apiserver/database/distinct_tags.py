from typing import Sequence, Type

from mongoengine import Document, Q
from pymongo.errors import OperationFailure

from apiserver.config_repo import config

log = config.logger(__file__)

# Partial index backing the 'tags' distinct queries. It holds only the documents
# that carry at least one tag, which on large collections is typically a small
# fraction of the total.
#
# Declared in the meta["indexes"] of every collection queried through
# distinct_tags() below. The name here and the name there must stay in sync:
# hinting an index that does not exist makes the call fail, and hinting the wrong
# one fails silently by returning an incomplete result.
TAGS_PARTIAL_INDEX = "company_1_tags_partial"

_TAGS_FIELD = "tags"

# The partialFilterExpression of TAGS_PARTIAL_INDEX, and the predicate the query
# has to carry for that index to be eligible at all. Declared here so that the
# index definition and the query use one expression and cannot drift apart.
TAGS_PARTIAL_FILTER = {f"{_TAGS_FIELD}.0": {"$exists": True}}

# IDLUnknownField: the distinct command has a 'hint' field only from MongoDB 7.1
# (8.0 is the first LTS with it). Older servers reject the hinted call with
# "BSON field 'distinct.hint' is an unknown field."
_UNKNOWN_FIELD_CODE = 40415
_HINT_FIELD_PATH = "'distinct.hint'"

# Set once the server rejected the hint. The server version does not change
# under a running process, so the later calls go unhinted straight away
_hint_unsupported = False


def _is_hint_unsupported(ex: OperationFailure) -> bool:
    return ex.code == _UNKNOWN_FIELD_CODE and _HINT_FIELD_PATH in str(ex)


def distinct_tags(
    db_cls: Type[Document], field: str, query: Q, use_partial_index: bool
) -> Sequence[str]:
    """
    Distinct values of 'field' over the documents matching 'query'.

    For the 'tags' field of a company-wide query the filter is narrowed to the
    documents that have tags and the call is pinned to TAGS_PARTIAL_INDEX.
    Both parts are required: without the hint the planner picks an arbitrary
    company-prefixed index and fetches the whole collection, applying the
    predicate after the fetch instead of as an index bound.

    The predicate does not change the result: a document with no tags
    contributes no values to a distinct on 'tags'.

    'use_partial_index' must be False for project-scoped queries. Those are
    already served by the ("company", "project", "tags") index with all bounds
    tight, and pinning the company-wide index would push 'project' into a
    residual filter.

    MongoDB older than 7.1 rejects a hint on distinct. There the call runs with
    the same filter and no hint, for this and all the later calls, and the
    planner may still choose the partial index.
    """
    global _hint_unsupported

    if field != _TAGS_FIELD or not use_partial_index:
        return db_cls.objects(query).distinct(field)

    filter_ = query.to_query(db_cls)
    filter_.update(TAGS_PARTIAL_FILTER)
    collection = db_cls._get_collection()

    # Collection.distinct, not QuerySet.distinct: QuerySet.hint() never reaches
    # distinct(), because pymongo's Cursor.distinct builds its command from the
    # query, maxTimeMS, comment and collation only and ignores the cursor hint.
    # The hint would be dropped with no error and the plan left unchanged.
    if not _hint_unsupported:
        try:
            return collection.distinct(
                _TAGS_FIELD, filter=filter_, hint=TAGS_PARTIAL_INDEX
            )
        except OperationFailure as ex:
            if not _is_hint_unsupported(ex):
                raise
            _hint_unsupported = True
            log.warning(
                "MongoDB does not support a hint on distinct (needs 7.1 or "
                "later), the company-wide tags queries run unhinted: "
                f"{ex}"
            )

    return collection.distinct(_TAGS_FIELD, filter=filter_)
