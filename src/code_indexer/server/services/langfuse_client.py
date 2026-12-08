"""
Langfuse Client Service for CIDX Server (Story #136).

Provides a wrapper around the Langfuse Python SDK with:
- Lazy initialization (SDK only imported/initialized when first used)
- Graceful disabled mode (all operations no-op when disabled)
- Thread-safe singleton pattern for SDK instance (double-check locking)
- Comprehensive error handling
- Trace, span, and scoring operations

Invariants: this module is the only code that hands data to the Langfuse
SDK, and no secret value leaves the process through it.
  - The SDK runs on a tracer provider of its own, so it exports only its own
    spans -- never the server's request or httpx spans.
  - Input, output and metadata are redacted by the SDK's own mask hook
    (_redact_sdk_data), which the SDK applies on every path that sets them.
  - The fields the SDK never masks (names, tags, session and user ids, score
    comments) go through _export_safe() here. Each field has exactly one
    redaction point, and both use the shared redact_secret_fields().
"""

import logging
import threading
from typing import Optional, Dict, Any

from code_indexer.server.utils.config_manager import LangfuseConfig
from code_indexer.utils.credential_redaction import redact_secret_fields

logger = logging.getLogger(__name__)


def _redact_sdk_data(*, data: Any, **kwargs: Dict[str, Any]) -> Any:
    """The SDK's mask hook: applied by the SDK to every input, output and
    metadata value before it is recorded."""
    return redact_secret_fields(data)


def _export_safe(**fields: Any) -> Dict[str, Any]:
    """Redact the fields the SDK's mask hook never sees (names, tags,
    session and user ids, score comments)."""
    return {name: redact_secret_fields(value) for name, value in fields.items()}


class _TraceObject:
    def __init__(self, trace_id: str, span: Any) -> None:
        self.id = trace_id
        self.trace_id = trace_id
        self.span = span


class LangfuseClient:
    """
    Wrapper around Langfuse Python SDK for research session tracing.

    Provides lazy initialization - the Langfuse SDK is only imported and
    initialized on first use. When disabled, all operations are no-ops.

    Thread-safe singleton pattern with double-check locking ensures only
    one SDK instance per client even in concurrent scenarios.

    Example usage:
        config = LangfuseConfig(enabled=True, public_key="pk", secret_key="sk")
        client = LangfuseClient(config)

        # Lazy init happens on first call
        trace = client.create_trace(name="research", session_id="session-1")
        if trace:
            span = client.create_span(trace_id=trace.id, name="search_code")
            client.score(trace_id=trace.id, name="quality", value=0.9)
            client.flush()
    """

    def __init__(self, config: LangfuseConfig):
        """
        Initialize LangfuseClient with configuration.

        Args:
            config: LangfuseConfig object containing credentials and settings
        """
        self._config = config
        self._langfuse: Optional[Any] = None  # Lazy initialization
        self._lock = threading.Lock()  # Thread-safe initialization
        # The SDK's own tracer provider (never the global one). Typed Any
        # because the OTEL SDK, like Langfuse, is imported lazily.
        self._tracer_provider: Optional[Any] = None

    def is_enabled(self) -> bool:
        """Check if Langfuse tracing is enabled."""
        return bool(self._config.enabled)

    def eager_initialize(self) -> None:
        """
        Pre-initialize the Langfuse SDK during application startup.

        Calling this during the lifespan startup function moves the one-time
        SDK initialization cost (module import + network I/O) to server startup
        rather than the first request. After eager_initialize() completes, the
        _langfuse instance is set and subsequent calls use the fast-path in
        _ensure_initialized() without acquiring the lock.

        Failure is logged but does NOT raise - startup must continue even if
        Langfuse credentials are invalid or the network is unavailable.
        """
        try:
            self._ensure_initialized()
        except Exception as e:
            logger.warning(f"Langfuse eager initialization failed (non-fatal): {e}")

    def _ensure_initialized(self) -> bool:
        """
        Ensure Langfuse SDK is initialized (lazy init with thread safety).

        Uses double-check locking pattern to avoid race conditions while
        minimizing lock contention.

        Returns:
            True if initialized successfully, False if disabled or error
        """
        if not self._config.enabled:
            return False

        # Fast path: already initialized
        if self._langfuse is not None:
            return True

        # Slow path: initialize with lock
        with self._lock:
            # Double-check: another thread may have initialized while we waited
            if self._langfuse is not None:
                return True

            try:
                # Lazy import - only import Langfuse when actually needed
                from langfuse import Langfuse
                from opentelemetry.sdk.trace import TracerProvider

                # Langfuse exports through its own tracer provider and never
                # receives the server's OTEL spans.
                self._tracer_provider = TracerProvider()
                self._langfuse = Langfuse(
                    public_key=self._config.public_key,
                    secret_key=self._config.secret_key,
                    host=self._config.host,
                    tracer_provider=self._tracer_provider,
                    mask=_redact_sdk_data,
                )
                logger.info("Langfuse SDK initialized successfully")
                return True

            except Exception as e:
                logger.error(f"Failed to initialize Langfuse SDK: {e}")
                return False

    def create_trace(
        self,
        name: str,
        session_id: str,
        metadata: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
        input: Optional[str] = None,
        tags: Optional[list] = None,
    ) -> Optional[Any]:
        """
        Create a new trace in Langfuse.

        Starting the root observation creates the trace implicitly.

        The span is stored in the returned TraceObject and must be ended via
        end_trace() before flush() will send data to Langfuse.

        Args:
            name: Name of the trace (e.g., "Authentication Investigation")
            session_id: MCP session ID
            metadata: Optional metadata dict (strategy, intel_*, etc.)
            user_id: Optional user identifier
            input: Optional user prompt text (Story #185)
            tags: Optional list of tags for categorization (Story #185)

        Returns:
            TraceObject with .id, .trace_id, and .span properties if successful, None otherwise
        """
        if not self._ensure_initialized():
            return None

        try:
            assert self._langfuse is not None
            attributes = _export_safe(session_id=session_id, user_id=user_id)
            if tags is not None:
                attributes.update(_export_safe(tags=tags))

            legacy_start = getattr(self._langfuse, "start_as_current_span", None)
            start = legacy_start or self._langfuse.start_as_current_observation
            with start(
                **_export_safe(name=name),
                metadata=metadata,
                input=input,
                end_on_exit=False,
            ) as span:
                if legacy_start is not None:
                    self._langfuse.update_current_trace(**attributes)
                else:
                    from langfuse import propagate_attributes

                    with propagate_attributes(**attributes):
                        pass

            logger.debug(
                f"Created trace: {name} (session={session_id}, trace_id={span.trace_id})"
            )

            return _TraceObject(span.trace_id, span)

        except Exception as e:
            logger.error(f"Failed to create trace '{name}': {e}")
            return None

    def update_current_trace_in_context(
        self,
        span: Any,
        output: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        tags: Optional[list] = None,
    ) -> bool:
        """
        Update an open trace through its root span.

        Args:
            span: The root span or TraceObject from create_trace()
            output: Optional output text (Claude's response)
            metadata: Optional metadata to merge into trace
            tags: Optional list of tags to add

        Returns:
            True if update succeeded, False otherwise
        """
        if not self._ensure_initialized():
            return False

        try:
            root = span.span if isinstance(span, _TraceObject) else span
            update: Dict[str, Any] = {}
            if output is not None:
                update["output"] = output
            if metadata is not None:
                update["metadata"] = metadata
            safe_tags = _export_safe(tags=tags) if tags is not None else {}

            assert self._langfuse is not None
            if hasattr(self._langfuse, "start_as_current_span"):
                if hasattr(root, "__enter__"):
                    with root:
                        self._langfuse.update_current_trace(**update, **safe_tags)
                else:
                    root.update_trace(**update, **safe_tags)
            else:
                if output is not None:
                    root.update(output=output)
                set_trace_io = getattr(root, "set_trace_io", None)
                if output is not None and set_trace_io is not None:
                    set_trace_io(output=output)
                trace_attributes = dict(safe_tags)
                if metadata is not None:
                    trace_attributes.update(_export_safe(metadata=metadata))
                if trace_attributes:
                    from langfuse import propagate_attributes
                    from opentelemetry.trace import use_span

                    # ^ external Langfuse 4 writes trace-level tags and metadata only to the active OTel span; root.update(metadata=) is observation-level
                    with use_span(root._otel_span, end_on_exit=False):
                        with propagate_attributes(**trace_attributes):
                            pass

            logger.debug(f"Updated trace {root.trace_id}")
            return True

        except Exception as e:
            logger.error(f"Failed to update trace: {e}")
            return False

    def end_trace(self, trace_obj: Any) -> bool:
        """
        End a trace by ending its root span.

        This MUST be called before flush() to ensure trace data is sent to Langfuse.
        The Langfuse SDK only sends data for completed (ended) spans.

        Args:
            trace_obj: TraceObject returned from create_trace() containing the span

        Returns:
            True if span was ended successfully, False otherwise
        """
        if not self._config.enabled:
            return False

        if trace_obj is None:
            return False

        try:
            # End the span - this marks it as complete so flush() will send it
            if hasattr(trace_obj, "span") and trace_obj.span is not None:
                trace_obj.span.end()
                logger.debug(f"Ended trace span: {trace_obj.trace_id}")
                return True
            else:
                logger.warning(f"TraceObject has no span to end: {trace_obj.trace_id}")
                return False

        except Exception as e:
            logger.error(
                f"Failed to end trace {getattr(trace_obj, 'trace_id', 'unknown')}: {e}"
            )
            return False

    def create_span(
        self,
        trace_id: str,
        name: str,
        metadata: Optional[Dict[str, Any]] = None,
        input_data: Optional[Dict[str, Any]] = None,
        output_data: Optional[Dict[str, Any]] = None,
    ) -> Optional[Any]:
        """
        Create a new span within a trace.

        The trace context attaches the observation to an existing trace.

        Args:
            trace_id: ID of parent trace
            name: Name of the span (e.g., "search_code", "list_files")
            metadata: Optional metadata dict
            input_data: Optional input data (tool arguments)
            output_data: Optional output data (tool results)

        Returns:
            Langfuse span object if successful, None otherwise
        """
        if not self._ensure_initialized():
            return None

        try:
            assert self._langfuse is not None
            start = getattr(self._langfuse, "start_span", None)
            if start is None:
                start = self._langfuse.start_observation
            span = start(
                trace_context={"trace_id": trace_id},
                **_export_safe(name=name),
                metadata=metadata,
                input=input_data,
                output=output_data,
            )
            logger.debug(f"Created span: {name} (trace={trace_id})")
            return span

        except Exception as e:
            logger.error(f"Failed to create span '{name}': {e}")
            return None

    def update_span(
        self,
        span: Any,
        output: Optional[Any] = None,
        level: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        Set a span's output, metadata and level (payloads masked by the
        SDK's mask hook).

        Args:
            span: Span returned by create_span()
            output: Optional output data (tool results)
            level: Optional span level (e.g. "ERROR")
            metadata: Optional metadata dict

        Returns:
            True if the span was updated, False otherwise
        """
        if not self._config.enabled or span is None:
            return False
        try:
            update_kwargs: Dict[str, Any] = {"output": output, "metadata": metadata}
            if level is not None:
                update_kwargs["level"] = level
            span.update(**update_kwargs)
            return True
        except Exception as e:
            logger.error(f"Failed to update span: {e}")
            return False

    def end_span(self, span: Any) -> bool:
        """
        End a span created by create_span().

        Returns:
            True if the span was ended, False otherwise
        """
        if not self._config.enabled or span is None:
            return False
        try:
            span.end()
            return True
        except Exception as e:
            logger.error(f"Failed to end span: {e}")
            return False

    def score(
        self, trace_id: str, name: str, value: float, comment: Optional[str] = None
    ) -> Optional[Any]:
        """
        Add a score to a trace (for user feedback, quality assessment).

        Langfuse 3.7.0 API uses create_score() method.

        Args:
            trace_id: ID of the trace to score
            name: Name of the score (e.g., "user-feedback", "quality")
            value: Score value (typically 0.0 to 1.0)
            comment: Optional comment or feedback text

        Returns:
            Langfuse score object if successful, None otherwise

        Raises:
            TypeError: value is not an int or float (a bool is not a score)
        """
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(
                "score value must be a number (int or float), "
                f"got {type(value).__name__}"
            )
        if not self._ensure_initialized():
            return None

        try:
            assert self._langfuse is not None
            # create_score() is the correct method name in Langfuse 3.7.0
            score = self._langfuse.create_score(
                trace_id=trace_id,
                value=value,
                **_export_safe(name=name, comment=comment),
            )
            logger.debug(f"Added score to trace {trace_id}: {name}={value}")
            return score

        except Exception as e:
            logger.error(f"Failed to add score to trace {trace_id}: {e}")
            return None

    def flush(self) -> None:
        """
        Flush all pending traces/spans to Langfuse.

        Should be called when ending a trace or at shutdown to ensure
        all data is sent before the process exits.
        """
        if not self._config.enabled:
            return

        if self._langfuse is None:
            return

        try:
            # The SDK's flush() flushes only the global provider, never the
            # dedicated one its spans are on.
            if self._tracer_provider is not None:
                self._tracer_provider.force_flush()
            self._langfuse.flush()
            logger.debug("Flushed Langfuse traces")

        except Exception as e:
            logger.error(f"Failed to flush Langfuse: {e}")
