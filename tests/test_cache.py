from backend.cache import TTLCache


def test_entry_expires_after_ttl():
    now = [0.0]
    cache = TTLCache(ttl_seconds=10, clock=lambda: now[0])
    cache.set("k", "v")
    now[0] = 9.9
    assert cache.get("k") == "v"
    now[0] = 10
    assert cache.get("k") is None


def test_missing_key():
    assert TTLCache(10).get("nope") is None
