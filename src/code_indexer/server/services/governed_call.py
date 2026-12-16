"""Shared governed embedding call helper (Bug #1078).

Consolidates the duplicated
    execute_with_backoff(lambda: governor.execute(budget, lambda: provider.get_embedding(...)))
pattern used by all 4 query-embedding serving sites:
  - search_service.py  (non-FilesystemVectorStore path)
  - handlers/search.py (_compute_memory_query_vector)
  - services/temporal/temporal_search_service.py
  - storage/filesystem_vector_store.py (generate_embedding inner fn)

Reranking (reranking.py _attempt_provider_rerank) is intentionally NOT here —
it calls client.rerank(), a different operation on a different client type.

The test at tests/integration/test_provider_governor_real_concurrency_1078.py
uses this function directly to exercise the real Voyage HTTP path under a 20-
thread simultaneous burst and assert the governor caps in-flight to K=8.

Story #1105: coalesced_query_embedding now wraps a QueryEmbeddingCache (when
wired by lifespan) to short-circuit provider calls on cache HITs (on-mode) or
collect shadow measurements without altering the live path (shadow-mode).
"""

import dataclasses
import logging
import random
import struct
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple, cast

from code_indexer.server.services.coalescer_registry import (
    _digest_for_provider,
    get_coalescer_registry,
    is_fallback_digest,
)
from code_indexer.server.services.config_service import get_config_service
from code_indexer.server.services.request_embedding_memo import (
    current_request_embedding_memo,
)
from code_indexer.server.services.embed_event_decision_table import (
    decide_role_and_outcome,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Issue #1159: EmbeddingCacheMetadata — cache telemetry returned with vector
# ---------------------------------------------------------------------------


@dataclass
class EmbeddingCacheMetadata:
    """Cache telemetry for one embedding call, returned alongside the vector.

    Fields are all-None when the cache was absent, disabled, or mode=off.
    When the cache was consulted:
      key_found: True on HIT, False on MISS or bypass.
      cache_mode: "on", "shadow", or "off" (from cache.mode_for()).
      provider_latency_ms: wall-clock ms for the live provider call (MISS only;
          None on HIT since no provider call was made).
    """

    key_found: Optional[bool] = None
    cache_mode: Optional[str] = None
    provider_latency_ms: Optional[int] = None

    # Story #1293 (Epic #1288): enriched fields driving the shared
    # emit_embed_event() helper (Algorithm 3). All default to None.
    # provider/model/config_digest: identify which provider config served
    #   this call.
    # outcome/role/live_batch_id: the Story #1293 (path x outcome) ->
    #   (role, live_batch_id) decision table result (see
    #   embed_event_decision_table.py). Populated deterministically by
    #   governed_call.py's own Path B (no-coalescer) constructions in S1a;
    #   Path A (coalescer.submit()) constructions stay None until Story
    #   #1293 S1b wires the owner/joiner distinction (embedding_coalescer.py).
    # embed_key/long_key: the cache key used for this call (and whether it
    #   exceeded the 256-char normalized-query cap).
    # shadow_cosine: populated by shadow-mode audit comparisons (future).
    provider: Optional[str] = None
    model: Optional[str] = None
    config_digest: Optional[str] = None
    outcome: Optional[str] = None
    role: Optional[str] = None
    live_batch_id: Optional[str] = None
    embed_key: Optional[str] = None
    long_key: Optional[bool] = None
    shadow_cosine: Optional[float] = None
    # Bug #2112: this search did not consult the cache although the coalescer
    # resolved a mode for it -- the caller bypassed the read
    # (no_embedding_cache_shortcut) or the query had no cache key (over the
    # normalized-length cap). Only the search event log reads it; the
    # embed-event emitter keeps reporting cache_mode/key_found as resolved.
    cache_not_consulted: bool = False
    # ^ invariant memo reuse => no provider call and no cache read; no cache read => never a cache hit; #2386
    request_memo_reuse: bool = False

    @property
    def cache_consulted(self) -> bool:
        """Whether this search consulted the query-embedding cache."""
        return not self.cache_not_consulted and self.cache_mode is not None

    @property
    def search_event_cache_mode(self) -> Optional[str]:
        """The cache mode a search event row records: None when the cache was
        not consulted, exactly as the direct path reports "no cache"."""
        return self.cache_mode if self.cache_consulted else None

    @property
    def search_event_cache_hit(self) -> Optional[bool]:
        """The cache hit a search event row records: None when the cache was
        not consulted (a hit or miss only means something for a consulted
        cache)."""
        return self.key_found if self.cache_consulted else None


# Seconds to wait for a governor slot — shared across all 4 embedding sites.
# 30 s is well within the 60 s caller timeout and absorbs momentary bursts.
_GOVERNOR_ACQUIRE_TIMEOUT_SECS: float = 30.0

# ---------------------------------------------------------------------------
# Story #1105: process-level QueryEmbeddingCache accessor
# ---------------------------------------------------------------------------
# The cache is wired by lifespan startup (server mode only).  CLI / daemon
# paths never set it so the accessor returns None there — the same "absent =
# first-class documented branch" pattern used by get_coalescer_registry().

_query_embedding_cache: Any = None


def get_query_embedding_cache() -> Any:
    """Return the process-level QueryEmbeddingCache, or None (CLI / pre-lifespan).

    None is the CLI/solo path — coalesced_query_embedding treats it as "no
    cache, delegate to _compute_live" (Messi #2 anti-fallback: explicit branch,
    not a silent default).
    """
    return _query_embedding_cache


def set_query_embedding_cache(cache: Any) -> None:
    """Install the process-level cache (called once in lifespan startup)."""
    global _query_embedding_cache
    _query_embedding_cache = cache


def clear_query_embedding_cache() -> None:
    """Clear the process-level cache (lifespan shutdown / test isolation)."""
    global _query_embedding_cache
    _query_embedding_cache = None


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _get_embedding_budget(provider: Any) -> str:
    """Map an embedding provider instance to its governor EMBED-lane key.

    Story #1079 Phase B+C: the governor is now 4-lane. Embedding calls route to
    the ``:embed`` lane of the provider:
      - "cohere:embed" for CohereEmbeddingProvider instances,
      - "voyage:embed" for everything else (VoyageAIClient and any future
        Voyage-backed providers).
    Rerank calls use the ``:rerank`` lanes (see mcp/reranking.py).
    """
    from code_indexer.services.cohere_embedding import CohereEmbeddingProvider

    return (
        "cohere:embed"
        if isinstance(provider, CohereEmbeddingProvider)
        else "voyage:embed"
    )


def governed_query_embedding(
    provider: Any,
    text: str,
    *,
    embedding_purpose: Optional[str] = "query",
    acquire_timeout: float = _GOVERNOR_ACQUIRE_TIMEOUT_SECS,
) -> List[float]:
    """Gate one query-embedding HTTP call through the concurrency governor.

    Wraps the canonical serving-path call:
        execute_with_backoff(
            lambda: governor.execute(
                budget,
                lambda: provider.get_embedding(text, embedding_purpose=...),
                acquire_timeout=...,
            )
        )

    The governor semaphore caps concurrent in-flight calls at K per budget.
    The execute_with_backoff wrapper handles HTTP 429 retries OUTSIDE the
    held slot so other callers can use the freed slot during backoff sleep.

    Args:
        provider: Any EmbeddingProvider (VoyageAIClient, CohereEmbeddingProvider, …).
        text: Query text to embed.
        embedding_purpose: Passed through to provider.get_embedding().
            Default "query" for all serving-path callers.
        acquire_timeout: Seconds to wait for a governor slot.

    Returns:
        List[float] embedding vector.

    Raises:
        GovernorBusyError: acquire_timeout elapsed with no slot available.
        ProviderSinbinnedError: provider budget is sinbinned.
        ProviderRateLimitedError: all retry attempts exhausted (429).
        Any other exception raised by provider.get_embedding().
    """
    from code_indexer.server.services.provider_concurrency_governor import (
        ProviderConcurrencyGovernor,
    )
    from code_indexer.services.provider_backoff import execute_with_backoff

    budget = _get_embedding_budget(provider)
    governor = ProviderConcurrencyGovernor.get_instance()

    return execute_with_backoff(  # type: ignore[no-any-return]
        lambda: governor.execute(
            budget,
            lambda: provider.get_embedding(text, embedding_purpose=embedding_purpose),
            acquire_timeout=acquire_timeout,
        )
    )


def _compute_live(
    provider: Any,
    text: str,
    embedding_purpose: Optional[str] = "query",
    acquire_timeout: float = _GOVERNOR_ACQUIRE_TIMEOUT_SECS,
) -> List[float]:
    """Execute the live embedding path (coalescer or direct governed call).

    This is the verbatim body that ``coalesced_query_embedding`` previously
    contained: registry-absent / kill-switch / lane-absent / coalesced branches
    are all here.  Extracted so the cache wrap in ``coalesced_query_embedding``
    can call it explicitly and tests can spy / stub it.

    Args:
        provider: Any EmbeddingProvider.
        text: Query text to embed.
        embedding_purpose: Passed through to provider / coalescer.
        acquire_timeout: Governor slot wait timeout.

    Returns:
        List[float] embedding vector from the live provider path.
    """

    def _direct() -> List[float]:
        return governed_query_embedding(
            provider,
            text,
            embedding_purpose=embedding_purpose,
            acquire_timeout=acquire_timeout,
        )

    registry = get_coalescer_registry()
    if registry is None:
        logger.debug("coalesced_query_embedding: no registry -> direct governed call")
        return _direct()

    try:
        coalesce_enabled = bool(get_config_service().get_config().coalesce_enabled)
    except Exception as exc:  # noqa: BLE001 — config read is best-effort here
        logger.warning(
            "coalesced_query_embedding: could not read coalesce_enabled (%s); "
            "delegating to direct governed call",
            exc,
        )
        coalesce_enabled = False

    if not coalesce_enabled:
        logger.debug("coalesced_query_embedding: coalesce disabled -> direct call")
        return _direct()

    lane = _get_embedding_budget(provider)

    # Bug #1112: use digest-keyed get_or_create so each per-repo provider config
    # gets its own coalescer (not a stale default-config one). Fail-open: any
    # digest/registry error falls through to the direct governed call.
    try:
        digest = _digest_for_provider(provider)
        coalescer = registry.get_or_create(lane, digest, provider)
    except Exception as exc:  # noqa: BLE001 — registry errors must never break queries
        logger.debug(
            "coalesced_query_embedding: get_or_create error (%s) -> direct call", exc
        )
        return _direct()

    if coalescer is None:
        logger.debug(
            "coalesced_query_embedding: no coalescer for lane=%s (cap exceeded) -> direct call",
            lane,
        )
        return _direct()

    logger.debug(
        "coalesced_query_embedding: coalescing on lane=%s digest=%s", lane, digest[:12]
    )
    vec, _ = coalescer.submit(text, embedding_purpose=embedding_purpose or "query")
    return cast(List[float], vec)


def _bytes_to_floats(blob: bytes) -> List[float]:
    """Decode float32 LE bytes back to a Python float list.

    Uses the same encoding that ``QueryEmbeddingCache.record_miss_or_shadow``
    writes (numpy ``<f4`` / struct ``<{n}f``).
    """
    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob))


def _audit_sample_rate_for(provider_name: str) -> float:
    """Return the per-provider audit sample rate, clamped to [0.0, 1.0].

    Story #1110 (S6): live read of the QueryEmbeddingCacheConfig fields:
      - "cohere" -> query_embedding_cache_cohere_audit_sample_rate
      - everything else -> query_embedding_cache_voyage_audit_sample_rate

    Fail-open: any config/attr error returns 0.0 (audit disabled).

    Args:
        provider_name: e.g. "voyage-ai" or "cohere".

    Returns:
        float in [0.0, 1.0].
    """
    try:
        qec_cfg = get_config_service().get_config().query_embedding_cache_config
        if qec_cfg is None:
            return 0.0
        if provider_name == "cohere":
            rate = float(qec_cfg.query_embedding_cache_cohere_audit_sample_rate)
        else:
            rate = float(qec_cfg.query_embedding_cache_voyage_audit_sample_rate)
        return max(0.0, min(1.0, rate))
    except Exception as exc:  # noqa: BLE001 — telemetry must never break query path
        logger.debug(
            "_audit_sample_rate_for(%s): config read failed (%s) -> 0.0",
            provider_name,
            exc,
        )
        return 0.0


def _serve_with_cache(
    cache: Any,
    provider_name: str,
    cache_key: str,
    qualifier: Any,
    live_fn: Callable[[], List[float]],
    *,
    audit_ctx: Optional[Dict[str, Any]] = None,
) -> Tuple[List[float], EmbeddingCacheMetadata]:
    """Apply the Story #1105 cache policy for one embedding request.

    Called only when the cache is enabled for *provider_name* and mode != "off".

    Modes:
      on     — HIT skips live_fn entirely; MISS calls live_fn then upserts.
      shadow — ALWAYS calls live_fn; HIT touches last_used; MISS upserts.
               Returns the LIVE vector in both shadow sub-cases.

    All cache operations are fail-open (the service swallows DB errors).

    Story #1295 (Epic #1288 final): the `metrics` (QueryEmbeddingCacheMetrics)
    parameter that used to live here was deleted -- hit/miss/shadow_cosine
    push-recording is retired. The durable record of every decision made in
    this function already flows through the caller's EmbeddingCacheMetadata ->
    emit_embed_event() (Story #1293) into search_embed_event; OTEL is now
    re-sourced from that table (embedding_cache_otel_metrics.py), so no
    parallel in-memory tally is needed here.

    Story #1110 (S6): accepts optional `audit_ctx` (Dict[str, Any]).
      - On a cache HIT (on-mode or shadow-mode), if audit_ctx is not None and the
        per-provider audit_sample_rate > 0.0 and random.random() < rate, the dict
        is populated with audit sampling data (fail-open: errors never propagate).
      - on-mode HIT:   {"sampled": True, "mode": "on", "provider": ...,
                         "cached_blob": <bytes>}  (NO live_vec; Chunk B re-embeds)
      - shadow HIT:    {"sampled": True, "mode": "shadow", "provider": ...,
                         "cached_blob": <bytes>, "live_vec": <list>}
      - Misses and non-sampled HITs leave audit_ctx untouched (empty dict).
      - audit_ctx=None (default) is a documented no-op; all existing callers unaffected.

    Args:
        cache: QueryEmbeddingCache instance.
        provider_name: e.g. "voyage-ai".
        cache_key: String key of the form ``s:<config-digest>:<normalized-query>``
            from build_key(text) (Story #1149).
        qualifier: CacheQualifier named-tuple.
        live_fn: Zero-arg callable that produces the live embedding vector.
        audit_ctx: Optional mutable dict; populated on sampled HITs. Default None.

    Returns:
        List[float] — cached vector (on-mode HIT) or live vector (all other paths).
    """
    mode: str = cache.mode_for(provider_name)

    if mode == "on":
        cached_blob: Optional[bytes] = cache.lookup(cache_key, qualifier)
        if cached_blob is not None:
            # Validate blob dimension before decode (fail-open: corrupt row -> MISS).
            expected_bytes = qualifier.dimension * 4
            blob_is_valid = len(cached_blob) == expected_bytes
            if blob_is_valid:
                try:
                    decoded_vec: List[float] = _bytes_to_floats(cached_blob)
                except struct.error as exc:
                    blob_is_valid = False
                    logger.warning(
                        "coalesced_query_embedding: corrupt cache blob (struct.error) "
                        "provider=%s dim=%d blob_len=%d — treating as MISS: %s",
                        provider_name,
                        qualifier.dimension,
                        len(cached_blob),
                        exc,
                    )
            else:
                logger.warning(
                    "coalesced_query_embedding: corrupt cache blob dimension mismatch "
                    "provider=%s expected_bytes=%d actual_bytes=%d — treating as MISS",
                    provider_name,
                    expected_bytes,
                    len(cached_blob),
                )

            if blob_is_valid:
                logger.debug(
                    "coalesced_query_embedding: cache HIT (mode=on, provider=%s)",
                    provider_name,
                )
                cache.record_hit(cache_key, qualifier)
                # Story #1110 (S6): populate audit_ctx on sampled on-mode HITs.
                if audit_ctx is not None:
                    try:
                        rate = _audit_sample_rate_for(provider_name)
                        if rate > 0.0 and random.random() < rate:
                            audit_ctx["sampled"] = True
                            audit_ctx["mode"] = mode
                            audit_ctx["provider"] = provider_name
                            audit_ctx["cached_blob"] = cached_blob
                            # No live_vec: Chunk B re-embeds from the cache
                    except Exception as exc:  # noqa: BLE001
                        logger.debug(
                            "_serve_with_cache: audit_ctx population failed (on-mode): %s",
                            exc,
                        )
                _outcome, _role = decide_role_and_outcome(
                    cache_hit=True, cache_mode=mode
                )
                return decoded_vec, EmbeddingCacheMetadata(
                    key_found=True,
                    cache_mode=mode,
                    provider=provider_name,
                    embed_key=cache_key,
                    outcome=_outcome,
                    role=_role,
                )

        # MISS (or corrupt blob treated as MISS)
        logger.debug(
            "coalesced_query_embedding: cache MISS (mode=on, provider=%s)",
            provider_name,
        )
        _t0 = time.monotonic()
        live_vec: List[float] = live_fn()
        _latency_ms = int((time.monotonic() - _t0) * 1000)
        cache.record_miss_or_shadow(cache_key, qualifier, live_vec)
        _outcome, _role = decide_role_and_outcome(cache_hit=False, cache_mode=mode)
        return live_vec, EmbeddingCacheMetadata(
            key_found=False,
            cache_mode=mode,
            provider_latency_ms=_latency_ms,
            provider=provider_name,
            embed_key=cache_key,
            outcome=_outcome,
            role=_role,
        )

    # shadow (or any unrecognised mode treated as shadow per cache.mode_for default)
    _t0_shadow = time.monotonic()
    live_vec = live_fn()
    _shadow_latency_ms = int((time.monotonic() - _t0_shadow) * 1000)

    shadow_blob: Optional[bytes] = cache.lookup(cache_key, qualifier)
    if shadow_blob is not None:
        logger.debug(
            "coalesced_query_embedding: shadow HIT (provider=%s) -> touch_last_used",
            provider_name,
        )
        cache.record_hit(cache_key, qualifier)
        # Story #1110 (S6): populate audit_ctx on sampled shadow HITs.
        if audit_ctx is not None:
            try:
                rate = _audit_sample_rate_for(provider_name)
                if rate > 0.0 and random.random() < rate:
                    audit_ctx["sampled"] = True
                    audit_ctx["mode"] = mode
                    audit_ctx["provider"] = provider_name
                    audit_ctx["cached_blob"] = shadow_blob
                    audit_ctx["live_vec"] = live_vec
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "_serve_with_cache: audit_ctx population failed (shadow-mode): %s",
                    exc,
                )
        _outcome, _role = decide_role_and_outcome(cache_hit=True, cache_mode=mode)
        return live_vec, EmbeddingCacheMetadata(
            key_found=True,
            cache_mode=mode,
            provider_latency_ms=_shadow_latency_ms,
            provider=provider_name,
            embed_key=cache_key,
            outcome=_outcome,
            role=_role,
        )
    else:
        logger.debug(
            "coalesced_query_embedding: shadow MISS (provider=%s) -> record_miss",
            provider_name,
        )
        cache.record_miss_or_shadow(cache_key, qualifier, live_vec)
        _outcome, _role = decide_role_and_outcome(cache_hit=False, cache_mode=mode)
        return live_vec, EmbeddingCacheMetadata(
            key_found=False,
            cache_mode=mode,
            provider_latency_ms=_shadow_latency_ms,
            provider=provider_name,
            embed_key=cache_key,
            outcome=_outcome,
            role=_role,
        )


def _request_memo_key(
    provider: Any, text: str, embedding_purpose: Optional[str]
) -> Optional[Tuple[str, str, str, Any]]:
    if embedding_purpose != "query":
        return None
    digest = _digest_for_provider(provider)
    if is_fallback_digest(digest):
        return None
    dimension = getattr(getattr(provider, "config", None), "default_dimension", None)
    return (text, embedding_purpose, digest, dimension)


def coalesced_query_embedding(
    provider: Any,
    text: str,
    *,
    embedding_purpose: Optional[str] = "query",
    acquire_timeout: float = _GOVERNOR_ACQUIRE_TIMEOUT_SECS,
    no_embedding_cache_shortcut: bool = False,
    audit_ctx: Optional[Dict[str, Any]] = None,
) -> Tuple[List[float], EmbeddingCacheMetadata]:
    # ^ perf one send per provider config per request; see request_embedding_memo.py; #2386
    def _embed() -> Tuple[List[float], EmbeddingCacheMetadata]:
        return _coalesced_query_embedding_unmemoized(
            provider,
            text,
            embedding_purpose=embedding_purpose,
            acquire_timeout=acquire_timeout,
            no_embedding_cache_shortcut=no_embedding_cache_shortcut,
            audit_ctx=audit_ctx,
        )

    memo = current_request_embedding_memo()
    key = None if memo is None else _request_memo_key(provider, text, embedding_purpose)
    if memo is None or key is None:
        return _embed()
    (vector, meta), reused = memo.get_or_compute(key, _embed)
    if not reused:
        return vector, meta
    return vector, dataclasses.replace(
        meta, cache_not_consulted=True, request_memo_reuse=True
    )


def _coalesced_query_embedding_unmemoized(
    provider: Any,
    text: str,
    *,
    embedding_purpose: Optional[str] = "query",
    acquire_timeout: float = _GOVERNOR_ACQUIRE_TIMEOUT_SECS,
    no_embedding_cache_shortcut: bool = False,
    audit_ctx: Optional[Dict[str, Any]] = None,
) -> Tuple[List[float], EmbeddingCacheMetadata]:
    """Server-gated entry point for a single query embedding (Story #1079 Phase E).

    Story #1147 sub-task 3c: this function is now a THIN SHIM.  The cache
    logic has been relocated into the coalescer's submit() (Stories 3a/3b/3d).
    There are now exactly two live paths:

    Path A — coalescer present (server mode, registry wired, kill-switch on):
        Delegate directly to coalescer.submit(text, embedding_purpose, …).
        The coalescer owns the full cache check (lock-free pre-enqueue in
        submit()), live embedding, and post-dispatch cache write.
        _serve_with_cache is NOT called on this path.

    Path B — no coalescer (CLI/solo, kill-switch off, cap exceeded, …):
        Cache check runs HERE via _serve_with_cache whose live_fn is a direct
        governed_query_embedding call.  So the cache stays in play even on
        the direct path (on-mode HIT skips the provider; MISS writes).

    Cache-absent / disabled / mode-off:
        Both paths fall through to _compute_live (no cache consulted).

    Story #1108 (S4): no_embedding_cache_shortcut bypasses the cache READ when
    True.  On Path A it is forwarded to coalescer.submit(); on Path B it is
    handled by the bypass branch before _serve_with_cache.

    Story #1110 (S6): audit_ctx is forwarded to coalescer.submit() (Path A) or
    to _serve_with_cache (Path B).  Default None is a documented no-op.

    The 4 query sites call this (swapping only the function name).  ALL gating
    lives here so call sites are identical on CLI and server.
    """

    def _direct_live() -> List[float]:
        """Direct governed call — used as live_fn for the no-coalescer path."""
        return governed_query_embedding(
            provider,
            text,
            embedding_purpose=embedding_purpose,
            acquire_timeout=acquire_timeout,
        )

    cache = get_query_embedding_cache()

    # ------------------------------------------------------------------
    # Step 1: cache gating (same for both paths)
    # ------------------------------------------------------------------
    if cache is not None:
        provider_name: str = provider.get_provider_name()

        if not cache.enabled_for(provider_name):
            logger.debug(
                "coalesced_query_embedding: cache disabled for %s -> live",
                provider_name,
            )
            cache = None  # treat as absent — fall through to _compute_live

        elif cache.mode_for(provider_name) == "off":
            logger.debug(
                "coalesced_query_embedding: cache mode=off for %s -> live",
                provider_name,
            )
            cache = None  # treat as absent

        else:
            # Build cache key; guard long-key (> 256 chars after normalization).
            config_digest: str = _digest_for_provider(provider)
            cache_key_opt: Optional[str] = cache.build_key_for_provider(
                text, provider_name, config_digest=config_digest
            )
            if cache_key_opt is None:
                logger.debug(
                    "coalesced_query_embedding: normalized query exceeds 256-char cap "
                    "for %s -> live (long_key)",
                    provider_name,
                )
                cache = None  # fall through to _compute_live

    # ------------------------------------------------------------------
    # Step 2: route to coalescer (Path A) or direct (Path B)
    # ------------------------------------------------------------------

    # Attempt to get a coalescer (same logic as the old _compute_live inner path).
    registry = get_coalescer_registry()
    coalescer = None
    if registry is not None:
        try:
            coalesce_enabled = bool(get_config_service().get_config().coalesce_enabled)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "coalesced_query_embedding: could not read coalesce_enabled (%s); "
                "falling back to direct governed call",
                exc,
            )
            coalesce_enabled = False

        if coalesce_enabled:
            lane = _get_embedding_budget(provider)
            try:
                coalescer = registry.get_or_create(
                    lane, _digest_for_provider(provider), provider
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "coalesced_query_embedding: get_or_create error (%s) -> direct call",
                    exc,
                )
                coalescer = None
            if coalescer is None:
                logger.debug(
                    "coalesced_query_embedding: no coalescer for lane=%s "
                    "(cap exceeded) -> direct call",
                    lane,
                )

    if coalescer is not None:
        # ----------------------------------------------------------
        # PATH A: coalescer present — delegate entirely to submit().
        # submit() owns the cache check (3b lock-free pre-enqueue),
        # live embedding, and post-dispatch cache write.
        # _serve_with_cache is NOT invoked on this path.
        # Issue #1159: submit() now returns (vec, EmbeddingCacheMetadata)
        # so real cache telemetry propagates to callers.
        # ----------------------------------------------------------
        logger.debug(
            "coalesced_query_embedding: delegating to coalescer.submit (Path A)"
        )
        vec, meta = coalescer.submit(
            text,
            embedding_purpose or "query",
            no_embedding_cache_shortcut=no_embedding_cache_shortcut,
            audit_ctx=audit_ctx,
        )
        if no_embedding_cache_shortcut or meta.embed_key is None:
            # Bug #2112: the coalescer reports the cache mode (and, in shadow
            # mode, key_found) it resolved even for a bypassed entry or a
            # query with no cache key; mark "not consulted" on a copy so the
            # search event log records neither a hit nor a miss (embed-event
            # fields unchanged).
            meta = dataclasses.replace(meta, cache_not_consulted=True)
        return cast(List[float], vec), meta

    # ----------------------------------------------------------
    # PATH B: no coalescer — direct governed call.
    # Cache (if active) is still consulted via _serve_with_cache
    # so on-mode HITs skip the provider and MISSes write to cache.
    # ----------------------------------------------------------
    if cache is None:
        # Cache absent/disabled/off — go straight to direct governed call.
        logger.debug(
            "coalesced_query_embedding: no coalescer, no cache -> direct governed call"
        )
        _outcome, _role = decide_role_and_outcome(cache_hit=None, cache_mode=None)
        return _direct_live(), EmbeddingCacheMetadata(
            provider=provider.get_provider_name(),
            config_digest=_digest_for_provider(provider),
            outcome=_outcome,
            role=_role,
        )

    # Cache active, no coalescer: _serve_with_cache with governed_query_embedding
    # as the live_fn (bypass handled before the _serve_with_cache call).
    if no_embedding_cache_shortcut:
        logger.debug(
            "coalesced_query_embedding: bypass=True, direct path -> skip read, live"
        )
        live_vec: List[float] = _direct_live()
        # cache, cache_key_opt, qualifier are always set here (cache is not None)
        cache.record_miss_or_shadow(cache_key_opt, cache.qualifier(provider), live_vec)  # type: ignore[arg-type]
        _outcome, _role = decide_role_and_outcome(
            cache_hit=None, cache_mode=None, bypass=True
        )
        return live_vec, EmbeddingCacheMetadata(
            key_found=False,
            provider=provider.get_provider_name(),
            embed_key=cache_key_opt,
            outcome=_outcome,
            role=_role,
        )

    logger.debug(
        "coalesced_query_embedding: no coalescer, cache active -> _serve_with_cache (Path B)"
    )
    return _serve_with_cache(
        cache,
        provider_name,  # type: ignore[possibly-undefined]
        cache_key_opt,  # type: ignore[arg-type]
        cache.qualifier(provider),
        _direct_live,
        audit_ctx=audit_ctx,
    )
