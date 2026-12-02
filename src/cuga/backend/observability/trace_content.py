"""Bound the text projection of a model call before it can enter an authorized OTLP transfer."""

import hashlib
import json
import re
from dataclasses import dataclass

# Treat credential-bearing fields as a unit: quoted JSON, HTTP headers and shell assignments can
# contain whitespace and several secrets. Never truncate a field before checking it for secrets.
_CREDENTIAL = re.compile(
    r"(?i)\b(?:authorization|proxy-authorization|set-cookie|cookie|password|passwd|"
    r"client[ _-]?secret|secret[ _-]?key|api[ _-]?key|access[_-]?token|refresh[_-]?token|"
    r"id[_-]?token|private[_-]?key|session[_-]?token|token|secret|passphrase)\b\\*[\"']?\s*(?:[:=]|\bis\s)"
    r"|-----BEGIN [^-]*PRIVATE KEY-----|https?://[^/\s]+@"
)
_TOKEN = re.compile(
    r"(?i)\b(?:bearer|basic)\s+[^\s,;\"']+"
    r"|\b(?:ev1|rd1|cur1)\.[^\s,;\"'<>]+"
    r"|\bds\.[\w-]+|\bgAAAA[\w=-]+|\beyJ[\w-]+\.[\w-]+\.[\w-]*"
    r"|\b(?:sk-|gh[pousr]_|github_pat_)[\w-]+"
)
_MAX_FIELD = 2 * 1024 * 1024


@dataclass(frozen=True)
class Limits:
    messages: int = 12
    bytes: int = 8192

    def __post_init__(self):
        if type(self.messages) is not int or not 1 <= self.messages <= 512:
            raise ValueError("trace content message limit must be between 1 and 512")
        if type(self.bytes) is not int or not 256 <= self.bytes <= 524288:
            raise ValueError("trace content byte limit must be between 256 and 524288")


def _text(value):
    # Rich content may embed base64 media or provider-specific credentials.
    if not isinstance(value, str) or len(value) > _MAX_FIELD:
        return "[omitted]", True
    if _CREDENTIAL.search(value):
        return "[redacted]", False
    return _TOKEN.sub("[redacted]", value), False


def _message_text(message):
    content = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
    if isinstance(content, list):
        # Only plain text blocks are part of this projection.
        parts = [
            block["text"]
            for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        ]
        omitted = len(parts) != len(content)
        text, lost = _text("\n".join(parts))
        omitted |= lost
    else:
        text, omitted = (
            ("", False)
            if content is None and isinstance(message, dict) and message.get("tool_calls")
            else _text(content)
        )
    # Only the model-visible name and arguments are eligible. Drop call IDs, provider
    # extras, binary blocks, invalid calls and response metadata.
    calls = message.get("tool_calls") if isinstance(message, dict) else getattr(message, "tool_calls", None)
    if calls:
        if not isinstance(calls, list) or len(calls) > 16:
            return text, True
        parts = [text]
        for call in calls:
            if isinstance(call, dict) and isinstance(call.get("function"), dict):
                fn = call["function"]
                call = {"name": fn.get("name"), "args": fn.get("arguments")}
                # Parse serialized arguments before credential redaction.
                try:
                    call["args"] = json.loads(call["args"])
                except (ValueError, TypeError):
                    return text, True
            if not isinstance(call, dict) or not isinstance(call.get("name"), str):
                return text, True
            try:
                raw = json.dumps(
                    {"name": call["name"], "args": call["args"]}, ensure_ascii=False, allow_nan=False
                )
            except (KeyError, TypeError, ValueError):
                return text, True
            if len(raw) + sum(map(len, parts)) > _MAX_FIELD:
                return text, True
            safe, lost = _text(raw)
            parts.append(safe)
            omitted |= lost
        text = "\n".join(parts)
    return text, omitted


def _role(message):
    role = (
        message.get("role", message.get("type"))
        if isinstance(message, dict)
        else getattr(message, "type", None)
    )
    return (
        {
            "system": "system",
            "developer": "developer",
            "user": "human",
            "human": "human",
            "ai": "ai",
            "assistant": "ai",
            "tool": "tool",
        }.get(role)
        if isinstance(role, str)
        else None
    )


def _record(role, text):
    return json.dumps({"role": role, "text": text}, ensure_ascii=False, separators=(",", ":"))


def _fit_record(role, text, budget):
    item = _record(role, text)
    if len(item.encode()) <= budget:
        return item, False
    if len(_record(role, "").encode()) > budget:
        return None, True
    lo, hi = 0, min(len(text), budget)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(_record(role, text[:mid]).encode()) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return _record(role, text[:lo]), True


def project(messages, result, limits, *, known_systems=()):
    """Choose records by diagnostic priority, then serialize them in conversation order."""
    roles = [_role(m) for m in messages]
    newest = list(reversed(range(len(messages))))
    # Reserve space for the latest question and tool reply even across a long series of model calls.
    priority = sorted(
        (
            i
            for role in ("human", "tool")
            if (i := next((j for j in newest if roles[j] == role), None)) is not None
        ),
        reverse=True,
    )
    order = list(dict.fromkeys(priority + newest))[: limits.messages]
    completion, truncated = _message_text(result)
    raw = completion.encode("utf-8", errors="replace")
    records = {}
    # Report the system fingerprint even when the message cap excludes its record.
    system_indices = [i for i, role in enumerate(roles) if role == "system"]
    system = None
    if len(system_indices) == 1:
        system_index = system_indices[0]
        system_text, system_omitted = _message_text(messages[system_index])
        data = system_text.encode("utf-8")
        system = (hashlib.sha256(data).hexdigest(), len(data))
    for i in order:
        role = roles[i]
        if role is None:
            truncated = True
            continue
        if role == "system" and system:
            value, omitted = system_text, system_omitted
            if system[0] in known_systems:
                value = "[system sha256=" + system[0] + "]"
        else:
            value, omitted = _message_text(messages[i])
        truncated |= omitted
        records[i] = (role, value)
    sizes = {i: len(_record(*record).encode()) for i, record in records.items()}
    available = limits.bytes - 2
    total = sum(sizes.values()) + max(0, len(sizes) - 1)
    completion_budget = min(len(raw), max(available - total, available // 2))
    completion = raw[:completion_budget].decode("utf-8", errors="ignore")
    truncated |= len(completion.encode()) != len(raw)
    remaining = available - len(completion.encode())
    kept = {}
    for i, (role, text) in records.items():
        budget = remaining - bool(kept)
        if i in priority:
            pending = [j for j in priority if j in records and j != i and j not in kept]
            if pending:
                budget -= min(max(0, budget // 2), sizes[pending[0]] + 1)
        item, cut = _fit_record(role, text, budget)
        truncated |= cut
        if item is not None:
            kept[i] = item
            remaining -= len(item.encode()) + (len(kept) > 1)
    attrs = {
        "enrooted.content.prompt": "[" + ",".join(kept[i] for i in sorted(kept)) + "]",
        "enrooted.content.completion": completion,
        "enrooted.content.truncated": truncated or len(kept) != len(messages),
        "enrooted.content.messages_total": len(messages),
        "enrooted.content.messages_kept": len(kept),
    }
    if system:
        digest, size = system
        attrs.update({"enrooted.content.system_digest": digest, "enrooted.content.system_bytes": size})
    return attrs


def enabled():
    from cuga.config import settings

    return getattr(settings.observability, "trace_content", False) is True


OMISSIONS = frozenset({"destination_not_approved", "security_changed", "approval_expired", "approval_failed"})


@dataclass(frozen=True)
class Decision:
    allowed: bool = False
    reason: str = "approval_failed"
    expires: float = 0


async def fence(profile_name, authority, evidence_ids, traceparent):
    """Call the operator-configured decide-and-fence endpoint as the current MCP user."""
    import ssl
    from urllib.parse import urlsplit
    import httpx

    from cuga.backend.server.auth import delegated_sessions, keycloak_exchange
    from cuga.backend.tools_env.registry import delegation

    from cuga.config import settings

    if profile_name != settings.observability.trace_evidence_profile:
        return Decision()
    turn = keycloak_exchange.current_turn.get()
    if not turn or not turn.active:
        return Decision()
    profile = delegation.profiles().get(profile_name)
    if (
        not profile
        or not profile.trace_fence_path
        or delegation.fingerprint(profile.model_dump()) != authority
    ):
        return Decision()
    url = urlsplit(profile.resource_url)._replace(path=profile.trace_fence_path).geturl()
    token = await keycloak_exchange.exchange(turn.handle, profile)
    if not turn.active or not await delegated_sessions.load("session", turn.handle):
        return Decision()
    async with httpx.AsyncClient(
        verify=ssl.create_default_context(cafile=profile.ca_bundle),
        timeout=2,
        trust_env=False,
        follow_redirects=False,
    ) as client:
        async with client.stream(
            "POST",
            url,
            headers={"Authorization": "Bearer " + token, "traceparent": traceparent},
            json={"evidence_ids": list(evidence_ids)},
        ) as response:
            if response.status_code != 200:
                return Decision()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > 1024:
                    return Decision()
                data.extend(chunk)
    if not turn.active:
        return Decision()
    return parse_decision(json.loads(data))


def parse_decision(data):
    if not isinstance(data, dict):
        return Decision()
    if data.get("allowed") is False:
        reason = data.get("reason")
        if reason in ("handling_restricted", "classification_pending", "quarantined", "not_available"):
            reason = "destination_not_approved"
        return Decision(
            reason=reason if isinstance(reason, str) and reason in OMISSIONS else "approval_failed"
        )
    if (
        data.get("allowed") is True
        and type(data.get("expires_at")) in (float, int)
        and data.get("reason") is None
    ):
        return Decision(True, expires=data["expires_at"])
    return Decision()


async def transfer(span, messages, result, destination, send):
    """Prepare a bounded wire payload, then fence and submit it once within this turn."""
    import math
    import time
    from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
    from opentelemetry.sdk.trace import ReadableSpan

    from cuga.backend.observability.trace_lineage import Cause, current, diagnose
    from cuga.config import settings

    lineage = current.get()
    config = settings.observability
    if not destination or lineage is None or not lineage.known or lineage.pending:
        if lineage is not None:
            diagnose(lineage.cause if not lineage.known else Cause.PENDING, span)
        return "approval_failed"
    # The assistant and system may quote a user even if human-role records are removed.
    if config.trace_user_text is not True:
        return "destination_not_approved"
    evidence = frozenset(lineage.evidence)
    if not evidence and config.trace_evidence_free is not True:
        return "destination_not_approved"
    attrs = dict(span.attributes)
    content = project(
        messages,
        result,
        Limits(config.trace_message_limit, config.trace_byte_limit),
        known_systems=lineage.sent_systems,
    )
    attrs.update(content)
    record = ReadableSpan(
        span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=attrs,
        instrumentation_scope=span.instrumentation_scope,
        start_time=span.start_time,
        end_time=span.end_time,
    )
    wire = encode_spans([record]).SerializeToString()

    async def authorize():
        # The HTTP transport is connected and about to consume the body. The decision
        # therefore cannot expire in a DNS lookup, TLS handshake or connection pool.
        if evidence:
            parent = f"00-{span.context.trace_id:032x}-{span.context.span_id:016x}-01"
            decision = await fence(lineage.profile, lineage.authority, tuple(sorted(evidence)), parent)
            if decision.allowed is not True:
                return decision.reason if decision.reason in OMISSIONS else "approval_failed"
            if not math.isfinite(decision.expires) or decision.expires <= time.time():
                return "approval_expired"
        if not lineage.known or lineage.pending or evidence != lineage.evidence:
            return "security_changed"
        return None

    omission = await send(destination, wire, authorize)
    if omission is None and not content["enrooted.content.truncated"] and len(lineage.sent_systems) < 512:
        digest = content.get("enrooted.content.system_digest")
        if digest:
            lineage.sent_systems.add(digest)
    return omission
