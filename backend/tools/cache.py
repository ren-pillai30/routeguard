from __future__ import annotations

from copy import deepcopy
from time import monotonic
from typing import Any, Hashable


CACHE_TTL_SECONDS = 300.0
MAX_CACHE_ENTRIES = 512
_CACHE: dict[Hashable, tuple[float, Any]] = {}


def get_cached(key: Hashable) -> Any | None:
    cached = _CACHE.get(key)
    if cached is None:
        return None
    expires_at, value = cached
    if expires_at <= monotonic():
        del _CACHE[key]
        return None
    return deepcopy(value)


def set_cached(key: Hashable, value: Any) -> None:
    now = monotonic()
    expired_keys = [
        cached_key
        for cached_key, (expires_at, _) in _CACHE.items()
        if expires_at <= now
    ]
    for cached_key in expired_keys:
        del _CACHE[cached_key]
    if key not in _CACHE and len(_CACHE) >= MAX_CACHE_ENTRIES:
        del _CACHE[next(iter(_CACHE))]
    _CACHE[key] = (now + CACHE_TTL_SECONDS, deepcopy(value))
