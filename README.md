# api2mcp — turn any HTTP API into an MCP server

Point `api2mcp` at an OpenAPI / Swagger spec and it exposes **every operation as an
MCP tool** over stdio, proxying each call to the real API. One pure-standard-library
file. No codegen to babysit, no framework.

```bash
pip install api2mcp-lite     # or just copy api2mcp.py — it's stdlib only
```

This installs the `api2mcp` command (also available as `api2mcp-lite`). The import
module is `api2mcp`. (The bare `api2mcp` name on PyPI is an unrelated project, so this
one-file pure-stdlib tool ships as **`api2mcp-lite`**.)

## One prompt

Hand this to any coding agent, with your spec URL:

> Run `api2mcp serve <spec-url> --base-url <api> --auth-header Authorization --auth-env TOKEN --auth-prefix "Bearer "` and wire it into my MCP client.

api2mcp owns the deterministic, testable half — **spec → working MCP server**. If you
only have a prose description of your API, have an LLM write the OpenAPI spec first, then
feed it here.

## Commands

```bash
# inspect the tools a spec would expose (no server, no network)
api2mcp tools openapi.json

# run the API as an MCP server over stdio
api2mcp serve openapi.json \
    --base-url https://api.example.com \
    --auth-header Authorization --auth-env API_TOKEN --auth-prefix "Bearer "

# freeze a standalone server file you can commit / ship
api2mcp emit openapi.json -o example_mcp.py

# sanity-check a spec before wiring it up (no server, no API calls)
api2mcp doctor openapi.json --base-url https://api.example.com
```

## Selecting tools (big APIs)

A 300-endpoint spec becomes 300 tools, which overwhelms most MCP clients. Narrow
what you expose — the same flags work on `serve`, `emit`, `tools`, and `doctor`:

```bash
--tag Billing --tag Users     # only operations carrying these OpenAPI tags
--methods get,post            # only these HTTP methods
--include '^user_'            # keep tools whose name or path matches a regex
--exclude '/internal'         # drop tools whose name or path matches a regex
--max-tools 40                # hard cap (keeps the first N that matched)
```

Other run-time knobs:

```bash
--header 'X-Api-Version: 2'   # extra static header on every call (repeatable)
--max-response-bytes 100000   # truncate huge response bodies (protects context)
```

Add the server to an MCP client (Claude Desktop / Ocean Code / any MCP host):

```json
{
  "mcpServers": {
    "example": {
      "command": "api2mcp",
      "args": ["serve", "https://api.example.com/openapi.json",
               "--auth-header", "Authorization", "--auth-env", "API_TOKEN", "--auth-prefix", "Bearer "],
      "env": { "API_TOKEN": "sk-..." }
    }
  }
}
```

## How tools are generated

| OpenAPI | becomes |
|---|---|
| each `path` + method (`get`/`post`/…) | one MCP tool (`operationId`, else `method_path`) |
| `path` / `query` / `header` parameters | tool input properties (path params are required) |
| `requestBody` (`application/json`) | a `body` property; local `$ref`s are resolved |
| `servers[0].url` (or Swagger `host`+`basePath`) | the base URL (override with `--base-url`) |

A `tools/call` substitutes path params, appends query params, sets headers, sends the JSON
body, makes the request, and returns `HTTP <status>` + the response body. Upstream 4xx/5xx
come back as a tool error (`isError: true`) rather than crashing the server.

## Auth

Secrets are **never inlined**. You name where the credential goes and an environment
variable; api2mcp reads the value at run time:

```bash
# as a header (bearer, API-key header, etc.)
--auth-header Authorization --auth-env API_TOKEN --auth-prefix "Bearer "
# sends:  Authorization: Bearer <value of $API_TOKEN>

# or as a query parameter (API key in the URL)
--auth-query api_key --auth-env API_TOKEN
# sends:  ...?api_key=<value of $API_TOKEN>
```

`doctor` reads the spec's declared security scheme and prints the exact flag to use.
`emit` writes the header/query name and env var name into the file — never the secret.

## The emitted server

`api2mcp emit` writes a thin server that runs on the `api2mcp` runtime. Either
`pip install api2mcp`, or keep `api2mcp.py` next to the emitted file. All the spec data
(tools + request bindings) is frozen into the emitted file, so it needs no spec at run time.

## Scope (v0.2)

- OpenAPI 3.x and Swagger 2.0. JSON always; YAML if `PyYAML` is installed.
- JSON **and** `application/x-www-form-urlencoded` request bodies.
- One base URL per server (multi-server specs: pass `--base-url`).
- Auth as a header **or** a query parameter, value from an env var (never inlined).
- Tool selection by tag / method / name-regex / path-regex, with a hard cap.
- Static extra headers and response-body truncation.
- Local `$ref` resolution (`#/components/...`); remote `$ref`s are left untouched.

Not yet: OAuth token flows (bring your own token), `multipart` bodies,
response-schema typing, cookie params.

## Develop

```bash
python test_api2mcp.py      # 27 tests, pure stdlib: mapping, $ref, filters, form/query/header
                            # auth, response truncation, doctor, full MCP round-trip, emit
```

## Audit the server you just built

api2mcp gives you an MCP server; it's worth knowing it's safe to point a client at.
**AgentProof** runs a free, read-only check of an MCP endpoint against five controls —
HTTPS, authentication, input validation, logging/audit trail, error handling — and
signs the result:

- Free mini-audit of your server: https://agentproofchain.com/audit/
- The public **MCP Security Index** — how 1,100+ live MCP servers scored:
  https://agentproofchain.com/leaderboard/

(Separate project, same author. No account or install needed for the free check.)

MIT licensed.
