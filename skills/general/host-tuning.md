# Host Tuning for Network Benchmarks

Host tuning for network performance benchmarks covers three distinct domains.
They interact in a specific order and must be applied correctly together.

## The Three Domains

### 1. NIC Tuning (`tune_nic`)
Settings scoped to a specific network interface via ethtool:
- **Channel/queue count** — how many combined queues the NIC exposes
- **Ring buffer sizes** — how many descriptors per TX/RX ring
- **Offload flags** — GRO, GSO, LRO, etc.
- **Interrupt coalescing** — `ethtool -C` (adaptive-rx, rx-usecs, rx-frames,
  cqe-mode-rx, ...). Pass a `coalesce` mapping to `tune_nic`; only supplied
  keys are touched and the result carries parsed before/after blocks. Fields a
  driver reports as `n/a` mean "not applicable", not "failed".

Channel changes and verification parse the channel table from stdout. A successful
read may also emit driver warnings on stderr. If a tuning command loses its
connection, inspect the completed steps and `channels_after_failure` before
retrying a result marked `mutation_state="unknown"`.

**XPS (TX packet steering)** is not an ethtool knob: it is per-tx-queue
`/sys/class/net/<if>/queues/tx-N/xps_cpus`. Use `configure_xps` after the
channel count is set. It does the CPU->bitmap math server-side, decodes every
queue on readback, rejects CPUs beyond the host's possible count, and warns
when a mask targets another NUMA node or covers no workload CPU (configured but
inert).

**Critical ordering constraint:** `tune_nic` MUST be called before `pin_irq`.
Changing the channel count changes which IRQ numbers the NIC has. If you pin
an IRQ and then change the channel count, the pin is on the wrong IRQ.

**Always use the channel count specified in the ticket.** Do not apply a
default — the right value depends on the test design and the ticket author
knows what they need.

### 2. TCP/Network Stack Tuning (`tune_tcp`)
TCP stack settings — sysctl values plus direct interface qdisc via `tc`.

**BBR + fq are a matched pair.** BBR relies on the Fair Queue (`fq`) qdisc
for per-flow pacing. Without `fq`, BBR cannot control its send rate properly
and throughput suffers. `fq_codel` is a different algorithm focused on latency
management and is NOT a substitute for `fq` with BBR.

Every `tune_tcp` qdisc request must use `fq`, `fq_codel`, `pfifo`,
`pfifo_fast`, `sfq`, or `cake`, regardless of the preservation setting.
Without an interface, the qdisc setting only changes
`net.core.default_qdisc`, which applies to newly created queues. To tune a live NIC,
pass `interface` to `tune_tcp`. It inspects `tc qdisc show dev <interface>`
first. For an `mq` root, the tool preserves the root and replaces the qdisc
on each direct TX queue parent. For an `mq 0:` root, the kernel's
`qdisc_lookup(0)` returns NULL before it can resolve a queue class ID.
The tool recreates the root as `mq` with a free explicit handle, preserving
the multiqueue layout. Recreation resets the leaves to their defaults.
The tool reads the new parents before applying the requested qdisc to each.
The tools read the TX queue directories under `/sys/class/net/<interface>/queues/`.
Queue indices `tx-0` through `tx-(N-1)` correspond to parent minors 1 through N
under the mq root major. Inspection, recreation readback, and final verification
require each parent exactly once. Before grafting, an incomplete snapshot gets
up to three reads. If sysfs cannot establish the queue indices, tuning stops.
The channels reported by `ethtool -l` are IRQ/queue groups and may each serve
multiple TX queues. After NIC tuning, the tool reads sysfs again to determine
how many parents the current hierarchy must contain.

An existing nonzero mq handle can be used directly. The tool records the
ingress and clsact hooks before mutation and checks them after root recreation
and after grafting. The result reports the original and observed hook kinds
in `before_hooks` and `hooks`, and the corresponding `[kind, handle, parent]`
records in `before_hook_records` and `hook_records`. A changed record or a
second hook of the same kind fails verification.

A root recreation with an ambiguous SSH outcome reports
`root_recreation_state="unknown"` and attempts one read-only snapshot for
`root_recreation_readback`. Inspect the interface before retrying. A confirmed
replacement reports `recreated`, a command rejection reports `failed`, and an
operation that skipped root recreation reports `not_attempted`.

With preservation enabled, any visible child qdisc prevents replacement of
a non-`mq` root. Even without a visible child, the guard protects known
classful or graft-capable kinds at the root and at direct `mq` queue parents.
These include `mqprio`, `multiq`, `taprio`, `cbs`, `prio`, `htb`, `netem`,
`red`, `gred`, `choke`, `tbf`, and `sfb`. An unprotected non-`mq` root with no visible
children can be replaced. For an unfamiliar root or direct queue kind, the
tool first runs `tc class show dev <interface>`. It permits replacement only
when the class dump is readable and shows no classes owned by the unfamiliar
kind. Classes of the surrounding `mq` root are expected. Known classless
kinds such as `fq_codel` and `noqueue` skip this probe. Setting `preserve_multiqueue=False` explicitly
replaces the whole root and discards its hierarchy.
Use `tune_tcp` or `tune_hosts` with `interface` for both `mq` and plain roots.
Do not run `tc qdisc replace` manually. The tools verify the live qdisc change
before writing any requested sysctls. If a queue replacement fails,
inspect `attempted_parents`, `changed_parents`, and the readback `leaves`.
A null `leaves` means readback was unavailable. NIC state, apply, and verification
results report up to 64 leaves and effective kinds. `leaf_count` and
`effective_count` give the full totals. On apply, `before_leaf_count` gives the
full size of the pre-change leaf list. Validation covers every parent.

If the initial `sysctl -n` read fails, the tool skips the write for that key.
Its result contains `before` (the read diagnostic), `requested`, and `ok=False`.
A failed write also returns `before`, `requested`, and `ok=False`. After a
successful write the result contains `before`, `after` (the readback output),
and `ok`.

`tune_hosts` requires an interface for host-level qdisc verification and
checks the requested kind and live hierarchy before NIC tuning. To drop an unsafe
queue, shrink channels in a separate call first, then apply the qdisc. It inspects the
layout again at qdisc application because a channel change can recreate the
queues. Preserving `mq` costs one SSH replacement per TX queue. If live qdisc tuning fails, the host result reports the steps already
attempted and skips the remaining steps for that host.

The `tune_tcp` tool schema takes a boolean `preserve_multiqueue` that defaults
to true. Each `tune_hosts` target also accepts integer and string forms. An
omitted or null target value defaults to true. True forms are `True`, `1`,
`"true"`, `"1"`, `"yes"`, and `"on"`. False forms are `False`, `0`,
`"false"`, `"0"`, `"no"`, and `"off"`. Strings are case-insensitive.

Always set both together, with the interface:
```python
tune_tcp(host, interface="eno16695np0", congestion_control="bbr", qdisc="fq")
```

Optionally set socket buffer sizes — RHEL defaults (~208KB) may limit
throughput on high-bandwidth paths. Only set these if the user explicitly
requests a specific value; do not guess at a value without data:
```python
tune_tcp(host, interface="eno16695np0", congestion_control="bbr", qdisc="fq",
         rmem_max=<user_specified>, wmem_max=<user_specified>)
```

### 3. IRQ Pinning (`pin_irq`)
Pins NIC interrupt(s) round-robin across one or more CPUs and prevents
irqbalance from overriding the pin during a run.

**Must be called after `tune_nic`** — channel count determines which IRQs exist.

**Device selection** (provide one): `interface` (e.g. `ens1f0np0`), `pci`
(bus address, e.g. `0000:21:00.0`), or explicit `irqs` (skips discovery
entirely). IRQ discovery lists `/sys/.../device/msi_irqs/`, which works
across NIC drivers that don't put the interface name in `/proc/interrupts`
(e.g. mlx5/ConnectX name interrupts by PCI address instead, like
`mlx5_comp1@pci:0000:21:00.0` — a plain interface-name match finds nothing
on those NICs).

**CPU targeting** — pick the mode that fits (checked in this order):
- `cpus=[194, 195]` — explicit list; IRQs are round-robin assigned across it.
- `numa_node=1` — round-robin across that NUMA node's CPUs. Use this to
  intentionally pin to a specific (including non-local) node — no local-node
  auto-detection happens when you specify a node yourself.
- neither — auto-detects the device's own local NUMA node and round-robins
  across its CPUs. Use this when you just want "the right node" without
  looking up NUMA topology yourself.

**Pin by name, not by number.** IRQ numbers are not stable across reboots (the
same `mlx5_comp0` vector was 1473 on one boot and 1177 on the next). Use
`get_irq_affinity` to get the NAME -> IRQ -> CPU table, then
`pin_irq(..., name_pattern="mlx5_comp0")` to pin a single named vector. This
works for any driver's naming scheme: mlx5 names vectors
`mlx5_compN@pci:<bdf>`, other drivers use `<iface>-TxRx-N`.


**Undoing a pin:** use `reset_irq_pinning` (same device-selection params) to
restore default `smp_affinity` and unmask and restart irqbalance. For a `ban_cpu` pin, pass the original
resolved CPU list as `cpus` to remove those CPUs from
`IRQBALANCE_BANNED_CPULIST` while preserving runtime IRQ bans. Omitting `cpus` releases all host-wide IRQ and CPU bans, clears the persisted
list and legacy mask, and discards pending IRQ restoration after restart succeeds. Hosts are
often reused across ticket iterations without teardown — if a previous
ticket pinned IRQs differently (different NUMA node, different CPU count),
call `reset_irq_pinning` before re-tuning rather than layering a new pin on
top of stale bans. Each `readback` entry uses `smp_affinity` for the hex mask
and `effective_affinity_list` for the decimal CPU list; the latter is `null`
when the kernel does not expose it.

## Recording the Baseline

Do not ask the operator for state a getter can read:

- `get_nic_state(host, interface)` — channels (current vs max), coalescing,
  qdisc **including per-queue leaf kinds**, decoded XPS masks, MTU, driver,
  PCI address, and live addresses. The redacted baseline fits within 64 KiB.
  XPS lists show up to 64 entries and mark omitted queues. On a multiqueue device the `mq` root hides
  the leaves; a channel change can leave new queues on `pfifo_fast` while old
  ones stay on `fq_codel`, and a flow only ever hits one leaf.
- `get_irq_affinity(host, interface | pci, name_pattern)` — the bounded
  NAME -> IRQ -> CPU table. Filtering happens on the host, so the payload does
  not depend on CPU count and does not truncate on large hosts. If every
  affinity readback line is unparseable, the result is an error rather than an
  all-inactive table.

Use these to record before/after state, to produce the "identify by name"
evidence a contract asks for, and after a benchmark or reboot to detect drift.

## IRQ Pinning and irqbalance

irqbalance periodically moves IRQs between CPUs to balance load. If you pin
an IRQ via `/proc/irq/N/smp_affinity` and irqbalance is running, it will
eventually reset your pin. You must coordinate with irqbalance.

Three modes, choose based on the situation:

| Mode | What it does | When to use |
|------|-------------|-------------|
| `ban_irq` (default) | Adds the selected IRQs to the running daemon's ban set through its socket | Preferred — surgical, least disruptive |
| `ban_cpu` | Adds the pinned CPUs to the running daemon with `settings cpus` and persists them in `IRQBALANCE_BANNED_CPULIST` | Use when you also want the application CPU(s) free from all irqbalance activity |
| `disable` | Masks and stops irqbalance entirely | Use only when you control all IRQ affinity on the host and don't want any automatic balancing |

Declare the mode alongside `irq_cpus` on the same interface. Bulk pinning
records `ban_irq` by default. Verify affinity after a reboot. If irqbalance
is active, verification also checks that its socket lists all selected IRQs
for `ban_irq`, or that its `setup` response reports a `BANNED` mask covering all
requested CPUs for `ban_cpu`. An unreadable or malformed effective mask
fails verification. Verification also requires persisted `config_cpus` to cover every
declared CPU, even when the daemon is inactive. For `disable`, verify that
the unit is masked or disabled and the daemon is inactive. In `/etc/sysconfig/irqbalance`, use a decimal
list such as `IRQBALANCE_BANNED_CPULIST="2,40-47"`. Tuning merges any legacy
`IRQBALANCE_BANNED_CPUS` hex mask into the list and removes the old key.
The socket UI override takes precedence over config. Tuning persists the
merged decimal list before applying it. If the socket command exceeds
500 bytes, tuning restarts irqbalance to load the list from config and checks
the replacement daemon’s `BANNED` mask. When that list is empty, tuning clears the
config entry and sends `settings cpus NULL` to release the override. Never
send an empty argument to `settings cpus`: it can crash irqbalance 1.9.4.
Allow a `SLEEP` interval (10 seconds by default) for the rescan. Tuning polls
`setup` for `max(24, 2*SLEEP + 5)` seconds, capped at 180 seconds. Read `BANNED` as comma-separated 8-hex-digit
words, most significant word first, with CPUs 0–31 in the rightmost word.
An inactive daemon leaves affinity alone. For `ban_irq` the gate requires
`ban_proof: not_applicable_inactive`. Verify the live ban set again when the
daemon starts. Tuning still saves the CPU list
for the next daemon start.

An apply restart or partial CPU reset saves runtime IRQ bans under the host lock and restores them
through the replacement daemon’s UI socket. A pending snapshot blocks new
`ban_irq` pins, socket ban readback, verification of both ban modes, and partial
resets with `cpus`. To release all bans, call `reset_irq_pinning` for the
device with `cpus` omitted. If discovery fails, pass known current IRQs
explicitly, e.g. `reset_irq_pinning(host=host, irqs=[42])`. This also clears a corrupt snapshot. To preserve
the saved IRQ bans, retry the
`ban_cpu` apply, including when irqbalance is stopped. A successful retry
reports `recovered_irq_snapshot=true`. The entire `settings ban irqs` command
must fit in 500 bytes because it replaces all runtime IRQ bans at once.
If the error reports too many bytes, coordinate with the pin owners to reduce
the set (for example, reset completed pins) before retrying.
Use `irqbalance_mode="enable"` on a standalone `tune_hosts` target to
unmask, start and enable the service. Verification requires both active and
enabled (`enabled` or `enabled-runtime`) states.

## Application CPU and IRQ CPU Relationship

For maximum throughput on NUMA-attached NICs:
- The NIC IRQ CPU and the application (benchmark) CPU should be on the **same
  NUMA node** as the NIC.
- They should be **different cores** — ideally adjacent cores sharing the same
  CCD/CCX (Compute Complex Die on AMD, Core Complex on Intel) for lowest
  inter-core latency.
- Having both the IRQ and the application thread on the same core (hyperthreading)
  causes contention and degrades throughput.

Example (AMD R7725, ConnectX-7 NIC on NUMA node 1):
- IRQ CPU: 194 (handles NIC interrupts)
- Application CPU: 195 (runs uperf, adjacent core, same CCD)
- This arrangement lets the CPU doing receive processing (194) hand off
  immediately to the application (195) with minimal cross-core latency.

## Correct Tuning Order

```
1. get_nic_state(host, interface)              # record baseline
   get_irq_affinity(host, interface)           # NAME -> IRQ -> CPU table
2. tune_nic(host, interface, channels=<from_ticket>,   # channel count first
            coalesce=<from_ticket>)                    # and coalescing
3. tune_tcp(host, interface=<iface>,           # apply to the live queues after tune_nic
            congestion_control="bbr", qdisc="fq")
4. result = pin_irq(host, interface, cpus=[194],  # Pin after channel count is set
                     name_pattern=<optional>,      # or pin one named vector
                     irqbalance_mode="ban_irq")
5. configure_xps(host, interface, mapping=[{"queue": 0, "cpus": [194]}],
                 workload_cpus=[194])          # after channels, before traffic
6. verify_host_tuning(host, interface,         # Confirm everything applied
   expected={
       "congestion_control": "bbr",
       "qdisc": "fq",
       "channels": <from_ticket>,
       "coalesce": <from_ticket>,
       "xps": [{"queue": 0, "cpus": [194]}],
       "require_address": True,
       # Declared contract, not the tool's own output. When the ticket scopes
       # IRQ verification to named vectors, include the matching pattern;
       # discovery of every device IRQ is used only to report excluded vectors.
       "irq_name_pattern": <optional named-vector regex>,
       "irq_cpus": <from_ticket>,  # e.g. "192-207" or [192, ..., 207]
       # Each assignment includes the irq/cpu pair plus smp/effective masks:
       # [{"irq": 42, "cpu": 194, "smp": "194", "effective": "194", ...}]
       "irq_assignments": result["assignments"],
   })
```

`irq_cpus` is the check that catches a pin wider than the ticket allows;
when `irq_name_pattern` is set, nonmatching vectors are reported under
`excluded_vectors` instead of being treated as contract failures.
`irq_assignments` alone only re-confirms what `pin_irq` just did, so never
pass it as the only IRQ expectation. `pin_irq` also echoes `requested_cpus`
and `applied_cpus` and returns status=error if the writable `smp_affinity_list`
mask cannot satisfy an explicit request exactly. Managed IRQs can legitimately
report a wider `effective_affinity_list`; `pin_irq` records it in each
assignment and reports a mismatch in `warnings` without failing the pin. An
inactive irqbalance is reported as `not_running`, not an error — there is
nothing that could override the pin.

`verify_host_tuning` also checks every per-queue qdisc leaf (not just the `mq`
root), the declared coalescing keys (`n/a` fields are reported as
`not_applicable` and cannot satisfy a requested numeric value), decoded XPS CPU lists, and `require_address`
(fails immediately when the interface came back with no address, which would
otherwise make the benchmark hang). Its IRQ check reports each vector's `name`
next to its number so results can be re-identified across boots.

After `tune_tcp`, copy `hook_records` from the successful `tc_qdisc` readback
into `expected["hook_records"]`, including when the list is empty. This checks
hook identity for every root, including a deliberately flattened mq.
For a preserved mq, `expected` must also include `qdisc` and `mq_root`.
The `mq_root` object requires `root_handle`, the full `leaf_count`, and `hooks`.
If a direct `verify_host_tuning` call omits `hook_records`, `mq_root.hooks`
checks only hook kinds. A changed handle or parent can then pass verification.
For example, `{"qdisc": "fq", "hook_records": [], "mq_root": {"root_handle": "8001:", "leaf_count": 4, "hooks": []}}`
requires four live TX queues with `fq` at parents `8001:1` through `8001:4`
and an empty hook list. `tune_hosts` builds this expectation automatically.

When the ticket requests RX flow-steering rules, call
`configure_flow_steering` after `tune_nic` and before `pin_irq`. That tool
reads the active `ethtool -u` table and verifies the requested flow type,
explicit match fields, action, and queue, as well as unexpected or missing
rules. Include its complete result with the provisioning report. If readback
fails or reports a mismatch, use
`get_flow_steering_rules(targets=[{"host": "<host>", "interface": "<interface>"}])` for
read-only inspection and do not report provisioning complete until the rules
are verified or the user has provided guidance.

Translate parsed specs and directives into a complete host/interface contract
with `tune_hosts` or `declare_tuning_contract`. The gate activates on a sticky
tuning marker, a stored contract field, or a recognized key at top level or
under `interfaces` in parsed specs or applied configuration, even for ambiguous
values. The gate enforces the declared settings on every declared NIC. Resolve
ticket prose, interface names and free-form values when making the declaration.

Before changing a ticketed interface, `tune_hosts` declares its settings with
`pending_verification=true`, a unique `apply_id` and `apply_state="applying"`.
Once a ticket has a tuning contract, individual NIC, TCP, steering, IRQ and
NetworkManager mutation tools reject changes. Configure static IP or DHCP
before declaration. For a ring or offload change, include a verifiable setting
or use an interface with an existing contract to recheck.

On a contract-less ticket, each direct tool acquires `direct_tuning_lease`
with the service-authenticated provisioning claim. Each SSH write changes
the lease from `idle` to `writing` before dispatch and back after the command
returns. A declaration revokes an idle lease in the same commit as the
contract, so the old tool fails before its next write. If a write is in
progress, retry the declaration after it finishes. Verification reads keep the
lease idle. Cancellation before the SSH dispatch gate releases the lease after
the local child stops. Direct tools report the outcome of the individual
failed SSH write. For `mutation_state: not_dispatched`, the lease has been
released. Check any earlier writes in the same call, correct the failure
and retry. For `mutation_state: unknown`, the error includes the writing
lease's `lease_id` and operator instructions in `recovery.steps`.
Both outcomes include the host, command digest and bounded, redacted
diagnostics. An unknown outcome includes the exit code and output from
each stream.

SSH captures up to 1 MiB each of stdout and stderr. On overflow it marks
the truncated stream and stops the local SSH client. A dispatched write
keeps its `writing` lease because the remote process may still be running.
SSH service logs use digests for commands, paths and stderr.

An idle lease is released on return, error or cancellation and expires after
five minutes without a write. Cancellation during SSH waits for the command
to finish. A lost SSH reply, worker crash during a write, or lost completion
receipt can leave a durable `writing` lease. Before recovering it, confirm
both the old worker and its remote command have stopped. Both lease and apply
recovery require the ticket to still be `awaiting_provision`. PATCH the
ticket's `/fields` with service authentication and the active provisioning
claim's session, epoch and claim ID headers. For a lease, use its stored UUID
and describe how you confirmed the stop.

```json
{
  "fields": {
    "direct_tuning_lease": {
      "action": "recover",
      "id": "d42e5ce5-74ea-46e4-929c-b8d8e397afb1",
      "reason": "Operator confirmed the worker and remote SSH command stopped"
    }
  }
}
```

Then retry the declaration and verify the affected settings.

While applying, even a full passing `verify_host_tuning` leaves the gate on
hold. Apply completion records evidence and changes the hold in one revisioned
write. After a failed apply, `awaiting_proof` requires passing verification
with the complete stored interface elements, including applied qdisc topology.

If an apply crashes or its terminal write is lost, first confirm the worker
and remote mutation have stopped. With operator authorization, use the
same claim-fenced PATCH. Copy the current host, contract field key, revision,
affected interface's stored elements and apply ID into the body. For example,
for host `sut` at revision 7 with one applying MTU setting, send

```json
{
  "fields": {
    "tuning_contract:9e5ebbe8be1494a2c8c76b6f16416959d234a272d2630e0ba0704e0153887612": {
      "host": "sut",
      "version": 2,
      "complete": true,
      "replace": false,
      "reason": "Operator confirmed the worker and remote MTU change stopped",
      "interfaces": {
        "eno1": {
          "elements": {"mtu": 9000},
          "recover_apply_id": "35e0bb32-d133-49f5-931a-f657fe409506"
        }
      }
    }
  },
  "expected_contract_versions": {
    "tuning_contract:9e5ebbe8be1494a2c8c76b6f16416959d234a272d2630e0ba0704e0153887612": 7
  }
}
```

On a revision conflict,
inspect the current owner and state again. Recovery moves the interface to
`awaiting_proof` and keeps the hold. Run `verify_host_tuning` with the full
stored elements to release it.

For a rename, declare the new name and pass the old one in `remove_interfaces`.
Replacement retains omitted NICs with pending verification or passing target-boot evidence. Check
declaration warnings for retired verified settings or interfaces. The runner
posts non-blocking warnings before completion. Verify each interface on the
target boot. Offloads and rings lack readback (#1519). A boot change between
dispatch and launch can escape detection (#1520).

## Post-Benchmark Verification

Call `verify_host_tuning` again after the benchmark completes (from the review
agent) to detect drift:
- Did irqbalance override the IRQ pin during the run?
- Did a kernel update change the qdisc?
- Did channel count change (e.g., driver reload)?

Drift detected in the post-run verification is a primary suspect when
throughput is lower than expected. Include the before/after comparison in the
review output.

## After a Reboot

A reboot reverts mutable NIC state: channel count, XPS masks (a channel change
wipes them anyway), IRQ affinity, and qdisc all reset, and the test interface
can come back up **unaddressed**. IRQ numbers also change across boots. Treat
any reboot as a drift trigger:

1. `get_irq_affinity` — re-identify vectors by name.
2. Re-apply the contract: `tune_nic` (channels, coalesce) → `pin_irq` (by
   `name_pattern`) → `configure_xps` → `tune_tcp` (qdisc) → MTU/IP.
3. `verify_host_tuning` with `require_address: true` before the benchmark may
   proceed. A missing address is a hard failure, not a hang.

## Common Mistakes

- Setting `fq_codel` instead of `fq` with BBR — looks similar, behaves very
  differently. BBR + `fq_codel` will not reach full throughput.
- Pinning IRQ before setting channel count — the IRQ number may change when
  channels are reduced, leaving the old IRQ unpinned and the new one floating.
- Forgetting to restart irqbalance after editing its config file — the new
  banned list only takes effect after restart.
- Pinning the IRQ and the application thread to the same physical core —
  they compete for execution slots. Use adjacent cores.
- Referring to an IRQ by number in a contract or runbook. Numbers change across
  boots; identify and pin by `name_pattern` instead.
- Changing channels (or rebooting) after pinning/XPS without re-applying: the
  channel change recreates tx queues and wipes XPS, and new queues can come up
  on `pfifo_fast`.
