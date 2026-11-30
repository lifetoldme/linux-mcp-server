#!/usr/bin/env python3
"""Reproduce the issue #672 stdio wedge against linux-mcp-server 1.8.0.

The released server is started with a Unix socketpair as stdout, so a client
that stops reading leaves the kernel send buffer full instead of hiding the
problem in a pipe. A local OpenAI-compatible stub answers the gatekeeper, so
the only thing under test is the stdio transport and run_script output path.

Modes:
  partial  Read only the first 8 KiB of the large run_script response, then
           send a follow-up request. This is the case that wedges: the server
           cannot drain the response and the follow-up never arrives.
  drain    Read the large response fully, then send the follow-up. This is the
           control: the follow-up must succeed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import threading
import time

from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from pathlib import Path

LARGE_BYTES = 20_000_000
PARTIAL_READ = 8_192
FOLLOWUP_TIMEOUT = 15
SCRIPT = f"head -c {LARGE_BYTES} /dev/zero | tr '\\0' 'x'"


class GatekeeperStub(BaseHTTPRequestHandler):
    requests: list[bytes] = []

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        type(self).requests.append(body)
        payload = json.dumps(
            {
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps({"status": "OK", "detail": ""}),
                            }
                        ],
                    }
                ],
                "usage": {"input_tokens": 0, "output_tokens": 0},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        pass


class StdioClient:
    def __init__(self, sock: socket.socket, stdin: object) -> None:
        self.sock = sock
        self.stdin = stdin
        self.buffer = bytearray()
        self.last_raw_len = 0

    def send(self, message: dict) -> None:
        data = (json.dumps(message, separators=(",", ":")) + "\n").encode()
        self.stdin.write(data)  # type: ignore[attr-defined]
        self.stdin.flush()  # type: ignore[attr-defined]

    def _fill(self, deadline: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("timed out waiting for a response")
        ready, _, _ = select.select([self.sock], [], [], remaining)
        if not ready:
            raise TimeoutError("timed out waiting for a response")
        chunk = self.sock.recv(65_536)
        if not chunk:
            raise EOFError("server closed stdout")
        self.buffer.extend(chunk)

    def read_message(self, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buffer:
            self._fill(deadline)
        line, _, rest = bytes(self.buffer).partition(b"\n")
        self.buffer[:] = rest
        self.last_raw_len = len(line)
        return json.loads(line)

    def read_some(self, size: int, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        if not self.buffer:
            self._fill(deadline)
        chunk = bytes(self.buffer[:size])
        del self.buffer[:size]
        return chunk


def _extract_token(message: dict) -> str:
    result = message.get("result") or {}
    if result.get("isError"):
        raise RuntimeError(f"validate_script failed: {result}")
    structured = result.get("structuredContent") or result.get("structured_content") or {}
    token = structured.get("token")
    if token:
        return str(token)
    text = "".join(item.get("text", "") for item in result.get("content", []))
    match = re.search(r"stored with ID ([A-Za-z0-9_-]+)", text)
    if match:
        return match.group(1)
    raise RuntimeError(f"no token in validate_script response: {message}")


def _tail(path: Path, lines: int = 60) -> list[str]:
    if not path.exists():
        return []
    return path.read_text(errors="replace").splitlines()[-lines:]


def _proc_value(pid: int, name: str) -> str:
    try:
        return Path(f"/proc/{pid}/{name}").read_text().strip()
    except OSError:
        return ""


def _socket_rows(pid: int) -> list[str]:
    ss = shutil.which("ss")
    if not ss:
        return []
    result = subprocess.run([ss, "-xp"], capture_output=True, text=True, check=False)
    needle = f"pid={pid}"
    return [line for line in result.stdout.splitlines() if needle in line]


def _summarize_log(lines: list[str]) -> list[str]:
    return [line for line in lines if "TOOL_CALL" in line or "TOOL_COMPLETE" in line or "ERROR" in line]


def _send_queue_bytes(rows: list[str]) -> int:
    """Largest Send-Q seen in ss output for this process's sockets."""
    largest = 0
    for line in rows:
        parts = line.split()
        if len(parts) >= 4 and parts[3].isdigit():
            largest = max(largest, int(parts[3]))
    return largest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("partial", "drain"), required=True)
    parser.add_argument("--server", default="/tmp/opencode/lms-672/venv/bin/linux-mcp-server")
    parser.add_argument("--out", default="/tmp/opencode/lms-672/evidence")
    args = parser.parse_args()

    out = Path(args.out) / args.mode
    logs = out / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    for stale in logs.iterdir():
        if stale.is_file():
            stale.unlink()

    stub = ThreadingHTTPServer(("127.0.0.1", 0), GatekeeperStub)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    stub_url = f"http://127.0.0.1:{stub.server_address[1]}/v1"

    env = os.environ.copy()
    for key in list(env):
        if key.startswith("LINUX_MCP_"):
            del env[key]
    env.pop("OPENAI_API_BASE", None)
    env.update(
        {
            "LINUX_MCP_TOOLSET": "both",
            "LINUX_MCP_HOST_MODE": "any",
            "LINUX_MCP_GATEKEEPER__PROVIDER": "openai",
            "LINUX_MCP_GATEKEEPER__MODEL": "gatekeeper-stub",
            "LINUX_MCP_GATEKEEPER__OPENAI__BASE_URL": stub_url,
            "LINUX_MCP_GATEKEEPER__STRUCTURED_OUTPUT": "false",
            "OPENAI_API_KEY": "stub-key",
            "LINUX_MCP_COMMAND_TIMEOUT": "120",
            "LINUX_MCP_LOG_OUTPUT": "files",
            "LINUX_MCP_LOG_DIR": str(logs),
            "LINUX_MCP_LOG_LEVEL": "DEBUG",
        }
    )

    parent_sock, child_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    stderr_path = out / "server.stderr"
    stderr_file = stderr_path.open("wb")
    proc = subprocess.Popen(
        [args.server],
        stdin=subprocess.PIPE,
        stdout=child_sock.fileno(),
        stderr=stderr_file,
        env=env,
        close_fds=True,
    )
    child_sock.close()
    client = StdioClient(parent_sock, proc.stdin)

    summary: dict[str, object] = {
        "mode": args.mode,
        "server": args.server,
        "server_pid": proc.pid,
        "gatekeeper_stub": stub_url,
    }
    exit_code = 1

    try:
        client.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "stdio-wedge-repro", "version": "1.0"},
                },
            }
        )
        init = client.read_message(30)
        summary["initialize"] = init.get("result", {}).get("serverInfo") or init
        client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        client.send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "validate_script",
                    "arguments": {
                        "host": "localhost",
                        "description": "Emit a large read-only payload",
                        "script_type": "bash",
                        "script": SCRIPT,
                        "readonly": True,
                    },
                },
            }
        )
        validate = client.read_message(60)
        token = _extract_token(validate)
        summary["token"] = token
        summary["gatekeeper_requests"] = len(GatekeeperStub.requests)

        client.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "run_script", "arguments": {"token": token}},
            }
        )

        if args.mode == "partial":
            first = client.read_some(PARTIAL_READ, 60)
            summary["large_response_bytes_read"] = len(first)
            summary["large_response_prefix"] = first[:80].decode(errors="replace")
        else:
            run_response = client.read_message(120)
            summary["large_response_bytes_read"] = client.last_raw_len
            summary["run_script_is_error"] = bool((run_response.get("result") or {}).get("isError"))

        client.send(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "get_system_information", "arguments": {"host": "localhost"}},
            }
        )
        if args.mode == "partial":
            # Do not read again. Any read would drain the pending 20 MB response
            # and unmask the failure. Give the server time to process the
            # follow-up request while its writer is stuck behind that response.
            time.sleep(FOLLOWUP_TIMEOUT)
            summary["followup"] = "not read by client (stopped after 8 KiB)"
        else:
            try:
                followup = client.read_message(FOLLOWUP_TIMEOUT)
                summary["followup"] = "received"
                summary["followup_is_error"] = bool((followup.get("result") or {}).get("isError"))
            except TimeoutError:
                summary["followup"] = "timeout"

        time.sleep(1)
        summary["wchan"] = _proc_value(proc.pid, "wchan")
        status = _proc_value(proc.pid, "status")
        summary["state"] = next(
            (line for line in status.splitlines() if line.startswith("State:")),
            "",
        )
        summary["socket_rows"] = _socket_rows(proc.pid)
        summary["send_q"] = _send_queue_bytes(summary["socket_rows"])  # type: ignore[arg-type]
        log_lines = _tail(logs / "server.log")
        summary["server_log_files"] = sorted(p.name for p in logs.iterdir())
        summary["server_log_activity"] = _summarize_log(log_lines)
        summary["server_processed_followup"] = any(
            "get_system_information" in line and "TOOL_COMPLETE" in line for line in log_lines
        )
        summary["server_stderr_tail"] = _tail(stderr_path, 20)

        wchan = str(summary["wchan"])
        blocked = any(marker in wchan for marker in ("sock", "unix", "send", "tcp"))
        send_q = int(summary["send_q"])  # type: ignore[arg-type]
        summary["blocked_in_socket_send"] = blocked or send_q > 0

        if args.mode == "partial":
            exit_code = 0 if summary["blocked_in_socket_send"] else 1
        else:
            exit_code = 0 if summary["followup"] == "received" else 1
    finally:
        proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        parent_sock.close()
        stub.shutdown()
        stderr_file.close()

    summary_path = out / "summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    print(json.dumps(summary, indent=2, sort_keys=True))
    print(f"\nEvidence: {out}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
