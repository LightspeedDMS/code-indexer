# ^ why request-local memo, not the shared cache; shadow mode, bypass and over-cap keys skip the cache => k sends per omni request; #1148 #2386
from __future__ import annotations

import contextlib
import contextvars
import threading
from concurrent.futures import Future
from typing import Callable, Dict, Hashable, Iterator, Optional, Tuple, TypeVar

_T = TypeVar("_T")

_CURRENT: contextvars.ContextVar[Optional["RequestEmbeddingMemo"]] = (
    contextvars.ContextVar("cidx_request_embedding_memo", default=None)
)


class RequestEmbeddingMemo:
    def __init__(self, no_embedding_cache_shortcut: bool = False) -> None:
        # ^ invariant the caller's cache bypass reaches every embedding leg of the request; #1108
        self.no_embedding_cache_shortcut = no_embedding_cache_shortcut
        self._lock = threading.Lock()
        self._entries: Dict[Hashable, Future] = {}

    def get_or_compute(
        self, key: Hashable, compute: Callable[[], _T]
    ) -> Tuple[_T, bool]:
        with self._lock:
            existing = self._entries.get(key)
            if existing is None:
                owned: Future = Future()
                self._entries[key] = owned
        if existing is not None:
            return existing.result(), True
        try:
            result = compute()
        except BaseException as exc:
            # ^ invariant failed entry kept => later targets re-raise it, no second provider attempt; test:test_failed_send_is_not_retried_within_the_request
            owned.set_exception(exc)
            raise
        owned.set_result(result)
        return result, False


def current_request_embedding_memo() -> Optional[RequestEmbeddingMemo]:
    return _CURRENT.get()


@contextlib.contextmanager
def request_embedding_memo(
    *, no_embedding_cache_shortcut: bool = False
) -> Iterator[RequestEmbeddingMemo]:
    memo = RequestEmbeddingMemo(no_embedding_cache_shortcut)
    token = _CURRENT.set(memo)
    try:
        yield memo
    finally:
        _CURRENT.reset(token)
