import hashlib
import logging
import time
import warnings
from datetime import datetime
from functools import lru_cache
from os import getenv
from typing import Tuple, Optional

from boltons.iterutils import first
from elasticsearch import AuthorizationException, Elasticsearch, NotFoundError
from elasticsearch.exceptions import ElasticsearchWarning, GeneralAvailabilityWarning

from apiserver.config_repo import config
from apiserver.redis_manager import redman
from apiserver.utilities.dicts import nested_get
from apiserver.utilities.redact import redacted_for_log

log = config.logger(__file__)
logging.getLogger('elasticsearch').setLevel(logging.WARNING)
logging.getLogger('elastic_transport').setLevel(logging.WARNING)

# Deleting old results from `.tasks` (see reap_completed_es_tasks) makes ES warn about
# direct system index access on every call. Filtered once at import, since
# catch_warnings is not thread safe on request paths, and on the exact sentence, so
# other system indices or a changed wording (e.g. a refusal) still surface
warnings.filterwarnings(
    "ignore",
    message=(
        r"this request accesses system indices: \[\.tasks\], but in a future major"
        r" version, direct access to system indices will be prevented by default$"
    ),
    category=ElasticsearchWarning,
)

OVERRIDE_HOST_ENV_KEY = (
    "CLEARML_ELASTIC_SERVICE_HOST",
    "TRAINS_ELASTIC_SERVICE_HOST",
    "ELASTIC_SERVICE_HOST",
    "ELASTIC_SERVICE_SERVICE_HOST",
)
OVERRIDE_PORT_ENV_KEY = (
    "CLEARML_ELASTIC_SERVICE_PORT",
    "TRAINS_ELASTIC_SERVICE_PORT",
    "ELASTIC_SERVICE_PORT",
)

OVERRIDE_USERNAME_ENV_KEY = ("CLEARML_ELASTIC_SERVICE_USERNAME",)

OVERRIDE_PASSWORD_ENV_KEY = ("CLEARML_ELASTIC_SERVICE_PASSWORD",)

OVERRIDE_HOST = first(filter(None, map(getenv, OVERRIDE_HOST_ENV_KEY)))
if OVERRIDE_HOST:
    log.info(f"Using override elastic host {redacted_for_log(OVERRIDE_HOST)}")

OVERRIDE_PORT = first(filter(None, map(getenv, OVERRIDE_PORT_ENV_KEY)))
if OVERRIDE_PORT:
    OVERRIDE_PORT = int(OVERRIDE_PORT)
    log.info(f"Using override elastic port {OVERRIDE_PORT}")

OVERRIDE_USERNAME = first(filter(None, map(getenv, OVERRIDE_USERNAME_ENV_KEY)))
if OVERRIDE_USERNAME:
    log.info(f"Using override elastic username {OVERRIDE_USERNAME}")

OVERRIDE_PASSWORD = first(filter(None, map(getenv, OVERRIDE_PASSWORD_ENV_KEY)))
if OVERRIDE_PASSWORD:
    log.info("Using override elastic password ********")

_instances = {}


# what the reap has already warned about in this process, so that a lasting
# condition (a refused .tasks write, a self-disabling config) is logged once
_reap_warned = set()


def _reap_warn_once(key: str, msg: str):
    if key in _reap_warned:
        log.debug(msg)
    else:
        _reap_warned.add(key)
        log.warning(msg)


def reap_completed_es_tasks(es: Elasticsearch):
    """
    Remove the result documents that ES stores in .tasks for the server's own events
    delete_by_query operations started with wait_for_completion=False (one per
    background events deletion, see services.tasks.async_events_delete). ES never
    removes them, so the index would grow without bound.

    The async_urls_delete service reads the result of each of its deletions within a
    poll interval of the deletion finishing, and anything removed here finished at
    least the retention plus the reap interval ago. So a result is removed before the
    service read it only if the service did not run for about that long, and the
    deletion is then started again as an unknown task: repeated work, nothing lost.

    Removed are the completed results whose action is delete_by_query on an events-
    index, that started over twice completed_tasks_retention_sec ago and ran for
    less than the retention minus the reap interval. .tasks holds the start and the
    runtime but no completion time; together the two bounds put the completion of
    anything removed at least retention + interval in the past. If a clause stops
    matching in some ES version nothing is removed, which fails safe.

    At most completed_tasks_reap_batch documents per pass and at most one pass per
    completed_tasks_reap_interval_sec per ES cluster across all apiserver processes
    (held in redis). An existing backlog is drained at that rate: 1000 per 10 min,
    about 144k a day at the defaults. The pass is waited for with a 10s timeout and
    never raises.
    """
    interval = config.get("apiserver.elastic.completed_tasks_reap_interval_sec", 600)
    # the fallback matches what apiserver.conf ships: reaping a result that something
    # is still polling makes that poller fail, so a missing key must not shorten it
    retention = config.get("apiserver.elastic.completed_tasks_retention_sec", 90000)
    batch = config.get("apiserver.elastic.completed_tasks_reap_batch", 1000)
    if interval <= 0 or retention <= 0 or batch <= 0:
        return
    if retention <= interval:
        # the runtime bound below would be non-positive and nothing would ever match
        _reap_warn_once(
            "config",
            "ES task cleanup disabled: apiserver.elastic.completed_tasks_retention_sec"
            f" ({retention}) must be above completed_tasks_reap_interval_sec ({interval})",
        )
        return

    # one key, one command, so this holds on a redis cluster too. Whoever sets it first
    # does this pass and everyone else skips until it expires. Keyed by a hash of the
    # cluster nodes, because .tasks is per cluster. A redis failure must not fail the
    # operation we were called on behalf of, and skipping a pass costs nothing
    try:
        nodes = ",".join(
            sorted(str(node.base_url) for node in es.transport.node_pool.all())
        )
        nodes_hash = hashlib.sha1(nodes.encode(), usedforsecurity=False).hexdigest()[:12]
        if not redman.connection("apiserver").set(
            f"es_completed_tasks_reaped:{nodes_hash}", 1, ex=interval, nx=True
        ):
            return
    except Exception as ex:
        log.warning(f"Failed taking the ES task cleanup guard: {ex}")
        return

    now = time.time()

    try:
        # same retry policy as by_query_client, and for the same reason: a retried
        # delete_by_query is a second delete_by_query
        res = es.options(
            retry_on_timeout=False,
            retry_on_status=(429, 503),
            opaque_id="reap_completed_es_tasks",
            # bounded because this runs inline on a request path, ahead of the operation
            # it precedes. Giving up on a pass costs nothing, the next one is one
            # interval away
            request_timeout=10,
        ).delete_by_query(
            index=".tasks",
            body={
                "query": {
                    "bool": {
                        "must": [
                            {"term": {"completed": True}},
                            # only the server's own events deletions. The X-Opaque-Id
                            # header cannot be queried (headers are not indexed), so
                            # the action and the target index prefix are used instead.
                            # The phrase is matched on analyzed tokens, so an unrelated
                            # index whose name starts with "events" would match too
                            {
                                "term": {
                                    "task.action": "indices:data/write/delete/byquery"
                                }
                            },
                            {
                                "match_phrase": {
                                    "task.description": "delete-by-query [events-"
                                }
                            },
                            {
                                "range": {
                                    "task.start_time_in_millis": {
                                        "lt": int((now - 2 * retention) * 1000)
                                    }
                                }
                            },
                            {
                                "range": {
                                    "task.running_time_in_nanos": {
                                        "lt": (retention - interval) * 1000000000
                                    }
                                }
                            },
                        ]
                    }
                }
            },
            max_docs=batch,
            conflicts="proceed",
            # the index is tiny per document and the batch is bounded, so this is waited
            # for: doing it asynchronously would store a result document of its own
            wait_for_completion=True,
        )
        if deleted := res.get("deleted", 0):
            log.info(f"Removed {deleted} completed ES task documents")
    except NotFoundError:
        pass
    except AuthorizationException as ex:
        # e.g. ES 8 security, where even superuser cannot write to system indices.
        # Lasting until the operator acts, so warned about once per process
        _reap_warn_once(
            "forbidden",
            f"Not allowed to remove the completed ES task documents ({ex}): grant"
            " delete on .tasks, or set"
            " apiserver.elastic.completed_tasks_reap_interval_sec to 0",
        )
    except Exception as ex:
        # never fail the operation we were called on behalf of
        log.warning(f"Failed removing the completed ES task documents: {ex}")


def get_es_task(es: Elasticsearch, task_id: str) -> dict:
    """
    Ask ES about one by-query task that was started with wait_for_completion=False, with
    the technical preview warning that the tasks api emits on every call suppressed.

    The warning is accurate - the tasks api is in technical preview and its response
    shape may change - but it is also the only way to poll a by-query operation, which
    the events deletion does for as long as the operation runs: one warning per poll,
    thousands over a single watch, saying nothing that can be acted on, since the
    alternative to polling is not polling.

    Only this class is suppressed and only for the duration of the call, so any other
    warning the request raises is still seen. The filter state is process wide while it
    is in place, which is why this is used from the single threaded job loop rather than
    from request paths
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", GeneralAvailabilityWarning)
        return es.tasks.get(task_id=task_id, wait_for_completion=False)


def get_es_task_progress(res: dict) -> Optional[int]:
    """
    How far the ES task behind a by-query operation has got. Every counter that means the
    task worked through a document, not the deleted one alone: a delete_by_query grinding
    through version conflicts is making its way through the index even while its deleted
    count barely moves, and that is exactly the slow case that must not be given up on.

    None when ES did not report the counters at all. Deliberately not 0: taking a figure
    that cannot be read for a deletion that is not moving would silently put the watch
    back on the wall clock it was taken off, and fail a healthy deletion with a message
    saying it stalled
    """
    status = nested_get(res, ("task", "status"), None)
    if not status:
        return None

    return sum(
        status.get(counter, 0) or 0
        for counter in ("deleted", "version_conflicts", "noops")
    )


def by_query_client(es: Elasticsearch, opaque_id: str) -> Elasticsearch:
    """
    Per call view of the es client for a delete_by_query, without the retries that could
    run the operation twice. The ES task keeps running after a client timeout, and a 502
    or 504 may come from a proxy while ES keeps deleting, so neither is retried. A
    connection error and 429/503 mean that ES did not run the request and are still
    retried. The shared client and its request timeout are not changed. The opaque id
    shows up as headers.X-Opaque-Id in GET _tasks?detailed

    Also the moment to clear the stored results of the previous asynchronous events
    deletions, see reap_completed_es_tasks: this is the chokepoint for the server's
    by-query operations
    """
    reap_completed_es_tasks(es)
    return es.options(
        retry_on_timeout=False,
        retry_on_status=(429, 503),
        opaque_id=opaque_id,
    )


class MissingClusterConfiguration(Exception):
    """
    Exception when cluster configuration is not found in config files
    """

    pass


class InvalidClusterConfiguration(Exception):
    """
    Exception when cluster configuration does not contain required properties
    """

    pass


class MissingPasswordForElasticUser(Exception):
    pass


class ESFactory:
    @classmethod
    def connect(cls, cluster_name) -> Elasticsearch:
        """
        Returns the es client for the cluster.
        Connects to the cluster if did not connect previously
        :param cluster_name: Dot separated cluster path in the configuration file
        :return: es client
        :raises MissingClusterConfiguration: in case no config section is found for the cluster
        :raises InvalidClusterConfiguration: in case cluster config section misses needed properties
        """
        if cluster_name not in _instances:
            cluster_config = cls.get_cluster_config(cluster_name)
            hosts = cluster_config.get("hosts", None)
            if not hosts:
                raise InvalidClusterConfiguration(cluster_name)

            http_auth = cls.get_credentials(cluster_name)

            args = cluster_config.get("args", {})
            _instances[cluster_name] = Elasticsearch(
                hosts=hosts, basic_auth=http_auth, **args
            )

        return _instances[cluster_name]

    @classmethod
    def get_credentials(cls, cluster_name: str, cluster_config: dict = None) -> Optional[Tuple[str, str]]:
        cluster_config = cluster_config or cls.get_cluster_config(cluster_name)
        if not cluster_config.get("secure", True):
            return None

        elastic_user = OVERRIDE_USERNAME or config.get("secure.elastic.user", None)
        if not elastic_user:
            return None

        elastic_password = OVERRIDE_PASSWORD or config.get(
            "secure.elastic.password", None
        )
        if not elastic_password:
            raise MissingPasswordForElasticUser(
                f"cluster={cluster_name}, username={elastic_user}"
            )

        return elastic_user, elastic_password

    @classmethod
    def get_all_cluster_names(cls):
        return list(config.get("hosts.elastic"))

    @classmethod
    def get_override_host(cls, cluster_name: str) -> Tuple[str, str]:
        return OVERRIDE_HOST, OVERRIDE_PORT

    @classmethod
    @lru_cache()
    def get_cluster_config(cls, cluster_name):
        """
        Returns cluster config for the specified cluster path
        :param cluster_name: Dot separated cluster path in the configuration file
        :return: config section for the cluster
        :raises MissingClusterConfiguration: in case no config section is found for the cluster
        """
        cluster_key = ".".join(("hosts.elastic", cluster_name))
        cluster_config = config.get(cluster_key, None)
        if not cluster_config:
            raise MissingClusterConfiguration(cluster_name)

        def set_host_prop(key, value):
            for entry in cluster_config.get("hosts", []):
                entry[key] = value

        host, port = cls.get_override_host(cluster_name)

        if host:
            set_host_prop("host", host)

        if port:
            set_host_prop("port", port)

        return cluster_config

    @classmethod
    def connect_all(cls):
        clusters = config.get("hosts.elastic").as_plain_ordered_dict()
        for name in clusters:
            cls.connect(name)

    @classmethod
    def instances(cls):
        return _instances

    @classmethod
    def timestamp_str_to_millis(cls, ts_str):
        epoch = datetime.utcfromtimestamp(0)
        current_date = datetime.strptime(ts_str, "%Y-%m-%dT%H:%M:%S.%fZ")
        return int((current_date - epoch).total_seconds() * 1000.0)

    @classmethod
    def get_timestamp_millis(cls):
        now = datetime.utcnow()
        epoch = datetime.utcfromtimestamp(0)
        return int((now - epoch).total_seconds() * 1000.0)

    @staticmethod
    def es_timestamp(dt: datetime) -> str:
        """
        The ES date string of a naive utc datetime, in the format that @timestamp of
        the events is written in
        """
        return (
            dt.strftime("%Y-%m-%dT%H:%M:%S") + ".%03d" % (dt.microsecond / 1000) + "Z"
        )

    @classmethod
    def get_es_timestamp_str(cls):
        return cls.es_timestamp(datetime.utcnow())


es_factory = ESFactory()
