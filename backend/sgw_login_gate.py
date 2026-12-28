"""Shared backoff when ShopGoodwill blocks scripted login.

The API process and sniper workers all import this. State lives in one file so
a 403 on SignIn/Login stops every process from retrying immediately.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from typing import Optional

BLOCKED_MESSAGE = (
    "ShopGoodwill blocked the login. Connecting, Favorites, and sniping "
    "will fail until that lifts. We will recheck later."
)

_DEFAULT_BACKOFF_SECONDS = 30 * 60
_STATE_PATH = os.getenv(
    "SGW_LOGIN_GATE_PATH",
    os.path.join(os.path.dirname(__file__), "sgw_login_gate.json"),
)


class SgwLoginBlocked(Exception):
    """Raised when ShopGoodwill refused the login or a backoff is still active."""


def backoff_seconds() -> int:
    raw = os.getenv("SGW_LOGIN_BACKOFF_SECONDS", str(_DEFAULT_BACKOFF_SECONDS))
    try:
        return max(60, int(raw))
    except ValueError:
        return _DEFAULT_BACKOFF_SECONDS


def _lock_path() -> str:
    return _STATE_PATH + ".lock"


def _read_unlocked() -> dict:
    try:
        with open(_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_unlocked(data: dict) -> None:
    tmp = _STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, _STATE_PATH)


def _with_lock(fn):
    directory = os.path.dirname(_STATE_PATH)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(_lock_path(), "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            return fn()
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def blocked_until() -> float:
    def _read():
        try:
            return float(_read_unlocked().get("blocked_until") or 0)
        except (TypeError, ValueError):
            return 0.0

    return float(_with_lock(_read))


def is_blocked(now: Optional[float] = None) -> bool:
    return (now if now is not None else time.time()) < blocked_until()


def raise_if_blocked() -> None:
    if is_blocked():
        raise SgwLoginBlocked(BLOCKED_MESSAGE)


def record_blocked() -> None:
    def _write():
        until = time.time() + backoff_seconds()
        _write_unlocked({"blocked_until": until, "updated_at": time.time()})

    _with_lock(_write)


def record_ok() -> None:
    def _clear():
        try:
            os.remove(_STATE_PATH)
        except FileNotFoundError:
            pass

    _with_lock(_clear)


def is_blocked_error(exc: BaseException) -> bool:
    if isinstance(exc, SgwLoginBlocked):
        return True
    msg = str(exc).lower()
    return "blocked the login" in msg or (
        "403" in msg and "signin/login" in msg
    )
