# Changelog

All notable changes to api2mcp (published on PyPI as [`api2mcp-lite`](https://pypi.org/project/api2mcp-lite/)) are documented here. This project adheres to [Semantic Versioning](https://semver.org/).

## [0.2.1] - 2026-12-20

### Added
- Every emitted server file now carries a one-line header pointer to a free,
  read-only security audit (`https://agentproofchain.com/audit/`) — five standard
  controls (HTTPS, authentication, input validation, logging, error handling).
- `emit` and `doctor` print the same one-line audit pointer to stderr after a run,
  at the moment you've just built or inspected a server. Cosmetic only — it never
  touches the generated code, the stdout stream, or how the server runs.

## [0.2.0] - 2026-12-20

### Added
- **Tool selection** for large specs, on `serve`, `emit`, `tools`, and `doctor`:
  `--tag`, `--methods`, `--include` / `--exclude` (name or path regex), and
  `--max-tools`. A 300-endpoint spec no longer becomes 300 tools that choke the client.
- **Query-parameter auth** (`--auth-query`) alongside header auth — the common
  API-key-in-the-URL case. The value still comes only from an environment variable
  and is never inlined.
- **`application/x-www-form-urlencoded` request bodies**, in addition to JSON.
- **`--header`** for static extra headers sent on every call (repeatable).
- **`--max-response-bytes`** to truncate oversized response bodies and protect the
  model's context window.
- **`doctor`** command: reports the spec type, base URL, operation and tool counts,
  request-body kinds, and the exact auth flag read from the spec's declared security scheme.

### Changed
- Published to PyPI as **`api2mcp-lite`** (the bare `api2mcp` name is held by an
  unrelated project). The import module and GitHub repository remain `api2mcp`; the
  CLI installs as both `api2mcp` and `api2mcp-lite`.
- Test suite expanded **13 → 27** (filters, form/query/header auth, response
  truncation, and `doctor`, on top of the existing mapping / `$ref` / MCP round-trip /
  emit coverage).

### Compatibility
- Fully backward compatible: all v0.1.0 behavior, the tool mapping, and the emitted
  server runtime are preserved.

## [0.1.0] - 2026-12-18

### Added
- Initial release. Point it at an OpenAPI 3.x / Swagger 2.0 spec and it exposes every
  operation as an MCP tool over stdio (JSON-RPC 2.0), proxying each call to the real
  API. `serve`, `emit`, and `tools` commands; header auth from an environment variable;
  local `$ref` resolution. One pure-standard-library file.

[0.2.0]: https://github.com/cipherxsniper/api2mcp/releases/tag/v0.2.0
[0.1.0]: https://github.com/cipherxsniper/api2mcp/releases/tag/v0.1.0
