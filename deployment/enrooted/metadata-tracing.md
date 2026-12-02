# Metadata-only agent tracing

Enable this profile to follow a chat request from CUGA to an authenticated Enrooted Context MCP tool. It uses OTLP over HTTP and works with a Collector independently of the trace viewer.

## Configure the API and registry

Put these values in the API container's environment. Apply the same settings to a separately deployed registry. In a single Podman pod, the API and Collector share loopback. For a separate Collector use its private HTTPS receiver and trust its CA.

```dotenv
DYNACONF_OBSERVABILITY__METADATA_ONLY=true
CUGA_METADATA_OTLP_ENDPOINT=http://127.0.0.1:4318/v1/traces
DYNACONF_OBSERVABILITY__OPENLIT=false
DYNACONF_ADVANCED_FEATURES__LANGFUSE_TRACING=false
OTEL_SDK_DISABLED=false
```

Start the normal CUGA entry point. Use a clean process without automatic HTTP or LLM instrumentation. Remove LangSmith/LangChain tracing switches, Langfuse credentials, global exporter selections and OTLP export headers from the CUGA environment. Configure credentials for the viewer on the Collector. The Enrooted API image includes the dependencies. The qualified stack uses FastMCP 4.1.2, OpenLIT 1.41.2 installed with its auto-instrumentation off, OpenTelemetry Python SDK and OTLP/HTTP exporter 1.45.2, and Collector Contrib 0.165.0.

Enable metadata tracing separately on Enrooted Context and its MCP server, pointing both at the same Collector. Keep downstream prompt, query and document capture off. Retain the existing verified HTTPS, OIDC client, delegation profile, token exchange and knowledge-base permissions. Each service controls its own output.

## Read a trace

For a handbook query, search for service `cuga` and root span `cuga.turn`. A typical trace has this shape.

```text
cuga.turn
  cuga.model
  cuga.tool
    tools/call search_employee_handbook        (MCP server)
      …                                       (Enrooted Context)
  cuga.model
```

A supervisor can produce `cuga.tool → cuga.delegate → cuga.subagent`, with the child's model and evidence tools underneath. A synchronous spawned helper also gets a subagent span. Each model invocation has its own duration, including an explicit retry. The bridge sends the current tool's W3C `traceparent` in the authenticated MCP request's `_meta`. For delegated calls the API carries the parent to the registry in the existing sealed, request-bound credential. The registry suppresses FastMCP's client instrumentation for that call. The receiving MCP server owns its server span. A trace ID grants no access.

| Field | Meaning |
| --- | --- |
| `cuga.session` | Keyed digest of the server's tenant-, instance-, user-, agent- and entry-point-scoped conversation key. Use it to find successive roots. |
| `cuga.resumed` | True for a checkpoint approval or clarification resume. The resume has a fresh root and the same session digest. It does not keep a conversation span open or accept an incoming parent. |
| `cuga.tool.id`, `cuga.model.id` | Keyed digests for comparing tool and model identities. Model ID is present when available. |
| `cuga.outcome` | Operation completed, failed or was cancelled (`ok`, `error`, `cancelled`). An answer explaining denied access can complete successfully even when its tool failed. |
| `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens` | Provider-reported counts. A missing count means the provider did not report it. |

To correlate across API replicas and restarts, supply the same random `CUGA_METADATA_SESSION_KEY` through the secret store. The existing `CUGA_SECRET_KEY` is the fallback. Without either, digests last for the lifetime of a process. Rotating the effective key starts a fresh set of digests.

## Privacy and coverage

The exporter receives reconstructed records containing a fixed operation name, generated IDs, timing and allowlisted fields. It discards event bodies, links, trace state, status descriptions, arbitrary attributes and SDK-provided resource or scope data before queuing records. Only the tool's parent ID crosses the tracing bridge. Credentials and capabilities continue to travel separately through the authentication protocol. The dedicated provider is private to CUGA. It never installs OpenLIT, LangSmith, Langfuse, HTTP instrumentation or a global tracer provider.

Coverage includes server turns using the shared agent event stream, the CugaLite and supervisor model loops, counted tools, awaited local children and authenticated registry-routed FastMCP tool calls. The root ends with the stream. Detached work after its parent finishes, management-time tool discovery, arbitrary providers' internal HTTP retries, external agent runtimes and direct SDK calls outside a server turn have no guaranteed CUGA ancestry. Traces provide timing and execution relationships. Use the existing security audit trail for access decisions and a separate evaluation for answer quality. Optional content capture on another deployment remains subject to delegated evidence safeguards.

## Governed model content

The default configuration continues to send metadata only when tracing is enabled. A separate capability can send bounded text on the existing `cuga.model` span to the private Collector. Use a Collector and trace store whose readers may access the most sensitive material the deployment permits. Captured prompts and answers are copies. Set a retention period in the trace store. Revoking source access later does not remove copies already captured.

| API process setting | Default | Effect |
| --- | --- | --- |
| `DYNACONF_OBSERVABILITY__TRACE_CONTENT` | `false` | Enable per-call decisions. Requires metadata tracing and the same dedicated Collector. |
| `DYNACONF_OBSERVABILITY__TRACE_EVIDENCE_PROFILE` | `enrooted` | Name of the trusted MCP delegation profile. Configure it explicitly if the connector uses another name. |
| `DYNACONF_OBSERVABILITY__TRACE_USER_TEXT` | `false` | Permit user text. When off, omit the whole chat call because instructions, tool arguments and answers can quote a user. |
| `DYNACONF_OBSERVABILITY__TRACE_EVIDENCE_FREE` | `false` | Permit calls with a known history containing no released evidence. An unknown history always fails closed. |
| `DYNACONF_OBSERVABILITY__TRACE_MESSAGE_LIMIT` | `12` | Maximum prompt messages per call, from 1 to 512. |
| `DYNACONF_OBSERVABILITY__TRACE_BYTE_LIMIT` | `8192` | Combined UTF-8 budget for serialized prompt and completion fields, from 256 to 524288 (512 KiB). |

Approved model spans carry `enrooted.content.prompt` (JSON role and text records), `enrooted.content.completion` and `enrooted.content.truncated`. Textual tool results and normalized tool names and arguments use the same gate. Credential fields, authorization headers and recognized token and handle formats are redacted before truncation. Rich media and provider-specific metadata are excluded. Content is submitted once. Only sanitized metadata can enter the normal retry queue. A denied model span has a single `enrooted.content.omitted` reason: `destination_not_approved`, `security_changed`, `approval_expired`, or `approval_failed`. A trace service failure leaves the chat response available.

The projector reads both LangChain messages and the supervisor’s OpenAI-style role/content dictionaries. Records appear in conversation order. If a limit cuts the prompt, the latest question and latest tool reply have first claim on the space, followed by other recent messages. A one-message limit keeps the more recent of those two. Compare `enrooted.content.messages_kept` with `messages_total`. A partial message or completion also sets `enrooted.content.truncated`, even when the counts match.

For a single system message, `enrooted.content.system_digest` is the SHA-256 of its redacted text and `enrooted.content.system_bytes` is its UTF-8 length. After a successful, complete export, subsequent calls in the same agent turn can reference that text by digest. A changed system prompt gets its own digest. Use the earlier span with the matching digest to read the full text.

### Trusted connector and receiver contract

The CUGA client expects a non-tool decide-and-fence endpoint on the **same verified HTTPS origin** as the configured MCP resource. The operator sets its absolute path as `trace_fence_path` on the existing delegation profile. Set it to the path exposed by that MCP server and bind its telemetry destination to the same Collector and store. The qualified Context endpoint is `/trace-content/decision`. There is no default path. The endpoint must perform both current authorization and the release fence immediately before returning success.

CUGA uses a fresh user exchange for the MCP audience. The JSON POST contains only `{"evidence_ids":[...]}`. A successful HTTP 200 decision is `{"allowed":true,"expires_at":<Unix epoch seconds>}`; a refusal is `{"allowed":false,"reason":"..."}`. The client refuses expired or malformed approvals, redirects, errors, changed profiles, or missing configuration. It does not send source labels, questions, answers or a destination selected by the model. The MCP server resolves the handles for the caller and sends chunk IDs to its backend. The decision request carries a locally generated W3C `traceparent` whose parent is the specific model call being exported. The trace header has no role in authorization. See [enrooted/context#34](https://github.com/enrooted/context/issues/34).

The API accumulates every released evidence handle, including uncited context. It stores encrypted receipts for up to 24 hours for the exact scoped checkpoint revision. A local delegated researcher inherits the supervisor’s releases and contributes its own on return. A conversation-scoped child needs a fresh checkpoint or a matching receipt. Missing receipts, detached or shared-workspace children, attachments and unaccounted tool output suppress capture.

- **Context tools.** CUGA verifies the configured profile and resource fingerprint and checks the registry-bound tool and result. Generic and bound searches, reading and expansion add all released passages. Valid catalog results from `find_knowledge_bases` and `list_knowledge_bases` add no evidence. The authenticated connector’s fixed error codes also add none when the HTTP status and complete response shape match. Existing evidence still requires a decision. A catalog-only or error-only call needs the evidence-free switch.
- **Research tools.** The built-in todo tool returns the current model’s list. For files the model creates in its per-thread workspace, CUGA records the file version, content digest and current evidence handles in turn-local memory. It checks the file on read and includes those handles in the next decision. Files from uploads, previous turns, shared storage or another writer have no valid receipt. A custom tool with the same name receives no exemption.
- **Evolve.** An empty recall can proceed under the normal evidence policy. Injecting a saved preference or guideline with unverified sources suppresses capture for that context. Evolve 1.8’s save response identifies changed entities but supplies no verified set of source evidence handles. A recalled entity ID and revision alone cannot authorize its text, and private signed-in turns skip writing facts and trajectories to Evolve.

Set `CUGA_TRACE_LINEAGE_DEBUG=1` on the API to diagnose a missing provenance chain. Match the fixed reason and generated model span ID in the API log to the model span in the trace viewer. No tool arguments, names, document IDs, handles, questions or answers are included. An evidence-free first call can instead have the ordinary `destination_not_approved` omission when evidence-free capture is disabled.

### Governed content qualification

#### Issue #20 qualification

Two isolated Linux amd64 Podman deployments ran real CUGA Chat, Keycloak, Context MCP, the model endpoint, Collector and MLflow against synthetic handbook data. Both used the Hummingbird runtime from issue #18 with this branch’s CUGA source. These results apply to the source build. The published image measurement below is from issue #18.

| Signed-in scenario | Stored model calls | What arrived in MLflow |
| --- | ---: | --- |
| Handbook specialist | 2 of 2 | First call and evidence-bearing answer both complete. |
| Specialist with a long conversation | 2 of 2 | Both calls complete. The largest serialized prompt was 88,812 UTF-8 bytes. |
| Assistant | 3 of 3 | Discovery preserved the known history. The search triggered one evidence decision. |
| Deep Research | 11 of 11 | The first supervisor prompt included the question and instructions. Two researcher calls and six supervisor calls received fresh evidence approvals. The other three calls were evidence-free. |
| Reader without handbook access | 2 of 2 | The authenticated fixed error was visible. The answer contained no handbook fact. |
| Confidential handbook and follow-up | 1 of 3 | Only the first evidence-free prompt was stored. Both evidence-bearing calls were refused with `destination_not_approved`, including the follow-up with no new tool call. |

To repeat, use the [isolated demo procedure](#repeat-the-integrated-demo-on-a-workstation). Build the API from this checkout and run the Context launcher with `--tracing --trace-content`. In the disposable stack’s CUGA API ConfigMap, set `DYNACONF_OBSERVABILITY__TRACE_EVIDENCE_FREE` to `"true"`, `DYNACONF_OBSERVABILITY__TRACE_MESSAGE_LIMIT` to `"256"` and `DYNACONF_OBSERVABILITY__TRACE_BYTE_LIMIT` to `"524288"`. Keep the synthetic handbook approved for inference and telemetry at the internal level. Run specialist, Assistant discovery, Deep Research and unauthorized-reader questions. To exceed 64 KiB, send twelve short acknowledgement requests with about 6.7 KiB of synthetic padding each on the same thread, then ask for the probation rule. For refusal, raise the document to confidential with telemetry approved only at internal, ask again and follow up on the same thread.

Repeat the specialist question on a second disposable stack with a two-message, 4096-byte budget. The first call kept both records. The next call kept two of four, the latest human question and the tool reply, and reported truncation. Both stacks passed the Context trace checker. An audit of 979 stored spans and their events found no demo credential values or recognized handle formats. Run `demo.py cleanup` for each copy to remove its pod, secrets and volumes.

#### Published issue #18 image

The amd64 API image at `quay.io/enrooted/cuga-api@sha256:99d4a68881a27daaef8230e70fb21ef173d1b759a4df099950c822fc245aca4b` ran with Enrooted Context and MCP revision `8f5b9b9` on a disposable Podman stack. The candidate contains the committed CUGA runtime at `bfbaeee9` over the published #14 Hummingbird runtime and passed its offline asset check. The same digest was promoted to `:demo`.

| Signed-in scenario | Model spans | Evidence decisions | Stored result |
| --- | ---: | ---: | --- |
| Alice, internal handbook | 2 | 1 allowed | The post-search prompt and completion both contained the seven-day probation rule. |
| Alice, same document relabeled confidential | 2 | 1 refused | Alice received the same cited fact. Neither model span contained text. |
| Alice, follow-up in the confidential thread | 1 | 1 refused | Alice repeated the fact. No MCP tool ran again, and the span contained no text. |
| Assistant, discovery then search | 3 | 0 | Two post-discovery calls reported `catalog_metadata`. |
| Bob, handbook access refused | 2 | 0 | The failed tool produced no trusted release. Bob received no notice-period fact. |
| Deep Research, internal handbook | 9 | 0 | Eight calls followed untracked workflow tools. The first omission followed a workspace write. |

The allowed and refused decisions had the corresponding model span as their immediate parent. No sealed handles appeared in any of the six turns' span attributes. The Context checker passed its agent-turn, search and discovery requirements.

The historical patched run reported 28 `approval_failed` calls. Its retained Deep Research trace accounts for 26: 13 supervisor calls and 13 child calls. A successful `write_file` preceded the first omission. The retained handbook controls also show individual omissions immediately after failed bound searches. The old spans recorded neither the first cause nor a run ID for the reported aggregate, so the exact membership of the two remaining calls across repeated controls cannot be established. The new isolated run reproduced both kinds of omission. The Assistant's catalog flow is a separate, directly verified reason to omit content.

### Repeat the qualification

1. Use a disposable copy of the Context demo with its own Podman name, four free loopback ports, and fresh storage. Copy the tracked `demo/cuga`, `deploy`, and `ui/nginx.conf` from the Context checkout. Use the image digest above for `--image cuga-api=…`. Run the launcher with `--tracing --trace-content`; it enables the MCP decision route, configures the CUGA profile and disables Evolve. Enable the diagnostic flag in the copy's API settings.
2. Use a synthetic document and an authorized reader with a reviewed confidential clearance. In the isolated policy allow the required retrieval and inference destinations to process both levels. Approve only `internal` for `telemetry`. Seed the handbook, then use an authorized security administrator to set its **document descriptor** to `organization/internal` through the Security API with the current descriptor revision. Verify the saved label.
3. Ask the Handbook agent for the probation notice period in a new conversation. Check the stored post-search model prompt and completion for the answer and check the allowed child decision. Raise the same document to `organization/confidential`, read the descriptor back, and ask the same question in a new conversation. Check both the user's answer and the decision's `destination_not_approved` reason. Repeat on the same thread using the earlier answer.
4. Exercise Assistant discovery, an unauthorized user's search and Deep Research separately. Check each trace for handles, inspect omission diagnostics by span ID, then run `demo.py traces --require agent-turn,search,discovery` on the isolated launcher. Clean up that launcher and its volumes.

## Verify and troubleshoot

Run these from the fork root. The manual check starts a separate Collector on a random loopback port, receives a trace, stops the Collector, and completes another turn during the outage. It removes its container afterwards.

```sh
uv run pytest -q tests/unit/test_metadata_tracing.py tests/unit/test_enrooted_connector.py
uv run pytest -q -m manual tests/integration/test_enrooted_metadata_collector.py
```

- **Startup refuses the configuration or delegated chat returns 503.** Check both process environments for legacy tracing settings, auto-instrumentation launchers and globally installed exporters. Use the dedicated endpoint above with the full `/v1/traces` path.
- **Chat works but no spans arrive.** Check the Collector address from the API container, the receiver protocol, and the Collector's traces pipeline. The exporter works in the background with a 2-second request timeout, a 256-span queue and batches of up to 32. Outages and overload can drop spans.
- **Only the MCP server appears.** Check that CUGA and the MCP server send to the same Collector, the request went through an instrumented tool in a chat turn, and the registry has the updated image. A sign-in failure or denied source still follows the normal authorization path.

### Repeat the integrated demo on a workstation

Use an Enrooted Context checkout with the tracing-enabled MCP and backend images and the demo trace checker supporting `--require`. The example below copies the tracked demo and deploy files to a private directory. The copied launcher gets a unique Podman resource prefix. The original launcher's default name refers to the shared demo.

From this fork, build the local API candidate and prepare the copy.

```sh
podman build -f deployment/enrooted/Containerfile.api -t localhost/cuga-api:trace-check .
context_repo="$HOME/enrooted-context"
trace_demo=$(mktemp -d)
git -C "$context_repo" ls-files -z -- demo/cuga deploy ui/nginx.conf |
  rsync -a --from0 --files-from=- "$context_repo/" "$trace_demo/"
python3 - "$trace_demo/demo/cuga" <<'PY'
from pathlib import Path
import secrets
import sys

folder = Path(sys.argv[1])
name = "cuga-trace-" + secrets.token_hex(4)
for filename in ("demo.py", "stack.yaml"):
    path = folder / filename
    text = path.read_text().replace("enrooted-cuga-demo", name)
    if filename == "stack.yaml":
        old = '  OTEL_SDK_DISABLED: "true"'
        assert text.count(old) == 1, "Check the CUGA settings in this version of stack.yaml"
        text = text.replace(old, '\n'.join((
            '  OTEL_SDK_DISABLED: "false"',
            '  DYNACONF_OBSERVABILITY__METADATA_ONLY: "true"',
            '  CUGA_METADATA_OTLP_ENDPOINT: "http://127.0.0.1:4318/v1/traces"',
        )))
    path.write_text(text)
print("Disposable pod:", name)
PY
```

Use four free loopback ports. Supply the same model endpoints and model IDs you would give a fresh Enrooted Context demo. If the tracing-enabled Context images have separate tags, pass those as additional `--image backend=…` and `--image mcp=…` options. Keep API keys in the environment. The demo generates its own user passwords and signing keys. Run the following in the same shell from this fork with its Python dependencies installed.

```sh
launcher="$trace_demo/demo/cuga/demo.py"
.venv/bin/python "$launcher" up --host localhost --tracing --no-trace-content \
  --context-port 27843 --chat-port 27844 --mcp-port 27845 --mlflow-port 27846 \
  --image cuga-api=localhost/cuga-api:trace-check \
  --embedding-url "$EMBEDDING_URL" --embedding-model "$EMBEDDING_MODEL" \
  --embedding-dimension "$EMBEDDING_DIMENSION" --rerank-url "$RERANK_URL" \
  --rerank-model "$RERANK_MODEL" --llm-url "$LLM_URL" --llm-model "$LLM_MODEL"
.venv/bin/python "$launcher" routing --runs 1
.venv/bin/python "$launcher" traces --minutes 120 --require agent-turn,search,discovery
```

In the trace viewer, open a Deep Research turn and follow a delegated child's tool to its MCP server span. Check that the parent IDs form one chain, the model spans appear under the agent that called the model, and successive chat turns have different trace IDs. The demo's built-in trace checker also checks downstream search stages, duplicate MCP server spans and excluded fields. After inspection, run `.venv/bin/python "$launcher" cleanup` for this temporary deployment.

### Qualification evidence

On 2026-12-01 an isolated Linux amd64 Podman demo ran the Hummingbird API built from this branch, real Keycloak user exchange, Enrooted Context MCP, a live chat model and Collector Contrib 0.165.0. Four signed-in turns produced four distinct CUGA roots, 17 model spans with reported token counts, 13 CUGA tool spans and six MCP server calls. An authorized handbook question returned a citation. The user without source access received no handbook content.

The Assistant's discovery and evidence search shared one root. The Deep Research supervisor's delegated handbook search and evidence read both followed the chain `cuga.turn → cuga.tool → cuga.delegate → cuga.subagent → cuga.tool → MCP server`. Each MCP request had the corresponding tool span as its immediate parent. A marker inserted into the discovery prompt was absent from the stored turn traces. The Enrooted Context checker passed its agent-turn, search and discovery requirements, including the downstream retrieval stages.

The automated checks also cover correlation across a resume, concurrent principals, cancellation, reused task contexts, retries, rejection of competing exporters, serialized OTLP canaries and a Collector outage. This qualification used a local image. The published amd64 `quay.io/enrooted/cuga-api:demo` at digest `sha256:8bd532598e68aafca88cca21740def5c4b0a05d67c62cc6c4649ce2835214e6e` subsequently matched all 18 runtime files changed by PR #15.
