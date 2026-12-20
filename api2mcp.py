#!/usr/bin/env python3
"""
api2mcp — turn any HTTP API into an MCP server.

Point it at an OpenAPI / Swagger spec and it exposes every operation as an MCP
tool over stdio (JSON-RPC 2.0), proxying each call to the real API. No codegen
step to babysit, no framework: one pure-standard-library file.

    # run the API straight as an MCP server (stdio)
    python api2mcp.py serve openapi.json --base-url https://api.example.com \
        --auth-header Authorization --auth-env API_TOKEN --auth-prefix "Bearer "

    # big API? pick what you expose
    python api2mcp.py serve openapi.json --tag Billing --methods get,post --max-tools 40

    # or freeze a standalone server file you can ship
    python api2mcp.py emit openapi.json -o example_mcp.py

    # inspect what tools it would expose, no server
    python api2mcp.py tools openapi.json

    # sanity-check a spec before wiring it up
    python api2mcp.py doctor openapi.json --base-url https://api.example.com

The "one prompt" story: hand the lines above (plus your spec URL) to any coding
agent and it wires the server into a client. A natural-language spec can be
turned into OpenAPI by an LLM first; api2mcp owns the deterministic, testable
half — spec -> working MCP server.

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

VERSION = "0.2.1"
AUDIT_URL = "https://agentproofchain.com/audit/"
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


def _matches_any(patterns, *candidates) -> bool:
    """True if any regex in `patterns` matches any of the given candidate strings."""
    for pat in patterns:
        try:
            rx = re.compile(pat)
        except re.error:
            rx = re.compile(re.escape(pat))
        if any(c and rx.search(c) for c in candidates):
            return True
    return False


def build_tools(spec: dict, base_url: str | None = None, *,
                include=None, exclude=None, methods=None, tags=None) -> tuple[list, dict]:
    """Return (mcp_tools, bindings). mcp_tools is the tools/list payload;
    bindings[name] carries what tools/call needs to make the HTTP request.

    Optional selectors narrow what is exposed (all default to no filtering):
      include  - list of regexes; keep a tool only if its name or path matches one
      exclude  - list of regexes; drop a tool whose name or path matches one
      methods  - iterable of HTTP methods (lowercased) to include, e.g. ["get","post"]
      tags     - iterable of OpenAPI tags; keep only operations carrying one of them
    """
    paths = spec.get("paths") or {}
    allowed = {m.strip().lower() for m in methods if m and m.strip()} if methods else None
    want_tags = {t for t in (tags or []) if t}
    include = [p for p in (include or []) if p]
    exclude = [p for p in (exclude or []) if p]
    used: set = set()
    tools, bindings = [], {}

    for path, item in paths.items():
        if not isinstance(item, dict):
            continue
        shared_params = item.get("parameters", [])
        for method in HTTP_METHODS:
            if allowed is not None and method not in allowed:
                continue
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            op = resolve_ref(spec, op)
            if want_tags and not (want_tags & set(op.get("tags") or [])):
                continue
            name = _tool_name(method, path, op, used)
            if (include and not _matches_any(include, name, path)) or \
               (exclude and _matches_any(exclude, name, path)):
                used.discard(name)  # release the name we tentatively reserved
                continue
            params = (shared_params or []) + (op.get("parameters") or [])
            params = [resolve_ref(spec, p) for p in params]

            props: dict = {}
            required: list = []
            binding = {"method": method.upper(), "path": path,
                       "path_params": [], "query_params": [], "header_params": [],
                       "has_body": False, "body_kind": None}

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
                form_schema = (content.get("application/x-www-form-urlencoded") or {}).get("schema")
                chosen, kind = (json_schema, "json") if json_schema is not None else \
                               ((form_schema, "form") if form_schema is not None else (None, None))
                if chosen is not None:
                    props["body"] = resolve_ref(spec, chosen)
                    binding["has_body"] = True
                    binding["body_kind"] = kind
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
                 auth_header=None, auth_value=None, auth_query=None,
                 extra_headers=None, max_response_bytes=0):
        self.base_url = base_url.rstrip("/")
        self.bindings = bindings
        self.timeout = timeout
        self.auth_header = auth_header
        self.auth_value = auth_value
        self.auth_query = auth_query
        self.extra_headers = extra_headers or {}
        self.max_response_bytes = max_response_bytes or 0

    def _cap(self, body: str) -> str:
        if self.max_response_bytes and len(body) > self.max_response_bytes:
            return body[:self.max_response_bytes] + \
                f"\n...[truncated by api2mcp: {len(body)} bytes total, limit {self.max_response_bytes}]"
        return body

    def call(self, name: str, args: dict) -> dict:
        b = self.bindings[name]
        path = b["path"]
        for p in b["path_params"]:
            if p not in args:
                raise ValueError(f"missing required path parameter '{p}'")
            path = path.replace("{%s}" % p, urllib.parse.quote(str(args[p]), safe=""))
        url = self.base_url + path

        query = [(q, args[q]) for q in b["query_params"] if q in args and args[q] is not None]
        if self.auth_query and self.auth_value:
            query.append((self.auth_query, self.auth_value))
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
            if b.get("body_kind") == "form" and isinstance(args["body"], dict):
                data = urllib.parse.urlencode(args["body"], doseq=True).encode("utf-8")
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            else:
                data = json.dumps(args["body"]).encode("utf-8")
                headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, method=b["method"], headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return {"status": r.status, "body": self._cap(r.read().decode("utf-8", "replace"))}
        except urllib.error.HTTPError as e:
            return {"status": e.code, "body": self._cap(e.read().decode("utf-8", "replace")), "error": True}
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
    env = getattr(args, "auth_env", None)
    if not env:
        return None
    raw = os.environ.get(env)
    if raw is None:
        sys.stderr.write(f"api2mcp: auth env var {env} is not set\n")
        return None
    prefix = getattr(args, "auth_prefix", "") or ""
    return f"{prefix}{raw}" if prefix else raw


def _parse_headers(items) -> dict:
    """Turn ['K: V', 'X-Id:7'] into {'K':'V','X-Id':'7'}. Bad entries are skipped with a warning."""
    out: dict = {}
    for it in items or []:
        if ":" not in it:
            sys.stderr.write(f"api2mcp: ignoring --header without ':' -> {it!r}\n")
            continue
        k, v = it.split(":", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def _auth_hint(spec: dict) -> str | None:
    """If the spec declares a security scheme and the user gave no auth flag,
    return a one-line hint about which flag to use. Best effort, never fatal."""
    schemes = (spec.get("components") or {}).get("securitySchemes") \
        or spec.get("securityDefinitions") or {}
    for nm, s in schemes.items() if isinstance(schemes, dict) else []:
        if not isinstance(s, dict):
            continue
        typ = (s.get("type") or "").lower()
        if typ == "apikey":
            loc, pname = s.get("in"), s.get("name", "api_key")
            if loc == "query":
                return f"spec wants API key '{pname}' in query: --auth-query {pname} --auth-env KEY"
            return f"spec wants API key header '{pname}': --auth-header {pname} --auth-env KEY"
        if typ in ("http", "basic") and (s.get("scheme", "").lower() == "bearer" or typ == "basic"):
            kind = "Bearer " if s.get("scheme", "").lower() == "bearer" else ""
            return f"spec wants HTTP {s.get('scheme', typ)} auth: " \
                   f'--auth-header Authorization --auth-env TOKEN --auth-prefix "{kind}"'
        if typ == "oauth2":
            return "spec uses OAuth2; obtain a token out of band, then --auth-header Authorization --auth-env TOKEN --auth-prefix \"Bearer \""
    return None


def _opts(args) -> dict:
    """Pull optional selector/transport flags off args with safe defaults (so an
    old-style argparse.Namespace without the newer flags still works)."""
    methods = getattr(args, "methods", None)
    return {
        "include": getattr(args, "include", None),
        "exclude": getattr(args, "exclude", None),
        "methods": [m for m in methods.split(",")] if methods else None,
        "tags": getattr(args, "tag", None),
        "headers": _parse_headers(getattr(args, "header", None)),
        "auth_query": getattr(args, "auth_query", None),
        "max_response_bytes": getattr(args, "max_response_bytes", 0) or 0,
        "max_tools": getattr(args, "max_tools", None),
    }


def _make_caller(spec, args) -> tuple[list, ApiCaller]:
    base = _base_url(spec, getattr(args, "base_url", None))
    if not base:
        raise SystemExit("api2mcp: no base URL in the spec; pass --base-url https://api.example.com")
    o = _opts(args)
    tools, bindings = build_tools(spec, base, include=o["include"], exclude=o["exclude"],
                                  methods=o["methods"], tags=o["tags"])
    if o["max_tools"] and len(tools) > o["max_tools"]:
        sys.stderr.write(f"api2mcp: {len(tools)} tools matched; keeping the first {o['max_tools']} "
                         f"(narrow with --include/--tag/--methods)\n")
        keep = {t["name"] for t in tools[:o["max_tools"]]}
        tools = [t for t in tools if t["name"] in keep]
        bindings = {n: b for n, b in bindings.items() if n in keep}

    auth_header = getattr(args, "auth_header", None)
    auth_val = _auth_value(args)
    if not auth_header and not o["auth_query"] and not auth_val:
        hint = _auth_hint(spec)
        if hint:
            sys.stderr.write(f"api2mcp: no auth flag given, but {hint}\n")

    caller = ApiCaller(base, bindings, auth_header=auth_header, auth_value=auth_val,
                       auth_query=o["auth_query"], extra_headers=o["headers"],
                       max_response_bytes=o["max_response_bytes"])
    return tools, caller


def _server_name(spec, args) -> str:
    if getattr(args, "name", None):
        return args.name
    title = (spec.get("info") or {}).get("title") or "api"
    return re.sub(r"[^A-Za-z0-9_-]+", "-", title).strip("-").lower() or "api"


# --------------------------------------------------------------------- emit
EMIT_TEMPLATE = '''#!/usr/bin/env python3
"""MCP server for {server_name}, generated by api2mcp {version}. Stdio JSON-RPC.
Audit this server free (HTTPS, auth, input validation, logging, errors): https://agentproofchain.com/audit/"""
import os, sys, json
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from api2mcp import ApiCaller, MCPServer

SERVER_NAME = {server_name!r}
BASE_URL = {base_url!r}
TOOLS = json.loads({tools_json!r})
BINDINGS = json.loads({bindings_json!r})
AUTH_HEADER = {auth_header!r}
AUTH_QUERY = {auth_query!r}
AUTH_ENV = {auth_env!r}
AUTH_PREFIX = {auth_prefix!r}
EXTRA_HEADERS = json.loads({extra_headers_json!r})
MAX_RESPONSE_BYTES = {max_response_bytes!r}


def main():
    val = None
    if AUTH_ENV and os.environ.get(AUTH_ENV):
        val = (AUTH_PREFIX or "") + os.environ[AUTH_ENV]
    caller = ApiCaller(BASE_URL, BINDINGS, auth_header=AUTH_HEADER, auth_value=val,
                       auth_query=AUTH_QUERY, extra_headers=EXTRA_HEADERS,
                       max_response_bytes=MAX_RESPONSE_BYTES)
    MCPServer(SERVER_NAME, TOOLS, caller).serve_forever()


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
        auth_header=getattr(args, "auth_header", None),
        auth_query=getattr(args, "auth_query", None),
        auth_env=getattr(args, "auth_env", None),
        auth_prefix=getattr(args, "auth_prefix", ""),
        extra_headers_json=json.dumps(caller.extra_headers),
        max_response_bytes=caller.max_response_bytes,
    )
    out = getattr(args, "out", "-")
    if out and out != "-":
        with open(out, "w", encoding="utf-8", newline="\n") as f:
            f.write(code)
        print(f"wrote {out}  ({len(tools)} tools, base {caller.base_url})", file=sys.stderr)
        print(f"  audit this server free: {AUDIT_URL}", file=sys.stderr)
    else:
        sys.stdout.write(code)
        print(f"audit this server free: {AUDIT_URL}", file=sys.stderr)


def cmd_tools(args):
    spec = load_spec(args.spec)
    tools, caller = _make_caller(spec, args)
    if getattr(args, "json", False):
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


def cmd_doctor(args):
    """Sanity-check a spec: what it is, its base URL, how many operations and
    tools, request-body kinds, and an auth hint. No server, no API calls."""
    spec = load_spec(args.spec)
    info = spec.get("info") or {}
    kind = ("OpenAPI " + str(spec["openapi"])) if spec.get("openapi") else \
           (("Swagger " + str(spec["swagger"])) if spec.get("swagger") else "unknown spec type")
    paths = spec.get("paths") or {}
    n_ops = sum(1 for _p, it in paths.items() if isinstance(it, dict)
                for m in HTTP_METHODS if isinstance(it.get(m), dict))
    base = _base_url(spec, getattr(args, "base_url", None))
    print(f"api2mcp doctor {VERSION}")
    print(f"  spec:        {kind}  -  {info.get('title', '(no title)')} v{info.get('version', '?')}")
    print(f"  base URL:    {base or '(none — pass --base-url)'}")
    print(f"  paths:       {len(paths)}   operations: {n_ops}")
    if not base:
        print("  ! no base URL; serve/emit/tools will refuse until --base-url is given")
        hint = _auth_hint(spec)
        if hint:
            print(f"  auth:        {hint}")
        return
    tools, caller = _make_caller(spec, args)
    jsons = sum(1 for b in caller.bindings.values() if b.get("body_kind") == "json")
    forms = sum(1 for b in caller.bindings.values() if b.get("body_kind") == "form")
    print(f"  tools:       {len(tools)}  exposed (of {n_ops} operations, after any filters)")
    print(f"  bodies:      {jsons} json, {forms} form-urlencoded")
    hint = _auth_hint(spec)
    print(f"  auth:        {hint or 'no security scheme declared in the spec'}")
    if tools:
        print("  sample:      " + ", ".join(t["name"] for t in tools[:6]) + (" ..." if len(tools) > 6 else ""))
    print(f"  audit:       audit this server free -> {AUDIT_URL}")


def build_parser():
    p = argparse.ArgumentParser(prog="api2mcp", description="Turn any HTTP API into an MCP server.")
    p.add_argument("--version", action="version", version=f"api2mcp {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(sp):
        sp.add_argument("spec", help="OpenAPI/Swagger spec: file path or URL")
        sp.add_argument("--base-url", help="override the API base URL")
        sp.add_argument("--name", help="MCP server name (default: from spec title)")
        sp.add_argument("--auth-header", help="header name for auth, e.g. Authorization")
        sp.add_argument("--auth-query", help="query-param name for auth (API key in the URL)")
        sp.add_argument("--auth-env", help="env var holding the auth value (never inlined)")
        sp.add_argument("--auth-prefix", default="", help='prefix for the value, e.g. "Bearer "')
        sp.add_argument("--header", action="append", metavar="'K: V'",
                        help="extra static header to send on every call (repeatable)")
        sp.add_argument("--include", action="append", metavar="REGEX",
                        help="expose only tools whose name or path matches (repeatable)")
        sp.add_argument("--exclude", action="append", metavar="REGEX",
                        help="drop tools whose name or path matches (repeatable)")
        sp.add_argument("--methods", help="comma list of HTTP methods to include, e.g. get,post")
        sp.add_argument("--tag", action="append",
                        help="expose only operations carrying this OpenAPI tag (repeatable)")
        sp.add_argument("--max-tools", type=int, help="cap the number of tools exposed")
        sp.add_argument("--max-response-bytes", type=int, default=0,
                        help="truncate response bodies longer than N (0 = no limit)")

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

    sp = sub.add_parser("doctor", help="sanity-check a spec (no server, no API calls)")
    add_common(sp)
    sp.set_defaults(func=cmd_doctor)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
