"""Authenticated Context releases, durable answer/report references, and fresh passage reads."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cuga.backend.server import evidence_citations as citations
from cuga.backend.server.auth import keycloak_exchange as exchange
from cuga.backend.tools_env.registry import delegation

pytestmark = pytest.mark.unit

SOURCE = {
    "document_id": "doc_a",
    "document_version_id": "v1",
    "chunk_id": "chunk_a",
    "document_name": "<Handbook>.pdf",
    "document_version": 2,
    "role": "chunk",
    "ordinal": 0,
    "pages": [2],
    "headings": ["Terms", "Notice"],
}
LINK = "https://workspace.example.com/documents/doc_a?version=v1&tab=chunks&chunk=chunk_a&cited=1-3"


def passage(index=1):
    return {
        "source": SOURCE,
        "complete": False,
        "span": {"start": 1, "end": 3},
        "text_chars": 5,
        "text": "😀å",
        "evidence_id": f"ev1.key.release{index}",
    }


def result(tool, index=1):
    row = passage(index)
    if tool.startswith("search"):
        return {
            "status": "ok",
            "hits": [row],
            "context": [
                dict(row, text=None, span=None, inclusion={"reason": "direct_hit"}),
                dict(passage(2), inclusion={"reason": "neighbor"}),
            ],
        }
    if tool == "read_evidence":
        return {"items": [{"status": "ok", "passage": row}, {"status": "unavailable"}]}
    if tool == "expand_evidence":
        row["inclusion"] = {"reason": "neighbor"}
    return {"passages": [row]}


@pytest.mark.parametrize("tool", ["search_evidence", "search_handbook"])
def test_answer_report_and_fresh_reads(tool):
    book = citations.CitationMap("enrooted", "destination")
    model_text = book.project(json.dumps(result(tool)), tool)
    assert "ev1." not in model_text and "source:001" in model_text
    assert book.entries[1]["origin"] == "hit" and book.entries[2]["origin"] == "context"
    assert book.entries[2]["inclusion_reason"] == "neighbor"
    assert book.entries[1]["origins"] == ["hit", "context"]
    for index, name in enumerate(("expand_evidence", "read_evidence", "read_document"), 3):
        book.project(json.dumps(result(name, index)), name)
    assert [entry["origin"] for entry in book.entries.values()] == [
        "hit",
        "context",
        "expansion",
        "reading",
        "reading",
    ]
    assert book.resolve_args({"evidence_ids": ["source:001", "source:003"]}) == {
        "evidence_ids": ["ev1.key.release1", "ev1.key.release3"]
    }
    for invalid in ("source:000", "source:0022", "source:00", "ev1.key.release1"):
        with pytest.raises(ValueError):
            book.resolve_args({"evidence_id": invalid})
    text, numbers = book.resolve_text("Seven [1](https://bad.example), thirty [2] [2]. [888] [01] [1z] [2")
    assert text == "Seven [1], thirty [2] [2]. " + " ".join(["[invalid citation]"] * 4)
    assert numbers == [1, 2]
    assert book.resolve_text("Code `values[1]` and prose [2]") == ("Code `values[1]` and prose [2]", [2])
    report = "Seven [1]. Thirty [3]."
    _, report_numbers = book.resolve_text(report)
    book.record_report(report, report_numbers)
    receipt = json.loads(json.dumps(book.receipt()))
    assert "😀" not in json.dumps(receipt, ensure_ascii=False) and "text" not in receipt["entries"]["1"]
    history = SimpleNamespace(
        events=[SimpleNamespace(event_name="Answer", event_data=json.dumps({"context_citations": receipt}))]
    )
    assert citations.find_receipt(history, turn_id=book.turn_id) == receipt
    assert citations.find_receipt(history, turn_id="another-answer") is None
    assert citations.report_sources(history, report + "!", "agent", "thread") == {}
    saved = citations.report_sources(history, report, "agent", "thread")
    assert saved["evidence_ids"] == {"1": "ev1.key.release1", "3": "ev1.key.release3"}
    assert saved["sources"][0]["section_path"] == "Terms › Notice"
    assert saved["sources"][0]["snippet"] == ""


def test_rejects_malformed_release_atomically():
    book = citations.CitationMap("enrooted", "authority")
    data = result("search_evidence")
    data["context"][-1]["span"]["end"] = 20
    with pytest.raises(ValueError):
        book.project(json.dumps(data), "search_evidence")
    assert not book.entries


@pytest.mark.asyncio
async def test_bound_registration_and_concurrent_researchers(monkeypatch):
    from cryptography.fernet import Fernet
    from cuga.backend.tools_env.registry.utils import api_utils

    profile = delegation.Profile(resource_url="https://context.example/mcp", audience="mcp", scopes=["read"])
    monkeypatch.setenv("CUGA_REGISTRY_BINDING_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("CUGA_DELEGATION_CONFIG", "fixture")
    monkeypatch.setattr(delegation, "profiles", lambda: {"enrooted": profile, "other": profile})
    monkeypatch.setattr(exchange, "exchange", AsyncMock(return_value="test-credential"))
    monkeypatch.setattr(exchange.delegated_sessions, "load", AsyncMock(return_value=True))
    monkeypatch.setattr(api_utils, "get_registry_base_url", lambda: "http://127.0.0.1:8000")

    async def call(profile_name, tool, args, index):
        payload = {"function_name": "registered_" + tool, "args": args}
        binding = {
            "profile": profile_name,
            "tool": tool,
            "request": delegation.fingerprint(payload),
            "destination": delegation.fingerprint(profile.model_dump()),
        }

        class Response:
            def __init__(self, status, body):
                self.status, self.body = status, json.dumps(body)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return None

            async def text(self):
                return self.body

        def post(url, *, json, headers, timeout, allow_redirects):
            if delegation.HEADER not in headers:
                return Response(401, {"error": delegation.CHALLENGE, "binding": delegation.seal(binding)})
            cred = delegation.unseal(headers[delegation.HEADER])
            assert cred["binding"] == {**binding, "request": delegation.fingerprint(json)}
            if tool == "read_evidence":
                assert json["args"] == {"evidence_ids": ["ev1.key.release1"]}
                assert payload["args"] == {"evidence_ids": ["source:001"]}
            return Response(200, result(tool, index))

        return await api_utils._post_registry_call(
            SimpleNamespace(post=post), "http://127.0.0.1:8000/functions/call", payload, 10
        )

    async with exchange.bind_turn(SimpleNamespace(state=SimpleNamespace(delegated_session="alice"))):
        empty = citations.map_for_answer(
            {"tools": [{"auth": {"mode": delegation.MODE, "profile": "enrooted"}}]}
        )
        assert empty.resolve_text("Invented [4](https://foreign.example)") == (
            "Invented [invalid citation]",
            [],
        )
        await call("other", "search_handbook", {}, 999)
        assert citations.active_map() is None
        await asyncio.gather(
            call("enrooted", "search_handbook", {}, 1), call("enrooted", "search_evidence", {}, 3)
        )
        assert set(citations.active_map().numbers) == {f"ev1.key.release{i}" for i in [1, 2, 3]}
        await call("enrooted", "read_evidence", {"evidence_ids": ["source:001"]}, 1)
        await call("other", "search_evidence", {}, 999)
        assert "ev1.key.release999" not in citations.active_map().numbers
    async with exchange.bind_turn(SimpleNamespace(state=SimpleNamespace(delegated_session="bob"))):
        status, _ = await call("enrooted", "read_evidence", {"evidence_ids": ["source:001"]}, 1)
        assert status == 400


def test_open_preserves_only_authorized_span_and_exact_link():
    entry = passage()
    row = {
        "index": 0,
        "status": "ok",
        "source": SOURCE,
        "text": "a😀åbc",
        "cited": entry["span"],
        "document_url": LINK,
    }

    def open_row(**changes):
        return citations.opened_passage({"citations": [dict(row, **changes)]}, entry)

    assert open_row()["text"][1:3] == "😀å"
    assert open_row(status="unavailable") == {"status": "unavailable"}
    assert open_row(status="expired") == {"status": "expired", "document_url": LINK}
    for bad in (
        {"cited": {"start": 0, "end": 3}},
        {"source": dict(SOURCE, chunk_id="other")},
        {"document_url": "javascript:alert(1)"},
        {"document_url": LINK.replace("v1", "v2")},
    ):
        with pytest.raises(ValueError):
            open_row(**bad)


def test_model_projection_keeps_passages_and_followup_controls():
    book = citations.CitationMap("enrooted", "authority")
    search = dict(result("search_evidence"), run_id="run_foo", pipeline_version=42, context_truncated=True)
    view = json.loads(book.project(json.dumps(search), "search_evidence"))
    assert view["context_truncated"] and len(view["passages"]) == 2
    assert view["passages"][0] == {
        "evidence_id": "source:001",
        "citation": "[1]",
        "origin": "hit",
        "document_name": "<Handbook>.pdf",
        "headings": ["Terms", "Notice"],
        "pages": [2],
        "complete": False,
        "text": "😀å",
    }
    for field in ("document_id", "chunk_id", "document_version_id", "run_id", "pipeline_version"):
        assert field not in json.dumps(view)
    assert book.entries[1]["source"]["chunk_id"] == "chunk_a"
    read = json.loads(book.project(json.dumps(result("read_evidence")), "read_evidence"))
    assert read["items"] == [{"status": "ok", "citation": "[1]"}, {"status": "unavailable"}]
    doc = dict(result("read_document"), next_cursor="rd1.cursor", end_of_document=False)
    view = json.loads(book.project(json.dumps(doc), "read_document"))
    assert view["next_cursor"] == "rd1.cursor" and not view["end_of_document"]
    empty = dict(status="empty", empty_reason="below_min_score", hits=[], context=None)
    assert json.loads(book.project(json.dumps(empty), "search_handbook"))["empty_reason"] == "below_min_score"


def test_repeated_passage_is_compacted_only_in_the_current_researchers_history():
    from langchain_core.messages import HumanMessage, ToolMessage

    book = citations.CitationMap("enrooted", "authority")

    def message(tool, data):
        return ToolMessage(content=book.project(json.dumps(data), tool), tool_call_id=tool)

    first = message("read_document", result("read_document"))
    repeat = message("expand_evidence", result("expand_evidence", 2))
    other = ToolMessage(content='{"passages": [{"text": "foreign"}]}', tool_call_id="other")
    out = book.compact_history([first, other, repeat])
    assert out[:2] == [first, other]
    row = json.loads(out[2].content)["passages"][0]
    assert row["citation"] == "[2]" and row["text_from"] == "[1]" and "text" not in row
    assert book.compact_history([repeat]) == [repeat]
    assert book.compact_history([first, HumanMessage(content="again"), repeat])[-1] == repeat
    assert "😀å" in repeat.content


def test_variables_keep_previews_for_results_missing_from_history_or_edited():
    from langchain_core.messages import BaseMessage, ToolMessage
    from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.fc_actions import visible_result_variables
    from cuga.backend.cuga_graph.state.agent_state import VariablesManager

    manager = VariablesManager()
    value = {"text": "passage available from the tool message"}
    manager.add_variable(value, name="tool_result_a")
    manager.add_variable("still needed", name="custom")
    visible = ToolMessage(content=json.dumps(value), tool_call_id="a")
    restored = BaseMessage(type="tool", content=visible.content)
    for msg in (visible, restored):
        summary = manager.get_variables_summary(names_and_types_only=visible_result_variables([msg], manager))
        assert "## tool_result_a\n- Type: dict" in summary and value["text"] not in summary
        assert "still needed" in summary
    assert value["text"] in manager.get_variables_summary(
        names_and_types_only=visible_result_variables([], manager)
    )
    manager.add_variable("changed after the call", name="tool_result_a")
    assert not visible_result_variables([visible], manager)
