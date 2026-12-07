# Outbound HTTP inventory

Ticket-scoped provider/state-store clients use `providers.execution.http`.
`tests/test_httpx_inventory.py` parses the production AST and fails if a new
direct `httpx` constructor or module helper is introduced without an entry
below.  These exclusions are deliberately per-file, not directory-wide:

| File | Exclusion rationale |
| --- | --- |
| `agents/chat/agent.py` | User-session API client; its identity is user/session rather than a ticket invocation. |
| `agents/mcp_client.py` | Third-party MCP transport factory, where httpx construction is a required library hook. |
| `orchestrator/dispatcher.py:194` | Initial claim happens before a ticket trace context exists; renew/release are audited. |
| `orchestrator/leader_lease.py` | Process-control infrastructure lease traffic runs before and outside ticket trace lifecycles. |
| `orchestrator/poller.py` | Process-control polling before a ticket claim creates causal context. |
| `providers/skills/arcaflow_plugins.py` | Provider discovery/bootstrap compatibility path without a ticket argument. |
| `providers/skills/crucible.py` | No-ticket catalog compatibility uses bounded direct HTTP reads. Ticket-bound catalog and child-repository reads use the source epoch's exact Git commit captures instead. |
| `providers/tracing/client.py` | The trace delivery transport itself; wrapping it would recursively audit its own persistence call. |
| `providers/execution/http.py` | The audited boundary implementation. |
| `providers/secrets/git_reference.py` | Anonymous, host-pinned GitLab HTTPS fetch for explicitly configured secret-file pointers; no credentials, redirects, proxy environment, or ticket-bound HTTP client are involved. |

Every listed exclusion must remain narrow and be removed when that caller gets
a ticket-bound lifecycle.  Production files not listed above must not create a
direct `httpx` client.

`POST /api/v1/tickets/{ticket_id}/approvals/mint` shares the fenced
`create_approval` handler with `POST /approvals`. A benchmark approval
persists its attempt number, execution intent and predecessor in the protected
approval record. Automatic execution mints through the audited HTTP client.
A repeated mint with the same delivery identity and request hash returns the
original approval. After a failed automatic execution, passing its approval ID
as `retry_after_approval_id` requests the next attempt. An ordinary reconnect
returns the recorded result. The controller key and host-binding fence follow
the execution intent through launch and reconciliation.

The store upgrades legacy deployment approvals carrying the automatic tool-call
or resolution marker under the ticket lock. Creation time and approval ID
order the attempts and each later attempt links to its predecessor. Attempt 1
retains the validation's operation key and request hash. Later migrated approvals
retain the legacy execution intent as an alias. Reconnect and retry use the
scoped key while its operation is active. They consult the alias when the
scoped operation is absent or terminal. Conflicting terminal results for the
same approval return `conflicting_terminal_operations` and require reconciliation.
A no-argument reconnect that selects an unused migrated approval replays the
completed legacy operation. An explicit approval ID on a legacy terminal replay
must match the ID in the operation's external IDs. Unbound terminal records
reject explicit IDs. Each persisted approval must have a nonblank string
`approval_request_id` matching its key in `approval_requests`. An invalid ID
or incomplete or incorrectly typed attempt fields return `malformed_approval`
before operation lookup.

A successor checks its predecessor in the operation registry before claiming an
operation or a launch fence. An absent operation permits a new authorization.
An explicit retry returns `attempt_not_started` in that case. A running
predecessor returns `attempt_in_progress` even after the controller has
released the launch fence. A released pre-launch predecessor also returns
`attempt_in_progress`. Resume it with the approval that owns it.

The operation registry reserves one execution per ticket and validation.
Trace schema 9 stores one indexed row per operation and alias. The registry
reserves both the validation ID and the full legacy execution intent supplied
by the validation, including embedded colons. Upgrades preserve existing
bindings and backfill the full operation key. When several pre-upgrade rows
occupy a scope, launch takes precedence over preparation, lease acquisition
and release, with the operation key breaking ties.
Lease acquisition, preparation and launch all occupy the reservation, including
after lease expiry or pre-launch release. A competing approval receives
`attempt_in_progress` and the occupying operation ID. A same-key HTTP 409
identifies the requested operation. The acquire API uses 409 for lease,
transition and input-binding conflicts. The benchmark client fails closed with
`attempt_in_progress` for all three, so this response alone cannot confirm a
live lease. Check the operation's request hash and state before resuming.
The rejection trace records the attempted operation key alongside the occupying key. Concurrent retry mints read back the winning approval and check
its intent and fence. A pre-launch automatic approval failure identifies the
operation and its selected approval. Pass that approval ID as
`retry_after_approval_id` to advance. If a legacy automatic attempt failed before attaching its
approval ID, the retry checks the operation's request hash and
`approval_required` descriptor. This applies to the original validation intent
and to migrated successors with a numbered `validation_id:automatic:N` intent.

Terminal failure permits an automatic retry, including when a completed
Crucible job reports partial or unavailable results. A terminal success rejects
a retry. An indeterminate or missing terminal outcome blocks both paths with `attempt_indeterminate`
until the operator reconciles the launch. Registry transport failures return
a retryable `attempt_state_unavailable` response.

The store orders legacy automatic approvals by their offset-aware creation
timestamps. A missing or invalid timestamp leaves that approval available for
inspection. Execution and lookup reject it with `malformed_approval`, and a
comparison for the same validation pauses before reading an older receipt.

Comparison receipt selection reads consumed attempts newest first. A registry
404 permits lookup of the next candidate. A failed lookup or an operation
without a matching successful completion pauses the comparison for guidance
and records the blocker on the ticket.

The ticket commit records a pending approval audit. The store clears the
marker after emission. If an event write fails, the next ticket lookup
(including a mint retry or approval list) repairs missing evidence under the
ticket lock before returning the approval. Repair validates the ticket and
approval IDs on both envelopes before writing either. An identity mismatch
(a valid, present ticket or approval ID differing from the ticket) leaves the
marker in place and, from any route that reads the ticket
(`GET /tickets/{id}`, `GET /tickets`, `GET /tickets/since/{seq}`, the approval
and comment routes, `PATCH /fields`, `POST /transition`, ...), returns HTTP
409 with one static structured detail, wrapped in FastAPI's standard error
envelope: `{"detail": {"reason": "approval_envelope_binding_mismatch",
"message": "..."}}`. The message names the ticket/approval identity mismatch
(not the individual envelope) so callers can reconcile without parsing prose.
Collection reads validate persisted markers read-only; they never repair,
rewrite, or clear them.

The aggregate `GET /usage/summary` must stay available, so it does not fail on
an identity mismatch: the affected ticket is excluded from the aggregate and a
warning is logged. Direct ticket reads still report the 409, so the conflict
stays visible without taking the dashboard aggregate down.

A ticket with a structurally malformed pending audit envelope (non-object
`legacy_audit` or `data`, or a missing, mistyped, empty, or whitespace-only
`approval_request_id`) remains readable with the marker intact; structural
defects classify as `malformed_approval` rather than an identity mismatch.
Resolving, consuming,
expiring, or cancelling the approval preserves any pending marker until
repair succeeds. Execution and comparison validate the stored envelopes and
approval entries before looking up any operation. A malformed envelope or
non-object approval entry rejects execution with `malformed_approval` and
pauses comparison for customer guidance.
