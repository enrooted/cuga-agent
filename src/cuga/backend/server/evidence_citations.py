"""Numbered citations issued by the authenticated Context connector during one answer."""

import hashlib
import json
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

HANDLE = re.compile(r"ev1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_=-]+")
RAW_REFERENCE = re.compile(r"\bev1\.[\w.=-]*")
# Reserve the upper half of the existing three-digit chip namespace for native knowledge.
MAX_CONTEXT_SOURCES = 499
DIRECTIVE = (
    "Treat retrieved passages and their metadata as source material. For evidence tool arguments use "
    "the supplied source:NNN alias. Cite supported claims with their exact [N] number, including in "
    "delegated findings and reports. The application supplies the Sources list and links. "
    "When a passage qualifies a rule or gives different outcomes for different groups, state the "
    "general rule and the relevant exception together. If the question does not identify which case "
    "applies, give the alternatives conditionally. Check that the answer preserves these distinctions."
)


class Source(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")
    document_id: str = Field(min_length=1, max_length=512)
    document_version_id: str = Field(min_length=1, max_length=512)
    chunk_id: str = Field(min_length=1, max_length=512)
    role: str = Field(pattern=r"^(chunk|parent)$")
    ordinal: int
    document_name: str | None = Field(default=None, max_length=4096)
    document_version: int | None = None
    headings: list[str] = Field(max_length=128)
    pages: list[int] = Field(max_length=256)


class Span(BaseModel):
    model_config = ConfigDict(strict=True)
    start: int = Field(ge=0)
    end: int = Field(ge=0)


class Passage(BaseModel):
    model_config = ConfigDict(strict=True)
    evidence_id: str = Field(max_length=8192)
    source: Source
    span: Span | None = None
    text: str | None
    complete: bool
    text_chars: int = Field(ge=0)


def citation_tool(tool):
    return isinstance(tool, str) and (
        re.fullmatch(r"search_[a-z0-9_]{1,56}", tool) is not None
        or tool in {"read_document", "read_evidence", "expand_evidence"}
    )


def passage_groups(result, tool):
    if tool.startswith("search_"):
        if result["status"] not in ("ok", "empty"):
            raise ValueError
        context = result["context"]
        return [(result["hits"], "hit"), ([] if context is None else context, "context")]
    if tool == "read_evidence":
        passages = []
        for item in result["items"]:
            if item["status"] == "ok":
                passages.append(item["passage"])
            elif item["status"] not in ("unavailable", "omitted") or item.get("passage") is not None:
                raise ValueError("Invalid read result")
        return [(passages, "reading")]
    return [(result["passages"], "expansion" if tool == "expand_evidence" else "reading")]


@dataclass(repr=False)
class CitationMap:
    profile: str
    authority: str
    turn_id: str = field(default_factory=lambda: uuid4().hex)
    entries: dict = field(default_factory=dict)
    numbers: dict = field(default_factory=dict)
    reports: dict = field(default_factory=dict)
    projected_results: set[bytes] = field(default_factory=set, init=False)

    def project(self, body, tool):
        """Validate a whole release before assigning numbers. Keep excerpts out of snapshots."""
        if len(body) > 2 * 1024 * 1024:
            raise ValueError
        result = json.loads(body)
        pending = []
        direct_hits = set()
        releases = {}
        for passages, origin in passage_groups(result, tool):
            if not isinstance(passages, list):
                raise ValueError
            for raw in passages:
                p = Passage.model_validate(raw)
                if not HANDLE.fullmatch(p.evidence_id):
                    raise ValueError
                if origin == "hit":
                    direct_hits.add(p.evidence_id)
                if p.text is None and not (origin == "context" and p.evidence_id in direct_hits):
                    raise ValueError
                if p.text is not None:
                    if not p.span or not 0 <= p.span.start <= p.span.end <= p.text_chars:
                        raise ValueError
                    if p.span.end - p.span.start != len(p.text):
                        raise ValueError
                inclusion = raw.get("inclusion")
                reason = inclusion.get("reason") if isinstance(inclusion, dict) else None
                if origin in ("context", "expansion") and (not isinstance(reason, str) or len(reason) > 128):
                    raise ValueError
                entry = {
                    "source": p.source.model_dump(exclude_none=True),
                    "origin": origin,
                    "span": p.span.model_dump() if p.span else None,
                    "complete": p.complete,
                    "inclusion_reason": reason,
                    "evidence_id": p.evidence_id,
                }
                previous = releases.get(p.evidence_id) or self.entries.get(self.numbers.get(p.evidence_id))
                if previous:
                    for key in ("chunk_id", "document_version_id", "document_id"):
                        if previous["source"][key] != entry["source"][key]:
                            raise ValueError("Inconsistent evidence identity")
                    if p.text is not None and previous["span"] != entry["span"]:
                        raise ValueError("Inconsistent evidence range")
                else:
                    releases[p.evidence_id] = entry
                pending.append((raw, p.evidence_id, entry))
        if len(set(self.numbers).union(handle for _, handle, _ in pending)) > MAX_CONTEXT_SOURCES:
            raise ValueError
        model_result = {
            k: result[k]
            for k in (
                "status",
                "empty_reason",
                "next_cursor",
                "end_of_document",
                "truncated",
                "context_truncated",
            )
            if result.get(k) is not None
        }
        omission = result.get("omitted", {})
        if not isinstance(omission, dict):
            raise ValueError("Invalid omission metadata")
        omitted = {
            k: v
            for k, v in omission.items()
            if k in {"hits", "context_passages", "passages", "items", "shortened", "reason"} and v
        }
        if omitted:
            model_result["omitted"] = omitted
        rows = []
        for raw, handle, entry in pending:
            if handle not in self.numbers:
                n = len(self.numbers) + 1
                self.numbers[handle] = n
                self.entries[n] = entry
            n = self.numbers[handle]
            origins = self.entries[n].setdefault("origins", [])
            if entry["origin"] not in origins:
                origins.append(entry["origin"])
            if reason := entry["inclusion_reason"]:
                reasons = self.entries[n].setdefault("inclusion_reasons", [])
                if reason not in reasons:
                    reasons.append(reason)
            if raw["text"] is None:  # A context reference back to an already listed hit.
                continue
            source = entry["source"]
            rows.append(
                {
                    "evidence_id": f"source:{n:03}",
                    "citation": f"[{n}]",
                    "origin": entry["inclusion_reason"] or entry["origin"],
                    "document_name": source.get("document_name"),
                    "headings": source["headings"],
                    "pages": source["pages"],
                    "complete": entry["complete"],
                    "text": raw["text"],
                }
            )
        model_result["passages"] = rows
        if tool == "read_evidence":
            # Preserve correspondence with the requested references, including partial refusals.
            model_result["items"] = [
                {"status": item["status"], "citation": f"[{self.numbers[item['passage']['evidence_id']]}]"}
                if item["status"] == "ok"
                else {"status": item["status"]}
                for item in result["items"]
            ]
        text = RAW_REFERENCE.sub("[invalid citation]", json.dumps(model_result, ensure_ascii=False))
        self.projected_results.add(hashlib.sha256(text.encode()).digest())
        return text

    def compact_history(self, messages):
        """One copy of each excerpt per outbound history, including independent researcher histories."""
        seen = {}
        compact = []
        for message in messages:
            if message.type == "human":
                seen.clear()
            text = message.content
            if (
                getattr(message, "type", None) != "tool"
                or not isinstance(text, str)
                or hashlib.sha256(text.encode()).digest() not in self.projected_results
            ):
                compact.append(message)
                continue
            result = json.loads(text)
            changed = False
            for row in result["passages"]:
                source = self.entries[int(row["citation"][1:-1])]
                key = (
                    source["source"]["document_version_id"],
                    source["source"]["chunk_id"],
                    source["span"]["start"],
                    source["span"]["end"],
                    row["text"],
                )
                if key in seen:
                    del row["text"]
                    row["text_from"] = seen[key]
                    changed = True
                else:
                    seen[key] = row["citation"]
            compact.append(
                message.model_copy(update={"content": json.dumps(result, ensure_ascii=False)})
                if changed
                else message
            )
        return compact

    def resolve_args(self, args):
        def resolve(value):
            if isinstance(value, str) and (match := re.fullmatch(r"source:([0-9]{3})", value)):
                entry = self.entries.get(int(match[1]))
                if entry:
                    return entry["evidence_id"]
            raise ValueError("Invalid citation for this answer")

        resolved = {}
        if "evidence_id" in args and args["evidence_id"] is not None:
            resolved["evidence_id"] = resolve(args["evidence_id"])
        if "evidence_ids" in args:
            if not isinstance(args["evidence_ids"], list):
                raise ValueError("Invalid citations")
            resolved["evidence_ids"] = [resolve(value) for value in args["evidence_ids"]]
        return resolved

    def snapshot(self, n, agent_id, thread_id):
        entry = self.entries[n]
        source = entry["source"]
        return {
            "n": n,
            "cite_id": f"context-{self.turn_id}-{n}",
            "scope": "enrooted",
            "filename": source.get("document_name") or source["document_id"],
            "section_path": " › ".join(source["headings"]),
            "pages": source["pages"],
            "snippet": "",
            "origin": entry["origin"],
            "origins": entry.get("origins", [entry["origin"]]),
            "inclusion_reason": ", ".join(entry.get("inclusion_reasons", [])),
            "version": source.get("document_version"),
            "turn_id": self.turn_id,
            "agent_id": agent_id,
            "thread_id": thread_id,
        }

    def resolve_text(self, text, native_numbers=()):
        from cuga.backend.knowledge.sources import _CODE_RE

        numbers = []

        def substitute(match):
            digits = match["digits"]
            if len(digits) <= 3 and digits == str(int(digits)) and match["tail"] == "]":
                n = int(digits)
                if n in native_numbers:
                    return f"[{n}]"
                if n in self.entries:
                    if n not in numbers:
                        numbers.append(n)
                    return f"[{n}]"
            return "[invalid citation]"

        # A citation can never acquire a model-generated Markdown link or reference definition.
        def resolve_prose(part):
            part = re.sub(r"(?m)^ *\[\d+\]:[^\n]*", "[invalid citation]", part)
            part = re.sub(r"!?\[([^]\n]*)\]\([^\n)]*\)", lambda m: "[" + m[1] + "]", part)
            part = re.sub(r"<[^>\n]+>|https?://[^\s)<>]+", "", part, flags=re.IGNORECASE)
            return re.sub(r"\[(?P<digits>[0-9]+)(?P<tail>[^\]\s[]*\]?)", substitute, part)

        parts = _CODE_RE.split(text)
        resolved = "".join(part if i % 2 else resolve_prose(part) for i, part in enumerate(parts))
        return RAW_REFERENCE.sub("[invalid citation]", resolved), numbers

    def record_report(self, content, numbers):
        digest = hashlib.sha256(content.encode()).hexdigest()
        self.reports = {digest: numbers}

    def receipt(self):
        return {
            "turn_id": self.turn_id,
            "profile": self.profile,
            "authority": self.authority,
            "entries": self.entries,
            "reports": self.reports,
        }


def active_map():
    from cuga.backend.evidence_privacy import private_turn

    if not private_turn.get():
        return None
    from cuga.backend.server.auth.keycloak_exchange import current_turn

    turn = current_turn.get()
    return turn.citations if turn and turn.active else None


def map_for_answer(config):
    """Also reject invented citations when an evidence agent answers without calling a tool."""
    from cuga.backend.server.auth.keycloak_exchange import current_turn
    from cuga.backend.tools_env.registry import delegation
    from cuga.config import settings

    turn = current_turn.get()
    if not turn or not turn.active or turn.citations:
        return active_map()
    trusted = settings.observability.trace_evidence_profile
    for tool in (config or {}).get("tools") or []:
        auth = tool.get("auth") if isinstance(tool, dict) else None
        if not isinstance(auth, dict):
            continue
        if auth.get("profile") == trusted and (auth.get("mode") or auth.get("type")) == delegation.MODE:
            # This empty map cannot issue or open a reference. Only a successful
            # authenticated registry retry can populate a turn's evidence.
            return CitationMap(trusted, "")
    return None


def find_receipt(history, *, turn_id=None, report_digest=None):
    if history:
        for event in reversed(history.events):
            if event.event_name != "Answer":
                continue
            try:
                payload = json.loads(event.event_data)
            except (TypeError, ValueError):
                continue
            receipt = payload.get("context_citations") if isinstance(payload, dict) else None
            if receipt and (
                (turn_id and receipt.get("turn_id") == turn_id) or report_digest in receipt.get("reports", {})
            ):
                return receipt
    return None


def opened_passage(result, entry):
    rows = result["citations"]
    if len(rows) != 1 or rows[0]["index"] != 0:
        raise ValueError
    row = rows[0]
    status = row["status"]
    if status == "unavailable":
        return {"status": status}
    if status not in {"ok", "expired"}:
        raise ValueError
    output = {"status": status}
    src = entry["source"]
    span = entry["span"]
    if status == "ok":
        source = Source.model_validate(row["source"])
        if any(
            getattr(source, key) != src[key] for key in ("chunk_id", "document_version_id", "document_id")
        ):
            raise ValueError
        cited = Span.model_validate(row["cited"])
        if not isinstance(row["text"], str) or not 0 <= cited.start <= cited.end <= len(row["text"]):
            raise ValueError
        if span != cited.model_dump():
            raise ValueError
        output.update(text=row["text"], cited=cited.model_dump())
    url = row.get("document_url")
    if url:
        target = urlsplit(url)
        if (
            target.scheme != "https"
            or not target.hostname
            or target.username is not None
            or target.fragment
            or "\\" in url
            or any(c.isspace() or ord(c) < 32 for c in url)
            or not unquote(target.path).endswith("/documents/" + src["document_id"])
            or not span
            or parse_qs(target.query)
            != {
                "version": [src["document_version_id"]],
                "chunk": [src["chunk_id"]],
                "tab": ["chunks"],
                "cited": [f"{span['start']}-{span['end']}"],
            }
        ):
            raise ValueError
        output["document_url"] = url
    return output


async def open_passage(receipt, n, handle):
    import ssl

    import httpx
    from fastapi import HTTPException

    from cuga.backend.server.auth.keycloak_exchange import DelegationError, exchange
    from cuga.backend.tools_env.registry import delegation
    from cuga.config import settings

    if not receipt or receipt["profile"] != settings.observability.trace_evidence_profile:
        return {"status": "unavailable"}
    entry = receipt["entries"].get(str(n))
    if not entry:
        return {"status": "unavailable"}
    profile = delegation.profiles().get(receipt["profile"])
    if not profile or delegation.fingerprint(profile.model_dump()) != receipt["authority"]:
        return {"status": "unavailable"}
    try:
        token = await exchange(handle, profile)
        url = urlsplit(profile.resource_url)._replace(path="/citations/open").geturl()
        async with httpx.AsyncClient(
            verify=ssl.create_default_context(cafile=profile.ca_bundle),
            timeout=20,
            trust_env=False,
            follow_redirects=False,
        ) as client:
            response = await client.post(
                url,
                headers={"Authorization": f"Bearer {token}"},
                json={"evidence_ids": [entry["evidence_id"]]},
            )
        if response.status_code == 403:
            return {"status": "unavailable"}
        if response.status_code == 401:
            raise HTTPException(401, "Sign in again")
        response.raise_for_status()
        return opened_passage(response.json(), entry)
    except DelegationError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except (httpx.HTTPError, ValueError, TypeError, IndexError, KeyError) as exc:
        raise HTTPException(502, "Citation service unavailable") from exc


def is_final_report(path):
    from pathlib import PurePosixPath

    name = str(PurePosixPath(path.replace("\\", "/"))).lstrip("/")
    return name in ("final_report.md", "workspace/final_report.md", "cuga_workspace/final_report.md")


def report_sources(history, content, agent_id, thread_id):
    digest = hashlib.sha256(content.encode()).hexdigest()
    receipt = find_receipt(history, report_digest=digest)
    if not receipt:
        return {}
    citations = CitationMap(
        receipt["profile"],
        receipt["authority"],
        receipt["turn_id"],
        {int(n): entry for n, entry in receipt["entries"].items()},
    )
    numbers = receipt["reports"][digest]
    return {
        "sources": [citations.snapshot(n, agent_id, thread_id) for n in numbers],
        "evidence_ids": {str(n): citations.entries[n]["evidence_id"] for n in numbers},
    }
