# ^ security memory scope = golden repositories THIS execution answered (skipped, failed, budget-stopped excluded); never re-listed after the search; #2386
from __future__ import annotations

import contextlib
import contextvars
import threading
from typing import Callable, Iterator, List, Optional, Tuple

from code_indexer.server.services.cidx_meta_access.visibility import (
    UNRESOLVED_IDENTITY,
)
from code_indexer.server.services.repo_access_guard import normalize_repo_alias


class SearchedScope:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._names: List[str] = []

    def add(self, *identities: str) -> None:
        kept = [
            normalize_repo_alias(name)
            for name in identities
            if name and name != UNRESOLVED_IDENTITY
        ]
        with self._lock:
            self._names.extend(kept)

    def names(self) -> Tuple[str, ...]:
        with self._lock:
            return tuple(dict.fromkeys(self._names))


_CURRENT: contextvars.ContextVar[Optional[SearchedScope]] = contextvars.ContextVar(
    "cidx_searched_scope", default=None
)


@contextlib.contextmanager
def recording_searched_scope() -> Iterator[SearchedScope]:
    scope = SearchedScope()
    token = _CURRENT.set(scope)
    try:
        yield scope
    finally:
        _CURRENT.reset(token)


def note_searched(*identities: str) -> None:
    scope = _CURRENT.get()
    if scope is not None:
        scope.add(*identities)


def searched_identities() -> Tuple[str, ...]:
    scope = _CURRENT.get()
    return () if scope is None else scope.names()


SearchedIndexCheck = Callable[[], bool]


class TargetOutcome:
    def __init__(self) -> None:
        self.skipped = False
        self.searched_indexes: List[SearchedIndexCheck] = []


# ^ invariant one shared TargetOutcome object => a skip reported in a copied worker context still reaches the caller
_TARGET: contextvars.ContextVar[Optional[TargetOutcome]] = contextvars.ContextVar(
    "cidx_searched_target", default=None
)


@contextlib.contextmanager
def searching_target() -> Iterator[TargetOutcome]:
    outcome = TargetOutcome()
    token = _TARGET.set(outcome)
    try:
        yield outcome
    finally:
        _TARGET.reset(token)


def note_target_skipped() -> None:
    outcome = _TARGET.get()
    if outcome is not None:
        outcome.skipped = True


# ^ hazard an absent or unreadable index answers [] like an index without matches => the reader must run the noted check
def note_searched_index(can_answer: SearchedIndexCheck) -> None:
    outcome = _TARGET.get()
    if outcome is not None:
        outcome.searched_indexes.append(can_answer)


def note_searched_if_ran(outcome: TargetOutcome, *identities: str) -> None:
    if not outcome.skipped:
        note_searched(*identities)
