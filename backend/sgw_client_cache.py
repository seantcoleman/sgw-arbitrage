"""Reuse logged-in ShopGoodwill clients instead of signing in on every call."""

from __future__ import annotations

import threading
import time
from typing import Callable, Dict, Optional, Tuple

import shopgoodwill

_lock = threading.Lock()
_entries: Dict[str, Tuple[shopgoodwill.Shopgoodwill, float]] = {}
_key_locks: Dict[str, threading.Lock] = {}


def _key_lock(key: str) -> threading.Lock:
    with _lock:
        lock = _key_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _key_locks[key] = lock
        return lock


def _fresh(client: shopgoodwill.Shopgoodwill, expires_at: float) -> bool:
    return bool(getattr(client, "logged_in", False)) and time.time() < expires_at


def get_client(
    key: str, factory: Callable[[], shopgoodwill.Shopgoodwill]
) -> shopgoodwill.Shopgoodwill:
    with _lock:
        cached = _entries.get(key)
        if cached and _fresh(cached[0], cached[1]):
            return cached[0]

    with _key_lock(key):
        with _lock:
            cached = _entries.get(key)
            if cached and _fresh(cached[0], cached[1]):
                return cached[0]
        client = factory()
        expires_at = float(getattr(client, "session_expires_at", 0) or 0)
        if expires_at <= time.time():
            expires_at = time.time() + shopgoodwill.session_ttl_seconds()
        with _lock:
            _entries[key] = (client, expires_at)
        return client


def put(key: str, client: shopgoodwill.Shopgoodwill) -> None:
    expires_at = float(getattr(client, "session_expires_at", 0) or 0)
    if expires_at <= time.time():
        expires_at = time.time() + shopgoodwill.session_ttl_seconds()
    with _lock:
        _entries[key] = (client, expires_at)


def invalidate(key: str) -> None:
    with _lock:
        _entries.pop(key, None)


def clear() -> None:
    with _lock:
        _entries.clear()
