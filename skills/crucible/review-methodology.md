# Crucible result review workflow

Review the user's stated objective and compare it with the measured result.
Use the ticket's result summary and artifacts first, then retrieve only the
additional benchmark or system data needed to answer the question. Use current
controller documentation and live metric metadata for metric definitions,
units, host mappings, and collection details; do not treat remembered defaults
or a generic example as proof about this run.

Separate observations from explanations. Cite the sample, time period, host,
metric, and tool evidence that supports each conclusion. Label an explanation
as an inference when the evidence does not establish it. If the requested
comparison cannot be made from available artifacts or source metadata, state
what is missing and ask for clarification rather than filling the gap with a
networking or hardware assumption.

## Retrieve results (Crucible)

**First for Crucible:** call `get_run_summary` with the MCP job ID or
historical run ID. Use `read_run_results` to list and read bounded run
artifacts through the controller's MCP contract. For retrievable `.xz` text
on supported controllers, follow `next_offset` in decompressed bytes. The
stored size describes the compressed file. On `compressed_artifact_not_supported`
or another bounded read rejection, use another listed artifact or report the
gap. Keep artifact reads on MCP.
Transport and invalid-response failures are structured errors and must be
reported as retrieval failures. Do not use the public Crucible skill
directory or repository cache as an alternative source for the review
entrypoints; read them through the skill gateway and follow the pointers
for the selected benchmark and its results.

## Archived Crucible CDM evidence for analysis_result reviews

When the ticket description, hypothesis or directives request archived
measurements, or analysis cites a run named on the ticket, verify them.
For indexed summaries, request `get_run_summary` with `include_metric_types`
enabled. Inspect `metric_sources` and any `metric_inventory`. Then
call `list_cdm_periods` for each specified run, verify the period IDs
against the ticket, and retrieve the requested metrics. Follow “Refining CDM
queries with breakouts” below and use `compare_results` with an explicit
`periods` mapping for the headline metrics. Treat the analysis findings as
context for interpretation, not as a substitute for those measurements. If
retrieval fails, report the tool, safe query parameters and structured error.
Continue with what can be retrieved.

Before querying CDM metrics, call `list_cdm_periods` and select a period only
from that response. Then call `get_cdm_metric` with the discovered period or
an explicit time range. If periods are ambiguous, partial, or unavailable,
report that limitation; do not choose an arbitrary period.
When comparing runs whose period IDs differ, provide `compare_results` with a
`periods` mapping from each run ID to its discovered period. Use the shared
`period` only when that period is valid for every requested run.

For continuously sampled tool metrics (for example `mpstat` Busy-CPU,
`sar-net`, or `procstat`), call `get_run_metric_by_period` with the metric's
source and type. It bounds each query to the run's discovered primary
periods, so whole-run averages do not dilute active-time values with idle
time between periods.

Inspect `reason`, `message`, `mcp_error`, and any recovery guidance.
For `metric_query_failed` or `invalid_metric_query`, verify the exact
source, type and aggregation against `metric_inventory` and consult
`remainingBreakouts` on the last successful query. Retry once with a
supported correction. A tool-level `result_query_failed` may reflect an
unavailable index. Do not assume a transport failure or repeat an unchanged
request. If `result_too_large` occurs, explicitly narrow the breakout or
resolution on both runs. Use a bounded artifact when needed.

For `get_run_metric_by_period`, a top-level `status: "ok"` can still contain
failed periods. Inspect every `period_results` entry for `error`, `reason`, and
`mcp_error`, use `failed_periods` to report partial retrieval, and do not treat
an aggregate over only successful periods as complete evidence.

### Refining CDM queries with breakouts

Treat breakouts as drill-down layers, not optional extras. Establish the
coarse answer first, then use each breakout to cut the data down to the
part that actually matters — refining narrows both the noise and the
result size.

1. **Start coarse.** Query one active period with no breakout
   (or a minimal one) to establish the headline value before decomposing
   anything.
2. **Break out by `hostname` to find the bottleneck host.** Split the
   metric by `hostname` and identify which host carries the load. For a
   receive-side bottleneck this is the server: once the data names it,
   scope every subsequent CDM query to that host instead of collecting
   whole-fleet series.
3. **Break out by the per-CPU dimension to isolate the hot CPU.** On the
   bottleneck host, split the metric by its per-CPU breakout — `num`
   for mpstat (requesting `cpu` for mpstat silently aggregates and the
   per-CPU view is lost), `cpu` for procstat and perf-record profiles.
   A single-queue workload concentrates on one CPU — for example, every
   packet interrupt and the iperf3 receiver pinned to CPU 192 — and the
   per-CPU breakout turns a whole-host average into the real per-CPU
   picture. To pull a single series, use the value-filtered breakout
   syntax (`["hostname=<server>", "num=192"]` for mpstat,
   `["hostname=<server>", "cpu=192"]` for procstat) — CDM returns just
   the matching series. The `filter` argument is not a breakout filter;
   do not rely on it for this.
4. **Drill into profiles by function.** For `perf-record`, pull one
   series per function on the hot host with the value-filtered breakout
   (`["hostname=<server>", "function", "cpu=192"]`) and rank client-side:
   expect the response to spill to the ticket workspace; use
   `jq_file_from_workspace` to sort `.values` entries by value descending,
   take the top 30, and compute each function's share of the spilled
   total. Compare the top functions between runs — that is what separates
   "the stack changed" from "the same stack at different load". Do the
   same for every `perf-record` type the archive indexes (discover them
   from the type-listing error).

   **Known failure mode — the MCP redactor false positive.** The CDM
   API returns the data, but the MCP `get_indexed_metric` response runs
   through a credential redactor that flags any breakout label containing
   a substring like `pass` (known trigger: the innocent kernel symbol
   `bpf_fd_pass`). One flagged label redacts *every* value in the
   response dict to `[redacted]`, and the agent cannot recover the data
   through the tool. If you see `[redacted]` strings in tool output:
   - do NOT report the profile as "missing" or "unavailable" — the
     archive has it; the values were redacted in transit;
   - quote the `[redacted]` values verbatim in your report;
   - fall back to aggregate levels that do not include the offending
     function breakout (`["hostname=<server>", "cpu=192"]` per type),
     which are unredacted;
   - say explicitly that function-level data was redacted in transit and
     name the likely trigger (a `*_pass`-shaped symbol).

   **Exact-name bypass — try this before falling back to aggregates.**
   The label *keys* in the spilled multi-label response are still
   readable: `jq_file_from_workspace` with `.values | keys` enumerates
   every function series that was indexed (including the newer-OS run's). Re-query
   the function breakout one exact name per call
   (`["hostname=<server>", "function=<exact-name>", "cpu=192"]`, or
   through `compare_results` with the same exact-name breakout). A
   single-label (or few-label) response contains no redactor trigger,
   so the per-function values come back numeric — this is a read of
   the same archive data, not fabricated data. Do NOT use regex
   breakouts (`function=r/…/`): CDM rejects them with
   `result_query_failed`. If an exact-name call returns `[redacted]`,
   quote it and move on. Function names in the two runs may differ
   (renamed/inlined symbols); match like-for-like and report names that
   exist in only one run rather than assuming absence from a zero.

   **Normalize rate-like second-order metrics before judging them.**
   Absolute counts of instructions, cycles, branch misses, and cache
   misses scale with traffic. When the two runs moved different packet
   rates, first compare the *per-second* rates, then divide per-packet
   (or per Gbps of the primary metric) using the primary metric's
   packet rate or byte rate — for example cache-misses per received
   packet, or branch-misses per 1k branch instructions. A metric that
   looks 92% worse absolutely can be far smaller (or zero) per packet;
   say which scope each number is in. The receive-side primary metric
   for throughput comparisons is the benchmark's received packets/s
   (or rx-pps), and per-packet arithmetic keeps unlike traffic loads
   comparable.
   Note the archive may also contain unsymbolized `0x…` offsets beside
   symbolized names; report offsets as offsets, not as functions, and
   say which fraction of the top entries they are.
5. **Read `remainingBreakouts`** when supplied. Use it to choose the
   next refinement. Check names against the run inventory and installed
   documentation. Error messages may omit valid names or dimensions.

Refine one layer at a time, and keep every compared query identical in
source, type, aggregation, breakout, filter, and period scope — deltas
between unlike queries are meaningless. Use `compare_results` with an
explicit `periods` mapping for headline metrics. With one sample per
run, report single values and say so; do not invent variance.

**Comparison output must include a side-by-side table with literal labels.**
Whenever the review compares two or more runs, the `detailed_analysis` must
contain a markdown table with one row per retrieved metric
(`Metric | <label 1> | <label 2> | Delta`) before any prose. Use short
literal labels for the compared runs as column headers — e.g.
`RHEL 10.3 | RHEL 9.9` (or `10.3 | 9.9` when space is tight) — never a
bare `Run A`/`Run B` when the literal labels fit a cell. A/B is acceptable
only when the alternative descriptions are unwieldy for a table cell; in
that case open the report with `Legend: A = <label> (run <id>), B = <label>
(run <id>)` AND repeat that one-line legend directly above every table.
Single-letter operands (`A vs B`, `A/B`) without that legend are defective.
If the reader has to hunt for which OS is which, the report is defective.
Every number in the table must come from an actual CDM tool call listed in
the report. Include every source you queried — benchmark, NIC, interrupts,
softirqs/polls, CPU modes, turbostat (including IPC), and every perf-record
metric type the archive exposes — so the table is the complete picture, not
a selection.

Do not discover or search controller run directories. Crucible summaries,
artifacts, local-run metadata, periods, and metrics are available only
through their structured review tools.

## Charts for Crucible comparison reviews

The single chart attached to the submitted review is the primary-metric
chart (see the chart discipline in the base review prompt) — for Crucible
comparison reviews it MUST be the benchmark's primary KPI across the
compared runs/iterations (e.g. aggregate iperf RX Gbps by swept payload
length), one series per run, literal run labels, unit-labeled axes, a title
naming both runs. Attach it via `chart_ref` (validated on submit) or inline
`chart_data` (small grouped bar only). A line chart is acceptable for a
swept parameter; do not swap the metric to make the chart prettier.

Cheap, robust source for by-payload charts (verified on PERF-B6720F62):
`get_run_summary` for each run — the spill contains
`summary.runs[*].iterations[].samples[].values` with keys like
`iperf::rx-Gbps`/`iperf::rx-pps`, giving the four-stream aggregates without
CDM. Flatten with `jq_file_from_workspace` to `[{payload, os, gbps}, …]`
and chart with x_field=payload, y_field=gbps, group_by=os. CDM remains the
source of truth for everything else.

Generate tool-data (diagnostic) charts with `generate_chart_from_workspace`
and enumerate them in a `## Charts` section of the detailed analysis —
title, chart_ref, one-line interpretation, backing calls/files. The only
files you can chart from are automatic tool-output spills (e.g.
`workspace://get_cdm_metric_*.json`); CDM responses that fit under the
spill threshold come back inline and cannot be charted. For by-payload
charts, reuse the run-summary spill with a `jq_filter`. Only the attached
chart is validated by the submit tool; jq-validate each listed supporting
chart (`.labels,.datasets`) yourself.

If the ticket asks for a specific supporting-chart set, work it
top-priority-first and fit the phase's iteration budget; for every chart
you do not produce, add one `not produced: <chart> — <verbatim reason>`
line to `## Charts`. Silent omission or substitution is defective output.
Never fabricate chart points.
