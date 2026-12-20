#!/usr/bin/env python3
"""End-to-end tests for api2mcp: spec->tools mapping, $ref resolution, and a full
MCP round-trip (initialize / tools/list / tools/call) driven against a real local
HTTP server standing in for the target API. Pure stdlib; run: python test_api2mcp.py"""
import io
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import api2mcp  # noqa: E402

SPEC = json.load(open(os.path.join(os.path.dirname(__file__), "examples", "widgets.json"), encoding="utf-8"))


# ------------------------------------------------------------- a stand-in API
class _Handler(BaseHTTPRequestHandler):
    log = None  # set per-server

    def _record(self, body=None):
        type(self).log.append({
            "method": self.command, "path": self.path,
            "auth": self.headers.get("Authorization"),
            "ctype": self.headers.get("Content-Type"), "body": body,
        })

    def _json(self, code, obj):
        payload = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self._record()
        if self.path.startswith("/widgets/"):
            wid = self.path.rsplit("/", 1)[-1]
            if wid == "missing":
                return self._json(404, {"error": "not found"})
            return self._json(200, {"id": wid, "name": "gizmo"})
        return self._json(200, {"widgets": [], "path": self.path})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n).decode() if n else ""
        self._record(body)
        return self._json(201, {"created": json.loads(body) if body else None})

    def log_message(self, *a):  # silence
        pass


def start_api():
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    _Handler.log = []
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", _Handler.log


# ----------------------------------------------------------------- the tests
class TestMapping(unittest.TestCase):
    def test_tools_built(self):
        tools, bindings = api2mcp.build_tools(SPEC, "https://x")
        names = {t["name"] for t in tools}
        self.assertEqual(names, {"listwidgets", "createwidget", "getwidget"})
        self.assertEqual(len(tools), 3)

    def test_path_param_required(self):
        tools, _ = api2mcp.build_tools(SPEC, "https://x")
        get = next(t for t in tools if t["name"] == "getwidget")
        self.assertIn("id", get["inputSchema"]["properties"])
        self.assertIn("id", get["inputSchema"]["required"])

    def test_ref_resolved_into_body(self):
        tools, _ = api2mcp.build_tools(SPEC, "https://x")
        create = next(t for t in tools if t["name"] == "createwidget")
        body = create["inputSchema"]["properties"]["body"]
        self.assertEqual(body["type"], "object")
        self.assertIn("name", body["properties"])          # $ref expanded
        self.assertNotIn("$ref", json.dumps(body))          # no dangling refs
        self.assertIn("body", create["inputSchema"]["required"])

    def test_swagger2_base_url(self):
        sw = {"swagger": "2.0", "host": "api.test.com", "basePath": "/v2",
              "schemes": ["https"], "paths": {}}
        self.assertEqual(api2mcp._base_url(sw, None), "https://api.test.com/v2")


def drive(server, requests):
    """Feed JSON-RPC request dicts through an MCPServer, return the reply dicts."""
    inp = io.StringIO("".join(json.dumps(r) + "\n" for r in requests))
    out = io.StringIO()
    server.inp, server.out = inp, out
    server.serve_forever()
    return [json.loads(l) for l in out.getvalue().splitlines() if l.strip()]


class TestRoundTrip(unittest.TestCase):
    def setUp(self):
        self.srv, self.base, self.log = start_api()
        tools, bindings = api2mcp.build_tools(SPEC, self.base)
        caller = api2mcp.ApiCaller(self.base, bindings,
                                   auth_header="Authorization", auth_value="Bearer TESTTOKEN")
        self.server = api2mcp.MCPServer("widgets", tools, caller)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def test_initialize_and_list(self):
        replies = drive(self.server, [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ])
        self.assertEqual(replies[0]["result"]["protocolVersion"], api2mcp.MCP_PROTOCOL)
        # the notification produced no reply, so list is the 2nd message
        self.assertEqual(len(replies), 2)
        listed = replies[1]["result"]["tools"]
        self.assertEqual(len(listed), 3)

    def test_call_get_with_path_param(self):
        replies = drive(self.server, [
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "getwidget", "arguments": {"id": "abc"}}},
        ])
        text = replies[0]["result"]["content"][0]["text"]
        self.assertIn("HTTP 200", text)
        self.assertIn("gizmo", text)
        self.assertFalse(replies[0]["result"].get("isError"))
        last = self.log[-1]
        self.assertEqual(last["method"], "GET")
        self.assertEqual(last["path"], "/widgets/abc")
        self.assertEqual(last["auth"], "Bearer TESTTOKEN")   # auth injected

    def test_call_get_with_query(self):
        drive(self.server, [
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
             "params": {"name": "listwidgets", "arguments": {"limit": 5}}},
        ])
        self.assertEqual(self.log[-1]["path"], "/widgets?limit=5")

    def test_call_post_with_body(self):
        replies = drive(self.server, [
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
             "params": {"name": "createwidget", "arguments": {"body": {"name": "bolt", "color": "red"}}}},
        ])
        self.assertIn("HTTP 201", replies[0]["result"]["content"][0]["text"])
        last = self.log[-1]
        self.assertEqual(last["method"], "POST")
        self.assertEqual(last["ctype"], "application/json")
        self.assertEqual(json.loads(last["body"]), {"name": "bolt", "color": "red"})

    def test_missing_path_param_is_tool_error(self):
        replies = drive(self.server, [
            {"jsonrpc": "2.0", "id": 8, "method": "tools/call",
             "params": {"name": "getwidget", "arguments": {}}},
        ])
        self.assertTrue(replies[0]["result"]["isError"])
        self.assertIn("missing required path parameter", replies[0]["result"]["content"][0]["text"])

    def test_upstream_404_passed_through(self):
        replies = drive(self.server, [
            {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
             "params": {"name": "getwidget", "arguments": {"id": "missing"}}},
        ])
        res = replies[0]["result"]
        self.assertTrue(res["isError"])
        self.assertIn("HTTP 404", res["content"][0]["text"])

    def test_unknown_tool(self):
        replies = drive(self.server, [
            {"jsonrpc": "2.0", "id": 10, "method": "tools/call",
             "params": {"name": "nope", "arguments": {}}},
        ])
        self.assertEqual(replies[0]["error"]["code"], -32602)

    def test_unknown_method(self):
        replies = drive(self.server, [
            {"jsonrpc": "2.0", "id": 11, "method": "bananas"},
        ])
        self.assertEqual(replies[0]["error"]["code"], -32601)


class TestEmit(unittest.TestCase):
    def test_emit_is_valid_python(self):
        import argparse
        args = argparse.Namespace(spec=os.path.join(os.path.dirname(__file__), "examples", "widgets.json"),
                                  base_url=None, name=None, auth_header="Authorization",
                                  auth_env="WIDGETS_TOKEN", auth_prefix="Bearer ", out="-")
        buf = io.StringIO()
        old = sys.stdout
        sys.stdout = buf
        try:
            api2mcp.cmd_emit(args)
        finally:
            sys.stdout = old
        code = buf.getvalue()
        compile(code, "emitted.py", "exec")   # must be syntactically valid
        self.assertIn("def main()", code)
        self.assertIn("api.example.com/v1", code)
        self.assertNotIn("TESTTOKEN", code)    # secrets never inlined

        # exec the emitted module and drive a real handshake through it: this
        # catches runtime breakage (e.g. JSON false/true embedded as bare names)
        # that compile() alone does not, since those are valid identifiers.
        # __file__/__name__ exist when the emitted file runs for real; supply
        # them here, and a non-__main__ name so main() does not auto-start.
        ns = {"__file__": os.path.join(os.path.dirname(__file__), "emitted.py"),
              "__name__": "emitted"}
        exec(code, ns)
        server = api2mcp.MCPServer(
            "widgets", ns["TOOLS"],
            api2mcp.ApiCaller(ns["BASE_URL"], ns["BINDINGS"]))
        replies = drive(server, [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ])
        self.assertEqual(replies[0]["result"]["protocolVersion"], api2mcp.MCP_PROTOCOL)
        self.assertEqual({t["name"] for t in replies[1]["result"]["tools"]},
                         {"listwidgets", "createwidget", "getwidget"})


import argparse
import tempfile

# ---- a second, richer fixture exercising v0.2 features --------------------
FORM_SPEC = {
    "openapi": "3.0.0",
    "info": {"title": "Shop API", "version": "1"},
    "servers": [{"url": "https://shop.example/api"}],
    "components": {"securitySchemes": {
        "key": {"type": "apiKey", "in": "query", "name": "api_key"}}},
    "paths": {
        "/login": {"post": {"operationId": "login", "tags": ["Auth"], "requestBody": {
            "required": True, "content": {"application/x-www-form-urlencoded": {
                "schema": {"type": "object", "properties": {
                    "user": {"type": "string"}, "pass": {"type": "string"}}}}}}}},
        "/items": {
            "get": {"operationId": "listItems", "tags": ["Catalog"],
                    "parameters": [{"name": "q", "in": "query", "schema": {"type": "string"}}]},
            "post": {"operationId": "addItem", "tags": ["Catalog"], "requestBody": {
                "content": {"application/json": {"schema": {"type": "object",
                            "properties": {"name": {"type": "string"}}}}}}}},
        "/ping": {"get": {"operationId": "ping", "tags": ["Health"]}},
        "/big": {"get": {"operationId": "big"}},
    },
}


class _Rec(BaseHTTPRequestHandler):
    log = None

    def _emit(self, code, obj=None, raw=None):
        payload = raw if raw is not None else json.dumps(obj or {}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _rec(self, body=None):
        type(self).log.append({
            "method": self.command, "path": self.path,
            "ctype": self.headers.get("Content-Type"),
            "xtest": self.headers.get("X-Test"), "body": body})

    def do_GET(self):
        self._rec()
        if self.path.startswith("/big"):
            return self._emit(200, raw=b"A" * 500)
        return self._emit(200, {"ok": True, "path": self.path})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n).decode() if n else ""
        self._rec(body)
        return self._emit(201, {"got": body})

    def log_message(self, *a):
        pass


def start_rec():
    srv = HTTPServer(("127.0.0.1", 0), _Rec)
    _Rec.log = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", _Rec.log


def make_ns(**kw):
    base = dict(spec=None, base_url="https://x", name=None, auth_header=None,
                auth_query=None, auth_env=None, auth_prefix="", header=None,
                include=None, exclude=None, methods=None, tag=None,
                max_tools=None, max_response_bytes=0, out="-", json=False)
    base.update(kw)
    return argparse.Namespace(**base)


class TestSelection(unittest.TestCase):
    def names(self, **kw):
        tools, _ = api2mcp.build_tools(FORM_SPEC, "https://x", **kw)
        return {t["name"] for t in tools}

    def test_no_filter(self):
        self.assertEqual(self.names(), {"login", "listitems", "additem", "ping", "big"})

    def test_methods_filter(self):
        self.assertEqual(self.names(methods=["get"]), {"listitems", "ping", "big"})

    def test_tag_filter(self):
        self.assertEqual(self.names(tags=["Catalog"]), {"listitems", "additem"})

    def test_include_by_name(self):
        self.assertEqual(self.names(include=["^ping$"]), {"ping"})

    def test_exclude_by_path(self):
        self.assertEqual(self.names(exclude=["/items"]), {"login", "ping", "big"})

    def test_max_tools_cap(self):
        tools, caller = api2mcp._make_caller(FORM_SPEC, make_ns(max_tools=2))
        self.assertEqual(len(tools), 2)
        self.assertEqual(len(caller.bindings), 2)


class TestV2Calls(unittest.TestCase):
    def setUp(self):
        self.srv, self.base, self.log = start_rec()
        self.tools, self.bindings = api2mcp.build_tools(FORM_SPEC, self.base)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def caller(self, **kw):
        return api2mcp.ApiCaller(self.base, self.bindings, **kw)

    def test_form_body_urlencoded(self):
        self.caller().call("login", {"body": {"user": "a", "pass": "b"}})
        last = self.log[-1]
        self.assertEqual(last["ctype"], "application/x-www-form-urlencoded")
        self.assertIn("user=a", last["body"])
        self.assertIn("pass=b", last["body"])

    def test_json_body_still_json(self):
        self.caller().call("additem", {"body": {"name": "x"}})
        self.assertEqual(self.log[-1]["ctype"], "application/json")
        self.assertEqual(json.loads(self.log[-1]["body"]), {"name": "x"})

    def test_auth_in_query(self):
        self.caller(auth_query="api_key", auth_value="SECRET").call("ping", {})
        self.assertIn("api_key=SECRET", self.log[-1]["path"])

    def test_extra_static_header(self):
        self.caller(extra_headers={"X-Test": "yes"}).call("ping", {})
        self.assertEqual(self.log[-1]["xtest"], "yes")

    def test_response_truncation(self):
        res = self.caller(max_response_bytes=10).call("big", {})
        self.assertIn("truncated", res["body"])
        self.assertTrue(res["body"].startswith("AAAAAAAAAA"))


class TestDoctorAndHelpers(unittest.TestCase):
    def test_auth_hint_query_apikey(self):
        hint = api2mcp._auth_hint(FORM_SPEC)
        self.assertIn("api_key", hint)
        self.assertIn("query", hint)

    def test_parse_headers(self):
        self.assertEqual(api2mcp._parse_headers(["X-Id: 7", "A:b", "bad"]),
                         {"X-Id": "7", "A": "b"})

    def test_doctor_smoke(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(FORM_SPEC, f)
            path = f.name
        buf, old = io.StringIO(), sys.stdout
        sys.stdout = buf
        try:
            api2mcp.cmd_doctor(make_ns(spec=path, base_url=None))
        finally:
            sys.stdout = old
            os.unlink(path)
        out = buf.getvalue()
        self.assertIn("operations: 5", out)
        self.assertIn("tools:", out)
        self.assertIn("form-urlencoded", out)
        self.assertIn("agentproofchain.com/audit", out)

    def test_emit_carries_audit_link(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(FORM_SPEC, f)
            path = f.name
        buf, old = io.StringIO(), sys.stdout
        sys.stdout = buf
        try:
            api2mcp.cmd_emit(make_ns(spec=path, out="-"))
        finally:
            sys.stdout = old
            os.unlink(path)
        code = buf.getvalue()
        self.assertIn("agentproofchain.com/audit", code)
        self.assertIn("from api2mcp import ApiCaller, MCPServer", code)


if __name__ == "__main__":
    unittest.main(verbosity=2)
