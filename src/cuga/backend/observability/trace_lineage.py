"""Turn-local accounting for evidence that may reach a model, including uncited passages."""

import json
import logging
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum

_HANDLE = re.compile(r"ev1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_=-]+")
_MAX_ITEMS = 128
_MAX_HANDLE = 8192
_RECEIPT_KIND = "trace-evidence-v1"


class Cause(StrEnum):
    TURN = "unverified_turn"
    MEMORY = "memory"
    CHECKPOINT = "missing_checkpoint_receipt"
    CATALOG = "catalog_metadata"
    EMPTY = "empty_release"
    SHAPE = "invalid_release"
    AUTHORITY = "untrusted_authority"
    LIMIT = "evidence_limit"
    TOOL = "untracked_tool"
    NESTED = "different_tool"
    PENDING = "tool_in_progress"
    CHILD = "untracked_child"
    DETACHED = "detached_child"


def diagnose(cause, span):
    # Only an enum and a locally generated span ID reach this log, even on private turns.
    if os.environ.get("CUGA_TRACE_LINEAGE_DEBUG") == "1":
        logging.getLogger("uvicorn.error").info(
            "Trace content omitted reason=%s model_span=%016x", cause.value, span.context.span_id
        )


@dataclass
class Lineage:
    known: bool = False
    cause: Cause = Cause.TURN
    pending: int = 0
    authority: str = ""
    profile: str = ""
    evidence: set[str] = field(default_factory=set)

    def invalidate(self, cause):
        if self.known or self.cause == Cause.TURN:
            self.cause = cause
        self.known = False

    def include(self, profile, authority, handles):
        if not self.known:
            return
        if (
            not profile
            or not authority
            or self.profile not in ("", profile)
            or self.authority not in ("", authority)
        ):
            self.invalidate(Cause.AUTHORITY)
            return
        for handle in handles:
            if not isinstance(handle, str) or len(handle) > _MAX_HANDLE or not _HANDLE.fullmatch(handle):
                self.invalidate(Cause.SHAPE)
                return
            self.evidence.add(handle)
            if len(self.evidence) > _MAX_ITEMS:
                self.invalidate(Cause.LIMIT)
                return
        self.profile = profile
        self.authority = authority


current: ContextVar[Lineage | None] = ContextVar("cuga_trace_lineage", default=None)


def unknown(cause=Cause.TOOL):
    lineage = current.get()
    if lineage is not None:
        lineage.invalidate(cause)


def record_release(profile, authority, tool, body):
    """Only call at the validated registry retry with the authenticated tool name."""
    lineage = current.get()
    if lineage is None or not lineage.known:
        return
    from cuga.backend.tools_env.registry import delegation
    from cuga.config import settings

    try:
        # The registry authenticated the original tool and its registration. Only the
        # operator-selected evidence profile may contribute handles on the first or any later call.
        if profile != settings.observability.trace_evidence_profile:
            unknown(Cause.AUTHORITY)
            return
        configured = delegation.profiles().get(profile)
        if (
            not configured
            or not configured.trace_fence_path
            or delegation.fingerprint(configured.model_dump()) != authority
        ):
            unknown(Cause.AUTHORITY)
            return
    except Exception:
        unknown(Cause.AUTHORITY)
        return
    try:
        if len(body) > 2 * 1024 * 1024:
            raise ValueError
        result = json.loads(body)
        if tool in {"find_knowledge_bases", "list_knowledge_bases"}:
            unknown(Cause.CATALOG)
            return
        if isinstance(tool, str) and re.fullmatch(r"search_[a-z0-9_]{1,56}", tool):
            if result["status"] not in ("ok", "empty"):
                raise ValueError
            groups = (result["hits"], result["context"] if result["context"] is not None else [])
        elif tool in ("expand_evidence", "read_document"):
            groups = (result["passages"],)
        elif tool == "read_evidence":
            passages = []
            for item in result["items"]:
                if item["status"] == "ok":
                    passages.append(item["passage"])
                elif item["status"] not in ("unavailable", "omitted") or item.get("passage") is not None:
                    raise ValueError
            groups = (passages,)
        else:
            unknown()
            return
        for group in groups:
            if not isinstance(group, list):
                raise ValueError
            for passage in group:
                if not isinstance(passage["source"], dict) or not passage["source"].get(
                    "document_version_id"
                ):
                    raise ValueError
                if passage["text"] is not None and not isinstance(passage["text"], str):
                    raise ValueError
            lineage.include(profile, authority, (p["evidence_id"] for p in group))
        # Responses such as catalog metadata or an empty search can contain data
        # without an evidence handle. They cannot establish an evidence-free context.
        if not any(groups):
            unknown(Cause.EMPTY)
        elif result.get("status") == "empty":
            unknown(Cause.SHAPE)
    except (ValueError, KeyError, TypeError, RecursionError):
        unknown(Cause.SHAPE)


def _receipt_key(thread, snapshot):
    revision = snapshot.config["configurable"]["checkpoint_id"]
    if not isinstance(revision, str) or not revision:
        raise ValueError
    return json.dumps([thread, revision])


async def restore(thread, snapshot):
    lineage = current.get()
    if lineage is None or snapshot is None:
        return
    from cuga.backend.server.auth import delegated_sessions

    lineage.cause = Cause.CHECKPOINT
    try:
        if not snapshot.values and not snapshot.next:
            lineage.known = True
            return
        receipt = await delegated_sessions.load(_RECEIPT_KIND, _receipt_key(thread, snapshot))
        if receipt and isinstance(receipt["ids"], list):
            lineage.known = True
            if receipt["ids"]:
                lineage.include(receipt["profile"], receipt["authority"], receipt["ids"])
    except Exception:
        unknown()


async def persist(thread, graph, turn_id):
    lineage = current.get()
    if lineage is None or not lineage.known or lineage.pending or not turn_id:
        return
    from cuga.backend.server.auth import delegated_sessions

    try:
        snapshot = await graph.aget_state({"configurable": {"thread_id": thread}})
        if (
            not lineage.known
            or lineage.pending
            or (snapshot.values.get("service_scope") or {}).get("memory_turn_id") != turn_id
        ):
            return
        await delegated_sessions.save(
            _RECEIPT_KIND,
            _receipt_key(thread, snapshot),
            {"profile": lineage.profile, "authority": lineage.authority, "ids": sorted(lineage.evidence)},
            time.time() + 86400,
        )
    except Exception:
        # Without the receipt, later turns at this checkpoint automatically omit content.
        pass


@dataclass
class ToolCall:
    name: str | None
    accounted: bool = False


_tool: ContextVar[ToolCall | None] = ContextVar("cuga_trace_tool", default=None)


@contextmanager
def tool_call(name):
    lineage = current.get()
    if lineage is None:
        yield
        return
    call = ToolCall(name)
    lineage.pending += 1
    token = _tool.set(call)
    try:
        yield
    finally:
        _tool.reset(token)
        lineage.pending -= 1
        if not call.accounted:
            unknown()


def registry_release(profile, authority, tool, body, function_name):
    call = _tool.get()
    if call is not None:
        if call.name != function_name:
            unknown(Cause.NESTED)
            return
        call.accounted = True
    record_release(profile, authority, tool, body)


@contextmanager
def child_context(fresh, tool_name):
    """A fresh local child inherits its parent's releases. Propagate its releases on return."""
    parent = current.get()
    if parent is None:
        yield
        return
    call = _tool.get()
    child = Lineage(
        known=parent.known
        and fresh
        and parent.pending == int(call is not None)
        and (call is None or call.name == tool_name),
        cause=parent.cause if not parent.known else Cause.CHILD,
        profile=parent.profile,
        authority=parent.authority,
        evidence=set(parent.evidence),
    )
    token = current.set(child)
    tool_token = _tool.set(None)
    try:
        yield
    finally:
        _tool.reset(tool_token)
        current.reset(token)
        if not child.known or child.pending:
            parent.invalidate(child.cause if not child.known else Cause.PENDING)
        elif child.evidence:
            parent.include(child.profile, child.authority, child.evidence)
        if call is not None:
            call.accounted = True
