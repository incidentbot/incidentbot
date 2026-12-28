"""Remembers answers from the chat platform for a short while."""

import threading
import time
from collections.abc import Callable
from typing import Any


class Cache:
    """Remembers answers briefly. Failures are never remembered."""

    def __init__(self, seconds: float) -> None:
        self._seconds = seconds
        self._items: dict[Any, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: Any, load: Callable[[], Any], fresh: bool = False) -> Any:
        with self._lock:
            known = self._items.get(key)
        if known and not fresh and time.monotonic() - known[0] < self._seconds:
            return known[1]
        value = load()
        if value is None:
            return None  # it may exist a moment from now
        with self._lock:
            if len(self._items) > 5000:
                self._items.clear()
            self._items[key] = (time.monotonic(), value)
        return value

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
