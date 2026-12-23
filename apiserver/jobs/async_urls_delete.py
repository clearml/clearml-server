import os
from abc import ABC, ABCMeta, abstractmethod
from argparse import ArgumentParser
from collections import defaultdict
from copy import copy
from datetime import datetime, timedelta
from functools import partial
from itertools import chain
from pathlib import Path
from time import sleep
from typing import (
    Sequence,
    Optional,
    Tuple,
    Mapping,
    TypeVar,
    Hashable,
    Generic,
    Dict,
    Type,
)
from urllib.parse import urlparse

import boto3
import requests
from azure.storage.blob import ContainerClient, PartialBatchErrorException
from boltons.iterutils import bucketize, chunked_iter
from elasticsearch import (
    ApiError,
    AuthorizationException,
    NotFoundError,
    TransportError,
)
from furl import furl
from google.cloud import storage as google_storage
from mongoengine import Q, Document
from mypy_boto3_s3.service_resource import Bucket as AWSBucket

from apiserver.bll.auth import AuthBLL
from apiserver.bll.event import EventBLL
from apiserver.bll.event.event_bll import max_entities_per_delete
from apiserver.bll.event.event_common import EventsCutoff
from apiserver.bll.storage import StorageBLL
from apiserver.bll.task.task_cleanup import (
    async_delete_heartbeat_ttl_sec,
    mark_async_delete_service_alive,
    collect_event_urls,
    schedule_for_delete,
    split_by_existence,
)
from apiserver.config.info import get_default_company
from apiserver.config_repo import config
from apiserver.database import db
from apiserver.database.model.task_events_to_delete import (
    TaskEventsToDelete,
    TaskEventsDeleteStatus,
)
from apiserver.database.model.url_to_delete import UrlToDelete, StorageType, DeletionStatus
from apiserver.database.utils import id as db_id
from apiserver.es_factory import (
    get_es_task,
    get_es_task_progress,
    reap_completed_es_tasks,
)
from apiserver.mongo.initialize.token_secret import TokenSecretNotReady
from apiserver.utilities.dicts import nested_get

log = config.logger(f"JOB-{Path(__file__).name}")
conf = config.get("services.async_urls_delete")
max_retries = conf.get("max_retries", 3)
retry_timeout = timedelta(seconds=conf.get("retry_timeout_sec", 60))


def positive_setting(name: str, default):
    """
    A setting that only makes sense above 0, with 0 or less falling back to the default:
    a processing timeout of 0 would reclaim every record as soon as it is claimed, a
    poll interval of 0 would ask ES about every deletion on every pass, a max wait of 0
    would fail every deletion at its first poll, a ceiling of 0 would stop every
    deletion and a drain bound of 0 would never take a record
    """
    value = conf.get(name, default)
    return value if value and value > 0 else default


processing_timeout = timedelta(seconds=positive_setting("processing_timeout_sec", 3600))
es_task_poll_interval = timedelta(
    seconds=positive_setting("es_task_poll_interval_sec", 30)
)
es_task_max_wait = timedelta(seconds=positive_setting("es_task_max_wait_sec", 86400))
max_deletions_in_flight = positive_setting("max_deletions_in_flight", 5)
max_records_per_drain = positive_setting("max_records_per_drain", 100)
# 0 or less disables the bypass of the ceiling, every deletion is then counted
small_deletion_max_events = conf.get("small_deletion_max_events", 50000) or 0
max_small_deletions_in_flight = positive_setting("max_small_deletions_in_flight", 20)
# what start_events_deletion started, the ceiling it counts against
LARGE_DELETION = "large"
SMALL_DELETION = "small"
# how long the loop sleeps when it has nothing to do and no watched deletion is due sooner
idle_sleep = timedelta(seconds=10)
# shorter than this the polls of a few deletions would add up to a steady load on ES
min_es_task_first_poll = timedelta(seconds=0.5)


def get_es_task_first_poll(
    first_poll_sec: float, poll_interval: timedelta
) -> timedelta:
    """
    The wait before the first poll of a deletion, which grows from there up to the poll
    interval. A value that is not positive, or not below that interval, means a fixed
    interval, and a smaller positive one is raised to min_es_task_first_poll
    """
    if first_poll_sec <= 0:
        return poll_interval
    first_poll = max(timedelta(seconds=first_poll_sec), min_es_task_first_poll)
    return min(first_poll, poll_interval)


es_task_first_poll = get_es_task_first_poll(
    conf.get("es_task_first_poll_sec", 1), es_task_poll_interval
)
max_failed_records = conf.get("max_failed_records", 100000) or 0
max_failed_check_interval = timedelta(
    seconds=conf.get("max_failed_check_interval_sec", 600)
)
# how many are dropped in one pass, so that the sort behind it stays small. Not a
# setting: the cap is what an operator decides, the pace of getting down to it is not
max_failed_trim_batch = 1000
pending_url_statuses = [s for s in DeletionStatus if s != DeletionStatus.failed]
storage_bll = StorageBLL()
event_bll = EventBLL()


def mark_retry_failed(ids: Sequence[str], reason: str):
    UrlToDelete.objects(id__in=ids).update(
        last_failure_time=datetime.utcnow(),
        last_failure_reason=reason,
        inc__retry_count=1,
    )
    UrlToDelete.objects(id__in=ids, retry_count__gte=max_retries).update(
        status=DeletionStatus.failed
    )


def mark_retry_later(ids: Sequence[str], reason: str):
    """Retry after the retry timeout without counting it against the retries"""
    UrlToDelete.objects(id__in=ids).update(
        last_failure_time=datetime.utcnow(), last_failure_reason=reason,
    )


def mark_failed(query: Q, reason: str):
    UrlToDelete.objects(query).update(
        status=DeletionStatus.failed,
        last_failure_time=datetime.utcnow(),
        last_failure_reason=reason,
    )


def scheme_prefix(scheme: str) -> str:
    return str(furl(scheme=scheme, netloc=""))


T = TypeVar("T", bound=Hashable)


class Storage(Generic[T], metaclass=ABCMeta):
    class Client(ABC):
        @property
        @abstractmethod
        def chunk_size(self) -> int:
            pass

        def get_path(self, url: UrlToDelete) -> str:
            pass

        def delete_many(
            self, paths: Sequence[str]
        ) -> Tuple[Sequence[str], Mapping[str, Sequence[str]]]:
            pass

    @property
    @abstractmethod
    def name(self) -> str:
        pass

    def group_urls(
        self, urls: Sequence[UrlToDelete]
    ) -> Mapping[T, Sequence[UrlToDelete]]:
        pass

    def get_client(self, base: T, urls: Sequence[UrlToDelete]) -> Client:
        pass


def delete_urls(urls_query: Q, storage: Storage):
    to_delete = list(UrlToDelete.objects(urls_query).order_by("url").limit(10000))
    if not to_delete:
        return

    grouped_urls = storage.group_urls(to_delete)
    for base, urls in grouped_urls.items():
        if not base:
            msg = f"Invalid {storage.name} url or missing {storage.name} configuration for account"
            mark_failed(
                Q(id__in=[url.id for url in urls]), msg,
            )
            log.warning(
                f"Failed to delete {len(urls)} files from {storage.name} due to: {msg}"
            )
            continue

        try:
            client = storage.get_client(base, urls)
        except TokenSecretNotReady as ex:
            mark_retry_later([url.id for url in urls], reason=str(ex))
            log.warning(str(ex))
            continue
        except Exception as ex:
            failed = [url.id for url in urls]
            mark_retry_failed(failed, reason=str(ex))
            log.warning(
                f"Failed to delete {len(failed)} files from {storage.name} due to: {str(ex)}"
            )
            continue

        for chunk in chunked_iter(urls, client.chunk_size):
            paths = []
            path_to_id_mapping = defaultdict(list)
            ids_to_delete = set()
            for url in chunk:
                try:
                    path = client.get_path(url)
                except Exception as ex:
                    err = str(ex)
                    mark_failed(Q(id=url.id), err)
                    log.warning(f"Error getting path for {url.url}: {err}")
                    continue

                paths.append(path)
                path_to_id_mapping[path].append(url.id)
                ids_to_delete.add(url.id)

            if not paths:
                continue

            try:
                deleted_paths, errors = client.delete_many(paths)
            except Exception as ex:
                mark_retry_failed(list(ids_to_delete), str(ex))
                log.warning(
                    f"Error deleting {len(paths)} files from {storage.name}: {str(ex)}"
                )
                continue

            failed_ids = set()
            for reason, err_paths in errors.items():
                error_ids = set(
                    chain.from_iterable(
                        path_to_id_mapping.get(p, []) for p in err_paths
                    )
                )
                mark_retry_failed(list(error_ids), reason)
                log.warning(
                    f"Failed to delete {len(error_ids)} files from {storage.name} storage due to: {reason}"
                )
                failed_ids.update(error_ids)

            deleted_ids = set(
                chain.from_iterable(
                    path_to_id_mapping.get(p, []) for p in deleted_paths
                )
            )
            if deleted_ids:
                UrlToDelete.objects(id__in=list(deleted_ids)).delete()
                log.info(
                    f"{len(deleted_ids)} files deleted from {storage.name} storage"
                )

            missing_ids = ids_to_delete - deleted_ids - failed_ids
            if missing_ids:
                mark_retry_failed(list(missing_ids), "Not succeeded")


# keyed by collection: the loop goes over both queues back to back, and a single
# timestamp would let the first call close the window on the second one for good
_failed_records_checked: Dict[str, datetime] = {}


def mark_stranded_records(
    model: Type[Document], pending_statuses: Sequence[Optional[str]], failed_status: str
) -> int:
    """
    Mark as failed the pending records that used up their attempts. The worker skips
    them on retry_count, so without this they are neither retried nor counted as failed.
    They come from a crash between the two writes of the older failure path, from two
    instances racing on the same record, or from max_retries being lowered.
    Idempotent, and served by the (status, retry_count) index of both queues
    """
    return model.objects(
        status__in=list(pending_statuses), retry_count__gte=max_retries
    ).update(status=failed_status)


def trim_failed_records(model: Type[Document], failed_status: str, name: str) -> None:
    """
    Keep the failed records of one of the deletion queues from growing without end.

    A failed record is kept on purpose: its entities are already gone, so it is the only
    thing that says their events or their files were never removed, and an operator can
    find them. But nothing removes them either, and if something fails persistently they
    accumulate for as long as that lasts.

    So they are capped rather than trimmed by age: the newest are the ones an operator can
    still act on, and dropping the oldest loses the least. Logged as an error, because a
    queue at the cap means both that something has been failing for a long time and that
    we are now discarding the evidence of it.
    """
    if max_failed_records <= 0:
        return

    excess = model.objects(status=failed_status).count() - max_failed_records
    if excess <= 0:
        return

    # a bounded slice per pass rather than the whole excess at once: neither queue is
    # indexed on (status, created), so the sort is served from memory, and mongo keeps
    # only the limit in it. With the check interval gate this removes at most
    # max_failed_trim_batch per max_failed_check_interval (about 144k a day at the
    # defaults), so a queue far over the cap takes a while to converge
    ids = [
        r.id
        for r in model.objects(status=failed_status)
        .order_by("created")
        .only("id")
        .limit(min(excess, max_failed_trim_batch))
    ]
    if not ids:
        return

    removed = model.objects(id__in=ids).delete()
    log.error(
        f"{name}: more than {max_failed_records} failed records, dropped the {removed} "
        f"oldest. Their events or files were never deleted and there is no longer a "
        f"record of them - something has been failing for a long time"
    )


def housekeep_failed_records(
    model: Type[Document],
    pending_statuses: Sequence[Optional[str]],
    failed_status: str,
    name: str,
) -> None:
    """
    Mark the stranded records of one of the deletion queues as failed, then cap the
    failed ones. In this order, so that the newly marked ones are capped too
    """
    # per process rather than held in redis, unlike the ES task reap: there are few
    # instances of this service and both steps are idempotent and capped, so two of them
    # doing it in the same minute costs one extra count. What it is worth avoiding is a
    # count on every pass of a loop that spins every few seconds
    collection = model._get_collection_name()
    now = datetime.utcnow()
    if (last_checked := _failed_records_checked.get(collection)) and (
        now - last_checked < max_failed_check_interval
    ):
        return
    _failed_records_checked[collection] = now

    try:
        marked = mark_stranded_records(model, pending_statuses, failed_status)
        if marked:
            log.warning(
                f"{name}: marked as failed {marked} records that used up their "
                f"{max_retries} attempts without being marked"
            )
        trim_failed_records(model, failed_status, name)
    except Exception as ex:
        # housekeeping, not the work: a failure here must not take the service down and
        # stop every deletion with it
        log.exception(f"Failed the housekeeping of the failed {name}: {ex}")


class FileserverStorage(Storage):
    class Client(Storage.Client):
        timeout = conf.get("fileserver.timeout_sec", 300)

        def __init__(self, session: requests.Session, host: str):
            self.session = session
            self.delete_url = furl(host).add(path="delete_many").url

        @property
        def chunk_size(self) -> int:
            return 10000

        def get_path(self, url: UrlToDelete) -> str:
            path = url.url.strip("/")
            if not path:
                raise ValueError("Empty path")

            return path

        def delete_many(
            self, paths: Sequence[str]
        ) -> Tuple[Sequence[str], Mapping[str, Sequence[str]]]:
            res = self.session.post(
                url=self.delete_url, json={"files": list(paths)}, timeout=self.timeout
            )
            res.raise_for_status()
            res_data = res.json()
            return list(res_data.get("deleted", {})), res_data.get("errors", {})

    token_expiration_sec = conf.get("fileserver.token_expiration_sec", 600)

    def __init__(self, company: str, fileserver_host: str = None):
        fileserver_host = fileserver_host or config.get("hosts.fileserver", None)
        # `or ""` before the strip: an unset host raises AttributeError on rstrip, and a host of
        # "/" strips to nothing, and both must reach the warning rather than the caller
        self.host = (fileserver_host or "").rstrip("/")
        if not self.host:
            log.warning("Fileserver host not configured")

        def _parse_url_prefix(prefix) -> Tuple[str, str]:
            url = furl(prefix)
            host = f"{url.scheme}://{url.netloc}" if url.scheme else None
            return host, str(url.path).rstrip("/")

        url_prefixes = [
            _parse_url_prefix(p) for p in conf.get("fileserver.url_prefixes", [])
        ]
        if not any(self.host == host for host, _ in url_prefixes):
            url_prefixes.append((self.host, ""))
        self.url_prefixes = url_prefixes

        self.company = company

    @property
    def name(self) -> str:
        return "Fileserver"

    def _resolve_base_url(self, url: UrlToDelete) -> Optional[str]:
        """
        For the url return the base_url containing schema, optional host and bucket name
        """
        if not url.url:
            return None

        try:
            parsed = furl(url.url)
            url_host = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme else None
            url_path = str(parsed.path)
        except Exception:
            return None

        for host, path_prefix in self.url_prefixes:
            if host and url_host != host:
                continue
            if path_prefix and not url_path.startswith(path_prefix + "/"):
                continue
            url.url = url_path[len(path_prefix or "") :]
            return self.host

    def group_urls(
        self, urls: Sequence[UrlToDelete]
    ) -> Mapping[str, Sequence[UrlToDelete]]:
        return bucketize(urls, key=self._resolve_base_url)

    def get_client(self, base: str, urls: Sequence[UrlToDelete]) -> Client:
        host = base
        token = AuthBLL.get_token_for_user(
            user_id="__apiserver__",
            company_id=get_default_company(),
            expiration_sec=self.token_expiration_sec,
        ).token
        session = requests.session()
        session.headers.update({"Authorization": "Bearer {}".format(token)})
        res = session.get(url=host, timeout=self.Client.timeout)
        res.raise_for_status()

        return self.Client(session, host)


class AzureStorage(Storage):
    class Client(Storage.Client):
        def __init__(self, container: ContainerClient):
            self.container = container

        @property
        def chunk_size(self) -> int:
            return 256

        def get_path(self, url: UrlToDelete) -> str:
            parsed = furl(url.url)
            if (
                not parsed.path
                or not parsed.path.segments
                or len(parsed.path.segments) <= 1
            ):
                raise ValueError("No path found following container name")

            # noinspection PyTypeChecker
            return os.path.join(*parsed.path.segments[1:])

        def delete_many(
            self, paths: Sequence[str]
        ) -> Tuple[Sequence[str], Mapping[str, Sequence[str]]]:
            """
            Azure sends one sub-request per path in the order the paths were passed
            and returns one response per sub-request in that same order, so the
            responses can be matched to the paths by position. The path can not be
            recovered from part.request.url: that url is relative and the number of
            segments preceding the blob name differs between regular and emulator
            accounts.
            """
            try:
                parts = self.container.delete_blobs(*paths)
            except PartialBatchErrorException as pex:
                parts = pex.parts

            deleted = []
            errors = defaultdict(list)
            for path, part in zip(paths, parts):
                if 200 <= part.status_code < 300 or (
                    part.status_code == 404
                    and part.headers.get("x-ms-error-code") != "ContainerNotFound"
                ):
                    # a missing blob is already gone, which is what we are after. A
                    # missing container points at a wrong configuration and stays an error
                    deleted.append(path)
                else:
                    errors[part.reason].append(path)

            return deleted, errors

    def __init__(self, company: str):
        self.configs = storage_bll.get_azure_settings_for_company(company)
        self.scheme = "azure"

    @property
    def name(self) -> str:
        return "Azure"

    def _resolve_base_url(self, url: UrlToDelete) -> Optional[Tuple]:
        """
        For the url return the base_url containing schema, optional host and bucket name
        """
        try:
            parsed = urlparse(url.url)
            if parsed.scheme != self.scheme:
                return None

            azure_conf = self.configs.get_config_by_uri(url.url)
            if azure_conf is None:
                return None

            account_url = parsed.netloc
            return account_url, azure_conf.container_name
        except Exception as ex:
            log.warning(f"Error resolving base url for {url.url}: " + str(ex))
            return None

    def group_urls(
        self, urls: Sequence[UrlToDelete]
    ) -> Mapping[Tuple, Sequence[UrlToDelete]]:
        return bucketize(urls, key=self._resolve_base_url)

    def get_client(self, base: Tuple, urls: Sequence[UrlToDelete]) -> Client:
        account_url, container_name = base
        sample_url = urls[0].url
        cfg = self.configs.get_config_by_uri(sample_url)
        if not cfg or not cfg.account_name or not cfg.account_key:
            raise ValueError(
                f"Missing account name or key for Azure Blob Storage "
                f"account: {account_url}, container: {container_name}"
            )

        return self.Client(
            ContainerClient(
                account_url=account_url,
                container_name=cfg.container_name,
                credential={
                    "account_name": cfg.account_name,
                    "account_key": cfg.account_key,
                },
            )
        )


class AWSStorage(Storage):
    class Client(Storage.Client):
        def __init__(self, base_url: str, container: AWSBucket):
            self.container = container
            self.base_url = base_url

        @property
        def chunk_size(self) -> int:
            return 1000

        def get_path(self, url: UrlToDelete) -> str:
            """ Normalize remote path. Remove any prefix that is already handled by the container """
            path = url.url
            if path.startswith(self.base_url):
                path = path[len(self.base_url) :]
            path = path.lstrip("/")
            return path

        def delete_many(
            self, paths: Sequence[str]
        ) -> Tuple[Sequence[str], Mapping[str, Sequence[str]]]:
            res = self.container.delete_objects(
                Delete={"Objects": [{"Key": p} for p in paths]}
            )
            errors = defaultdict(list)
            for err in res.get("Errors", []):
                msg = err.get("Message", "")
                errors[msg].append(err.get("Key"))

            return [d.get("Key") for d in res.get("Deleted", [])], errors

    def __init__(self, company: str):
        self.configs = storage_bll.get_aws_settings_for_company(company)
        self.scheme = "s3"

    @property
    def name(self) -> str:
        return "AWS"

    def _resolve_base_url(self, url: UrlToDelete) -> Optional[str]:
        """
        For the url return the base_url containing schema, optional host and bucket name
        """
        try:
            parsed = urlparse(url.url)
            if parsed.scheme != self.scheme:
                return None

            s3_conf = self.configs.get_config_by_uri(url.url)
            if s3_conf is None:
                return None

            s3_bucket = s3_conf.bucket
            if not s3_bucket:
                parts = Path(parsed.path.strip("/")).parts
                if parts:
                    s3_bucket = parts[0]
            return "/".join(filter(None, ("s3:/", s3_conf.host, s3_bucket)))
        except Exception as ex:
            log.warning(f"Error resolving base url for {url.url}: " + str(ex))
            return None

    def group_urls(
        self, urls: Sequence[UrlToDelete]
    ) -> Mapping[str, Sequence[UrlToDelete]]:
        return bucketize(urls, key=self._resolve_base_url)

    def get_client(self, base: str, urls: Sequence[UrlToDelete]) -> Client:
        sample_url = urls[0].url
        cfg = self.configs.get_config_by_uri(sample_url)
        if not (cfg.region or cfg.host) and self.configs._default_region:
            # a listed bucket without a region would be deleted against boto3's
            # us-east-1, which cannot reach opt-in regions. Copy, the configs are shared
            cfg = copy(cfg)
            cfg.region = self.configs._default_region
        boto_kwargs = {
            "endpoint_url": (("https://" if cfg.secure else "http://") + cfg.host)
            if cfg.host
            else None,
            "use_ssl": cfg.secure,
            "verify": cfg.verify,
            "region_name": cfg.region or None,
        }
        name = base[len(scheme_prefix(self.scheme)) :]
        bucket_name = name[len(cfg.host) + 1 :] if cfg.host else name
        if not cfg.use_credentials_chain:
            if not cfg.key or not cfg.secret:
                raise ValueError(
                    f"Missing key or secret for AWS S3 host: {cfg.host}, bucket: {str(bucket_name)}"
                )

            boto_kwargs["aws_access_key_id"] = cfg.key
            boto_kwargs["aws_secret_access_key"] = cfg.secret
            if cfg.token:
                boto_kwargs["aws_session_token"] = cfg.token

        return self.Client(
            base, boto3.resource("s3", **boto_kwargs).Bucket(bucket_name)
        )


class GoogleCloudStorage(Storage):
    class Client(Storage.Client):
        def __init__(self, base_url: str, container: google_storage.Bucket):
            self.container = container
            self.base_url = base_url

        @property
        def chunk_size(self) -> int:
            return 100

        def get_path(self, url: UrlToDelete) -> str:
            """ Normalize remote path. Remove any prefix that is already handled by the container """
            path = url.url
            if path.startswith(self.base_url):
                path = path[len(self.base_url) :]
            path = path.lstrip("/")
            return path

        def delete_many(
            self, paths: Sequence[str]
        ) -> Tuple[Sequence[str], Mapping[str, Sequence[str]]]:
            """
            The error callback is invoked only for blobs that are already missing,
            which is the state we are after. Any other failure is raised by the sdk
            and fails the whole chunk.
            """
            not_found = set()

            def error_callback(blob: google_storage.Blob):
                not_found.add(blob.name)

            self.container.delete_blobs(
                [self.container.blob(p) for p in paths], on_error=error_callback,
            )
            if not_found:
                # debug and not info: this fires per chunk, and an object that is
                # already gone is a success
                log.debug(
                    f"{len(not_found)} objects were already missing from Google Storage"
                )

            # two urls of one chunk can normalize to the same path
            return list(dict.fromkeys(paths)), {}

    def __init__(self, company: str):
        self.configs = storage_bll.get_gs_settings_for_company(company)
        self.scheme = "gs"

    @property
    def name(self) -> str:
        return "Google Storage"

    def _resolve_base_url(self, url: UrlToDelete) -> Optional[str]:
        """
        For the url return the base_url containing schema, optional host and bucket name
        """
        try:
            parsed = urlparse(url.url)
            if parsed.scheme != self.scheme:
                return None

            gs_conf = self.configs.get_config_by_uri(url.url)
            if gs_conf is None:
                return None

            return str(furl(scheme=parsed.scheme, netloc=gs_conf.bucket))
        except Exception as ex:
            log.warning(f"Error resolving base url for {url.url}: " + str(ex))
            return None

    def group_urls(
        self, urls: Sequence[UrlToDelete]
    ) -> Mapping[str, Sequence[UrlToDelete]]:
        return bucketize(urls, key=self._resolve_base_url)

    def get_client(self, base: str, urls: Sequence[UrlToDelete]) -> Client:
        sample_url = urls[0].url
        cfg = self.configs.get_config_by_uri(sample_url)
        if cfg.credentials_json:
            from google.oauth2 import service_account

            credentials = service_account.Credentials.from_service_account_file(
                cfg.credentials_json
            )
        else:
            credentials = None

        bucket_name = base[len(scheme_prefix(self.scheme)) :]
        return self.Client(
            base,
            google_storage.Client(project=cfg.project, credentials=credentials).bucket(
                bucket_name
            ),
        )


def reclaim_abandoned_event_deletions(now: datetime):
    """
    Give back the records whose claim outlived processing_timeout: the worker that held
    them is gone. The retry count is incremented so that a record that keeps killing its
    worker eventually gives up rather than looping forever, and the ones that reach the
    limit are marked as failed in the same update - leaving them as created with the count
    at the limit would make them invisible to both the selection below and to any status
    based reporting
    """
    stale = Q(status=TaskEventsDeleteStatus.processing) & Q(
        processing_since__lt=now - processing_timeout
    )
    given_up = TaskEventsToDelete.objects(
        stale & Q(retry_count__gte=max_retries - 1)
    ).update(
        status=TaskEventsDeleteStatus.failed,
        inc__retry_count=1,
        last_failure_time=now,
        last_failure_reason="the claim expired repeatedly",
    )
    reclaimed = TaskEventsToDelete.objects(
        stale & Q(retry_count__lt=max_retries - 1)
    ).update(status=TaskEventsDeleteStatus.created, inc__retry_count=1)

    if reclaimed or given_up:
        log.warning(
            f"Reclaimed {reclaimed} abandoned events deletion(s), gave up on {given_up}"
        )


def es_task_poll_wait(started: Optional[datetime], now: datetime) -> timedelta:
    """
    How long to wait before asking ES again about a deletion started at 'started': half
    of the time it has been running so far, between es_task_first_poll_sec and
    es_task_poll_interval_sec. A short deletion is found finished soon after it is, so
    its record does not hold a place under the in flight ceiling for a whole poll
    interval after it is done, while a long one is soon asked about once per interval.
    The time a finished deletion still holds its place is about half of its run.

    A record without a start time is asked about once per interval. A start in the
    future (clock skew between the workers) gives the shortest wait
    """
    if not started:
        return es_task_poll_interval
    return min(max((now - started) / 2, es_task_first_poll), es_task_poll_interval)


def es_task_checked_stamp(started: Optional[datetime], now: datetime) -> datetime:
    """
    The es_task_checked to write so that the selection takes the record again
    es_task_poll_wait from now. The selection asks for es_task_checked older than
    es_task_poll_interval_sec, so the stamp is moved back by the difference rather than
    the selection being changed or a due time of its own being stored: a worker of the
    previous version reads the same field with the same rule and so keeps the schedule
    too, and neither a rolling upgrade nor a rollback needs anything
    """
    return now - es_task_poll_interval + es_task_poll_wait(started, now)


def is_small_deletion(events: Optional[int]) -> bool:
    """
    Whether a deletion of this many events runs outside the in flight ceiling. A
    deletion whose size is not known, such as one started by the previous version, is
    taken to be a large one
    """
    return (
        small_deletion_max_events > 0
        and events is not None
        and events < small_deletion_max_events
    )


def start_events_deletion(
    record: TaskEventsToDelete, at_ceiling: bool = False, small_at_ceiling: bool = False
) -> Optional[str]:
    """
    Count the events to delete, collect the event urls, schedule them for deletion and
    only then hand the events deletion to ES, without waiting for it. Returns the
    ceiling that the deletion ES is now running for this record counts against,
    LARGE_DELETION or SMALL_DELETION, or None when nothing was started.

    The count comes first. A record with nothing to delete is finished here without
    an ES task. A small deletion, see small_deletion_max_events, runs under a ceiling of
    its own, max_small_deletions_in_flight, so that a few long deletions holding every place
    under max_deletions_in_flight do not keep the short ones, such as the one of a task
    reset, waiting for hours. When the ceiling of its size is reached ('at_ceiling' for
    the large ones, 'small_at_ceiling' for the small ones) the deletion is not started
    but given back: unchanged but for the count, which keeps it out of the selection
    until a place under that ceiling is free, and without a retry consumed.

    The urls are collected only for a record queued by a caller that asked for the
    external artifacts deletion; a record queued only because the batch was too large
    to delete inline has collect_urls unset and goes straight to the deletion. The
    order is deliberate: the urls live in the events, so they are made durable before
    the events are gone. The other way round, a worker killed in between - or a failure
    in schedule_for_delete - leaves a record that on its next pass collects from an
    index whose events are already deleted, finds nothing, and the files are never
    removed. schedule_for_delete is idempotent per url, so scheduling the same ones
    again costs nothing.

    The claim is renewed once the url collection returns, so that the deletion phase
    does not inherit a lease that the two unbounded scrolls have already spent. It is
    not renewed *during* them: a collection that outlives processing_timeout_sec by
    itself can still be reclaimed by another worker, which costs a repeated collection
    - schedule_for_delete is idempotent per url, so the cost is time, not correctness.

    Only a reset queues the deletion of the events of an entity that stays, and the task
    can run again before the record is processed. So for the entities that still exist
    only the events written up to the record creation are collected and deleted, while
    the ones that are gone lose all their events. Checked once here and used for both.
    A retry comes back through here and checks again against the same record creation
    time
    """
    existing, gone = split_by_existence(record.entity_ids, model=record.model)
    cutoff = None
    if existing:
        cutoff = EventsCutoff(entity_ids=existing, time=record.created)
        log.info(
            f"Deleting the events written up to {record.created} of "
            f"{len(existing)} existing entities and all the events of "
            f"{len(gone)} deleted ones"
        )

    # the urls live in the events, so a record with no events has no urls either
    events = event_bll.count_task_events_to_delete(
        record.company, record.entity_ids, cutoff
    )
    if not events:
        # nothing to delete, or the indices do not exist: finished in this pass without
        # an ES task, so it never takes a place under the in flight ceiling
        record.delete()
        log.info(f"No events to delete for entity_ids: {record.entity_ids}")
        return None

    small = is_small_deletion(events)
    if small_at_ceiling if small else at_ceiling:
        record.update(
            es_task_events=events,
            status=TaskEventsDeleteStatus.created,
            unset__processing_since=1,
        )
        ceiling = max_small_deletions_in_flight if small else max_deletions_in_flight
        log.info(
            f"Events deletion of {events} events for entity_ids {record.entity_ids} "
            f"waits for a place among the {ceiling} running ones"
        )
        return None

    if record.collect_urls and not record.urls_scheduled:
        event_urls = collect_event_urls(record.company, record.entity_ids, cutoff)

        if event_urls:
            schedule_for_delete(
                task_id=record.entity_ids[0],
                company=record.company,
                user=record.user,
                urls=event_urls,
                can_delete_folders=False,
            )
        # unconditionally: it records that the collection was done, not that urls were
        # found, so a record whose entities have no resolvable urls does not pay both
        # scrolls again on every retry
        record.update(urls_scheduled=True, processing_since=datetime.utcnow())
        log.info(
            f"Scheduled {len(event_urls)} url(s) for deletion for entity_ids: "
            f"{record.entity_ids}"
        )
    else:
        # the collection was done by an earlier pass, or is not wanted, so the claim is
        # renewed here instead - the branch above does it as part of recording the
        # collection
        record.update(processing_since=datetime.utcnow())

    # stamped from here rather than from the start of the pass: the url collection above
    # is two unbounded scrolls and can take minutes, and this is what the watch window
    # is measured from
    now = datetime.utcnow()
    op_ids = []
    try:
        event_bll.delete_task_events_in_background(
            record.company,
            record.entity_ids,
            model=record.model,
            op_ids=op_ids,
            cutoff=cutoff,
        )
    except Exception:
        # the chunks that ES already accepted keep deleting whether this propagates or
        # not, so their ids are made durable before it does: without them the retry
        # issues those chunks a second time and the first tasks are orphaned. The
        # chunks that were never issued are not covered by those ids, so the record is
        # marked to start the whole deletion over once these are finished, rather than
        # be released with their events still in ES
        if op_ids:
            record.update(
                es_task_ids=op_ids,
                es_task_started=now,
                es_task_checked=es_task_checked_stamp(now, now),
                es_task_events=events,
                es_task_incomplete=True,
                unset__es_task_progress=1,
                unset__es_task_progressed=1,
            )
        raise

    if not op_ids:
        # the indices were removed since the count
        record.delete()
        log.info(f"No events to delete for entity_ids: {record.entity_ids}")
        return None

    # persisted immediately: from here on the record owns those ES tasks, and a worker
    # picking it up again polls them instead of starting the deletion a second time.
    # The claim is released in the same update, otherwise the selection, which asks for
    # created, would never see the record again and only the reclaim would free it - an
    # hour later and with a retry burned
    record.update(
        es_task_ids=op_ids,
        es_task_started=now,
        es_task_checked=es_task_checked_stamp(now, now),
        es_task_events=events,
        # the new ES tasks count from zero, so a mark left by a previous round would read
        # as a stall until the deletion climbed past it
        unset__es_task_progress=1,
        unset__es_task_progressed=1,
        unset__es_task_incomplete=1,
        status=TaskEventsDeleteStatus.created,
        unset__processing_since=1,
    )
    log.info(
        f"Events deletion of {events} events for entity_ids {record.entity_ids} handed "
        f"to ES as {op_ids}, waiting for it to finish"
    )
    return SMALL_DELETION if small else LARGE_DELETION


def retry_events_deletion(
    record: TaskEventsToDelete, now: datetime, reason: str
) -> bool:
    """
    Returns whether this was the last attempt, so that the record was marked as failed
    instead of being handed back - the caller logs the outcome it wants to report.

    Gives the record back to the queue with its ES task state cleared, so that the next
    pass issues the deletion again rather than waiting on ES tasks that are never going
    to finish the job for it.
    Safe because a delete_by_query matches strictly fewer documents the second time round
    for an entity that is gone, the one of an entity that still exists is limited by the
    same record creation time again, and the urls are already scheduled - but not
    endlessly: record.retry_count is the value read when the record was claimed, hence
    the + 1, and without giving up here a record could end at the limit with the status
    still created, which the selection skips.

    The status and the retry count are one update, so that a crash between them cannot
    leave exactly that record. last_failure_time is what keeps the record out of the
    selection for retry_timeout_sec, so clearing es_task_checked here costs nothing
    """
    give_up = record.retry_count + 1 >= max_retries
    record.update(
        unset__es_task_ids=1,
        unset__es_task_started=1,
        unset__es_task_checked=1,
        unset__es_task_progress=1,
        unset__es_task_progressed=1,
        unset__es_task_incomplete=1,
        unset__processing_since=1,
        inc__retry_count=1,
        status=(
            TaskEventsDeleteStatus.failed if give_up else TaskEventsDeleteStatus.created
        ),
        last_failure_time=now,
        last_failure_reason=reason,
    )
    return give_up


# asking ES about a task needs the monitor cluster privilege. Without it nothing changes
# until the operator grants it, so the error is logged once per process
_es_task_forbidden_logged = False
# how much longer than its size at the throttled rate implies a deletion that cannot be
# asked about is taken to run, on top of one poll interval. The rate is an upper bound, a
# loaded cluster deletes slower
unwatched_deletion_margin = 0.5


def unwatched_deletion_end(record: TaskEventsToDelete) -> Optional[datetime]:
    """
    When a deletion that ES does not let us ask about is taken to have finished: the
    time its counted events take at services.events.max_async_deleted_events_per_sec,
    plus unwatched_deletion_margin of that and one poll interval, from its start. Until
    then its record keeps its place under the ceiling of its size, so that the pace of
    the deletions holds without the watch. None when that cannot be told - the size is
    not known or the deletion is not throttled - and the record is then released at once
    """
    rate = config.get("services.events.max_async_deleted_events_per_sec", 1000)
    if not (rate and rate > 0 and record.es_task_events and record.es_task_started):
        return None
    expected = timedelta(seconds=record.es_task_events / rate)
    return (
        record.es_task_started
        + expected * (1 + unwatched_deletion_margin)
        + es_task_poll_interval
    )


def poll_events_deletion(
    record: TaskEventsToDelete, now: datetime, finished_ids: Optional[list] = None
):
    """
    Ask ES whether the deletion this record owns has finished. The record is released
    only once it has: the worker blocks on mongo state rather than on a connection, so
    the deletion can take as long as it takes without anything timing out and without
    anyone losing track of it.

    The id of a record released here is added to 'finished_ids' when given, so that the
    caller can give its place under the in flight ceiling to the next record.
    """
    global _es_task_forbidden_logged

    pending = []
    pending_progress = 0
    unreadable = []
    missing = []
    finished = []
    for op_id in record.es_task_ids:
        try:
            res = get_es_task(event_bll.es, op_id)
        except NotFoundError:
            # either it finished and its result was already removed, or the node running
            # it died. The two are indistinguishable, so this id is taken to be "nothing
            # is running". Only this one id is given up on: the other ones may well still
            # be deleting, and starting the whole deletion over would put a second
            # delete_by_query on the very documents they are working through
            missing.append(op_id)
            continue
        except AuthorizationException as ex:
            # ES with security enabled and a user without the monitor cluster privilege.
            # Nothing changes until the operator grants it, so asking again would only
            # repeat the same question for es_task_max_wait_sec. The deletion was started
            # in ES and keeps running, so the record is held, counted as running, for as
            # long as the deletion is expected to take, and then released without
            # confirming that the deletion finished
            if not _es_task_forbidden_logged:
                _es_task_forbidden_logged = True
                log.error(
                    f"Not allowed to ask ES about the events deletions ({ex}): grant "
                    f"the monitor cluster privilege to the server's ES user. Until "
                    f"then every deletion is started and its record is released once "
                    f"the time that its size takes at the configured rate has passed, "
                    f"without confirming that the deletion finished"
                )
            end = unwatched_deletion_end(record)
            if end and now < end:
                # asked about again only at the expected end. The selection takes the
                # record once es_task_checked is es_task_poll_interval old
                record.update(
                    es_task_checked=end - es_task_poll_interval,
                    status=TaskEventsDeleteStatus.created,
                    unset__processing_since=1,
                )
                return
            record.delete()
            if finished_ids is not None:
                finished_ids.append(record.id)
            log.info(
                f"Events deletion for entity_ids {record.entity_ids} released without "
                f"confirming that it finished, ES tasks {record.es_task_ids}"
            )
            return
        except (ApiError, TransportError) as ex:
            # a failure to ask says nothing about the deletion, which keeps running in ES
            # either way, so no retry is consumed for it. The watch is up to
            # es_task_max_wait_sec long at no fewer than one poll every
            # es_task_poll_interval_sec - thousands of polls - so counting these would
            # make max_retries transient blips near certain and would abandon a perfectly
            # healthy deletion.
            # Measured from the last progress seen, like the stall below, so that a long
            # deletion is not given up on at the first blip after es_task_max_wait_sec
            if now - (record.es_task_progressed or record.es_task_started) > (
                es_task_max_wait
            ):
                # no retry is consumed for these, so without this the record would be
                # watched for as long as ES stays unanswerable
                log.error(
                    f"The events deletion for company {record.company} entity_ids "
                    f"{record.entity_ids} could not be asked about for "
                    f"{es_task_max_wait} without progress, giving up on watching it. ES tasks "
                    f"{record.es_task_ids} may still be running, their events are not "
                    f"confirmed deleted. Last failure: {ex}"
                )
                record.update(
                    status=TaskEventsDeleteStatus.failed,
                    last_failure_time=now,
                    last_failure_reason=f"ES could not be asked about {op_id}: {ex}",
                    unset__processing_since=1,
                )
                return
            log.warning(
                f"Failed asking ES about task {op_id} for entity_ids "
                f"{record.entity_ids}, will ask again: {ex}"
            )
            # what the pass did learn is kept: re-polling an id that already reported
            # completed would ask ES about a result that the reap may have removed by
            # then, and a deletion that finished would come back as unknown and be run
            # a second time
            record.update(
                es_task_ids=[
                    task_id for task_id in record.es_task_ids if task_id not in finished
                ],
                # the full interval rather than the growing schedule: ES that cannot
                # be asked now is not likely to answer in a second, and an outage would
                # otherwise be a burst of warnings for every deletion being watched
                es_task_checked=now,
                status=TaskEventsDeleteStatus.created,
                unset__processing_since=1,
            )
            return
        if not res.get("completed"):
            pending.append(op_id)
            progress = get_es_task_progress(res)
            if progress is None:
                unreadable.append(op_id)
            else:
                pending_progress += progress
            continue

        finished.append(op_id)
        log.info(
            f"{nested_get(res, ('response', 'deleted'), 0)} events deleted by ES task "
            f"{op_id}"
        )
        error = res.get("error")
        failures = nested_get(res, ("response", "failures"), None)
        canceled = nested_get(res, ("response", "canceled"), None)
        timed_out = nested_get(res, ("response", "timed_out"), None)
        # what the fields say, not whether they are there: a clean deletion reports
        # timed_out as False and failures as an empty list on every single run, so a
        # presence check here would restart every deletion that ever succeeded and mark
        # it as failed once the retries ran out - with the events actually gone
        if error or failures or canceled or timed_out:
            # a task that completed like this did not delete everything it matched, so
            # counting it as finished would release the record - and with the entities
            # already gone from mongo, their events would sit in ES with nothing left
            # saying so. The deletion is issued again instead, and once the retries are
            # spent the record is failed rather than deleted. Retrying is cheap: the urls
            # are already scheduled so no scroll is repeated.
            # Returned from inside the loop, which is what puts this ahead of the
            # failures to ask ES above: those are reachable only for the ids polled after
            # this one. An unanswerable id polled before it does return first, but then
            # this id was never reached, so it is not in finished either, stays on the
            # record and is found by the next poll - detection is one poll late and
            # nothing is dropped. The pending ones are named, so that the log says which
            # ES tasks of the record may still be running
            gave_up = retry_events_deletion(
                record, now, f"ES task {op_id} did not finish cleanly"
            )
            outcome = "giving up on it" if gave_up else "it will be started again"
            still_running = (
                f", ES tasks {pending} may still be running" if pending else ""
            )
            reported = (
                f"error={error}, canceled={canceled}, timed_out={timed_out}, "
                f"failures={(failures or [])[:2]}"
            )
            log.error(
                f"The events deletion for company {record.company} entity_ids "
                f"{record.entity_ids} completed without deleting everything it matched, "
                f"{outcome}{still_running}. ES task {op_id} reported {reported}"
            )
            return

    if not pending and (missing or record.es_task_incomplete):
        # nothing is left to watch, but the tasks that finished did not cover all the
        # events of the record: some of the ids are unknown to ES, or the start failed
        # before every chunk was issued. The whole deletion is started over rather than
        # the record released with those events possibly still in ES. A delete_by_query
        # over the events that are already gone costs little
        reason = (
            f"ES tasks {missing} not found"
            if missing
            else "the deletion was only partly started"
        )
        gave_up = retry_events_deletion(record, now, reason)
        outcome = "giving up on it" if gave_up else "it will be started again"
        log.warning(
            f"The events deletion for entity_ids {record.entity_ids} is not complete "
            f"({reason}), {outcome}"
        )
        return

    if missing:
        # the other ids of this record are still running. Starting over now would put a
        # second delete_by_query on the documents they are working through, so the
        # record is marked to start over once they are finished
        log.warning(
            f"ES tasks {missing} for entity_ids {record.entity_ids} are unknown to ES, "
            f"the deletion will be started again once {pending} are finished"
        )

    if pending:
        # the watch is given up on a deletion that stands still, not on one that is
        # merely long: at the configured rate a large record can legitimately be hours
        # of deleting, and failing it on elapsed time alone would report a healthy
        # deletion as failed while ES was still working through it
        if unreadable:
            # ES not reporting the counters is not the same as ES reporting no progress:
            # there is no way to tell a working deletion from a stalled one, so the watch
            # falls back to the elapsed time. Logged, because a record failing at exactly
            # es_task_max_wait would otherwise look like a genuine stall and hide that
            # this is running blind
            log.warning(
                f"ES reported no progress counters for tasks {unreadable} of entity_ids "
                f"{record.entity_ids}, falling back to the elapsed time for this record"
            )

        # a partial sum is not compared against a whole one: if any of the ids could not
        # be read, what was collected is below the previous total for reasons that say
        # nothing about the deletion, so the comparison is not made at all
        if len(pending) < len(record.es_task_ids) or (
            not unreadable and pending_progress > (record.es_task_progress or 0)
        ):
            # the mark is reset rather than raised when an id drops out of the pending
            # set: the sum covers the pending ids only, so it falls when one of them
            # finishes, and comparing the smaller sum against the previous total would
            # read as a stall for as long as it took to climb back
            progressed = now
        else:
            progressed = record.es_task_progressed or record.es_task_started
            if now - progressed > es_task_max_wait:
                stalled = "reported no progress" if unreadable else "made no progress"
                log.error(
                    f"The events deletion for company {record.company} entity_ids "
                    f"{record.entity_ids} {stalled} for {es_task_max_wait}, giving up "
                    f"on watching it. ES tasks {pending} may still be running, their "
                    f"events are not confirmed deleted"
                )
                record.update(
                    status=TaskEventsDeleteStatus.failed,
                    last_failure_time=now,
                    last_failure_reason=f"ES tasks {pending} {stalled}",
                    unset__processing_since=1,
                )
                return
        # the ids that are done or gone are dropped, so that the next pass asks only
        # about what is still running
        record.update(
            es_task_ids=pending,
            es_task_checked=es_task_checked_stamp(record.es_task_started, now),
            es_task_progress=pending_progress,
            es_task_progressed=progressed,
            **({"es_task_incomplete": True} if missing else {}),
            status=TaskEventsDeleteStatus.created,
            unset__processing_since=1,
        )
        return

    # released only now, with the deletion confirmed finished by ES
    record.delete()
    if finished_ids is not None:
        finished_ids.append(record.id)
    log.info(f"Events deletion finished for entity_ids: {record.entity_ids}")


def events_deletions_watched_query() -> Q:
    """
    The records that hold ES tasks and are still being watched, small and large
    """
    return Q(status__ne=TaskEventsDeleteStatus.failed) & Q(
        es_task_started__exists=True
    )


def events_deletions_in_flight_query() -> Q:
    """
    The records counted against the in flight ceiling, see
    count_events_deletions_in_flight: the watched ones that are not small. One
    definition, so that the counts the drain works with cannot drift apart
    """
    query = events_deletions_watched_query()
    if small_deletion_max_events > 0:
        query &= Q(es_task_events__exists=False) | Q(
            es_task_events__gte=small_deletion_max_events
        )
    return query


def small_events_deletions_in_flight_query() -> Q:
    """
    The records counted against max_small_deletions_in_flight: the watched ones that are
    small. Nothing when the small deletions are not told apart
    """
    if small_deletion_max_events <= 0:
        return Q(id__in=[])
    return events_deletions_watched_query() & Q(
        es_task_events__lt=small_deletion_max_events
    )


def count_small_events_deletions_in_flight() -> int:
    if small_deletion_max_events <= 0:
        return 0
    return TaskEventsToDelete.objects(small_events_deletions_in_flight_query()).count()


def count_events_deletions_in_flight() -> int:
    """
    The deletions that ES is running for us right now: the records that hold ES tasks and
    are still being watched.

    The small ones are left out, they run under a ceiling of their own, see
    count_small_events_deletions_in_flight. The failed ones are
    deliberately left out too. Nothing polls them any more, so counting
    them would let a handful of give-ups - which keep their ids on purpose, so that an
    operator can look them up - wedge the queue for good.

    Asked about es_task_started rather than about the ids themselves: the two are written
    and cleared together everywhere, and a scalar exists check is something an index can
    serve, which "the list has a first element" is not. The sparse index on the field
    holds only the records with ES tasks, so this reads a handful of entries rather than
    scanning the backlog
    """
    return TaskEventsToDelete.objects(events_deletions_in_flight_query()).count()


def events_deletions_in_flight_and_next_due() -> Tuple[int, int, Optional[datetime]]:
    """
    The same counts as count_events_deletions_in_flight and
    count_small_events_deletions_in_flight and, from the same read, the earliest time
    one of the watched deletions is due to be asked about again, so that an idle loop
    can sleep until then rather than for its fixed interval. None when none of them is
    waiting to be asked about.

    Due is when the selection in process_task_events_to_delete takes the record again:
    once both es_task_checked and last_failure_time are old enough. A claimed record is
    left out of it, a worker is handling it right now
    """
    in_flight = 0
    small_in_flight = 0
    next_due = None
    for record in TaskEventsToDelete.objects(events_deletions_watched_query()).only(
        "status",
        "retry_count",
        "es_task_checked",
        "last_failure_time",
        "es_task_events",
    ):
        if is_small_deletion(record.es_task_events):
            small_in_flight += 1
        else:
            in_flight += 1
        if (
            record.status != TaskEventsDeleteStatus.created
            or record.retry_count >= max_retries
        ):
            continue
        due = datetime.min
        if record.es_task_checked:
            due = max(due, record.es_task_checked + es_task_poll_interval)
        if record.last_failure_time:
            due = max(due, record.last_failure_time + retry_timeout)
        if next_due is None or due < next_due:
            next_due = due

    return in_flight, small_in_flight, next_due


def split_oversized_record(record: TaskEventsToDelete) -> TaskEventsToDelete:
    """
    A record is meant to hold at most max_entities_per_delete entities, so that it is
    exactly one ES task and the in flight ceiling counts what it thinks it counts. A
    record queued by a previous version holds a whole api call's worth instead, and
    deleting it would hand ES one task per chunk while counting as a single deletion.
    So it is split on the way in: this one keeps the first slice and the rest are queued
    as records of their own.

    The extra records are inserted before this one is shrunk, never the other way round:
    a failure in between then duplicates a deletion, which delete_by_query does not mind,
    rather than dropping the entities of the slices that were never queued.
    """
    kept, *rest = chunked_iter(record.entity_ids, max_entities_per_delete)
    TaskEventsToDelete.objects.insert(
        [
            TaskEventsToDelete(
                id=db_id(),
                company=record.company,
                user=record.user,
                entity_ids=list(ids),
                model=record.model,
                # the time the events of the entities that still exist are deleted up to
                created=record.created,
                collect_urls=record.collect_urls,
                # the collection was over every entity of the original record, so the
                # slices inherit it rather than scrolling for their own urls again
                urls_scheduled=record.urls_scheduled,
                retry_count=record.retry_count,
            )
            for ids in rest
        ],
        load_bulk=False,
    )
    log.info(
        f"Split the {len(record.entity_ids)} entities of record {record.id} over "
        f"{len(rest) + 1} records of at most {max_entities_per_delete}"
    )
    record.update(entity_ids=list(kept))
    record.entity_ids = list(kept)
    return record


def process_task_events_to_delete(
    in_flight: Optional[int] = None,
    finished_ids: Optional[list] = None,
    started_ids: Optional[list] = None,
    small_in_flight: Optional[int] = None,
    small_started_ids: Optional[list] = None,
) -> bool:
    """
    Claim the next due TaskEventsToDelete record and move it one step: either start its
    events deletion in ES, or ask ES whether the deletion it already owns has finished.
    Returns True if a record was taken.

    'in_flight' and 'small_in_flight' are how many large and small deletions ES is
    already running for us. The drain counts them once and passes them, so that taking
    each record does not repeat the count. Counted here when not passed.

    So that the caller can keep those counts up to date, the id of a record whose
    deletion this pass found finished is added to 'finished_ids', and the id of a record
    that this pass started a large or a small deletion for to 'started_ids' or to
    'small_started_ids', when given
    """
    now = datetime.utcnow()
    if in_flight is None:
        reclaim_abandoned_event_deletions(now)
        in_flight = count_events_deletions_in_flight()
    if small_in_flight is None:
        small_in_flight = count_small_events_deletions_in_flight()

    selection = (
        Q(status=TaskEventsDeleteStatus.created)
        & Q(retry_count__lt=max_retries)
        & (
            Q(last_failure_time__exists=False)
            | Q(last_failure_time__lt=now - retry_timeout)
        )
        # a record already waiting on its ES tasks is asked again only once the poll
        # interval has passed since its es_task_checked, so that watching a long
        # deletion does not spin. The stamp is moved back for a deletion that has not
        # been running for long, see es_task_checked_stamp
        & (
            Q(es_task_checked__exists=False)
            | Q(es_task_checked__lt=now - es_task_poll_interval)
        )
    )

    at_ceiling = in_flight >= max_deletions_in_flight
    small_at_ceiling = small_in_flight >= max_small_deletions_in_flight
    if at_ceiling or small_at_ceiling:
        # at a ceiling only the deletions that are already running are looked at, and
        # the ones that may still start under the other ceiling. The limit is applied by
        # narrowing what may be selected rather than by claiming a record and putting it
        # back: a record that cannot start now keeps its retries, is not hidden behind a
        # claim from the worker that could take it in a moment, and is picked up by a
        # later pass with nothing to undo. A record whose size is not known yet is the
        # exception: it is claimed once to be counted, and if its ceiling is reached it
        # is given back with its count and from then on left out here, see
        # start_events_deletion.
        # Polling is never held back by the ceiling - it is one cheap tasks.get, and it
        # is the only thing that makes the count go down.
        # The count and the claim are two statements, and each drain counts once, so
        # with several workers the ceiling can be exceeded by up to the ceiling per
        # additional worker in the worst case. That is fine for a ceiling whose point is
        # a predictable bound on the delete pressure rather than an exact number.
        # The same field the count reads, so there is one invariant to keep rather than
        # two, and the sparse index on it serves both
        startable = Q(es_task_started__exists=True)
        if small_deletion_max_events > 0:
            if not (at_ceiling and small_at_ceiling):
                startable |= Q(es_task_events__exists=False)
            if not small_at_ceiling:
                startable |= Q(es_task_events__lt=small_deletion_max_events)
            if not at_ceiling:
                startable |= Q(es_task_events__gte=small_deletion_max_events)
        if at_ceiling or small_deletion_max_events > 0:
            selection &= startable

    # claimed with one findAndModify, so that two workers cannot take the same record:
    # the selection is deterministically ordered, so without the claim every instance
    # would pick the same one and run the same two unbounded scrolls and the same
    # delete_by_query over the same documents
    # oldest first among the records with as many retries, so that a deletion queued
    # long ago is not overtaken for good by the ones queued after it
    record = TaskEventsToDelete.objects(selection).order_by(
        "retry_count", "created"
    ).modify(
        new=True,
        status=TaskEventsDeleteStatus.processing,
        processing_since=now,
    )

    if not record:
        return False

    started = None
    try:
        if record.es_task_ids:
            log.debug(
                f"Asking ES about the events deletion of entity_ids "
                f"{record.entity_ids}, ES tasks {record.es_task_ids}"
            )
            poll_events_deletion(record, now, finished_ids=finished_ids)
        else:
            if len(record.entity_ids) > max_entities_per_delete:
                record = split_oversized_record(record)
            log.info(
                f"Processing event cleanup for company: {record.company}, "
                f"entity_ids: {record.entity_ids}, model: {record.model}"
            )
            started = start_events_deletion(
                record, at_ceiling=at_ceiling, small_at_ceiling=small_at_ceiling
            )
    except Exception as ex:
        # one update, not two: a crash between them would leave a record with
        # retry_count at the limit and the status still created, which the selection
        # query skips. The record is held by this worker's claim, so the status is
        # written on every failure: back to created for a retry, or failed on giving
        # up. record.retry_count is the value read when the record was claimed, hence
        # the + 1
        give_up = record.retry_count + 1 >= max_retries
        record.update(
            status=(
                TaskEventsDeleteStatus.failed
                if give_up
                else TaskEventsDeleteStatus.created
            ),
            inc__retry_count=1,
            last_failure_time=datetime.utcnow(),
            last_failure_reason=str(ex),
            unset__processing_since=1,
        )
        if give_up:
            log.error(
                f"Giving up on the events deletion for company {record.company} "
                f"entity_ids {record.entity_ids} after {record.retry_count + 1} "
                f"attempts, their events stay in ES. Last failure: {ex}"
            )
        else:
            log.warning(
                f"Failed to process event cleanup for entity_ids "
                f"{record.entity_ids}: {ex}"
            )
        # a start can fail after ES has already taken part of the deletion, and those ids
        # are made durable before the failure propagates. Counted as a start either way:
        # holding a place that turns out to be free costs one pass, exceeding the ceiling
        # costs the cluster. A failed poll started nothing. The ids read at the claim,
        # so a start that saved some before failing is still a start here
        started = None if record.es_task_ids else LARGE_DELETION

    started_by_size = {LARGE_DELETION: started_ids, SMALL_DELETION: small_started_ids}
    if started and started_by_size[started] is not None:
        started_by_size[started].append(record.id)
    return True


def drain_task_events_to_delete(next_due: Optional[list] = None) -> int:
    """
    Move every record that is due one step, instead of one record per loop iteration.
    Returns the number of records that were taken. When 'next_due' is given, the
    earliest time a watched deletion is due to be asked about again is added to it, if
    there is one. It is read before the records are taken, so it holds for a drain that
    took none, which is the one the loop then sleeps after.

    A record is one chunk of a deletion rather than a whole call's worth of entities, so
    a single project purge queues many of them: at one record per iteration, with the
    url phase and its sleep in between, the queue would drain slower than it fills.

    This cannot spin, because every outcome of a pass makes the record it touched
    unselectable for a while: starting a deletion and polling one both stamp
    es_task_checked, which the selection requires to be older than
    es_task_poll_interval_sec, so that the record is due again no sooner than
    es_task_first_poll_sec later; a failure stamps last_failure_time, which it requires
    to be older than retry_timeout_sec; a finished deletion takes its record with it;
    and a record that may not start yet is claimed at most once, to be counted, and is
    then left out of the selection for as long as the ceiling of its size is reached.
    So the drain touches each record at most once per es_task_first_poll_sec - in
    practice once - and then finds nothing.

    The bound is for the records that are done in a single pass - the ones whose entities
    have no events left own no ES task, so the in flight ceiling does not pace them and
    there can be thousands of them queued, for example after a purge of projects whose
    tasks reported nothing. Without it the url deletion phase would wait for the whole
    backlog
    """
    reclaim_abandoned_event_deletions(datetime.utcnow())

    # counted once for the whole drain rather than once per record: the sparse index
    # makes the counts cheap, not free. The starts are added as they happen, and the
    # counts are taken again when a poll of this drain finds a deletion finished, so that its
    # place goes to the next record of the same drain. Counted rather than subtracted:
    # the finished deletion may have been started by another worker after the count, and
    # taking it off would put the count below the truth. One that another worker finds
    # finished keeps its place until the next count - the error is a pass late rather
    # than a deletion too many
    in_flight, small_in_flight, due = events_deletions_in_flight_and_next_due()
    if next_due is not None and due:
        next_due.append(due)

    processed = 0
    finished_ids = []
    started_ids = []
    small_started_ids = []
    while processed < max_records_per_drain:
        heartbeat_if_due()
        if not process_task_events_to_delete(
            in_flight,
            finished_ids=finished_ids,
            started_ids=started_ids,
            small_in_flight=small_in_flight,
            small_started_ids=small_started_ids,
        ):
            break
        if finished_ids:
            in_flight = count_events_deletions_in_flight()
            small_in_flight = count_small_events_deletions_in_flight()
            finished_ids.clear()
        else:
            in_flight += len(started_ids)
            small_in_flight += len(small_started_ids)
        started_ids.clear()
        small_started_ids.clear()
        processed += 1

    return processed


# the reap takes a guard that opens once per completed_tasks_reap_interval_sec for the
# whole deployment, while this loop spins every few seconds. Attempted on an interval of
# its own rather than on every pass: a redis that cannot be reached is then reported once
# a minute instead of once a pass, and the guard is not asked for pointlessly in between
es_tasks_reap_attempt_interval = timedelta(seconds=60)
_es_tasks_reaped = None


def reap_es_tasks_if_due():
    """
    Clear the stored results of the finished ES by-query operations, so that the request
    path does not have to. The reap has its own deployment wide interval and does nothing
    until it is due, this only keeps the loop from asking on every pass
    """
    global _es_tasks_reaped
    now = datetime.utcnow()
    if _es_tasks_reaped and now - _es_tasks_reaped < es_tasks_reap_attempt_interval:
        return

    _es_tasks_reaped = now
    reap_completed_es_tasks(event_bll.es)


# how often the heartbeat is written, well within its ttl, so that a slow pass does not
# let it expire
heartbeat_interval = timedelta(seconds=min(30, async_delete_heartbeat_ttl_sec() / 4))
_heartbeat_written = None


def heartbeat_if_due():
    """
    Tell the apiserver that the service runs, see should_schedule_events_delete. Written
    from the loop and from the drain, so that a long drain keeps it alive. A pass that
    outlives the ttl in one step - a long url collection or a large url deletion - lets
    it expire meanwhile, and the apiserver then deletes the large batches inline, as it
    did before the service took them
    """
    global _heartbeat_written
    now = datetime.utcnow()
    if _heartbeat_written and now - _heartbeat_written < heartbeat_interval:
        return
    _heartbeat_written = now
    try:
        mark_async_delete_service_alive()
    except Exception as ex:
        log.warning(f"Failed writing the service heartbeat: {ex}")


def idle_sleep_sec(next_due: Optional[datetime], now: datetime) -> float:
    """
    How long the loop sleeps when it found nothing to do: until the next watched
    deletion is due, but no longer than idle_sleep, which is also the sleep when none
    is watched, and no shorter than es_task_first_poll_sec, so that a record that is
    already due by the time this is asked does not turn the loop into a busy one
    """
    if not next_due:
        return idle_sleep.total_seconds()
    return min(max(next_due - now, es_task_first_poll), idle_sleep).total_seconds()


def run_delete_loop(fileserver_host: str):
    storage_helpers = {
        StorageType.fileserver: partial(
            FileserverStorage, fileserver_host=fileserver_host
        ),
        StorageType.s3: AWSStorage,
        StorageType.azure: AzureStorage,
        StorageType.gs: GoogleCloudStorage,
    }
    while True:
        # here rather than on a request path: this loop takes the reap window ahead of
        # any apiserver, which then finds the guard closed and returns. The call in
        # by_query_client stays as the fallback for a deployment not running this service
        reap_es_tasks_if_due()
        heartbeat_if_due()

        housekeep_failed_records(
            TaskEventsToDelete,
            pending_statuses=[TaskEventsDeleteStatus.created, None],
            failed_status=TaskEventsDeleteStatus.failed,
            name="events deletions",
        )
        housekeep_failed_records(
            UrlToDelete,
            pending_statuses=[*pending_url_statuses, None],
            failed_status=DeletionStatus.failed,
            name="url deletions",
        )

        # Phase 1: Process pending event collection and deletion
        next_due = []
        processed_records = drain_task_events_to_delete(next_due=next_due)

        # Phase 2: Process pending URL deletions from storage
        now = datetime.utcnow()
        # the pending statuses (None is a missing one) rather than "not failed", so that the
        # status index can give the retry_count order of the pick below
        urls_query = (
            Q(status__in=[*pending_url_statuses, None])
            & Q(retry_count__lt=max_retries)
            & (
                Q(last_failure_time__exists=False)
                | Q(last_failure_time__lt=now - retry_timeout)
            )
        )

        url_to_delete: UrlToDelete = UrlToDelete.objects(
            urls_query & Q(storage_type__in=list(storage_helpers))
        ).order_by("retry_count").limit(1).first()
        if not url_to_delete:
            # the sleep is for an idle service. As long as either phase found something
            # to do the next pass starts at once: the events phase stops at its bound
            # with the queue still full, and the records it just handled are held back by
            # their own poll interval rather than by this. An idle one sleeps until the
            # next watched deletion is due rather than past it, so that a short deletion
            # is found finished when its poll comes up and not up to 10s later
            if not processed_records:
                due = next_due[0] if next_due else None
                sleep(idle_sleep_sec(due, datetime.utcnow()))
            continue

        company = url_to_delete.company
        user = url_to_delete.user
        storage_type = url_to_delete.storage_type
        log.info(
            f"Deleting {storage_type} objects for company: {company}, user: {user}"
        )
        company_storage_urls_query = urls_query & Q(
            company=company, storage_type=storage_type,
        )
        delete_urls(
            urls_query=company_storage_urls_query,
            storage=storage_helpers[storage_type](company=company),
        )


def main():
    parser = ArgumentParser(description=__doc__)

    parser.add_argument(
        "--fileserver-host", "-fh", help="Fileserver host address", type=str,
    )
    args = parser.parse_args()

    db.initialize()
    run_delete_loop(args.fileserver_host)


if __name__ == "__main__":
    main()
