"""Independent Crucible MCP service probe, log, and restart support.

This module intentionally does not import the Crucible MCP client.  It uses
SSH and the controller's HTTP health endpoint so it remains usable when the
MCP service itself is down or wedged.
"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx

from providers.execution import AuditedAsyncHTTPClient
from providers.redaction import get_shared_redactor
from providers.skills.crucible import CRUCIBLE_MCP_SERVICE_START_COMMAND
from providers.ssh import SSHExecutor

_CONTAINER = "crucible-mcp-server"
_MAX_LOG_LINES = 2000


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
        return get_shared_redactor().redact_string(self._ticket_id or "unknown", text)[
            :4096
        ]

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
                "message": self._redact(str(exc)),
            }
        return {
            "status": "ok" if result.exit_code == 0 else "error",
            "listening": bool(getattr(result, "stdout", "").strip()),
            "exit_code": getattr(result, "exit_code", None),
            "stdout": self._redact(getattr(result, "stdout", "").strip())[:2000],
            "stderr": self._redact(getattr(result, "stderr", "").strip())[:1000],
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
                "message": self._redact(str(exc)),
            }
        if getattr(result, "exit_code", 1) != 0:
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
                "exit_code": getattr(result, "exit_code", None),
                "stderr": self._redact(stderr)[:1000],
            }
        try:
            state = json.loads(getattr(result, "stdout", ""))
        except json.JSONDecodeError:
            return {
                "status": "invalid_response",
                "stdout": self._redact(getattr(result, "stdout", "").strip())[:1000],
            }
        return {
            "status": "ok",
            "state": state if isinstance(state, dict) else {"value": state},
        }

    async def _health(
        self,
        controller: str,
        port: int,
        *,
        token: str | None,
        scheme: str,
        trust: bool,
    ) -> dict[str, Any]:
        if not token:
            return {
                "status": "skipped",
                "reason": "token_unavailable",
            }
        url = f"{scheme}://{controller}:{int(port)}/health"
        try:
            async with AuditedAsyncHTTPClient(
                timeout=self._timeout,
                verify=not trust,
            ) as client:
                response = await client.get(
                    url,
                    headers={"Authorization": f"Bearer {token}"},
                )
        except httpx.HTTPStatusError as exc:
            return {
                "status": "rejected",
                "http_status": exc.response.status_code,
                "body": self._redact(exc.response.text[:1000]),
                "error_type": type(exc).__name__,
            }
        except httpx.TransportError as exc:
            return {
                "status": "unreachable",
                "error_type": type(exc).__name__,
                "message": self._redact(str(exc)),
            }
        except Exception as exc:
            return {
                "status": "unreachable",
                "error_type": type(exc).__name__,
                "message": self._redact(str(exc)),
            }
        if 200 <= response.status_code < 300:
            return {
                "status": "ok",
                "http_status": response.status_code,
                "body": self._redact(response.text[:1000]),
            }
        return {
            "status": "rejected",
            "http_status": response.status_code,
            "body": self._redact(response.text[:1000]),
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
        state = container.get("state")
        if isinstance(state, dict):
            status = str(state.get("Status") or state.get("status") or "").lower()
            if status in {"exited", "dead", "created"}:
                return "service_unavailable"
        if health.get("status") == "unreachable":
            return "service_unavailable"
        if listener.get("listening") is False:
            return "service_unavailable"
        return "ambiguous_after_send"

    async def probe(
        self,
        controller: str,
        *,
        port: int = 8889,
        token: str | None = None,
        scheme: str = "http",
        trust: bool = False,
    ) -> dict[str, Any]:
        started = time.monotonic()
        listener, container, health = await _gather(
            self._listener(controller, port),
            self._container(controller),
            self._health(
                controller,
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
    ) -> dict[str, Any]:
        lines = max(1, min(int(lines), _MAX_LOG_LINES))
        attempts: list[dict[str, Any]] = []
        commands = [
            ("podman_logs", f"podman logs --tail {lines} --timestamps {_CONTAINER}"),
            (
                "journalctl",
                f"journalctl -u {_CONTAINER} -n {lines} --no-pager",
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
                        "message": self._redact(str(exc)),
                    }
                )
                continue
            if getattr(result, "exit_code", 1) == 0:
                output = self._redact(getattr(result, "stdout", ""))
                return {
                    "controller": controller,
                    "status": "ok",
                    "source": source,
                    "lines_requested": lines,
                    "truncated": len(output) > 64 * 1024,
                    "output": output[: 64 * 1024],
                    "attempts": attempts,
                }
            stderr = getattr(result, "stderr", "").strip()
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
                    "exit_code": getattr(result, "exit_code", None),
                    "stderr": self._redact(stderr)[:1000],
                }
            )
        return {
            "controller": controller,
            "status": "privilege_unavailable",
            "lines_requested": lines,
            "attempts": attempts,
        }

    async def restart(
        self,
        controller: str,
        *,
        approval_granted: bool,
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
        command = f"podman restart {_CONTAINER} || {CRUCIBLE_MCP_SERVICE_START_COMMAND}"
        try:
            result = await self._ssh.run(
                controller,
                command,
                timeout=60,
                mutating=True,
            )
        except Exception as exc:
            return {
                "controller": controller,
                "status": "failed",
                "error_type": type(exc).__name__,
                "message": self._redact(str(exc)),
            }
        probe = await self.probe(
            controller,
            port=port,
            token=token,
            scheme=scheme,
            trust=trust,
        )
        return {
            "controller": controller,
            "status": "ok" if probe["classification"] == "healthy" else "failed",
            "restart_exit_code": getattr(result, "exit_code", None),
            "restart_stdout": self._redact(getattr(result, "stdout", "").strip())[
                :2000
            ],
            "restart_stderr": self._redact(getattr(result, "stderr", "").strip())[
                :2000
            ],
            "probe": probe,
        }


async def _gather(*aws):
    import asyncio

    return await asyncio.gather(*aws)
