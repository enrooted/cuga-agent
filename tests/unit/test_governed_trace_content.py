"""Inspect the actual serialized payload from the model-call boundary."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock

import pytest
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from cuga.backend.observability import metadata, trace_content, trace_lineage
from cuga.config import settings
from cuga.backend.tools_env.registry import delegation

pytestmark = pytest.mark.unit
QUESTION = "question-canary"
PASSAGE = "private-passage-canary"
ANSWER = "completion-canary"
SECRET = "ev1.key.sealed-reference"
REAL_SEND = metadata._send_content
APPROVED = trace_content.Decision(True, expires=4102444800)


PROFILE = delegation.Profile(
    resource_url="https://mcp.example.com/mcp",
    audience="mcp",
    scopes=["read"],
    trace_fence_path="/security/telemetry",
)
AUTHORITY = delegation.fingerprint(PROFILE.model_dump())


def passage(handle):
    return {"evidence_id": handle, "text": "source text", "source": {"document_version_id": "version"}}


@pytest.fixture
def capture(monkeypatch):
    monkeypatch.setattr(settings.observability, "trace_evidence_profile", "private")
    monkeypatch.setattr(delegation, "profiles", lambda: {"private": PROFILE})
    metadata_only = InMemorySpanExporter()
    sdk = metadata.build_provider(metadata_only, "http://127.0.0.1:4318/v1/traces")
    outgoing = []

    async def send(url, payload, authorize):
        assert url == "http://127.0.0.1:4318/v1/traces"
        reason = await authorize()
        if reason is None:
            outgoing.append(payload)
        return reason

    monkeypatch.setattr(metadata, "_provider", sdk)
    monkeypatch.setattr(metadata, "_send_content", send)
    monkeypatch.setenv("CUGA_METADATA_OTLP_ENDPOINT", "http://127.0.0.1:4318/v1/traces")
    for flag in ("trace_content", "trace_user_text", "trace_evidence_free"):
        monkeypatch.setattr(settings.observability, flag, True)
    yield metadata_only, outgoing
    sdk.shutdown()


async def turn(handle, approved_turn=True, authority=AUTHORITY):
    async def run():
        lineage = trace_lineage.current.get()
        if lineage:
            lineage.known = approved_turn
            if handle:
                with metadata.operation("cuga.tool", "registered_search"):
                    trace_lineage.registry_release(
                        "private",
                        authority,
                        "search_evidence",
                        json.dumps({"status": "ok", "hits": [passage(handle)], "context": None}),
                        "registered_search",
                    )
        msgs = [
            SimpleNamespace(type="human", content=QUESTION),
            SimpleNamespace(type="tool", content=PASSAGE + " " + SECRET),
        ]
        answer = SimpleNamespace(
            content=ANSWER, tool_calls=[{"name": "search", "args": {"api_key": "secret-canary"}}]
        )
        model = SimpleNamespace(ainvoke=AsyncMock(return_value=answer))
        assert await metadata.invoke_model(model, msgs, {}) is answer
        yield "ok"

    assert [item async for item in metadata.stream(run())] == ["ok"]
    assert metadata.provider().force_flush()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["destination_not_approved", "security_changed", "approval_expired", "approval_failed"]
)
async def test_denial_is_metadata_only(capture, monkeypatch, reason):
    batch, sent = capture
    decision = trace_content.Decision(reason=reason)
    if reason == "approval_expired":
        decision = trace_content.Decision(True, expires=time.time() - 1)
    check = AsyncMock(
        side_effect=TimeoutError() if reason == "approval_failed" else None, return_value=decision
    )
    monkeypatch.setattr(trace_content, "fence", check)
    await turn(SECRET)
    check.assert_awaited_once_with("private", AUTHORITY, (SECRET,), ANY)
    wire = encode_spans(batch.get_finished_spans()).SerializeToString()
    assert not sent and reason.encode() in wire
    assert all(value.encode() not in wire for value in (QUESTION, PASSAGE, SECRET, ANSWER))


@pytest.mark.asyncio
async def test_approval_is_isolated_and_not_cached(capture, monkeypatch):
    batch, sent = capture
    denied = "ev1.key.another-user"
    checks = []

    async def fence(profile, authority, ids, traceparent):
        checks.append(ids)
        await asyncio.sleep(0)
        return APPROVED if ids == (SECRET,) else trace_content.Decision(reason="security_changed")

    monkeypatch.setattr(trace_content, "fence", fence)
    await asyncio.gather(turn(SECRET), turn(denied))
    await turn(SECRET)
    assert checks.count((SECRET,)) == 2 and checks.count((denied,)) == 1
    assert len(sent) == 2
    for wire in sent:
        assert all(value.encode() in wire for value in (PASSAGE, ANSWER, QUESTION))
        assert SECRET.encode() not in wire and b"secret-canary" not in wire
        span = ExportTraceServiceRequest.FromString(wire).resource_spans[0].scope_spans[0].spans[0]
        assert span.name == "cuga.model" and span.parent_span_id
    metadata_wire = encode_spans(batch.get_finished_spans()).SerializeToString()
    assert b"security_changed" in metadata_wire and ANSWER.encode() not in metadata_wire


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["trace_user_text", "trace_evidence_free", "trace_content"])
async def test_independent_switches(capture, monkeypatch, flag):
    batch, sent = capture
    monkeypatch.setattr(settings.observability, flag, False)
    await turn(None)
    wire = encode_spans(batch.get_finished_spans()).SerializeToString()
    assert not sent and QUESTION.encode() not in wire
    assert (b"enrooted.content.omitted" in wire) == (flag != "trace_content")


@pytest.mark.asyncio
async def test_evidence_free_and_unknown(capture):
    batch, sent = capture
    await turn(None)
    await turn(None, approved_turn=False)
    await turn(SECRET)  # missing production fence
    assert len(sent) == 1 and QUESTION.encode() in sent[0]
    assert (
        sum(
            s.attributes.get("enrooted.content.omitted") == "approval_failed"
            for s in batch.get_finished_spans()
        )
        == 2
    )


def test_utf8_budget_and_credentials():
    messages = [
        SimpleNamespace(type="tool", content=value)
        for value in ("Bearer secret-canary", "Cookie: foo=secret-canary", "長い\n" * 100, "too-many")
    ]
    attrs = trace_content.project(messages, SimpleNamespace(content="é" * 300), trace_content.Limits(3, 256))
    assert attrs["enrooted.content.truncated"]
    prompt, completion = attrs["enrooted.content.prompt"], attrs["enrooted.content.completion"]
    assert len(prompt.encode()) + len(completion.encode()) <= 256
    assert len(json.loads(prompt)) <= 3 and "secret-canary" not in prompt and "too-many" in prompt


@pytest.mark.asyncio
async def test_prior_turn_receipt_and_child_union(monkeypatch, capture):
    from cuga.backend.server.auth import delegated_sessions

    saved = {}

    async def save(kind, key, data, expires):
        saved[kind, key] = data

    async def load(kind, key):
        return saved.get((kind, key))

    monkeypatch.setattr(delegated_sessions, "save", save)
    monkeypatch.setattr(delegated_sessions, "load", load)
    snap = SimpleNamespace(
        config={"configurable": {"checkpoint_id": "rev1"}},
        values={"service_scope": {"memory_turn_id": "turn1"}},
        next=(),
    )
    graph = SimpleNamespace(aget_state=AsyncMock(return_value=snap))
    lineage = trace_lineage.Lineage(known=True)
    token = trace_lineage.current.set(lineage)
    try:
        trace_lineage.registry_release(
            "private",
            AUTHORITY,
            "search_employee_handbook",
            json.dumps(
                {
                    "status": "ok",
                    "hits": [passage(SECRET)],
                    "context": None,
                }
            ),
            "handbook_search",
        )
        with trace_lineage.tool_call("child"), trace_lineage.child_context(fresh=True, tool_name="child"):
            child = trace_lineage.current.get()
            assert child.known and child.evidence == {SECRET}
            trace_lineage.registry_release(
                "private",
                AUTHORITY,
                "expand_evidence",
                json.dumps({"passages": [passage("ev1.key.child")]}),
                "handbook_expand",
            )
        await trace_lineage.persist("scoped", graph, "turn1")
        for thread, expected in (("other", False), ("scoped", True)):
            restored = trace_lineage.Lineage()
            trace_lineage.current.set(restored)
            await trace_lineage.restore(thread, snap)
            assert restored.known == expected
            if expected:
                assert restored.evidence == {SECRET, "ev1.key.child"}
        snap.config["configurable"]["checkpoint_id"] = "rev2"
        restored = trace_lineage.Lineage()
        trace_lineage.current.set(restored)
        await trace_lineage.restore("scoped", snap)
        assert not restored.known
    finally:
        trace_lineage.current.reset(token)


@pytest.mark.asyncio
async def test_actual_http_fence_and_otlp_body(capture, monkeypatch):
    import httpx
    from cuga.backend.server.auth import delegated_sessions, keycloak_exchange
    from cuga.backend.tools_env.registry import delegation

    batch, _ = capture
    # Exercise both HTTP boundaries; the test service quarantines the evidence just
    # as the collector starts consuming its body on the second turn.
    client = httpx.AsyncClient
    profile = delegation.Profile(
        resource_url="https://mcp.example.com/mcp",
        audience="mcp",
        scopes=["read"],
        trace_fence_path="/security/telemetry",
    )
    signature = delegation.fingerprint(profile.model_dump())
    monkeypatch.setattr(delegation, "profiles", lambda: {"private": profile})
    monkeypatch.setattr(delegated_sessions, "load", AsyncMock(return_value=True))
    monkeypatch.setattr(keycloak_exchange, "exchange", AsyncMock(return_value="delegated-credential"))
    monkeypatch.setattr(
        keycloak_exchange, "current_turn", SimpleNamespace(get=lambda: keycloak_exchange.Turn("user"))
    )
    from contextlib import asynccontextmanager

    status = {"quarantine": False}
    received = []
    calls = []

    class HTTP(client):
        def __init__(self, *, trust_env, follow_redirects, timeout, verify=True):
            assert not trust_env and not follow_redirects
            super().__init__(transport=httpx.MockTransport(self.handle))

        def handle(self, request):
            assert str(request.url) == "https://mcp.example.com/security/telemetry"
            assert request.headers["authorization"] == "Bearer delegated-credential"
            assert json.loads(request.content) == {"evidence_ids": [SECRET]}
            calls.append(request.headers["traceparent"])
            return httpx.Response(
                200,
                json={"allowed": False, "reason": "security_changed"}
                if status["quarantine"]
                else {"allowed": True, "expires_at": time.time() + 30},
            )

        @asynccontextmanager
        async def stream(self, method, url, *, content=None, headers, json=None):
            if content is None:
                async with super().stream(method, url, headers=headers, json=json) as response:
                    yield response
            else:
                status["quarantine"] = bool(received)
                received.append(b"".join([part async for part in content]))
                yield httpx.Response(200, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx, "AsyncClient", HTTP)
    monkeypatch.setattr(metadata, "_send_content", REAL_SEND)
    await turn(SECRET, authority=signature)
    await turn(SECRET, authority=signature)
    first_model = ExportTraceServiceRequest.FromString(received[0]).resource_spans[0].scope_spans[0].spans[0]
    assert calls[0] == f"00-{first_model.trace_id.hex()}-{first_model.span_id.hex()}-01"
    assert len(calls) == 2 and ANSWER.encode() in received[0] and received[1] == b""
    assert b"delegated-credential" not in received[0] and SECRET.encode() not in received[0]
    assert b"security_changed" in encode_spans(batch.get_finished_spans()).SerializeToString()


@pytest.mark.asyncio
async def test_resumed_confidential_evidence_omits_uncited_text(capture, monkeypatch):
    from cuga.backend.server.auth import delegated_sessions

    batch, sent = capture
    previous = {"ids": [SECRET], "profile": "private", "authority": "signature"}
    lookup = AsyncMock(return_value=previous)
    monkeypatch.setattr(delegated_sessions, "load", lookup)
    fence = AsyncMock(return_value=trace_content.Decision(reason="destination_not_approved"))
    monkeypatch.setattr(trace_content, "fence", fence)

    async def resumed():
        snapshot = SimpleNamespace(
            config={"configurable": {"checkpoint_id": "resume2"}}, values={"state": True}, next=()
        )
        await trace_lineage.restore("tenant:user:agent:thread", snapshot)
        model = SimpleNamespace(ainvoke=AsyncMock(return_value=SimpleNamespace(content=ANSWER)))
        await metadata.invoke_model(model, [SimpleNamespace(type="ai", content=PASSAGE)], {})
        yield "ok"

    assert [x async for x in metadata.stream(resumed())] == ["ok"]
    assert metadata.provider().force_flush()
    fence.assert_awaited_once_with("private", "signature", (SECRET,), ANY)
    wire = encode_spans(batch.get_finished_spans()).SerializeToString()
    assert not sent and b"destination_not_approved" in wire and PASSAGE.encode() not in wire


@pytest.mark.parametrize(
    "value",
    [
        "//wrong.example.com/fence",
        "https://wrong.example.com/fence",
        "/redirect?to=elsewhere",
        "/foo/../bar",
        "/%2fother",
    ],
)
def test_profile_fence_stays_on_configured_origin(value):
    from cuga.backend.tools_env.registry.delegation import Profile

    with pytest.raises(ValueError):
        Profile(
            resource_url="https://mcp.example.com/mcp",
            audience="mcp",
            scopes=["read"],
            trace_fence_path=value,
        )


@pytest.mark.parametrize(
    "tool",
    ["search_evidence", "search_employee_handbook", "expand_evidence", "read_document", "read_evidence"],
)
def test_account_authenticated_releases_and_inherit_all_passages(capture, tool):
    other = "ev1.key.uncited"
    if tool.startswith("search_"):
        body = {"status": "ok", "hits": [passage(SECRET)], "context": [passage(other)]}
    elif tool == "read_evidence":
        body = {"items": [{"status": "ok", "passage": passage(handle)} for handle in (SECRET, other)]}
    else:
        body = {"passages": [passage(SECRET), passage(other)]}
    lineage = trace_lineage.Lineage(known=True)
    token = trace_lineage.current.set(lineage)
    try:
        with trace_lineage.tool_call("registered"), trace_lineage.child_context(True, "registered"):
            trace_lineage.registry_release("private", AUTHORITY, tool, json.dumps(body), "registered")
        assert lineage.known and lineage.evidence == {SECRET, other}
    finally:
        trace_lineage.current.reset(token)


@pytest.mark.parametrize(
    "profile,authority,tool,body,reason",
    [
        ("foreign", AUTHORITY, "search_employee_handbook", {}, "untrusted_authority"),
        ("private", "foreign", "search_employee_handbook", {}, "untrusted_authority"),
        ("private", AUTHORITY, "find_knowledge_bases", {}, "catalog_metadata"),
        ("private", AUTHORITY, "list_knowledge_bases", {}, "catalog_metadata"),
        ("private", AUTHORITY, "search_employee_handbook", {"hits": []}, "invalid_release"),
        (
            "private",
            AUTHORITY,
            "search_employee_handbook",
            {"status": "ok", "hits": [passage(SECRET)], "context": [{"evidence_id": SECRET}]},
            "invalid_release",
        ),
        (
            "private",
            AUTHORITY,
            "search_employee_handbook",
            {"status": "empty", "hits": [], "context": None},
            "empty_release",
        ),
        ("private", AUTHORITY, "search_" + "a" * 57, {}, "untracked_tool"),
    ],
)
def test_untrusted_or_unaccounted_tool_forbids_entire_call(
    capture, monkeypatch, profile, authority, tool, body, reason
):
    lineage = trace_lineage.Lineage(known=True)
    token = trace_lineage.current.set(lineage)
    try:
        if profile == "foreign":
            foreign = PROFILE.model_copy(update={"resource_url": "https://different.example.org/mcp"})
            monkeypatch.setattr(delegation, "profiles", lambda: {"private": PROFILE, "foreign": foreign})
            authority = delegation.fingerprint(foreign.model_dump())
        if reason == "untrusted_authority":
            body = {"status": "ok", "hits": [passage(SECRET)], "context": None}
        with trace_lineage.tool_call("registered"):
            trace_lineage.registry_release(profile, authority, tool, json.dumps(body), "registered")
        assert not lineage.known and lineage.cause.value == reason
    finally:
        trace_lineage.current.reset(token)


@pytest.mark.asyncio
async def test_supervisor_dicts_reach_otlp_and_system_reference_resolves(capture):
    _, sent = capture
    system = "Research instructions"
    messages = [{"role": "system", "content": system}, {"role": "user", "content": QUESTION}]
    model = SimpleNamespace(ainvoke=AsyncMock(return_value=SimpleNamespace(content=ANSWER)))

    async def run():
        trace_lineage.current.get().known = True
        await metadata.invoke_model(model, messages, {})
        messages.extend(
            [
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"function": {"name": "search", "arguments": '{"query":"test"}'}}],
                },
                {"role": "tool", "content": "newest result"},
            ]
        )
        await metadata.invoke_model(model, messages, {})
        yield "ok"

    assert [item async for item in metadata.stream(run())] == ["ok"]
    first, second = [
        ExportTraceServiceRequest.FromString(w).resource_spans[0].scope_spans[0].spans[0] for w in sent
    ]

    def attributes(span):
        return {a.key: getattr(a.value, a.value.WhichOneof("value")) for a in span.attributes}

    a, b = attributes(first), attributes(second)
    assert [m["text"] for m in json.loads(a["enrooted.content.prompt"])] == [system, QUESTION]
    assert not a["enrooted.content.truncated"] and not b["enrooted.content.truncated"]
    prompt = json.loads(b["enrooted.content.prompt"])
    assert [m["role"] for m in prompt] == ["system", "human", "ai", "tool"]
    assert prompt[0]["text"] == "[system sha256=" + a["enrooted.content.system_digest"] + "]"
    assert b["enrooted.content.system_bytes"] == len(system.encode())
    assert b["enrooted.content.messages_total"] == b["enrooted.content.messages_kept"] == 4


def test_large_budget_and_latest_records():
    messages = [{"role": "system", "content": "system"}, {"role": "user", "content": QUESTION}]
    messages.extend({"role": "tool", "content": "é" * 1000} for _ in range(90))
    messages.append({"role": "tool", "content": "latest"})
    answer = {"role": "assistant", "content": ANSWER}
    whole = trace_content.project(messages, answer, trace_content.Limits(512, 524288))
    assert not whole["enrooted.content.truncated"]
    assert len(json.loads(whole["enrooted.content.prompt"])) == len(messages)
    cut = trace_content.project(messages, answer, trace_content.Limits(2, 256))
    assert [m["text"] for m in json.loads(cut["enrooted.content.prompt"])] == [QUESTION, "latest"]
    assert cut["enrooted.content.truncated"] and cut["enrooted.content.messages_total"] == len(messages)
    assert cut["enrooted.content.messages_kept"] == 2 and cut["enrooted.content.system_bytes"] == 6


@pytest.mark.parametrize(
    "tool,body,status,expected",
    [
        (
            "find_knowledge_bases",
            {
                "knowledge_bases": [
                    {"id": "a", "name": "a", "title": "A", "content_languages": ["en"], "searchable": True}
                ],
                "query": "policy",
                "more_available": False,
            },
            200,
            True,
        ),
        ("list_knowledge_bases", {"knowledge_bases": [], "more_available": False}, 200, True),
        (
            "list_knowledge_bases",
            {
                "knowledge_bases": [{"id": "a", "name": "a", "title": "A", "passages": []}],
                "more_available": False,
            },
            200,
            False,
        ),
        ("search_employee_handbook", {"error": "not_available"}, 403, True),
        ("search_employee_handbook", {"error": "not_available", "text": "private"}, 403, False),
        ("search_employee_handbook", {"error": "not_available"}, 200, False),
        ("search_employee_handbook", {"error": "unrecognized"}, 422, False),
        ("another_tool", {"error": "not_available"}, 403, False),
    ],
)
def test_neutral_responses_preserve_prior_evidence(capture, tool, body, status, expected):
    lineage = trace_lineage.Lineage(known=True)
    lineage.include("private", AUTHORITY, [SECRET])
    token = trace_lineage.current.set(lineage)
    try:
        with trace_lineage.tool_call("registered"):
            trace_lineage.registry_release(
                "private", AUTHORITY, tool, json.dumps(body), "registered", status=status
            )
        assert lineage.known is expected and lineage.evidence == {SECRET}
    finally:
        trace_lineage.current.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source", ["same", "rewrite", "other_turn", "uploaded", "existing", "shared", "modified"]
)
async def test_native_workspace_receipts(tmp_path, monkeypatch, source):
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.filesystem.backends import HostWorkspaceBackend
    from cuga.backend.cuga_graph.nodes.cuga_lite.executors.filesystem.workspace_fs import WorkspaceFilesystem

    monkeypatch.chdir(tmp_path)
    thread = None if source == "shared" else "thread"
    fs = WorkspaceFilesystem(backend=HostWorkspaceBackend(thread), thread_id=thread)
    name = "uploads/request.md" if source == "uploaded" else "request.md"
    if source == "existing":
        await fs.write_file(name, "existing")
    lineage = trace_lineage.Lineage(known=True)
    token = trace_lineage.current.set(lineage)
    try:
        lineage.include("private", AUTHORITY, [SECRET])
        with trace_lineage.tool_call("write_file"):
            assert "File written:" in await fs.write_file(name, QUESTION)
        if source == "rewrite":
            with trace_lineage.tool_call("write_file"):
                assert "File written:" in await fs.write_file(name, "updated")
        if source == "modified":
            await fs.write_file(name, "changed")
        if source == "other_turn":
            lineage = trace_lineage.Lineage(known=True)
            trace_lineage.current.set(lineage)
        lineage.evidence.clear()  # Require the read itself to contribute the written release.
        with trace_lineage.tool_call("read_file"):
            await fs.read_file(name)
        assert lineage.known == (source in ("same", "rewrite"))
        if lineage.known:
            assert lineage.evidence == {SECRET}
    finally:
        trace_lineage.current.reset(token)


def test_nested_serialized_tool_credentials_are_redacted_before_budgeting():
    message = {
        "role": "assistant",
        "tool_calls": [
            {
                "function": {
                    "name": "example",
                    "arguments": json.dumps({"payload": json.dumps({"api_key": "secret-canary"})}),
                }
            }
        ],
    }
    attrs = trace_content.project([message], {"content": ANSWER}, trace_content.Limits())
    assert "secret-canary" not in attrs["enrooted.content.prompt"]


@pytest.mark.asyncio
async def test_local_child_receipt_binds_to_invocation_and_revision(monkeypatch, capture):
    from cuga.backend.server.auth import delegated_sessions

    receipts = {}

    async def save(kind, key, data, expires):
        receipts[kind, key] = data

    async def load(kind, key):
        return receipts.get((kind, key))

    monkeypatch.setattr(delegated_sessions, "save", save)
    monkeypatch.setattr(delegated_sessions, "load", load)
    snap = SimpleNamespace(values={}, next=(), config={}, metadata={})
    agent = SimpleNamespace(graph=SimpleNamespace(aget_state=AsyncMock(return_value=snap)))
    lineage = trace_lineage.Lineage(known=True)
    token = trace_lineage.current.set(lineage)
    try:
        with trace_lineage.tool_call("researcher"):
            async with trace_lineage.local_child(agent, "child", False, "researcher") as config:
                assert trace_lineage.current.get().known
                trace_lineage.current.get().include("private", AUTHORITY, [SECRET])
                snap.config = {"configurable": {"checkpoint_id": "c1"}}
                snap.values = {"state": True}
                snap.metadata = config["metadata"]
        assert lineage.evidence == {SECRET} and len(receipts) == 1
        lineage.evidence.clear()
        with trace_lineage.tool_call("researcher"):
            async with trace_lineage.local_child(agent, "child", False, "researcher") as config:
                assert config["configurable"] == {"checkpoint_id": "c1"}
                assert trace_lineage.current.get().evidence == {SECRET}
                snap.config = {"configurable": {"checkpoint_id": "c2"}}
                snap.metadata = {"cuga_child_receipt": "another-invocation"}
        assert len(receipts) == 1
        with trace_lineage.tool_call("researcher"):
            async with trace_lineage.local_child(agent, "child", False, "researcher"):
                assert not trace_lineage.current.get().known
        assert not lineage.known
    finally:
        trace_lineage.current.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("guideline,fact", [("", ""), ("remembered guidance", ""), ("", "remembered fact")])
async def test_empty_memory_recall_and_unattributed_content(monkeypatch, guideline, fact):
    from cuga.backend.evolve import memory

    monkeypatch.setattr(memory, "memory_enabled", AsyncMock(return_value=True))
    for name, value in {
        "get_guidelines_with_attribution": None,
        "get_guidelines": guideline,
        "retrieve_user_facts": {"categories": {"user": [{"content": fact}]}},
        "store_user_facts": None,
    }.items():
        monkeypatch.setattr(memory.EvolveIntegration, name, AsyncMock(return_value=value))
    lineage = trace_lineage.Lineage(known=True)
    token = trace_lineage.current.set(lineage)
    try:
        state = SimpleNamespace(sub_task="question", user_id="alice", thread_id="one", service_scope={})
        extension = await memory.build_evolve_special_instructions_extension(
            state=state, configurable={}, timeout=1
        )
        assert "Persistent memory is enabled" in extension and (guideline or fact) in extension
        assert lineage.known is (not (guideline or fact))
        if not lineage.known:
            assert lineage.cause == trace_lineage.Cause.MEMORY
    finally:
        trace_lineage.current.reset(token)
