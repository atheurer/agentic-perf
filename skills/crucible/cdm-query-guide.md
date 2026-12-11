# CDM query workflow for agentic-perf

Use the review agent's `get_run_summary`, `list_cdm_periods`,
`get_cdm_metric`, and `get_run_metric_by_period` tools for CDM queries. Use the
run summary's reported metric inventory to check which sources and types are
available before querying. Read Crucible's current CDM documentation through
get_skill_context for request fields, filters, aggregation, and breakout
semantics; these details can vary by installed version and metric.

For each source/type combination, first inspect the available breakouts returned
by CDM, then request only dimensions needed to answer the ticket. Do not reuse a
breakout or aggregation assumption from a different metric. If a query reports
an unsupported metric type or breakout, use the available names in the
structured CDM error to retry once with the exact contract, or fall back to
run artifacts when no indexed metric matches the requested measurement. A
tool-level `result_query_failed` is not evidence of an MCP transport failure.
For period-scoped results, inspect every `period_results` entry for `error`,
`reason`, and `mcp_error`; a top-level `status: "ok"` can still represent a
partial result when `failed_periods` is nonempty. For multi-pair results, use
the run file and the returned metric metadata to map values to benchmark IDs
and hosts. If the API or metric metadata does not establish that mapping,
present the ambiguity for clarification rather than guessing.

Scope every metric-data query to a benchmark's active period. A run spans idle
gaps between periods (sample setup/teardown, inter-sample pauses); averaging a
tool metric such as mpstat CPU over the whole run dilutes real busy-time
utilization with idle time. Use the period-scoped tooling below rather than a
bare run scope.

For continuously sampled tool metrics (for example `mpstat` Busy-CPU, `sar-net`,
or `procstat`), use the `get_run_metric_by_period` tool. It discovers the run's
indexed primary periods and queries metric-data once per period in code,
returning a duration-weighted mean for each period plus an aggregate across
periods (`n_samples`, `mean`, `min`, `max`, `stddev`) with inter-period idle
time excluded. Supply only `source`/`type` (and an optional `breakout`); the
tool does the period time math. For a single period, `get_cdm_metric` accepts a
`period` id or both `begin` and `end` taken from `.../periods/range`.

Use read_run_results only for data that is not indexed in CDM or when CDM
cannot provide the requested evidence. Prefer bounded queries and cite the
returned values and period IDs in the review.

## Breakout and aggregation notes

- When a metric query with no breakout returns a single unlabeled series (key `""` in the `values` map, or an unlabeled breakdown in the aggregation output), that value is the fully-aggregated total for the period. Do not treat it as missing, unlabeled, or requiring a different breakout to become usable.
- Interrupts of interest are the device interrupts for the data-plane NIC under test (the interface carrying the benchmark traffic), not aggregate system interrupts. Use `procstat` with breakouts that isolate the data-plane device/IRQ where available, and document which NIC/IRQ you queried.
- When comparing `mpstat::Busy-CPU` (or any continuously sampled tool metric) across runs or samples, ensure the query is identical: same source, type, breakout, filter, and period scope. A whole-run or differently filtered query is not comparable to a per-period, filtered query.

## Resolution and over-time queries

Nearly all CDM metric queries accept a `resolution` parameter: the number of
time slices per group (datapoints per series) across the queried period — NOT
a duration in seconds. Whole-period aggregate is `resolution: 1` (the
default); the period length divided by `resolution` is the slice width
(`duration = floor((end - begin) / resolution)`), and each slice carries the
same aggregation (avg or sum) as the unsliced query.

Use `resolution` when the comparison needs the time profile, not just the
period total: per-second mpstat/softirq dips and spikes, per-second
rx-Gbps/rate-search shape, IRQ rates, loss bursts, cache-miss bursts. Match
`resolution` to the sampling interval you actually want — `total_time /
sampling_interval` is the natural choice (for example 60 s at 1 s sampling →
`resolution: 60`; at 3 s sampling → `resolution: 20`). Keep `resolution` and
aggregation IDENTICAL across compared runs or the comparison is invalid.
Do not request a huge `resolution`: every slice multiplies the response size
and the number of breakout series, so data volume grows as resolution ×
#breakout keys. As a rule of thumb stay at or below ~120 points per group, or
lower the breakout cardinality first. Use high-resolution queries for the one
question at hand, not as a blanket setting for every call.

## Function-set delta (perf-record)

When comparing `perf-record` function-breakout data across kernels, do not
stop at matched-function weights. Enumerate the FULL set of indexed function
keys in each run (`jq_file_from_workspace` with `.values | keys` once the
response spills, or `remainingBreakouts`) and report functions that are
entirely ABSENT in one run but present in the other — a new hot path in 10.3
or one that disappeared. Give each new function's cycle share. Keep an eye
specifically on:

- CPU-mitigation functions (SRSO/retbleed/retpoline thunks such as
  `__x86_indirect_thunk_*`, `__x86_return_thunk`, `srso_*`, speculation/
  lfence mitigation entries, `FILL_RETURN_BUFFER`-related paths) — these are
  the usual source of cross-kernel deltas that are NOT workload changes.
- IOMMU-related paths (`iommu_*`, `swiotlb_*`) — relevant when DMA mapping
  costs moved; normally expected to be flat here, so a change is a finding.

Never silently merge, ignore, or drop new functions from the comparison, and
call out when the two key sets differ before drawing conclusions from the
matched ones.
