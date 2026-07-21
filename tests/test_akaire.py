from __future__ import annotations

import gzip
import http.client
import json
import math
import os
import queue
import runpy
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

import pytest


ROOT = Path(__file__).resolve().parent
SCRIPT = ROOT.parent / "akaire"
USE_LOCAL_ORIGIN = object()
REVIEW_PREFIX = "/__akaire__"


def free_port() -> int:
    # Bind-then-release to discover an unused port. This has an inherent TOCTOU
    # race: the port can be claimed by another process between the return here
    # and the caller binding it, which is an occasional source of flakiness.
    # Tests that can avoid a fixed port should bind port 0 and read the actual
    # port from the ready line instead of relying on this helper.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_http(port: int, path: str = "/", timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
            conn.request("GET", path, headers={"Host": f"127.0.0.1:{port}"})
            conn.getresponse().read()
            conn.close()
            return
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            time.sleep(0.05)
    raise AssertionError(f"server did not start on {port}: {last_error}")


def post_json(
    port: int,
    path: str,
    payload: dict,
    host: str | None = None,
    origin: str | None | object = USE_LOCAL_ORIGIN,
) -> tuple[int, bytes]:
    body = json.dumps(payload).encode()
    headers = {"Host": host or f"127.0.0.1:{port}", "Content-Type": "application/json"}
    if origin is USE_LOCAL_ORIGIN:
        headers["Origin"] = f"http://127.0.0.1:{port}"
    elif origin:
        headers["Origin"] = origin
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("POST", path, body=body, headers=headers)
    response = conn.getresponse()
    data = response.read()
    conn.close()
    return response.status, data


def get(
    port: int,
    path: str = "/",
    host: str | None = None,
    origin: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    headers = {"Host": host or f"127.0.0.1:{port}"}
    if origin:
        headers["Origin"] = origin
    if extra_headers:
        headers.update(extra_headers)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", path, headers=headers)
    response = conn.getresponse()
    data = response.read()
    headers_out = {k.lower(): v for k, v in response.getheaders()}
    status = response.status
    conn.close()
    return status, headers_out, data


def load_script_globals() -> dict:
    return runpy.run_path(str(SCRIPT))


def start_review_server(
    tmp_path: Path, *extra: str, env_extra: dict[str, str] | None = None
) -> tuple[subprocess.Popen[str], int, Path, Path]:
    html_path = tmp_path / "sample.html"
    html_path.write_text(
        "<!doctype html><html><head><title>Sample</title></head>"
        "<body><main><button data-testid='open-modal'>Open</button>"
        "<div id='modal-root'></div><p id='target'>Target copy</p></main></body></html>",
        encoding="utf-8",
    )
    port = free_port()
    env = os.environ.copy()
    env["AKAIRE_NO_BROWSER"] = "1"
    env["AKAIRE_SHUTDOWN_GRACE_SECONDS"] = "1"
    # Most of this suite exercises the review API, not the shell UI, so it
    # keeps running the older single-document overlay via the human-only
    # AKAIRE_LEGACY_OVERLAY=1 escape hatch (the retired --legacy-overlay CLI
    # flag is covered separately by the removal tests below).
    env["AKAIRE_LEGACY_OVERLAY"] = "1"
    if env_extra:
        env.update(env_extra)
    proc = subprocess.Popen(
        [
            sys.executable,
            str(SCRIPT),
            "serve",
            str(html_path),
            "--port",
            str(port),
            *extra,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    wait_http(port)
    return proc, port, html_path, tmp_path / "sample.feedback.json"


def start_review_server_for_html(html_path: Path, *extra: str) -> tuple[subprocess.Popen[str], int, Path, Path]:
    port = free_port()
    env = os.environ.copy()
    env["AKAIRE_NO_BROWSER"] = "1"
    env["AKAIRE_SHUTDOWN_GRACE_SECONDS"] = "1"
    env["AKAIRE_LEGACY_OVERLAY"] = "1"
    proc = subprocess.Popen(
        [
            sys.executable,
            str(SCRIPT),
            "serve",
            str(html_path),
            "--port",
            str(port),
            *extra,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    wait_http(port)
    return proc, port, html_path, html_path.with_name(f"{html_path.stem}.feedback.json")


def stop_proc(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)


def read_stderr(proc: subprocess.Popen[str]) -> str:
    assert proc.stderr is not None
    return proc.stderr.read()


def collect_stdout_lines(proc: subprocess.Popen[str], deadline_seconds: float = 6.0) -> list[str]:
    # Reads proc.stdout on a background (daemon) thread so a blocking readline()
    # caused by unflushed pipe buffering cannot hang the test itself: the main
    # thread only ever waits up to deadline_seconds via queue.get(timeout=...).
    assert proc.stdout is not None
    line_queue: "queue.Queue[str]" = queue.Queue()

    def _reader() -> None:
        for line in iter(proc.stdout.readline, ""):  # type: ignore[union-attr]
            line_queue.put(line)

    threading.Thread(target=_reader, daemon=True).start()
    lines: list[str] = []
    deadline = time.time() + deadline_seconds
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        try:
            lines.append(line_queue.get(timeout=remaining))
        except queue.Empty:
            break
    return lines


def write_feedback(path: Path, comments: list[dict]) -> None:
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "report": "sample",
                "report_path": "sample.html",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "comments": comments,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)


class TargetHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        return

    def do_GET(self):
        if self.path == "/app.js":
            body = b"console.log('asset');"
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/next")
            self.end_headers()
            return
        if self.path == "/redirect-relative":
            self.send_response(302)
            self.send_header("Location", "/next")
            self.end_headers()
            return
        if self.path == "/redirect-external":
            self.send_response(302)
            self.send_header("Location", "https://example.com/elsewhere")
            self.end_headers()
            return
        if self.path == "/set-cookie":
            body = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header(
                "Set-Cookie",
                "session=abc123; Secure; Domain=app.example.com; SameSite=None; Path=/; HttpOnly",
            )
            self.send_header("Set-Cookie", "plain=value; Path=/")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = b"<!doctype html><html><body><h1>Proxy Target</h1></body></html>"
        self.send_response(200)
        if self.path == "/xfo-sameorigin":
            self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        body = b"<!doctype html><html><body><h1>Proxy Target</h1></body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()

    def do_PUT(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        payload = self.rfile.read(length) if length else b""
        body = json.dumps({"received": len(payload)}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def target_server():
    port = free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), TargetHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture()
def path_echo_server():
    seen: list[str] = []
    expected = "/agents/hypothesis/customer/peatix?tab=overview"

    class PathEchoHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            seen.append(self.path)
            if self.path != expected:
                body = f"unexpected path: {self.path}".encode()
                self.send_response(404)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = f"<!doctype html><html><body><h1>{self.path}</h1></body></html>".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    port = free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), PathEchoHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port, seen, expected
    finally:
        server.shutdown()
        server.server_close()


def start_proxy(
    tmp_path: Path, target_url: str, *extra: str, ready_path: str = "/"
) -> tuple[subprocess.Popen[str], int, Path]:
    port = free_port()
    feedback = tmp_path / "proxy.feedback.json"
    env = os.environ.copy()
    env["AKAIRE_NO_BROWSER"] = "1"
    env["AKAIRE_SHUTDOWN_GRACE_SECONDS"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env["AKAIRE_LEGACY_OVERLAY"] = "1"
    proc = subprocess.Popen(
        [
            sys.executable,
            str(SCRIPT),
            "proxy",
            target_url,
            "--port",
            str(port),
            "--feedback-json",
            str(feedback),
            *extra,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    # A GET on "/" forwards through to the upstream; deliberately slow/one-shot
    # upstream fixtures (e.g. the SSE simulator) pass a review-API ready_path
    # instead so readiness polling never touches the upstream at all.
    wait_http(port, ready_path)
    return proc, port, feedback


def mcp_request(proc: subprocess.Popen[str], request: dict) -> dict:
    assert proc.stdin is not None
    assert proc.stdout is not None
    proc.stdin.write(json.dumps(request) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line
    return json.loads(line)


def mcp_tool_payload(response: dict) -> dict:
    return json.loads(response["result"]["content"][0]["text"])


def test_01_mcp_stdio_server_starts(tmp_path: Path):
    version = subprocess.run([str(SCRIPT), "--version"], check=True, capture_output=True, text=True)
    assert version.stdout.strip() == "akaire 1.2.0"
    feedback = tmp_path / "mcp.feedback.json"
    write_feedback(feedback, [])
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "mcp", str(feedback)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        response = mcp_request(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert response["result"]["serverInfo"]["name"] == "akaire"
        tools = mcp_request(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert {tool["name"] for tool in tools["result"]["tools"]} >= {
            "read_comments",
            "reply_comment",
            "resolve_comment",
            "reopen_comment",
            "watch_comments",
        }
    finally:
        stop_proc(proc)


def test_02_mcp_tools_read_reply_resolve_reopen(tmp_path: Path):
    feedback = tmp_path / "mcp.feedback.json"
    write_feedback(
        feedback,
        [
            {
                "id": "c_one",
                "route": "/",
                "selector": "#target",
                "selected_text": "Target",
                "body": "Need fix",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "mcp", str(feedback)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        mcp_request(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        read = mcp_request(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "read_comments", "arguments": {"status": "open"}},
            },
        )
        assert "c_one" in read["result"]["content"][0]["text"]
        reply = mcp_request(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "reply_comment", "arguments": {"comment_id": "c_one", "body": "Fixed"}},
            },
        )
        assert "agent" in reply["result"]["content"][0]["text"]
        resolved = mcp_request(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "resolve_comment", "arguments": {"comment_id": "c_one"}},
            },
        )
        assert '"status": "resolved"' in resolved["result"]["content"][0]["text"]
        reopened = mcp_request(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "reopen_comment", "arguments": {"comment_id": "c_one"}},
            },
        )
        assert '"status": "open"' in reopened["result"]["content"][0]["text"]
    finally:
        stop_proc(proc)


def test_03_mcp_watch_comments_long_poll_detects_user_comment(tmp_path: Path):
    feedback = tmp_path / "watch.feedback.json"
    write_feedback(feedback, [])
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "mcp", str(feedback)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        mcp_request(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})

        def add_comment():
            time.sleep(0.5)
            write_feedback(
                feedback,
                [
                    {
                        "id": "c_new",
                        "route": "/",
                        "selector": "#target",
                        "selected_text": "Target",
                        "body": "New user comment",
                        "status": "open",
                        "author": "user",
                        "created_at": "2026-01-01T00:00:00Z",
                        "updated_at": "2026-01-01T00:00:00Z",
                        "replies": [],
                    }
                ],
            )

        threading.Thread(target=add_comment, daemon=True).start()
        started = time.time()
        response = mcp_request(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "watch_comments", "arguments": {"timeout_seconds": 5}},
            },
        )
        assert time.time() - started < 5
        payload = mcp_tool_payload(response)
        assert payload["count"] == 1
        assert payload["events"][0]["type"] == "comment"
        assert payload["events"][0]["comment"]["id"] == "c_new"
    finally:
        stop_proc(proc)


def test_03b_mcp_watch_comments_batches_multiple_new_user_comments(tmp_path: Path):
    feedback = tmp_path / "watch_batch.feedback.json"
    write_feedback(feedback, [])
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "mcp", str(feedback)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        mcp_request(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})

        def add_comments():
            time.sleep(0.5)
            write_feedback(
                feedback,
                [
                    {
                        "id": "c_first",
                        "route": "/",
                        "selector": "#first",
                        "selected_text": "First",
                        "body": "First user comment",
                        "status": "open",
                        "author": "user",
                        "created_at": "2026-01-01T00:00:00Z",
                        "updated_at": "2026-01-01T00:00:00Z",
                        "replies": [],
                    },
                    {
                        "id": "c_second",
                        "route": "/",
                        "selector": "#second",
                        "selected_text": "Second",
                        "body": "Second user comment",
                        "status": "open",
                        "author": "user",
                        "created_at": "2026-01-01T00:01:00Z",
                        "updated_at": "2026-01-01T00:01:00Z",
                        "replies": [],
                    },
                ],
            )

        threading.Thread(target=add_comments, daemon=True).start()
        response = mcp_request(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "watch_comments", "arguments": {"timeout_seconds": 5}},
            },
        )
        payload = mcp_tool_payload(response)
        assert payload["count"] == 2
        assert [event["comment"]["id"] for event in payload["events"]] == ["c_first", "c_second"]
    finally:
        stop_proc(proc)


def test_03c_export_includes_comment_route(tmp_path: Path):
    feedback = tmp_path / "export.feedback.json"
    write_feedback(
        feedback,
        [
            {
                "id": "c_route",
                "route": "/alpha?tab=overview",
                "selector": "#target",
                "selected_text": "Target",
                "body": "Needs route context",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "export", str(feedback)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "## [c_route] [open] #target" in result.stdout
    assert "- ルート: /alpha?tab=overview" in result.stdout


def test_03d_export_escapes_markdown_active_comment_fields(tmp_path: Path):
    feedback = tmp_path / "export_escape.feedback.json"
    write_feedback(
        feedback,
        [
            {
                "id": "c_escape",
                "route": "/<route>",
                "selector": "#target\n# injected heading",
                "selected_text": "<em>Target</em>\n> quoted",
                "body": "<script>alert(1)</script>\n# forged heading\n![pixel](http://example.test/pixel.png)\n---",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [
                    {
                        "id": "r_escape",
                        "author": "<bot>",
                        "body": "# reply heading\n![reply](http://example.test/reply.png)",
                        "created_at": "2026-01-01T00:01:00Z",
                    }
                ],
            }
        ],
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "export", str(feedback)],
        capture_output=True,
        text=True,
        check=True,
    )
    output = result.stdout
    assert "<script>" not in output
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in output
    assert "\n# forged heading" not in output
    assert "\\# forged heading" in output
    assert "\n![pixel]" not in output
    assert "\\![pixel]" in output
    assert "\\---" in output
    assert "## [c_escape] [open] #target \\# injected heading" in output
    assert "> &lt;em&gt;Target&lt;/em&gt;\n> &gt; quoted" in output
    assert "by &lt;bot&gt;) \\# reply heading \\![reply]" in output


def test_04_05_06_spa_observer_route_hydration_logic_is_injected(tmp_path: Path):
    proc, port, _html, _feedback = start_review_server(tmp_path, "--no-auto-shutdown")
    try:
        status, _headers, body = get(port)
        text = body.decode()
        assert status == 200
        assert "new MutationObserver" in text
        assert "document.hidden" in text
        assert "visibilitychange" in text
        assert "popstate" in text
        assert "hashchange" in text
        assert 'document.addEventListener("scroll", scheduleBadgeRender, { capture: true, passive: true })' in text
        # C3 (usability spec): transitionend/animationend now route through the
        # continuous rAF tracking loop instead of a single scheduleBadgeRender()
        # call, so badges follow the target during the transition, not just at
        # its end. See onContinuousTrackStart/onContinuousTrackEnd.
        assert 'document.addEventListener("transitionstart", onContinuousTrackStart, true)' in text
        assert 'document.addEventListener("animationstart", onContinuousTrackStart, true)' in text
        assert 'document.addEventListener("transitionend", onContinuousTrackEnd, true)' in text
        assert 'document.addEventListener("animationend", onContinuousTrackEnd, true)' in text
        assert 'window.addEventListener("load", scheduleBadgeRender, { passive: true })' in text
        assert "document.fonts.ready" in text
        assert "new ResizeObserver(scheduleBadgeRender)" in text
        assert "1500" in text
        assert "retryCount >= 5" in text
        assert "30000" not in text
    finally:
        stop_proc(proc)


def test_07_proxy_injects_html(tmp_path: Path, target_server: int):
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{target_server}")
    try:
        status, headers, body = get(port)
        assert status == 200
        assert headers["x-content-type-options"] == "nosniff"
        text = body.decode()
        assert "akaire-script" in text
        assert "Proxy Target" in text
    finally:
        stop_proc(proc)


def test_08_proxy_passthrough_js_without_injection(tmp_path: Path, target_server: int):
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{target_server}")
    try:
        status, headers, body = get(port, "/app.js")
        assert status == 200
        assert headers["content-type"] == "application/javascript"
        assert b"akaire-script" not in body
        assert body == b"console.log('asset');"
    finally:
        stop_proc(proc)


def test_09_proxy_rejects_private_ip_without_allow_remote(tmp_path: Path):
    port = free_port()
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "proxy",
            "http://192.168.1.1:9999",
            "--port",
            str(port),
            "--feedback-json",
            str(tmp_path / "x.feedback.json"),
        ],
        text=True,
        capture_output=True,
        timeout=5,
    )
    assert proc.returncode == 1
    assert "loopback" in proc.stderr


def test_10_proxy_does_not_follow_redirects(tmp_path: Path, target_server: int):
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{target_server}")
    try:
        status, headers, body = get(port, "/redirect")
        assert status == 302
        assert headers["location"] == f"http://localhost:{port}/next"
        assert body == b""
    finally:
        stop_proc(proc)


def test_11_host_header_rejected(tmp_path: Path):
    proc, port, _html, _feedback = start_review_server(tmp_path, "--no-auto-shutdown")
    try:
        status, _headers, body = get(port, "/", host="evil.com")
        assert status == 421
        assert b"host not allowed" in body
    finally:
        stop_proc(proc)


def test_12_origin_rejected_for_api(tmp_path: Path):
    proc, port, _html, _feedback = start_review_server(tmp_path, "--no-auto-shutdown")
    try:
        status, _headers, body = get(port, REVIEW_PREFIX + "/api/comments", origin="https://evil.com")
        assert status == 403
        assert b"origin not allowed" in body
    finally:
        stop_proc(proc)


def test_12b_post_without_origin_is_rejected(tmp_path: Path):
    proc, port, _html, _feedback = start_review_server(tmp_path, "--no-auto-shutdown")
    try:
        status, body = post_json(
            port,
            REVIEW_PREFIX + "/api/comments",
            {"selector": "#target", "body": "Originless write", "selected_text": "Target"},
            origin=None,
        )
        assert status == 403
        assert b"Origin header required" in body
        assert b"akaire CLI" in body
    finally:
        stop_proc(proc)


def test_13_xss_safe_sink_and_script_body_stored_as_text(tmp_path: Path):
    proc, port, _html, _feedback = start_review_server(tmp_path, "--no-auto-shutdown")
    try:
        status, data = post_json(
            port,
            REVIEW_PREFIX + "/api/comments",
            {"selector": "#target", "body": "<script>alert(1)</script>", "selected_text": "Target"},
        )
        assert status == 201
        assert b"<script>alert(1)</script>" in data
        code = SCRIPT.read_text(encoding="utf-8")
        assert ".textContent" in code
        assert "innerHTML" not in code
    finally:
        stop_proc(proc)


def test_14_feedback_json_permission_0600(tmp_path: Path):
    proc, _port, _html, feedback = start_review_server(tmp_path, "--no-auto-shutdown")
    try:
        assert feedback.exists()
        assert oct(feedback.stat().st_mode & 0o777) == "0o600"
    finally:
        stop_proc(proc)


def test_14b_serve_feedback_json_option_uses_custom_api_store(tmp_path: Path):
    custom_feedback = tmp_path / "custom" / "chosen.feedback.json"
    proc, port, _html, default_feedback = start_review_server(
        tmp_path,
        "--feedback-json",
        str(custom_feedback),
        "--no-auto-shutdown",
    )
    try:
        assert custom_feedback.exists()
        assert not default_feedback.exists()
        status, body = post_json(
            port,
            REVIEW_PREFIX + "/api/comments",
            {"route": "/custom", "selector": "#target", "body": "Custom path comment", "selected_text": "Target copy"},
        )
        assert status == 201
        assert json.loads(body)["body"] == "Custom path comment"

        status, _headers, body = get(port, REVIEW_PREFIX + "/api/comments")
        assert status == 200
        comments = json.loads(body)
        assert len(comments) == 1
        assert comments[0]["route"] == "/custom"

        saved = json.loads(custom_feedback.read_text(encoding="utf-8"))
        assert saved["comments"][0]["body"] == "Custom path comment"
    finally:
        stop_proc(proc)


def test_15_default_bind_is_loopback_only(tmp_path: Path):
    proc, port, _html, _feedback = start_review_server(tmp_path, "--no-auto-shutdown")
    try:
        output = subprocess.run(
            [sys.executable, "-c", f"import socket; s=socket.socket(); s.settimeout(1); s.connect(('127.0.0.1',{port})); print(s.getpeername()[0]); s.close()"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert output.stdout.strip() == "127.0.0.1"
    finally:
        stop_proc(proc)


def test_15b_default_loopback_bind_does_not_warn(tmp_path: Path):
    proc, _port, _html, _feedback = start_review_server(tmp_path, "--no-auto-shutdown")
    try:
        pass
    finally:
        stop_proc(proc)
    assert "WARNING: akaire is bound" not in read_stderr(proc)


def test_15c_non_loopback_serve_bind_warns(tmp_path: Path):
    proc, _port, _html, _feedback = start_review_server(
        tmp_path,
        "--bind",
        "0.0.0.0",
        "--no-auto-shutdown",
    )
    try:
        pass
    finally:
        stop_proc(proc)
    stderr = read_stderr(proc)
    assert "WARNING: akaire is bound to 0.0.0.0 without authentication" in stderr
    assert "hosts on the same network can read/write comments" in stderr
    assert "Use only on trusted networks" in stderr


def test_15d_non_loopback_proxy_bind_warns_about_upstream(tmp_path: Path, target_server: int):
    proc, _port, _feedback = start_proxy(
        tmp_path,
        f"http://127.0.0.1:{target_server}",
        "--bind",
        "0.0.0.0",
    )
    try:
        pass
    finally:
        stop_proc(proc)
    stderr = read_stderr(proc)
    assert "WARNING: akaire is bound to 0.0.0.0 without authentication" in stderr
    assert "hosts on the same network can read/write comments and reach the upstream dev server" in stderr


def test_16_no_inner_html_literal_in_implementation():
    assert "innerHTML" not in SCRIPT.read_text(encoding="utf-8")


def test_17_auto_shutdown_after_last_tab_closed(tmp_path: Path):
    proc, port, _html, _feedback = start_review_server(tmp_path)
    post_json(port, REVIEW_PREFIX + "/api/session-start", {"tab_id": "tab1"})
    post_json(port, REVIEW_PREFIX + "/api/session-end", {"tab_id": "tab1"})
    proc.wait(timeout=5)
    assert proc.returncode == 0


def test_18_no_auto_shutdown_keeps_process_alive(tmp_path: Path):
    proc, port, _html, _feedback = start_review_server(tmp_path, "--no-auto-shutdown")
    try:
        post_json(port, REVIEW_PREFIX + "/api/session-start", {"tab_id": "tab1"})
        post_json(port, REVIEW_PREFIX + "/api/session-end", {"tab_id": "tab1"})
        time.sleep(1.5)
        assert proc.poll() is None
    finally:
        stop_proc(proc)


def test_19_multiple_tabs_only_shutdown_after_all_closed(tmp_path: Path):
    proc, port, _html, _feedback = start_review_server(tmp_path)
    post_json(port, REVIEW_PREFIX + "/api/session-start", {"tab_id": "tab1"})
    post_json(port, REVIEW_PREFIX + "/api/session-start", {"tab_id": "tab2"})
    post_json(port, REVIEW_PREFIX + "/api/session-end", {"tab_id": "tab1"})
    time.sleep(1.5)
    assert proc.poll() is None
    post_json(port, REVIEW_PREFIX + "/api/session-end", {"tab_id": "tab2"})
    proc.wait(timeout=5)
    assert proc.returncode == 0


def test_20_proxy_html_allows_only_same_origin_framing(tmp_path: Path, target_server: int):
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{target_server}")
    try:
        status, headers, body = get(port)
        assert status == 200
        assert headers["x-frame-options"] == "SAMEORIGIN"
        assert b"akaire-script" in body

        status, headers, body = get(port, "/xfo-sameorigin")
        assert status == 200
        assert headers["x-frame-options"] == "SAMEORIGIN"
        assert b"akaire-script" in body
    finally:
        stop_proc(proc)


def test_21_safe_header_value_rejects_cr_lf_nul():
    namespace = load_script_globals()
    safe_header_value = namespace["safe_header_value"]
    assert safe_header_value("plain value") == "plain value"
    for value in ["bad\rvalue", "bad\nvalue", "bad\x00value"]:
        with pytest.raises(ValueError):
            safe_header_value(value)


def test_22_link_local_host_and_origin_rejected():
    namespace = load_script_globals()
    assert namespace["is_allowed_host"]("169.254.169.254:7777", "0.0.0.0") is False
    assert namespace["is_allowed_origin"]("http://169.254.169.254:7777", "0.0.0.0") is False


def test_23_proxy_html_sets_no_store_cache_control(tmp_path: Path, target_server: int):
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{target_server}")
    try:
        status, headers, body = get(port)
        assert status == 200
        assert headers["cache-control"] == "no-store"
        assert b"akaire-script" in body
    finally:
        stop_proc(proc)


def test_24_csp_with_unsafe_inline_is_left_untouched():
    # Regression test: a CSP that already grants 'unsafe-inline' must NOT get a
    # nonce appended. Per the CSP spec, the mere presence of a nonce-source (or
    # hash-source) makes browsers disregard 'unsafe-inline' entirely, which
    # would silently break every un-nonced inline <script>/<style> the host
    # page emits itself (e.g. CSS-in-JS runtime style injection).
    namespace = load_script_globals()
    patch_csp_value = namespace["patch_csp_value"]

    permissive_csp = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
        "style-src 'self' 'unsafe-inline'"
    )
    patched, ok = patch_csp_value(permissive_csp, "TESTNONCE")
    assert ok is True
    assert patched == permissive_csp
    assert "nonce-TESTNONCE" not in patched


def test_25_csp_without_unsafe_inline_gets_nonce():
    namespace = load_script_globals()
    patch_csp_value = namespace["patch_csp_value"]

    strict_csp = "default-src 'self'; script-src 'self'; style-src 'self'"
    patched, ok = patch_csp_value(strict_csp, "TESTNONCE")
    assert ok is True
    assert "'nonce-TESTNONCE'" in patched.split("script-src")[1].split(";")[0]
    assert "'nonce-TESTNONCE'" in patched.split("style-src")[1].split(";")[0]


def test_26_csp_with_none_is_reported_blocked():
    namespace = load_script_globals()
    patch_csp_value = namespace["patch_csp_value"]

    blocked_csp = "default-src 'self'; script-src 'none'"
    _patched, ok = patch_csp_value(blocked_csp, "TESTNONCE")
    assert ok is False


def test_27_modal_overlay_context_prevents_badge_on_similar_modal(tmp_path: Path):
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "modal_review.html"
    html_path.write_text(
        """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Modal review fixture</title>
  <style>
    body { font-family: sans-serif; min-height: 760px; margin: 0; }
    .review-dialog {
      position: fixed;
      top: 96px;
      left: 96px;
      width: 340px;
      padding: 24px;
      border: 1px solid #777;
      background: #fff;
      box-shadow: 0 16px 48px rgba(0, 0, 0, 0.18);
    }
    .review-target {
      display: inline-block;
      margin-top: 16px;
      padding: 12px 18px;
      border: 0;
      background: #1f5fbf;
      color: #fff;
    }
  </style>
</head>
<body>
  <main>
    <div id="modal-host">
      <div id="modal-a" class="review-dialog sales-modal" role="dialog" aria-modal="true">
        <h1>Alpha Opportunity</h1>
        <p>Pipeline review</p>
        <button class="review-target primary-action" type="button">Approve plan</button>
      </div>
    </div>
  </main>
  <script>
    window.showModalB = function () {
      var host = document.getElementById("modal-host");
      var dialog = document.createElement("div");
      dialog.id = "modal-b";
      dialog.className = "review-dialog sales-modal";
      dialog.setAttribute("role", "dialog");
      dialog.setAttribute("aria-modal", "true");
      var title = document.createElement("h1");
      title.textContent = "Beta Renewal";
      var copy = document.createElement("p");
      copy.textContent = "Pipeline review";
      var button = document.createElement("button");
      button.className = "review-target primary-action";
      button.type = "button";
      button.textContent = "Approve plan";
      dialog.appendChild(title);
      dialog.appendChild(copy);
      dialog.appendChild(button);
      host.replaceChildren(dialog);
    };
  </script>
</body>
</html>
""",
        encoding="utf-8",
    )
    proc, port, _html, feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 700})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector("#akaire-floating-button")
                page.locator("#akaire-floating-button").click()
                page.locator("#modal-a .review-target").click()
                page.locator("#akaire-comment-body").fill("Check alpha target")
                page.locator(".akaire-modal-button.primary").click()
                page.wait_for_selector(".akaire-element-badge")

                stored = json.loads(feedback.read_text(encoding="utf-8"))
                assert stored["comments"][0]["selector"].startswith("akaire-text:button:")
                overlay = stored["comments"][0]["element_context"]["overlay"]
                assert overlay["tag"] == "div"
                assert overlay["text"].startswith("Alpha Opportunity")

                page.evaluate("window.showModalB()")
                page.wait_for_function(
                    """() => {
                      const target = document.querySelector("#modal-b .review-target");
                      if (!target) return false;
                      const targetRect = target.getBoundingClientRect();
                      return Array.from(document.querySelectorAll(".akaire-element-badge")).every((badge) => {
                        const rect = badge.getBoundingClientRect();
                        return rect.right <= targetRect.left ||
                          rect.left >= targetRect.right ||
                          rect.bottom <= targetRect.top ||
                          rect.top >= targetRect.bottom;
                      });
                    }""",
                    timeout=3000,
                )
                result = page.evaluate(
                    """() => {
                      const targetRect = document.querySelector("#modal-b .review-target").getBoundingClientRect();
                      const badges = Array.from(document.querySelectorAll(".akaire-element-badge")).map((badge) => {
                        const rect = badge.getBoundingClientRect();
                        return {
                          left: rect.left,
                          top: rect.top,
                          right: rect.right,
                          bottom: rect.bottom
                        };
                      });
                      const overlapping = badges.some((rect) => !(rect.right <= targetRect.left ||
                        rect.left >= targetRect.right ||
                        rect.bottom <= targetRect.top ||
                        rect.top >= targetRect.bottom));
                      return {badgeCount: badges.length, targetRect: {
                        left: targetRect.left,
                        top: targetRect.top,
                        right: targetRect.right,
                        bottom: targetRect.bottom
                      }, badges, overlapping};
                    }"""
                )
                assert result["overlapping"] is False
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_28_legacy_feedback_without_overlay_field_still_loads(tmp_path: Path):
    html_path = tmp_path / "legacy.html"
    html_path.write_text(
        "<!doctype html><html><body><main><p id='target'>Target copy</p></main></body></html>",
        encoding="utf-8",
    )
    feedback = tmp_path / "legacy.feedback.json"
    write_feedback(
        feedback,
        [
            {
                "id": "c_legacy",
                "route": "/",
                "selector": "#target",
                "selected_text": "Target copy",
                "body": "legacy comment",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
                "element_context": {"tag": "p", "text": "Target copy"},
            }
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        status, _headers, body = get(port, REVIEW_PREFIX + "/api/comments")
        assert status == 200
        comments = json.loads(body)
        assert len(comments) == 1
        assert comments[0]["id"] == "c_legacy"
        assert comments[0]["element_context"] == {"tag": "p", "text": "Target copy"}
    finally:
        stop_proc(proc)


def test_29_proxy_target_url_path_is_initial_only_and_request_path_is_not_prefixed(tmp_path: Path, path_echo_server):
    target_port, seen, expected = path_echo_server
    target_url = f"http://127.0.0.1:{target_port}{expected}#details"
    proc, port, _feedback = start_proxy(tmp_path, target_url)
    try:
        status, _headers, body = get(port, expected)
        assert status == 200
        assert expected.encode() in body
        assert b"akaire-script" in body

        status, _headers, body = get(port, expected)
        assert status == 200
        assert expected.encode() in body
        assert seen[-2:] == [expected, expected]
        assert expected.replace("/agents/", "/agents/agents/") not in seen

        namespace = load_script_globals()
        target = namespace["ProxyTarget"](target_url, False)
        assert target.initial_request_target == expected + "#details"
        assert target.path_for(expected) == expected
        assert target.path_for("/") == "/"
    finally:
        stop_proc(proc)


def test_30_proxy_skips_akaire_injection_for_iframe_fetch_dest(tmp_path: Path, target_server: int):
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{target_server}")
    try:
        status, headers, body = get(port, "/", extra_headers={"Sec-Fetch-Dest": "iframe"})
        assert status == 200
        assert b"Proxy Target" in body
        assert b"akaire-script" not in body
        assert "x-frame-options" not in headers

        status, headers, body = get(port, "/", extra_headers={"Sec-Fetch-Dest": "document"})
        assert status == 200
        assert b"akaire-script" in body
        assert headers["x-frame-options"] == "SAMEORIGIN"

        status, _headers, body = get(port)
        assert status == 200
        assert b"akaire-script" in body
    finally:
        stop_proc(proc)


def test_31_comment_list_shows_all_routes_while_badges_stay_on_current_route(tmp_path: Path):
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "routes.html"
    html_path.write_text(
        """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Route fixture</title>
  <style>
    body { font-family: sans-serif; min-height: 720px; padding: 48px; }
    .target { display: block; width: 220px; margin: 0 0 72px; padding: 20px; border: 1px solid #999; }
  </style>
</head>
<body>
  <main>
    <p id="target-alpha" class="target">Alpha route target</p>
    <p id="target-beta" class="target">Beta route target</p>
  </main>
</body>
</html>
""",
        encoding="utf-8",
    )
    feedback = html_path.with_name("routes.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c_alpha",
                "route": "/alpha",
                "selector": "#target-alpha",
                "selected_text": "Alpha route target",
                "body": "Alpha route comment",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            },
            {
                "id": "c_beta",
                "route": "/beta",
                "selector": "#target-beta",
                "selected_text": "Beta route target",
                "body": "Beta route comment",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:01:00Z",
                "updated_at": "2026-01-01T00:01:00Z",
                "replies": [],
            },
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 700})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector("#akaire-panel")
                page.evaluate(
                    """() => {
                      history.pushState({}, "", "/alpha");
                      window.dispatchEvent(new PopStateEvent("popstate"));
                    }"""
                )
                page.wait_for_function(
                    """() => document.querySelectorAll(".akaire-card").length === 2 &&
                      document.querySelectorAll(".akaire-element-badge").length === 1"""
                )
                list_text = page.locator("#akaire-list").inner_text()
                assert "Alpha route comment" in list_text
                assert "Beta route comment" in list_text
                assert "/alpha" in list_text
                assert "/beta" in list_text
                assert page.locator("#akaire-count").inner_text() == "2/2"

                result = page.evaluate(
                    """() => {
                      const badge = document.querySelector(".akaire-element-badge").getBoundingClientRect();
                      const alpha = document.querySelector("#target-alpha").getBoundingClientRect();
                      const beta = document.querySelector("#target-beta").getBoundingClientRect();
                      const overlaps = (a, b) => !(a.right <= b.left || a.left >= b.right ||
                        a.bottom <= b.top || a.top >= b.bottom);
                      return {alpha: overlaps(badge, alpha), beta: overlaps(badge, beta)};
                    }"""
                )
                assert result == {"alpha": True, "beta": False}
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_32_selector_collision_uses_text_context_after_dom_reorder(tmp_path: Path):
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "selector_collision.html"
    html_path.write_text(
        """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Selector collision fixture</title>
  <style>
    body { font-family: sans-serif; min-height: 620px; padding: 48px; }
    .target-list { display: grid; gap: 56px; width: 260px; }
    .review-target { display: block; width: 220px; padding: 18px; border: 1px solid #777; background: #fff; }
  </style>
</head>
<body>
  <main>
    <div id="targets" class="target-list">
      <button class="review-target primary-action" data-testid="same-action" type="button">Alpha target</button>
      <button class="review-target primary-action" data-testid="same-action" type="button">Beta target</button>
    </div>
  </main>
  <script>
    window.reverseTargets = function () {
      var host = document.getElementById("targets");
      host.appendChild(host.firstElementChild);
    };
  </script>
</body>
</html>
""",
        encoding="utf-8",
    )
    feedback = html_path.with_name("selector_collision.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c_alpha",
                "route": "/",
                "selector": 'button[data-testid="same-action"]',
                "selected_text": "Alpha target",
                "body": "Alpha stays pinned",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
                "element_context": {
                    "tag": "button",
                    "classes": ["review-target", "primary-action"],
                    "text": "Alpha target",
                    "position": {"x": 48, "y": 48, "width": 220, "height": 56},
                },
            }
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 700})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector(".akaire-element-badge")
                page.wait_for_function(
                    """() => {
                      const badge = document.querySelector(".akaire-element-badge");
                      const alpha = Array.from(document.querySelectorAll(".review-target"))
                        .find((el) => el.textContent.trim() === "Alpha target");
                      const beta = Array.from(document.querySelectorAll(".review-target"))
                        .find((el) => el.textContent.trim() === "Beta target");
                      if (!badge || !alpha || !beta) return false;
                      const overlaps = (a, b) => !(a.right <= b.left || a.left >= b.right ||
                        a.bottom <= b.top || a.top >= b.bottom);
                      return overlaps(badge.getBoundingClientRect(), alpha.getBoundingClientRect()) &&
                        !overlaps(badge.getBoundingClientRect(), beta.getBoundingClientRect());
                    }"""
                )

                page.evaluate("window.reverseTargets()")
                page.wait_for_function(
                    """() => {
                      const first = document.querySelector(".review-target");
                      const badge = document.querySelector(".akaire-element-badge");
                      const alpha = Array.from(document.querySelectorAll(".review-target"))
                        .find((el) => el.textContent.trim() === "Alpha target");
                      const beta = Array.from(document.querySelectorAll(".review-target"))
                        .find((el) => el.textContent.trim() === "Beta target");
                      if (!badge || !alpha || !beta || first.textContent.trim() !== "Beta target") return false;
                      const overlaps = (a, b) => !(a.right <= b.left || a.left >= b.right ||
                        a.bottom <= b.top || a.top >= b.bottom);
                      return overlaps(badge.getBoundingClientRect(), alpha.getBoundingClientRect()) &&
                        !overlaps(badge.getBoundingClientRect(), beta.getBoundingClientRect());
                    }"""
                )
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_33_comment_list_is_own_scroll_container_for_many_comments(tmp_path: Path):
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "many_comments.html"
    html_path.write_text(
        """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Many comments fixture</title>
  <style>
    body { font-family: sans-serif; min-height: 900px; padding: 32px; }
    .target { margin: 0 0 12px; padding: 10px; border: 1px solid #999; }
  </style>
</head>
<body>
  <main>
"""
        + "\n".join(f"    <p id='target-{idx}' class='target'>Target copy {idx}</p>" for idx in range(20))
        + """
  </main>
</body>
</html>
""",
        encoding="utf-8",
    )
    feedback = html_path.with_name("many_comments.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": f"c_{idx:02d}",
                "route": "/",
                "selector": f"#target-{idx}",
                "selected_text": f"Target copy {idx}",
                "body": f"Comment body {idx}",
                "status": "open",
                "author": "user",
                "created_at": f"2026-01-01T00:{idx:02d}:00Z",
                "updated_at": f"2026-01-01T00:{idx:02d}:00Z",
                "replies": [],
            }
            for idx in range(20)
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 520})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_function(
                    """() => {
                      const list = document.querySelector("#akaire-list");
                      return list && document.querySelectorAll(".akaire-card").length === 20 &&
                        list.scrollHeight > list.clientHeight;
                    }"""
                )
                metrics = page.evaluate(
                    """() => {
                      const list = document.querySelector("#akaire-list");
                      const rect = list.getBoundingClientRect();
                      return {
                        scrollHeight: list.scrollHeight,
                        clientHeight: list.clientHeight,
                        top: rect.top,
                        bottom: rect.bottom,
                        viewportHeight: window.innerHeight
                      };
                    }"""
                )
                assert metrics["scrollHeight"] > metrics["clientHeight"]
                assert metrics["clientHeight"] <= metrics["viewportHeight"]
                assert metrics["top"] >= 0
                assert metrics["bottom"] <= metrics["viewportHeight"] + 1

                page.evaluate(
                    """() => {
                      const list = document.querySelector("#akaire-list");
                      list.scrollTop = list.scrollHeight;
                    }"""
                )
                page.wait_for_function(
                    """() => {
                      const list = document.querySelector("#akaire-list");
                      const last = document.querySelector('[data-comment-id="c_19"]');
                      if (!list || !last) return false;
                      const listRect = list.getBoundingClientRect();
                      const lastRect = last.getBoundingClientRect();
                      return lastRect.top >= listRect.top - 1 && lastRect.bottom <= listRect.bottom + 1;
                    }"""
                )
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_34_comment_display_numbers_stay_stable_across_resolve_and_reopen(tmp_path: Path):
    # C2 (usability spec): numbering is a single, stable, created_at-ordered
    # sequence over ALL comments regardless of status, so resolving/reopening
    # one comment must never renumber its siblings. Resolved cards keep their
    # number alongside the checkmark so "#3" stays referenceable after resolve.
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "stable_numbering.html"
    html_path.write_text(
        """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Stable numbering fixture</title>
  <style>
    body { font-family: sans-serif; min-height: 720px; padding: 48px; }
    .target { display: block; width: 240px; margin: 0 0 72px; padding: 18px; border: 1px solid #777; }
  </style>
</head>
<body>
  <main>
    <p id="target-a" class="target">Target A</p>
    <p id="target-b" class="target">Target B</p>
    <p id="target-c" class="target">Target C</p>
  </main>
</body>
</html>
""",
        encoding="utf-8",
    )
    feedback = html_path.with_name("stable_numbering.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c_a",
                "route": "/",
                "selector": "#target-a",
                "selected_text": "Target A",
                "body": "Comment A",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            },
            {
                "id": "c_b",
                "route": "/",
                "selector": "#target-b",
                "selected_text": "Target B",
                "body": "Comment B (will be resolved then reopened)",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:01:00Z",
                "updated_at": "2026-01-01T00:01:00Z",
                "replies": [],
            },
            {
                "id": "c_c",
                "route": "/",
                "selector": "#target-c",
                "selected_text": "Target C",
                "body": "Comment C",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:02:00Z",
                "updated_at": "2026-01-01T00:02:00Z",
                "replies": [],
            },
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 700})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_function(
                    """() => document.querySelectorAll(".akaire-card").length === 3 &&
                      document.querySelectorAll(".akaire-element-badge").length === 3"""
                )
                # Badge DOM insertion order is not sorted (badges are absolutely
                # positioned and reused/recreated independently of card order),
                # so compare the badge number *set* rather than array order.
                read_numbers = """() => ({
                      badges: Array.from(document.querySelectorAll(".akaire-element-badge")).map((badge) => badge.textContent.trim()).sort(),
                      a: document.querySelector('[data-comment-id="c_a"] .akaire-card-index').textContent.trim(),
                      b: document.querySelector('[data-comment-id="c_b"] .akaire-card-index').textContent.trim(),
                      c: document.querySelector('[data-comment-id="c_c"] .akaire-card-index').textContent.trim(),
                      bIsResolved: !!document.querySelector('[data-comment-id="c_b"] .akaire-card-index.is-resolved')
                    })"""
                initial = page.evaluate(read_numbers)
                assert initial == {
                    "badges": ["1", "2", "3"],
                    "a": "1",
                    "b": "2",
                    "c": "3",
                    "bIsResolved": False,
                }

                page.locator('[data-comment-id="c_b"] [data-action="toggle"]').click()
                page.wait_for_function(
                    """() => {
                      const b = document.querySelector('[data-comment-id="c_b"] .akaire-card-index');
                      return b && b.classList.contains("is-resolved");
                    }"""
                )
                after_resolve = page.evaluate(read_numbers)
                assert after_resolve == {
                    "badges": ["1", "3"],
                    "a": "1",
                    "b": "2",
                    "c": "3",
                    "bIsResolved": True,
                }
                assert page.locator('[data-comment-id="c_b"] .akaire-card-index.is-resolved svg').count() == 1

                page.locator('[data-comment-id="c_b"] [data-action="toggle"]').click()
                page.wait_for_function(
                    """() => {
                      const b = document.querySelector('[data-comment-id="c_b"] .akaire-card-index');
                      return b && !b.classList.contains("is-resolved");
                    }"""
                )
                after_reopen = page.evaluate(read_numbers)
                assert after_reopen == {
                    "badges": ["1", "2", "3"],
                    "a": "1",
                    "b": "2",
                    "c": "3",
                    "bIsResolved": False,
                }
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_35_quote_click_expands_without_scrolling_to_target(tmp_path: Path):
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "quote_expand.html"
    long_selected_text = " ".join([f"selected text segment {idx}" for idx in range(80)])
    html_path.write_text(
        f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Quote expand fixture</title>
  <style>
    body {{ font-family: sans-serif; min-height: 2200px; padding: 32px; }}
    #spacer {{ height: 1500px; }}
    #long-target {{ width: 260px; padding: 20px; border: 1px solid #777; }}
  </style>
</head>
<body>
  <main>
    <div id="spacer"></div>
    <p id="long-target">{long_selected_text}</p>
  </main>
</body>
</html>
""",
        encoding="utf-8",
    )
    feedback = html_path.with_name("quote_expand.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c_long",
                "route": "/",
                "selector": "#long-target",
                "selected_text": long_selected_text,
                "body": "The body remains fully visible.",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 700})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_function(
                    """() => {
                      const quote = document.querySelector('[data-comment-id="c_long"] .akaire-quote');
                      const toggle = document.querySelector('[data-comment-id="c_long"] .akaire-quote-toggle');
                      return quote && toggle && quote.classList.contains("is-expandable") && !toggle.hidden;
                    }"""
                )
                page.evaluate("window.scrollTo(0, 0)")
                initial = page.evaluate(
                    """() => {
                      const quote = document.querySelector('[data-comment-id="c_long"] .akaire-quote');
                      return {
                        clientHeight: quote.clientHeight,
                        scrollHeight: quote.scrollHeight,
                        expanded: quote.classList.contains("is-expanded"),
                        scrollY: window.scrollY
                      };
                    }"""
                )
                assert initial["clientHeight"] < initial["scrollHeight"]
                assert initial["expanded"] is False
                assert initial["scrollY"] == 0

                page.locator('[data-comment-id="c_long"] .akaire-quote').click()
                page.wait_for_function(
                    """() => {
                      const quote = document.querySelector('[data-comment-id="c_long"] .akaire-quote');
                      return quote && quote.classList.contains("is-expanded") &&
                        quote.clientHeight >= quote.scrollHeight - 1;
                    }"""
                )
                page.wait_for_timeout(300)
                after = page.evaluate(
                    """() => {
                      const quote = document.querySelector('[data-comment-id="c_long"] .akaire-quote');
                      const toggle = document.querySelector('[data-comment-id="c_long"] .akaire-quote-toggle');
                      return {
                        clientHeight: quote.clientHeight,
                        scrollHeight: quote.scrollHeight,
                        expanded: quote.classList.contains("is-expanded"),
                        toggleText: toggle.textContent.trim(),
                        scrollY: window.scrollY
                      };
                    }"""
                )
                assert after["expanded"] is True
                assert after["clientHeight"] > initial["clientHeight"]
                assert after["clientHeight"] >= after["scrollHeight"] - 1
                assert after["toggleText"] == "折りたたむ"
                assert after["scrollY"] < 20
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_36_badge_tracks_target_inside_internal_scroll_container(tmp_path: Path):
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "internal_scroll.html"
    html_path.write_text(
        """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Internal scroll fixture</title>
  <style>
    body { font-family: sans-serif; margin: 0; min-height: 700px; padding: 40px; }
    #scroller { width: 320px; height: 200px; overflow: auto; border: 1px solid #555; }
    #lead { height: 130px; }
    #target { width: 180px; height: 36px; margin: 0; padding: 8px; border: 1px solid #777; box-sizing: border-box; }
    #tail { height: 300px; }
  </style>
</head>
<body>
  <main>
    <div id="scroller">
      <div id="lead"></div>
      <div id="target">Scrollable target</div>
      <div id="tail"></div>
    </div>
  </main>
</body>
</html>
""",
        encoding="utf-8",
    )
    feedback = html_path.with_name("internal_scroll.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c_scroll",
                "route": "/",
                "selector": "#target",
                "selected_text": "Scrollable target",
                "body": "Track internal scroll",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 600})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_function(
                    """() => {
                      const badge = document.querySelector(".akaire-element-badge");
                      const target = document.querySelector("#target");
                      if (!badge || !target) return false;
                      const a = badge.getBoundingClientRect();
                      const b = target.getBoundingClientRect();
                      return !(a.right <= b.left || a.left >= b.right || a.bottom <= b.top || a.top >= b.bottom);
                    }"""
                )
                initial = page.evaluate(
                    """() => {
                      const badge = document.querySelector(".akaire-element-badge").getBoundingClientRect();
                      const target = document.querySelector("#target").getBoundingClientRect();
                      return {
                        scrollTop: document.querySelector("#scroller").scrollTop,
                        badgeTop: badge.top,
                        targetTop: target.top
                      };
                    }"""
                )

                page.evaluate(
                    """() => {
                      document.querySelector("#scroller").scrollTop += 100;
                    }"""
                )
                page.wait_for_function(
                    """() => {
                      const scroller = document.querySelector("#scroller");
                      const badge = document.querySelector(".akaire-element-badge");
                      const target = document.querySelector("#target");
                      if (!scroller || scroller.scrollTop < 100 || !badge || !target) return false;
                      const a = badge.getBoundingClientRect();
                      const b = target.getBoundingClientRect();
                      return !(a.right <= b.left || a.left >= b.right || a.bottom <= b.top || a.top >= b.bottom);
                    }"""
                )
                after = page.evaluate(
                    """() => {
                      const badge = document.querySelector(".akaire-element-badge").getBoundingClientRect();
                      const target = document.querySelector("#target").getBoundingClientRect();
                      return {
                        scrollTop: document.querySelector("#scroller").scrollTop,
                        badgeTop: badge.top,
                        targetTop: target.top
                      };
                    }"""
                )
                assert initial["scrollTop"] == 0
                assert after["scrollTop"] >= 100
                assert after["targetTop"] < initial["targetTop"] - 80
                assert abs((after["badgeTop"] - after["targetTop"]) + 8) <= 2
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_37_badge_uses_overlay_coordinate_space_with_positioned_body(tmp_path: Path):
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "positioned_body.html"
    html_path.write_text(
        """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Positioned body fixture</title>
  <style>
    body { position: relative; margin: 40px; font-family: sans-serif; min-height: 600px; }
    #target { width: 24px; height: 24px; margin: 0; padding: 0; border: 1px solid #777; box-sizing: border-box; line-height: 22px; }
  </style>
</head>
<body>
  <main>
    <div id="target">A</div>
  </main>
</body>
</html>
""",
        encoding="utf-8",
    )
    feedback = html_path.with_name("positioned_body.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c_positioned",
                "route": "/",
                "selector": "#target",
                "selected_text": "A",
                "body": "Body offset should not move the badge",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 600})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector(".akaire-element-badge")
                result = page.evaluate(
                    """() => {
                      const badge = document.querySelector(".akaire-element-badge").getBoundingClientRect();
                      const target = document.querySelector("#target").getBoundingClientRect();
                      const overlaps = !(badge.right <= target.left || badge.left >= target.right ||
                        badge.bottom <= target.top || badge.top >= target.bottom);
                      return {
                        overlaps,
                        dx: badge.left - target.left,
                        dy: badge.top - target.top
                      };
                    }"""
                )
                assert result["overlaps"] is True
                assert abs(result["dx"] + 8) <= 2
                assert abs(result["dy"] + 8) <= 2
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_38_badge_rerenders_after_transition_layout_shift(tmp_path: Path):
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "transition_shift.html"
    html_path.write_text(
        """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Transition layout shift fixture</title>
  <style>
    body { font-family: sans-serif; margin: 0; min-height: 720px; padding: 56px; }
    #spacer { height: 20px; transition: height 0.5s linear; }
    #spacer.expanded { height: 180px; }
    #target { width: 180px; margin-top: 12px; padding: 10px; border: 1px solid #777; }
  </style>
</head>
<body>
  <main>
    <div id="spacer"></div>
    <div id="target">Shifted target</div>
  </main>
  <script>
    window.expandSpacer = function () {
      document.getElementById("spacer").classList.add("expanded");
    };
  </script>
</body>
</html>
""",
        encoding="utf-8",
    )
    feedback = html_path.with_name("transition_shift.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c_shift",
                "route": "/",
                "selector": "#target",
                "selected_text": "Shifted target",
                "body": "Track transition layout shift",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 620})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_function(
                    """() => {
                      const badge = document.querySelector(".akaire-element-badge");
                      const target = document.querySelector("#target");
                      if (!badge || !target) return false;
                      const a = badge.getBoundingClientRect();
                      const b = target.getBoundingClientRect();
                      return !(a.right <= b.left || a.left >= b.right || a.bottom <= b.top || a.top >= b.bottom);
                    }"""
                )
                initial = page.evaluate(
                    """() => document.querySelector("#target").getBoundingClientRect().top"""
                )

                page.evaluate("window.expandSpacer()")
                page.wait_for_function(
                    """() => {
                      const spacer = document.querySelector("#spacer");
                      const badge = document.querySelector(".akaire-element-badge");
                      const target = document.querySelector("#target");
                      if (!spacer || !badge || !target || parseFloat(getComputedStyle(spacer).height) < 170) return false;
                      const a = badge.getBoundingClientRect();
                      const b = target.getBoundingClientRect();
                      return !(a.right <= b.left || a.left >= b.right || a.bottom <= b.top || a.top >= b.bottom);
                    }""",
                    timeout=3000,
                )
                after = page.evaluate(
                    """() => {
                      const badge = document.querySelector(".akaire-element-badge").getBoundingClientRect();
                      const target = document.querySelector("#target").getBoundingClientRect();
                      return {
                        badgeTop: badge.top,
                        targetTop: target.top
                      };
                    }"""
                )
                assert after["targetTop"] > initial + 140
                assert abs((after["badgeTop"] - after["targetTop"]) + 8) <= 2
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_71_badge_node_is_reused_across_comment_set_change(tmp_path: Path):
    # Regression: renderBadges() used to replaceChildren() the whole overlay on
    # every call, so any comment-set change (the 4s poll's renderAll) tore down
    # and recreated ALL badges -> every badge flashed. The fix reconciles: it
    # reuses the existing badge DOM node keyed by comment id and only updates
    # position/number. This test tags the existing badge, adds a second comment
    # (which the poll picks up and re-renders), and asserts the original node
    # survived (probe intact) while the new badge was added. On the pre-fix code
    # the tagged node is destroyed and the probe is lost.
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "badge_reuse.html"
    html_path.write_text(
        """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Badge reuse fixture</title>
</head>
<body>
  <main>
    <p id="target" style="position:fixed;left:120px;top:100px;width:180px;height:40px;">Stable target</p>
  </main>
</body>
</html>
""",
        encoding="utf-8",
    )
    feedback = html_path.with_name("badge_reuse.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c_reuse",
                "route": "/",
                "selector": "#target",
                "selected_text": "Stable target",
                "body": "Keep the badge node stable",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 620})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector(".akaire-element-badge[data-comment-id=\"c_reuse\"]")
                result = page.evaluate(
                    """async () => {
                      const layer = document.getElementById("akaire-overlay-layer");
                      const orig = layer.querySelector(".akaire-element-badge[data-comment-id=\\"c_reuse\\"]");
                      orig.__probe = "keep";
                      const res = await fetch("/__akaire__/api/comments", {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ route: "/", selector: "#target", selected_text: "Stable target", body: "second" })
                      });
                      const deadline = Date.now() + 9000;
                      while (Date.now() < deadline && layer.querySelectorAll(".akaire-element-badge").length < 2) {
                        await new Promise((r) => setTimeout(r, 150));
                      }
                      const orig2 = layer.querySelector(".akaire-element-badge[data-comment-id=\\"c_reuse\\"]");
                      return {
                        postStatus: res.status,
                        badgeCount: layer.querySelectorAll(".akaire-element-badge").length,
                        probeSurvived: !!(orig2 && orig2.__probe === "keep"),
                        left: orig2 && parseFloat(orig2.style.left),
                        top: orig2 && parseFloat(orig2.style.top)
                      };
                    }"""
                )
                assert result["postStatus"] == 201
                assert result["badgeCount"] == 2
                assert result["probeSurvived"] is True
                assert math.isfinite(result["left"])
                assert math.isfinite(result["top"])
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def _write_cross_route_fixture(html_path: Path) -> None:
    # Pseudo-SPA with two routes ("/a", "/b"). Route "/a" renders #targetX
    # synchronously. Route "/b" mounts #targetY only ~250ms after popstate,
    # simulating an SPA's async re-render so the cross-route retry loop in
    # scrollToTarget() is actually exercised (not just a same-tick lookup).
    # The initial replaceState (before akaire's injected script runs) fakes
    # an initial route of "/a" without a real navigation, since serve mode
    # only serves "/" and would 404 on a real GET to "/a".
    html_path.write_text(
        """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Cross-route jump fixture</title>
  <script>history.replaceState(history.state, "", "/a");</script>
</head>
<body>
  <main>
    <div id="viewA">
      <p id="targetX" style="position:fixed;left:80px;top:80px;width:160px;height:40px;">Target X on A</p>
    </div>
    <div id="viewB"></div>
  </main>
  <script>
    window.addEventListener("popstate", function () {
      var viewA = document.getElementById("viewA");
      var viewB = document.getElementById("viewB");
      if (location.pathname === "/b") {
        viewA.innerHTML = "";
        setTimeout(function () {
          viewB.innerHTML = '<p id="targetY" style="position:fixed;left:80px;top:160px;width:160px;height:40px;">Target Y on B</p>';
        }, 250);
      } else {
        viewB.innerHTML = "";
        viewA.innerHTML = '<p id="targetX" style="position:fixed;left:80px;top:80px;width:160px;height:40px;">Target X on A</p>';
      }
    });
  </script>
</body>
</html>
""",
        encoding="utf-8",
    )


def _patch_scroll_into_view_probe(page: Any) -> None:
    page.evaluate(
        """() => {
          const calls = [];
          window.__akaireScrollCalls = calls;
          const orig = Element.prototype.scrollIntoView;
          Element.prototype.scrollIntoView = function () {
            calls.push(this.id || this.tagName);
            return orig.apply(this, arguments);
          };
        }"""
    )


def test_72_card_click_jumps_to_off_route_element_via_history_api(tmp_path: Path):
    # Regression: scrollToTarget() used to only try findElementBySelector() on
    # the current route and fall back straight to focusCard() (sidebar flash)
    # for any comment on a different route. This asserts the best-effort
    # cross-route jump: pushState + synthetic popstate to the comment's route,
    # then retry findElementBySelector() until the target mounts.
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "cross_route.html"
    _write_cross_route_fixture(html_path)
    feedback = html_path.with_name("cross_route.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c_cross",
                "route": "/b",
                "selector": "#targetY",
                "element_context": {"tag": "p", "text": "Target Y on B"},
                "selected_text": "Target Y on B",
                "body": "jump to route b",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 620})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector('.akaire-card[data-comment-id="c_cross"]')
                _patch_scroll_into_view_probe(page)
                page.click('.akaire-card[data-comment-id="c_cross"] .akaire-selector')
                page.wait_for_function(
                    """() => window.__akaireScrollCalls && window.__akaireScrollCalls.includes("targetY")""",
                    timeout=3000,
                )
                assert page.evaluate("() => location.pathname") == "/b"
                assert page.evaluate("() => !!document.getElementById('targetY')") is True
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_73_card_click_falls_back_to_focus_card_when_off_route_target_never_appears(tmp_path: Path):
    # Best-effort navigation must degrade safely: if the popstate-driven route
    # change happens but the target element never appears (router ignores
    # popstate, or the selector is simply stale), scrollToTarget() must not
    # throw and must still fall back to focusCard() (sidebar card flash),
    # exactly like the pre-existing same-route "not found" behavior.
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "cross_route_missing.html"
    _write_cross_route_fixture(html_path)
    feedback = html_path.with_name("cross_route_missing.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c_missing",
                "route": "/b",
                "selector": "#does-not-exist",
                "element_context": {"tag": "p", "text": "zzz_never_rendered_anywhere_zzz"},
                "selected_text": "never rendered",
                "body": "jump to route b but selector never mounts",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 620})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector('.akaire-card[data-comment-id="c_missing"]')
                console_errors: list[str] = []
                page.on("pageerror", lambda exc: console_errors.append(str(exc)))
                _patch_scroll_into_view_probe(page)
                page.click('.akaire-card[data-comment-id="c_missing"] .akaire-selector')
                page.wait_for_function(
                    """() => document
                          .querySelector('.akaire-card[data-comment-id="c_missing"]')
                          .classList.contains("is-focused")""",
                    timeout=3000,
                )
                assert page.evaluate("() => location.pathname") == "/b"
                assert page.evaluate("() => !!document.getElementById('does-not-exist')") is False
                assert console_errors == []
            finally:
                browser.close()
    finally:
        stop_proc(proc)


@pytest.fixture()
def api_echo_server():
    class ApiEchoHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def _respond(self, body: bytes, status: int = 200):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/api/echo":
                self._respond(b'{"upstream": "echo-get"}')
            else:
                self._respond(b'{"error": "not found"}', 404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or 0)
            payload = self.rfile.read(length) if length else b"null"
            if self.path == "/api/echo":
                self._respond(b'{"upstream": "echo-post", "echo": ' + payload + b"}")
            else:
                self._respond(b'{"error": "not found"}', 404)

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("X-Upstream-Options", "1")
            self.end_headers()

    port = free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), ApiEchoHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        server.server_close()


def options_request(port: int, path: str) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("OPTIONS", path, headers={"Host": f"127.0.0.1:{port}"})
    response = conn.getresponse()
    data = response.read()
    headers = {k.lower(): v for k, v in response.getheaders()}
    status = response.status
    conn.close()
    return status, headers, data


def test_39_concurrent_http_and_cli_writes_preserve_all_comments(tmp_path: Path):
    html_path = tmp_path / "concurrent.html"
    html_path.write_text(
        "<!doctype html><html><body><p id='target'>Target copy</p></body></html>",
        encoding="utf-8",
    )
    feedback = html_path.with_name("concurrent.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c_base",
                "route": "/",
                "selector": "#target",
                "selected_text": "Target copy",
                "body": "base comment",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    proc, port, _html, _fb = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        n = 15
        errors: list[str] = []

        def add_comment(i: int) -> None:
            try:
                status, body = post_json(
                    port,
                    REVIEW_PREFIX + "/api/comments",
                    {"selector": f"#target-{i}", "body": f"http comment {i}", "route": "/"},
                )
                if status != 201:
                    errors.append(f"POST {i} -> {status}: {body!r}")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"POST {i} raised {exc}")

        cli_procs = [
            subprocess.Popen(
                [sys.executable, str(SCRIPT), "reply", str(feedback), "c_base", f"cli reply {i}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for i in range(n)
        ]
        threads = [threading.Thread(target=add_comment, args=(i,)) for i in range(n)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        for cli in cli_procs:
            _out, err = cli.communicate(timeout=60)
            assert cli.returncode == 0, err
        assert not errors, errors

        data = json.loads(feedback.read_text(encoding="utf-8"))
        bodies = {comment["body"] for comment in data["comments"]}
        missing_comments = {f"http comment {i}" for i in range(n)} - bodies
        assert not missing_comments, f"lost comments: {sorted(missing_comments)}"
        base = next(comment for comment in data["comments"] if comment["id"] == "c_base")
        reply_bodies = {reply["body"] for reply in base["replies"]}
        missing_replies = {f"cli reply {i}" for i in range(n)} - reply_bodies
        assert not missing_replies, f"lost replies: {sorted(missing_replies)}"
    finally:
        stop_proc(proc)


def test_40_proxy_forwards_api_paths_to_upstream(tmp_path: Path, api_echo_server: int):
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{api_echo_server}")
    try:
        status, _headers, body = get(port, "/api/echo")
        assert status == 200
        assert b"echo-get" in body

        status, body = post_json(port, "/api/echo", {"value": 7}, origin=None)
        assert status == 200
        assert b"echo-post" in body
        assert b'"value": 7' in body or b'"value":7' in body

        status, body = post_json(port, "/api/echo", {"value": 8})
        assert status == 200
        assert b"echo-post" in body

        status, _headers, body = get(port, REVIEW_PREFIX + "/api/comments")
        assert status == 200
        assert json.loads(body.decode("utf-8")) == []
    finally:
        stop_proc(proc)


def test_41_proxy_forwards_options_to_upstream(tmp_path: Path, api_echo_server: int):
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{api_echo_server}")
    try:
        status, headers, _body = options_request(port, "/api/echo")
        assert status == 204
        assert headers.get("x-upstream-options") == "1"

        status, headers, _body = options_request(port, REVIEW_PREFIX + "/api/comments")
        assert status == 204
        assert "x-upstream-options" not in headers
        assert "OPTIONS" in headers.get("allow", "")
    finally:
        stop_proc(proc)


def test_42_mcp_watch_returns_pre_watch_user_comment_immediately(tmp_path: Path):
    feedback = tmp_path / "watch_entry.feedback.json"
    write_feedback(feedback, [])
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "mcp", str(feedback)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        mcp_request(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        write_feedback(
            feedback,
            [
                {
                    "id": "c_pre",
                    "route": "/",
                    "selector": "#target",
                    "selected_text": "Target",
                    "body": "Comment arriving before watch",
                    "status": "open",
                    "author": "user",
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-01T00:00:00Z",
                    "replies": [],
                }
            ],
        )
        started = time.time()
        response = mcp_request(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "watch_comments", "arguments": {"timeout_seconds": 3}},
            },
        )
        elapsed = time.time() - started
        payload = mcp_tool_payload(response)
        assert not payload.get("timeout")
        assert payload["count"] == 1
        assert payload["events"][0]["type"] == "comment"
        assert payload["events"][0]["comment"]["id"] == "c_pre"
        assert elapsed < 2.0, f"watch did not return immediately: {elapsed:.2f}s"
    finally:
        stop_proc(proc)


def test_43_sidebar_auto_updates_after_cli_reply_without_reload(tmp_path: Path):
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "poll.html"
    html_path.write_text(
        "<!doctype html><html><head><meta charset='utf-8'><title>poll</title></head>"
        "<body><main><p id='target'>Target copy</p></main></body></html>",
        encoding="utf-8",
    )
    feedback = html_path.with_name("poll.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c1",
                "route": "/",
                "selector": "#target",
                "selected_text": "Target copy",
                "body": "please fix",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    proc, port, _html, _fb = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector('.akaire-card[data-comment-id="c1"]')
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "reply", str(feedback), "c1", "fixed via cli"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                assert result.returncode == 0, result.stderr
                page.wait_for_function(
                    """() => Array.from(
                          document.querySelectorAll('.akaire-card[data-comment-id="c1"] .akaire-reply-body')
                        ).some(el => el.textContent.includes("fixed via cli"))""",
                    timeout=10000,
                )
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_44_poll_rerender_preserves_reply_draft_and_focus(tmp_path: Path):
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "draft.html"
    html_path.write_text(
        "<!doctype html><html><head><meta charset='utf-8'><title>draft</title></head>"
        "<body><main><p id='target'>Target copy</p><p id='other'>Other copy</p></main></body></html>",
        encoding="utf-8",
    )
    feedback = html_path.with_name("draft.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c1",
                "route": "/",
                "selector": "#target",
                "selected_text": "Target copy",
                "body": "first comment",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            },
            {
                "id": "c2",
                "route": "/",
                "selector": "#other",
                "selected_text": "Other copy",
                "body": "second comment",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:01:00Z",
                "updated_at": "2026-01-01T00:01:00Z",
                "replies": [],
            },
        ],
    )
    proc, port, _html, _fb = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector('.akaire-card[data-comment-id="c1"]')
                page.click('button[data-action="reply"][data-id="c1"]')
                textarea_selector = (
                    '.akaire-inline-form[data-inline-mode="reply"][data-id="c1"] .akaire-inline-input'
                )
                page.wait_for_selector(textarea_selector)
                page.fill(textarea_selector, "draft while polling")

                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "reply", str(feedback), "c2", "external reply"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                assert result.returncode == 0, result.stderr
                page.wait_for_function(
                    """() => Array.from(
                          document.querySelectorAll('.akaire-card[data-comment-id="c2"] .akaire-reply-body')
                        ).some(el => el.textContent.includes("external reply"))""",
                    timeout=10000,
                )
                state = page.evaluate(
                    """(sel) => {
                      const ta = document.querySelector(sel);
                      return {
                        exists: !!ta,
                        value: ta ? ta.value : "",
                        focused: ta ? document.activeElement === ta : false
                      };
                    }""",
                    textarea_selector,
                )
                assert state["exists"], "reply form disappeared after poll rerender"
                assert state["value"] == "draft while polling"
                assert state["focused"], "textarea lost focus after poll rerender"
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_45_proxy_forwards_put_body_and_head_to_upstream(tmp_path: Path, target_server: int):
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{target_server}")
    try:
        payload = b'{"name": "updated"}'
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "PUT",
            "/item/1",
            body=payload,
            headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"},
        )
        response = conn.getresponse()
        data = response.read()
        conn.close()
        assert response.status == 200
        assert json.loads(data) == {"received": len(payload)}

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("HEAD", "/", headers={"Host": f"127.0.0.1:{port}"})
        response = conn.getresponse()
        data = response.read()
        headers = {k.lower(): v for k, v in response.getheaders()}
        conn.close()
        expected_body = b"<!doctype html><html><body><h1>Proxy Target</h1></body></html>"
        assert response.status == 200
        assert data == b""
        assert headers["content-length"] == str(len(expected_body))
    finally:
        stop_proc(proc)


def test_46_put_is_rejected_outside_proxy_forwarding(tmp_path: Path, target_server: int):
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{target_server}")
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "PUT",
            REVIEW_PREFIX + "/api/comments/c1",
            body=b"{}",
            headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"},
        )
        response = conn.getresponse()
        response.read()
        conn.close()
        assert response.status == 405
    finally:
        stop_proc(proc)

    proc, port, _html, _feedback = start_review_server(tmp_path, "--no-auto-shutdown")
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("PUT", "/", body=b"x", headers={"Host": f"127.0.0.1:{port}"})
        response = conn.getresponse()
        response.read()
        conn.close()
        assert response.status == 405
    finally:
        stop_proc(proc)


@pytest.fixture()
def byte_count_server():
    class ByteCountHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or 0)
            received = 0
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                received += len(chunk)
                remaining -= len(chunk)
            body = str(received).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    port = free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), ByteCountHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        server.server_close()


def post_large_body_tolerating_early_close(
    port: int, path: str, headers: dict[str, str], body: bytes
) -> int:
    # The server may reject and close the connection (413) before the client
    # finishes writing an oversized body; a plain http.client send would raise
    # BrokenPipeError before we ever see the status line, so send/read manually.
    sock = socket.create_connection(("127.0.0.1", port), timeout=10)
    request_line = f"POST {path} HTTP/1.1\r\n"
    header_lines = "".join(f"{key}: {value}\r\n" for key, value in headers.items())
    sock.sendall((request_line + header_lines + "\r\n").encode())
    try:
        sock.sendall(body)
    except (BrokenPipeError, ConnectionResetError):
        pass
    sock.settimeout(5)
    response = b""
    try:
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            response += chunk
    except OSError:
        pass
    sock.close()
    first_line = response.split(b"\r\n", 1)[0]
    return int(first_line.split(b" ")[1])


def test_47_proxy_forwards_2mb_post_body_without_1mb_cap(tmp_path: Path, byte_count_server: int):
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{byte_count_server}")
    try:
        payload = b"x" * (2 * 1024 * 1024)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        conn.request(
            "POST",
            "/upload",
            body=payload,
            headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/octet-stream"},
        )
        response = conn.getresponse()
        data = response.read()
        conn.close()
        assert response.status == 200
        assert data == str(len(payload)).encode()

        oversized_json = json.dumps(
            {"selector": "#target", "body": "y" * (2 * 1024 * 1024), "selected_text": "Target"}
        ).encode()
        status = post_large_body_tolerating_early_close(
            port,
            REVIEW_PREFIX + "/api/comments",
            {
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{port}",
                "Content-Length": str(len(oversized_json)),
            },
            oversized_json,
        )
        assert status == 413
    finally:
        stop_proc(proc)


def test_48_proxy_leaves_other_origin_location_unchanged(tmp_path: Path, target_server: int):
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{target_server}")
    try:
        status, headers, _body = get(port, "/redirect-external")
        assert status == 302
        assert headers["location"] == "https://example.com/elsewhere"
    finally:
        stop_proc(proc)


def test_49_proxy_leaves_relative_location_unchanged(tmp_path: Path, target_server: int):
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{target_server}")
    try:
        status, headers, _body = get(port, "/redirect-relative")
        assert status == 302
        assert headers["location"] == "/next"
    finally:
        stop_proc(proc)


def test_50_proxy_strips_secure_and_domain_from_set_cookie(tmp_path: Path, target_server: int):
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{target_server}")
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/set-cookie", headers={"Host": f"127.0.0.1:{port}"})
        response = conn.getresponse()
        response.read()
        cookies = response.msg.get_all("Set-Cookie")
        conn.close()
        assert cookies is not None
        assert len(cookies) == 2
        session_cookie = next(c for c in cookies if c.startswith("session="))
        plain_cookie = next(c for c in cookies if c.startswith("plain="))
        assert "Secure" not in session_cookie
        assert "Domain" not in session_cookie
        assert "SameSite=Lax" in session_cookie
        assert "HttpOnly" in session_cookie
        assert "Path=/" in session_cookie
        assert plain_cookie == "plain=value; Path=/"
    finally:
        stop_proc(proc)


def test_51_proxy_websocket_wraps_tls_for_https_target_only(monkeypatch):
    namespace = load_script_globals()
    ProxyTarget = namespace["ProxyTarget"]
    SecureHandler = namespace["SecureHandler"]

    class FakeSocket:
        def __init__(self):
            self.sent: list[bytes] = []

        def sendall(self, data: bytes) -> None:
            self.sent.append(data)

        def recv(self, _n: int) -> bytes:
            return b""

        def shutdown(self, _how: int) -> None:
            return

        def close(self) -> None:
            return

        def settimeout(self, _value: float | None) -> None:
            return

    def make_target(scheme: str):
        target = ProxyTarget.__new__(ProxyTarget)
        target.scheme = scheme
        target.hostname = "upstream.example.test"
        target.pinned_ip = "127.0.0.1"
        target.port = 443 if scheme == "https" else 80
        target.host_header = "upstream.example.test"
        return target

    def make_handler(target):
        handler = SecureHandler.__new__(SecureHandler)
        handler.proxy_target = target
        handler.headers = {}
        handler.command = "GET"
        handler.path = "/ws"
        handler.connection = FakeSocket()
        return handler

    create_default_context_calls = []

    class FakeSSLContext:
        def __init__(self):
            self.wrap_calls: list[str] = []

        def wrap_socket(self, sock, server_hostname=None):
            self.wrap_calls.append(server_hostname)
            return sock

    fake_context = FakeSSLContext()

    def fake_create_default_context():
        create_default_context_calls.append(True)
        return fake_context

    monkeypatch.setattr(namespace["socket"], "create_connection", lambda *a, **k: FakeSocket())
    monkeypatch.setattr(namespace["ssl"], "create_default_context", fake_create_default_context)

    make_handler(make_target("https")).proxy_websocket()
    assert create_default_context_calls == [True]
    assert fake_context.wrap_calls == ["upstream.example.test"]

    create_default_context_calls.clear()
    fake_context.wrap_calls.clear()

    make_handler(make_target("http")).proxy_websocket()
    assert create_default_context_calls == []
    assert fake_context.wrap_calls == []


def _sse_chunk(data: bytes) -> bytes:
    return format(len(data), "x").encode() + b"\r\n" + data + b"\r\n"


@pytest.fixture()
def sse_upstream():
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def serve():
        try:
            conn, _addr = listener.accept()
        except OSError:
            return
        try:
            buf = b""
            while b"\r\n\r\n" not in buf:
                data = conn.recv(4096)
                if not data:
                    return
                buf += data
            conn.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\n"
                b"Connection: close\r\n\r\n"
            )
            for i in range(3):
                time.sleep(1.0)
                conn.sendall(_sse_chunk(f"data: {i}\n\n".encode()))
            conn.sendall(b"0\r\n\r\n")
        except OSError:
            pass
        finally:
            conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        listener.close()


def test_52_proxy_streams_sse_chunks_without_buffering(tmp_path: Path, sse_upstream: int):
    proc, port, _feedback = start_proxy(
        tmp_path, f"http://127.0.0.1:{sse_upstream}", ready_path=REVIEW_PREFIX + "/api/comments"
    )
    try:
        client = socket.create_connection(("127.0.0.1", port), timeout=10)
        client.sendall(
            f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode()
        )
        start = time.time()
        buf = b""
        while b"\r\n\r\n" not in buf:
            data = client.recv(4096)
            if not data:
                break
            buf += data
        header_end = buf.index(b"\r\n\r\n") + 4
        body_so_far = buf[header_end:]
        first_chunk_time = time.time() - start if body_so_far else None
        while True:
            data = client.recv(4096)
            if not data:
                break
            if first_chunk_time is None:
                first_chunk_time = time.time() - start
            body_so_far += data
        total_time = time.time() - start
        client.close()

        assert first_chunk_time is not None, "no body arrived at all"
        # Discriminate streamed-vs-buffered by the gap between first and last
        # chunk rather than an absolute deadline, so startup jitter on slow CI
        # runners cannot push the first chunk past a fixed threshold. A buffered
        # response delivers everything at once (gap ~0); the streamed upstream
        # emits chunks 1s apart, so the first arrives well before the last.
        assert first_chunk_time < total_time - 1.0, (
            f"first chunk did not arrive well before stream end (buffered?): "
            f"first={first_chunk_time:.2f}s total={total_time:.2f}s"
        )
        assert total_time >= 2.5, f"stream finished too fast, may be buffered: {total_time:.2f}s"
        assert b"data: 0" in body_so_far
        assert b"data: 1" in body_so_far
        assert b"data: 2" in body_so_far
    finally:
        stop_proc(proc)


@pytest.fixture()
def large_binary_server():
    block = b"akaire-stream-test-0123456789-"
    size = 5 * 1024 * 1024
    payload = (block * (size // len(block) + 1))[:size]

    class LargeBinaryHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    port = free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), LargeBinaryHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port, payload
    finally:
        server.shutdown()
        server.server_close()


def test_53_proxy_streams_large_binary_response_completely(tmp_path: Path, large_binary_server):
    target_port, payload = large_binary_server
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{target_port}")
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        conn.request("GET", "/blob", headers={"Host": f"127.0.0.1:{port}"})
        response = conn.getresponse()
        data = response.read()
        conn.close()
        assert response.status == 200
        assert len(data) == len(payload)
        assert data == payload
    finally:
        stop_proc(proc)


def test_54_serve_denies_dotfiles_and_secret_extensions(tmp_path: Path):
    (tmp_path / ".env").write_text("SECRET_TOKEN=abc123\n", encoding="utf-8")
    (tmp_path / "secret.pem").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    (tmp_path / "style.css").write_text("body { color: #111; }\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    proc, port, _html, _feedback = start_review_server(tmp_path, "--no-auto-shutdown")
    try:
        for path in ["/.env", "/secret.pem", "/.git/config"]:
            status, _headers, body = get(port, path)
            assert status == 404, f"{path} -> {status}"
            assert b"SECRET_TOKEN" not in body
            assert b"PRIVATE KEY" not in body

        status, headers, body = get(port, "/style.css")
        assert status == 200
        assert "text/css" in headers["content-type"]
        assert b"color: #111" in body
    finally:
        stop_proc(proc)


def test_55_csp_default_src_fallback_adds_nonced_script_and_style():
    namespace = load_script_globals()
    patch_csp_value = namespace["patch_csp_value"]

    patched, ok = patch_csp_value("default-src 'self'", "TESTNONCE")
    assert ok is True
    assert "script-src 'self' 'nonce-TESTNONCE'" in patched
    assert "style-src 'self' 'nonce-TESTNONCE'" in patched
    assert patched.startswith("default-src 'self'")

    patched, ok = patch_csp_value("default-src 'none'", "TESTNONCE")
    assert ok is True
    assert "script-src 'nonce-TESTNONCE'" in patched
    assert "style-src 'nonce-TESTNONCE'" in patched
    assert patched.count("'none'") == 1

    patched, ok = patch_csp_value("img-src 'self'", "TESTNONCE")
    assert ok is True
    assert patched == "img-src 'self'"

    permissive = "default-src 'self' 'unsafe-inline'"
    patched, ok = patch_csp_value(permissive, "TESTNONCE")
    assert ok is True
    assert patched == permissive


def test_56_auto_shutdown_state_uses_monotonic_clock():
    namespace = load_script_globals()
    state = namespace["AutoShutdownState"](enabled=True)
    state.touch("tab1")
    for value in [state.started, state.tabs["tab1"]]:
        assert abs(value - time.monotonic()) < 60, "timestamps must come from time.monotonic()"
        assert abs(value - time.time()) > 1e6, "timestamps must not come from the wall clock"


def test_57_auto_shutdown_when_no_session_ever_starts(tmp_path: Path):
    env_extra = {
        "AKAIRE_IDLE_TIMEOUT_SECONDS": "2",
        "AKAIRE_HEARTBEAT_SWEEP_SECONDS": "0.5",
    }
    proc, _port, _html, _feedback = start_review_server(tmp_path, env_extra=env_extra)
    proc.wait(timeout=15)
    assert proc.returncode == 0
    assert "no browser session started" in read_stderr(proc)

    keep = tmp_path / "keep"
    keep.mkdir()
    proc, _port, _html, _feedback = start_review_server(keep, "--no-auto-shutdown", env_extra=env_extra)
    try:
        time.sleep(4)
        assert proc.poll() is None
    finally:
        stop_proc(proc)


def test_58_mcp_ping_and_read_respond_while_watch_is_pending(tmp_path: Path):
    feedback = tmp_path / "watch_parallel.feedback.json"
    write_feedback(feedback, [])
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "mcp", str(feedback)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        mcp_request(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert proc.stdin is not None and proc.stdout is not None
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "watch_comments", "arguments": {"timeout_seconds": 5}},
            },
            {"jsonrpc": "2.0", "id": 11, "method": "ping", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {"name": "read_comments", "arguments": {"status": "all"}},
            },
        ]
        started = time.time()
        for request in requests:
            proc.stdin.write(json.dumps(request) + "\n")
        proc.stdin.flush()

        first = json.loads(proc.stdout.readline())
        second = json.loads(proc.stdout.readline())
        elapsed_others = time.time() - started
        assert {first["id"], second["id"]} == {11, 12}, "ping/read must not wait for the watch"
        assert elapsed_others < 3.0, f"responses blocked behind watch: {elapsed_others:.2f}s"

        third = json.loads(proc.stdout.readline())
        elapsed_watch = time.time() - started
        assert third["id"] == 10
        payload = json.loads(third["result"]["content"][0]["text"])
        assert payload["timeout"] is True
        assert elapsed_watch >= 4.0, f"watch returned too early: {elapsed_watch:.2f}s"
    finally:
        stop_proc(proc)


@pytest.fixture()
def shift_jis_server():
    html = (
        "<!doctype html><html><head>"
        '<meta charset="shift_jis">'
        '<meta http-equiv="Content-Type" content="text/html; charset=shift_jis">'
        "<title>日本語</title></head>"
        "<body><h1>日本語のページ</h1></body></html>"
    )
    body = html.encode("shift_jis")

    class ShiftJisHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=shift_jis")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    port = free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), ShiftJisHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        server.server_close()


def test_59_proxy_rewrites_charset_for_non_utf8_injected_html(tmp_path: Path, shift_jis_server: int):
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{shift_jis_server}")
    try:
        status, headers, body = get(port)
        assert status == 200
        assert "charset=utf-8" in headers["content-type"].lower()
        assert "shift_jis" not in headers["content-type"].lower()
        text = body.decode("utf-8")
        assert "日本語のページ" in text
        assert "akaire-script" in text
        assert 'charset="utf-8"' in text
        assert "shift_jis" not in text
    finally:
        stop_proc(proc)


@pytest.fixture()
def forced_gzip_server():
    html = b"<!doctype html><html><body><h1>Compressed Page</h1></body></html>"
    body = gzip.compress(html)

    class ForcedGzipHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    port = free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), ForcedGzipHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port, html
    finally:
        server.shutdown()
        server.server_close()


def test_60_proxy_warns_once_when_upstream_forces_gzip_html(tmp_path: Path, forced_gzip_server):
    target_port, original_html = forced_gzip_server
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{target_port}")
    try:
        for _ in range(2):
            status, headers, body = get(port)
            assert status == 200
            assert headers.get("content-encoding") == "gzip"
            assert gzip.decompress(body) == original_html
            assert b"akaire-script" not in gzip.decompress(body)
    finally:
        stop_proc(proc)
    stderr = read_stderr(proc)
    assert stderr.count("cannot be injected into compressed responses") == 1


def test_61_route_match_ignores_hash_and_query_order(tmp_path: Path):
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "route_norm.html"
    html_path.write_text(
        """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Route normalization fixture</title>
</head>
<body>
  <main>
    <p id="target" style="display:block;width:220px;padding:20px;border:1px solid #999;">Target copy</p>
  </main>
</body>
</html>
""",
        encoding="utf-8",
    )
    feedback = html_path.with_name("route_norm.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c_query",
                "route": "/page?b=2&a=1",
                "selector": "#target",
                "selected_text": "Target copy",
                "body": "query order comment",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 700})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector("#akaire-panel")
                page.wait_for_function(
                    """() => document.querySelectorAll(".akaire-element-badge").length === 0"""
                )
                page.evaluate(
                    """() => {
                      history.pushState({}, "", "/page?a=1&b=2#anchor");
                      window.dispatchEvent(new PopStateEvent("popstate"));
                    }"""
                )
                page.wait_for_function(
                    """() => document.querySelectorAll(".akaire-element-badge").length === 1"""
                )
                page.evaluate(
                    """() => {
                      history.pushState({}, "", "/other");
                      window.dispatchEvent(new PopStateEvent("popstate"));
                    }"""
                )
                page.wait_for_function(
                    """() => document.querySelectorAll(".akaire-element-badge").length === 0"""
                )
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_62_multiple_badges_on_same_element_do_not_stack_at_same_x(tmp_path: Path):
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "badge_stack.html"
    html_path.write_text(
        """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Badge stack fixture</title>
</head>
<body>
  <main>
    <p id="target" style="display:block;width:260px;margin:80px;padding:24px;border:1px solid #999;">Target copy</p>
  </main>
</body>
</html>
""",
        encoding="utf-8",
    )
    feedback = html_path.with_name("badge_stack.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c_first",
                "route": "/",
                "selector": "#target",
                "selected_text": "Target copy",
                "body": "first comment",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            },
            {
                "id": "c_second",
                "route": "/",
                "selector": "html-review-text:p:1b9gqfp",
                "selected_text": "Target copy",
                "body": "second comment",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:01:00Z",
                "updated_at": "2026-01-01T00:01:00Z",
                "replies": [],
            },
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 700})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector("#akaire-panel")
                page.wait_for_function(
                    """() => document.querySelectorAll(".akaire-element-badge").length === 2"""
                )
                lefts = page.evaluate(
                    """() => Array.from(document.querySelectorAll(".akaire-element-badge"))
                      .map((badge) => badge.getBoundingClientRect().left)
                      .sort((a, b) => a - b)"""
                )
                assert len(lefts) == 2
                assert lefts[1] - lefts[0] >= 20, f"badges still stacked: {lefts}"
                tops = page.evaluate(
                    """() => Array.from(document.querySelectorAll(".akaire-element-badge"))
                      .map((badge) => badge.getBoundingClientRect().top)"""
                )
                assert abs(tops[0] - tops[1]) < 1, f"badges should stay on one row: {tops}"
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_63_list_command_survives_non_dict_comment_entries(tmp_path: Path):
    feedback = tmp_path / "broken.feedback.json"
    write_feedback(
        feedback,
        [
            "garbage",
            None,
            {
                "id": "c_ok",
                "route": "/",
                "selector": "#target",
                "selected_text": "Target",
                "body": "valid comment",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            },
        ],
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "list", str(feedback)],
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr
    data = json.loads(result.stdout)
    assert [comment["id"] for comment in data["comments"]] == ["c_ok"]


def test_64_serve_without_port_falls_back_to_free_port_when_default_is_busy(tmp_path: Path):
    html_path = tmp_path / "sample.html"
    html_path.write_text("<!doctype html><html><body><p id='target'>Target</p></body></html>", encoding="utf-8")
    occupied_port = free_port()
    occupying = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    occupying.bind(("127.0.0.1", occupied_port))
    occupying.listen(1)
    env = os.environ.copy()
    env["AKAIRE_NO_BROWSER"] = "1"
    env["AKAIRE_SHUTDOWN_GRACE_SECONDS"] = "1"
    env["AKAIRE_DEFAULT_PORT"] = str(occupied_port)
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "serve", str(html_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc.stdout is not None
        fallback_notice = None
        started_url = None
        deadline = time.time() + 10.0
        while time.time() < deadline and started_url is None:
            line = proc.stdout.readline()
            if not line:
                assert proc.poll() is not None, "process exited without producing startup output"
                break
            if f"port {occupied_port} は使用中のため" in line:
                fallback_notice = line
            if "サーバー起動: http://localhost:" in line:
                started_url = line
        assert started_url is not None, "did not observe a startup line before timeout"
        assert fallback_notice is not None, "did not observe the fallback-port notice line"
        resolved_port = int(started_url.rsplit(":", 1)[1].rstrip("/\n"))
        assert resolved_port != occupied_port
        assert occupied_port < resolved_port <= occupied_port + 50
        wait_http(resolved_port)
    finally:
        stop_proc(proc)
        occupying.close()


def test_65_serve_with_explicit_port_still_fails_fast_when_busy(tmp_path: Path):
    html_path = tmp_path / "sample.html"
    html_path.write_text("<!doctype html><html><body><p id='target'>Target</p></body></html>", encoding="utf-8")
    occupied_port = free_port()
    occupying = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    occupying.bind(("127.0.0.1", occupied_port))
    occupying.listen(1)
    env = os.environ.copy()
    env["AKAIRE_NO_BROWSER"] = "1"
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "serve", str(html_path), "--port", str(occupied_port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        returncode = proc.wait(timeout=10)
        assert returncode == 1
        stderr = read_stderr(proc)
        assert f"error: port {occupied_port} is unavailable" in stderr
    finally:
        stop_proc(proc)
        occupying.close()


def test_66_post_negative_content_length_does_not_hang(tmp_path: Path):
    # Regression: read_raw_body() must reject a negative Content-Length the
    # same way proxy_request() does, instead of calling rfile.read(-1), which
    # blocks reading toward EOF and lets an unauthenticated POST hang a
    # handler thread indefinitely.
    proc, port, _html_path, _feedback = start_review_server(tmp_path)
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            request = f"POST /not-a-review-path HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Length: -1\r\n\r\n"
            sock.sendall(request.encode())
            sock.settimeout(3)
            response = b""
            try:
                while b"\r\n\r\n" not in response:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    response += chunk
            except OSError:
                pass
        finally:
            sock.close()
        assert response, "no response within 3s: a negative Content-Length likely hung the reader"
        status_line = response.split(b"\r\n", 1)[0]
        assert status_line.split(b" ")[1] == b"400"
    finally:
        stop_proc(proc)


def test_67_mcp_watch_comments_toctou_does_not_lose_write_before_mtime_capture(tmp_path: Path):
    # Regression: watch_comments() used to snapshot comments via all_comments()
    # BEFORE capturing last_mtime. A write landing in that window updates the
    # file's mtime but is absent from the snapshot, so the poll loop's
    # `current_mtime == last_mtime` check never fires and the write is lost
    # until a later, unrelated write happens to nudge the mtime again.
    feedback = tmp_path / "toctou.feedback.json"
    write_feedback(feedback, [])
    namespace = load_script_globals()
    mcp_server_cls = namespace["McpServer"]
    server = mcp_server_cls(feedback)

    new_comment = {
        "id": "c_toctou",
        "route": "/",
        "selector": "#target",
        "selected_text": "Target",
        "body": "Written during the read/mtime-capture window",
        "status": "open",
        "author": "user",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "replies": [],
    }

    original_all_comments = server.store.all_comments
    call_count = {"n": 0}

    def racy_all_comments():
        call_count["n"] += 1
        if call_count["n"] == 1:
            pre_write_result = original_all_comments()
            write_feedback(feedback, [new_comment])
            return pre_write_result
        return original_all_comments()

    server.store.all_comments = racy_all_comments

    result = server.watch_comments(timeout_seconds=3)

    assert result.get("count") == 1, result
    assert result["events"][0]["comment"]["id"] == "c_toctou"


@pytest.fixture()
def csp_multi_server():
    body = b"<!doctype html><html><body><h1>Multi CSP</h1></body></html>"

    class CspMultiHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Security-Policy", "script-src 'self'")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    port = free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), CspMultiHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        server.server_close()


def test_68_proxy_preserves_both_directives_when_upstream_sends_multiple_csp(
    tmp_path: Path, csp_multi_server: int
):
    # Regression: proxy_request() used to collapse every upstream
    # Content-Security-Policy header into a single dict entry (last one wins)
    # before patching, then stamp that one patched value back onto ALL of the
    # CSP header lines. Browsers enforce each CSP header independently, so a
    # directive that lived only on a different header (e.g. frame-ancestors)
    # was silently dropped from the page's actual protection.
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{csp_multi_server}")
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
        response = conn.getresponse()
        response.read()
        csp_values = response.msg.get_all("Content-Security-Policy")
        conn.close()
        assert csp_values is not None
        assert len(csp_values) == 2
        script_csp = next(v for v in csp_values if v.startswith("script-src"))
        frame_csp = next(v for v in csp_values if v.startswith("frame-ancestors"))
        assert "frame-ancestors 'none'" in frame_csp
        assert "'nonce-" in script_csp
    finally:
        stop_proc(proc)


def test_69_patch_response_csp_patches_each_multiple_csp_header_independently():
    namespace = load_script_globals()
    patch_response_csp = namespace["patch_response_csp"]

    response_headers = [
        ("Content-Type", "text/html; charset=utf-8"),
        ("Content-Security-Policy", "script-src 'self'"),
        ("Content-Security-Policy", "frame-ancestors 'none'"),
    ]
    patched_headers, csp_warning = patch_response_csp(response_headers, "TESTNONCE")

    assert patched_headers[0] == ("Content-Type", "text/html; charset=utf-8")
    csp_values = [v for k, v in patched_headers if k.lower() == "content-security-policy"]
    assert len(csp_values) == 2
    script_csp = next(v for v in csp_values if v.startswith("script-src"))
    frame_csp = next(v for v in csp_values if v.startswith("frame-ancestors"))
    assert "'nonce-TESTNONCE'" in script_csp
    assert frame_csp == "frame-ancestors 'none'"
    assert csp_warning is False


def test_70_patch_response_csp_warns_if_any_header_is_unpatchable():
    namespace = load_script_globals()
    patch_response_csp = namespace["patch_response_csp"]

    response_headers = [
        ("Content-Security-Policy", "script-src 'self'"),
        ("Content-Security-Policy", "script-src 'none'"),
    ]
    _patched_headers, csp_warning = patch_response_csp(response_headers, "TESTNONCE")
    assert csp_warning is True


def test_74_proxy_connection_refused_renders_html_error_page_for_document_navigation(tmp_path: Path):
    closed_port = free_port()
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{closed_port}")
    try:
        status, headers, body = get(port, "/", extra_headers={"Sec-Fetch-Dest": "document"})
        assert status == 502
        assert "text/html" in headers["content-type"]
        text = body.decode("utf-8")
        assert "接続できません" in text
        assert "失われていません" in text
        assert "<script>" in text
        assert "setInterval" in text

        # No Sec-Fetch-Dest (old browser/client) falls back to the Accept header.
        status2, headers2, body2 = get(port, "/", extra_headers={"Accept": "text/html,*/*"})
        assert status2 == 502
        assert "text/html" in headers2["content-type"]
        assert "接続できません" in body2.decode("utf-8")
    finally:
        stop_proc(proc)


def test_75_proxy_connection_refused_returns_json_for_machine_clients(tmp_path: Path):
    closed_port = free_port()
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{closed_port}")
    try:
        status, headers, body = get(port, "/", extra_headers={"Accept": "application/json"})
        assert status == 502
        assert "application/json" in headers["content-type"]
        payload = json.loads(body)
        assert payload["error"].startswith("proxy error:")

        # curl's default Accept: */* with no Sec-Fetch-Dest is also treated as machine.
        status2, headers2, body2 = get(port, "/", extra_headers={"Accept": "*/*"})
        assert status2 == 502
        assert "application/json" in headers2["content-type"]

        # An explicit non-document Sec-Fetch-Dest (e.g. background fetch()) stays JSON too.
        status3, headers3, body3 = get(port, "/", extra_headers={"Sec-Fetch-Dest": "empty"})
        assert status3 == 502
        assert "application/json" in headers3["content-type"]
    finally:
        stop_proc(proc)


def test_76_proxy_connection_refused_post_stays_json_even_with_document_fetch_dest(tmp_path: Path):
    closed_port = free_port()
    proc, port, _feedback = start_proxy(tmp_path, f"http://127.0.0.1:{closed_port}")
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "POST",
            "/",
            body=b"{}",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "application/json",
                "Sec-Fetch-Dest": "document",
            },
        )
        response = conn.getresponse()
        data = response.read()
        headers = {k.lower(): v for k, v in response.getheaders()}
        conn.close()
        assert response.status == 502
        assert "application/json" in headers["content-type"]
        payload = json.loads(data)
        assert payload["error"].startswith("proxy error:")
    finally:
        stop_proc(proc)


def test_77_cli_reply_default_author_is_agent(tmp_path: Path):
    feedback = tmp_path / "reply.feedback.json"
    write_feedback(
        feedback,
        [
            {
                "id": "c1",
                "route": "/",
                "selector": "#target",
                "selected_text": "Target",
                "body": "please fix",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "reply", str(feedback), "c1", "fixed"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["replies"][-1]["author"] == "agent"


def test_78_cli_reply_custom_author_is_stored_verbatim(tmp_path: Path):
    feedback = tmp_path / "reply2.feedback.json"
    write_feedback(
        feedback,
        [
            {
                "id": "c1",
                "route": "/",
                "selector": "#target",
                "selected_text": "Target",
                "body": "please fix",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "reply", str(feedback), "c1", "fixed", "--author", "codex"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["replies"][-1]["author"] == "codex"


def test_79_invalid_author_pattern_falls_back_to_agent(tmp_path: Path):
    proc, port, _html, _feedback = start_review_server(tmp_path, "--no-auto-shutdown")
    try:
        base_payload = {
            "route": "/",
            "selector": "#target",
            "selected_text": "Target copy",
            "body": "note",
        }

        status, data = post_json(port, REVIEW_PREFIX + "/api/comments", {**base_payload, "author": "あいうえお"})
        assert status == 201
        assert json.loads(data)["author"] == "agent"

        status, data = post_json(port, REVIEW_PREFIX + "/api/comments", {**base_payload, "author": "a" * 33})
        assert status == 201
        assert json.loads(data)["author"] == "agent"

        status, data = post_json(port, REVIEW_PREFIX + "/api/comments", {**base_payload, "author": "-codex"})
        assert status == 201
        assert json.loads(data)["author"] == "agent"

        status, data = post_json(port, REVIEW_PREFIX + "/api/comments", {**base_payload, "author": "codex"})
        assert status == 201
        assert json.loads(data)["author"] == "codex"

        status, data = post_json(port, REVIEW_PREFIX + "/api/comments", {**base_payload, "author": "user"})
        assert status == 201
        assert json.loads(data)["author"] == "user"
    finally:
        stop_proc(proc)


def test_80_mcp_reply_comment_with_explicit_author(tmp_path: Path):
    feedback = tmp_path / "mcp_author.feedback.json"
    write_feedback(
        feedback,
        [
            {
                "id": "c_one",
                "route": "/",
                "selector": "#target",
                "selected_text": "Target",
                "body": "Need fix",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "mcp", str(feedback)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        mcp_request(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        reply = mcp_request(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "reply_comment",
                    "arguments": {"comment_id": "c_one", "body": "fixed via codex", "author": "codex"},
                },
            },
        )
        payload = mcp_tool_payload(reply)
        assert payload["replies"][-1]["author"] == "codex"
    finally:
        stop_proc(proc)


def test_81_mcp_tool_descriptions_teach_reply_before_resolve_discipline(tmp_path: Path):
    feedback = tmp_path / "empty.feedback.json"
    write_feedback(feedback, [])
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "mcp", str(feedback)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        mcp_request(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        listed = mcp_request(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        by_name = {tool["name"]: tool["description"] for tool in listed["result"]["tools"]}
        assert "resolve_comment" in by_name["reply_comment"]
        assert "reply_comment" in by_name["resolve_comment"]
        assert "without" in by_name["resolve_comment"].lower()
    finally:
        stop_proc(proc)


def test_82_cli_help_teaches_reply_before_resolve_discipline():
    top = subprocess.run([sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True)
    reply_help = subprocess.run([sys.executable, str(SCRIPT), "reply", "--help"], capture_output=True, text=True)
    resolve_help = subprocess.run([sys.executable, str(SCRIPT), "resolve", "--help"], capture_output=True, text=True)
    for result in (top, reply_help, resolve_help):
        assert result.returncode == 0
        assert "akaire resolve" in result.stdout
        assert "Never resolve without a prior reply" in result.stdout


def test_83_ready_line_is_emitted_promptly_for_piped_stdout_serve(tmp_path: Path):
    # C1 (usability spec, most critical): piped/redirected stdout defaults to
    # block buffering, so without explicit line buffering the startup banner
    # and machine-readable ready line can sit unflushed for as long as the
    # server runs. Deliberately do NOT set PYTHONUNBUFFERED here (unlike
    # start_review_server()) so this exercises akaire's own buffering fix
    # rather than the test harness working around it.
    html_path = tmp_path / "ready.html"
    html_path.write_text("<!doctype html><html><body><p id='target'>T</p></body></html>", encoding="utf-8")
    port = free_port()
    env = os.environ.copy()
    env["AKAIRE_NO_BROWSER"] = "1"
    env["AKAIRE_SHUTDOWN_GRACE_SECONDS"] = "1"
    env.pop("PYTHONUNBUFFERED", None)
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "serve", str(html_path), "--port", str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        lines = collect_stdout_lines(proc, deadline_seconds=6.0)
        banner_lines = [line for line in lines if "サーバー起動: http://localhost:" in line]
        ready_lines = [line for line in lines if line.strip().startswith('{"akaire"')]
        assert banner_lines, f"startup banner not observed within timeout; lines so far: {lines!r}"
        assert ready_lines, f"machine-readable ready line not observed within timeout; lines so far: {lines!r}"
        payload = json.loads(ready_lines[0])
        assert payload["akaire"] == "ready"
        assert payload["mode"] == "serve"
        assert payload["url"] == f"http://localhost:{port}/"
        assert payload["port"] == port
        assert payload["feedback_json"].endswith("ready.feedback.json")
        assert Path(payload["feedback_json"]).is_absolute()
    finally:
        stop_proc(proc)


def test_84_ready_line_is_emitted_promptly_for_piped_stdout_proxy(tmp_path: Path, target_server: int):
    port = free_port()
    feedback = tmp_path / "proxy_ready.feedback.json"
    target_url = f"http://127.0.0.1:{target_server}"
    env = os.environ.copy()
    env["AKAIRE_NO_BROWSER"] = "1"
    env["AKAIRE_SHUTDOWN_GRACE_SECONDS"] = "1"
    env.pop("PYTHONUNBUFFERED", None)
    proc = subprocess.Popen(
        [
            sys.executable,
            str(SCRIPT),
            "proxy",
            target_url,
            "--port",
            str(port),
            "--feedback-json",
            str(feedback),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        lines = collect_stdout_lines(proc, deadline_seconds=6.0)
        banner_lines = [line for line in lines if "プロキシ起動:" in line]
        ready_lines = [line for line in lines if line.strip().startswith('{"akaire"')]
        assert banner_lines, f"proxy startup banner not observed within timeout; lines so far: {lines!r}"
        assert ready_lines, f"proxy ready line not observed within timeout; lines so far: {lines!r}"
        payload = json.loads(ready_lines[0])
        assert payload["akaire"] == "ready"
        assert payload["mode"] == "proxy"
        assert payload["target"] == target_url
        assert payload["port"] == port
        assert payload["url"].startswith(f"http://localhost:{port}")
        assert Path(payload["feedback_json"]).is_absolute()
    finally:
        stop_proc(proc)


def test_85_ready_line_reports_actual_port_after_fallback(tmp_path: Path):
    html_path = tmp_path / "fallback_ready.html"
    html_path.write_text("<!doctype html><html><body><p id='target'>T</p></body></html>", encoding="utf-8")
    occupied_port = free_port()
    occupying = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    occupying.bind(("127.0.0.1", occupied_port))
    occupying.listen(1)
    env = os.environ.copy()
    env["AKAIRE_NO_BROWSER"] = "1"
    env["AKAIRE_SHUTDOWN_GRACE_SECONDS"] = "1"
    env["AKAIRE_DEFAULT_PORT"] = str(occupied_port)
    env.pop("PYTHONUNBUFFERED", None)
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "serve", str(html_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        lines = collect_stdout_lines(proc, deadline_seconds=8.0)
        ready_lines = [line for line in lines if line.strip().startswith('{"akaire"')]
        assert ready_lines, f"ready line not observed within timeout; lines so far: {lines!r}"
        payload = json.loads(ready_lines[0])
        assert payload["port"] != occupied_port
        assert occupied_port < payload["port"] <= occupied_port + 50
        assert payload["url"] == f"http://localhost:{payload['port']}/"
        wait_http(payload["port"])
    finally:
        stop_proc(proc)
        occupying.close()


def test_86_badge_follows_target_mid_transition_via_raf_loop(tmp_path: Path):
    # C3 (usability spec, owner dogfooding feedback "time lag"): badges only
    # used to re-render on transitionend/animationend, so during a CSS
    # transition the badge stayed pinned to the element's start position and
    # visibly snapped at the end. Sample mid-transition (not just before/after)
    # to prove the badge is actually tracking every frame, not just the
    # endpoints. The 1200ms transition and generous 40px tolerance keep this
    # robust to CI scheduling jitter.
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "mid_transition.html"
    html_path.write_text(
        """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Mid transition fixture</title>
  <style>
    body { font-family: sans-serif; margin: 0; min-height: 640px; padding: 56px; }
    #mover { position: relative; left: 0px; width: 160px; padding: 10px; border: 1px solid #777; transition: left 1200ms linear; }
    #mover.moved { left: 420px; }
  </style>
</head>
<body>
  <main><div id="mover">Moving target</div></main>
  <script>
    window.startMove = function () { document.getElementById("mover").classList.add("moved"); };
  </script>
</body>
</html>
""",
        encoding="utf-8",
    )
    feedback = html_path.with_name("mid_transition.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c_mover",
                "route": "/",
                "selector": "#mover",
                "selected_text": "Moving target",
                "body": "Track badge during transition",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 620})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector(".akaire-element-badge")
                initial_left = page.evaluate("() => document.querySelector('#mover').getBoundingClientRect().left")
                page.evaluate("window.startMove()")
                page.wait_for_timeout(500)
                mid = page.evaluate(
                    """() => {
                      const badge = document.querySelector('.akaire-element-badge').getBoundingClientRect();
                      const target = document.querySelector('#mover').getBoundingClientRect();
                      return { badgeLeft: badge.left, targetLeft: target.left };
                    }"""
                )
                assert mid["targetLeft"] > initial_left + 40, "transition did not progress as expected by the sample point"
                assert mid["targetLeft"] < initial_left + 420, "sample was taken after the transition already finished"
                assert abs(mid["badgeLeft"] - mid["targetLeft"]) <= 40, (
                    f"badge did not follow target mid-transition: {mid}"
                )
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_87_startup_banner_includes_auto_shutdown_next_action_and_stop_hints(tmp_path: Path):
    html_path = tmp_path / "banner.html"
    html_path.write_text("<!doctype html><html><body><p id='target'>T</p></body></html>", encoding="utf-8")
    port = free_port()
    env = os.environ.copy()
    env["AKAIRE_NO_BROWSER"] = "1"
    env["AKAIRE_SHUTDOWN_GRACE_SECONDS"] = "1"
    env.pop("PYTHONUNBUFFERED", None)
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "serve", str(html_path), "--port", str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        lines = collect_stdout_lines(proc, deadline_seconds=6.0)
        banner_text = "".join(lines)
        assert "自動終了" in banner_text
        assert "--no-auto-shutdown" in banner_text
        assert "コメント追加" in banner_text
        assert "Ctrl+C" in banner_text
    finally:
        stop_proc(proc)


def test_88_no_auto_shutdown_flag_suppresses_auto_shutdown_banner_line(tmp_path: Path):
    html_path = tmp_path / "banner_no_shutdown.html"
    html_path.write_text("<!doctype html><html><body><p id='target'>T</p></body></html>", encoding="utf-8")
    port = free_port()
    env = os.environ.copy()
    env["AKAIRE_NO_BROWSER"] = "1"
    env.pop("PYTHONUNBUFFERED", None)
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "serve", str(html_path), "--port", str(port), "--no-auto-shutdown"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        lines = collect_stdout_lines(proc, deadline_seconds=6.0)
        banner_text = "".join(lines)
        assert "自動終了" not in banner_text
        assert "コメント追加" in banner_text
        assert "Ctrl+C" in banner_text
    finally:
        stop_proc(proc)


def test_89_should_auto_open_browser_respects_flag_and_env(monkeypatch: pytest.MonkeyPatch):
    namespace = load_script_globals()
    should_auto_open_browser = namespace["should_auto_open_browser"]
    monkeypatch.delenv("AKAIRE_NO_BROWSER", raising=False)
    monkeypatch.delenv("HTML_REVIEW_NO_BROWSER", raising=False)
    assert should_auto_open_browser(False) is True
    assert should_auto_open_browser(True) is False
    monkeypatch.setenv("AKAIRE_NO_BROWSER", "1")
    assert should_auto_open_browser(False) is False
    assert should_auto_open_browser(True) is False
    monkeypatch.delenv("AKAIRE_NO_BROWSER", raising=False)
    monkeypatch.setenv("HTML_REVIEW_NO_BROWSER", "1")
    # HTML_REVIEW_* is no longer honored; only AKAIRE_NO_BROWSER controls this.
    assert should_auto_open_browser(False) is True


def test_90_argparse_help_covers_positionals_and_usage_examples():
    def help_text(*args: str) -> str:
        result = subprocess.run([sys.executable, str(SCRIPT), *args, "--help"], capture_output=True, text=True)
        assert result.returncode == 0
        return result.stdout

    serve_help = help_text("serve")
    assert "--no-browser" in serve_help
    assert "example: akaire serve" in serve_help

    proxy_help = help_text("proxy")
    assert "--no-browser" in proxy_help
    assert "example: akaire proxy" in proxy_help

    reply_help = help_text("reply")
    assert "akaire list" in reply_help
    assert "c_" in reply_help

    resolve_help = help_text("resolve")
    assert "akaire list" in resolve_help

    reopen_help = help_text("reopen")
    assert "akaire list" in reopen_help

    list_help = help_text("list")
    assert "filter comments by status" in list_help

    export_help = help_text("export")
    assert "filter comments by status" in export_help

    mcp_help = help_text("mcp")
    assert "MCP stdio" in mcp_help


def test_91_python_version_guard_exits_below_minimum_supported(monkeypatch: pytest.MonkeyPatch):
    namespace = load_script_globals()
    check_python_version_support = namespace["check_python_version_support"]
    with pytest.raises(SystemExit) as excinfo:
        check_python_version_support((3, 6, 9))
    assert "3.7" in str(excinfo.value)


def test_91b_python_version_guard_warns_between_min_and_tested(monkeypatch: pytest.MonkeyPatch):
    namespace = load_script_globals()
    check_python_version_support = namespace["check_python_version_support"]
    assert check_python_version_support((3, 7, 5)) is not None
    assert check_python_version_support((3, 8, 10)) is not None
    assert check_python_version_support((3, 9, 0)) is None
    assert check_python_version_support((3, 11, 0)) is None


def test_92_cli_error_for_missing_comment_has_no_repr_quoting(tmp_path: Path):
    feedback = tmp_path / "missing.feedback.json"
    write_feedback(feedback, [])
    reply_result = subprocess.run(
        [sys.executable, str(SCRIPT), "reply", str(feedback), "c_missing", "fixed"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert reply_result.returncode == 1
    assert reply_result.stderr.strip() == "error: comment not found: c_missing"
    assert "'" not in reply_result.stderr

    resolve_result = subprocess.run(
        [sys.executable, str(SCRIPT), "resolve", str(feedback), "c_missing"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert resolve_result.returncode == 1
    assert resolve_result.stderr.strip() == "error: comment not found: c_missing"
    assert "'" not in resolve_result.stderr


def test_93_http_api_error_for_missing_comment_has_no_repr_quoting(tmp_path: Path):
    proc, port, _html, _feedback = start_review_server(tmp_path, "--no-auto-shutdown")
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "DELETE",
            REVIEW_PREFIX + "/api/comments/c_missing",
            headers={"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}"},
        )
        response = conn.getresponse()
        data = response.read()
        conn.close()
        assert response.status == 404
        payload = json.loads(data)
        assert payload["error"] == "comment not found: c_missing"
        assert "'" not in payload["error"]
    finally:
        stop_proc(proc)


def test_94_export_headings_are_japanese_for_human_facing_output(tmp_path: Path):
    feedback = tmp_path / "export_lang.feedback.json"
    write_feedback(
        feedback,
        [
            {
                "id": "c1",
                "route": "/",
                "selector": "#target",
                "selected_text": "T",
                "body": "note",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "export", str(feedback)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "# フィードバック:" in result.stdout
    assert "- 元ファイル:" in result.stdout
    assert "- 更新:" in result.stdout
    assert "- 未解決:" in result.stdout
    assert "- ルート:" in result.stdout


def test_95_onboarding_guide_floating_button_title_and_japanese_tab_labels(tmp_path: Path):
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "onboarding.html"
    html_path.write_text(
        "<!doctype html><html><body><main><p id='target'>Target</p></main></body></html>",
        encoding="utf-8",
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 620})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector(".akaire-empty")
                empty_text = page.locator(".akaire-empty").inner_text()
                assert "コメント追加" in empty_text

                floating_title = page.locator("#akaire-floating-button").get_attribute("title")
                assert floating_title

                sidebar_title = page.locator("#akaire-sidebar-toggle").get_attribute("title")
                assert sidebar_title and "]" in sidebar_title

                tab_texts = page.locator(".akaire-tab").all_inner_texts()
                assert tab_texts == ["未解決", "解決済み", "すべて"]
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_96_normalize_feedback_sanitizes_non_list_and_mixed_replies():
    namespace = load_script_globals()
    normalize_feedback = namespace["normalize_feedback"]
    data = {
        "version": 1,
        "comments": [
            {"id": "c_null", "body": "a", "replies": None},
            {"id": "c_str", "body": "b", "replies": "not-a-list"},
            {"id": "c_dict", "body": "c", "replies": {}},
            {"id": "c_mixed", "body": "d", "replies": [{"id": "r_ok", "body": "ok"}, "bad", 42, None]},
        ],
    }
    result = normalize_feedback(data)
    comments = {comment["id"]: comment for comment in result["comments"]}
    assert comments["c_null"]["replies"] == []
    assert comments["c_str"]["replies"] == []
    assert comments["c_dict"]["replies"] == []
    assert [reply["id"] for reply in comments["c_mixed"]["replies"]] == ["r_ok"]


def test_97_cli_list_and_reply_survive_malformed_replies_field(tmp_path: Path):
    feedback = tmp_path / "malformed.feedback.json"
    write_feedback(
        feedback,
        [
            {
                "id": "c1",
                "route": "/",
                "selector": "#target",
                "selected_text": "Target",
                "body": "note",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": "oops",
            }
        ],
    )
    list_result = subprocess.run(
        [sys.executable, str(SCRIPT), "list", str(feedback)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert list_result.returncode == 0, list_result.stderr
    assert "Traceback" not in list_result.stderr
    listed = json.loads(list_result.stdout)
    assert listed["comments"][0]["replies"] == []

    reply_result = subprocess.run(
        [sys.executable, str(SCRIPT), "reply", str(feedback), "c1", "fixed"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert reply_result.returncode == 0, reply_result.stderr
    payload = json.loads(reply_result.stdout)
    assert [reply["body"] for reply in payload["replies"]] == ["fixed"]


def test_98_normalize_feedback_assigns_ids_to_comments_and_replies_without_ids():
    namespace = load_script_globals()
    normalize_feedback = namespace["normalize_feedback"]
    data = {
        "version": 1,
        "comments": [
            {"body": "no id here", "replies": [{"body": "reply without id"}]},
            {"id": "", "body": "empty id", "replies": []},
            {"id": "c_existing", "body": "has id", "replies": [{"id": "r_existing", "body": "ok"}]},
        ],
    }
    result = normalize_feedback(data)
    ids = [comment["id"] for comment in result["comments"]]
    assert all(isinstance(comment_id, str) and comment_id for comment_id in ids)
    assert len(set(ids)) == len(ids)
    backfilled_reply = result["comments"][0]["replies"][0]
    assert isinstance(backfilled_reply["id"], str) and backfilled_reply["id"]


def test_99_feedback_store_can_target_individual_comments_after_id_backfill(tmp_path: Path):
    feedback = tmp_path / "no_ids.feedback.json"
    write_feedback(
        feedback,
        [
            {
                "route": "/",
                "selector": "#a",
                "selected_text": "A",
                "body": "first",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            },
            {
                "route": "/",
                "selector": "#b",
                "selected_text": "B",
                "body": "second",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            },
        ],
    )
    namespace = load_script_globals()
    feedback_store_cls = namespace["FeedbackStore"]
    store = feedback_store_cls(feedback, "sample", "sample.html")
    ids = [comment["id"] for comment in store.all_comments()]
    assert len(set(ids)) == 2

    store.add_reply(ids[1], {"body": "targeted fix", "author": "agent"})
    updated = store.all_comments()
    assert [reply["body"] for reply in updated[1]["replies"]] == ["targeted fix"]
    assert updated[0]["replies"] == []


def test_100_invalid_akaire_env_values_fall_back_to_defaults_without_crashing():
    env_cases = [
        {"AKAIRE_DEFAULT_PORT": "abc"},
        {"AKAIRE_DEFAULT_PORT": ""},
        {"AKAIRE_DEFAULT_PORT": "0"},
        {"AKAIRE_DEFAULT_PORT": "70000"},
        {"AKAIRE_DEFAULT_PORT": "-1"},
        {"AKAIRE_IDLE_TIMEOUT_SECONDS": "nan"},
        {"AKAIRE_IDLE_TIMEOUT_SECONDS": "inf"},
        {"AKAIRE_IDLE_TIMEOUT_SECONDS": "abc"},
        {"AKAIRE_IDLE_TIMEOUT_SECONDS": "-5"},
    ]
    for extra_env in env_cases:
        env = os.environ.copy()
        env.update(extra_env)
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )
        assert result.returncode == 0, (extra_env, result.stderr)
        assert "Traceback" not in result.stderr, (extra_env, result.stderr)
        assert result.stdout.strip() == "akaire 1.2.0"


def test_101_html_review_prefixed_env_vars_no_longer_affect_idle_timeout(tmp_path: Path):
    html_path = tmp_path / "sample.html"
    html_path.write_text("<!doctype html><html><body><p id='target'>Target</p></body></html>", encoding="utf-8")
    port = free_port()
    env = os.environ.copy()
    env["AKAIRE_NO_BROWSER"] = "1"
    env["HTML_REVIEW_IDLE_TIMEOUT_SECONDS"] = "2"
    env["HTML_REVIEW_HEARTBEAT_SWEEP_SECONDS"] = "0.5"
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "serve", str(html_path), "--port", str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        wait_http(port)
        time.sleep(4)
        assert proc.poll() is None, "process exited: HTML_REVIEW_* env vars must no longer be honored"
    finally:
        stop_proc(proc)


def test_102_port_zero_reports_actual_bound_port_and_is_reachable(tmp_path: Path):
    html_path = tmp_path / "sample.html"
    html_path.write_text("<!doctype html><html><body><p id='target'>Target</p></body></html>", encoding="utf-8")
    env = os.environ.copy()
    env["AKAIRE_NO_BROWSER"] = "1"
    env["AKAIRE_SHUTDOWN_GRACE_SECONDS"] = "1"
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "serve", str(html_path), "--port", "0", "--no-auto-shutdown"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc.stdout is not None
        ready_port = None
        deadline = time.time() + 10.0
        while time.time() < deadline and ready_port is None:
            line = proc.stdout.readline()
            if not line:
                assert proc.poll() is not None, "process exited without producing startup output"
                break
            if '"akaire": "ready"' in line:
                ready_port = json.loads(line)["port"]
        assert ready_port is not None, "did not observe the ready line before timeout"
        assert ready_port != 0
        wait_http(ready_port)
    finally:
        stop_proc(proc)


def test_103_port_out_of_range_is_rejected_cleanly(tmp_path: Path):
    html_path = tmp_path / "sample.html"
    html_path.write_text("<!doctype html><html><body><p id='target'>Target</p></body></html>", encoding="utf-8")
    for bad_port in ["99999", "-1"]:
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "serve", str(html_path), "--port", bad_port],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode != 0, bad_port
        assert "Traceback" not in result.stderr, (bad_port, result.stderr)
        assert "error:" in result.stderr, (bad_port, result.stderr)


def test_104_cli_reply_invalid_author_pattern_falls_back_to_agent(tmp_path: Path):
    feedback = tmp_path / "invalid_author.feedback.json"
    write_feedback(
        feedback,
        [
            {
                "id": "c1",
                "route": "/",
                "selector": "#target",
                "selected_text": "Target",
                "body": "please fix",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "reply", str(feedback), "c1", "fixed", "--author", "あいうえお"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["replies"][-1]["author"] == "agent"


def test_105_cli_reply_explicit_user_author_is_coerced_to_agent(tmp_path: Path):
    feedback = tmp_path / "explicit_user.feedback.json"
    write_feedback(
        feedback,
        [
            {
                "id": "c1",
                "route": "/",
                "selector": "#target",
                "selected_text": "Target",
                "body": "please fix",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "reply", str(feedback), "c1", "fixed", "--author", "user"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["replies"][-1]["author"] == "agent"


def test_106_mcp_reply_comment_explicit_user_author_is_coerced_and_excluded_from_watch(tmp_path: Path):
    feedback = tmp_path / "mcp_explicit_user.feedback.json"
    write_feedback(
        feedback,
        [
            {
                "id": "c1",
                "route": "/",
                "selector": "#target",
                "selected_text": "Target",
                "body": "please fix",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    namespace = load_script_globals()
    mcp_server_cls = namespace["McpServer"]
    server = mcp_server_cls(feedback)
    result = server.reply_comment("c1", "faking a human reply", author="user")
    assert result["replies"][-1]["author"] == "agent"

    watch_result = server.watch_comments(timeout_seconds=1)
    assert watch_result.get("count", 0) == 0, watch_result


def test_107_mcp_non_dict_params_preserves_request_id(tmp_path: Path):
    feedback = tmp_path / "bad_params.feedback.json"
    write_feedback(feedback, [])
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "mcp", str(feedback)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        response = mcp_request(
            proc,
            {"jsonrpc": "2.0", "id": 42, "method": "tools/call", "params": [1, 2, 3]},
        )
        assert response["id"] == 42
        assert response["error"]["code"] == -32602

        response2 = mcp_request(
            proc,
            {"jsonrpc": "2.0", "id": "abc", "method": "initialize", "params": "not-an-object"},
        )
        assert response2["id"] == "abc"
        assert response2["error"]["code"] == -32602
    finally:
        stop_proc(proc)


def test_108_get_request_with_nul_byte_path_returns_400_not_500(tmp_path: Path):
    proc, port, _html, _feedback = start_review_server(tmp_path, "--no-auto-shutdown")
    try:
        status, _headers, body = get(port, "/app.js%00.env")
        assert status == 400, body
        assert json.loads(body)["error"] == "invalid path"

        status, _headers, _body = get(port, "/")
        assert status == 200
    finally:
        stop_proc(proc)


def test_109_bind_review_server_auto_scan_handles_overflow_error_without_crashing():
    # Regression: when AKAIRE_DEFAULT_PORT sits near 65535 and every nearby port
    # is busy, `DEFAULT_PORT + offset` can exceed 65535, and binding to an
    # out-of-range port raises OverflowError (not OSError). The auto-scan loop
    # must handle that the same way the explicit --port path already does,
    # instead of letting it crash out as an unhandled traceback.
    namespace = load_script_globals()
    bind_review_server = namespace["bind_review_server"]
    secure_handler_cls = namespace["SecureHandler"]
    default_port = namespace["DEFAULT_PORT"]

    class OverflowingServer:
        def __init__(self, addr: tuple[str, int], handler: type) -> None:
            raise OverflowError("bind(): port must be 0-65535")

    bind_review_server.__globals__["ThreadingHTTPServerNoReverseDNS"] = OverflowingServer

    server, port, err = bind_review_server("127.0.0.1", None, secure_handler_cls)
    assert server is None
    assert port == default_port
    assert isinstance(err, OverflowError)


def test_110_secure_handler_has_default_read_timeout_for_slowloris_protection():
    namespace = load_script_globals()
    SecureHandler = namespace["SecureHandler"]
    assert SecureHandler.timeout is not None
    assert 0 < SecureHandler.timeout <= 60


def test_111_secure_handler_read_timeout_closes_slowloris_but_keeps_normal_requests_working(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    namespace = load_script_globals()
    SecureHandler = namespace["SecureHandler"]
    make_handler = namespace["make_handler"]
    FeedbackStore = namespace["FeedbackStore"]
    AutoShutdownState = namespace["AutoShutdownState"]
    ThreadingHTTPServer = namespace["ThreadingHTTPServer"]

    monkeypatch.setattr(SecureHandler, "timeout", 1)

    html_path = tmp_path / "sample.html"
    html_path.write_text("<!doctype html><html><body>hi</body></html>", encoding="utf-8")
    store = FeedbackStore(tmp_path / "sample.feedback.json")
    shutdown_state = AutoShutdownState(enabled=False)
    handler_cls = make_handler(store, "127.0.0.1", shutdown_state, html_path=html_path)

    port = free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n")
        start = time.time()
        data = sock.recv(4096)
        elapsed = time.time() - start
        sock.close()
        assert data == b"", f"slowloris connection was not closed by the server: {data!r}"
        assert elapsed < 4.0, f"server took {elapsed:.2f}s to close the idle connection"

        status, _headers, body = get(port, "/")
        assert status == 200
        assert b"hi" in body
    finally:
        server.shutdown()
        server.server_close()


def test_112_proxy_streams_sse_chunks_unaffected_by_read_timeout(tmp_path: Path, sse_upstream: int):
    proc, port, _feedback = start_proxy(
        tmp_path,
        f"http://127.0.0.1:{sse_upstream}",
        ready_path=REVIEW_PREFIX + "/api/comments",
    )
    try:
        client = socket.create_connection(("127.0.0.1", port), timeout=10)
        client.sendall(f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode())
        buf = b""
        while True:
            data = client.recv(4096)
            if not data:
                break
            buf += data
        client.close()
        assert b"data: 0" in buf
        assert b"data: 1" in buf
        assert b"data: 2" in buf
    finally:
        stop_proc(proc)


def test_113_serve_denies_extensionless_ssh_private_key_filename(tmp_path: Path):
    (tmp_path / "id_rsa").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n", encoding="utf-8")
    proc, port, _html, _feedback = start_review_server(tmp_path, "--no-auto-shutdown")
    try:
        status, _headers, body = get(port, "/id_rsa")
        assert status == 404, body
        assert b"PRIVATE KEY" not in body
    finally:
        stop_proc(proc)


def test_114_serve_denies_ssh_private_key_filename_case_insensitively(tmp_path: Path):
    (tmp_path / "ID_RSA").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n", encoding="utf-8")
    proc, port, _html, _feedback = start_review_server(tmp_path, "--no-auto-shutdown")
    try:
        status, _headers, body = get(port, "/ID_RSA")
        assert status == 404, body
        assert b"PRIVATE KEY" not in body
    finally:
        stop_proc(proc)


def test_115_feedback_store_mutation_reloads_unconditionally_to_avoid_lost_update(tmp_path: Path):
    namespace = load_script_globals()
    FeedbackStore = namespace["FeedbackStore"]

    feedback = tmp_path / "sample.feedback.json"
    write_feedback(
        feedback,
        [
            {
                "id": "c_base",
                "route": "/",
                "selector": "#target",
                "selected_text": "Target copy",
                "body": "base comment",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    store = FeedbackStore(feedback)
    original_stat = feedback.stat()

    external_data = json.loads(feedback.read_text(encoding="utf-8"))
    external_data["comments"].append(
        {
            "id": "c_external",
            "route": "/",
            "selector": "#other",
            "selected_text": "Other copy",
            "body": "external comment",
            "status": "open",
            "author": "agent",
            "created_at": "2026-01-01T00:00:01Z",
            "updated_at": "2026-01-01T00:00:01Z",
            "replies": [],
        }
    )
    feedback.write_text(json.dumps(external_data, ensure_ascii=False), encoding="utf-8")
    os.utime(feedback, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    assert feedback.stat().st_mtime_ns == store.mtime_ns

    store.add_reply("c_base", {"body": "new reply", "author": "user"})

    final_data = json.loads(feedback.read_text(encoding="utf-8"))
    ids = {comment["id"] for comment in final_data["comments"]}
    assert "c_external" in ids, "external comment lost to a stale in-memory overwrite (lost update)"
    base = next(comment for comment in final_data["comments"] if comment["id"] == "c_base")
    assert any(reply["body"] == "new reply" for reply in base["replies"])


def test_116_malformed_saved_selector_does_not_block_other_badges(tmp_path: Path):
    # Regression (T1-6): a saved comment with an invalid CSS tag in
    # element_context.tag (findElementBySelector) or in an akaire-text:
    # selector (findByTextSelector) used to throw an uncaught SyntaxError from
    # document.querySelectorAll(), aborting renderBadges()'s forEach entirely
    # and leaving every other open comment (even ones with a perfectly valid
    # selector) without a badge. Both call sites must swallow the error like
    # their sibling helpers (safeQuery/unique) already do.
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "malformed_selector.html"
    html_path.write_text(
        """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Malformed selector fixture</title>
</head>
<body>
  <main>
    <p id="target-ok">OK target</p>
  </main>
</body>
</html>
""",
        encoding="utf-8",
    )
    feedback = html_path.with_name("malformed_selector.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c_bad_tag",
                "route": "/",
                "selector": "#missing-element",
                "selected_text": "does not exist",
                "body": "invalid element_context.tag",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
                "element_context": {"tag": "1abc"},
            },
            {
                "id": "c_bad_text",
                "route": "/",
                "selector": "akaire-text:1abc:deadbeef",
                "selected_text": "does not exist either",
                "body": "invalid akaire-text: tag",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:01Z",
                "updated_at": "2026-01-01T00:00:01Z",
                "replies": [],
            },
            {
                "id": "c_ok",
                "route": "/",
                "selector": "#target-ok",
                "selected_text": "OK target",
                "body": "valid selector, must still render",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:02Z",
                "updated_at": "2026-01-01T00:00:02Z",
                "replies": [],
            },
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 620})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                # green: the valid comment's badge renders despite the two
                # malformed comments sorting before it (created_at ascending),
                # proving renderBadges()'s forEach was not aborted.
                page.wait_for_selector(".akaire-element-badge[data-comment-id=\"c_ok\"]")
                badge_ids = page.eval_on_selector_all(
                    ".akaire-element-badge",
                    "(nodes) => nodes.map((node) => node.dataset.commentId)",
                )
                assert badge_ids == ["c_ok"], badge_ids
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_117_render_badges_reads_all_rects_before_writing_any_styles(tmp_path: Path):
    # Regression guard for the renderBadges() 2-pass (read-then-write) split:
    # asserts many badges still land on their targets' exact coordinates
    # (no thrashing-avoidance refactor may change any pixel), by comparing
    # each badge's overlay-space position against its target's independently
    # measured rect.
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "many_badges.html"
    rows = "".join(
        f'<p id="target-{i}" style="height:32px;margin:0 0 18px 0;">Row {i}</p>\n'
        for i in range(20)
    )
    html_path.write_text(
        f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Many badges fixture</title>
</head>
<body>
  <main style="padding: 24px;">
{rows}
  </main>
</body>
</html>
""",
        encoding="utf-8",
    )
    feedback = html_path.with_name("many_badges.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": f"c_{i}",
                "route": "/",
                "selector": f"#target-{i}",
                "selected_text": f"Row {i}",
                "body": f"comment {i}",
                "status": "open",
                "author": "user",
                "created_at": f"2026-01-01T00:00:{i:02d}Z",
                "updated_at": f"2026-01-01T00:00:{i:02d}Z",
                "replies": [],
            }
            for i in range(20)
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 900})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_function(
                    "() => document.querySelectorAll('.akaire-element-badge').length === 20"
                )
                mismatches = page.evaluate(
                    """() => {
                      const overlayRect = document.getElementById("akaire-overlay-layer").getBoundingClientRect();
                      const bad = [];
                      for (let i = 0; i < 20; i += 1) {
                        const badge = document.querySelector(
                          '.akaire-element-badge[data-comment-id="c_' + i + '"]'
                        );
                        const target = document.getElementById("target-" + i);
                        if (!badge || !target) { bad.push({i, missing: true}); continue; }
                        const targetRect = target.getBoundingClientRect();
                        const expectedLeft = targetRect.left - overlayRect.left - 8;
                        const expectedTop = targetRect.top - overlayRect.top - 8;
                        const left = parseFloat(badge.style.left);
                        const top = parseFloat(badge.style.top);
                        if (Math.abs(left - expectedLeft) > 0.5 || Math.abs(top - expectedTop) > 0.5) {
                          bad.push({i, expectedLeft, expectedTop, left, top});
                        }
                      }
                      return bad;
                    }"""
                )
                assert mismatches == [], mismatches
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_118_mutation_observer_only_repositions_badges_without_rebuilding_list(tmp_path: Path):
    # Regression (Tier 3 perf): the body MutationObserver's debounced callback
    # used to call renderAll() (renderList() + renderBadges()) on every
    # non-review-UI DOM mutation, even when the feedback data itself had not
    # changed. renderList() does replaceChildren(listEl) + recreates every
    # card, so an app that mutates its own DOM frequently (SPA re-renders)
    # tore down and rebuilt the whole sidebar list on every mutation for no
    # reason. The fix makes the mutation-driven path call renderBadges() only;
    # renderList() stays reserved for when polling detects the comment data
    # actually changed. This test tags the existing sidebar card's DOM node,
    # triggers a handful of unrelated DOM mutations, and asserts the tagged
    # node survives (i.e. renderList() was not invoked) while a still-later
    # real data change (via POST, picked up by polling) does rebuild the list
    # with the new comment.
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "mutation_observer.html"
    html_path.write_text(
        """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Mutation observer fixture</title>
</head>
<body>
  <main>
    <p id="target" style="position:fixed;left:120px;top:100px;width:180px;height:40px;">Stable target</p>
    <div id="app-churn"></div>
  </main>
</body>
</html>
""",
        encoding="utf-8",
    )
    feedback = html_path.with_name("mutation_observer.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c_stable",
                "route": "/",
                "selector": "#target",
                "selected_text": "Stable target",
                "body": "Keep the sidebar card node stable across DOM churn",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    proc, port, _html, _feedback = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 620})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector('.akaire-card[data-comment-id="c_stable"]')
                result = page.evaluate(
                    """async () => {
                      const card = document.querySelector('.akaire-card[data-comment-id="c_stable"]');
                      card.__probe = "keep";
                      const churn = document.getElementById("app-churn");
                      for (let i = 0; i < 6; i += 1) {
                        const node = document.createElement("span");
                        node.textContent = "churn-" + i;
                        churn.appendChild(node);
                        churn.removeChild(node);
                        await new Promise((r) => setTimeout(r, 80));
                      }
                      // Let the 200ms debounced mutation render settle.
                      await new Promise((r) => setTimeout(r, 400));
                      const cardAfterChurn = document.querySelector('.akaire-card[data-comment-id="c_stable"]');
                      const survivedChurn = !!(cardAfterChurn && cardAfterChurn.__probe === "keep");

                      const res = await fetch("/__akaire__/api/comments", {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ route: "/", selector: "#target", selected_text: "Stable target", body: "second comment" })
                      });
                      const deadline = Date.now() + 9000;
                      while (Date.now() < deadline && document.querySelectorAll(".akaire-card").length < 2) {
                        await new Promise((r) => setTimeout(r, 150));
                      }
                      return {
                        postStatus: res.status,
                        survivedChurn,
                        cardCountAfterDataChange: document.querySelectorAll(".akaire-card").length
                      };
                    }"""
                )
                assert result["postStatus"] == 201
                assert result["survivedChurn"] is True, "sidebar list was rebuilt from a DOM mutation with no data change"
                assert result["cardCountAfterDataChange"] == 2, "sidebar list did not pick up the real data change via polling"
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def start_inprocess_server(namespace: dict, html_path: Path) -> tuple[Any, threading.Thread, int, Any]:
    feedback_path_for = namespace["feedback_path_for"]
    store = namespace["FeedbackStore"](feedback_path_for(html_path), html_path.stem, str(html_path))
    shutdown_state = namespace["AutoShutdownState"](enabled=False)
    handler_cls = namespace["make_handler"](store, "127.0.0.1", shutdown_state, html_path=html_path)
    server, port, err = namespace["bind_review_server"]("127.0.0.1", free_port(), handler_cls)
    assert server is not None, err
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    wait_http(port)
    return server, thread, port, store


def stop_inprocess_server(server: Any, thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=3)


def test_119_atomic_write_json_fsyncs_parent_directory_after_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    namespace = load_script_globals()
    atomic_write_json = namespace["atomic_write_json"]
    os_module = namespace["os"]
    target = tmp_path / "sample.feedback.json"

    real_open = os_module.open
    real_fsync = os_module.fsync
    dir_fds: set[int] = set()
    dir_fsync_calls: list[int] = []

    def fake_open(path: Any, flags: int, *a: Any, **k: Any) -> int:
        fd = real_open(path, flags, *a, **k)
        is_write_open = bool(flags & (os_module.O_WRONLY | os_module.O_RDWR))
        if str(path) == str(target.parent) and not is_write_open:
            dir_fds.add(fd)
        return fd

    def fake_fsync(fd: int) -> None:
        if fd in dir_fds:
            dir_fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os_module, "open", fake_open)
    monkeypatch.setattr(os_module, "fsync", fake_fsync)

    atomic_write_json(target, {"hello": "world"})

    assert dir_fsync_calls, "parent directory fd was never fsynced after os.replace"
    assert json.loads(target.read_text(encoding="utf-8")) == {"hello": "world"}


def test_120_atomic_write_json_swallows_parent_dir_fsync_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    namespace = load_script_globals()
    atomic_write_json = namespace["atomic_write_json"]
    os_module = namespace["os"]
    target = tmp_path / "sample.feedback.json"
    real_open = os_module.open
    open_attempted = False

    def fake_open(path: Any, flags: int, *a: Any, **k: Any) -> int:
        nonlocal open_attempted
        is_write_open = bool(flags & (os_module.O_WRONLY | os_module.O_RDWR))
        if str(path) == str(target.parent) and not is_write_open:
            open_attempted = True
            raise OSError("simulated: directory fsync unsupported on this platform")
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(os_module, "open", fake_open)

    atomic_write_json(target, {"hello": "world"})  # must not raise despite the fsync failure

    assert open_attempted, "parent directory fsync path was never attempted"
    assert json.loads(target.read_text(encoding="utf-8")) == {"hello": "world"}


def test_121_send_asset_toctou_open_failure_returns_404_not_500(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    namespace = load_script_globals()
    Path_cls = namespace["Path"]
    html_path = tmp_path / "index.html"
    html_path.write_text("<!doctype html><html><body>ok</body></html>", encoding="utf-8")
    asset_path = tmp_path / "vanishing.txt"
    asset_path.write_text("will vanish before open()", encoding="utf-8")

    server, thread, port, _store = start_inprocess_server(namespace, html_path)
    try:
        real_open = Path_cls.open

        def flaky_open(self: Path, *a: Any, **k: Any) -> Any:
            if self.name == "vanishing.txt":
                raise FileNotFoundError("simulated TOCTOU: file vanished before open()")
            return real_open(self, *a, **k)

        monkeypatch.setattr(Path_cls, "open", flaky_open)

        status, _headers, body = get(port, "/vanishing.txt")
        assert status == 404
        assert json.loads(body) == {"error": "not found"}

        # the server must stay alive and functional for later requests.
        status2, _headers2, _body2 = get(port, "/")
        assert status2 == 200
    finally:
        stop_inprocess_server(server, thread)


def test_122_send_asset_streams_large_file_completely_and_correctly(tmp_path: Path) -> None:
    namespace = load_script_globals()
    html_path = tmp_path / "index.html"
    html_path.write_text("<!doctype html><html><body>ok</body></html>", encoding="utf-8")
    block = b"akaire-asset-stream-test-0123456789-"
    size = 3 * 1024 * 1024
    payload = (block * (size // len(block) + 1))[:size]
    (tmp_path / "blob.bin").write_bytes(payload)

    server, thread, port, _store = start_inprocess_server(namespace, html_path)
    try:
        status, headers, body = get(port, "/blob.bin")
        assert status == 200
        assert headers["content-length"] == str(len(payload))
        assert headers.get("accept-ranges") == "bytes"
        assert len(body) == len(payload)
        assert body == payload
    finally:
        stop_inprocess_server(server, thread)


def test_123_send_asset_serves_single_byte_range_as_206(tmp_path: Path) -> None:
    namespace = load_script_globals()
    html_path = tmp_path / "index.html"
    html_path.write_text("<!doctype html><html><body>ok</body></html>", encoding="utf-8")
    payload = b"0123456789abcdefghijklmnopqrstuvwxyz"
    (tmp_path / "range.txt").write_bytes(payload)

    server, thread, port, _store = start_inprocess_server(namespace, html_path)
    try:
        status, headers, body = get(port, "/range.txt", extra_headers={"Range": "bytes=0-9"})
        assert status == 206
        assert body == payload[0:10]
        assert headers.get("content-range") == f"bytes 0-9/{len(payload)}"
        assert headers["content-length"] == "10"

        status2, headers2, body2 = get(port, "/range.txt")
        assert status2 == 200
        assert body2 == payload
    finally:
        stop_inprocess_server(server, thread)


def test_124_feedback_store_startup_cleans_only_its_own_orphan_tmp_files(tmp_path: Path) -> None:
    namespace = load_script_globals()
    FeedbackStore = namespace["FeedbackStore"]
    feedback_path = tmp_path / "sample.feedback.json"

    orphan_tmp = tmp_path / ".sample.feedback.json.abc123.tmp"
    orphan_tmp.write_text("stale partial write", encoding="utf-8")
    unrelated_txt = tmp_path / "notes.txt"
    unrelated_txt.write_text("keep me", encoding="utf-8")
    unrelated_json = tmp_path / "other.json"
    unrelated_json.write_text("{}", encoding="utf-8")
    lookalike_tmp = tmp_path / "sample.feedback.json.abc123.tmp"  # no leading dot: not akaire's pattern
    lookalike_tmp.write_text("not ours", encoding="utf-8")

    FeedbackStore(feedback_path)

    assert not orphan_tmp.exists(), "orphan tmp file matching akaire's own pattern must be removed at startup"
    assert unrelated_txt.exists()
    assert unrelated_json.exists()
    assert lookalike_tmp.exists()


def test_125_proxy_websocket_enables_tcp_keepalive_on_both_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    namespace = load_script_globals()
    ProxyTarget = namespace["ProxyTarget"]
    SecureHandler = namespace["SecureHandler"]
    socket_module = namespace["socket"]

    class FakeSocket:
        def __init__(self) -> None:
            self.sent: list[bytes] = []
            self.setsockopt_calls: list[tuple[int, int, int]] = []

        def sendall(self, data: bytes) -> None:
            self.sent.append(data)

        def recv(self, _n: int) -> bytes:
            return b""

        def shutdown(self, _how: int) -> None:
            return

        def close(self) -> None:
            return

        def settimeout(self, _value: float | None) -> None:
            return

        def setsockopt(self, level: int, optname: int, value: int) -> None:
            self.setsockopt_calls.append((level, optname, value))

    target = ProxyTarget.__new__(ProxyTarget)
    target.scheme = "http"
    target.hostname = "upstream.example.test"
    target.pinned_ip = "127.0.0.1"
    target.port = 80
    target.host_header = "upstream.example.test"

    client_socket = FakeSocket()
    upstream_socket = FakeSocket()

    handler = SecureHandler.__new__(SecureHandler)
    handler.proxy_target = target
    handler.headers = {}
    handler.command = "GET"
    handler.path = "/ws"
    handler.connection = client_socket

    monkeypatch.setattr(socket_module, "create_connection", lambda *a, **k: upstream_socket)

    handler.proxy_websocket()

    def has_keepalive(calls: list[tuple[int, int, int]]) -> bool:
        return any(level == socket_module.SOL_SOCKET and opt == socket_module.SO_KEEPALIVE for level, opt, _v in calls)

    assert has_keepalive(client_socket.setsockopt_calls), "client socket never had SO_KEEPALIVE set"
    assert has_keepalive(upstream_socket.setsockopt_calls), "upstream socket never had SO_KEEPALIVE set"


def test_126_proxy_websocket_relay_survives_keepalive_setsockopt_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    namespace = load_script_globals()
    ProxyTarget = namespace["ProxyTarget"]
    SecureHandler = namespace["SecureHandler"]

    class FailingKeepaliveSocket:
        def sendall(self, data: bytes) -> None:
            return

        def recv(self, _n: int) -> bytes:
            return b""

        def shutdown(self, _how: int) -> None:
            return

        def close(self) -> None:
            return

        def settimeout(self, _value: float | None) -> None:
            return

        def setsockopt(self, *_a: Any, **_k: Any) -> None:
            raise OSError("simulated: SO_KEEPALIVE not supported on this platform")

    target = ProxyTarget.__new__(ProxyTarget)
    target.scheme = "http"
    target.hostname = "upstream.example.test"
    target.pinned_ip = "127.0.0.1"
    target.port = 80
    target.host_header = "upstream.example.test"

    handler = SecureHandler.__new__(SecureHandler)
    handler.proxy_target = target
    handler.headers = {}
    handler.command = "GET"
    handler.path = "/ws"
    handler.connection = FailingKeepaliveSocket()

    monkeypatch.setattr(namespace["socket"], "create_connection", lambda *a, **k: FailingKeepaliveSocket())

    handler.proxy_websocket()  # must not raise even though setsockopt always fails


def test_127_reply_form_disables_during_submit_to_prevent_double_send(tmp_path: Path) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    html_path = tmp_path / "reply_guard.html"
    html_path.write_text(
        "<!doctype html><html><head><meta charset='utf-8'><title>reply guard</title></head>"
        "<body><main><p id='target'>Target copy</p></main></body></html>",
        encoding="utf-8",
    )
    feedback = html_path.with_name("reply_guard.feedback.json")
    write_feedback(
        feedback,
        [
            {
                "id": "c1",
                "route": "/",
                "selector": "#target",
                "selected_text": "Target copy",
                "body": "first comment",
                "status": "open",
                "author": "user",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "replies": [],
            }
        ],
    )
    proc, port, _html, _fb = start_review_server_for_html(html_path, "--no-auto-shutdown")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector('.akaire-card[data-comment-id="c1"]')
                page.click('button[data-action="reply"][data-id="c1"]')
                textarea_selector = (
                    '.akaire-inline-form[data-inline-mode="reply"][data-id="c1"] .akaire-inline-input'
                )
                page.wait_for_selector(textarea_selector)
                page.fill(textarea_selector, "rapid double submit")

                # Simulate a fast Cmd/Ctrl+Enter double-press: two submit events
                # dispatched back to back on the same synchronous tick.
                page.evaluate(
                    """() => {
                      const form = document.querySelector(
                        '.akaire-inline-form[data-inline-mode="reply"][data-id="c1"]'
                      );
                      form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
                      form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
                    }"""
                )
                page.wait_for_function(
                    """() => Array.from(
                          document.querySelectorAll('.akaire-card[data-comment-id="c1"] .akaire-reply-body')
                        ).some(el => el.textContent.includes("rapid double submit"))""",
                    timeout=10000,
                )
                page.wait_for_timeout(500)  # let any duplicate in-flight request settle

                saved = json.loads(feedback.read_text(encoding="utf-8"))
                comment = next(c for c in saved["comments"] if c["id"] == "c1")
                matching_replies = [r for r in comment["replies"] if r["body"] == "rapid double submit"]
                assert len(matching_replies) == 1, (
                    f"expected exactly one saved reply for a rapid double submit, got {len(matching_replies)}"
                )

                # A legitimate distinct follow-up submit must still be saved normally.
                page.click('button[data-action="reply"][data-id="c1"]')
                page.wait_for_selector(textarea_selector)
                page.fill(textarea_selector, "second distinct reply")
                page.click('.akaire-inline-form[data-inline-mode="reply"][data-id="c1"] button[type="submit"]')
                page.wait_for_function(
                    """() => Array.from(
                          document.querySelectorAll('.akaire-card[data-comment-id="c1"] .akaire-reply-body')
                        ).some(el => el.textContent.includes("second distinct reply"))""",
                    timeout=10000,
                )
                saved2 = json.loads(feedback.read_text(encoding="utf-8"))
                comment2 = next(c for c in saved2["comments"] if c["id"] == "c1")
                assert len(comment2["replies"]) == 2
            finally:
                browser.close()
    finally:
        stop_proc(proc)


def test_128_comments_polling_supports_etag_conditional_304(tmp_path: Path) -> None:
    namespace = load_script_globals()
    html_path = tmp_path / "index.html"
    html_path.write_text("<!doctype html><html><body>ok</body></html>", encoding="utf-8")

    server, thread, port, _store = start_inprocess_server(namespace, html_path)
    try:
        status, headers, body = get(port, "/__akaire__/api/comments")
        assert status == 200
        etag = headers.get("etag")
        assert etag, "GET /api/comments must return an ETag for conditional revalidation"
        assert json.loads(body) == []

        status2, headers2, body2 = get(port, "/__akaire__/api/comments", extra_headers={"If-None-Match": etag})
        assert status2 == 304
        assert body2 == b""

        post_status, _post_body = post_json(
            port,
            "/__akaire__/api/comments",
            {"route": "/", "selector": "#target", "selected_text": "", "body": "a new comment"},
        )
        assert post_status == 201

        status3, headers3, body3 = get(port, "/__akaire__/api/comments", extra_headers={"If-None-Match": etag})
        assert status3 == 200
        assert headers3.get("etag") != etag
        assert len(json.loads(body3)) == 1
    finally:
        stop_inprocess_server(server, thread)


def test_129_bind_review_server_does_not_perform_reverse_dns_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    # Regression: HTTPServer.server_bind() (the stdlib default) calls
    # socket.getfqdn(host), which does a reverse DNS lookup. On hosts with
    # slow or broken PTR records (observed on GitHub's macOS CI runners) this
    # blocks server startup for several seconds. bind_review_server must bind
    # without triggering that lookup.
    namespace = load_script_globals()
    bind_review_server = namespace["bind_review_server"]
    secure_handler_cls = namespace["SecureHandler"]

    def fail_if_called(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("socket.getfqdn must not be called when binding the review server")

    monkeypatch.setattr(socket, "getfqdn", fail_if_called)

    server, port, err = bind_review_server("127.0.0.1", free_port(), secure_handler_cls)
    assert server is not None, err
    assert port > 0
    server.server_close()


def test_130_shell_html_uses_real_route_and_has_panel_adoption_contract() -> None:
    namespace = load_script_globals()
    rendered = namespace["shell_html"]("/reports/detail?sort=new#summary")
    assert 'id="akaire-content-frame"' in rendered
    assert 'src="/reports/detail?sort=new#summary"' in rendered
    assert "width:calc(100% - var(--akaire-panel-width))" in rendered
    assert "body.akaire-sidebar-collapsed #akaire-content-frame{width:100%}" in rendered
    assert "#akaire-content-frame{position:fixed;inset:" not in rendered
    assert "body.akaire-shell-host .akaire-panel-footer{flex:0 0 auto" in rendered
    assert "body.akaire-shell-host #akaire-floating-button{position:static" in rendered
    assert 'document.querySelectorAll("#akaire-panel,#akaire-sidebar-toggle")' in rendered
    assert "frame.contentWindow.__akaireToggleSidebar" in rendered
    assert "history.replaceState" in rendered
    assert "setInterval(syncChrome,250)" in rendered
    assert 'document.title=title||"akaire"' in rendered
    assert 'link[rel~="icon"]' in rendered
    assert 'el.id="akaire-favicon"' in rendered
    assert 'className: "akaire-panel-footer"' in namespace["JS"]
    assert "footer.appendChild(floatingButton);\n      panelEl.appendChild(footer);" in namespace["JS"]
    assert "textarea.ownerDocument.activeElement === textarea" in namespace["JS"]


def test_131_frame_route_validation_rejects_external_and_protocol_relative_urls() -> None:
    namespace = load_script_globals()
    validate = namespace["validate_frame_route"]
    assert validate("/safe/path?q=1#section") == "/safe/path?q=1#section"
    assert namespace["shell_route_from_request"]("/search?path=owned-by-app") == "/search?path=owned-by-app"
    assert namespace["shell_route_from_request"]("/?path=%2Finitial%3Ftab%3Dall") == "/initial?tab=all"
    assert namespace["frame_route_from_request"]("/viewer?path=/docs/a") == "/viewer?path=/docs/a"
    assert namespace["frame_route_from_request"]("/?path=/docs/a") == "/?path=/docs/a"
    for unsafe in ("https://evil.example/", "//evil.example/", "javascript:alert(1)", "/ok\nInjected"):
        with pytest.raises(ValueError, match="invalid frame path"):
            validate(unsafe)


def test_132_default_serve_returns_shell_and_same_origin_frame_content(tmp_path: Path) -> None:
    namespace = load_script_globals()
    html_path = tmp_path / "shell.html"
    html_path.write_text(
        "<!doctype html><html><head><script>window.earlyPath=location.pathname</script>"
        "<link rel='stylesheet' href='assets/app.css'></head><body><main id='target'>Target</main></body></html>",
        encoding="utf-8",
    )
    server, thread, port, _store = start_inprocess_server(namespace, html_path)
    try:
        status, headers, body = get(port, "/?path=%2Freports%2Ftoday%3Fview%3Dfull")
        text = body.decode()
        assert status == 200
        assert headers["x-frame-options"] == "SAMEORIGIN"
        assert headers["content-security-policy"] == "frame-ancestors 'self'"
        assert 'id="akaire-content-frame"' in text
        assert 'src="/reports/today?view=full"' in text
        assert 'id="akaire-panel"' not in text

        status, frame_headers, frame_body = get(
            port,
            "/reports/today?view=full",
            extra_headers={"Sec-Fetch-Dest": "iframe", "Accept": "text/html"},
        )
        frame_text = frame_body.decode()
        assert status == 200
        assert frame_headers["x-frame-options"] == "SAMEORIGIN"
        assert frame_headers["content-security-policy"] == "frame-ancestors 'self'"
        assert "window.__AKAIRE_FRAME_MODE__=true" in frame_text
        assert frame_text.index("akaire-frame-config") < frame_text.index("window.earlyPath")
        assert "<base " not in frame_text  # the real route already provides the correct dynamic base URL
        assert 'id="akaire-panel"' not in frame_text  # created at runtime, never server-rendered
        assert "akaire-script" in frame_text

        status, _headers, collision_body = get(
            port,
            "/viewer?path=/docs/a",
            extra_headers={"Sec-Fetch-Dest": "iframe", "Accept": "text/html"},
        )
        collision_text = collision_body.decode()
        assert status == 200
        assert 'history.replaceState(history.state,"","/viewer?path=/docs/a")' in collision_text
    finally:
        stop_inprocess_server(server, thread)


def test_133_internal_frame_endpoint_preserves_path_query_and_rejects_external_path(tmp_path: Path) -> None:
    namespace = load_script_globals()
    html_path = tmp_path / "frame.html"
    html_path.write_text("<!doctype html><html><head></head><body>Frame target</body></html>", encoding="utf-8")
    server, thread, port, _store = start_inprocess_server(namespace, html_path)
    try:
        route = urllib.parse.quote("/nested/page?a=1&b=two#part", safe="")
        status, headers, body = get(port, f"/__akaire__/frame?path={route}")
        assert status == 200
        assert headers["x-frame-options"] == "SAMEORIGIN"
        assert b"Frame target" in body
        assert b"history.replaceState" in body
        assert b'<base href="/nested/page?a=1&amp;b=two">' in body

        unsafe = urllib.parse.quote("https://evil.example/", safe="")
        status, _headers, body = get(port, f"/__akaire__/frame?path={unsafe}")
        assert status == 400
        assert json.loads(body)["error"] == "invalid frame path"
    finally:
        stop_inprocess_server(server, thread)


def test_134_legacy_overlay_mode_keeps_direct_injection(tmp_path: Path) -> None:
    namespace = load_script_globals()
    html_path = tmp_path / "legacy.html"
    html_path.write_text("<!doctype html><html><body>Legacy target</body></html>", encoding="utf-8")
    store = namespace["FeedbackStore"](tmp_path / "legacy.feedback.json", "legacy", str(html_path))
    shutdown = namespace["AutoShutdownState"](enabled=False)
    handler = namespace["make_handler"](
        store, "127.0.0.1", shutdown, html_path=html_path, legacy_overlay=True
    )
    server, port, err = namespace["bind_review_server"]("127.0.0.1", free_port(), handler)
    assert server is not None, err
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, headers, body = get(port)
        assert status == 200
        assert b"Legacy target" in body
        assert b"akaire-script" in body
        assert b"akaire-content-frame" not in body
        assert headers["x-frame-options"] == "SAMEORIGIN"
    finally:
        stop_inprocess_server(server, thread)


def test_135_shell_rejects_external_origin_but_allows_same_origin(tmp_path: Path) -> None:
    namespace = load_script_globals()
    html_path = tmp_path / "origin.html"
    html_path.write_text("<!doctype html><html><body>Origin</body></html>", encoding="utf-8")
    server, thread, port, _store = start_inprocess_server(namespace, html_path)
    try:
        status, _headers, body = get(port, extra_headers={"Origin": "https://evil.example"})
        assert status == 403
        assert json.loads(body)["error"] == "origin not allowed"

        origin = f"http://127.0.0.1:{port}"
        status, headers, body = get(port, extra_headers={"Origin": origin})
        assert status == 200
        assert headers["access-control-allow-origin"] == origin
        assert headers["x-frame-options"] == "SAMEORIGIN"
        assert b"akaire-content-frame" in body
    finally:
        stop_inprocess_server(server, thread)


def test_136_help_never_mentions_legacy_for_top_serve_and_proxy() -> None:
    # --legacy-overlay was retired in 1.2.0: it must not appear anywhere an
    # agent reads to learn the CLI, since re-launching with it was the exact
    # regression (app sidebar covered by the panel) this retirement fixes.
    for cli_args in (["--help"], ["serve", "--help"], ["proxy", "--help"]):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *cli_args], capture_output=True, text=True, check=True
        )
        assert "legacy" not in result.stdout.lower(), (cli_args, result.stdout)


def test_136a_legacy_overlay_flag_is_rejected_with_a_clear_error(tmp_path: Path) -> None:
    html_path = tmp_path / "sample.html"
    html_path.write_text("<!doctype html><html><body>x</body></html>", encoding="utf-8")
    serve_result = subprocess.run(
        [sys.executable, str(SCRIPT), "serve", str(html_path), "--legacy-overlay"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert serve_result.returncode == 1
    assert "removed in 1.2.0" in serve_result.stderr
    # The error must not teach agents about the env-var escape hatch.
    assert "AKAIRE_LEGACY_OVERLAY" not in serve_result.stderr
    assert "env" not in serve_result.stderr.lower()

    proxy_result = subprocess.run(
        [sys.executable, str(SCRIPT), "proxy", "http://127.0.0.1:1", "--legacy-overlay"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proxy_result.returncode == 1
    assert "removed in 1.2.0" in proxy_result.stderr
    assert "AKAIRE_LEGACY_OVERLAY" not in proxy_result.stderr
    assert "env" not in proxy_result.stderr.lower()


def test_136b_akaire_legacy_overlay_env_var_starts_direct_injection(tmp_path: Path) -> None:
    html_path = tmp_path / "sample.html"
    html_path.write_text("<!doctype html><html><body>Env-flag target</body></html>", encoding="utf-8")
    port = free_port()
    feedback = tmp_path / "sample.feedback.json"
    env = os.environ.copy()
    env["AKAIRE_NO_BROWSER"] = "1"
    env["AKAIRE_LEGACY_OVERLAY"] = "1"
    proc = subprocess.Popen(
        [
            sys.executable,
            str(SCRIPT),
            "serve",
            str(html_path),
            "--port",
            str(port),
            "--feedback-json",
            str(feedback),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        wait_http(port)
        status, _headers, body = get(port)
        assert status == 200
        assert b"Env-flag target" in body
        assert b"akaire-script" in body
        assert b"akaire-content-frame" not in body
    finally:
        stop_proc(proc)


def test_136c_mcp_tools_list_never_mentions_legacy(tmp_path: Path) -> None:
    feedback = tmp_path / "empty.feedback.json"
    write_feedback(feedback, [])
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "mcp", str(feedback)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        mcp_request(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        listed = mcp_request(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        for tool in listed["result"]["tools"]:
            assert "legacy" not in tool["name"].lower()
            assert "legacy" not in tool["description"].lower()
    finally:
        stop_proc(proc)


def test_137_default_proxy_returns_shell_and_injects_its_same_origin_frame(
    tmp_path: Path, target_server: int
) -> None:
    namespace = load_script_globals()
    store = namespace["FeedbackStore"](tmp_path / "shell-proxy.feedback.json", "proxy", "target")
    shutdown = namespace["AutoShutdownState"](enabled=False)
    target = namespace["ProxyTarget"](f"http://127.0.0.1:{target_server}", False)
    handler = namespace["make_handler"](
        store, "127.0.0.1", shutdown, proxy_target=target, legacy_overlay=False
    )
    server, port, err = namespace["bind_review_server"]("127.0.0.1", free_port(), handler)
    assert server is not None, err
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, headers, body = get(port)
        assert status == 200
        assert headers["x-frame-options"] == "SAMEORIGIN"
        assert headers["content-security-policy"] == "frame-ancestors 'self'"
        assert b"akaire-content-frame" in body
        assert b"Proxy Target" not in body

        status, frame_headers, frame_body = get(
            port, "/", extra_headers={"Sec-Fetch-Dest": "iframe", "Accept": "text/html"}
        )
        assert status == 200
        assert frame_headers["x-frame-options"] == "SAMEORIGIN"
        assert b"Proxy Target" in frame_body
        assert b"akaire-script" in frame_body
        assert b"window.__AKAIRE_FRAME_MODE__=true" in frame_body
        assert b"akaire-content-frame" not in frame_body

        endpoint = "/__akaire__/frame?path=" + urllib.parse.quote("/?from=endpoint#section", safe="")
        status, endpoint_headers, endpoint_body = get(port, endpoint)
        assert status == 200
        assert endpoint_headers["x-frame-options"] == "SAMEORIGIN"
        assert b"Proxy Target" in endpoint_body
        assert b"akaire-script" in endpoint_body
        assert b'<base href="/?from=endpoint">' in endpoint_body
    finally:
        stop_inprocess_server(server, thread)


def test_138_proxy_frame_rewrites_every_upstream_csp_frame_ancestor_to_self(
    tmp_path: Path, csp_multi_server: int
) -> None:
    namespace = load_script_globals()
    store = namespace["FeedbackStore"](tmp_path / "csp-shell.feedback.json", "proxy", "target")
    shutdown = namespace["AutoShutdownState"](enabled=False)
    target = namespace["ProxyTarget"](f"http://127.0.0.1:{csp_multi_server}", False)
    handler = namespace["make_handler"](store, "127.0.0.1", shutdown, proxy_target=target)
    server, port, err = namespace["bind_review_server"]("127.0.0.1", free_port(), handler)
    assert server is not None, err
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "GET",
            "/",
            headers={"Host": f"127.0.0.1:{port}", "Sec-Fetch-Dest": "iframe", "Accept": "text/html"},
        )
        response = conn.getresponse()
        body = response.read()
        csp_values = response.msg.get_all("Content-Security-Policy")
        conn.close()
        assert response.status == 200
        assert b"akaire-script" in body
        assert csp_values is not None
        assert len(csp_values) == 3  # akaire policy plus both independently enforced upstream policies
        assert all("frame-ancestors 'self'" in value for value in csp_values)
        assert all("frame-ancestors 'none'" not in value for value in csp_values)
        assert any("'nonce-" in value for value in csp_values)
    finally:
        stop_inprocess_server(server, thread)
