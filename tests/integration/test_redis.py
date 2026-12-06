"""RedisCache against a real Redis server (set TEST_REDIS_URL, e.g. redis://localhost:6379/15)."""

import os
import threading
import time

import pytest

from backend.core.cache import RedisCache
from backend.core.errors import LockNotAcquiredError

URL = os.environ.get("TEST_REDIS_URL")
pytestmark = [pytest.mark.redis, pytest.mark.skipif(not URL, reason="TEST_REDIS_URL not set")]


@pytest.fixture
def cache():
    c = RedisCache(URL, prefix=f"test-{os.getpid()}:")
    yield c


def test_get_set_ttl(cache):
    cache.set("k", "v", ttl_seconds=0.2)
    assert cache.get("k") == "v"
    time.sleep(0.3)
    assert cache.get("k") is None


def test_lock_excludes_other_threads(cache):
    acquired = []

    def contender():
        try:
            with cache.lock("job", ttl_seconds=5):
                acquired.append("other")
        except LockNotAcquiredError:
            acquired.append("refused")

    with cache.lock("job", ttl_seconds=5):
        t = threading.Thread(target=contender)
        t.start()
        t.join()
    assert acquired == ["refused"]
    with cache.lock("job"):
        pass


def test_expired_lock_not_released_by_old_owner(cache):
    with cache.lock("short", ttl_seconds=0.1):
        time.sleep(0.2)  # our lock expired ...
        with cache.lock("short", ttl_seconds=5):  # ... and someone else took it
            pass
    # leaving the outer block must not delete the (already released) newer lock
    assert cache.get("lock:short") is None
