"""Turn-local accounting for evidence that may reach a model, including uncited passages."""

import hashlib
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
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
    files: dict = field(default_factory=dict)
    sent_systems: set[str] = field(default_factory=set)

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


def record_release(profile, authority, tool, body, *, status=200):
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
        catalog = tool in {"find_knowledge_bases", "list_knowledge_bases"}
        search = isinstance(tool, str) and re.fullmatch(r"search_[a-z0-9_]{1,56}", tool)
        if status != 200:
            code = result.get("error") if isinstance(result, dict) else None
            if (catalog or search or tool in {"expand_evidence", "read_evidence", "read_document"}) and (
                isinstance(code, str)
                and result == {"error": code}
                and delegation.EVIDENCE_ERROR_STATUS.get(code) == status
            ):
                lineage.include(profile, authority, ())
                return
            raise ValueError
        if catalog:
            from cuga.backend.observability.trace_catalog import FoundCatalog, ListedCatalog

            schema = FoundCatalog if tool == "find_knowledge_bases" else ListedCatalog
            try:
                schema.model_validate(result)
            except ValueError:
                unknown(Cause.CATALOG)
                return
            lineage.include(profile, authority, ())
            return
        if search:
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
            if receipt["ids"] or receipt["profile"] or receipt["authority"]:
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


def native_tool(name):
    """Only the concrete built-in implementation can attest to the result it produced."""
    call = _tool.get()
    lineage = current.get()
    return call if call and call.name == name and lineage and lineage.known else None


def _file_version(stream):
    st = os.fstat(stream.fileno())
    return (
        st.st_dev,
        st.st_ino,
        st.st_ctime_ns,
        st.st_mtime_ns,
        st.st_size,
    )


def wrote_file(key, stream, content):
    call = native_tool("write_file")
    lineage = current.get()
    if call and (key in lineage.files or len(lineage.files) < _MAX_ITEMS) and lineage.pending == 1:
        lineage.files[key] = (
            _file_version(stream),
            hashlib.sha256(content.encode("utf-8")).digest(),
            lineage.profile,
            lineage.authority,
            frozenset(lineage.evidence),
        )
        call.accounted = True


def may_rewrite(key, stream):
    receipt = current.get().files.get(key)
    return receipt is not None and receipt[0] == _file_version(stream)


def read_file(key, stream, content):
    call = native_tool("read_file")
    lineage = current.get()
    if call and key in lineage.files:
        version, digest, profile, authority, ids = lineage.files[key]
        if version == _file_version(stream) and digest == hashlib.sha256(content.encode("utf-8")).digest():
            if profile:
                lineage.include(profile, authority, ids)
            call.accounted = True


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


def registry_release(profile, authority, tool, body, function_name, *, status=200):
    call = _tool.get()
    if call is not None:
        if call.name != function_name:
            unknown(Cause.NESTED)
            return
        call.accounted = True
    record_release(profile, authority, tool, body, status=status)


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
        elif child.profile:
            parent.include(child.profile, child.authority, child.evidence)
        if call is not None:
            call.accounted = True


@asynccontextmanager
async def local_child(agent, thread, call_scoped, tool_name):
    """Called under the SDK child checkpoint lock. Bind durable releases to an exact revision."""
    with child_context(True, tool_name):
        child = current.get()
        if child is None or not child.known or call_scoped:
            yield
            return
        config = {"configurable": {"thread_id": thread}}
        from cuga.backend.server.auth import delegated_sessions

        kind = "trace-child-evidence-v1"
        invocation = uuid.uuid4().hex
        run_config = {"metadata": {"cuga_child_receipt": invocation}}
        try:
            snapshot = await agent.graph.aget_state(config)
            if snapshot.values or snapshot.next:
                # The SDK reads and invokes the exact snapshot whose receipt we checked.
                run_config["configurable"] = {
                    "checkpoint_id": snapshot.config["configurable"]["checkpoint_id"]
                }
                receipt = await delegated_sessions.load(kind, _receipt_key(thread, snapshot))
                if not receipt or not isinstance(receipt["ids"], list):
                    unknown(Cause.CHECKPOINT)
                elif receipt["profile"] or receipt["authority"] or receipt["ids"]:
                    child.include(receipt["profile"], receipt["authority"], receipt["ids"])
        except Exception:
            unknown(Cause.CHECKPOINT)
        yield run_config
        if child.known and not child.pending:
            try:
                snapshot = await agent.graph.aget_state(config)
                if snapshot.metadata.get("cuga_child_receipt") != invocation:
                    return
                await delegated_sessions.save(
                    kind,
                    _receipt_key(thread, snapshot),
                    {"profile": child.profile, "authority": child.authority, "ids": sorted(child.evidence)},
                    time.time() + 86400,
                )
            except Exception:
                pass  # A later call at this revision requires its own receipt.
