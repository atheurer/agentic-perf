"""Standalone Arcaflow plugin runner MCP server.

Handles the arcaflow-plugins harness: running a single Arcaflow
plugin as a containerized benchmark via podman on a target host.

This is distinct from the arcaflow-workflows harness which uses
the Arcaflow MCP engine to orchestrate multi-step workflows.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import sys
import uuid
from pathlib import Path
from typing import Any

_project_root = str(Path(__file__).resolve().parent.parent.parent)
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from agents.mcp_audit import create_ticket_mcp
from agents.server_utils import (
    HostBindingsLaunchFenceClaimRejected,
    HostBindingsLaunchFenceClaimUncertain,
    HostBindingsLaunchFenceReleaseRejected,
    HostBindingsLaunchFenceReleaseUncertain,
    fetch_ticket,
    launch_fence_claim_uncertain_message,
    launch_fence_retained_note,
    launch_operation_identity,
    ssh_key_policy_refresh_rejection,
    ticket_launch_fence,
)
from agents.tool_ownership import ownership_metadata, require_ticket_harness
from providers.benchmark_identity import comparison_step_requested
from providers.directives import restricts_ssh_keys, ssh_key_rejection
from providers.ssh import SSHRemoteOutcomeUncertain

logger = logging.getLogger(__name__)

mcp = create_ticket_mcp("arcaflow-plugin-runner")
_ARCAFLOW_PLUGIN_OWNER = "arcaflow-plugins"

# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

_ARCAFLOW_PLUGIN_IMAGE_RE = re.compile(
    r"^quay\.io/arcalot/arcaflow-plugin-[a-z0-9][a-z0-9._-]*"
    r"(?::[a-zA-Z0-9][a-zA-Z0-9._-]*|@sha256:[0-9a-fA-F]{64})?$"
)


def _validate_plugin_image(plugin_image: str) -> tuple[bool, str]:
    """Validate an Arcaflow plugin image before using it in a remote command."""
    if not isinstance(plugin_image, str) or not plugin_image.strip():
        return False, "plugin_image must be a non-empty string"
    if not _ARCAFLOW_PLUGIN_IMAGE_RE.fullmatch(plugin_image):
        return (
            False,
            "plugin_image must be a quay.io/arcalot/arcaflow-plugin image "
            "with an optional tag or sha256 digest",
        )
    return True, "OK"


# ---------------------------------------------------------------------------
# Module state (initialized on first tool call)
# ---------------------------------------------------------------------------

_ssh: Any = None
_ticket: dict[str, Any] | None = None
_initialized = False


def _controller_host() -> str:
    if _ticket is None:
        return ""
    cf = _ticket.get("custom_fields", {})
    ips = cf.get("assigned_hardware_ips", {})
    # Direct model: use first target
    targets = ips.get("targets", [])
    if targets:
        return targets[0]
    return ips.get("controller", "")


def _authorized_plugin_hosts() -> set[str]:
    """Return the set of hosts this ticket is authorized to run plugins on."""
    hosts: set[str] = set()
    if _ticket is None:
        return hosts
    cf = _ticket.get("custom_fields", {})
    ips = cf.get("assigned_hardware_ips", {})

    def add(h: str) -> None:
        if isinstance(h, str) and h.strip():
            hosts.add(h.strip().rstrip(".").lower())

    controller = ips.get("controller", "")
    if controller:
        add(controller)
    for t in ips.get("targets", []):
        add(t)
    for h in cf.get("hosts_provisioned", []):
        add(h)
    return hosts


def _validate_plugin_host(host: str) -> tuple[bool, str]:
    """Check that a schema target is an assigned controller/inventory host."""
    if not isinstance(host, str) or not host.strip():
        return False, "No target host available"
    normalized = host.strip().rstrip(".").lower()
    if normalized not in _authorized_plugin_hosts():
        return False, "Target host is not assigned to this ticket"
    return True, "OK"


async def _ensure_init() -> None:
    global _ssh, _ticket, _initialized
    if _initialized:
        return
    _initialized = True

    from agents.server_utils import build_ssh_from_ticket

    _ssh, _ticket = await build_ssh_from_ticket()


async def _require_tool_owner(owner_harness: str) -> None:
    """Initialize the authenticated ticket context and enforce tool ownership."""
    await _ensure_init()
    require_ticket_harness(_ticket or {}, owner_harness)


# ---------------------------------------------------------------------------
# Progress callback
# ---------------------------------------------------------------------------


def _plugin_progress(line: str) -> None:
    """Log plugin execution output for observability."""
    logger.info("[arcaflow/execute] %s", line.rstrip())


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool(meta=ownership_metadata(_ARCAFLOW_PLUGIN_OWNER))
async def get_plugin_schema(
    plugin_image: str,
    host: str = "",
) -> str:
    """Query an Arcaflow plugin container for its full schema.

    Runs the plugin with --schema on the target host via podman.
    Returns the complete schema (all steps, inputs, outputs) so
    the caller can discover available steps and their parameters.

    Args:
        plugin_image: Full container image ref
            (e.g., quay.io/arcalot/arcaflow-plugin-fio:0.5.0)
        host: Target host IP. Uses the ticket's target
            if not specified.
    """
    await _require_tool_owner(_ARCAFLOW_PLUGIN_OWNER)
    ticket = await fetch_ticket() if os.environ.get("TICKET_ID") else _ticket
    if restricts_ssh_keys((ticket or {}).get("custom_fields", {})):
        return json.dumps(ssh_key_rejection(_ARCAFLOW_PLUGIN_OWNER))
    if _ssh is None:
        return json.dumps({"error": "SSH not initialized"})

    image_valid, image_error = _validate_plugin_image(plugin_image)
    if not image_valid:
        return json.dumps({"error": image_error})

    target = host or _controller_host() or ""
    host_valid, host_error = _validate_plugin_host(target)
    if not host_valid:
        return json.dumps({"error": host_error})

    # Use --schema: returns the complete plugin schema (all steps,
    # inputs, outputs) as YAML without needing a step selector.
    # --json-schema requires both -s <step> and input|output args
    # which we don't know yet at discovery time.
    # The initial check ran before host validation. Re-read immediately
    # before the schema container starts so a no_changes PATCH that landed
    # since stops the launch with no further SSH.
    if refusal := await ssh_key_policy_refresh_rejection(
        _ARCAFLOW_PLUGIN_OWNER,
        ticket_id=os.environ.get("TICKET_ID") or None,
        fallback_ticket=_ticket,
        behavior=(
            "The ticket now prohibits SSH key changes, so the plugin schema "
            "was not queried and no container was started."
        ),
    ):
        return json.dumps(refusal)

    cmd = shlex.join(["podman", "run", "--rm", plugin_image, "--schema"])
    fence_ticket_id = str(
        os.environ.get("TICKET_ID", "") or (_ticket or {}).get("id", "") or ""
    )
    fence_operation_id = launch_operation_identity(
        ticket_id=fence_ticket_id,
        harness=_ARCAFLOW_PLUGIN_OWNER,
        operation_type="arcaflow-schema",
        controller=target,
        run_command=cmd,
        extra={"action": "schema", "plugin_image": plugin_image, "host": target},
    )
    try:
        async with ticket_launch_fence(
            _ticket,
            operation_id=fence_operation_id,
            harness=_ARCAFLOW_PLUGIN_OWNER,
            ticket_id=fence_ticket_id or None,
            validation_id=fence_operation_id,
            retain_on_error=SSHRemoteOutcomeUncertain.requires_reconciliation,
        ) as fence:
            result = await _ssh.run_with_progress(
                target, cmd, poll_interval=1, timeout=120, mutating=True
            )
    except SSHRemoteOutcomeUncertain as exc:
        return json.dumps(
            {
                "status": "indeterminate",
                "remote_pid": exc.pid,
                "remote_run_dir": exc.run_dir,
                "launch_fence_id": fence.launch_id,
                "message": launch_fence_retained_note(
                    fence.ticket_id, fence.launch_id, "SSH"
                )
                if fence.launch_id
                else str(exc),
            }
        )
    except HostBindingsLaunchFenceClaimRejected as exc:
        payload: dict[str, Any] = {
            "status": "rejected",
            "reason_code": "host_bindings_launch_fence_failed",
            "message": str(exc),
        }
        if exc.launch_id:
            payload["launch_fence_id"] = exc.launch_id
        return json.dumps(payload)
    except HostBindingsLaunchFenceClaimUncertain as exc:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "host_bindings_launch_fence_claim_uncertain",
                "launch_fence_id": exc.launch_id,
                "message": launch_fence_claim_uncertain_message(
                    fence_ticket_id, exc.launch_id
                ),
            }
        )
    except HostBindingsLaunchFenceReleaseRejected as exc:
        return json.dumps({"status": "indeterminate", **exc.details()})
    except HostBindingsLaunchFenceReleaseUncertain as exc:
        return json.dumps(
            {
                "status": "indeterminate",
                "reason_code": "host_bindings_launch_fence_release_uncertain",
                "launch_fence_id": exc.launch_id,
                "launch_fence_cleanup": "unconfirmed",
                "message": (
                    "The plugin schema query may have run, but launch fence "
                    f"{exc.launch_id} could not be confirmed released. Verify no "
                    "other launch is running, then POST "
                    f"/api/v1/tickets/{fence_ticket_id}/host-bindings/"
                    f"launch-fence/{exc.launch_id}/reconcile-release with a "
                    "resolution and reference."
                ),
            }
        )

    if result.exit_code != 0:
        return json.dumps(
            {
                "error": (f"Failed to query plugin schema (exit {result.exit_code})"),
                "stderr": (result.stderr or result.stdout or "")[:500],
                "hint": (
                    "The plugin image may not exist or may not "
                    "support --schema. Check the image ref."
                ),
            }
        )

    stdout = result.stdout or ""
    try:
        import yaml

        schema = yaml.safe_load(stdout)
        return json.dumps(
            {
                "plugin_image": plugin_image,
                "schema": schema,
            }
        )
    except ImportError:
        pass
    except Exception:
        pass

    try:
        schema = json.loads(stdout)
        return json.dumps(
            {
                "plugin_image": plugin_image,
                "schema": schema,
            }
        )
    except json.JSONDecodeError:
        pass

    return json.dumps(
        {
            "plugin_image": plugin_image,
            "raw_schema": stdout[:4000],
            "format": "yaml",
        }
    )


@mcp.tool(meta=ownership_metadata(_ARCAFLOW_PLUGIN_OWNER))
async def execute_arcaflow_plugin(
    plugin_image: str,
    plugin_step: str,
    input: dict[str, Any],
    host: str = "",
) -> str:
    """Execute an Arcaflow plugin container on the target host.

    Runs 'podman run -i --rm <image> -s <step> -f -' with the
    input piped to stdin. Collects stdout/stderr and exit code.

    Args:
        plugin_image: Full container image ref.
        plugin_step: Step name (e.g. 'sysbenchcpu', 'uperf').
        input: Plugin input parameters as a dict.
        host: Target host IP. Uses the ticket's target
            if not specified.
    """
    await _require_tool_owner(_ARCAFLOW_PLUGIN_OWNER)
    ticket = await fetch_ticket() if os.environ.get("TICKET_ID") else _ticket
    if restricts_ssh_keys((ticket or {}).get("custom_fields", {})):
        return json.dumps(ssh_key_rejection("arcaflow-plugins"))
    if comparison_step_requested(_ticket or {}):
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "workload_group_harness_unsupported",
                "message": (
                    "Arcaflow plugins cannot provide the durable execution "
                    "receipt required for a kernel comparison."
                ),
            }
        )
    if _ssh is None:
        return json.dumps({"error": "SSH not initialized"})

    run_uuid = uuid.uuid4().hex[:8]

    image_valid, image_error = _validate_plugin_image(plugin_image)
    if not image_valid:
        return json.dumps(
            {
                "status": "failed",
                "exit_code": -1,
                "run_id": f"arcaflow-{run_uuid}",
                "error": image_error,
            }
        )

    target = host or _controller_host() or ""
    host_valid, host_error = _validate_plugin_host(target)
    if not host_valid:
        return json.dumps(
            {
                "status": "failed",
                "exit_code": -1,
                "run_id": f"arcaflow-{run_uuid}",
                "error": host_error,
            }
        )

    # Serialize input as YAML if pyyaml available, else JSON
    try:
        import yaml

        input_content = yaml.dump(input, default_flow_style=False)
    except ImportError:
        input_content = json.dumps(input, indent=2)

    # Container args: -s step, -f - for stdin
    container_args = ["-s", plugin_step, "-f", "-"]

    # The initial check ran before host validation and input serialization.
    # Re-read immediately before plugin execution so a no_changes PATCH that
    # landed during those steps stops the run before podman starts.
    if refusal := await ssh_key_policy_refresh_rejection(
        _ARCAFLOW_PLUGIN_OWNER,
        ticket_id=os.environ.get("TICKET_ID") or None,
        fallback_ticket=_ticket,
        behavior=(
            "The ticket now prohibits SSH key changes, so the plugin was not "
            "executed and no container was started."
        ),
    ):
        return json.dumps(refusal)

    # Local execution path: run podman directly when the
    # target is localhost (dev/CI without SSH keys).
    is_local = target in ("localhost", "127.0.0.1", "::1")
    fence_ticket_id = str(
        os.environ.get("TICKET_ID", "") or (_ticket or {}).get("id", "") or ""
    )
    fence_operation_id = launch_operation_identity(
        ticket_id=fence_ticket_id,
        harness=_ARCAFLOW_PLUGIN_OWNER,
        operation_type="arcaflow-plugin",
        controller=target,
        run_command=" ".join(["podman", "run", *container_args]),
        extra={
            "plugin_image": plugin_image,
            "plugin_step": plugin_step,
            "host": target,
            "input": input,
        },
    )
    try:
        async with ticket_launch_fence(
            _ticket,
            operation_id=fence_operation_id,
            harness=_ARCAFLOW_PLUGIN_OWNER,
            ticket_id=fence_ticket_id or None,
            validation_id=fence_operation_id,
            retain_on_error=SSHRemoteOutcomeUncertain.requires_reconciliation,
        ) as fence:
            if is_local:
                import shutil

                from providers.execution import AuditedSubprocessRunner

                logger.info("[arcaflow] Local execution: podman run %s", plugin_image)
                podman_path = shutil.which("podman")
                if not podman_path:
                    return json.dumps(
                        {
                            "status": "failed",
                            "exit_code": -1,
                            "run_id": f"arcaflow-{run_uuid}",
                            "error": "podman not found locally",
                        }
                    )

                def set_spawn_pending(pending: bool) -> None:
                    fence.retained = pending

                proc = await AuditedSubprocessRunner().start(
                    [
                        podman_path,
                        "run",
                        "-i",
                        "--rm",
                        "--network=host",
                        plugin_image,
                        *container_args,
                    ],
                    stdin=input_content.encode(),
                    mutating=True,
                    set_spawn_pending=set_spawn_pending,
                )
                stdout_bytes, stderr_bytes = await proc.communicate()
                fence.retained = proc.returncode != 0
                exit_code = proc.returncode
                stdout_str = stdout_bytes.decode(errors="replace")
                stderr_str = stderr_bytes.decode(errors="replace")
            else:
                # Remote execution via SSH
                podman_check = await _ssh.run(target, "which podman", timeout=10)
                if podman_check.exit_code != 0:
                    return json.dumps(
                        {
                            "status": "failed",
                            "exit_code": -1,
                            "run_id": f"arcaflow-{run_uuid}",
                            "error": "podman not found on target host",
                        }
                    )

                # Re-read after the podman probe so a no_changes PATCH that
                # landed during discovery stops here, before the input transfer
                # or launch.
                if refusal := await ssh_key_policy_refresh_rejection(
                    _ARCAFLOW_PLUGIN_OWNER,
                    ticket_id=os.environ.get("TICKET_ID") or None,
                    fallback_ticket=_ticket,
                    behavior=(
                        "The ticket now prohibits SSH key changes, so the plugin was not "
                        "executed and no container was started."
                    ),
                ):
                    return json.dumps(refusal)

                # Feed the serialized input through stdin instead of a shell
                # heredoc so plugin-controlled text cannot terminate the remote
                # shell block.
                input_path = f"/tmp/arcaflow-input-{run_uuid}.yaml"
                written = await _ssh.run(
                    target,
                    f"cat > {input_path}",
                    stdin_data=input_content.encode(),
                )
                if written.exit_code != 0:
                    return json.dumps(
                        {
                            "status": "failed",
                            "exit_code": -1,
                            "run_id": f"arcaflow-{run_uuid}",
                            "error": "failed to stage plugin input on target host",
                        }
                    )

                # Re-read once more after the input transfer, immediately
                # before the podman launch, so the checked policy is as fresh
                # as possible.
                if refusal := await ssh_key_policy_refresh_rejection(
                    _ARCAFLOW_PLUGIN_OWNER,
                    ticket_id=os.environ.get("TICKET_ID") or None,
                    fallback_ticket=_ticket,
                    behavior=(
                        "The ticket now prohibits SSH key changes, so the plugin was not "
                        "executed and no container was started."
                    ),
                ):
                    await _ssh.run(
                        target, f"rm -f {shlex.quote(input_path)}", timeout=10
                    )
                    return json.dumps(refusal)

                podman_args = [
                    "podman",
                    "run",
                    "-i",
                    "--rm",
                    plugin_image,
                    *container_args,
                ]
                cmd = f"cat {shlex.quote(input_path)} | {shlex.join(podman_args)} 2>&1"
                logger.info("[arcaflow] Executing plugin via SSH: %s", cmd)
                result = await _ssh.run_with_progress(
                    target,
                    cmd,
                    progress_callback=_plugin_progress,
                )
                exit_code = result.exit_code
                stdout_str = result.stdout or ""
                stderr_str = result.stderr or ""

                # Clean up
                await _ssh.run(target, f"rm -f {input_path}", timeout=10)
    except SSHRemoteOutcomeUncertain as exc:
        return json.dumps(
            {
                "status": "indeterminate",
                "remote_pid": exc.pid,
                "remote_run_dir": exc.run_dir,
                "launch_fence_id": fence.launch_id,
                "message": launch_fence_retained_note(
                    fence.ticket_id, fence.launch_id, "SSH"
                )
                if fence.launch_id
                else str(exc),
            }
        )
    except HostBindingsLaunchFenceClaimRejected as exc:
        payload: dict[str, Any] = {
            "status": "rejected",
            "reason_code": "host_bindings_launch_fence_failed",
            "message": str(exc),
        }
        if exc.launch_id:
            payload["launch_fence_id"] = exc.launch_id
        return json.dumps(payload)
    except HostBindingsLaunchFenceClaimUncertain as exc:
        return json.dumps(
            {
                "status": "rejected",
                "reason_code": "host_bindings_launch_fence_claim_uncertain",
                "launch_fence_id": exc.launch_id,
                "message": launch_fence_claim_uncertain_message(
                    fence_ticket_id, exc.launch_id
                ),
            }
        )
    except HostBindingsLaunchFenceReleaseRejected as exc:
        return json.dumps({"status": "indeterminate", **exc.details()})
    except HostBindingsLaunchFenceReleaseUncertain as exc:
        return json.dumps(
            {
                "status": "indeterminate",
                "reason_code": "host_bindings_launch_fence_release_uncertain",
                "launch_fence_id": exc.launch_id,
                "launch_fence_cleanup": "unconfirmed",
                "message": (
                    "The Arcaflow plugin may have run, but launch fence "
                    f"{exc.launch_id} could not be confirmed released. Verify no "
                    "other launch is running, then POST "
                    f"/api/v1/tickets/{fence_ticket_id}/host-bindings/"
                    f"launch-fence/{exc.launch_id}/reconcile-release with a "
                    "resolution and reference."
                ),
            }
        )

    response: dict[str, Any] = {
        "status": "completed" if exit_code == 0 else "failed",
        "exit_code": exit_code,
        "run_id": f"arcaflow-{run_uuid}",
        "harness": "arcaflow-plugins",
        "plugin_image": plugin_image,
        "plugin_step": plugin_step,
        "message": (
            "Arcaflow plugin completed"
            if exit_code == 0
            else f"Arcaflow plugin failed (exit {exit_code})"
        ),
    }
    if exit_code == 0 and stdout_str:
        try:
            response["result_summary"] = json.loads(stdout_str)
        except json.JSONDecodeError:
            try:
                import yaml

                response["result_summary"] = yaml.safe_load(stdout_str)
            except Exception:
                response["result_summary"] = stdout_str[:3000]
    if exit_code != 0:
        response["output"] = stdout_str[-3000:] if stdout_str else ""
        response["error"] = stderr_str[-1000:] if stderr_str else ""
        if is_local:
            response.update(
                status="indeterminate", message="Local Podman cleanup is unconfirmed."
            )
            if fence.launch_id:
                response["launch_fence_id"] = fence.launch_id
                response["message"] += " " + launch_fence_retained_note(
                    fence.ticket_id, fence.launch_id, "Arcaflow"
                )
    return json.dumps(response)


if __name__ == "__main__":
    mcp.run()
