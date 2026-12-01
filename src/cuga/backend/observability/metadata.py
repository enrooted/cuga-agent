"""Private OTLP tracing for chat. Only CUGA-created IDs cross the registry boundary."""

import asyncio
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets
import sys
from threading import Lock
from urllib.parse import urlsplit


from . import trace_content, trace_lineage


_SCOPE = "cuga.metadata"
_OPERATIONS = {"cuga.turn", "cuga.model", "cuga.tool", "cuga.delegate", "cuga.subagent"}
_HASH = re.compile(r"[0-9a-f]{64}")
_PARENT = re.compile(r"00-(?!0{32}-)[0-9a-f]{32}-(?!0{16}-)[0-9a-f]{16}-01")
_key = secrets.token_bytes(32)
_provider = None
_lock = Lock()


@dataclass
class Active:
    root: object
    span: object
    outcome: str = "ok"


_active: ContextVar[Active | None] = ContextVar("cuga_metadata_operation", default=None)


def enabled():
    from cuga.config import settings

    return getattr(settings.observability, "metadata_only", False) is True


def unsafe_config(settings):
    from opentelemetry import trace

    startup = getattr(sys.modules.get("sitecustomize"), "__file__", "") or ""
    if "auto_instrumentation" in Path(startup).parts:
        return True
    flags = (
        "LANGSMITH_TRACING",
        "LANGSMITH_TRACING_V2",
        "LANGCHAIN_TRACING",
        "LANGCHAIN_TRACING_V2",
        "LANGFUSE_TRACING_ENABLED",
        "MLFLOW_ENABLE_TRACING",
        "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT",
        "OPENLIT_TRACE_CONTENT",
    )
    instrumentors = sys.modules.get("opentelemetry.instrumentation.instrumentor")
    base = getattr(instrumentors, "BaseInstrumentor", None)
    if base and any(
        getattr(cls, "_instance", None) and cls._instance.is_instrumented_by_opentelemetry
        for cls in base.__subclasses__()
    ):
        return True
    off = {"", "false", "0", "no", "off", "none"}
    return (
        settings.advanced_features.langfuse_tracing
        or settings.observability.openlit
        or any(os.getenv(k, "").strip().lower() not in off for k in flags)
        or bool(os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY"))
        or bool(
            os.getenv("OTEL_PYTHON_TRACER_PROVIDER")
            or os.getenv("OTEL_PYTHON_DISTRO")
            or os.getenv("OTEL_PYTHON_CONFIGURATOR")
        )
        or any(
            os.getenv(k, "").strip().lower() not in off
            for k in (
                "OTEL_TRACES_EXPORTER",
                "OTEL_LOGS_EXPORTER",
                "OTEL_METRICS_EXPORTER",
            )
        )
        or not isinstance(trace.get_tracer_provider(), (trace.ProxyTracerProvider, trace.NoOpTracerProvider))
    )


def check_startup():
    from cuga.config import settings

    if trace_content.enabled():
        if not enabled():
            raise ValueError("Governed trace content requires private metadata tracing")
        trace_content.Limits(
            settings.observability.trace_message_limit, settings.observability.trace_byte_limit
        )
    if enabled():
        if unsafe_config(settings):
            raise ValueError("Metadata-only tracing requires an uninstrumented process")
        if any(
            os.getenv(k)
            for k in (
                "OTEL_EXPORTER_OTLP_HEADERS",
                "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
                "OTEL_PYTHON_EXPORTER_OTLP_HTTP_TRACES_CREDENTIAL_PROVIDER",
            )
        ):
            raise ValueError("Use a dedicated Collector receiver for metadata-only tracing")
        if os.getenv("OTEL_SDK_DISABLED", "").lower() == "true":
            raise ValueError("Metadata-only tracing requires OTEL_SDK_DISABLED=false")
        endpoint()


def endpoint():
    value = os.getenv("CUGA_METADATA_OTLP_ENDPOINT", "")
    url = urlsplit(value)
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or not url.path.endswith("/v1/traces")
    ):
        raise ValueError("Set CUGA_METADATA_OTLP_ENDPOINT to a Collector HTTP /v1/traces endpoint")
    return value


def _digest(kind, value):
    secret = os.getenv("CUGA_METADATA_SESSION_KEY") or os.getenv("CUGA_SECRET_KEY")
    key = secret.encode() if secret else _key
    return hmac.new(key, (kind + "\0" + value).encode(), hashlib.sha256).hexdigest()


def _clean_context(context):
    from opentelemetry.trace import SpanContext, TraceFlags

    if context is not None:
        return SpanContext(context.trace_id, context.span_id, False, TraceFlags(TraceFlags.SAMPLED))


def _clean(span, omission=None):
    """Reconstruct the wire record. SDK resources, scope, events, links and free text are untrusted."""
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.sdk.util.instrumentation import InstrumentationScope

    if span.name not in _OPERATIONS:
        return None
    attrs = {}
    for key, value in (span.attributes or {}).items():
        if (
            key in {"cuga.session", "cuga.model.id", "cuga.tool.id"}
            and isinstance(value, str)
            and _HASH.fullmatch(value)
        ):
            attrs[key] = value
        elif key == "cuga.outcome" and value in ("ok", "error", "cancelled"):
            attrs[key] = value
        elif key == "cuga.resumed" and type(value) is bool:
            attrs[key] = value
        elif (
            key in ("gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens")
            and type(value) is int
            and 0 <= value < 2**63
        ):
            attrs[key] = value
    if span.name == "cuga.model" and omission in trace_content.OMISSIONS:
        attrs["enrooted.content.omitted"] = omission
    return ReadableSpan(
        span.name,
        context=_clean_context(span.context),
        parent=_clean_context(span.parent),
        resource=Resource({"service.name": "cuga"}),
        attributes=attrs,
        instrumentation_scope=InstrumentationScope(_SCOPE),
        start_time=span.start_time,
        end_time=span.end_time,
    )


@dataclass
class ModelExport:
    span_id: int
    finished: object = None
    batch: object = None
    destination: str | None = None


_model_export: ContextVar[ModelExport | None] = ContextVar("cuga_model_export", default=None)


def build_provider(exporter, destination=None):
    from opentelemetry.metrics import NoOpMeterProvider
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.sdk.trace.sampling import ALWAYS_ON

    batch = BatchSpanProcessor(
        exporter, max_queue_size=256, max_export_batch_size=32, schedule_delay_millis=500
    )

    class MetadataProcessor(SpanProcessor):
        def on_end(self, span):
            safe = _clean(span)
            pending = _model_export.get()
            if (
                safe is not None
                and safe.name == "cuga.model"
                and pending
                and safe.context.span_id == pending.span_id
            ):
                pending.finished = safe
                pending.batch = batch
                pending.destination = destination
            elif safe is not None:
                batch.on_end(safe)

        def shutdown(self):
            batch.shutdown()

        def force_flush(self, timeout_millis=30000):
            return batch.force_flush(timeout_millis)

    provider = TracerProvider(
        resource=Resource({"service.name": "cuga"}), sampler=ALWAYS_ON, meter_provider=NoOpMeterProvider()
    )
    provider.add_span_processor(MetadataProcessor())
    return provider


def provider():
    global _provider
    if _provider is None:
        with _lock:
            if _provider is None:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

                from opentelemetry.metrics import NoOpMeterProvider

                destination = endpoint()
                _provider = build_provider(
                    OTLPSpanExporter(endpoint=destination, timeout=2, meter_provider=NoOpMeterProvider()),
                    destination,
                )
    return _provider


def traceparent():
    active = _active.get()
    if active and active.root.is_recording() and active.span.is_recording():
        ctx = active.span.get_span_context()
        return f"00-{ctx.trace_id:032x}-{ctx.span_id:016x}-01"
    return None


REGISTRY_TRACE_HEADER = "X-Cuga-Tool-Traceparent"
registry_parent: ContextVar[str | None] = ContextVar("cuga_registry_traceparent", default=None)


@contextmanager
def mcp_call(parent):
    """FastMCP owns the server span. Never forward ambient baggage or vendor state."""
    from fastmcp.telemetry import suppress_fastmcp_telemetry
    from opentelemetry import context

    clean = context.attach(context.Context())
    try:
        with suppress_fastmcp_telemetry():
            yield {"traceparent": parent} if isinstance(parent, str) and _PARENT.fullmatch(parent) else {}
    finally:
        context.detach(clean)


@contextmanager
def operation(name, identity=None):
    active = _active.get()
    if not active or not active.root.is_recording() or not active.span.is_recording():
        yield None
        return
    from opentelemetry import context, trace

    ctx = trace.set_span_in_context(active.span, context.Context())
    span = provider().get_tracer(_SCOPE).start_span(name, context=ctx)
    child = Active(active.root, span)
    token = _active.set(child)
    try:
        if name == "cuga.tool" and isinstance(identity, str):
            span.set_attribute("cuga.tool.id", _digest("tool", identity))
        with trace_lineage.tool_call(identity) if name == "cuga.tool" else nullcontext():
            yield span
    except (asyncio.CancelledError, GeneratorExit):
        child.outcome = "cancelled"
        raise
    except BaseException:
        child.outcome = "error"
        raise
    finally:
        _active.reset(token)
        span.set_attribute("cuga.outcome", child.outcome)
        span.end()


def record_registry_status(status):
    # Some tools return an HTTP error to the graph as a value instead of raising.
    active = _active.get()
    if active and active.span.name == "cuga.tool" and status >= 400:
        active.outcome = "error"


async def invoke_model(bound, messages, config):
    slot = token = None
    try:
        with operation("cuga.model") as span:
            if span is not None:
                model = getattr(getattr(bound, "bound", bound), "model_name", None)
                if isinstance(model, str):
                    span.set_attribute("cuga.model.id", _digest("model", model))
            if span is not None and trace_lineage.current.get() is not None:
                slot = ModelExport(span.get_span_context().span_id)
                token = _model_export.set(slot)
            result = await bound.ainvoke(messages, config=config)
            if span is not None:
                reported = getattr(result, "response_metadata", None)
                model = reported.get("model_name") if isinstance(reported, dict) else None
                if isinstance(model, str):
                    span.set_attribute("cuga.model.id", _digest("model", model))
                usage = getattr(result, "usage_metadata", None)
                if isinstance(usage, dict):
                    for key in ("input_tokens", "output_tokens"):
                        count = usage.get(key)
                        if type(count) is int and 0 <= count < 2**63:
                            span.set_attribute("gen_ai.usage." + key, count)

        if slot and slot.finished is not None:
            try:
                async with asyncio.timeout(3):
                    omission = await trace_content.transfer(
                        slot.finished, messages, result, slot.destination, _send_content
                    )
            except Exception:
                omission = "approval_failed"
            if omission:
                slot.batch.on_end(_clean(slot.finished, omission))
            slot.finished = None
        return result
    finally:
        if token is not None:
            _model_export.reset(token)
        if slot and slot.finished is not None:
            slot.batch.on_end(_clean(slot.finished, "approval_failed"))


async def _send_content(destination, wire, authorize):
    # The metadata batch exporter can retry. A sensitive body must be fenced at the
    # socket write and must never be replayed, even after an ambiguous response.
    import httpx

    omission = None

    async def body():
        nonlocal omission
        active = _active.get()
        if not active or not active.root.is_recording():
            omission = "approval_failed"
        else:
            omission = await authorize()
        if omission is None and active.root.is_recording():
            yield wire
        elif omission is None:
            omission = "approval_failed"

    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=2) as client:
        async with client.stream(
            "POST", destination, content=body(), headers={"Content-Type": "application/x-protobuf"}
        ) as response:
            if omission is None:
                response.raise_for_status()
    return omission


def describe_turn(checkpoint_id, resumed):
    active = _active.get()
    if active:
        active.root.set_attribute("cuga.session", _digest("session", checkpoint_id))
        active.root.set_attribute("cuga.resumed", resumed)


async def stream(body):
    from opentelemetry.context import Context

    root = provider().get_tracer(_SCOPE).start_span("cuga.turn", context=Context())
    active = Active(root, root)
    lineage = trace_lineage.Lineage() if trace_content.enabled() else None
    outcome = "ok"
    try:
        while True:
            # The consumer may resume the iterator in a different task on every chunk.
            token = _active.set(active)
            lineage_token = trace_lineage.current.set(lineage)
            try:
                chunk = await anext(body)
            except StopAsyncIteration:
                break
            finally:
                trace_lineage.current.reset(lineage_token)
                _active.reset(token)
            if isinstance(chunk, str):
                if chunk.startswith("event: Error\n"):
                    outcome = "error"
                elif chunk.startswith("event: Stopped\n"):
                    outcome = "cancelled"
            yield chunk
    except (GeneratorExit, asyncio.CancelledError):
        outcome = "cancelled"
        raise
    except BaseException:
        outcome = "error"
        raise
    finally:
        try:
            await body.aclose()
        finally:
            root.set_attribute("cuga.outcome", outcome)
            root.end()
