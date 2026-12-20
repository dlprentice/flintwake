#!/usr/bin/env python3
"""Flintwake Engine CLI client for the Unix-socket MCP agent bridge (--mcp-socket)."""
from __future__ import annotations

import argparse
import json
import socket
import sys
from typing import Any


class FlintwakeMcpClient:
    def __init__(self, socket_path: str, timeout: float = 15.0) -> None:
        self.socket_path = socket_path
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self.buf = b""
        self.next_id = 0

    def connect(self) -> dict[str, Any]:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)
        init_resp = self.request(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "flintwake-agent-cli", "version": "0.1"},
            },
        )
        self.notify("notifications/initialized", {})
        return init_resp

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            finally:
                self.sock = None

    def _send_obj(self, obj: dict[str, Any]) -> None:
        assert self.sock is not None
        raw = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        self.sock.sendall(raw)

    def _recv_line(self) -> str:
        assert self.sock is not None
        while b"\n" not in self.buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("MCP socket closed by engine")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return line.decode("utf-8", errors="strict")

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send_obj(msg)

    def request_raw(self, method: str, params: dict[str, Any] | None = None) -> tuple[int, str, dict[str, Any]]:
        req_id = self.next_id
        self.next_id += 1
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        self._send_obj(msg)
        raw_line = self._recv_line()
        parsed = json.loads(raw_line)
        if not isinstance(parsed, dict) or parsed.get("jsonrpc") != "2.0":
            raise RuntimeError(f"Malformed JSON-RPC 2.0 response: {raw_line}")
        if parsed.get("id") != req_id:
            raise RuntimeError(f"Mismatched JSON-RPC response id {parsed.get('id')!r} (expected {req_id!r})")
        return req_id, raw_line, parsed

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        _, _, parsed = self.request_raw(method, params)
        if "error" in parsed:
            raise RuntimeError(f"RPC error {parsed['error']}")
        return parsed["result"]

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> tuple[dict[str, Any], bool, list[dict[str, Any]]]:
        res = self.request("tools/call", {"name": name, "arguments": arguments or {}})
        content = res.get("content", [])
        is_error = bool(res.get("isError", False))
        payload: dict[str, Any] = {}
        if content and content[0].get("type") == "text":
            payload = json.loads(content[0]["text"])
        return payload, is_error, content


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True, help="Path to Flintwake --mcp-socket Unix socket")
    parser.add_argument("--timeout", type=float, default=15.0)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tools", help="List available MCP tools")
    call_p = sub.add_parser("call", help="Call a tool by name with JSON arguments")
    call_p.add_argument("tool", help="Tool name (e.g. scene_info, node_set, capture_frame)")
    call_p.add_argument("args_json", nargs="?", default="{}", help="JSON object of arguments")
    args = parser.parse_args()

    client = FlintwakeMcpClient(args.socket, timeout=args.timeout)
    try:
        client.connect()
        if args.cmd == "tools":
            res = client.request("tools/list", {})
            print(json.dumps(res, indent=2))
            return 0
        tool_args = json.loads(args.args_json)
        payload, is_err, _ = client.call_tool(args.tool, tool_args)
        print(json.dumps(payload, indent=2))
        return 1 if is_err else 0
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
