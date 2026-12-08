"""Independent Crucible MCP service probe, log, and restart support.

This module intentionally does not import the Crucible MCP client. It uses SSH
and the controller's HTTP health endpoint so it remains usable when the MCP
service itself is down or wedged.
"""

from __future__ import annotations

import asyncio
import json
import shlex
import time
from typing import Any

import httpx

from providers.execution import AuditedAsyncHTTPClient
from providers.redaction import get_shared_redactor
from providers.skills.crucible import CRUCIBLE_MCP_SERVICE_START_COMMAND
from providers.ssh import SSHExecutor

_CONTAINER = "crucible-mcp-server"
_MAX_LOG_LINES = 2000
_MAX_LOG_BYTES = 64 * 1024
_CONTAINER_STATE_FIELDS = (
    "Status",
    "Running",
    "Paused",
    "RestartCount",
    "ExitCode",
    "OOMKilled",
    "Error",
    "StartedAt",
    "FinishedAt",
)


def _bounded_log_command(command: str) -> str:
    script = (
        'err=$(mktemp "${TMPDIR:-/tmp}/crucible-log.XXXXXX") || { '
        'printf "crucible log: failed to create temporary stderr file\\n" >&2; '
        "exit 125; }; "
        "trap 'rm -f \"$err\"' EXIT; "
        "set +e; "
        f'{command} 2>"$err" | head -c {_MAX_LOG_BYTES}; '
        "rc=${PIPESTATUS[0]}; "
        'cat "$err" >&2; '
        '[ "$rc" -eq 141 ] && exit 0; '
        'exit "$rc"'
    )
    return f"bash -c {shlex.quote(script)}"


class CrucibleServiceProbe:
    """Probe and remediate one controller's Crucible MCP service."""

    def __init__(
        self,
        ssh: SSHExecutor,
        *,
        ticket_id: str | None,
        timeout: float = 10.0,
    ) -> None:
        self._ssh = ssh
        self._ticket_id = ticket_id
        self._timeout = timeout

    def _redact(self, text: str) -> str:
        return get_shared_redactor().redact_string(self._ticket_id or "unknown", text)

    async def _listener(self, controller: str, port: int) -> dict[str, Any]:
        command = f"ss -ltnp -H 'sport = :{int(port)}'"
        try:
            result = await self._ssh.run(
                controller,
                command,
                timeout=self._timeout,
                mutating=False,
            )
        except Exception as exc:
            return {
                "status": "error",
                "listening": None,
                "error_type": type(exc).__name__,
                "message": self._redact(str(exc))[:1000],
            }
        exit_code = getattr(result, "exit_code", 1)
        stdout = getattr(result, "stdout", "")
        stderr = getattr(result, "stderr", "")
        if exit_code != 0:
            return {
                "status": "error",
                "listening": None,
                "exit_code": exit_code,
                "stdout": self._redact(stdout.strip())[:2000],
                "stderr": self._redact(stderr.strip())[:1000],
            }
        return {
            "status": "ok",
            "listening": bool(stdout.strip()),
            "exit_code": exit_code,
            "stdout": self._redact(stdout.strip())[:2000],
            "stderr": self._redact(stderr.strip())[:1000],
        }

    async def _container(self, controller: str) -> dict[str, Any]:
        command = f"podman inspect --format '{{{{json .State}}}}' {_CONTAINER}"
        try:
            result = await self._ssh.run(
                controller,
                command,
                timeout=self._timeout,
                mutating=False,
            )
        except Exception as exc:
            return {
                "status": "error",
                "error_type": type(exc).__name__,
                "message": self._redact(str(exc))[:1000],
            }
        exit_code = getattr(result, "exit_code", 1)
        if exit_code != 0:
            stderr = getattr(result, "stderr", "").strip()
            denied = any(
                marker in stderr.lower()
                for marker in (
                    "permission denied",
                    "must be run as root",
                    "operation not permitted",
                )
            )
            return {
                "status": "privilege_unavailable" if denied else "unavailable",
                "exit_code": exit_code,
                "stderr": self._redact(stderr)[:1000],
            }
        try:
            raw_state = json.loads(getattr(result, "stdout", ""))
        except json.JSONDecodeError:
            return {
                "status": "invalid_response",
                "stdout": self._redact(getattr(result, "stdout", ""))[:1000],
            }
        if not isinstance(raw_state, dict):
            return {"status": "invalid_response"}
        state: dict[str, Any] = {}
        for field in _CONTAINER_STATE_FIELDS:
            if field not in raw_state:
                continue
            value = raw_state[field]
            if isinstance(value, str):
                value = self._redact(value)[:1000]
            elif not isinstance(value, (int, float, bool, type(None))):
                continue
            state[field] = value
        return {"status": "ok", "state": state}

    async def _health(
        self,
        host: str,
        port: int,
        *,
        token: str | None,
        scheme: str,
        trust: bool,
    ) -> dict[str, Any]:
        if not token:
            return {"status": "skipped", "reason": "token_unavailable"}
        health_host = host
        if ":" in health_host and not health_host.startswith("["):
            health_host = f"[{health_host}]"
        url = f"{scheme}://{health_host}:{int(port)}/health"
        try:
            async with AuditedAsyncHTTPClient(
                timeout=self._timeout,
                verify=not trust,
            ) as client:
                response = await client.get(
                    url,
                    headers={"Authorization": f"Bearer {token}"},
                )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            return {
                "status": "unreachable",
                "error_type": type(exc).__name__,
                "message": self._redact(str(exc))[:1000],
            }
        except (
            httpx.ReadError,
            httpx.ReadTimeout,
            httpx.WriteError,
            httpx.RemoteProtocolError,
        ) as exc:
            return {
                "status": "ambiguous_after_send",
                "error_type": type(exc).__name__,
                "message": self._redact(str(exc))[:1000],
            }
        except httpx.TransportError as exc:
            return {
                "status": "unreachable",
                "error_type": type(exc).__name__,
                "message": self._redact(str(exc))[:1000],
            }
        except Exception as exc:
            return {
                "status": "ambiguous_after_send",
                "error_type": type(exc).__name__,
                "message": self._redact(str(exc))[:1000],
            }
        body = self._redact(response.text)[:1000]
        if 200 <= response.status_code < 300:
            try:
                payload = json.loads(response.text)
            except json.JSONDecodeError:
                payload = None
            if (
                isinstance(payload, dict)
                and payload.get("status") == "ok"
                and payload.get("service") == "mcp-server"
            ):
                return {
                    "status": "ok",
                    "http_status": response.status_code,
                    "body": body,
                }
            state = "unhealthy"
        elif response.status_code == 429:
            state = "rejected"
        elif response.status_code in {408, 425} or response.status_code >= 500:
            state = "unhealthy"
        else:
            state = "rejected"
        return {
            "status": state,
            "http_status": response.status_code,
            "body": body,
        }

    @staticmethod
    def _classify(
        health: dict[str, Any],
        listener: dict[str, Any],
        container: dict[str, Any],
    ) -> str:
        if health.get("status") == "ok":
            return "healthy"
        if health.get("status") == "rejected":
            return "request_rejected"
        if health.get("status") == "unhealthy":
            return "service_unavailable"
        state = container.get("state")
        if isinstance(state, dict):
            status = str(state.get("Status") or state.get("status") or "").lower()
            if status in {"exited", "dead", "created"}:
                return "service_unavailable"
        if health.get("status") == "ambiguous_after_send":
            return "ambiguous_after_send"
        if health.get("status") == "unreachable":
            if listener.get("listening") is False:
                return "service_unavailable"
            if listener.get("listening") is True:
                return "service_unavailable"
            return "ambiguous_after_send"
        if listener.get("listening") is False:
            return "service_unavailable"
        return "ambiguous_after_send"

    async def probe(
        self,
        controller: str,
        *,
        health_host: str | None = None,
        port: int = 8889,
        token: str | None = None,
        scheme: str = "http",
        trust: bool = False,
    ) -> dict[str, Any]:
        started = time.monotonic()
        listener, container, health = await asyncio.gather(
            self._listener(controller, port),
            self._container(controller),
            self._health(
                health_host or controller,
                port,
                token=token,
                scheme=scheme,
                trust=trust,
            ),
        )
        classification = self._classify(health, listener, container)
        remediation = None
        if classification == "service_unavailable":
            remediation = (
                f"Inspect the controller service and restart it with "
                f"`podman restart {_CONTAINER}` or "
                f"`{CRUCIBLE_MCP_SERVICE_START_COMMAND}`."
            )
        return {
            "controller": controller,
            "port": int(port),
            "classification": classification,
            "healthy": classification == "healthy",
            "listener": listener,
            "container": container,
            "health": health,
            "remediation": remediation,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
        }

    async def logs(
        self,
        controller: str,
        *,
        lines: int = 200,
        token: str | None = None,
    ) -> dict[str, Any]:
        lines = max(1, min(int(lines), _MAX_LOG_LINES))
        if token:
            get_shared_redactor().register(
                self._ticket_id or "unknown",
                "crucible_mcp/token",
                token,
            )
        attempts: list[dict[str, Any]] = []
        commands = [
            (
                "podman_logs",
                _bounded_log_command(
                    f"podman logs --tail {lines} --timestamps {_CONTAINER}"
                ),
            ),
            (
                "journalctl",
                _bounded_log_command(
                    f"journalctl -u {_CONTAINER} -n {lines} --no-pager"
                ),
            ),
            (
                "audit_log",
                _bounded_log_command(
                    f"tail -n {lines} /var/lib/crucible/logs/mcp-audit.jsonl"
                ),
            ),
            (
                "crucible_log",
                _bounded_log_command(
                    f"tail -n {lines} /opt/crucible/logs/crucible-mcp-server.log"
                ),
            ),
        ]
        for source, command in commands:
            try:
                result = await self._ssh.run(
                    controller,
                    command,
                    timeout=self._timeout,
                    mutating=False,
                )
            except Exception as exc:
                attempts.append(
                    {
                        "source": source,
                        "status": "error",
                        "error_type": type(exc).__name__,
                        "message": self._redact(str(exc))[:1000],
                    }
                )
                continue
            exit_code = getattr(result, "exit_code", 1)
            stdout = self._redact(getattr(result, "stdout", ""))
            stderr = self._redact(getattr(result, "stderr", ""))
            if exit_code == 0 and (stdout or not stderr):
                truncated = (
                    len(getattr(result, "stdout", "").encode()) >= _MAX_LOG_BYTES
                )
                return {
                    "controller": controller,
                    "status": "ok",
                    "source": source,
                    "lines_requested": lines,
                    "truncated": truncated,
                    "output": stdout[:_MAX_LOG_BYTES],
                    "stderr": stderr[:2000],
                    "attempts": attempts,
                }
            denied = any(
                marker in stderr.lower()
                for marker in (
                    "permission denied",
                    "must be run as root",
                    "operation not permitted",
                    "access denied",
                )
            )
            attempts.append(
                {
                    "source": source,
                    "status": "privilege_unavailable" if denied else "error",
                    "exit_code": exit_code,
                    "stderr": stderr[:1000],
                }
            )
        statuses = {item["status"] for item in attempts}
        if "privilege_unavailable" in statuses:
            status = "privilege_unavailable"
        elif "error" in statuses:
            status = "error"
        else:
            status = "unavailable"
        return {
            "controller": controller,
            "status": status,
            "lines_requested": lines,
            "attempts": attempts,
        }

    async def restart(
        self,
        controller: str,
        *,
        approval_granted: bool,
        health_host: str | None = None,
        port: int = 8889,
        token: str | None = None,
        scheme: str = "http",
        trust: bool = False,
    ) -> dict[str, Any]:
        if not approval_granted:
            return {
                "controller": controller,
                "status": "rejected",
                "reason": "approval_required",
            }
        initial = await self.probe(
            controller,
            health_host=health_host,
            port=port,
            token=token,
            scheme=scheme,
            trust=trust,
        )
        if initial["classification"] not in {
            "service_unavailable",
            "ambiguous_after_send",
        }:
            return {
                "controller": controller,
                "status": "rejected",
                "reason": "service_not_confirmed_unavailable",
                "probe": initial,
            }
        try:
            root_check = await self._ssh.run(
                controller,
                "id -u",
                timeout=self._timeout,
                mutating=False,
            )
        except Exception as exc:
            return {
                "controller": controller,
                "status": "rejected",
                "reason": "root_check_failed",
                "error_type": type(exc).__name__,
                "message": self._redact(str(exc))[:1000],
                "probe": initial,
            }
        root_stdout = getattr(root_check, "stdout", "").strip()
        if getattr(root_check, "exit_code", 1) != 0 or root_stdout != "0":
            return {
                "controller": controller,
                "status": "rejected",
                "reason": "root_ssh_required",
                "root_check": {
                    "exit_code": getattr(root_check, "exit_code", None),
                    "stdout": self._redact(root_stdout)[:200],
                    "stderr": self._redact(getattr(root_check, "stderr", ""))[:1000],
                },
                "probe": initial,
            }
        mutations: list[dict[str, Any]] = []
        for command in (
            f"podman restart {_CONTAINER}",
            CRUCIBLE_MCP_SERVICE_START_COMMAND,
        ):
            try:
                result = await self._ssh.run(
                    controller,
                    command,
                    timeout=60,
                    mutating=True,
                )
            except Exception as exc:
                mutations.append(
                    {
                        "command": command,
                        "status": "indeterminate",
                        "error_type": type(exc).__name__,
                        "message": self._redact(str(exc))[:1000],
                    }
                )
                break
            exit_code = getattr(result, "exit_code", 1)
            mutations.append(
                {
                    "command": command,
                    "status": "ok" if exit_code == 0 else "failed",
                    "exit_code": exit_code,
                    "stdout": self._redact(getattr(result, "stdout", ""))[:2000],
                    "stderr": self._redact(getattr(result, "stderr", ""))[:2000],
                }
            )
            if exit_code == 0:
                break
        mutation_ok = bool(mutations and mutations[-1]["status"] == "ok")
        probe: dict[str, Any] | None = None
        for attempt in range(6):
            probe = await self.probe(
                controller,
                health_host=health_host,
                port=port,
                token=token,
                scheme=scheme,
                trust=trust,
            )
            if probe["classification"] == "healthy":
                break
            if attempt < 5:
                await asyncio.sleep(2)
        verified = probe is not None and probe["classification"] == "healthy"
        if any(item["status"] == "indeterminate" for item in mutations):
            status = "indeterminate"
        elif not mutation_ok:
            status = "mutation_failed"
        elif verified:
            status = "ok"
        else:
            status = "failed"
        return {
            "controller": controller,
            "status": status,
            "mutation_ok": mutation_ok,
            "verified": verified,
            "mutations": mutations,
            "probe": probe,
        }
