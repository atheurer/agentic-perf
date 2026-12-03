# Crucible userenv discovery

The infrastructure MCP server exposes `list_controller_userenvs` as a
read-only compatibility wrapper around the controller-scoped Crucible MCP
adapter.

- The adapter connects to the controller’s MCP contract v3 endpoint.
- It calls the Crucible MCP `list_userenvs` tool.
- It returns the controller’s `official`, `external`, and `deprecated`
  userenv arrays.
- It does not expose raw Crucible MCP tools to the model.
- It does not fall back to SSH or the Crucible CLI for listing userenvs.
- If the adapter call fails, it runs the independent service probe
  (`/health`, listener, and container state) and returns a typed error
  result with the classification and probe evidence.

The success response is structured JSON containing the controller, source
(`crucible_mcp`), and the three userenv arrays. Failure responses are
`ToolResult(is_error=True)` payloads with `reason_code`, `classification`, and
`service_probe` diagnostics. Benchmark execution and all mutating operations
remain behind their existing validation, approval, and durable-operation
guardrails.
