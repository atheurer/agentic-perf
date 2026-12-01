# Security model and current limitations


Managed development instances are identity-bound; the rules for preparing them,
importing ticket fixtures, and `--dangerous-default` are in
[multi-instance.md](multi-instance.md).

The system uses defense-in-depth, but several controls are not yet
hardened to the level of a full sandbox. Contributors (human and AI)
should understand what is enforced today and what is not.

**What is enforced:**

- **Purpose-built host-query tools** — instead of a generic SSH
  command executor, the infra server exposes targeted read-only tools
  (`get_hardware_topology`, `get_ethtool_info`, `get_sysctl_values`,
  `list_interfaces`, `verify_ssh_path`, `read_remote_dir`). Each tool
  has a fixed, validated code path — no free-form shell injection.
- **Bearer token auth** (`state_store/auth.py`) — every API request
  requires a token generated on first run and shared via env var.
- **Dispatch claims** — ticket-level leases prevent duplicate agent
  dispatch on orchestrator restart.
- **Secrets isolation** — secrets resolve through a cascading provider
  (local files + optional Bitwarden Secrets Manager vault). Secrets
  are served to agents via the infra MCP server; the LLM never sees
  raw credentials. Vault secrets are materialized as ephemeral files
  (0600/0700) only during the operation that needs them.

**What is NOT enforced (known limitations):**

- **The command policy is advisory, not a sandbox.** It cannot catch
  base64-encoded payloads, obfuscated commands, or commands that are
  individually safe but dangerous in combination. Container/seccomp
  isolation is planned but not yet implemented.
- **The state store binds to 0.0.0.0.** While bearer-token-protected,
  it should be bound to localhost or placed behind a firewall on
  untrusted networks. The token is a shared deployment secret, not
  per-user auth.
- **Background command output** is written to per-run private temp
  directories (mode 0700 via `mktemp -d`), but the remote commands
  themselves run as root over SSH with no additional confinement.
- **Audit logging** (JSONL event files) is best-effort — a disk-full
  condition will log a warning but not block execution.
- **Process-argument exposure** — some code paths pass secrets as
  command-line arguments visible in `/proc/pid/cmdline`:
  - Boot-time-analysis external scripts require `--password=` on
    argv (upstream limitation; see #456).
  - Use `scripts/scrub-event-logs.py` to retroactively scrub
    known sensitive patterns from JSONL event logs.
  - Automated log redaction is planned (#456) but not yet wired in.
