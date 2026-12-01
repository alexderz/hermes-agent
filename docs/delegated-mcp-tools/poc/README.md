# Trial (`poc/`) — delegated MCP tools

Everything in this directory is a **frozen disposable proof record**.

- It is **not** product code.
- It is **not** a patch, a library, or instructions to load at runtime.
- **Never import** these modules from product paths.
- **Never merge** `poc/` into `agent/`, `tools/`, `plugins/`, `gateway/`, or tests.
- Build rebuilds the production implementation cleanly from the accepted LLD. Trial code stays here so the evidence can be re-read; it is not the implementation.

The three scripts are standalone. They talk to loopback (`127.0.0.1`) and to a temporary Unix socket, then delete that scratch state before they exit.

## How to run

Use a Hermes Python 3.14 environment that already has `mcp` 2.x, `uvicorn`, `starlette`, and `jsonschema`. Trial 1 also shells out to `node` (no npm packages) to check the `jsonSchemaToTypeBox` `enum` update.

```bash
<HERMES_PYTHON> docs/delegated-mcp-tools/poc/trial_1_nested_schema.py
<HERMES_PYTHON> docs/delegated-mcp-tools/poc/trial_2_stdio_uds_bridge.py
<HERMES_PYTHON> docs/delegated-mcp-tools/poc/trial_3_http_lease_and_shim.py
```

Each script prints `PASS` / `FAIL` lines and a final `RESULT` line. Exit code is 0 only when every assertion passed. Scratch directories and sockets are removed in a `finally` block.
