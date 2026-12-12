"""Помощники ожидания и повторов (без фиксированных пауз в тестах)."""

from __future__ import annotations

import functools
import logging
import time
from collections.abc import Callable
from typing import Literal, ParamSpec, TypeVar

from storage_qa_framework.exceptions import WaitTimeout

T = TypeVar("T")
P = ParamSpec("P")
LOG = logging.getLogger(__name__)


def wait_until(
    predicate: Callable[[], T | Literal[False] | None],
    *,
    timeout: float,
    interval: float = 0.5,
    description: str = "condition",
    swallow: tuple[type[BaseException], ...] = (),
) -> T:
    """Опрашивает *predicate*, пока он не вернёт истинное значение; возвращает это значение.

    Исключения из *swallow* считаются «ещё не готово» (полезно, пока сервис
    перезапускается); последнее из них прицепляется к :class:`WaitTimeout`.
    """
    deadline = time.monotonic() + timeout
    last_exc: BaseException | None = None
    while True:
        try:
            value = predicate()
            if value:
                return value
        except swallow as exc:
            last_exc = exc
        if time.monotonic() >= deadline:
            raise WaitTimeout(f"timed out after {timeout:.0f}s waiting for {description}") from last_exc
        time.sleep(interval)


def retry(
    *,
    attempts: int = 3,
    delay: float = 1.0,
    backoff: float = 2.0,
    exceptions: tuple[type[BaseException], ...] = (Exception,),
) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """Декоратор повторов с экспоненциальной задержкой для идемпотентных операций."""

    def decorator(fn: Callable[P, T]) -> Callable[P, T]:
        @functools.wraps(fn)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            wait = delay
            for attempt in range(1, attempts + 1):
                try:
                    return fn(*args, **kwargs)
                except exceptions as exc:
                    if attempt == attempts:
                        raise
                    LOG.warning("%s failed (attempt %d/%d): %s - retrying in %.1fs",
                                fn.__name__, attempt, attempts, exc, wait)
                    time.sleep(wait)
                    wait *= backoff
            raise AssertionError("unreachable")

        return wrapper

    return decorator
