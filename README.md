# api2mcp — turn any HTTP API into an MCP server

Point `api2mcp` at an OpenAPI / Swagger spec and it exposes **every operation as an
MCP tool** over stdio, proxying each call to the real API. One pure-standard-library
file. No codegen to babysit, no framework.

```bash
pip install api2mcp     # or just copy api2mcp.py — it's stdlib only
```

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

Secrets are **never inlined**. You name a header and an environment variable; api2mcp reads
the value at run time:

```bash
--auth-header Authorization --auth-env API_TOKEN --auth-prefix "Bearer "
# sends:  Authorization: Bearer <value of $API_TOKEN>
```

`emit` writes the header name and env var name into the file — never the secret.

## The emitted server

`api2mcp emit` writes a thin server that runs on the `api2mcp` runtime. Either
`pip install api2mcp`, or keep `api2mcp.py` next to the emitted file. All the spec data
(tools + request bindings) is frozen into the emitted file, so it needs no spec at run time.

## Scope (v0.1)

- OpenAPI 3.x and Swagger 2.0. JSON always; YAML if `PyYAML` is installed.
- JSON request bodies. One base URL per server (multi-server specs: pass `--base-url`).
- Auth via a single header from an env var (bearer, API-key header, etc.).
- Local `$ref` resolution (`#/components/...`); remote `$ref`s are left untouched.

Not yet: OAuth flows, `multipart`/form bodies, response-schema typing, cookie params.

## Develop

```bash
python test_api2mcp.py      # 13 tests, pure stdlib: mapping, $ref, full MCP round-trip, emit
```

MIT licensed.
