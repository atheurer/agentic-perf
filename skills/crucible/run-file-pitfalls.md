# Crucible run-file workflow notes

Use the current controller-sourced schema, benchmark subproject documents, and
tool metadata through get_skill_context to construct a run file. The
agentic-perf validator enforces its own run-file contract; pass the exact file
that validated to execute_benchmark, and do not modify it between validation
and execution.

Set mv-params explicitly from the plan step's `mv_params`. Every mv-param in a
run file whose endpoints bind a client to a server must also declare
`role=client`, `role=server`, or `role=all` — this is agentic-perf policy
for generated run files: rickshaw defaults a roleless parameter to the
client engine, which is usually right but silently misroutes a
server-intent parameter. No per-set client/server role coverage is
required; paired run files with all-client parameters are valid. Every multiplex
parameter the plan names must appear with the same values in every run-file
set — execute_benchmark rejects the run otherwise (`runfile_params_mismatch`).
For different paired sweeps, a plan can use `mv_params` such as
`{"seconds": [30], "sets": [{"length": [16, 64], "rate": ["low"]},
{"length": [256, 1024], "rate": ["high"]}]}`. Top-level parameters apply
to every set, and each planned set matches the run-file set at the same index;
no extra parameters or repeated shared parameters are allowed. A set may be
a list of `{arg, vals, role}` entries for repeated arguments with different
roles. In this form write the planned parameters directly into each run-file
set: global-options, include, include-preset, enabled, id and ids are not
supported by the plan guard. A dictionary plan's `sets` value is interpreted as
the set contract only when its list contains an object or list. A scalar, a
list of scalars, or an empty list represents the literal parameter `sets` for
compatibility; an empty explicit set contract is therefore not representable.
Use the list-of-`{arg, vals}` plan form for a literal `sets` parameter whose
values would otherwise look like a set contract.
The guard checks run-file entries, not defaults injected by the harness.
Omitting a parameter is
not a shortcut: the benchmark's multiplex default applies (the sleep benchmark
runs 600 seconds when `seconds` is unset, not the 30 the ticket described),
and benchmark steps in the same `workload_group` must run identical run files
(`workload_drift` is rejected at execution).

Do not copy a generic run-file example's parameters into every benchmark. In
particular, per-ID remotehost configuration is benchmark-specific. For a
normal Crucible uperf client, peer discovery comes from Crucible's endpoint
metadata; do not add a client remotehost override unless the installed
bench-uperf documentation requires it. The uperf server's ifname option
selects the interface address it advertises; it is a server-side interface
choice, not a substitute for a client remotehost value. Follow the installed
benchmark subproject documentation when its behavior differs.

uperf's engine scripts accept different argument sets per role, and rickshaw
routes mv-params to roles via a per-param `"role"` attribute in the run file.
`uperf-client` has no `ifname` option — passing it fails with "Unrecognized
option specified" (rc=1 within a second, all samples failed). `ifname` is
required on the server (`uperf-server-start`) because it drives the server's
svc (IP/ports) advertisement; without it the client never learns the server
address and fails with "remotehost is not set". Tag each mv-params entry with
its role (`"role": "client"` on test-type/protocol/duration/nthreads,
`"role": "server"` on ifname) rather than relying on defaults: an untagged
ifname is routed to the client and breaks the run, and omitting ifname
entirely breaks the server's svc advertisement. When the client reports
"remotehost is not set", check the server's ifname/msgs/tx/svc first — that
error means the client never received the advertisement, not that a client
remotehost value is missing.

If validation rejects a required role, profiler, or endpoint combination,
inspect the returned schema and current controller guidance. Do not invent
engine IDs or endpoints to work around the validator. Ask for clarification if
the supported configuration cannot be established.

## Endpoint and controller address representation

Use bare IP addresses for run-file endpoints. Lab DNS as seen from inside
Crucible controller containers (which run with `--net=host` but their own
resolver) can return stale or extra A records for lab FQDNs, and connecting
to a stale address hangs until the TCP timeout (observed: a 220-second
connect on an FQDN whose current address was a different subnet). This is
why the platform resolves FQDNs to IPs for run-file endpoints as a
guardrail. Converting a validated run-file's IP endpoints back to FQDNs is
not an improvement — it reintroduces the flaky resolver.

Keep one representation per ticket. The controller reference passed to
validation and execution tools must match the ticket-assigned controller
representation (IP or FQDN) already recorded on the ticket, and the run
file must be built identically across workload-group steps: re-validating
a differently-built run file is rejected as `workload_drift`. When a prior
step's validation used a different run file than intended, re-validate
using the exact run file that step used (for a completed Crucible run, the
executed run file is preserved under the run directory's `config/` tree,
e.g. `/var/lib/crucible/run/<run-dir>/config/run-file.json`).

Never work around a DNS or connectivity failure by substituting a
different host. If the assigned controller or endpoint cannot be reached at
its recorded address, report the failure and the resolved address mismatch;
swapping in an out-of-scope host (even one that appears to serve the same
role) is a host-identity violation.
