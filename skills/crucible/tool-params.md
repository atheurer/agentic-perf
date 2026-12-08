# Crucible tool configuration workflow

Tool availability, parameters, placement, and collected metrics are runtime
and version dependent. Discover the installed controller's tool metadata and
documentation through get_skill_context; do not use a static table or assume
that a tool can run in a client/server engine. Omitted tool-params may invoke
controller defaults, while explicit entries select a run-specific tool set;
confirm the current controller behavior before changing the defaults.

For Crucible tools, `multiplex.json` on the controller is the source of truth
for valid tool params: `/opt/crucible/subprojects/tools/<tool>/multiplex.json`
(the installed Crucible root, `/opt/crucible` by default; the root is
the `CRUCIBLE_HOME` environment variable when set; equivalently the
`repos/https:github.com:perftool-incubator/tool-<tool>/` checkout). Each
entry under `validations` lists the allowed `args` and their `vals` regex
(a string, or an array of alternative regexes). `get_tool_params(tool=...)`
reads that file from the controller and returns its `validations` with
`source: controller_multiplex`. Only emit params whose `arg` appears under
`validations` with a `vals` that matches — do not invent tool args; a param
missing from the requirements file fails validation (`Validation for
param='<arg>' not found in the requirements file`). Not every settings-like
string is an arg: e.g. the kernel tool records via `record-opts` (not
`perf-record-opts`), and ethtool selects its interfaces via `interfaces`
(not `interface`). If the file cannot be read, the tool returns
`found: false` with a `reason_code` and points back to the bootstrap
metadata channel; treat a missing file the same way — report the gap instead
of substituting guessed params.

Use only parameters and roles supported by the installed tool metadata and
benchmark endpoint schema. If a requested collector cannot be represented by
the supported run file, do not invent a profiler ID or move it to an arbitrary
host. Surface the schema/documentation conflict and ask for clarification.

For result interpretation, use the run summary's metric inventory and current
CDM metadata. Do not assume that a tool's output is indexed or that an absent
metric means the tool did not run until the run artifacts and post-processing
status have been checked.
