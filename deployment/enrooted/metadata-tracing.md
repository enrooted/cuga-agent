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

The default configuration continues to send metadata only when tracing is enabled. On the issue #16 branch, a separate capability can send bounded text on the existing `cuga.model` span to the private Collector. Use a Collector and trace store whose readers may access the most sensitive material the deployment permits. Captured prompts and answers are copies. Set a retention period in the trace store. Revoking source access later does not remove copies already captured.

| API process setting | Default | Effect |
| --- | --- | --- |
| `DYNACONF_OBSERVABILITY__TRACE_CONTENT` | `false` | Enable per-call decisions. Requires metadata tracing and the same dedicated Collector. |
| `DYNACONF_OBSERVABILITY__TRACE_USER_TEXT` | `false` | Permit user text. When off, omit the whole chat call because instructions, tool arguments and answers can quote a user. |
| `DYNACONF_OBSERVABILITY__TRACE_EVIDENCE_FREE` | `false` | Permit calls with a known history containing no released evidence. An unknown history always fails closed. |
| `DYNACONF_OBSERVABILITY__TRACE_MESSAGE_LIMIT` | `12` | Maximum prompt messages per call, from 1 to 64. |
| `DYNACONF_OBSERVABILITY__TRACE_BYTE_LIMIT` | `8192` | Combined UTF-8 budget for serialized prompt and completion fields, from 256 to 65536. |

Approved model spans carry `enrooted.content.prompt` (JSON role and text records), `enrooted.content.completion` and `enrooted.content.truncated`. Textual tool results and normalized tool names and arguments use the same gate. Credential fields, authorization headers and recognized token and handle formats are redacted before truncation. Rich media and provider-specific metadata are excluded. Content is submitted once. Only sanitized metadata can enter the normal retry queue. A denied model span has a single `enrooted.content.omitted` reason: `destination_not_approved`, `security_changed`, `approval_expired`, or `approval_failed`. A trace service failure leaves the chat response available.

### Context prerequisite and receiver contract

The CUGA client expects a non-tool decide-and-fence endpoint on the **same verified HTTPS origin** as the configured MCP resource. The operator sets its absolute path as `trace_fence_path` on the existing delegation profile. Configure it only after the Context service implements that contract and its security administrator has bound the telemetry destination to the same Collector and store. There is no default path. The endpoint must perform both current authorization and the release fence immediately before returning success.

CUGA uses a fresh user exchange for the MCP audience. The JSON POST contains only `{"evidence_ids":[...]}`. A successful HTTP 200 decision is `{"allowed":true,"expires_at":<Unix epoch seconds>}`; a refusal is `{"allowed":false,"reason":"..."}`. The client refuses expired or malformed approvals, redirects, errors, changed profiles, or missing configuration. It does not send source labels, questions, answers or a destination selected by the model. This is the consumer contract on this branch. Compatibility and the isolated internal/confidential demo are pending [enrooted/context#34](https://github.com/enrooted/context/issues/34).

The API accumulates released handles from authenticated evidence tool results, including uncited context passages. It retains encrypted handle lists for up to 24 hours keyed to the exact scoped checkpoint revision. Fresh isolated children inherit the parent's releases. If a tool or child loads untracked data, the API omits content for the affected context. Examples include durable child checkpoints, shared workspaces, generic tool results, and chat turns with enabled memory or attachments. A missing receipt on a follow-up or resumed turn also omits content. This conservative coverage can produce fewer content spans than model calls.

Run `uv run pytest -q tests/unit/test_governed_trace_content.py tests/unit/test_metadata_tracing.py` for the CUGA wire tests. A disposable Podman Collector received the evidence-free test question and completion over real OTLP/HTTP. The authenticated decision and quarantine checks used a simulated Context endpoint. The metadata-only qualification below applies to #14. Issue #16 still requires an isolated deployment with a compatible Context service, a positive internal-evidence trace and a refused higher-classification trace before publishing the candidate image.

### Repeat the content qualification when the Context endpoint is available

1. Prepare the separate pod and four unused ports described below. Use synthetic sources. In the **copied** `stack.yaml`, set the API's metadata and content switches, permit user text, and keep evidence-free capture off for the evidence tests. Add the supported `trace_fence_path` to the matching `delegation_profiles` entry used by both CUGA services. Disable memory for the test user.
2. Run the copied launcher with `--tracing --trace-content`, the candidate CUGA image, and the compatible Context and MCP images. The Context launcher's content flag controls downstream search capture. CUGA reads its own settings from step 1.
3. In a fresh signed-in conversation, call an evidence tool directly on an internal-only source. Check the subsequent model span for a synthetic passage marker and completion. Repeat in a new conversation with a confidential source the user can read but the telemetry destination cannot receive. The model span should carry an omission reason, and the confidential marker should be absent from every exported field.
4. Ask a follow-up that uses the confidential passage without searching again. Check the same refusal. Record the image digests, trace IDs, captured attribute names and fixed refusal reasons for the tracing guide, then clean up only the copied deployment.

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
git -C "$context_repo" ls-files -z -- demo/cuga deploy |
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
