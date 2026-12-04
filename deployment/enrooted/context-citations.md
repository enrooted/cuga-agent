# Readable Enrooted Context citations

In Chat, select a numbered citation or its source card to read the supporting passage. The Sources panel shows the recorded document name, version, headings and pages. It highlights the text supplied to the agent and labels surrounding text as additional context. **Open in Enrooted Context** opens the exact version, chunk and cited range in the workspace.

## Configure the connector

Use the [signed-in user connector](README.md) with the Enrooted Context release that implements `POST /citations/open` beside `/mcp`. Enable `ENROOTED_MCP_CITATIONS=true` on MCP and set `ENROOTED_MCP_DOCUMENT_LINK_BASE` to the public HTTPS workspace origin. The demo configures both. CUGA uses the existing trusted evidence profile (`observability.trace_evidence_profile`, default `enrooted`) even when tracing is off. The profile's MCP audience, CA and Keycloak exchange settings also apply to passage opens.

Each open exchanges the signed-in user's credentials and asks MCP to read the passage again. An expired citation can retain its document link. Revoked or unavailable evidence yields an unavailable state. A service failure offers a retry. The saved source map contains references and display metadata. The passage shown in the panel comes from the current authorized read.

## What the model receives

A trusted evidence tool returns the passage text, document name, headings, pages, how the passage was found, completeness, the bracketed citation number and the alias for follow-up calls. Read and search results retain information about empty searches, omissions, unavailable items and how to continue a document read. The server keeps the identifiers needed to reopen the exact source.

In the function-calling loop, a result already present in the conversation appears under Available Variables with just its name and type. Each researcher receives the text on its first appearance in that researcher's conversation. If a later result contains the same excerpt, its `text_from` points to the earlier citation. A different excerpt of the same chunk still carries its own text. CUGA supplies citation instructions once in the system prompt after the connector returns evidence.

### Live comparison for issue #25

The isolated Context demo ran the two Swedish AI Act questions on the same 775 indexed chunks with Qwen3.8-27B-NVFP4. The baseline runtime files matched fork commit `a41bc1af`. The two patched runs used the same code. Counts come from the model's reported input usage in MLflow, with trace content disabled. The mean excludes the first call, which precedes evidence retrieval.

| Question | Build | Model calls | Mean input after retrieval | Final call input | Total input | Expected facts | Citations opened |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Credit risk | Baseline | 3 | 14,633 | 16,236 | 31,534 | 5/5 | 9/9 |
| Credit risk | Patched, first run | 11 | 11,315 | 15,278 | 115,415 | 5/5 | 6/6 |
| Credit risk | Patched, repeat | 6 | 8,307 | 10,794 | 43,802 | 5/5 | 6/6 |
| Bank's internal RAG agent | Baseline | 6 | 27,313 | 40,991 | 138,822 | 3/3 | 13/13 |
| Bank's internal RAG agent | Patched, first run | 7 | 12,040 | 15,789 | 74,499 | 3/3 | 16/16 |
| Bank's internal RAG agent | Patched, repeat | 7 | 12,945 | 16,946 | 79,926 | 3/3 | 20/20 |

Both patched runs included the lower ceiling for SMEs. The credit-risk question used more tokens overall because the agent made more calls. To repeat the measurement, run `./demo/cuga/demo.sh check` in the Context checkout with tracing enabled, then compare the `gen_ai.usage.input_tokens` values on the `cuga.model` spans for each question.

The patched Deep Research supervisor delegated four tasks. The demo verified all seven final-report evidence references against the original chunk digests and opened all five chat citations as the signed-in user. The baseline research run was stopped after the two AI Act questions, so the table covers the single-agent comparisons.

## Agent instructions for the Context demo

Replace the existing evidence-ID and Sources-list instructions in `demo/cuga/agent*.json` in the Context repository. Keep the existing rules about evidence quality and access.

- **Handbook, Assistant and AI Act.** “Cite each supported claim using the exact bracketed number supplied with the passage, such as [3]. When calling an evidence tool, pass the supplied evidence_id alias, such as source:003. CUGA supplies source titles and links.”
- **Research agents.** “Return each finding with the original [N] number supplied by the evidence tool. Keep that number when handing the finding to the supervisor.”
- **Deep Research supervisor.** “Preserve the researchers’ [N] numbers in final_report.md and in the chat summary. Several findings may use the same number. CUGA supplies the Sources panel.” Remove the example Python block that renumbers research findings or assembles an evidence-ID bibliography.

Numbers belong to one answer and its research team. Reopening an older answer uses that answer's map. A new search can assign a different number. A report preview gets sources only when its saved contents match the version written during that answer.

## Verify the integration

Use a separately seeded Context demo with its own Podman pod, ports, database and test users. Configure it with images built from this checkout and the agent instructions above. Run the signed-in browser test from the fork root, pointing it at **that deployment's** state directory.

```sh
CUGA_CITATION_DEMO_STATE=/path/to/isolated/demo/cuga/.demo \
  uv run pytest -m manual tests/integration/test_enrooted_context_citations.py
```

Ask Handbook for both notice periods. Open the numbered references and compare the seven-day and thirty-day rules to the highlighted passages. Ask AI Act about an article and check its recorded heading and PDF page. Repeat as Bob and after withdrawing access. An expired reference should offer only the authorized document link, when MCP supplies one.

For the Context demo's `research_check.py`, use the signed-in workspace file response for `final_report.md` (`GET /api/workspace/file?thread_id=…&path=workspace/final_report.md`). Its `evidence_ids` object maps the cited number strings to the original issued handles. Require the report's inline numbers to match the keys exactly, then pass every value through the checker's existing `open_handle(handle, key, bound)` and chunk-content digest checks. A successful passage open alone does not check the issuing user's cryptographic binding. The file's Markdown contains short numbers only.

Run the isolated unit coverage with `uv run pytest tests/unit/test_context_citations.py`.

### Reproduce the isolated Podman setup

Use a checkout of Context containing its citation endpoint. From the CUGA fork root, build the test images locally.

```sh
podman build -f deployment/enrooted/Containerfile.api -t localhost/cuga-api:citations-check .
podman build --ignorefile apps/enrooted-ui/Containerfile.containerignore \
  -f apps/enrooted-ui/Containerfile -t localhost/cuga-ui:citations-check .
```

The Context demo version used for qualification has a fixed Podman resource prefix. Create a disposable copy with its own prefix before running it alongside an existing demo. The archive uses committed sources and excludes local settings and credentials.

```sh
umask 077
trial=$(mktemp -d)
git -C "$CONTEXT_REPO" archive HEAD | tar -x -C "$trial"
export trial
python3 - <<'PY'
import os
from pathlib import Path
from uuid import uuid4

demo = Path(os.environ["trial"]) / "demo/cuga"
name = "cuga-citations-" + uuid4().hex[:8]
for path in demo.iterdir():
    if path.suffix in {".py", ".yaml"}:
        path.write_text(path.read_text().replace("enrooted-cuga-demo", name))
PY
cd "$trial/demo/cuga"
```

Apply the agent instructions above in this copy. In its `research_check.py`, inside the signed-in browser block immediately after `files = workspace(browser, thread)`, fetch the mapping using the same workspace path the Files panel returns.

```python
response = browser.get(
    SETTINGS["chat_origin"] + "/api/workspace/file",
    params={"thread_id": thread, "path": "workspace/final_report.md"},
)
mapped = check(response, "report citation map").json()["evidence_ids"]
```

Replace the extraction of handles from the report text with the checks below. Keep the existing decryption, chunk-read and digest checks that follow.

```python
numbers = sorted({int(n) for n in re.findall(r"\[(\d+)\]", report)})
if HANDLE.search(report) or "[invalid citation]" in report or set(mapped) != {str(n) for n in numbers}:
    raise SeedError("Report contains an unresolved citation")
cited = sorted(set(mapped.values()))
```

Pick unused ports and supply the model and embedding settings for your installation. The Context demo's `--build` builds its own Context and MCP images. The two CUGA image overrides select this fork's builds. `--no-seed` separates startup from the older demo's automatic checks, which look for raw handles in chat text.

```sh
./demo.sh up --build --no-seed --regulation \
  --context-port 19631 --chat-port 19632 --mcp-port 19633 --mlflow-port 19634 \
  --image cuga-api=localhost/cuga-api:citations-check \
  --image cuga-ui=localhost/cuga-ui:citations-check \
  --llm-url "$LLM_URL" --llm-model "$LLM_MODEL" \
  --embedding-url "$EMBEDDING_URL" --embedding-model "$EMBEDDING_MODEL" \
  --embedding-dimension "$EMBEDDING_DIMENSION" \
  --rerank-url "$RERANK_URL" --rerank-model "$RERANK_MODEL"
```

Seed the test users, documents and agents, then run the adapted Deep Research verifier. Use the same Python environment as the Context demo script.

```sh
python3 - <<'PY'
import json
import demo

settings, secrets = demo.saved()
pdf = demo.regulation(settings)
if pdf is None:
    raise SystemExit("Supply the regulation PDF before running qualification")
demo.podman("cp", str(pdf), f"{demo.NAME}-backend:{demo.REGULATION_IN_POD}")
demo.in_backend("seed.py", json.dumps(secrets))
demo.podman(
    "exec", "-i", f"{demo.NAME}-backend", "uv", "run", "--no-project", "python", "-c",
    "import sys,json; sys.path.insert(0,'/config'); import research_check; "
    "research_check.check_deep_research(json.load(sys.stdin))",
    input_text=json.dumps(secrets),
)
PY
```

Run the browser test above from the CUGA checkout with `CUGA_CITATION_DEMO_STATE="$trial/demo/cuga/.demo"`. To test expiry quickly, set `ENROOTED_MCP_HANDLE_TTL_SECONDS: "60"` in the disposable MCP ConfigMap before deployment and generate a fresh single-agent answer. Use the normal lifetime for long research runs. When finished, run `"$trial/demo/cuga/demo.sh" cleanup` to remove that demo's pod, volumes and secrets.
