"""Private wire contract, real FastMCP request metadata, and chat-turn lifetime."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastmcp import Context, FastMCP
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from cuga.backend.observability import metadata
from cuga.backend.server.auth import delegated_sessions, keycloak_exchange
from cuga.backend.tools_env.registry import delegation

pytestmark = pytest.mark.unit

CANARY = "private-customer-document-credential-handle-7a992b"


@pytest.fixture
def capture(monkeypatch):
    exporter = InMemorySpanExporter()
    sdk = metadata.build_provider(exporter)
    monkeypatch.setattr(metadata, "_provider", sdk)
    monkeypatch.setattr(metadata, "enabled", lambda: True)
    yield exporter
    sdk.shutdown()


@pytest.mark.asyncio
async def test_two_authenticated_mcp_calls_under_child(capture, monkeypatch):
    from cryptography.fernet import Fernet
    from cuga.backend.tools_env.registry.config.config_loader import _create_service_config
    from cuga.backend.tools_env.registry.registry.api_registry_server import FunctionCallRequest

    profile = delegation.Profile(
        resource_url="https://evidence.example.com/mcp", audience="mcp", scopes=["read"]
    )
    monkeypatch.setattr(delegation, "profiles", lambda: {"evidence": profile})
    monkeypatch.setattr(delegation, "enabled", lambda: True)
    monkeypatch.setenv("CUGA_REGISTRY_BINDING_KEY", Fernet.generate_key().decode())
    entry = {
        "url": profile.resource_url,
        "transport": "http",
        "auth": {"mode": delegation.MODE, "profile": "evidence"},
        "delegated_tools": [{"name": "read_evidence", "inputSchema": {"type": "object"}}],
    }
    config = _create_service_config("docs", entry, True)
    req = FunctionCallRequest(app_name="docs", function_name="docs_read_evidence", args={"document": CANARY})
    manager = SimpleNamespace(original_tool_name_by_sanitized={req.function_name: "read_evidence"})
    peer = FastMCP("evidence")
    received = []

    @peer.tool
    def read_evidence(document: str, ctx: Context) -> str:
        received.append(ctx.request_context.meta)
        assert document == CANARY
        return CANARY

    def transport(destination, token):
        assert destination == profile and token == CANARY
        return peer

    monkeypatch.setattr(delegation, "transport", transport)
    monkeypatch.setattr(keycloak_exchange, "trusted_registry_url", lambda url: True)
    exchange = AsyncMock(return_value=CANARY)
    monkeypatch.setattr(keycloak_exchange, "exchange", exchange)
    monkeypatch.setattr(delegated_sessions, "load", AsyncMock(return_value=True))

    async def evidence():
        metadata.describe_turn(CANARY, False)
        with metadata.operation("cuga.delegate"), metadata.operation("cuga.subagent"):
            for _ in range(2):
                with metadata.operation("cuga.tool", CANARY):
                    challenge = await delegation.dispatch(manager, config, req, "docs-agent", None)
                    assert challenge.status_code == 401
                    retry = await keycloak_exchange.retry_headers(
                        401, challenge.body, "registry", req.model_dump()
                    )
                    result = await delegation.dispatch(
                        manager, config, req, "docs-agent", retry[delegation.HEADER]
                    )
                    assert result.status_code == 200 and json.loads(result.body) == {"result": CANARY}
        yield "event: Answer\ndata: " + CANARY

    async with keycloak_exchange.bind_turn(SimpleNamespace(state=SimpleNamespace(delegated_session=CANARY))):
        assert len([item async for item in metadata.stream(evidence())]) == 1
    assert exchange.await_count == 2
    assert metadata.provider().force_flush()
    spans = capture.get_finished_spans()
    tools = [s for s in spans if s.name == "cuga.tool"]
    child, delegate, root = (
        next(s for s in spans if s.name == name) for name in ("cuga.subagent", "cuga.delegate", "cuga.turn")
    )
    assert len(spans) == 5 and len(tools) == len(received) == 2
    assert root.parent is None and child.parent.span_id == delegate.context.span_id
    assert delegate.parent.span_id == root.context.span_id
    for s, meta in zip(tools, received, strict=True):
        assert s.parent.span_id == child.context.span_id
        assert meta["traceparent"] == f"00-{root.context.trace_id:032x}-{s.context.span_id:016x}-01"
        assert "tracestate" not in meta and "baggage" not in meta
    assert CANARY.encode() not in encode_spans(spans).SerializeToString()


@pytest.mark.asyncio
async def test_parallel_turns_resume_and_model_retry(capture):
    response = SimpleNamespace(
        response_metadata={"model_name": CANARY}, usage_metadata={"input_tokens": 2, "output_tokens": 4}
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def chunks(session, resumed):
        metadata.describe_turn(session, resumed)
        assert metadata.traceparent()
        model = SimpleNamespace(
            model_name=CANARY, ainvoke=AsyncMock(side_effect=[RuntimeError(CANARY), response])
        )
        with pytest.raises(RuntimeError):
            await metadata.invoke_model(model, [CANARY], {})
        await metadata.invoke_model(model, [CANARY], {})
        yield CANARY
        started.set()
        await release.wait()

    async def turn(session, resumed):
        async for _ in metadata.stream(chunks(session, resumed)):
            assert metadata.traceparent() is None

    one = asyncio.create_task(turn("tenant-one/thread", False))
    two = asyncio.create_task(turn("tenant-two/thread", False))
    await started.wait()
    one.cancel()
    with pytest.raises(asyncio.CancelledError):
        await one
    release.set()
    await two
    await turn("tenant-one/thread", True)
    assert metadata.provider().force_flush()
    spans = capture.get_finished_spans()
    roots = [s for s in spans if not s.parent]
    resumed = next(s for s in roots if s.attributes["cuga.resumed"])
    cancelled = next(s for s in roots if s.attributes["cuga.outcome"] == "cancelled")
    assert resumed.attributes["cuga.session"] == cancelled.attributes["cuga.session"]
    assert len({s.attributes["cuga.session"] for s in roots}) == 2
    assert len({s.context.trace_id for s in roots}) == 3
    for root in roots:
        attempts = [s for s in spans if s.parent and s.parent.span_id == root.context.span_id]
        assert [s.attributes["cuga.outcome"] for s in attempts] == ["error", "ok"]
        assert attempts[1].attributes["gen_ai.usage.input_tokens"] == 2
        assert attempts[1].attributes["gen_ai.usage.output_tokens"] == 4
        assert "gen_ai.usage.input_tokens" not in attempts[0].attributes
    assert CANARY.encode() not in encode_spans(spans).SerializeToString()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flag",
    [
        "LANGSMITH_TRACING",
        "LANGCHAIN_TRACING_V2",
        "LANGFUSE_TRACING_ENABLED",
        "OTEL_TRACES_EXPORTER",
        "DYNACONF_OBSERVABILITY__OPENLIT",
    ],
)
async def test_refuse_competing_instrumentation(capture, monkeypatch, flag):
    if flag.startswith("DYNACONF"):
        from cuga.config import settings

        monkeypatch.setattr(settings.observability, "openlit", True)
    else:
        monkeypatch.setenv(flag, "true")
    with pytest.raises(HTTPException) as exc:
        async with keycloak_exchange.bind_turn(
            SimpleNamespace(state=SimpleNamespace(delegated_session=CANARY))
        ):
            pytest.fail("accepted conflicting tracing")
    assert exc.value.status_code == 503


def test_rebuild_entire_wire_envelope():
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import Event, ReadableSpan
    from opentelemetry.sdk.util.instrumentation import InstrumentationScope
    from opentelemetry.trace import Link, SpanContext, Status, StatusCode, TraceFlags, TraceState

    ctx = SpanContext(1, 2, True, TraceFlags(1), TraceState([("vendor", CANARY)]))
    fields = dict(
        context=ctx,
        parent=ctx,
        resource=Resource({"service.name": CANARY}),
        instrumentation_scope=InstrumentationScope(CANARY, CANARY, CANARY, {"x": CANARY}),
        attributes={"cuga.session": CANARY, "cuga.outcome": CANARY, "gen_ai.usage.input_tokens": CANARY},
        events=[Event(CANARY, {"content": CANARY})],
        links=[Link(ctx, {"cookie": CANARY})],
        status=Status(StatusCode.ERROR, CANARY),
        start_time=1,
        end_time=2,
    )
    assert metadata._clean(ReadableSpan(CANARY, **fields)) is None
    wire = encode_spans([metadata._clean(ReadableSpan("cuga.model", **fields))]).SerializeToString()
    assert b"cuga.model" in wire and CANARY.encode() not in wire


@pytest.mark.asyncio
async def test_off_does_not_initialize_exporter(monkeypatch):
    monkeypatch.setattr(metadata, "provider", lambda: pytest.fail("unexpected exporter"))
    async with keycloak_exchange.bind_turn(SimpleNamespace(state=SimpleNamespace(delegated_session="demo"))):
        with metadata.operation("cuga.tool"):
            assert metadata.traceparent() is None


@pytest.mark.asyncio
async def test_retired_root_in_inherited_task(capture):
    release = asyncio.Event()
    workers = []

    async def later():
        await release.wait()
        with metadata.operation("cuga.tool"):
            return metadata.traceparent()

    async def body():
        workers.append(asyncio.create_task(later()))
        yield "partial"

    content = metadata.stream(body())
    assert await anext(content) == "partial"
    await content.aclose()
    release.set()
    assert await workers[0] is None
    assert metadata.provider().force_flush()
    (root,) = capture.get_finished_spans()
    assert root.attributes["cuga.outcome"] == "cancelled"


@pytest.mark.asyncio
async def test_blocked_exporter_drops_overflow_without_blocking_turns(monkeypatch):
    from threading import Event
    from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

    blocked, release = Event(), Event()
    delivered = []

    class Offline(SpanExporter):
        def export(self, spans):
            blocked.set()
            release.wait(5)
            delivered.extend(spans)
            return SpanExportResult.FAILURE

    sdk = metadata.build_provider(Offline())
    monkeypatch.setattr(metadata, "_provider", sdk)

    async def body():
        yield "answer"

    async def complete():
        assert [x async for x in metadata.stream(body())] == ["answer"]

    try:
        for _ in range(32):
            await complete()
        assert await asyncio.to_thread(blocked.wait, 2)
        for _ in range(300):
            await complete()
    finally:
        release.set()
        sdk.shutdown()
    assert 0 < len(delivered) <= 32 + 256


@pytest.mark.asyncio
async def test_returned_tool_error(capture):
    async def body():
        with metadata.operation("cuga.tool"):
            metadata.record_registry_status(403)
        yield "event: Error\ndata: sanitized"

    assert len([item async for item in metadata.stream(body())]) == 1
    assert metadata.provider().force_flush()
    assert [s.attributes["cuga.outcome"] for s in capture.get_finished_spans()] == ["error", "error"]


@pytest.mark.asyncio
async def test_stream_entry_ignores_external_parent_and_baggage(capture):
    from opentelemetry import baggage, context, trace
    from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags, TraceState
    from cuga.backend.server.runtime_refresh import runtime_stream

    foreign = SpanContext(1, 2, True, TraceFlags(1), TraceState([("vendor", CANARY)]))
    ambient = baggage.set_baggage("document", CANARY, trace.set_span_in_context(NonRecordingSpan(foreign)))
    token = context.attach(ambient)
    try:

        @runtime_stream
        async def sample():
            metadata.describe_turn("server-scoped-session", False)
            yield "event: Answer\ndata: " + CANARY

        assert len([item async for item in sample()]) == 1
        assert trace.get_current_span().get_span_context() == foreign
    finally:
        context.detach(token)
    assert metadata.provider().force_flush()
    (root,) = capture.get_finished_spans()
    assert root.parent is None and root.context.trace_id != foreign.trace_id
    assert CANARY.encode() not in encode_spans([root]).SerializeToString()
