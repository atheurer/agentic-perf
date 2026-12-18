"""Tests for Jumpstarter orphaned lease sweep."""

from __future__ import annotations

import json
import re
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _jmp_leases_json(leases: list[dict]) -> str:
    """Build jmp get leases -o json output."""
    return json.dumps({"leases": leases})


class TestLeaseNameParsing:
    """Test the ticket ID extraction regex."""

    _TICKET_RE = re.compile(r"^(perf-[0-9a-f]{8})(?:-|$)", re.IGNORECASE)

    def test_standard_lease_name(self):
        m = self._TICKET_RE.match("perf-abcd1234")
        assert m and m.group(1) == "perf-abcd1234"

    def test_suffixed_lease_name(self):
        m = self._TICKET_RE.match("perf-abcd1234-2")
        assert m and m.group(1) == "perf-abcd1234"

    def test_retry_suffix(self):
        m = self._TICKET_RE.match("perf-abcd1234-retry-2")
        assert m and m.group(1) == "perf-abcd1234"

    def test_uuid_not_matched(self):
        m = self._TICKET_RE.match("019f6a02-23e9-7d53-b537-489691750758")
        assert m is None

    def test_other_name_not_matched(self):
        m = self._TICKET_RE.match("some-other-lease")
        assert m is None

    def test_uppercase_matched(self):
        m = self._TICKET_RE.match("PERF-ABCD1234")
        assert m and m.group(1) == "PERF-ABCD1234"


class TestLeaseReleaseStatuses:
    """Test which statuses trigger lease release."""

    def test_release_statuses(self):
        """Only truly terminal statuses trigger lease release."""
        from providers.resource.jumpstarter_lifecycle import (
            LEASE_RELEASE_STATUSES as _LEASE_RELEASE_STATUSES,
        )

        assert "closed" in _LEASE_RELEASE_STATUSES

    def test_non_terminal_not_released(self):
        """Non-terminal statuses do not trigger release."""
        from providers.resource.jumpstarter_lifecycle import (
            LEASE_RELEASE_STATUSES as _LEASE_RELEASE_STATUSES,
        )

        # Human decision point — lease kept for resume
        assert "awaiting_customer_guidance" not in _LEASE_RELEASE_STATUSES
        # Not terminal — transitions to closed
        assert "retrospective_pending" not in _LEASE_RELEASE_STATUSES
        # Active pipeline statuses
        assert "executing_benchmark" not in _LEASE_RELEASE_STATUSES
        assert "awaiting_provision" not in _LEASE_RELEASE_STATUSES
        assert "awaiting_hardware" not in _LEASE_RELEASE_STATUSES


class TestSweepIntegration:
    @pytest.mark.asyncio
    async def test_sweep_releases_closed_lease(self):
        """Full sweep releases lease for closed ticket."""
        from providers.resource.jumpstarter_lifecycle import (
            sweep_orphaned_leases as _sweep_orphaned_leases,
        )

        leases_json = _jmp_leases_json([{"name": "perf-abcd1234"}])
        sub_calls = []

        def _mock_run(cmd, **kwargs):
            sub_calls.append(cmd)
            result = MagicMock()
            if "get" in cmd:
                result.returncode = 0
                result.stdout = leases_json.encode()
            else:
                result.returncode = 0
            return result

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"status": "closed"}

        mock_client = AsyncMock()
        mock_client.get.return_value = mock_resp
        runner = MagicMock()
        runner.run = AsyncMock(side_effect=_mock_run)

        with (
            patch(
                "providers.resource.jumpstarter_lifecycle.AuditedSubprocessRunner",
                return_value=runner,
            ),
            patch("httpx.AsyncClient") as MockClient,
        ):
            MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            MockClient.return_value.__aexit__ = AsyncMock()
            await _sweep_orphaned_leases("http://localhost:8090")

        delete_cmds = [c for c in sub_calls if "delete" in c]
        assert len(delete_cmds) == 1
        assert "perf-abcd1234" in delete_cmds[0]
        delete_call = next(
            call for call in runner.run.call_args_list if "delete" in call.args[0]
        )
        assert delete_call.kwargs["system_context"] is True

    @pytest.mark.asyncio
    async def test_sweep_skips_active_lease(self):
        """Sweep does not release lease for active ticket."""
        from providers.resource.jumpstarter_lifecycle import (
            sweep_orphaned_leases as _sweep_orphaned_leases,
        )

        leases_json = _jmp_leases_json([{"name": "perf-abcd1234"}])
        sub_calls = []

        def _mock_run(cmd, **kwargs):
            sub_calls.append(cmd)
            result = MagicMock()
            result.returncode = 0
            result.stdout = leases_json.encode()
            return result

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "status": "executing_benchmark",
        }

        mock_client = AsyncMock()
        mock_client.get.return_value = mock_resp
        runner = MagicMock()
        runner.run = AsyncMock(side_effect=_mock_run)

        with (
            patch(
                "providers.resource.jumpstarter_lifecycle.AuditedSubprocessRunner",
                return_value=runner,
            ),
            patch("httpx.AsyncClient") as MockClient,
        ):
            MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            MockClient.return_value.__aexit__ = AsyncMock()
            await _sweep_orphaned_leases("http://localhost:8090")

        delete_cmds = [c for c in sub_calls if "delete" in c]
        assert len(delete_cmds) == 0

    @pytest.mark.asyncio
    async def test_sweep_skips_404_lease(self):
        """Sweep skips lease when ticket doesn't exist (other deployment)."""
        from providers.resource.jumpstarter_lifecycle import (
            sweep_orphaned_leases as _sweep_orphaned_leases,
        )

        leases_json = _jmp_leases_json([{"name": "perf-deadbeef"}])
        sub_calls = []

        def _mock_run(cmd, **kwargs):
            sub_calls.append(cmd)
            result = MagicMock()
            result.returncode = 0
            result.stdout = leases_json.encode()
            return result

        mock_resp = MagicMock()
        mock_resp.status_code = 404

        mock_client = AsyncMock()
        mock_client.get.return_value = mock_resp
        runner = MagicMock()
        runner.run = AsyncMock(side_effect=_mock_run)

        with (
            patch(
                "providers.resource.jumpstarter_lifecycle.AuditedSubprocessRunner",
                return_value=runner,
            ),
            patch("httpx.AsyncClient") as MockClient,
        ):
            MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            MockClient.return_value.__aexit__ = AsyncMock()
            await _sweep_orphaned_leases("http://localhost:8090")

        delete_cmds = [c for c in sub_calls if "delete" in c]
        assert len(delete_cmds) == 0

    @pytest.mark.asyncio
    async def test_sweep_ignores_non_ticket_leases(self):
        """Sweep ignores leases with non-ticket names."""
        from providers.resource.jumpstarter_lifecycle import (
            sweep_orphaned_leases as _sweep_orphaned_leases,
        )

        leases_json = _jmp_leases_json(
            [
                {"name": "019f6a02-23e9-7d53-b537-489691750758"},
                {"name": "some-other-lease"},
            ]
        )
        sub_calls = []

        def _mock_run(cmd, **kwargs):
            sub_calls.append(cmd)
            result = MagicMock()
            result.returncode = 0
            result.stdout = leases_json.encode()
            return result

        runner = MagicMock()
        runner.run = AsyncMock(side_effect=_mock_run)
        with patch(
            "providers.resource.jumpstarter_lifecycle.AuditedSubprocessRunner",
            return_value=runner,
        ):
            await _sweep_orphaned_leases("http://localhost:8090")

        delete_cmds = [c for c in sub_calls if "delete" in c]
        assert len(delete_cmds) == 0

    @pytest.mark.asyncio
    async def test_sweep_empty_leases(self):
        """Empty lease list is a no-op."""
        from providers.resource.jumpstarter_lifecycle import (
            sweep_orphaned_leases as _sweep_orphaned_leases,
        )

        sub_calls = []

        def _mock_run(cmd, **kwargs):
            sub_calls.append(cmd)
            result = MagicMock()
            result.returncode = 0
            result.stdout = _jmp_leases_json([]).encode()
            return result

        runner = MagicMock()
        runner.run = AsyncMock(side_effect=_mock_run)
        with patch(
            "providers.resource.jumpstarter_lifecycle.AuditedSubprocessRunner",
            return_value=runner,
        ):
            await _sweep_orphaned_leases("http://localhost:8090")

        delete_cmds = [c for c in sub_calls if "delete" in c]
        assert len(delete_cmds) == 0


class TestSweepSkipObservability:
    """The 404 skip must be visible exactly once per lease."""

    @pytest.mark.asyncio
    async def test_unknown_ticket_skip_is_logged_once_per_lease(self, caplog):
        import logging

        from providers.resource import jumpstarter_lifecycle
        from providers.resource.jumpstarter_lifecycle import (
            sweep_orphaned_leases as _sweep_orphaned_leases,
        )

        # Isolate the module-level skip-report set for this test.
        saved = set(jumpstarter_lifecycle._reported_unknown_skips)
        jumpstarter_lifecycle._reported_unknown_skips.clear()
        try:
            leases_json = _jmp_leases_json([{"name": "perf-deadbeef"}])

            def _mock_run(cmd, **kwargs):
                result = MagicMock()
                if "get" in cmd:
                    result.returncode = 0
                    result.stdout = leases_json.encode()
                else:
                    result.returncode = 0
                return result

            mock_resp = MagicMock()
            mock_resp.status_code = 404
            mock_client = AsyncMock()
            mock_client.get.return_value = mock_resp
            runner = MagicMock()
            runner.run = AsyncMock(side_effect=_mock_run)

            with (
                patch(
                    "providers.resource.jumpstarter_lifecycle.AuditedSubprocessRunner",
                    return_value=runner,
                ),
                patch("httpx.AsyncClient") as MockClient,
            ):
                MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
                MockClient.return_value.__aexit__ = AsyncMock()
                with caplog.at_level(logging.WARNING):
                    # Two sweep cycles over the same foreign lease.
                    await _sweep_orphaned_leases("http://localhost:8090")
                    await _sweep_orphaned_leases("http://localhost:8090")

            skip_logs = [
                r.message
                for r in caplog.records
                if "Skipping perf-deadbeef" in r.message
            ]
            assert len(skip_logs) == 1
            assert "PERF-DEADBEEF" in skip_logs[0]
        finally:
            jumpstarter_lifecycle._reported_unknown_skips.clear()
            jumpstarter_lifecycle._reported_unknown_skips.update(saved)


class TestSweepUnknownTicketReclaim:
    """Unknown-ticket leases are skipped only while they may be in use."""

    @staticmethod
    def _sweep_once(leases_json: str, mock_client):
        from providers.resource.jumpstarter_lifecycle import (
            sweep_orphaned_leases as _sweep_orphaned_leases,
        )

        def _mock_run(cmd, **kwargs):
            result = MagicMock()
            if "get" in cmd:
                result.returncode = 0
                result.stdout = leases_json.encode()
            else:
                result.returncode = 0
            return result

        runner = MagicMock()
        runner.run = AsyncMock(side_effect=_mock_run)

        with (
            patch(
                "providers.resource.jumpstarter_lifecycle.AuditedSubprocessRunner",
                return_value=runner,
            ),
            patch("httpx.AsyncClient") as MockClient,
        ):
            MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            MockClient.return_value.__aexit__ = AsyncMock()
            import asyncio

            asyncio.run(_sweep_orphaned_leases("http://localhost:8090"))
        return runner

    @pytest.mark.asyncio
    async def test_ended_unknown_ticket_lease_is_reclaimed(self) -> None:
        """An ended lease holds no board: pure CR clutter, safe to delete."""
        import json as _json

        from providers.resource import jumpstarter_lifecycle
        from providers.resource.jumpstarter_lifecycle import (
            sweep_orphaned_leases as _sweep,
        )

        saved = set(jumpstarter_lifecycle._reported_unknown_skips)
        jumpstarter_lifecycle._reported_unknown_skips.clear()
        try:
            leases = _json.dumps(
                {
                    "leases": [
                        {
                            "name": "perf-deadbeef",
                            "effective_end_time": "2026-12-08T10:00:00Z",
                            "effective_begin_time": "2026-12-08T08:00:00Z",
                            "duration": 7200.0,
                        }
                    ]
                }
            )

            def _mock_run(cmd, **kwargs):
                result = MagicMock()
                if "get" in cmd:
                    result.returncode = 0
                    result.stdout = leases.encode()
                else:
                    result.returncode = 0
                return result

            mock_resp = MagicMock()
            mock_resp.status_code = 404
            mock_client = AsyncMock()
            mock_client.get.return_value = mock_resp
            runner = MagicMock()
            runner.run = AsyncMock(side_effect=_mock_run)

            with (
                patch(
                    "providers.resource.jumpstarter_lifecycle.AuditedSubprocessRunner",
                    return_value=runner,
                ),
                patch("httpx.AsyncClient") as MockClient,
            ):
                MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
                MockClient.return_value.__aexit__ = AsyncMock()
                await _sweep("http://localhost:8090")

            delete_cmds = [
                c.args[0] for c in runner.run.call_args_list if "delete" in c.args[0]
            ]
            assert len(delete_cmds) == 1
            assert "perf-deadbeef" in delete_cmds[0]
        finally:
            jumpstarter_lifecycle._reported_unknown_skips.clear()
            jumpstarter_lifecycle._reported_unknown_skips.update(saved)

    @pytest.mark.asyncio
    async def test_live_aged_out_unknown_ticket_lease_is_reclaimed(self) -> None:
        """A live lease cannot outlive its duration; past duration+margin
        it is reclaimable even though its ticket 404s (archived locally)."""
        import json as _json
        from datetime import datetime, timedelta, timezone

        from providers.resource import jumpstarter_lifecycle
        from providers.resource.jumpstarter_lifecycle import (
            sweep_orphaned_leases as _sweep,
        )

        saved = set(jumpstarter_lifecycle._reported_unknown_skips)
        jumpstarter_lifecycle._reported_unknown_skips.clear()
        try:
            # Began 4h ago with a 2h duration: 2h past expiry + margin.
            begin = (datetime.now(timezone.utc) - timedelta(hours=4)).isoformat()
            leases = _json.dumps(
                {
                    "leases": [
                        {
                            "name": "perf-aaaabbbb",
                            "effective_begin_time": begin,
                            "duration": 7200.0,
                        }
                    ]
                }
            )

            def _mock_run(cmd, **kwargs):
                result = MagicMock()
                if "get" in cmd:
                    result.returncode = 0
                    result.stdout = leases.encode()
                else:
                    result.returncode = 0
                return result

            mock_resp = MagicMock()
            mock_resp.status_code = 404
            mock_client = AsyncMock()
            mock_client.get.return_value = mock_resp
            runner = MagicMock()
            runner.run = AsyncMock(side_effect=_mock_run)

            with (
                patch(
                    "providers.resource.jumpstarter_lifecycle.AuditedSubprocessRunner",
                    return_value=runner,
                ),
                patch("httpx.AsyncClient") as MockClient,
            ):
                MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
                MockClient.return_value.__aexit__ = AsyncMock()
                await _sweep("http://localhost:8090")

            delete_cmds = [
                c.args[0] for c in runner.run.call_args_list if "delete" in c.args[0]
            ]
            assert len(delete_cmds) == 1
            assert "perf-aaaabbbb" in delete_cmds[0]
        finally:
            jumpstarter_lifecycle._reported_unknown_skips.clear()
            jumpstarter_lifecycle._reported_unknown_skips.update(saved)

    @pytest.mark.asyncio
    async def test_live_recent_unknown_ticket_lease_is_still_skipped(self) -> None:
        """Within its lifetime, an unknown-ticket lease may be another
        deployment's: skipped (the existing behavior)."""
        import json as _json
        from datetime import datetime, timedelta, timezone

        from providers.resource import jumpstarter_lifecycle
        from providers.resource.jumpstarter_lifecycle import (
            sweep_orphaned_leases as _sweep,
        )

        saved = set(jumpstarter_lifecycle._reported_unknown_skips)
        jumpstarter_lifecycle._reported_unknown_skips.clear()
        try:
            begin = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
            leases = _json.dumps(
                {
                    "leases": [
                        {
                            "name": "perf-bbbbcccc",
                            "effective_begin_time": begin,
                            "duration": 7200.0,
                        }
                    ]
                }
            )

            def _mock_run(cmd, **kwargs):
                result = MagicMock()
                if "get" in cmd:
                    result.returncode = 0
                    result.stdout = leases.encode()
                else:
                    result.returncode = 0
                return result

            mock_resp = MagicMock()
            mock_resp.status_code = 404
            mock_client = AsyncMock()
            mock_client.get.return_value = mock_resp
            runner = MagicMock()
            runner.run = AsyncMock(side_effect=_mock_run)

            with (
                patch(
                    "providers.resource.jumpstarter_lifecycle.AuditedSubprocessRunner",
                    return_value=runner,
                ),
                patch("httpx.AsyncClient") as MockClient,
            ):
                MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
                MockClient.return_value.__aexit__ = AsyncMock()
                await _sweep("http://localhost:8090")

            delete_cmds = [
                c.args[0] for c in runner.run.call_args_list if "delete" in c.args[0]
            ]
            assert delete_cmds == []
        finally:
            jumpstarter_lifecycle._reported_unknown_skips.clear()
            jumpstarter_lifecycle._reported_unknown_skips.update(saved)

    @pytest.mark.asyncio
    async def test_unparseable_timestamps_are_not_reclaimed(self) -> None:
        """Missing/unparseable timestamps: not provably safe, skip."""
        import json as _json

        from providers.resource import jumpstarter_lifecycle
        from providers.resource.jumpstarter_lifecycle import (
            sweep_orphaned_leases as _sweep,
        )

        saved = set(jumpstarter_lifecycle._reported_unknown_skips)
        jumpstarter_lifecycle._reported_unknown_skips.clear()
        try:
            leases = _json.dumps({"leases": [{"name": "perf-ccccdddd"}]})

            def _mock_run(cmd, **kwargs):
                result = MagicMock()
                if "get" in cmd:
                    result.returncode = 0
                    result.stdout = leases.encode()
                else:
                    result.returncode = 0
                return result

            mock_resp = MagicMock()
            mock_resp.status_code = 404
            mock_client = AsyncMock()
            mock_client.get.return_value = mock_resp
            runner = MagicMock()
            runner.run = AsyncMock(side_effect=_mock_run)

            with (
                patch(
                    "providers.resource.jumpstarter_lifecycle.AuditedSubprocessRunner",
                    return_value=runner,
                ),
                patch("httpx.AsyncClient") as MockClient,
            ):
                MockClient.return_value.__aenter__ = AsyncMock(return_value=mock_client)
                MockClient.return_value.__aexit__ = AsyncMock()
                await _sweep("http://localhost:8090")

            delete_cmds = [
                c.args[0] for c in runner.run.call_args_list if "delete" in c.args[0]
            ]
            assert delete_cmds == []
        finally:
            jumpstarter_lifecycle._reported_unknown_skips.clear()
            jumpstarter_lifecycle._reported_unknown_skips.update(saved)
