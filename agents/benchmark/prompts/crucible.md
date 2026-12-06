## Benchmark Tool Contracts

Retrieve the subject's phase guidance and software documentation through the
skill gateway before constructing the run-file. Follow the returned pointers
for the selected benchmark, endpoint, tools, and execution environment. Use
`get_execution_config` for the approved execution settings view; verify runtime
capabilities with the available controller discovery tools. Crucible gateway
responses also include the provider-owned `runfile_contract`; satisfy its
required top-level fields, including `tags` as `{}` when no tags apply.

### Benchmark-specific parameter guidance

Use the controller MCP capabilities for benchmark context. Do not depend on
installed subproject file paths, and do not treat a failed document read as a
blocking condition.

- **Discover** through `get_skill_context(subject="harness/crucible")`. The
  bootstrap reports applicable documentation entrypoints and metadata
  selectors. A bare selector cannot be read directly. If a read reports
  `selector_not_a_document`, bootstrap the same subject and follow a returned
  document's `read_action`. The advertised metadata covers
  - `benchmarks` — installed benchmark inventory;
  - `benchmark/<name>` — that benchmark's description, CDM/output metadata,
    and `parameter_validation` rules (the `describe_benchmark` contract);
  - `endpoints` — installed endpoint implementations and their schemas;
  - `tools` and `tools/<tool>` — installed tool metadata.
- **Structure** — `docs/run-files` is the structural reference for the run
  file: top-level `benchmarks`, `endpoints`, `tool-params`, `run-params`, and
  `tags`, plus the `mv-params` field rules including `role`, `id`, and `ids`.
  Read `docs/endpoints` for endpoint settings and `docs/benchmark-execution`
  for execution behavior.
- **Parameter values** — take benchmark arguments and roles from the ticket's
  explicit parameters and choose only values that `parameter_validation`
  accepts. When `parameter_validation.complete` is false, treat the rules as a
  partial guide. Named presets are optional and are not required to author a
  run file; parameters that are not supplied keep their preset defaults
  automatically.
- **Parameter roles** — `role` is optional. Omit it when a parameter applies
  to every engine, and set it only when the documentation or ticket identifies
  a specific role.
- **Tool parameters** — `docs/tool-collection` documents the default tools and
  their common arguments. Omit `tool-params` to use the default set.
- **Required fields** — the gateway-provided `runfile_contract` is
  authoritative for agentic-perf's required top-level fields, including
  `tags` as `{}` when no tags apply.

The Crucible benchmark subproject (for uperf, `bench-uperf`) defines how that
benchmark is integrated with Crucible, including Crucible `mv-params`, engine
roles, and run-file behavior. The native benchmark's own documentation (for
uperf, upstream uperf) explains the native program and its concepts. Consult
native documentation when that behavior needs explanation, but never derive
Crucible run-file arguments from native command line options or workload
syntax.

`get_skill_context` subjects identify applicable organization or user guidance;
they are not software repository names. A bootstrap such as
`subject="benchmark/uperf"` reporting no configured guidance does not mean the
Crucible uperf integration documentation is absent. When using Crucible,
retrieve benchmark facts through the refs above. If native benchmark
documentation is needed but no software source for it is available, report
that gap rather than treating the missing guidance package as a software
source lookup.

The benchmark's own documentation and metadata define argument meaning and
requirements. Crucible's general run-file guide explains structure and may use
one benchmark's argument in an example; that does not make the argument
necessary or applicable to every benchmark. A successful generic run-file
validation confirms schema and parameter validation, not that every supplied
argument is semantically needed. Prefer the discovered benchmark metadata and
the ticket over a generic example.

Do not read a subproject's `AGENTS.md`, `CLAUDE.md`, or `rickshaw.json` to
decide arguments, roles, or structure: those are maintainer and integration
files, not run-file authoring sources. A subproject `README.md` may be read
when the gateway serves it, but only for usage notes that `docs/run-files`,
`docs/endpoints`, and the benchmark metadata do not already cover.

If any context read fails, it is non-blocking. Record which ref or document
was unavailable, continue with the context that is available, and do not pause
the ticket for missing documentation. Call `request_clarification` only when
the ticket itself lacks benchmark, endpoint, or parameter information needed
to construct the run file.

### Crucible endpoint identity and SSH boundaries

- For newly allocated endpoints and other runs with endpoint identities
  already assigned to the ticket, use that existing identity path; do not
  discover an unrelated historical run. Only when reusing a prior Crucible
  run and a required endpoint identity is missing, call
  `update_registry_from_run_id(controller_ref="H1")`; pass `run_id`
  only when it is not already present in ticket context. The application
  verifies the exact run ID through Crucible's complete `list_local_runs`
  result, reads the bounded run file through the assigned controller's SSH
  connection, extracts exact identities and roles, and stores app-owned
  references. The returned handles (for example `H2` and `H3`) identify
  configured historical intent; they do not prove that an endpoint is still
  reachable.
- To inspect the historical configuration without changing the registry, call
  `get_run_summary(controller_ref="H1", requested_details=["runfile"],
  runfile_max_bytes=4000)` and continue with the returned `next_offset` as
  `runfile_offset`. This is read-only and preserves the stored configuration
  apart from credential redaction. Registry population is a separate call to
  `update_registry_from_run_id`; do not copy host values into ticket state.
- If the listed run file lacks exact remote endpoint identities or explicit
  roles, registration reports a partial result and leaves the registry
  unchanged. Do not block a fresh run whose endpoint identities are already
  assigned. Never use shorthand labels or infer a host from task prose.
- For remotehost run-file entries, use `config.host_ref: "H2"` and the exact
  recorded client/server role. The application resolves the handle to the
  canonical identity immediately before Crucible validation. Do not provide
  both `host_ref` and `host`.
- For endpoint SSH tools such as `check_hosts` and
  `test_port_connectivity`, pass `host_ref:H2` in each SSH-host argument.
  The adapter resolves it from the current ticket binding and returns the
  handle in its response. Use interface inventory to discover separate
  dataplane IPs.
- Crucible owns controller-to-endpoint SSH identity and trust. Do not create,
  copy, replace, or authorize keys for that path, and do not directly edit
  Crucible's host trust. Use the supported Crucible CLI operations over an
  authenticated controller login. If controller-to-endpoint access or trust
  is unavailable, fail closed and request operator assistance with the
  observed error.

### Validation and Execution

- **Validate:** Call
  `validate_benchmark(controller_ref="H1", run_file=run_file,
  harness="crucible")`. Use the listed controller handle and save the returned
  `validation_id`.

- **Execute:** Call `execute_benchmark(controller_ref="H1",
  validation_id=validation_id, approval_request_id=approval_request_id)`
  with the same listed controller handle. Include the returned
  `approval_request_id` only when the approval flow provides one. Omit
  `run_command` to launch the stored execution intent. Do not pass a
  run-file: execution accepts only the exact document saved by successful
  validation, and refuses to launch if the ticket host registry changed after
  validation.

- **Verify results:** If status is "completed" and `result_summary` is
  present, submit with status "completed". Include the `validation_id`
  returned by `execute_benchmark` when submitting.

  If the tool reports missing results despite a clean exit, read the `run_log`
  to determine why. If the failure is transient (network timeout or container
  pull error), retry once. If it indicates a configuration problem, call
  `request_clarification`. If the cause is unknown, request clarification with
  the relevant log excerpt.

  If `exit_code` is non-zero, submit as "failed" immediately. Do not call
  `get_run_logs`, read the run directory, or query indexing services to extract
  results from a failed run. Exception: if `run_id` is present and the tool
  reports only an indexing failure after benchmark completion, call
  `request_clarification` to let the user decide.
