"""Tests for infrastructure error detection and variant retry blocking.

Covers the fix for #439: when flash fails with an infrastructure error
(TaskGroup, ExceptionGroup, U-Boot timeout), the platform agent must
not speculatively retry with a different image variant.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest

from providers.resource.jumpstarter_provision import (
    ProvisionResult,
    is_infrastructure_error,
)

# ── is_infrastructure_error classification ────────────────────────────


class TestIsInfrastructureError:
    """Test the infrastructure error classifier."""

    def test_exception_group_is_infra(self):
        exc = ExceptionGroup("tasks", [RuntimeError("boom")])
        assert is_infrastructure_error(exc) is True

    def test_base_exception_group_is_infra(self):
        exc = BaseExceptionGroup("tasks", [RuntimeError("boom")])
        assert is_infrastructure_error(exc) is True

    def test_uboot_timeout_is_infra(self):
        exc = RuntimeError("Failed to get U-Boot prompt after 120s")
        assert is_infrastructure_error(exc) is True

    def test_connection_refused_is_infra(self):
        exc = ConnectionRefusedError("connection refused")
        assert is_infrastructure_error(exc) is True

    def test_connection_reset_is_infra(self):
        exc = ConnectionResetError("connection reset by peer")
        assert is_infrastructure_error(exc) is True

    def test_connection_timed_out_is_infra(self):
        exc = TimeoutError("connection timed out")
        assert is_infrastructure_error(exc) is True

    def test_grpc_error_is_infra(self):
        exc = RuntimeError("gRPC call failed: UNAVAILABLE")
        assert is_infrastructure_error(exc) is True

    def test_lease_expired_is_infra(self):
        exc = RuntimeError("lease expired during provisioning")
        assert is_infrastructure_error(exc) is True

    def test_network_unreachable_is_infra(self):
        exc = OSError("network is unreachable")
        assert is_infrastructure_error(exc) is True

    def test_image_not_found_is_not_infra(self):
        exc = RuntimeError("404: image not found at https://example.com/img.xz")
        assert is_infrastructure_error(exc) is False

    def test_auth_error_is_not_infra(self):
        exc = RuntimeError("401 Unauthorized: access denied")
        assert is_infrastructure_error(exc) is False

    def test_generic_flash_error_is_not_infra(self):
        exc = RuntimeError("flash checksum mismatch")
        assert is_infrastructure_error(exc) is False

    def test_value_error_is_not_infra(self):
        exc = ValueError("invalid image URL")
        assert is_infrastructure_error(exc) is False

    def test_nested_exception_group_is_infra(self):
        inner = ExceptionGroup("inner", [RuntimeError("Failed to get U-Boot prompt")])
        outer = ExceptionGroup("outer", [inner])
        assert is_infrastructure_error(outer) is True


# ── ProvisionResult.infrastructure_error field ────────────────────────


class TestProvisionResultInfraField:
    """Test that ProvisionResult carries the infrastructure_error flag."""

    def test_default_is_false(self):
        r = ProvisionResult()
        assert r.infrastructure_error is False

    def test_can_set_true(self):
        r = ProvisionResult(infrastructure_error=True)
        assert r.infrastructure_error is True


# ── provision_platform variant retry blocking ────────────────────────


class TestVariantRetryBlocking:
    """Test that the platform server blocks variant retries after infra errors."""

    @pytest.fixture(autouse=True)
    def _reset_server_state(self):
        """Reset module-level state between tests."""
        import agents.platform.server as srv

        srv._last_infra_error = None
        srv._last_infra_variant = None
        srv._initialized = True
        srv._ticket = {
            "id": "T-TEST",
            "custom_fields": {
                "resource_provider": "jumpstarter",
                "jumpstarter_flash": {
                    "flash_targets": [
                        {"url": "https://example.com/image.xz"},
                    ],
                    "ssh_public_key": "ssh-ed25519 AAAA test",
                },
                "resource_provider_metadata": {
                    "exporter_name": "board-01",
                    "lease_id": "lease-123",
                },
            },
        }
        yield
        srv._last_infra_error = None
        srv._last_infra_variant = None

    @pytest.mark.asyncio
    async def test_variant_blocked_after_infra_error(self):
        """After an infra error, calling with a different variant is rejected."""
        import agents.platform.server as srv

        # Simulate a previous infrastructure failure
        srv._last_infra_error = "INFRASTRUCTURE_ERROR: TaskGroup failed"

        result_json = await srv.provision_platform(image_variant="ps-regular")
        result = json.loads(result_json)

        assert result["success"] is False
        assert result["infrastructure_error"] is True
        assert "infrastructure" in result["error"].lower()
        assert "image variant" in result["error"].lower()

    @pytest.mark.asyncio
    async def test_only_changed_variant_is_blocked_after_infra_error(self):
        """Repeating the same variant is allowed; changing it is rejected."""
        import agents.platform.server as srv

        infra_result = ProvisionResult(
            success=False,
            infrastructure_error=True,
            diagnostics=["INFRASTRUCTURE_ERROR: test environment failure"],
        )

        with patch(
            "providers.resource.jumpstarter_provision.provision_jumpstarter",
            new_callable=AsyncMock,
            return_value=infra_result,
        ) as mock_provision:
            first_json = await srv.provision_platform(image_variant="ps-regular")
            same_variant_json = await srv.provision_platform(image_variant="ps-regular")
            changed_variant_json = await srv.provision_platform(image_variant="qa")
            default_variant_json = await srv.provision_platform(image_variant="")

        first = json.loads(first_json)
        same_variant = json.loads(same_variant_json)
        changed_variant = json.loads(changed_variant_json)
        default_variant = json.loads(default_variant_json)
        assert first["infrastructure_error"] is True
        assert same_variant["infrastructure_error"] is True
        assert changed_variant["infrastructure_error"] is True
        assert "changing the image variant" in changed_variant["error"].lower()
        assert default_variant["infrastructure_error"] is True
        assert "changing the image variant" in default_variant["error"].lower()
        assert mock_provision.await_count == 2

    @pytest.mark.asyncio
    async def test_no_variant_allowed_after_infra_error(self):
        """After an infra error, calling without a variant still proceeds."""
        import agents.platform.server as srv

        srv._last_infra_error = "INFRASTRUCTURE_ERROR: TaskGroup failed"

        infra_result = ProvisionResult(
            success=False,
            infrastructure_error=True,
            diagnostics=["INFRASTRUCTURE_ERROR: still broken"],
        )

        with patch(
            "providers.resource.jumpstarter_provision.provision_jumpstarter",
            new_callable=AsyncMock,
            return_value=infra_result,
        ):
            result_json = await srv.provision_platform(image_variant="")
            result = json.loads(result_json)

        # Should proceed (not short-circuit) since no variant change
        assert result["infrastructure_error"] is True

    @pytest.mark.asyncio
    async def test_infra_error_tracked_from_result(self):
        """Infrastructure error from provision result sets the tracking flag."""
        import agents.platform.server as srv

        infra_result = ProvisionResult(
            success=False,
            infrastructure_error=True,
            diagnostics=[
                "Flash failed",
                "INFRASTRUCTURE_ERROR: test environment failure",
            ],
        )

        with patch(
            "providers.resource.jumpstarter_provision.provision_jumpstarter",
            new_callable=AsyncMock,
            return_value=infra_result,
        ):
            await srv.provision_platform()

        assert srv._last_infra_error is not None
        assert "INFRASTRUCTURE_ERROR" in srv._last_infra_error

    @pytest.mark.asyncio
    async def test_successful_provision_clears_infra_flag(self):
        """A successful provision clears any previous infra error tracking."""
        import agents.platform.server as srv

        srv._last_infra_error = "previous failure"

        success_result = ProvisionResult(
            success=True,
            ip="10.0.0.1",
            infrastructure_error=False,
        )

        with patch(
            "providers.resource.jumpstarter_provision.provision_jumpstarter",
            new_callable=AsyncMock,
            return_value=success_result,
        ):
            await srv.provision_platform()

        assert srv._last_infra_error is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("payload", "expected_error"),
        [
            (
                {
                    "success": False,
                    "status": "failed",
                    "host_results": {"node.example": {"status": "failed"}},
                },
                True,
            ),
            (
                {
                    "success": False,
                    "status": "partial",
                    "host_results": {"node.example": {"status": "verified"}},
                },
                True,
            ),
            (
                {
                    "success": True,
                    "status": "success",
                    "host_results": {"node.example": {"status": "verified"}},
                },
                False,
            ),
        ],
    )
    async def test_foreman_outcome_sets_mcp_error_flag(self, payload, expected_error):
        import agents.platform.server as srv

        srv._ticket = {
            "id": "T-TEST",
            "custom_fields": {
                "directives": {
                    "platform_reinstall": {
                        "provider": "foreman",
                        "os": "RHEL 10.0",
                    }
                }
            },
        }
        with patch(
            "agents.platform.foreman_workflow.provision_foreman",
            new_callable=AsyncMock,
            return_value=payload,
        ):
            result = await srv.provision_platform()

        assert result.is_error is expected_error
        assert json.loads(result.content[0].text) == payload
        assert result.structured_content == payload

    @pytest.mark.asyncio
    async def test_non_infra_failure_allows_variant_retry(self):
        """A non-infra failure should allow retrying with a different variant."""
        import agents.platform.server as srv

        # First call: non-infra failure
        image_result = ProvisionResult(
            success=False,
            infrastructure_error=False,
            diagnostics=["Flash failed: checksum mismatch"],
        )

        with patch(
            "providers.resource.jumpstarter_provision.provision_jumpstarter",
            new_callable=AsyncMock,
            return_value=image_result,
        ):
            await srv.provision_platform()

        assert srv._last_infra_error is None

        # Second call with different variant should proceed
        with patch(
            "providers.resource.jumpstarter_provision.provision_jumpstarter",
            new_callable=AsyncMock,
            return_value=image_result,
        ) as mock_prov:
            await srv.provision_platform(image_variant="ps-regular")

        mock_prov.assert_called_once()

    @pytest.mark.asyncio
    async def test_infra_error_in_json_response(self):
        """The infrastructure_error flag appears in the JSON response."""
        import agents.platform.server as srv

        infra_result = ProvisionResult(
            success=False,
            infrastructure_error=True,
            diagnostics=["INFRASTRUCTURE_ERROR: U-Boot timeout"],
        )

        with patch(
            "providers.resource.jumpstarter_provision.provision_jumpstarter",
            new_callable=AsyncMock,
            return_value=infra_result,
        ):
            result_json = await srv.provision_platform()
            result = json.loads(result_json)

        assert "infrastructure_error" in result
        assert result["infrastructure_error"] is True
        assert result["success"] is False


# ── Prompt guidance ──────────────────────────────────────────────────


class TestPromptInfraGuidance:
    """Verify the system prompt mentions infrastructure error handling."""

    def test_prompt_mentions_infrastructure_error(self):
        from agents.platform.prompts import PLATFORM_SYSTEM_PROMPT

        assert "infrastructure_error" in PLATFORM_SYSTEM_PROMPT

    def test_prompt_warns_against_variant_change_for_infra(self):
        from agents.platform.prompts import PLATFORM_SYSTEM_PROMPT

        assert "NEVER change the image variant" in PLATFORM_SYSTEM_PROMPT


# ── tunnel death classification and reconnect ────────────────────────


class TestIsTunnelDead:
    """A dead tunnel is recoverable by reconnecting; other errors are not."""

    @pytest.mark.parametrize(
        "message",
        [
            (
                "DriverCall 'stop' failed with gRPC UNAVAILABLE: failed to connect "
                "to all addresses; last error: UNKNOWN: "
                "unix:/tmp/jumpstarter-x/socket: connection attempt timed out "
                "before receiving SETTINGS frame"
            ),
            "AioRpcError: UNAVAILABLE:recvmsg:Connection reset by peer (104)",
            "ExporterUnreachableError: Exporter did not respond to initial connection",
            "Stream removed: transport is closing",
        ],
    )
    def test_tunnel_dead_messages(self, message: str) -> None:
        from providers.resource.jumpstarter_provision import is_tunnel_dead

        assert is_tunnel_dead(RuntimeError(message)) is True

    @pytest.mark.parametrize(
        "message",
        [
            "Failed to get U-Boot prompt after 120s",
            "invalid argument: bad flash bundle",
            "permission denied",
        ],
    )
    def test_non_tunnel_errors(self, message: str) -> None:
        from providers.resource.jumpstarter_provision import is_tunnel_dead

        assert is_tunnel_dead(RuntimeError(message)) is False

    def test_repr_is_used_so_nested_groups_match(self) -> None:
        from providers.resource.jumpstarter_provision import is_tunnel_dead

        inner = RuntimeError("UNAVAILABLE: failed to connect to all addresses")
        exc = ExceptionGroup("task group", [inner])
        assert is_tunnel_dead(exc) is True


class TestFlashAbortsOnDeadTunnel:
    """A dead tunnel must unwind to the caller, not retry on the same client."""

    @pytest.mark.asyncio
    async def test_dead_tunnel_raises_instead_of_retrying(self) -> None:
        from unittest.mock import MagicMock

        from providers.resource.jumpstarter_provision import (
            ProvisionResult,
            TunnelDeadError,
            _run_provision_steps,
        )

        client = MagicMock()
        client.storage.flash = MagicMock(
            side_effect=RuntimeError(
                "DriverCall 'stop' failed with gRPC UNAVAILABLE: failed to "
                "connect to all addresses; last error: UNKNOWN: "
                "unix:/tmp/jumpstarter-x/socket: connection attempt timed out "
                "before receiving SETTINGS frame"
            )
        )
        result = ProvisionResult(board_name="board")
        diag: list[str] = []

        with pytest.raises(TunnelDeadError):
            await _run_provision_steps(
                client,
                "https://example.test/image.simg.xz",
                "ssh-rsa AAAA",
                result,
                diag,
            )

        # The dead client is not retried, and no probe runs on it.
        assert client.storage.flash.call_count == 1
        client.power.off.assert_not_called()
        assert any("tunnel lost" in line.lower() for line in diag)

    @pytest.mark.asyncio
    async def test_non_tunnel_error_still_retries_in_place(self) -> None:
        from unittest.mock import MagicMock, patch

        from providers.resource.jumpstarter_provision import (
            ProvisionResult,
            _run_provision_steps,
        )

        client = MagicMock()
        client.storage.flash = MagicMock(
            side_effect=RuntimeError("Failed to get U-Boot prompt after 120s")
        )
        result = ProvisionResult(board_name="board")
        diag: list[str] = []

        with patch(
            "providers.resource.jumpstarter_provision._probe_board_after_flash_failure",
            new_callable=AsyncMock,
        ) as probe:
            out = await _run_provision_steps(
                client,
                "https://example.test/image.simg.xz",
                "ssh-rsa AAAA",
                result,
                diag,
            )

        assert client.storage.flash.call_count == 2  # original + retry
        probe.assert_awaited_once()
        assert out.success is False


class TestProvisionAsyncReconnectLoop:
    """The two-attempt loop in _provision_async must reconnect with a fresh
    tunnel when the first one dies, and fail gracefully when both die."""

    @staticmethod
    def _mock_sdk(steps_side_effect):
        """Build the sys.modules injection and mocks the existing tests use."""
        from types import ModuleType
        from unittest.mock import MagicMock

        class AsyncContext:
            def __init__(self, value):
                self.value = value

            async def __aenter__(self):
                return self.value

            async def __aexit__(self, exc_type, exc, traceback):
                return False

        portal = MagicMock()
        lease = MagicMock(name="lease-123", exporter_name="board-1")
        lease.serve_unix_async.return_value = AsyncContext("/tmp/jumpstarter.sock")
        client = MagicMock()
        config = MagicMock()
        config.lease_async.return_value = AsyncContext(lease)

        client_module = ModuleType("jumpstarter.client.client")
        client_module.client_from_path = MagicMock(return_value=AsyncContext(client))
        config_module = ModuleType("jumpstarter.config.client")
        config_module.ClientConfigV1Alpha1 = MagicMock()
        config_module.ClientConfigV1Alpha1.from_file.return_value = config

        return portal, config, client_module, config_module

    @pytest.mark.asyncio
    async def test_second_attempt_succeeds_after_tunnel_death(self) -> None:
        """Attempt 1 dies with TunnelDeadError; attempt 2 provisions."""
        import sys
        from types import ModuleType
        from unittest.mock import patch

        from providers.resource.jumpstarter_provision import (
            ProvisionResult,
            TunnelDeadError,
            _provision_async,
        )

        succeed = ProvisionResult(success=True, board_name="board-1")

        def steps_side_effect(*args, **kwargs):
            if steps_side_effect.calls == 0:
                steps_side_effect.calls += 1
                raise TunnelDeadError("UNAVAILABLE: connection attempt timed out")
            steps_side_effect.calls += 1
            return succeed

        steps_side_effect.calls = 0

        portal, config, client_module, config_module = self._mock_sdk(steps_side_effect)

        class AsyncContext:
            def __init__(self, value):
                self.value = value

            async def __aenter__(self):
                return self.value

            async def __aexit__(self, exc_type, exc, traceback):
                return False

        with (
            patch(
                "anyio.from_thread.BlockingPortal", return_value=AsyncContext(portal)
            ),
            patch.dict(
                sys.modules,
                {
                    "jumpstarter": ModuleType("jumpstarter"),
                    "jumpstarter.client": ModuleType("jumpstarter.client"),
                    "jumpstarter.client.client": client_module,
                    "jumpstarter.config": ModuleType("jumpstarter.config"),
                    "jumpstarter.config.client": config_module,
                },
            ),
            patch(
                "providers.resource.jumpstarter_provision._run_provision_steps",
                side_effect=steps_side_effect,
            ),
            patch("providers.resource.jumpstarter_provision._write_flash_diagnostics"),
        ):
            result = await _provision_async(
                lease_name="lease-123",
                flash_url="https://example.test/image.simg.xz",
                ssh_public_key="ssh-rsa AAAA",
                board_name="board-1",
                client_config_path="/tmp/client.yaml",
            )

        assert result is succeed
        assert steps_side_effect.calls == 2
        # Two full lease/socket/client chains were opened.
        assert config.lease_async.call_count == 2

    @pytest.mark.asyncio
    async def test_both_attempts_die_returns_infrastructure_error(self) -> None:
        """Both tunnel attempts fail; result is returned with infra flag."""
        import sys
        from types import ModuleType
        from unittest.mock import patch

        from providers.resource.jumpstarter_provision import (
            TunnelDeadError,
            _provision_async,
        )

        portal, config, client_module, config_module = self._mock_sdk(None)

        class AsyncContext:
            def __init__(self, value):
                self.value = value

            async def __aenter__(self):
                return self.value

            async def __aexit__(self, exc_type, exc, traceback):
                return False

        with (
            patch(
                "anyio.from_thread.BlockingPortal", return_value=AsyncContext(portal)
            ),
            patch.dict(
                sys.modules,
                {
                    "jumpstarter": ModuleType("jumpstarter"),
                    "jumpstarter.client": ModuleType("jumpstarter.client"),
                    "jumpstarter.client.client": client_module,
                    "jumpstarter.config": ModuleType("jumpstarter.config"),
                    "jumpstarter.config.client": config_module,
                },
            ),
            patch(
                "providers.resource.jumpstarter_provision._run_provision_steps",
                side_effect=TunnelDeadError(
                    "UNAVAILABLE: connection attempt timed out "
                    "before receiving SETTINGS frame"
                ),
            ),
            patch(
                "providers.resource.jumpstarter_provision._write_flash_diagnostics"
            ) as mock_write,
        ):
            result = await _provision_async(
                lease_name="lease-123",
                flash_url="https://example.test/image.simg.xz",
                ssh_public_key="ssh-rsa AAAA",
                board_name="board-1",
                client_config_path="/tmp/client.yaml",
            )

        assert result.success is False
        assert result.infrastructure_error is True
        assert config.lease_async.call_count == 2
        assert any("Tunnel lost" in d for d in result.diagnostics)
        mock_write.assert_called_once()


class TestExceptionGroupWrappedTunnelDeath:
    """The SDK wraps TunnelDeadError in an ExceptionGroup; the reconnect
    loop must still catch it."""

    @pytest.mark.asyncio
    async def test_exception_group_containing_tunnel_dead_is_caught(self) -> None:
        """A TunnelDeadError wrapped in ExceptionGroup triggers reconnect."""
        import sys
        from types import ModuleType
        from unittest.mock import MagicMock, patch

        from providers.resource.jumpstarter_provision import (
            ProvisionResult,
            TunnelDeadError,
            _provision_async,
        )

        succeed = ProvisionResult(success=True, board_name="board-1")

        def steps_side_effect(*args, **kwargs):
            if steps_side_effect.calls == 0:
                steps_side_effect.calls += 1
                # The SDK's task group wraps the TunnelDeadError
                raise ExceptionGroup(
                    "task group",
                    [TunnelDeadError("UNAVAILABLE: SETTINGS frame timeout")],
                )
            steps_side_effect.calls += 1
            return succeed

        steps_side_effect.calls = 0

        class AsyncContext:
            def __init__(self, value):
                self.value = value

            async def __aenter__(self):
                return self.value

            async def __aexit__(self, exc_type, exc, traceback):
                return False

        portal = MagicMock()
        lease = MagicMock(name="lease-123", exporter_name="board-1")
        lease.serve_unix_async.return_value = AsyncContext("/tmp/jumpstarter.sock")
        client = MagicMock()
        config = MagicMock()
        config.lease_async.return_value = AsyncContext(lease)

        client_module = ModuleType("jumpstarter.client.client")
        client_module.client_from_path = MagicMock(return_value=AsyncContext(client))
        config_module = ModuleType("jumpstarter.config.client")
        config_module.ClientConfigV1Alpha1 = MagicMock()
        config_module.ClientConfigV1Alpha1.from_file.return_value = config

        with (
            patch(
                "anyio.from_thread.BlockingPortal", return_value=AsyncContext(portal)
            ),
            patch.dict(
                sys.modules,
                {
                    "jumpstarter": ModuleType("jumpstarter"),
                    "jumpstarter.client": ModuleType("jumpstarter.client"),
                    "jumpstarter.client.client": client_module,
                    "jumpstarter.config": ModuleType("jumpstarter.config"),
                    "jumpstarter.config.client": config_module,
                },
            ),
            patch(
                "providers.resource.jumpstarter_provision._run_provision_steps",
                side_effect=steps_side_effect,
            ),
            patch("providers.resource.jumpstarter_provision._write_flash_diagnostics"),
        ):
            result = await _provision_async(
                lease_name="lease-123",
                flash_url="https://example.test/image.simg.xz",
                ssh_public_key="ssh-rsa AAAA",
                board_name="board-1",
                client_config_path="/tmp/client.yaml",
            )

        assert result is succeed
        assert steps_side_effect.calls == 2
        assert config.lease_async.call_count == 2

    @pytest.mark.asyncio
    async def test_exception_group_without_tunnel_dead_reraises(self) -> None:
        """An ExceptionGroup without TunnelDeadError is not caught."""
        import sys
        from types import ModuleType
        from unittest.mock import MagicMock, patch

        from providers.resource.jumpstarter_provision import _provision_async

        class AsyncContext:
            def __init__(self, value):
                self.value = value

            async def __aenter__(self):
                return self.value

            async def __aexit__(self, exc_type, exc, traceback):
                return False

        portal = MagicMock()
        lease = MagicMock(name="lease-123", exporter_name="board-1")
        lease.serve_unix_async.return_value = AsyncContext("/tmp/jumpstarter.sock")
        client = MagicMock()
        config = MagicMock()
        config.lease_async.return_value = AsyncContext(lease)

        client_module = ModuleType("jumpstarter.client.client")
        client_module.client_from_path = MagicMock(return_value=AsyncContext(client))
        config_module = ModuleType("jumpstarter.config.client")
        config_module.ClientConfigV1Alpha1 = MagicMock()
        config_module.ClientConfigV1Alpha1.from_file.return_value = config

        with (
            patch(
                "anyio.from_thread.BlockingPortal", return_value=AsyncContext(portal)
            ),
            patch.dict(
                sys.modules,
                {
                    "jumpstarter": ModuleType("jumpstarter"),
                    "jumpstarter.client": ModuleType("jumpstarter.client"),
                    "jumpstarter.client.client": client_module,
                    "jumpstarter.config": ModuleType("jumpstarter.config"),
                    "jumpstarter.config.client": config_module,
                },
            ),
            patch(
                "providers.resource.jumpstarter_provision._run_provision_steps",
                side_effect=ExceptionGroup(
                    "task group", [RuntimeError("some other error")]
                ),
            ),
            patch("providers.resource.jumpstarter_provision._write_flash_diagnostics"),
        ):
            with pytest.raises(ExceptionGroup):
                await _provision_async(
                    lease_name="lease-123",
                    flash_url="https://example.test/image.simg.xz",
                    ssh_public_key="ssh-rsa AAAA",
                    board_name="board-1",
                    client_config_path="/tmp/client.yaml",
                )


class TestLeaseReleasedDuringFlash:
    """An ended lease must not be retried: no reconnect can bring it back."""

    @pytest.mark.parametrize(
        "message",
        [
            "lease perf-9c1e9de5 released",
            "LeaseError: lease has already been released",
            "FAILED_PRECONDITION: no such lease",
        ],
    )
    def test_detected_as_lease_released(self, message: str) -> None:
        from providers.resource.jumpstarter_provision import is_lease_released

        assert is_lease_released(RuntimeError(message)) is True

    def test_tunnel_death_is_not_lease_released(self) -> None:
        from providers.resource.jumpstarter_provision import is_lease_released

        exc = RuntimeError(
            "failed to connect to all addresses; last error: UNKNOWN: "
            "unix:/tmp/x/socket: connection attempt timed out before "
            "receiving SETTINGS frame"
        )
        assert is_lease_released(exc) is False

    @pytest.mark.asyncio
    async def test_flash_raises_lease_released_not_tunnel_dead(self) -> None:
        from unittest.mock import MagicMock

        from providers.resource.jumpstarter_provision import (
            LeaseReleasedError,
            ProvisionResult,
            _run_provision_steps,
        )

        client = MagicMock()
        client.storage.flash = MagicMock(
            side_effect=RuntimeError("lease perf-9c1e9de5 released")
        )
        result = ProvisionResult(board_name="board")
        diag: list[str] = []

        with pytest.raises(LeaseReleasedError):
            await _run_provision_steps(
                client,
                "https://example.test/image.simg.xz",
                "ssh-rsa AAAA",
                result,
                diag,
            )
        assert client.storage.flash.call_count == 1
        assert any("lease ended during provisioning" in d.lower() for d in diag)

    @pytest.mark.asyncio
    async def test_provision_async_does_not_retry_a_released_lease(self) -> None:
        """One attempt only: a released lease cannot be reattached."""
        import sys
        from types import ModuleType
        from unittest.mock import MagicMock, patch

        from providers.resource.jumpstarter_provision import (
            LeaseReleasedError,
            _provision_async,
        )

        class AsyncContext:
            def __init__(self, value):
                self.value = value

            async def __aenter__(self):
                return self.value

            async def __aexit__(self, exc_type, exc, traceback):
                return False

        portal = MagicMock()
        lease = MagicMock(name="lease-123", exporter_name="board-1")
        lease.serve_unix_async.return_value = AsyncContext("/tmp/jumpstarter.sock")
        client = MagicMock()
        config = MagicMock()
        config.lease_async.return_value = AsyncContext(lease)

        client_module = ModuleType("jumpstarter.client.client")
        client_module.client_from_path = MagicMock(return_value=AsyncContext(client))
        config_module = ModuleType("jumpstarter.config.client")
        config_module.ClientConfigV1Alpha1 = MagicMock()
        config_module.ClientConfigV1Alpha1.from_file.return_value = config

        with (
            patch(
                "anyio.from_thread.BlockingPortal", return_value=AsyncContext(portal)
            ),
            patch.dict(
                sys.modules,
                {
                    "jumpstarter": ModuleType("jumpstarter"),
                    "jumpstarter.client": ModuleType("jumpstarter.client"),
                    "jumpstarter.client.client": client_module,
                    "jumpstarter.config": ModuleType("jumpstarter.config"),
                    "jumpstarter.config.client": config_module,
                },
            ),
            patch(
                "providers.resource.jumpstarter_provision._run_provision_steps",
                side_effect=LeaseReleasedError("lease perf-9c1e9de5 released"),
            ),
            patch("providers.resource.jumpstarter_provision._write_flash_diagnostics"),
        ):
            result = await _provision_async(
                lease_name="lease-123",
                flash_url="https://example.test/image.simg.xz",
                ssh_public_key="ssh-rsa AAAA",
                board_name="board-1",
                client_config_path="/tmp/client.yaml",
            )

        assert result.success is False
        assert result.infrastructure_error is True
        # Only one lease was acquired: no reconnect attempt for a dead lease.
        assert config.lease_async.call_count == 1
        assert any("ended during provisioning" in d for d in result.diagnostics)


class TestLeaseAuditInstrumentation:
    """The client-side record that proves whether we could have released a lease."""

    def test_reattaching_by_name_does_not_release(self) -> None:
        from providers.resource.jumpstarter_provision import lease_release_on_exit

        # Provisioning always reattaches by name, so the SDK must not delete.
        assert lease_release_on_exit("perf-9c1e9de5") is False

    def test_empty_lease_name_would_release(self) -> None:
        import os

        from providers.resource.jumpstarter_provision import lease_release_on_exit

        previous = os.environ.pop("JMP_LEASE", None)
        try:
            assert lease_release_on_exit("") is True
        finally:
            if previous is not None:
                os.environ["JMP_LEASE"] = previous

    def test_jmp_lease_env_suppresses_release(self) -> None:
        import os

        from providers.resource.jumpstarter_provision import lease_release_on_exit

        previous = os.environ.get("JMP_LEASE")
        os.environ["JMP_LEASE"] = "perf-abc12345"
        try:
            assert lease_release_on_exit("") is False
        finally:
            if previous is None:
                os.environ.pop("JMP_LEASE", None)
            else:
                os.environ["JMP_LEASE"] = previous

    @pytest.mark.asyncio
    async def test_acquisition_is_logged_with_release_flag(self, caplog) -> None:
        """Managed runs log lease acquisition and release_on_exit=False."""
        import logging
        import sys
        from types import ModuleType
        from unittest.mock import MagicMock, patch

        from providers.resource.jumpstarter_provision import _provision_async

        class AsyncContext:
            def __init__(self, value):
                self.value = value

            async def __aenter__(self):
                return self.value

            async def __aexit__(self, exc_type, exc, traceback):
                return False

        portal = MagicMock()
        lease = MagicMock(exporter_name="board-1")
        lease.name = "perf-abc12345"
        lease.serve_unix_async.return_value = AsyncContext("/tmp/jumpstarter.sock")
        client = MagicMock()
        config = MagicMock()
        config.lease_async.return_value = AsyncContext(lease)

        client_module = ModuleType("jumpstarter.client.client")
        client_module.client_from_path = MagicMock(return_value=AsyncContext(client))
        config_module = ModuleType("jumpstarter.config.client")
        config_module.ClientConfigV1Alpha1 = MagicMock()
        config_module.ClientConfigV1Alpha1.from_file.return_value = config

        from providers.resource.jumpstarter_provision import ProvisionResult

        with (
            patch(
                "anyio.from_thread.BlockingPortal", return_value=AsyncContext(portal)
            ),
            patch.dict(
                sys.modules,
                {
                    "jumpstarter": ModuleType("jumpstarter"),
                    "jumpstarter.client": ModuleType("jumpstarter.client"),
                    "jumpstarter.client.client": client_module,
                    "jumpstarter.config": ModuleType("jumpstarter.config"),
                    "jumpstarter.config.client": config_module,
                },
            ),
            patch(
                "providers.resource.jumpstarter_provision._run_provision_steps",
                return_value=ProvisionResult(success=True),
            ),
            caplog.at_level(
                logging.INFO, logger="providers.resource.jumpstarter_provision"
            ),
        ):
            await _provision_async(
                lease_name="perf-abc12345",
                flash_url="https://example.test/image.simg.xz",
                ssh_public_key="ssh-rsa AAAA",
                board_name="board-1",
                client_config_path="/tmp/client.yaml",
            )

        assert "lease-audit] acquire lease=perf-abc12345" in caplog.text
        assert "release_on_exit=False" in caplog.text


class TestRawLeaseReleasedClassification:
    """A raw SDK LeaseError must be classified as lease-ended, not image-related.

    The SDK raises ``LeaseError("lease X released")`` as a plain exception
    while entering ``lease_async()`` (the status monitor sees the Released
    condition). Without normalization it escapes the reconnect loop
    unclassified, ``infrastructure_error`` stays False, and the platform
    agent may retry another image variant against a lease that no longer
    exists.
    """

    def test_raw_lease_released_text_is_infrastructure(self) -> None:
        from providers.resource.jumpstarter_provision import is_infrastructure_error

        exc = RuntimeError("LeaseError: lease lease-123 released")
        assert is_infrastructure_error(exc) is True

    def test_raw_lease_already_released_is_infrastructure(self) -> None:
        from providers.resource.jumpstarter_provision import is_infrastructure_error

        exc = RuntimeError(
            'lease "namespaces/jumpstarter-lab/leases/perf-1" has already been released'
        )
        assert is_infrastructure_error(exc) is True

    @pytest.mark.asyncio
    async def test_raw_lease_error_at_acquisition_stops_without_reconnect(
        self,
    ) -> None:
        """lease_async() entry raising LeaseError('released') is terminal."""
        import sys
        from types import ModuleType
        from unittest.mock import MagicMock, patch

        from providers.resource.jumpstarter_provision import _provision_async

        class RaisingContext:
            async def __aenter__(self):
                raise RuntimeError("LeaseError: lease lease-123 released")

            async def __aexit__(self, exc_type, exc, traceback):
                return False

        config = MagicMock()
        config.lease_async.return_value = RaisingContext()

        client_module = ModuleType("jumpstarter.client.client")
        client_module.client_from_path = MagicMock()
        config_module = ModuleType("jumpstarter.config.client")
        config_module.ClientConfigV1Alpha1 = MagicMock()
        config_module.ClientConfigV1Alpha1.from_file.return_value = config

        with (
            patch("anyio.from_thread.BlockingPortal", return_value=AsyncMock()),
            patch.dict(
                sys.modules,
                {
                    "jumpstarter": ModuleType("jumpstarter"),
                    "jumpstarter.client": ModuleType("jumpstarter.client"),
                    "jumpstarter.client.client": client_module,
                    "jumpstarter.config": ModuleType("jumpstarter.config"),
                    "jumpstarter.config.client": config_module,
                },
            ),
            patch(
                "providers.resource.jumpstarter_provision._write_flash_diagnostics"
            ) as mock_write,
        ):
            result = await _provision_async(
                lease_name="lease-123",
                flash_url="https://example.test/image.simg.xz",
                ssh_public_key="ssh-rsa AAAA",
                board_name="board-1",
                client_config_path="/tmp/client.yaml",
            )

        assert result.success is False
        assert result.infrastructure_error is True
        assert any("Lease ended" in d for d in result.diagnostics)
        # A released lease cannot be reconnected: exactly one attempt.
        assert config.lease_async.call_count == 1
        mock_write.assert_called_once()

    @pytest.mark.asyncio
    async def test_flash_retry_lease_released_sets_infra_and_skips_probe(
        self,
    ) -> None:
        """exc2 in the in-place flash retry is classified, not just exc."""
        from unittest.mock import MagicMock, patch

        from providers.resource.jumpstarter_provision import (
            ProvisionResult,
            _run_provision_steps,
        )

        client = MagicMock()
        # First flash fails non-fatally, retry fails because the lease ended.
        client.storage.flash = MagicMock(
            side_effect=[
                RuntimeError("pexpect EOF on U-Boot prompt"),
                RuntimeError("LeaseError: lease lease-123 released"),
            ]
        )
        result = ProvisionResult(board_name="board")
        diag: list[str] = []

        with patch(
            "providers.resource.jumpstarter_provision._probe_board_after_flash_failure",
            new_callable=AsyncMock,
        ) as probe:
            out = await _run_provision_steps(
                client,
                "https://example.test/image.simg.xz",
                "ssh-rsa AAAA",
                result,
                diag,
            )

        assert client.storage.flash.call_count == 2
        # No probe against a vanished lease.
        probe.assert_not_awaited()
        assert out.success is False
        assert out.infrastructure_error is True
        assert any("lease ended" in line.lower() for line in diag)


class TestCancellationPropagation:
    """A cancellation bundled into a group must propagate, never be retried."""

    @pytest.mark.asyncio
    async def test_group_with_cancellation_propagates(self) -> None:
        import sys
        from types import ModuleType
        from unittest.mock import MagicMock, patch

        from providers.resource.jumpstarter_provision import (
            TunnelDeadError,
            _provision_async,
        )

        # The SDK's task group can bundle the cancellation that tore it down
        # with the tunnel error that triggered the teardown.
        # CancelledError is a BaseException, so the group is a
        # BaseExceptionGroup — exactly what the SDK's task group produces.
        dying_group = BaseExceptionGroup(
            "task group",
            [asyncio.CancelledError(), TunnelDeadError("SETTINGS frame timeout")],
        )

        class AsyncContext:
            def __init__(self, value):
                self.value = value

            async def __aenter__(self):
                return self.value

            async def __aexit__(self, exc_type, exc, traceback):
                return False

        lease = MagicMock(name="lease-123", exporter_name="board-1")
        lease.serve_unix_async.return_value = AsyncContext("/tmp/sock")
        config = MagicMock()
        config.lease_async.return_value = AsyncContext(lease)

        client_module = ModuleType("jumpstarter.client.client")
        client_module.client_from_path = MagicMock()
        config_module = ModuleType("jumpstarter.config.client")
        config_module.ClientConfigV1Alpha1 = MagicMock()
        config_module.ClientConfigV1Alpha1.from_file.return_value = config

        with (
            patch("anyio.from_thread.BlockingPortal", return_value=AsyncMock()),
            patch.dict(
                sys.modules,
                {
                    "jumpstarter": ModuleType("jumpstarter"),
                    "jumpstarter.client": ModuleType("jumpstarter.client"),
                    "jumpstarter.client.client": client_module,
                    "jumpstarter.config": ModuleType("jumpstarter.config"),
                    "jumpstarter.config.client": config_module,
                },
            ),
            patch(
                "providers.resource.jumpstarter_provision._run_provision_steps",
                side_effect=dying_group,
            ),
        ):
            with pytest.raises(BaseException):
                await _provision_async(
                    lease_name="lease-123",
                    flash_url="https://example.test/i.simg.xz",
                    ssh_public_key="ssh-rsa AAAA",
                    board_name="board-1",
                    client_config_path="/tmp/client.yaml",
                )

        # The cancellation was not retried on a second attempt.
        assert config.lease_async.call_count == 1


class TestNestedGroupClassification:
    """Deeply nested task groups must still classify their leaves."""

    @pytest.mark.asyncio
    async def test_two_level_group_with_raw_tunnel_text_reconnects(self) -> None:
        """A raw (non-marker) tunnel error nested two levels deep is caught."""
        import sys
        from types import ModuleType
        from unittest.mock import MagicMock, patch

        from providers.resource.jumpstarter_provision import (
            ProvisionResult,
            _provision_async,
        )

        succeed = ProvisionResult(success=True, board_name="board-1")
        calls = {"n": 0}

        def steps_side_effect(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                # Raw AioRpcError-style text, nested two levels deep, and
                # NOT a TunnelDeadError instance.
                inner = ExceptionGroup(
                    "inner",
                    [
                        RuntimeError(
                            "gRPC UNAVAILABLE: connection attempt timed out "
                            "before receiving SETTINGS frame"
                        )
                    ],
                )
                raise ExceptionGroup("outer", [inner])
            return succeed

        class AsyncContext:
            def __init__(self, value):
                self.value = value

            async def __aenter__(self):
                return self.value

            async def __aexit__(self, exc_type, exc, traceback):
                return False

        lease = MagicMock(name="lease-123", exporter_name="board-1")
        lease.serve_unix_async.return_value = AsyncContext("/tmp/sock")
        config = MagicMock()
        config.lease_async.return_value = AsyncContext(lease)

        client_module = ModuleType("jumpstarter.client.client")
        client_module.client_from_path = MagicMock(return_value=AsyncContext(object()))
        config_module = ModuleType("jumpstarter.config.client")
        config_module.ClientConfigV1Alpha1 = MagicMock()
        config_module.ClientConfigV1Alpha1.from_file.return_value = config

        with (
            patch("anyio.from_thread.BlockingPortal", return_value=AsyncMock()),
            patch.dict(
                sys.modules,
                {
                    "jumpstarter": ModuleType("jumpstarter"),
                    "jumpstarter.client": ModuleType("jumpstarter.client"),
                    "jumpstarter.client.client": client_module,
                    "jumpstarter.config": ModuleType("jumpstarter.config"),
                    "jumpstarter.config.client": config_module,
                },
            ),
            patch(
                "providers.resource.jumpstarter_provision._run_provision_steps",
                side_effect=steps_side_effect,
            ),
        ):
            result = await _provision_async(
                lease_name="lease-123",
                flash_url="https://example.test/i.simg.xz",
                ssh_public_key="ssh-rsa AAAA",
                board_name="board-1",
                client_config_path="/tmp/client.yaml",
            )

        assert result is succeed
        assert config.lease_async.call_count == 2


class TestStageTunnelCoverage:
    """Tunnel death at any stage unwinds instead of retrying a dead client."""

    @pytest.mark.asyncio
    async def test_power_on_tunnel_death_unwinds(self) -> None:
        from unittest.mock import MagicMock, patch

        from providers.resource.jumpstarter_provision import (
            ProvisionResult,
            TunnelDeadError,
            _run_provision_steps,
        )

        client = MagicMock()
        client.storage.flash = MagicMock(return_value=None)
        client.power.on = MagicMock(
            side_effect=RuntimeError(
                "gRPC UNAVAILABLE: unix:/tmp/jumpstarter-x/socket: "
                "connection attempt timed out before receiving SETTINGS frame"
            )
        )
        result = ProvisionResult(board_name="board")
        diag: list[str] = []

        with (
            patch("providers.resource.jumpstarter_provision._BOOT_WAIT", 0),
            patch("asyncio.sleep", new_callable=AsyncMock) as sleep,
        ):
            with pytest.raises(TunnelDeadError):
                await _run_provision_steps(
                    client,
                    "https://example.test/i.simg.xz",
                    "ssh-rsa AAAA",
                    result,
                    diag,
                )

        # No boot wait or address retries ran against the dead client.
        sleep.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_ip_discovery_tunnel_death_fails_fast(self) -> None:
        """No 30/45/60s recovery sleeps when the tunnel is dead."""
        from unittest.mock import MagicMock, patch

        from providers.resource.jumpstarter_provision import (
            ProvisionResult,
            TunnelDeadError,
            _run_provision_steps,
        )

        client = MagicMock()
        client.storage.flash = MagicMock(return_value=None)
        client.power.on = MagicMock(return_value=None)
        client.tcp.address = MagicMock(
            side_effect=RuntimeError(
                "failed to connect to all addresses; connection attempt "
                "timed out before receiving SETTINGS frame"
            )
        )
        result = ProvisionResult(board_name="board")
        diag: list[str] = []

        with (
            patch("providers.resource.jumpstarter_provision._BOOT_WAIT", 0),
            patch("asyncio.sleep", new_callable=AsyncMock) as sleep,
        ):
            with pytest.raises(TunnelDeadError):
                await _run_provision_steps(
                    client,
                    "https://example.test/i.simg.xz",
                    "ssh-rsa AAAA",
                    result,
                    diag,
                )

        # Only the boot wait (patched to 0s) ran; the 30/45/60s recovery
        # backoff never started.
        assert sleep.await_count == 1

    @pytest.mark.asyncio
    async def test_ip_retry_tunnel_death_stops_backoff(self) -> None:
        """A tunnel death during the retry loop stops further backoff."""
        from unittest.mock import MagicMock, patch

        from providers.resource.jumpstarter_provision import (
            ProvisionResult,
            TunnelDeadError,
            _run_provision_steps,
        )

        client = MagicMock()
        client.storage.flash = MagicMock(return_value=None)
        client.power.on = MagicMock(return_value=None)
        # First address call fails non-fatally; the recovery power cycle
        # then shows the tunnel is dead.
        client.tcp.address = MagicMock(
            side_effect=RuntimeError("board rebooting, address not ready")
        )
        client.power.cycle = MagicMock(
            side_effect=RuntimeError(
                "UNAVAILABLE: transport is closing; failed to connect to all addresses"
            )
        )
        result = ProvisionResult(board_name="board")
        diag: list[str] = []

        with (
            patch("providers.resource.jumpstarter_provision._BOOT_WAIT", 0),
            patch("asyncio.sleep", new_callable=AsyncMock) as sleep,
        ):
            with pytest.raises(TunnelDeadError):
                await _run_provision_steps(
                    client,
                    "https://example.test/i.simg.xz",
                    "ssh-rsa AAAA",
                    result,
                    diag,
                )

        # The power cycle's tunnel death stopped the loop before any
        # recovery sleep: only the boot wait (patched to 0s) ran.
        assert sleep.await_count == 1

    @pytest.mark.asyncio
    async def test_ssh_injection_tunnel_death_unwinds(self) -> None:
        import sys
        from types import ModuleType
        from unittest.mock import MagicMock, patch

        from providers.resource.jumpstarter_provision import (
            ProvisionResult,
            TunnelDeadError,
            _run_provision_steps,
        )

        client = MagicMock()
        client.storage.flash = MagicMock(return_value=None)
        client.power.on = MagicMock(return_value=None)
        client.tcp.address = MagicMock(return_value="10.0.0.42:12345")

        def _ssh_run(options, cmd):
            raise RuntimeError(
                "gRPC UNAVAILABLE: connection attempt timed out before "
                "receiving SETTINGS frame"
            )

        client.ssh.run = MagicMock(side_effect=_ssh_run)
        result = ProvisionResult(board_name="board")
        diag: list[str] = []

        # The ssh driver package is an optional extra and is absent in CI:
        # inject a fake module the way test_platform_agent.py does, so the
        # import inside _run_provision_steps succeeds and the test reaches
        # the ssh.run call whose tunnel death must unwind.
        ssh_client_module = ModuleType("jumpstarter_driver_ssh.client")
        ssh_client_module.SSHCommandRunOptions = MagicMock()  # type: ignore[attr-defined]
        reachable = MagicMock()
        with (
            patch("providers.resource.jumpstarter_provision._BOOT_WAIT", 0),
            patch("asyncio.sleep", new_callable=AsyncMock),
            patch("socket.create_connection", return_value=reachable),
            patch.dict(
                sys.modules,
                {"jumpstarter_driver_ssh.client": ssh_client_module},
            ),
        ):
            with pytest.raises(TunnelDeadError):
                await _run_provision_steps(
                    client,
                    "https://example.test/i.simg.xz",
                    "ssh-rsa AAAA",
                    result,
                    diag,
                )

    @pytest.mark.asyncio
    async def test_flash_retry_tunnel_death_raises_for_reconnect(self) -> None:
        """A tunnel death on the flash retry unwinds instead of returning."""
        from unittest.mock import MagicMock

        from providers.resource.jumpstarter_provision import (
            ProvisionResult,
            TunnelDeadError,
            _run_provision_steps,
        )

        client = MagicMock()
        client.storage.flash = MagicMock(
            side_effect=[
                RuntimeError("pexpect EOF on U-Boot prompt"),
                RuntimeError(
                    "UNAVAILABLE: connection attempt timed out before "
                    "receiving SETTINGS frame"
                ),
            ]
        )
        result = ProvisionResult(board_name="board")
        diag: list[str] = []

        with pytest.raises(TunnelDeadError):
            await _run_provision_steps(
                client,
                "https://example.test/i.simg.xz",
                "ssh-rsa AAAA",
                result,
                diag,
            )

        assert client.storage.flash.call_count == 2
        assert any("tunnel lost" in line.lower() for line in diag)


class TestMixedGroupPropagation:
    """A group must classify uniformly before it is reduced to one leaf."""

    @pytest.mark.asyncio
    async def test_mixed_tunnel_group_is_not_treated_as_tunnel_dead(self) -> None:
        """A tunnel error bundled with an image failure is not 'a tunnel
        error': it must not be converted to TunnelDeadError (which would
        reconnect and fully reflash, silently discarding the image
        failure). It takes the ordinary flash-failure path: one in-place
        retry, both leaves preserved in diagnostics, infra flag set."""
        from unittest.mock import MagicMock, patch

        from providers.resource.jumpstarter_provision import (
            ProvisionResult,
            _run_provision_steps,
        )

        client = MagicMock()
        client.storage.flash = MagicMock(
            side_effect=ExceptionGroup(
                "task group",
                [
                    RuntimeError(
                        "gRPC UNAVAILABLE: connection attempt timed out "
                        "before receiving SETTINGS frame"
                    ),
                    RuntimeError("image corrupt: pexpect EOF on U-Boot prompt"),
                ],
            )
        )
        result = ProvisionResult(board_name="board")
        diag: list[str] = []

        with patch(
            "providers.resource.jumpstarter_provision._probe_board_after_flash_failure",
            new_callable=AsyncMock,
        ):
            out = await _run_provision_steps(
                client,
                "https://example.test/i.simg.xz",
                "ssh-rsa AAAA",
                result,
                diag,
            )

        # Standard in-place flash retry (not a tunnel reconnect).
        assert client.storage.flash.call_count == 2
        assert out.success is False
        # The full group, both leaves, is preserved in diagnostics.
        joined = "\n".join(diag)
        assert "SETTINGS frame" in joined
        assert "image corrupt" in joined
        # A group is infrastructure by classification, so variant retry
        # is blocked and the failure is reported as environmental.
        assert out.infrastructure_error is True

    @pytest.mark.asyncio
    async def test_keyboard_interrupt_in_group_propagates(self) -> None:
        """An interrupt bundled with a tunnel error must never be retried."""
        from unittest.mock import MagicMock

        from providers.resource.jumpstarter_provision import (
            ProvisionResult,
            _run_provision_steps,
        )

        client = MagicMock()
        client.storage.flash = MagicMock(
            side_effect=BaseExceptionGroup(
                "task group",
                [
                    KeyboardInterrupt(),
                    RuntimeError(
                        "UNAVAILABLE: connection attempt timed out before "
                        "receiving SETTINGS frame"
                    ),
                ],
            )
        )
        result = ProvisionResult(board_name="board")
        diag: list[str] = []

        with pytest.raises(BaseExceptionGroup):
            await _run_provision_steps(
                client,
                "https://example.test/i.simg.xz",
                "ssh-rsa AAAA",
                result,
                diag,
            )

        assert client.storage.flash.call_count == 1

    @pytest.mark.asyncio
    async def test_uniform_tunnel_group_still_reconnects(self) -> None:
        """All-tunnel groups keep the reconnect behavior (regression)."""
        import sys
        from types import ModuleType
        from unittest.mock import MagicMock, patch

        from providers.resource.jumpstarter_provision import (
            ProvisionResult,
            TunnelDeadError,
            _provision_async,
        )

        succeed = ProvisionResult(success=True, board_name="board-1")

        def steps_side_effect(*args, **kwargs):
            if steps_side_effect.calls == 0:
                steps_side_effect.calls += 1
                raise ExceptionGroup(
                    "tg",
                    [
                        TunnelDeadError("SETTINGS frame timeout"),
                        TunnelDeadError("failed to connect to all addresses"),
                    ],
                )
            steps_side_effect.calls += 1
            return succeed

        steps_side_effect.calls = 0

        class AsyncContext:
            def __init__(self, value):
                self.value = value

            async def __aenter__(self):
                return self.value

            async def __aexit__(self, *a):
                return False

        lease = MagicMock(name="lease-123", exporter_name="board-1")
        lease.serve_unix_async.return_value = AsyncContext("/tmp/sock")
        config = MagicMock()
        config.lease_async.return_value = AsyncContext(lease)

        client_module = ModuleType("jumpstarter.client.client")
        client_module.client_from_path = MagicMock(return_value=AsyncContext(object()))
        config_module = ModuleType("jumpstarter.config.client")
        config_module.ClientConfigV1Alpha1 = MagicMock()
        config_module.ClientConfigV1Alpha1.from_file.return_value = config

        with (
            patch("anyio.from_thread.BlockingPortal", return_value=AsyncMock()),
            patch.dict(
                sys.modules,
                {
                    "jumpstarter": ModuleType("jumpstarter"),
                    "jumpstarter.client": ModuleType("jumpstarter.client"),
                    "jumpstarter.client.client": client_module,
                    "jumpstarter.config": ModuleType("jumpstarter.config"),
                    "jumpstarter.config.client": config_module,
                },
            ),
            patch(
                "providers.resource.jumpstarter_provision._run_provision_steps",
                side_effect=steps_side_effect,
            ),
        ):
            result = await _provision_async(
                lease_name="lease-123",
                flash_url="https://example.test/i.simg.xz",
                ssh_public_key="ssh-rsa AAAA",
                board_name="board-1",
                client_config_path="/tmp/client.yaml",
            )

        assert result is succeed
        assert config.lease_async.call_count == 2


class TestPerAttemptRebuild:
    """The reconnect attempt must not inherit the dead channel."""

    @pytest.mark.asyncio
    async def test_config_and_portal_are_rebuilt_per_attempt(self) -> None:
        """Attempt 2 gets a fresh ClientConfig and BlockingPortal, so a
        channel cached inside either object cannot survive the retry."""
        import sys
        from types import ModuleType
        from unittest.mock import MagicMock, patch

        from providers.resource.jumpstarter_provision import (
            ProvisionResult,
            TunnelDeadError,
            _provision_async,
        )

        succeed = ProvisionResult(success=True, board_name="board-1")

        def steps_side_effect(*args, **kwargs):
            if steps_side_effect.calls == 0:
                steps_side_effect.calls += 1
                raise TunnelDeadError("SETTINGS frame timeout")
            steps_side_effect.calls += 1
            return succeed

        steps_side_effect.calls = 0

        class AsyncContext:
            def __init__(self, value):
                self.value = value

            async def __aenter__(self):
                return self.value

            async def __aexit__(self, *a):
                return False

        lease = MagicMock(name="lease-123", exporter_name="board-1")
        lease.serve_unix_async.return_value = AsyncContext("/tmp/sock")
        config = MagicMock()
        config.lease_async.return_value = AsyncContext(lease)

        client_module = ModuleType("jumpstarter.client.client")
        client_module.client_from_path = MagicMock(return_value=AsyncContext(object()))
        config_module = ModuleType("jumpstarter.config.client")
        config_module.ClientConfigV1Alpha1 = MagicMock()
        config_module.ClientConfigV1Alpha1.from_file.return_value = config

        portals = [AsyncMock(name=f"portal-{i}") for i in range(2)]

        with (
            patch("anyio.from_thread.BlockingPortal", side_effect=portals),
            patch.dict(
                sys.modules,
                {
                    "jumpstarter": ModuleType("jumpstarter"),
                    "jumpstarter.client": ModuleType("jumpstarter.client"),
                    "jumpstarter.client.client": client_module,
                    "jumpstarter.config": ModuleType("jumpstarter.config"),
                    "jumpstarter.config.client": config_module,
                },
            ),
            patch(
                "providers.resource.jumpstarter_provision._run_provision_steps",
                side_effect=steps_side_effect,
            ),
        ):
            result = await _provision_async(
                lease_name="lease-123",
                flash_url="https://example.test/i.simg.xz",
                ssh_public_key="ssh-rsa AAAA",
                board_name="board-1",
                client_config_path="/tmp/client.yaml",
            )

        assert result is succeed
        # Both the config and the portal were constructed twice: the
        # retry cannot inherit a dead channel through either object.
        assert config_module.ClientConfigV1Alpha1.from_file.call_count == 2
        assert len(portals) == 2
