import base64
import zlib
from datetime import datetime
from enum import Enum
from typing import Union, Sequence, Mapping, Tuple, Optional, FrozenSet

import attr
from boltons.typeutils import classproperty
from elasticsearch import Elasticsearch

from apiserver.config_repo import config
from apiserver.database.errors import translate_errors_context
from apiserver.database.model.task.task import Task
from apiserver.es_factory import by_query_client, es_factory
from apiserver.utilities.dicts import nested_get


class EventType(Enum):
    metrics_scalar = "training_stats_scalar"
    metrics_vector = "training_stats_vector"
    metrics_image = "training_debug_image"
    metrics_plot = "plot"
    task_log = "log"
    all = "*"


SINGLE_SCALAR_ITERATION = -(2 ** 31)
MetricVariants = Mapping[str, Sequence[str]]
TaskCompanies = Mapping[str, Sequence[Task]]


class EventSettings:
    _max_es_allowed_aggregation_buckets = 10000

    @classproperty
    def max_workers(self):
        return config.get("services.events.events_retrieval.max_metrics_concurrency", 4)

    @classproperty
    def state_expiration_sec(self):
        return config.get(
            "services.events.events_retrieval.state_expiration_sec", 3600
        )

    @classproperty
    def max_es_buckets(self):
        percentage = (
            min(
                100,
                config.get(
                    "services.events.events_retrieval.dynamic_metrics_count_threshold",
                    80,
                ),
            )
            / 100
        )
        return int(self._max_es_allowed_aggregation_buckets * percentage)


def get_index_name(company_id: Union[str, Sequence[str]], event_type: str):
    event_type = event_type.lower().replace(" ", "_")
    if isinstance(company_id, str):
        company_id = [company_id]

    return ",".join(f"events-{event_type}-{(c_id or '').lower()}" for c_id in company_id)


def check_empty_data(es: Elasticsearch, company_id: str, event_type: EventType) -> bool:
    es_index = get_index_name(company_id, event_type.value)
    if not es.indices.exists(index=es_index):
        return True
    return False


def search_company_events(
    es: Elasticsearch,
    company_id: Union[str, Sequence[str]],
    event_type: EventType,
    body: dict,
    **kwargs,
) -> dict:
    es_index = get_index_name(company_id, event_type.value)
    return es.search(index=es_index, body=body, **kwargs)


def get_events_delete_scroll_keep_alive() -> Optional[str]:
    """
    How long elastic holds the scroll of an events deletion between two batches. Read
    per call so that it can be changed without a restart. 0 or less leaves the elastic
    default of 5m
    """
    seconds = config.get("services.events.delete_scroll_keep_alive_sec", 1800)
    return f"{seconds}s" if seconds and seconds > 0 else None


def delete_company_events(
    es: Elasticsearch, company_id: str, event_type: EventType, body: dict, **kwargs
) -> dict:
    es_index = get_index_name(company_id, event_type.value)
    es = by_query_client(
        es, opaque_id=f"delete_company_events:{company_id}:{event_type.value}"
    )
    # a throttled deletion can outlast the default 5m scroll, which ends it part way
    # through with a search context error and leaves the rest of the events behind
    if keep_alive := get_events_delete_scroll_keep_alive():
        kwargs.setdefault("scroll", keep_alive)
    return es.delete_by_query(index=es_index, body=body, conflicts="proceed", **kwargs)


def count_company_events(
    es: Elasticsearch, company_id: str, event_type: EventType, body: dict, **kwargs
) -> dict:
    es_index = get_index_name(company_id, event_type.value)
    return es.count(index=es_index, body=body, **kwargs)


@attr.s(auto_attribs=True, frozen=True)
class EventsCutoff:
    """
    Limits the events of the entities in entity_ids by their @timestamp, the time the
    server wrote them: only the events written up to time, or the ones written after it
    if after is set. The events of the other entities are not limited
    """

    entity_ids: FrozenSet[str] = attr.ib(converter=frozenset)
    time: datetime
    after: bool = False


def get_task_events_query(
    task_ids: Sequence[str], cutoff: Optional[EventsCutoff] = None
) -> dict:
    """
    The query of the events of task_ids, limited by the cutoff if passed. Without
    the cutoff, or if none of task_ids is limited by it, it is a plain terms query
    """
    tasks_query = {"terms": {"task": task_ids}}
    if not cutoff:
        return tasks_query

    limited = [t for t in task_ids if t in cutoff.entity_ids]
    if not limited:
        return tasks_query

    written_after = {
        "range": {"@timestamp": {"gt": es_factory.es_timestamp(cutoff.time)}}
    }
    limited_query = {"bool": {"filter": [{"terms": {"task": limited}}]}}
    if cutoff.after:
        limited_query["bool"]["filter"].append(written_after)
    else:
        # must_not rather than lte, so that an event without @timestamp counts as
        # written before the cutoff
        limited_query["bool"]["must_not"] = [written_after]
    unlimited = [t for t in task_ids if t not in cutoff.entity_ids]
    if not unlimited:
        return limited_query

    return {
        "bool": {
            "should": [{"terms": {"task": unlimited}}, limited_query],
            "minimum_should_match": 1,
        }
    }


def get_max_metric_and_variant_counts(
    es: Elasticsearch,
    company_id: Union[str, Sequence[str]],
    event_type: EventType,
    query: dict,
    **kwargs,
) -> Tuple[int, int]:
    dynamic = config.get(
        "services.events.events_retrieval.dynamic_metrics_count", False
    )
    max_metrics_count = config.get(
        "services.events.events_retrieval.max_metrics_count", 100
    )
    max_variants_count = config.get(
        "services.events.events_retrieval.max_variants_count", 100
    )
    if not dynamic:
        return max_metrics_count, max_variants_count

    es_req: dict = {
        "size": 0,
        "query": query,
        "aggs": {"metrics_count": {"cardinality": {"field": "metric"}}},
    }
    with translate_errors_context():
        es_res = search_company_events(
            es, company_id=company_id, event_type=event_type, body=es_req, **kwargs,
        )

    metrics_count = nested_get(
        es_res, ("aggregations", "metrics_count", "value"), max_metrics_count
    )
    if not metrics_count:
        return max_metrics_count, max_variants_count

    return metrics_count, int(EventSettings.max_es_buckets / metrics_count)


def get_metric_variants_condition(metric_variants: MetricVariants,) -> Sequence:
    conditions = [
        {
            "bool": {
                "must": [
                    {"term": {"metric": metric}},
                    {"terms": {"variant": variants}},
                ]
            }
        }
        if variants
        else {"term": {"metric": metric}}
        for metric, variants in metric_variants.items()
    ]

    return {"bool": {"should": conditions}}


class PlotFields:
    valid_plot = "valid_plot"
    plot_len = "plot_len"
    plot_str = "plot_str"
    plot_data = "plot_data"
    source_urls = "source_urls"


def uncompress_plot(event: dict):
    plot_data = event.pop(PlotFields.plot_data, None)
    if plot_data and event.get(PlotFields.plot_str) is None:
        event[PlotFields.plot_str] = zlib.decompress(
            base64.b64decode(plot_data)
        ).decode()
