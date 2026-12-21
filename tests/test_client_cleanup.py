"""The model gateway's HTTP clients are closed by the event loop that used them.

Level: integration, offline. Real HTTP with keep-alive against a server on 127.0.0.1, because the failure needs a
pooled connection, which a mock transport does not have. The runners start one event loop per run; a client left open
keeps a connection of a closed loop, and finalizing it later raises "RuntimeError: Event loop is closed".
"""

from __future__ import annotations

import _socket
import asyncio
import gc
import io
import json
import logging
import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from conftest import FAKE_KEY
from scripted_agents import ScriptedAgents
from test_comparison_workflows import unwrapped

from inquestswarm.evaluation import cli, compare
from inquestswarm.llm import ModelGateway
from inquestswarm.synthetic.generate import generate


@pytest.fixture
def world(tmp_path: Path) -> Path:
    generate(tmp_path / "db.sqlite", tmp_path / "expected.json")
    return tmp_path


@pytest.fixture
def loopback(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A keep-alive model provider on 127.0.0.1 and nothing else: every other address stays blocked."""

    def connect(sock: socket.socket, address: tuple) -> None:
        if address[0] != "127.0.0.1":
            raise ConnectionRefusedError(f"network blocked in offline tests: {address!r}")
        _socket.socket.connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    respond = unwrapped(ScriptedAgents(refer_for_review="evidence_review"))
    plain = ScriptedAgents()
    requests: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # keep-alive: the connection stays in the client's pool

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            response: httpx.Response = (respond if self.path.startswith("/compare") else plain)(body, len(requests))
            self.send_response(response.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def run_comparison(world: Path, factory) -> int:
    return compare.main(["--db", str(world / "db.sqlite"), "--expected", str(world / "expected.json"), "--out", str(world / "out"),
                         "--log-dir", str(world / "logs"), "--model", "fake/model", "--framework", "langgraph"],
                        gateway_factory=factory, out=io.StringIO(), env={})


def run_application(world: Path, factory) -> int:
    return cli.main(["--case", "INV-1002", "--db", str(world / "db.sqlite"), "--expected", str(world / "expected.json"),
                     "--log-dir", str(world / "logs"), "--model", "fake/model"],
                    gateway_factory=factory, out=io.StringIO(), env={})


@pytest.mark.parametrize(("runner", "path"), [(run_comparison, "compare"), (run_application, "app")],
                         ids=["comparison", "application"])
def test_no_client_is_left_for_a_later_event_loop_to_close(world, loopback, caplog, runner, path):
    gateways: list[ModelGateway] = []  # kept alive, so that they are finalized at a moment the test chooses

    def factory(budget, model):
        gateways.append(ModelGateway(budget, model=model, api_key=FAKE_KEY, base_url=f"{loopback}/{path}/v1"))
        return gateways[-1]

    assert runner(world, factory) == 0

    async def finalize_inside_a_new_loop() -> None:
        gateways.clear()
        gc.collect()
        await asyncio.sleep(0.05)  # lets a finalizer's close task run and fail
        gc.collect()

    with caplog.at_level(logging.ERROR, logger="asyncio"):
        asyncio.run(finalize_inside_a_new_loop())

    assert "Event loop is closed" not in caplog.text
