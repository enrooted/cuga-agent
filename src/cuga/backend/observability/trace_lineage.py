"""Turn-local accounting for evidence that may reach a model, including uncited passages."""

import json
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

_HANDLE = re.compile(r"ev1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_=-]+")
_MAX_ITEMS = 128
_MAX_HANDLE = 8192
_RECEIPT_KIND = "trace-evidence-v1"


@dataclass
class Lineage:
    known: bool = False
    pending: int = 0
    authority: str = ""
    profile: str = ""
    evidence: set[str] = field(default_factory=set)

    def include(self, profile, authority, handles):
        if not self.known:
            return
        if (
            not profile
            or not authority
            or self.profile not in ("", profile)
            or self.authority not in ("", authority)
        ):
            self.known = False
            return
        for handle in handles:
            if not isinstance(handle, str) or len(handle) > _MAX_HANDLE or not _HANDLE.fullmatch(handle):
                self.known = False
                return
            self.evidence.add(handle)
            if len(self.evidence) > _MAX_ITEMS:
                self.known = False
                return
        self.profile = profile
        self.authority = authority


current: ContextVar[Lineage | None] = ContextVar("cuga_trace_lineage", default=None)


def unknown():
    lineage = current.get()
    if lineage is not None:
        lineage.known = False


def record_release(profile, authority, tool, body):
    """Only call at the validated registry retry with the authenticated tool name."""
    lineage = current.get()
    if lineage is None or not lineage.known:
        return
    try:
        if len(body) > 2 * 1024 * 1024:
            raise ValueError
        result = json.loads(body)
        if tool == "search_evidence":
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
            lineage.include(profile, authority, (p["evidence_id"] for p in group))
        # Responses such as catalog metadata or an empty search can contain data
        # without an evidence handle. They cannot establish an evidence-free context.
        if not any(groups):
            unknown()
    except (ValueError, KeyError, TypeError):
        unknown()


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
            unknown()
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
            parent.known = False
        elif child.evidence:
            parent.include(child.profile, child.authority, child.evidence)
        if call is not None:
            call.accounted = True
