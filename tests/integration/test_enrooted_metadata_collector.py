"""Run explicitly with rootless Podman to exercise OTLP/HTTP on a disposable loopback port."""

import asyncio
import http.client
import subprocess
import time

import pytest

from cuga.backend.observability import metadata

pytestmark = pytest.mark.manual

CONFIG = """
receivers:
  otlp:
    protocols:
      http:
        endpoint: 0.0.0.0:4318
exporters:
  debug:
    verbosity: detailed
service:
  pipelines:
    traces:
      receivers: [otlp]
      exporters: [debug]
"""


@pytest.mark.asyncio
async def test_live_collector_and_outage(monkeypatch):
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    image = "docker.io/otel/opentelemetry-collector-contrib:0.165.0"
    container = subprocess.check_output(
        [
            "podman",
            "run",
            "--detach",
            "--publish",
            "127.0.0.1::4318",
            "--env",
            "CONFIG=" + CONFIG,
            image,
            "--config=env:CONFIG",
        ],
        text=True,
    ).strip()
    sdk = None
    content = "private-turn-payload-7fbfa"

    async def chunks():
        with metadata.operation("cuga.tool", content):
            metadata.describe_turn(content, False)
        yield content

    async def turn():
        assert [x async for x in metadata.stream(chunks())] == [content]

    try:
        addr = subprocess.check_output(["podman", "port", container, "4318/tcp"], text=True).strip()
        port = int(addr.rsplit(":", 1)[1])
        deadline = time.monotonic() + 20
        while True:
            probe = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
            try:
                # A published TCP port can accept connections before the receiver is ready.
                probe.request("POST", "/v1/traces", b"", {"Content-Type": "application/x-protobuf"})
                if probe.getresponse().status == 200:
                    break
            except (OSError, http.client.HTTPException):
                pass
            finally:
                probe.close()
            assert time.monotonic() < deadline, "Collector receiver failed to become ready"
            await asyncio.sleep(0.1)
        destination = f"http://127.0.0.1:{port}/v1/traces"
        sdk = metadata.build_provider(OTLPSpanExporter(endpoint=destination, timeout=1), destination)
        monkeypatch.setattr(metadata, "_provider", sdk)
        await turn()
        assert await asyncio.to_thread(sdk.force_flush)
        logs = subprocess.check_output(["podman", "logs", container], stderr=subprocess.STDOUT, text=True)
        assert "cuga.turn" in logs and "cuga.tool" in logs and content not in logs
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from cuga.backend.observability import trace_lineage
        from cuga.config import settings

        for flag in ("trace_content", "trace_evidence_free", "trace_user_text"):
            monkeypatch.setattr(settings.observability, flag, True)

        async def model_call():
            trace_lineage.current.get().known = True
            response = SimpleNamespace(content="trace-test-public-completion")
            await metadata.invoke_model(
                SimpleNamespace(ainvoke=AsyncMock(return_value=response)),
                [SimpleNamespace(type="human", content="trace-test-public-question")],
                {},
            )
            yield "ok"

        assert [x async for x in metadata.stream(model_call())] == ["ok"]
        assert await asyncio.to_thread(sdk.force_flush)
        logs = subprocess.check_output(["podman", "logs", container], stderr=subprocess.STDOUT, text=True)
        assert "trace-test-public-question" in logs and "trace-test-public-completion" in logs
        subprocess.run(["podman", "stop", container], check=True, stdout=subprocess.DEVNULL)
        await asyncio.wait_for(turn(), timeout=0.5)
        assert await asyncio.to_thread(sdk.force_flush)
    finally:
        if sdk:
            sdk.shutdown()
        subprocess.run(["podman", "rm", "--force", container], check=True, stdout=subprocess.DEVNULL)
