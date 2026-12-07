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
`approval_request_id` matching its key in `approval_requests`. A missing, blank or mistyped ID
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
marker in place. Ticket reads and mutations that resolve the ticket (including
approval and comment routes) return HTTP 409. Callers can branch on the status
and the static `detail.reason` value `approval_envelope_binding_mismatch`.
The server logs identify the ticket and approval.

Both `GET /tickets` and `GET /tickets/since/{seq}` validate pending markers
read-only and return 409 if any ticket in the selected set has a mismatch.
A single misbound ticket, including a historical closed ticket, blocks the
full dashboard list until its marker is repaired.

Status filters apply before validation and deferred loading. Dispatch uses
`GET /tickets/active`, which skips misbound non-closed tickets. SSE follow-all
uses the same selection. Stop-all reports every skipped nonterminal ticket
alongside its affected count.
Paused tickets carry `non_dispatchable_status`. An invalid approval takes
precedence and includes the affected `approval_request_id` in the skip record.
A malformed pending marker or invalid approval body excludes the ticket from
stop-all before any stop request is written. A present but empty `audit_pending`
object makes the approval malformed. Ticket reads, ticket and approval listings,
and approval resolution return HTTP 409 and preserve the stored ticket.
Approval listing and resolution
return HTTP 409 with `detail.reason` set to `malformed_approval` for an invalid body.
Usage summary excludes misbound tickets and reads closed usage snapshots from the listing.
A bounded in-memory cache holds read-only legacy ticket projections between
summary refreshes. These reads never replay pending approvals. Skip warnings
identify the ticket, approval, envelope and field once per observed conflict.
Webhook deduplication checks source and key on every open ticket, including
misbound owners, so redelivery stays a duplicate.

The outer approval must carry a nonblank string `ticket_id` matching the
containing ticket. Both that binding and the approval's map key are checked
even after the pending audit marker clears. A cleared entry with a missing
or blank outer ID fails ticket resolution with `malformed_approval` before
any approval replay or mutation.
During lease takeover, a malformed open ticket that blocks approval cancellation
also makes `POST /api/v1/control/orchestrator-lease/acquire` return HTTP 409
with `detail.reason` set to `malformed_approval` until manual repair.
Inspecting an expired lease preflights the same approval records before it
unlinks the lease, expires due approvals, and audits the displaced epoch.
Both paths exclude unreadable closed tickets. An unverifiable iteration
write on an active ticket returns HTTP 409 with `unverified_iteration_write`.

Execution-plan guidance records the precise validation error in the transition
comment and audit event. The cursor selects a matching step ID first. Legacy
numeric cursors without a matching ID select a zero-based list position.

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
A misbound envelope rejects execution and pauses comparison with
`approval_envelope_binding_mismatch` before operation lookup.

### Manual approval repair

1. Use the state-store warning to identify the ticket and approval key. Pause
   dispatch and stop the state store before changing persisted ticket data.
2. Back up the ticket JSON in the instance's tickets directory and its audit
   and trace evidence. Compare the approval key, outer IDs and both pending
   envelopes with a known-good backup and the original approval request.
3. Restore the verified approval entry for this ticket, preserving its recorded
   consumption state and the original event identities. If provenance cannot be
   established, keep the ticket quarantined and seek a new authorization.
   Editing IDs or deleting a marker can misattribute evidence or permit replay.
4. Restart the state store. Read the individual ticket to replay verified
   pending evidence, check its audit and trace records, and confirm the ticket
   collection succeeds before resuming dispatch.
