# Crucible benchmark discovery workflow

Triage uses the typed benchmark catalog to identify candidate benchmarks. For
a Crucible benchmark, the benchmark agent then calls
`get_skill_context(subject='harness/crucible', operation='bootstrap')` and
follows the returned installed-software pointers to benchmark subproject
documentation and metadata. That Crucible-side integration defines run-file
parameters and endpoint roles. If the native benchmark's own behavior also
matters, consult its software documentation separately; do not derive Crucible
parameters from native command-line options.

Triage can establish that a benchmark exists in the source catalog, but that
does not prove it is installed on the eventual controller. The benchmark agent
must use the assigned controller's available discovery tools and installed
documentation before constructing a run file. If the requested benchmark or
its integration docs cannot be verified, report the gap instead of substituting
a similar workload.

For Crucible benchmarks, `multiplex.json` on the controller is the source of
truth for valid benchmark params:
`/opt/crucible/subprojects/benchmarks/<benchmark>/multiplex.json` (the
installed Crucible root, `/opt/crucible` by default; the root is
the `CRUCIBLE_HOME` environment variable when set). Each entry under
`validations` lists the allowed `args` and their `vals` regex (a string, or
an array of alternative regexes). `get_benchmark_params(benchmark=...)` reads
that file from the controller and returns its `validations` with
`source: controller_multiplex`. Only emit params whose `arg` appears under
`validations` with a `vals` that matches, or that name a preset — do not
invent benchmark params. If the file cannot be read, the tool returns
`found: false` with a `reason_code` and points back to the bootstrap
metadata channel; treat a missing file the same way — report the gap instead
of substituting guessed params.
