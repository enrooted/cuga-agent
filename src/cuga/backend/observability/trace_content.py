"""Bound the text projection of a model call before it can enter an authorized OTLP transfer."""

import json
import re
from dataclasses import dataclass

# Treat credential-bearing fields as a unit: quoted JSON, HTTP headers and shell assignments can
# contain whitespace and several secrets. Never truncate a field before checking it for secrets.
_CREDENTIAL = re.compile(
    r"(?i)\b(?:authorization|proxy-authorization|set-cookie|cookie|password|passwd|"
    r"client[ _-]?secret|secret[ _-]?key|api[ _-]?key|access[_-]?token|refresh[_-]?token|"
    r"id[_-]?token|private[_-]?key|session[_-]?token|token|secret|passphrase)\b[\"']?\s*(?:[:=]|\bis\s)"
    r"|-----BEGIN [^-]*PRIVATE KEY-----|https?://[^/\s]+@"
)
_TOKEN = re.compile(
    r"(?i)\b(?:bearer|basic)\s+[^\s,;\"']+"
    r"|\b(?:ev1|rd1|cur1)\.[^\s,;\"'<>]+"
    r"|\bds\.[\w-]+|\bgAAAA[\w=-]+|\beyJ[\w-]+\.[\w-]+\.[\w-]*"
    r"|\b(?:sk-|gh[pousr]_|github_pat_)[\w-]+"
)
_MAX_FIELD = 128 * 1024


@dataclass(frozen=True)
class Limits:
    messages: int = 12
    bytes: int = 8192

    def __post_init__(self):
        if type(self.messages) is not int or not 1 <= self.messages <= 64:
            raise ValueError("trace content message limit must be between 1 and 64")
        if type(self.bytes) is not int or not 256 <= self.bytes <= 65536:
            raise ValueError("trace content byte limit must be between 256 and 65536")


def _text(value):
    # Rich content may embed base64 media or provider-specific credentials.
    if not isinstance(value, str) or len(value) > _MAX_FIELD:
        return "[omitted]", True
    if _CREDENTIAL.search(value):
        return "[redacted]", False
    return _TOKEN.sub("[redacted]", value), False


def _message_text(message):
    text, omitted = _text(message.content)
    # Only the model-visible name and arguments are eligible. Drop call IDs, provider
    # extras, binary blocks, invalid calls and response metadata.
    calls = getattr(message, "tool_calls", None)
    if calls:
        if not isinstance(calls, list) or len(calls) > 16:
            return text, True
        parts = [text]
        for call in calls:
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


def project(messages, result, limits):
    """Project plain message text only. Keep the serialized UTF-8 content within one call budget."""
    output = []
    truncated = len(messages) > limits.messages
    remaining = limits.bytes
    # Reserve room for the completion even if earlier messages fill their allowance.
    completion, omitted = _message_text(result)
    raw = completion.encode("utf-8")
    completion = raw[: remaining // 2].decode("utf-8", errors="ignore")
    truncated |= omitted or len(completion.encode()) < len(raw)
    remaining -= len(completion.encode()) + 2  # JSON array brackets
    for message in messages[: limits.messages]:
        role = getattr(message, "type", None)
        if role not in ("system", "human", "ai", "tool"):
            truncated = True
            continue
        value, omitted = _message_text(message)
        truncated |= omitted

        # JSON encoding can expand control characters. Bound the encoded record itself.
        def record(text):
            return json.dumps({"role": role, "text": text}, ensure_ascii=False, separators=(",", ":"))

        item = record(value)
        if len(item.encode()) + bool(output) > remaining:
            lo, hi = 0, min(len(value), remaining)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if len(record(value[:mid]).encode()) + bool(output) <= remaining:
                    lo = mid
                else:
                    hi = mid - 1
            item = record(value[:lo])
            truncated = True
        cost = len(item.encode()) + bool(output)
        if cost > remaining:
            break
        output.append(item)
        remaining -= cost
    return {
        "enrooted.content.prompt": "[" + ",".join(output) + "]",
        "enrooted.content.completion": completion,
        "enrooted.content.truncated": truncated,
    }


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
    attrs.update(project(messages, result, Limits(config.trace_message_limit, config.trace_byte_limit)))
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

    return await send(destination, wire, authorize)
