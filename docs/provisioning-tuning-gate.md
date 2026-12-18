# Post-reboot tuning gate

A kernel transition can reset channels, IRQ affinity, XPS, qdisc and addresses.
The provisioning model must translate the parsed specs and directives into a
complete contract for each host. It owns the choice of interfaces and concrete
values. Ticket prose and NIC names are inputs to that decision.

## Activation and completion

The gate activates on a sticky `tuning_required` marker, the presence of any
`tuning_contract:<hash>` field (even empty or malformed), or a recognized
tuning key in raw `parsed_specs` or `configuration_applied`. Detection checks
top-level keys and keys beneath an `interfaces` subtree at any depth. For example,
either `irq_pinning_cpu: "auto"` or `qdisc: "fq, pfifo"` activates the gate.
The values need interpretation by the model before it can declare a target.

An active step holds when it has no hosts or any host lacks a nonempty
declaration. For each declared interface, its latest verification must pass,
identify the target boot and cover every declared element with canonically
equal values. A map readback can cover additional queues or driver fields.
A narrower IRQ vector scope cannot prove a broader CPU affinity requirement.
A static address requires the declared address and any specified prefix.
Dynamic address requests require a live address. For a hostname `expected_ip`,
`tune_hosts` deliberately weakens verification to address presence. Any live
address on the interface satisfies that check. Supply a literal IP address to
verify address identity.

## Declaration, retirement and evidence

Use `tune_hosts` for bulk application, or `declare_tuning_contract` with a
host, an interface-to-settings map and a reason for low-level or verify-only
work. Both tools check declared devices before storing the contract. Each
declared interface needs at least one verifiable setting. For a rename, supply
the new interface and list the old name in `remove_interfaces`. On bulk calls
the removal list applies to each host being declared. An unknown target key
rejects the entire bulk request before any settings are applied.

After a successful qdisc apply and verification, `tune_hosts` stores the
interface's `hooks` and `hook_records` alongside the effective `qdisc` kind.
Each hook record contains its kind, handle and parent. An empty list records
the absence of hooks. A preserved multiqueue root also declares `mq_root`
with its handle, leaf count and hook kinds. The contract revision and its
boot-bound evidence are written together. Verify the stored elements after
reboot so that a changed hook parent or a flattened queue hierarchy holds the
gate even when the effective qdisc still matches. Older qdisc-only contracts
continue to check the effective kind until the interface is tuned again.

The verifier reads `rmem_max` and `wmem_max` from the corresponding
`net.core` sysctls. Bulk `irqbalance_mode=disable` masks and stops the service.
Standalone `enable` unmasks the service, starts it and enables it at boot.
Verification requires an inactive service with a masked or disabled unit for
`disable` and an active service
with an `enabled` or `enabled-runtime` unit for `enable`. Use `enable` only
without a pin. Declare an explicit mode with every `irq_cpus` contract.
Bulk pinning defaults to `ban_irq` and records that choice.

Both ban modes require matching affinity on the same interface. While the
daemon is active, `ban_irq` also requires the socket's banned IRQ set to
cover every selected vector, including any name filter. When irqbalance is
inactive it cannot move IRQs. The gate requires explicit
`ban_proof: not_applicable_inactive` evidence for this case. Starting the
daemon requires fresh verification against its live ban set. For `ban_cpu`, the
daemon's `setup` socket response must contain a parseable `BANNED` mask
covering every declared CPU. Missing, unreadable or insufficient effective
bans fail verification, as do mask bits outside the host’s possible CPU set.
Whether the daemon is active or inactive, the verifier must read sysconfig
and prove that `IRQBALANCE_BANNED_CPULIST` covers every declared CPU.
The gate checks this persisted evidence (`config_cpus`) and, for an active
daemon, the socket evidence (`banned_cpus`). Both sets may include extra
CPUs from the recorded sysfs cpulist (for example, `possible_cpus: "0-3,8-11"`).
Evidence missing this set or recording only a numeric bound requires fresh
verification. Before changing irqbalance or writing affinities, pinning checks
that each target CPU is possible and online, including CPUs resolved from NUMA.
An explicit CPU list must also fit the number of selected IRQs.

The `BANNED` mask uses comma-separated 8-hex-digit words, most significant
word first. Each word represents 32 CPUs. Bit 0 of the rightmost word is CPU 0.

Under a host-wide lock, tuning merges configured and effective bans, then adds
or removes the requested CPUs. The socket UI override takes precedence over
the daemon's environment, so tuning sends and persists the same decimal list,
for example `settings cpus 2,40-47` and `IRQBALANCE_BANNED_CPULIST="2,40-47"`
in `/etc/sysconfig/irqbalance`. It migrates and removes any deprecated
`IRQBALANCE_BANNED_CPUS` hex bitmap. An empty result clears the config entry
and sends `settings cpus NULL` to release the override. Never send an empty
socket argument: it can crash irqbalance 1.9.4. Reset restarts the daemon
with the updated environment. When the CPU settings command exceeds the
500-byte socket limit, apply and partial reset use the persisted list and
restart irqbalance under the same lock. The result reports `config_restart`
for every restart and `runtime_override` for a socket-only update.

Before a partial reset or apply restarts an active daemon, tuning saves the current runtime IRQ bans in
`/run/agentic-perf/irqbalance-pending-irqs` (mode 0600) under the host lock.
It waits up to 15 seconds for the replacement PID's UI socket, restores the
bans, and polls setup until the live IRQ set exactly matches the snapshot and the CPU mask is verified.
Only complete `SLEEP … BANNED …` lines supply the IRQ set and mask. If no valid
record exists or valid records disagree, verification fails. A failed restart or restore leaves the
snapshot pending. It blocks new `ban_irq` pins, socket ban readback, verification
of either ban mode, and partial resets with explicit CPUs. Retry the CPU-ban apply to
restart the daemon and restore the snapshot. Success reports
`recovered_irq_snapshot=true` and removes the snapshot. This recovery state
lasts until reboot.

`reset_irq_pinning` restores ONLY the selected vectors (exact `name_pattern`,
explicit `irqs`, `interface`/`pci` discovery) to the affinity masks `pin_irq`
captured before its first write (`/run/agentic-perf/irq-affinity-capture.json`,
mode 0600, atomic publish under a host-local lock). The capture records each
vector's pre-change mask together with the pin this call intends, in one
atomic snapshot published before the first write, so a crash mid-pin cannot
leave an unrestorable capture. Existing entries keep their first captured
pre-change mask unless the live mask drifted while the requested pin stayed
identical — then the observed live mask is captured fresh; a live mask that
differs from the capture while the requested pin also changed refuses the
whole publish before anything is written (run reset or clear the capture
deliberately). A concurrent `pin_irq` or operator change between the capture
snapshot and an affinity write, or between a reset's drift check and its
write, is a known residual race: neither the capture file nor the kernel
rejects it. The drift report catches changes that survive until the
readback; an external change landing between the drift check and the write
can be silently overwritten, after which the readback equals the captured
pre-state and nothing reports the intervening change. It never writes
default masks and never touches irqbalance — no config edit, no restart, no
socket — unless the caller explicitly passes
`release_irqbalance_bans=true`. Vectors whose live mask matches neither the
captured pre-change mask nor the recorded pin are reported as drifted and left
untouched; vectors without a capture entry are reported and left untouched.
Restored and already-restored entries are consumed from the capture. When
device discovery fails, supply known current IRQ numbers, e.g.
`reset_irq_pinning(host=host, irqs=[42])`. An explicit empty CPU list is
rejected, and `cpus` is rejected unless `release_irqbalance_bans=true`.

To deliberately release host-wide IRQ and CPU bans, call `reset_irq_pinning`
with `release_irqbalance_bans=true`. This clears the persisted CPU list, the
legacy mask, the IRQ ban list and operator arguments (exactly the
IRQBALANCE_BANNED_CPUS, IRQBALANCE_BANNED_CPULIST, IRQBALANCE_BANNED_INTERRUPTS
and IRQBALANCE_ARGS keys) even after a CPU topology change, and
unmasks and restarts irqbalance, intentionally discarding the saved IRQ set.
It releases the configured overrides; it is not part of a scoped undo and
destroys operator-maintained irqbalance arguments. Restart clears runtime
overrides, so a ready replacement socket is sufficient to release the snapshot.
The daemon can choose its own default CPU exclusions, so this does not require
an empty effective `BANNED` mask. A corrupt snapshot is preserved until a
release reset.

Before applying any target, `tune_hosts` checks every declared XPS CPU against its host's possible CPU list.
Verification records the host's possible CPU list on the target boot. The gate
requires every declared XPS and IRQ CPU to be a member, including on hosts
with gaps in their CPU numbering.

The complete `settings ban irqs` command must also fit in 500 bytes.
Each command replaces the entire set, so splitting it would drop bans.
If the set is too large, apply stops before editing sysconfig or restarting.
Coordinate with pin owners to reduce the set (for example, reset completed
pins), then retry.

A rescan can take a `SLEEP` interval (10 seconds by default). Tuning persists
the merged CPU list before sending the override, then polls `setup` for
`max(24, 2*SLEEP + 5)` seconds, capped at 180 seconds. The host lock allows a 360-second wait. The 720-second CPU-update SSH
timeout covers both lock acquisition and the update. With an inactive
daemon, tuning writes the config for the next start. Bulk tuning
processes each host's interfaces in order and runs different hosts concurrently.
Interfaces on one host must agree on each host-wide setting they declare
(`irqbalance_mode`, `congestion_control`, `rmem_max`, and `wmem_max`).
Flow-steering verification compares the complete parsed filter table with
the declared rules, ignoring filter order and driver-assigned IDs. Bulk
append mode (`flow_steering_clear_existing=false`) declares the requested
rules as `{"includes": [...]}` and permits other rules in the table.
Append mode requires at least one rule. In replacement mode, an empty list
clears the table and verification requires a parsed `Total 0 rules`.

Replacement retains omitted interfaces with passing evidence on a recorded
target boot. A failed missing-device readback alone leaves a typo eligible
for removal. Merge mode (`replace=false` or `replace_contract=false`) also
retains unverified omitted interfaces. Explicit removals override retention.
Retiring a verified interface or dropping a verified element records a warning.
The warning persists across replacements and merges until the exact interface
or element is re-declared. A replacement clears other warnings, such as a
missing offload readback, unless the new declaration requests them again.
Review the warnings returned by the tool alongside the previous declaration.

Contracts use per-host compare-and-swap revisions. Concurrent declaration
conflicts retry as merges. Evidence appends atomically to a field keyed by
host and interface and deduplicates replayed records. The store rejects direct
writes to evidence and legacy aggregate fields. Legacy verification history
remains readable. Use `verify_host_tuning` on every declared interface with
its complete expected settings. The verifier samples the boot UUID before
and after readback. A bare probe produces no contract evidence.
Outside provisioning, verification reports the live result and warns that
evidence recording was skipped. During provisioning, a failed evidence write
fails verification.

## Reboot, resume and dispatch

Each issued reboot checkpoints an immutable attempt ID on the host and its
intent before sending the command. Proven SSH non-delivery retracts that
attempt. An ambiguous transport failure keeps it pending for reconciliation.
The intent records the reason, requested preservation mode, boot identity
and contract hashes. Explicit declarations change the tuning target.

Provisioning submission, plan advancement and benchmark handoff check the
contract. The deterministic runner posts blocking reasons and hands unresolved
tuning to the model. The completion comment includes declaration warnings
for both deterministic and model submissions. Later merges preserve those
warnings. Bounded live verification on resume reconciles the observed kernel
and boot and rewrites host checkpoints. Dispatch probes the
boot UUID at each pinned SSH address. A changed or unknown boot blocks launch
and sends the plan back for verification.

Offloads and RX/TX ring sizes lack readback. Bulk application reports them
as unverified. These settings alone do not activate the gate. [Readback follow-up #1519](https://github.com/atheurer/agentic-perf/issues/1519)

The boot can change between the dispatch probe and benchmark launch. [Launch-time check #1520](https://github.com/atheurer/agentic-perf/issues/1520)
