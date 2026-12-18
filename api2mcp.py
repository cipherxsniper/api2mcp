#!/usr/bin/env python3
"""
api2mcp — turn any HTTP API into an MCP server.

Point it at an OpenAPI / Swagger spec and it exposes every operation as an MCP
tool over stdio (JSON-RPC 2.0), proxying each call to the real API. No codegen
step to babysit, no framework: one pure-standard-library file.

    # run the API straight as an MCP server (stdio)
    python api2mcp.py serve openapi.json --base-url https://api.example.com \
        --auth-header Authorization --auth-env API_TOKEN --auth-prefix "Bearer "

    # or freeze a standalone server file you can ship
    python api2mcp.py emit openapi.json -o example_mcp.py

    # inspect what tools it would expose, no server
    python api2mcp.py tools openapi.json

The "one prompt" story: hand the three lines above (plus your spec URL) to any
coding agent and it wires the server into a client. A natural-language spec can
be turned into OpenAPI by an LLM first; api2mcp owns the deterministic,
testable half — spec -> working MCP server.

MIT licensed. Pure stdlib (json + urllib). YAML specs work if PyYAML is present.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

VERSION = "0.1.0"
MCP_PROTOCOL = "2024-11-05"
HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")


# --------------------------------------------------------------------- spec IO
def load_spec(path_or_url: str) -> dict:
    """Load an OpenAPI/Swagger spec from a file path or URL. JSON always; YAML if PyYAML is installed."""
    if re.match(r"^https?://", path_or_url):
        with urllib.request.urlopen(path_or_url, timeout=30) as r:
            raw = r.read().decode("utf-8")
    else:
        with open(path_or_url, encoding="utf-8") as f:
            raw = f.read()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        try:
            import yaml  # optional
        except ImportError:
            raise SystemExit(
                "api2mcp: this spec is not JSON and PyYAML is not installed.\n"
                "  Install it (pip install pyyaml) or convert the spec to JSON."
            )
        data = yaml.safe_load(raw)
        if not isinstance(data, dict):
            raise SystemExit("api2mcp: spec did not parse to an object.")
        return data


def resolve_ref(spec: dict, node, _seen=None):
    """Resolve local $ref ('#/components/...') recursively. Non-local refs are left as-is."""
    _seen = _seen or set()
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/"):
            if ref in _seen:  # cycle guard
                return {}
            target = spec
            for part in ref[2:].split("/"):
                part = part.replace("~1", "/").replace("~0", "~")
                if not isinstance(target, dict) or part not in target:
                    return {}
                target = target[part]
            return resolve_ref(spec, target, _seen | {ref})
        return {k: resolve_ref(spec, v, _seen) for k, v in node.items() if k != "$ref"}
    if isinstance(node, list):
        return [resolve_ref(spec, v, _seen) for v in node]
    return node


# ---------------------------------------------------------------- tool mapping
def _tool_name(method: str, path: str, op: dict, used: set) -> str:
    raw = op.get("operationId") or f"{method}_{path}"
    name = re.sub(r"[^A-Za-z0-9_]+", "_", raw).strip("_").lower() or "op"
    name = name[:64]
    base, i = name, 2
    while name in used:  # keep names unique
        name = f"{base}_{i}"
        i += 1
    used.add(name)
    return name


def _base_url(spec: dict, override: str | None) -> str:
    if override:
        return override.rstrip("/")
    servers = spec.get("servers")
    if isinstance(servers, list) and servers and isinstance(servers[0], dict):
        return str(servers[0].get("url", "")).rstrip("/")
    # Swagger 2.0
    host, base = spec.get("host"), spec.get("basePath", "")
    if host:
        scheme = (spec.get("schemes") or ["https"])[0]
        return f"{scheme}://{host}{base}".rstrip("/")
    return ""


def build_tools(spec: dict, base_url: str | None = None) -> tuple[list, dict]:
    """Return (mcp_tools, bindings). mcp_tools is the tools/list payload;
    bindings[name] carries what tools/call needs to make the HTTP request."""
    paths = spec.get("paths") or {}
    used: set = set()
    tools, bindings = [], {}

    for path, item in paths.items():
        if not isinstance(item, dict):
            continue
        shared_params = item.get("parameters", [])
        for method in HTTP_METHODS:
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            op = resolve_ref(spec, op)
            name = _tool_name(method, path, op, used)
            params = (shared_params or []) + (op.get("parameters") or [])
            params = [resolve_ref(spec, p) for p in params]

            props: dict = {}
            required: list = []
            binding = {"method": method.upper(), "path": path,
                       "path_params": [], "query_params": [], "header_params": [], "has_body": False}

            for p in params:
                pname, loc = p.get("name"), p.get("in")
                if not pname or loc not in ("path", "query", "header"):
                    continue
                schema = p.get("schema") or {"type": p.get("type", "string")}
                props[pname] = {k: v for k, v in schema.items() if k in
                                ("type", "enum", "format", "items", "default", "minimum", "maximum")}
                props[pname].setdefault("type", "string")
                if p.get("description"):
                    props[pname]["description"] = p["description"]
                binding[f"{loc}_params"].append(pname)
                if p.get("required") or loc == "path":
                    required.append(pname)

            body = op.get("requestBody")
            if isinstance(body, dict):
                content = body.get("content", {})
                json_schema = (content.get("application/json") or {}).get("schema")
                if json_schema is not None:
                    props["body"] = resolve_ref(spec, json_schema)
                    binding["has_body"] = True
                    if body.get("required"):
                        required.append("body")

            desc = op.get("summary") or op.get("description") or f"{method.upper()} {path}"
            tools.append({
                "name": name,
                "description": desc.strip()[:1024],
                "inputSchema": {"type": "object", "properties": props,
                                "required": sorted(set(required))},
            })
            bindings[name] = binding

    return tools, bindings


# ------------------------------------------------------------- HTTP execution
class ApiCaller:
    def __init__(self, base_url: str, bindings: dict, *, timeout=30,
                 auth_header=None, auth_value=None, extra_headers=None):
        self.base_url = base_url.rstrip("/")
        self.bindings = bindings
        self.timeout = timeout
        self.auth_header = auth_header
        self.auth_value = auth_value
        self.extra_headers = extra_headers or {}

    def call(self, name: str, args: dict) -> dict:
        b = self.bindings[name]
        path = b["path"]
        for p in b["path_params"]:
            if p not in args:
                raise ValueError(f"missing required path parameter '{p}'")
            path = path.replace("{%s}" % p, urllib.parse.quote(str(args[p]), safe=""))
        url = self.base_url + path

        query = [(q, args[q]) for q in b["query_params"] if q in args and args[q] is not None]
        if query:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(query, doseq=True)

        headers = {"Accept": "application/json", "User-Agent": f"api2mcp/{VERSION}"}
        headers.update(self.extra_headers)
        for h in b["header_params"]:
            if h in args and args[h] is not None:
                headers[h] = str(args[h])
        if self.auth_header and self.auth_value:
            headers[self.auth_header] = self.auth_value

        data = None
        if b["has_body"] and "body" in args:
            data = json.dumps(args["body"]).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, method=b["method"], headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return {"status": r.status, "body": r.read().decode("utf-8", "replace")}
        except urllib.error.HTTPError as e:
            return {"status": e.code, "body": e.read().decode("utf-8", "replace"), "error": True}
        except urllib.error.URLError as e:
            return {"status": 0, "body": f"request failed: {e.reason}", "error": True}


# ----------------------------------------------------------- MCP stdio server
class MCPServer:
    """Minimal MCP server over stdio (JSON-RPC 2.0): initialize, tools/list, tools/call."""

    def __init__(self, server_name: str, tools: list, caller: ApiCaller,
                 instream=None, outstream=None):
        self.server_name = server_name
        self.tools = tools
        self.caller = caller
        self.inp = instream or sys.stdin
        self.out = outstream or sys.stdout

    def _send(self, obj):
        self.out.write(json.dumps(obj) + "\n")
        self.out.flush()

    def handle(self, msg: dict):
        mid = msg.get("id")
        method = msg.get("method")
        if method == "initialize":
            return self._result(mid, {
                "protocolVersion": MCP_PROTOCOL,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": self.server_name, "version": VERSION},
            })
        if method in ("notifications/initialized", "initialized"):
            return None  # notification, no reply
        if method == "ping":
            return self._result(mid, {})
        if method == "tools/list":
            return self._result(mid, {"tools": self.tools})
        if method == "tools/call":
            return self._tools_call(mid, msg.get("params") or {})
        if mid is not None:
            return self._error(mid, -32601, f"method not found: {method}")
        return None

    def _tools_call(self, mid, params):
        name = params.get("name")
        args = params.get("arguments") or {}
        if name not in self.caller.bindings:
            return self._error(mid, -32602, f"unknown tool: {name}")
        try:
            res = self.caller.call(name, args)
        except Exception as e:  # surface as a tool error, not a protocol crash
            return self._result(mid, {"content": [{"type": "text", "text": f"call failed: {e}"}],
                                      "isError": True})
        text = f"HTTP {res['status']}\n{res['body']}"
        return self._result(mid, {"content": [{"type": "text", "text": text}],
                                  "isError": bool(res.get("error"))})

    @staticmethod
    def _result(mid, result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    @staticmethod
    def _error(mid, code, message):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}

    def serve_forever(self):
        for line in self.inp:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                self._send(self._error(None, -32700, "parse error"))
                continue
            reply = self.handle(msg)
            if reply is not None:
                self._send(reply)


# --------------------------------------------------------------- auth wiring
def _auth_value(args) -> str | None:
    if not args.auth_env:
        return None
    raw = os.environ.get(args.auth_env)
    if raw is None:
        sys.stderr.write(f"api2mcp: auth env var {args.auth_env} is not set\n")
        return None
    return f"{args.auth_prefix}{raw}" if args.auth_prefix else raw


def _make_caller(spec, args) -> tuple[list, ApiCaller]:
    base = _base_url(spec, args.base_url)
    if not base:
        raise SystemExit("api2mcp: no base URL in the spec; pass --base-url https://api.example.com")
    tools, bindings = build_tools(spec, base)
    caller = ApiCaller(base, bindings,
                       auth_header=args.auth_header, auth_value=_auth_value(args))
    return tools, caller


def _server_name(spec, args) -> str:
    if args.name:
        return args.name
    title = (spec.get("info") or {}).get("title") or "api"
    return re.sub(r"[^A-Za-z0-9_-]+", "-", title).strip("-").lower() or "api"


# --------------------------------------------------------------------- emit
EMIT_TEMPLATE = '''#!/usr/bin/env python3
"""MCP server for {server_name}, generated by api2mcp {version}. Stdio JSON-RPC."""
import os, sys, json
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from api2mcp import ApiCaller, MCPServer

BASE_URL = {base_url!r}
TOOLS = json.loads({tools_json!r})
BINDINGS = json.loads({bindings_json!r})
AUTH_HEADER = {auth_header!r}
AUTH_ENV = {auth_env!r}
AUTH_PREFIX = {auth_prefix!r}


def main():
    val = None
    if AUTH_ENV and os.environ.get(AUTH_ENV):
        val = (AUTH_PREFIX or "") + os.environ[AUTH_ENV]
    caller = ApiCaller(BASE_URL, BINDINGS, auth_header=AUTH_HEADER, auth_value=val)
    MCPServer({server_name!r}, TOOLS, caller).serve_forever()


if __name__ == "__main__":
    main()
'''


def cmd_emit(args):
    spec = load_spec(args.spec)
    tools, caller = _make_caller(spec, args)
    name = _server_name(spec, args)
    code = EMIT_TEMPLATE.format(
        server_name=name, version=VERSION, base_url=caller.base_url,
        tools_json=json.dumps(tools), bindings_json=json.dumps(caller.bindings),
        auth_header=args.auth_header, auth_env=args.auth_env, auth_prefix=args.auth_prefix,
    )
    if args.out and args.out != "-":
        with open(args.out, "w", encoding="utf-8", newline="\n") as f:
            f.write(code)
        print(f"wrote {args.out}  ({len(tools)} tools, base {caller.base_url})", file=sys.stderr)
    else:
        sys.stdout.write(code)


def cmd_tools(args):
    spec = load_spec(args.spec)
    tools, caller = _make_caller(spec, args)
    if args.json:
        print(json.dumps(tools, indent=2))
        return
    print(f"# {_server_name(spec, args)} -> {len(tools)} MCP tools  (base {caller.base_url})")
    for t in tools:
        req = t["inputSchema"].get("required") or []
        keys = list(t["inputSchema"]["properties"].keys())
        print(f"  {t['name']}({', '.join(keys)})")
        if req:
            print(f"      required: {', '.join(req)}")
        print(f"      {t['description']}")


def cmd_serve(args):
    spec = load_spec(args.spec)
    tools, caller = _make_caller(spec, args)
    name = _server_name(spec, args)
    sys.stderr.write(f"api2mcp: serving {name} ({len(tools)} tools) -> {caller.base_url}\n")
    MCPServer(name, tools, caller).serve_forever()


def build_parser():
    p = argparse.ArgumentParser(prog="api2mcp", description="Turn any HTTP API into an MCP server.")
    p.add_argument("--version", action="version", version=f"api2mcp {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(sp):
        sp.add_argument("spec", help="OpenAPI/Swagger spec: file path or URL")
        sp.add_argument("--base-url", help="override the API base URL")
        sp.add_argument("--name", help="MCP server name (default: from spec title)")
        sp.add_argument("--auth-header", help="header name for auth, e.g. Authorization")
        sp.add_argument("--auth-env", help="env var holding the auth value (never inlined)")
        sp.add_argument("--auth-prefix", default="", help='prefix for the value, e.g. "Bearer "')

    sp = sub.add_parser("serve", help="run the API as an MCP server over stdio")
    add_common(sp)
    sp.set_defaults(func=cmd_serve)

    sp = sub.add_parser("emit", help="write a standalone MCP server file")
    add_common(sp)
    sp.add_argument("-o", "--out", default="-", help="output file (default: stdout)")
    sp.set_defaults(func=cmd_emit)

    sp = sub.add_parser("tools", help="list the MCP tools this spec would expose")
    add_common(sp)
    sp.add_argument("--json", action="store_true", help="print the tools/list payload as JSON")
    sp.set_defaults(func=cmd_tools)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
