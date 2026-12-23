"""
Report the events deletions that the async_urls_delete service gave up on, and
optionally put them back in the queue.

A TaskEventsToDelete record that exhausts its retries is marked as failed and is
never looked at again: the entities are usually already gone from mongo and their
events stay in Elasticsearch for good. Nothing else reports that, so this job makes
it visible and requeues the records once the reason has been dealt with.

Prints a summary and the oldest records (--limit), or every record with --all.
In docker:
    docker exec -it async_delete python3 -m jobs.management.report_failed_event_deletions [--requeue]
"""
from argparse import ArgumentParser
from datetime import datetime

from mongoengine import Q

from apiserver.config_repo import config
from apiserver.database import db
from apiserver.database.model.task_events_to_delete import (
    TaskEventsToDelete,
    TaskEventsDeleteStatus,
)

max_retries = config.get("services.async_urls_delete.max_retries", 3)


def stuck_records_query() -> Q:
    """
    Records that the service will not pick up again: the ones it marked as failed,
    plus the pending ones whose retry count reached the limit while the status was not
    updated. The service marks the second kind as failed itself, see
    mark_stranded_records, but only once per max_failed_check_interval_sec
    """
    return Q(status=TaskEventsDeleteStatus.failed) | (
        Q(status__in=[TaskEventsDeleteStatus.created, None])
        & Q(retry_count__gte=max_retries)
    )


def requeue_records(query: Q) -> int:
    """
    Put the records back in the queue, cleared of everything that made the service give
    up on them, so that what happens from now on is what they are judged by.
    Two updates rather than one per record, so that a large backlog is requeued at once
    """
    reset = dict(
        status=TaskEventsDeleteStatus.created,
        retry_count=0,
        unset__last_failure_time=1,
        unset__last_failure_reason=1,
        unset__es_task_checked=1,
        # the timestamp of the progress mark goes with the clock, or it shadows it: the
        # service takes the last advance to be es_task_progressed or, failing that,
        # es_task_started, and a record failed for standing still has an
        # es_task_progressed older than the whole wait by definition - so the fresh
        # clock would never be read and the very first poll would fail the record
        # again. The mark itself is kept: it belongs to the very ES tasks that go on
        # counting, so the next poll compares against a real high water mark instead of
        # crediting a stuck deletion with an advance it never made
        unset__es_task_progressed=1,
        # a give up by the reclaim leaves its claim behind, and a record carrying one
        # from a worker that is long gone reads as being processed by nobody
        unset__processing_since=1,
    )
    owns_tasks = Q(__raw__={"es_task_ids.0": {"$exists": True}})
    # the watching clock is restarted for a record that still owns ES tasks: it was
    # failed for not finishing within es_task_max_wait_sec, so its es_task_started is
    # older than that by definition and its very first pass would hit the same rule and
    # fail it again. A record that never got as far as starting keeps neither field: the
    # service reads es_task_started as "this record holds a deletion that ES is
    # running", and a stray timestamp with no ES tasks behind it would take up a place
    # under the in flight ceiling that nothing would ever give back
    watched = TaskEventsToDelete.objects(query & owns_tasks).update(
        es_task_started=datetime.utcnow(), **reset
    )
    unwatched = TaskEventsToDelete.objects(query).update(
        unset__es_task_started=1, **reset
    )
    return watched + unwatched


def print_summary(query: Q):
    by_company = list(
        TaskEventsToDelete.objects(query).aggregate(
            [
                {
                    "$group": {
                        "_id": "$company",
                        "records": {"$sum": 1},
                        "entities": {"$sum": {"$size": "$entity_ids"}},
                    }
                },
                {"$sort": {"records": -1}},
            ]
        )
    )
    records = sum(c["records"] for c in by_company)
    entities = sum(c["entities"] for c in by_company)
    print(
        f"{records} stuck events deletion(s), the events of {entities} "
        f"{'entity' if entities == 1 else 'entities'} may still be in Elasticsearch\n"
    )
    for company in by_company:
        print(
            f"  company={company['_id']}  records={company['records']}  "
            f"entities={company['entities']}"
        )


def print_records(query: Q, limit: int = None):
    records = TaskEventsToDelete.objects(query).order_by("created")
    if limit:
        records = records.limit(limit)
    print()
    for record in records:
        print(
            f"  {record.id}  company={record.company}  status={record.status}  "
            f"retries={record.retry_count}  created={record.created}"
        )
        print(f"      {'models' if record.model else 'tasks'}: {record.entity_ids}")
        if not record.collect_urls:
            print("      events only, the event files are not to be deleted")
        if record.es_task_ids:
            print(f"      ES tasks: {record.es_task_ids}")
        if record.last_failure_reason:
            print(f"      last failure: {record.last_failure_reason}")


def report(requeue: bool, limit: int, show_all: bool):
    query = stuck_records_query()
    total = TaskEventsToDelete.objects(query).count()
    if not total:
        print("No stuck events deletions")
        return

    print_summary(query)
    if show_all:
        print_records(query)
    elif limit > 0:
        print_records(query, limit=limit)
        if total > limit:
            print(f"\n  ... the oldest {limit} of {total}, run with --all to see them all")

    if not requeue:
        print("\nRun with --requeue to put them back in the queue")
        return

    requeued = requeue_records(query)
    print(f"\nRequeued {requeued} record(s) at {datetime.utcnow()}")


def parse_args() -> dict:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument(
        "--requeue",
        "-r",
        help="Reset all the stuck records so that the service picks them up again. "
        "Deal with the reason first, otherwise they will fail the same way",
        action="store_true",
    )
    parser.add_argument(
        "--limit",
        "-l",
        help="How many of the oldest records to print after the summary (default 20, "
        "0 prints the summary only)",
        type=int,
        default=20,
    )
    parser.add_argument(
        "--all",
        "-a",
        help="Print every stuck record",
        action="store_true",
        dest="show_all",
    )
    args = parser.parse_args()
    if args.limit < 0:
        parser.error("--limit must be 0 or more")
    return {"requeue": args.requeue, "limit": args.limit, "show_all": args.show_all}


def main(requeue: bool = False, limit: int = 20, show_all: bool = False):
    db.initialize()
    report(requeue=requeue, limit=limit, show_all=show_all)


if __name__ == "__main__":
    main(**parse_args())
