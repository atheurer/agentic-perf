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

## Charts for Crucible comparison reviews

The single chart attached to the submitted review is the primary-metric
chart (see the chart discipline in the base review prompt) — for Crucible
comparisons that is almost always the benchmark's primary KPI across the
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
