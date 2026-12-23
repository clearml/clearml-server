import os
import time
import uuid
from contextlib import contextmanager
from time import sleep

from apiserver.config_repo import config
from apiserver.redis_manager import redman

log = config.logger(__file__)
_redis = redman.connection("apiserver")

# Delete the lock key only if it still holds our own token. An operation that
# outlived the lock ttl must not release the lock that somebody else has
# already acquired in the meanwhile
_release_lock_lua = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""
_release_lock_script = None


def _get_release_lock_script():
    global _release_lock_script
    if _release_lock_script is None:
        _release_lock_script = _redis.register_script(_release_lock_lua)
    return _release_lock_script


@contextmanager
def distributed_lock(name: str, timeout: int, max_wait: int = 0):
    """
    Context manager that acquires a distributed lock on enter
    and releases it on exit. The has a ttl equal to timeout seconds
    If the lock can not be acquired for wait seconds (defaults to timeout * 2)
    then the exception is thrown
    """
    lock_name = f"dist_lock_{name}"
    start = time.time()
    max_wait = max_wait or timeout * 2
    token = f"{os.getpid()}-{uuid.uuid4().hex}"
    while _redis.set(lock_name, value=token, ex=timeout, nx=True) is None:
        sleep(0.1)
        if time.time() - start > max_wait:
            holder = _redis.get(lock_name)
            raise Exception(f"Could not acquire {name} lock for {max_wait} seconds. The lock is hold by {holder}")
    try:
        yield
    finally:
        try:
            _get_release_lock_script()(keys=[lock_name], args=[token])
        except Exception as ex:
            # the ttl releases the lock anyway, so there is no reason to fail
            # an operation that has already completed
            log.warning(f"Failed releasing {name} lock: {ex}")
