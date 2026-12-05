# Trace query and export

Authenticated callers can query the durable causal trace projection:

```text
GET /api/v1/traces/query?ticket_id=PERF-123&causal=true
GET /api/v1/traces/export?ticket_id=PERF-123&format=jsonl
```

Supported query selectors include ticket, trace, invocation, action and parent
action IDs, action type, lifecycle state, outcome, producer, and UTC time
bounds. `causal=true` expands a matching action to its known ancestors and
descendants. Service principals and administrators may query any ticket;
multi-user accounts may query only unowned tickets or tickets they own.

For causal queries and exports, the selectors first identify the matching
events. The store then reads every event in each matching `(ticket_id,
trace_id)` pair in global sequence order. Within those scopes it follows
parent and child links to select the causal result. The following limits apply before pagination:

- At most 50,000 direct matches and at most 50,000 events across all scopes
  combined, including events unrelated to the selected actions. Each lookup
  can fetch up to 50,001 matching rows from each SQLite store (active and
  history) before the merged, deduplicated result is checked against the
  global cap. With both stores, a lookup can therefore read up to 100,002
  rows. Later scope lookups reduce the per-store limit by the number of
  scope events already counted.
- At most 100 distinct ticket/trace pairs among the direct matches.
- At most 64 MiB (67,108,864 bytes) of serialized event JSON read across the
  direct lookup and the scope reads together. A direct match read again during
  expansion counts twice against this byte budget.
- SQLite scans that look up event sizes share a database execution budget
  (`MAX_QUERY_PROGRESS_STEPS`) across the direct lookup and scope reads.
  Exhausting it returns HTTP 400 with `database execution budget exhausted`
  in the error detail, even when the matching events fit the other limits.

Exceeding any limit returns HTTP 400. Pagination happens after expansion, so
a smaller page or a continuation cursor still incurs the same scope cost.
Narrow the selectors to match fewer scopes. If a single trace exceeds a limit,
use a filtered query with `causal=false` to retrieve its events in pages.

The CLI provides the same operations:

```text
agentic-perf trace --ticket-id PERF-123 --causal --json
agentic-perf trace --ticket-id PERF-123 --export --format csv --output trace.csv
```

Exports contain immutable event envelopes. CSV is a compact summary for
spreadsheets; JSON and JSONL preserve the complete envelope.

Pagination uses an opaque continuation cursor. Its immutable ordering key is
`(global_seq, event_id)` for persisted events; legacy events without a global
sequence use `(occurred_at UTC, event_id)` in a separate final ordering tier.
The same cursor semantics apply to query and export, so inserts cannot cause a
continuation page to duplicate or skip an already returned event. `next_cursor`
is null when the page is complete.

Every export contains a manifest. `event_content_digest` is SHA-256 over the
UTF-8 canonical event body produced for the selected format, explicitly
excluding the manifest wrapper. Consumers verify it by removing the manifest
(`manifest` JSON member, final `_manifest` JSONL record, or CSV manifest
comment), reproducing that canonical body, and hashing its UTF-8 bytes. Blob
digests are included only for canonical `sha256:<64 lowercase hex>` references
whose content-addressed blob exists and passes integrity verification.
