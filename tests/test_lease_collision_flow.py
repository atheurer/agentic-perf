"""A GetLease failure during a name collision must not delete the lease.

The collision path inspects the existing lease before deciding to reuse or
replace it. If the inspection itself fails (transient network error, gRPC
reset), the provider has no evidence the lease is stale — deleting it would
cancel a live allocation, which is exactly the failure this code prevents.
The safe fallback is to allocate under a suffixed lease name.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from providers.resource.jumpstarter import JumpstarterResourceProvider


class _FakeLease:
    def __init__(self, name: str) -> None:
        self.name = name


def _sdk_lease(
    *,
    exporter: str = "",
    effective_end_time: object = None,
    released: bool = False,
    selector: str = "name=nxp-s32g-vnp-rdb3-10",
    begin_seconds_ago: float = 5.0,
    duration: float = 7200.0,
) -> SimpleNamespace:
    """Shaped like jumpstarter.client.grpc.Lease from ClientService.GetLease."""
    conditions = [
        SimpleNamespace(
            type="Ready",
            status="False" if released else "True",
            reason="Released" if released else "Ready",
        )
    ]
    return SimpleNamespace(
        name="perf-collide1",
        exporter=exporter,
        exporter_name=exporter,
        selector=selector,
        duration=duration,
        effective_begin_time=datetime.now(timezone.utc)
        - timedelta(seconds=begin_seconds_ago),
        effective_end_time=effective_end_time,
        conditions=conditions,
    )


class _RecordingService:
    """ClientService double for the CreateLease/GetLease/DeleteLease loop."""

    def __init__(self, *, get_lease_result: object = None) -> None:
        self.created: list[str] = []
        self.deleted: list[str] = []
        self.looked_up: list[str] = []
        # get_lease_result: an exception to raise, an SDK-shaped lease to
        # return, or None (lease genuinely absent → "not found" error).
        self._get_lease_result = get_lease_result

    async def CreateLease(self, *, lease_id: str, **_: object) -> _FakeLease:
        if lease_id == "perf-collide1" and lease_id not in self.deleted:
            # The ticket-named lease already exists: collision. Once the
            # provider has positively deleted it, creation succeeds.
            raise RuntimeError(f'leases.jumpstarter.dev "{lease_id}" already exists')
        self.created.append(lease_id)
        return _FakeLease(lease_id)

    async def GetLease(self, *, name: str) -> object:
        self.looked_up.append(name)
        if isinstance(self._get_lease_result, BaseException):
            raise self._get_lease_result
        if self._get_lease_result is not None:
            return self._get_lease_result
        raise RuntimeError("lease not found")

    async def DeleteLease(self, *, name: str) -> None:
        self.deleted.append(name)

    async def ListExporters(self) -> SimpleNamespace:
        # Single name= selector resolution: the requested board exists.
        exporter = SimpleNamespace(
            name="nxp-s32g-vnp-rdb3-10",
            labels={"board-type": "nxp-s32g-vnp-rdb3", "target": "s32g_vnp_rdb3"},
        )
        return SimpleNamespace(exporters=[exporter])


def _provider(service: _RecordingService) -> JumpstarterResourceProvider:
    provider = JumpstarterResourceProvider(client_name="perf-ci")
    provider._service = service  # noqa: SLF001 - test double injection
    provider._channel = object()  # satisfies the connected assertion
    return provider


async def _reserve(provider: JumpstarterResourceProvider) -> dict:
    return await provider.reserve(
        {
            "jumpstarter_selector": "name=nxp-s32g-vnp-rdb3-10",
            "count": 1,
            "lease_duration_seconds": 7200,
        },
        ticket_id="PERF-COLLIDE1",
    )


@pytest.mark.asyncio
async def test_lookup_failure_never_deletes_the_colliding_lease() -> None:
    service = _RecordingService(
        get_lease_result=RuntimeError("grpc: connection reset by peer")
    )
    provider = _provider(service)

    result = await _reserve(provider)

    # The colliding lease was never deleted.
    assert service.deleted == []
    # The provider fell back to a suffixed name and succeeded.
    assert result.get("lease_id") == "perf-collide1-2"
    assert service.created == ["perf-collide1-2"]
    # It did try to inspect the colliding lease first.
    assert service.looked_up == ["perf-collide1"]


@pytest.mark.asyncio
async def test_absent_lease_falls_back_to_suffixed_name_without_delete() -> None:
    # GetLease says the lease does not exist (e.g. the controller already
    # garbage-collected it). There is nothing to delete; allocate anew.
    service = _RecordingService(get_lease_result=None)
    provider = _provider(service)

    result = await _reserve(provider)

    assert service.deleted == []
    assert result.get("lease_id") == "perf-collide1-2"


@pytest.mark.asyncio
async def test_ended_lease_is_positively_replaced() -> None:
    # The controller reports the lease as released: safe to replace.
    service = _RecordingService(
        get_lease_result=_sdk_lease(exporter="nxp-s32g-vnp-rdb3-10", released=True)
    )
    provider = _provider(service)

    result = await _reserve(provider)

    assert service.deleted == ["perf-collide1"]
    # After the delete, creation under the original name succeeds.
    assert result.get("lease_id") == "perf-collide1"
    assert service.created == ["perf-collide1"]


@pytest.mark.asyncio
async def test_live_lease_bound_to_requested_exporter_is_reused() -> None:
    service = _RecordingService(
        get_lease_result=_sdk_lease(exporter="nxp-s32g-vnp-rdb3-10")
    )
    provider = _provider(service)

    result = await _reserve(provider)

    assert service.deleted == []
    # Reuse: no new creation, the existing lease object is returned.
    assert result.get("lease_id") == "perf-collide1"
    assert service.created == []


@pytest.mark.asyncio
async def test_live_lease_bound_elsewhere_gets_a_suffixed_name() -> None:
    """A live lease on another exporter may be an in-flight allocation.

    It must not be deleted (that would cancel live work); the new request
    proceeds under a suffixed name and the old lease is reclaimed by its
    duration, the pre-dispatch cleanup, or the sweep.
    """
    service = _RecordingService(
        get_lease_result=_sdk_lease(exporter="some-other-board")
    )
    provider = _provider(service)

    result = await _reserve(provider)

    assert service.deleted == []
    assert result.get("lease_id") == "perf-collide1-2"
    assert service.created == ["perf-collide1-2"]


class TestCollisionLoopBound:
    """The stale-lease replacement must be provably terminating."""

    @pytest.mark.asyncio
    async def test_finalize_lag_moves_to_suffix_instead_of_redeleting(
        self,
    ) -> None:
        """A name that survives its own delete is abandoned, not redeleted."""
        from providers.resource.jumpstarter import JumpstarterResourceProvider

        class _LingeringService:
            """Controller whose lease CR outlives DeleteLease.

            CreateLease always reports the ticket-named lease as existing,
            and GetLease keeps returning it as ended — even after a
            successful DeleteLease. Without a deleted-names guard the
            reserve loop would delete the same name forever.
            """

            def __init__(self) -> None:
                self.created: list[str] = []
                self.deleted: list[str] = []

            async def CreateLease(self, *, lease_id: str, **_: object):
                if lease_id == "perf-collide1":
                    raise RuntimeError(
                        f'leases.jumpstarter.dev "{lease_id}" already exists'
                    )
                self.created.append(lease_id)
                return _FakeLease(lease_id)

            async def GetLease(self, *, name: str):
                # Always reports the lease as ended (finalizing).
                return _sdk_lease(exporter="nxp-s32g-vnp-rdb3-10", released=True)

            async def DeleteLease(self, *, name: str) -> None:
                self.deleted.append(name)

            async def ListExporters(self) -> SimpleNamespace:
                exporter = SimpleNamespace(
                    name="nxp-s32g-vnp-rdb3-10",
                    labels={
                        "board-type": "nxp-s32g-vnp-rdb3",
                        "target": "s32g_vnp_rdb3",
                    },
                )
                return SimpleNamespace(exporters=[exporter])

        service = _LingeringService()
        provider = JumpstarterResourceProvider(client_name="perf-ci")
        provider._service = service  # noqa: SLF001 - test double injection
        provider._channel = object()

        result = await _reserve(provider)

        # The lingering name was deleted at most once, then abandoned.
        assert service.deleted.count("perf-collide1") == 1
        # Allocation succeeded under a suffixed name.
        assert result.get("lease_id") == "perf-collide1-2"


class TestTerminateAuditOutcomes:
    """terminate() must log the outcome, not only the attempt, at WARNING."""

    @pytest.mark.asyncio
    async def test_deleted_outcome_logged_at_warning(self, caplog) -> None:
        import logging
        from unittest.mock import AsyncMock

        from providers.resource.jumpstarter import JumpstarterResourceProvider

        provider = JumpstarterResourceProvider(client_name="perf-ci")
        provider._service = AsyncMock()
        provider._channel = object()

        with caplog.at_level(logging.WARNING):
            result = await provider.terminate("perf-aabbccdd")

        assert result["status"] == "terminated"
        assert any(
            "[lease-audit] deleted lease=perf-aabbccdd" in r.message
            for r in caplog.records
        )

    @pytest.mark.asyncio
    async def test_already_released_outcome_logged_at_warning(self, caplog) -> None:
        import logging
        from unittest.mock import AsyncMock

        from providers.resource.jumpstarter import JumpstarterResourceProvider

        # _lease_already_released only trusts a structured gRPC status,
        # never error text — model the controller's AioRpcError shape.
        class _Status:
            name = "FAILED_PRECONDITION"

        class _RpcError(RuntimeError):
            def code(self):  # noqa: ANN201 - gRPC status duck type
                return _Status()

        provider = JumpstarterResourceProvider(client_name="perf-ci")
        provider._service = AsyncMock()
        provider._service.DeleteLease = AsyncMock(
            side_effect=_RpcError(
                'lease "namespaces/jumpstarter-lab/leases/perf-aabbccdd" '
                "has already been released"
            )
        )
        provider._channel = object()

        with caplog.at_level(logging.WARNING):
            result = await provider.terminate("perf-aabbccdd")

        assert result["already_released"] is True
        assert any(
            "[lease-audit] already released lease=perf-aabbccdd" in r.message
            for r in caplog.records
        )

    @pytest.mark.asyncio
    async def test_delete_failed_outcome_logged_at_warning(self, caplog) -> None:
        import logging
        from unittest.mock import AsyncMock

        from providers.resource.jumpstarter import JumpstarterResourceProvider

        provider = JumpstarterResourceProvider(client_name="perf-ci")
        provider._service = AsyncMock()
        provider._service.DeleteLease = AsyncMock(
            side_effect=RuntimeError("grpc: connection refused")
        )
        provider._channel = object()

        with caplog.at_level(logging.WARNING):
            result = await provider.terminate("perf-aabbccdd")

        assert result["status"] == "error"
        assert any(
            "[lease-audit] delete failed lease=perf-aabbccdd" in r.message
            for r in caplog.records
        )
