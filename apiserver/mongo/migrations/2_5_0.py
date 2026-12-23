import logging as log

from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import OperationFailure


def migrate_backend(db: Database):
    """
    Drop inefficient index on tasks since it was replaced by 2 more efficient ones
    """
    tasks: Collection = db["task"]
    try:
        tasks.drop_index("company_1_last_update_1_system_tags_1")
    except OperationFailure as ex:
        log.warning(f"Could not delete task index due to: {str(ex)}")
        pass