"""A lease-name collision must not delete a live lease.

The lease name is derived from the ticket id, so a second allocation for the
same ticket collides with the first. The provider used to delete the existing
lease and recreate it, cancelling an allocation another dispatch was already
provisioning against: the controller reported `reason: Released` and the
platform agent failed with `lease <id> released`.

The decision is a pure function so the test never runs the allocation loop.
Fixtures mirror ``jumpstarter.client.grpc.Lease`` (the model
``ClientService.GetLease`` returns): it has ``effective_end_time``,
``conditions``, ``exporter`` (assigned) and ``exporter_name`` (requested) —
and no ``ended`` attribute.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from providers.resource.jumpstarter import (
    existing_lease_is_reusable,
    lease_has_ended,
)


def _condition(
    ctype: str = "Ready",
    status: str = "True",
    reason: str = "Ready",
) -> SimpleNamespace:
    return SimpleNamespace(type=ctype, status=status, reason=reason)


def _lease(
    exporter: str = "",
    exporter_name: str = "",
    effective_end_time: datetime | None = None,
    conditions: list[SimpleNamespace] | None = None,
    selector: str = "",
    duration: float | None = 7200.0,
    begin_seconds_ago: float = 5.0,
) -> SimpleNamespace:
    """Build an object shaped like the gRPC Lease model from GetLease."""
    return SimpleNamespace(
        name="perf-abc12345",
        exporter=exporter,
        exporter_name=exporter_name,
        selector=selector,
        duration=duration,
        effective_begin_time=datetime.now(timezone.utc)
        - timedelta(seconds=begin_seconds_ago)
        if duration
        else None,
        effective_end_time=effective_end_time,
        conditions=conditions if conditions is not None else [_condition()],
    )


def test_live_lease_bound_to_the_requested_exporter_is_reused() -> None:
    lease = _lease(exporter="board-1", exporter_name="board-1")
    assert existing_lease_is_reusable(lease, "board-1") is True


def test_live_lease_still_pending_an_exporter_is_reused() -> None:
    assert (
        existing_lease_is_reusable(_lease(exporter_name="board-1"), "board-1") is True
    )


def test_unended_lease_is_reused_when_no_exporter_was_requested() -> None:
    lease = _lease(exporter="board-1", exporter_name="board-1")
    assert existing_lease_is_reusable(lease, "") is True


def test_lease_with_effective_end_time_is_not_reused() -> None:
    lease = _lease(
        exporter="board-1",
        exporter_name="board-1",
        effective_end_time=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
    )
    assert existing_lease_is_reusable(lease, "board-1") is False


def test_lease_with_released_condition_is_not_reused() -> None:
    # The controller's signal for a released lease: the Ready condition
    # flips to False/Released while effective_end_time may lag.
    lease = _lease(
        exporter="board-1",
        exporter_name="board-1",
        conditions=[_condition(status="False", reason="Released")],
    )
    assert existing_lease_is_reusable(lease, "board-1") is False


def test_lease_bound_to_another_exporter_is_not_reused() -> None:
    lease = _lease(exporter="board-2", exporter_name="board-2")
    assert existing_lease_is_reusable(lease, "board-1") is False


def test_assigned_exporter_wins_over_requested_exporter_name() -> None:
    # ``exporter`` is the assignment; ``exporter_name`` is only the request.
    # A lease assigned elsewhere must not be reused even when the request
    # matches the target.
    lease = _lease(exporter="board-2", exporter_name="board-1")
    assert existing_lease_is_reusable(lease, "board-1") is False


def test_missing_lease_is_not_reused() -> None:
    assert existing_lease_is_reusable(None, "board-1") is False


@pytest.mark.parametrize(
    (
        "exporter",
        "exporter_name",
        "effective_end_time",
        "condition",
        "requested",
        "reusable",
    ),
    [
        # Live and bound to the requested exporter.
        ("board-1", "board-1", None, "Ready", "board-1", True),
        # Live pending for a different request: not reusable.
        ("", "", None, "Ready", "board-1", False),
        # Ended via effective_end_time.
        ("board-1", "board-1", "set", "Ready", "board-1", False),
        # Ended via the Released condition.
        ("board-1", "board-1", None, "Released", "board-1", False),
        # Assigned to a different exporter.
        ("board-2", "board-2", None, "Ready", "board-1", False),
    ],
)
def test_reuse_matrix(
    exporter: str,
    exporter_name: str,
    effective_end_time: str | None,
    condition: str,
    requested: str,
    reusable: bool,
) -> None:
    end_time = (
        datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
        if effective_end_time == "set"
        else None
    )
    conditions = [
        _condition()
        if condition == "Ready"
        else _condition(status="False", reason="Released")
    ]
    lease = _lease(
        exporter=exporter,
        exporter_name=exporter_name,
        effective_end_time=end_time,
        conditions=conditions,
    )
    assert existing_lease_is_reusable(lease, requested) is reusable


class TestLeaseHasEnded:
    """The ended signal must match what the SDK model actually carries."""

    def test_effective_end_time_means_ended(self) -> None:
        lease = _lease(
            effective_end_time=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
        )
        assert lease_has_ended(lease) is True

    def test_released_condition_means_ended(self) -> None:
        lease = _lease(conditions=[_condition(status="False", reason="Released")])
        assert lease_has_ended(lease) is True

    def test_ready_condition_means_live(self) -> None:
        assert lease_has_ended(_lease()) is False

    def test_pending_condition_is_not_ended(self) -> None:
        # A pending lease (Pending=True:NotAvailable) has not ended.
        lease = _lease(
            conditions=[
                _condition(ctype="Pending", status="True", reason="NotAvailable"),
                _condition(status="False", reason="NotReady"),
            ]
        )
        assert lease_has_ended(lease) is False

    def test_missing_fields_are_not_ended(self) -> None:
        # Defensive: a degraded object must not look ended.
        assert lease_has_ended(SimpleNamespace()) is False


class TestReuseDimensions:
    """The reuse check must positively satisfy every request dimension."""

    def test_pending_lease_for_a_different_requested_exporter_is_not_reused(
        self,
    ) -> None:
        # Unassigned yet, but created for a request naming another exporter:
        # the controller may still bind it to that board.
        lease = _lease(exporter="", exporter_name="board-2")
        assert existing_lease_is_reusable(lease, "board-1") is False

    def test_pending_lease_matching_the_requested_name_is_reused(self) -> None:
        lease = _lease(exporter="", exporter_name="board-1")
        assert existing_lease_is_reusable(lease, "board-1") is True

    def test_label_selector_lease_with_a_different_selector_is_not_reused(self) -> None:
        lease = _lease(
            exporter="board-9",
            exporter_name="board-9",
            selector="board-type=other-board,pool=open",
        )
        assert (
            existing_lease_is_reusable(
                lease, "", selector="board-type=board-9,pool=open"
            )
            is False
        )

    def test_label_selector_lease_with_the_same_selector_is_reused(self) -> None:
        # Term order must not matter.
        lease = _lease(
            exporter="board-9",
            exporter_name="board-9",
            selector="pool=open,board-type=board-9",
        )
        assert (
            existing_lease_is_reusable(
                lease, "", selector="board-type=board-9,pool=open"
            )
            is True
        )

    def test_lease_without_enough_remaining_lifetime_is_not_reused(self) -> None:
        # A 7200s lease created ~2h ago has nothing left for a fresh 2h request.
        lease = _lease(
            exporter="board-1", exporter_name="board-1", begin_seconds_ago=7100
        )
        assert (
            existing_lease_is_reusable(
                lease, "board-1", requested_duration_seconds=7200
            )
            is False
        )

    def test_lease_near_expiry_is_not_reused(self) -> None:
        # Consumed more than 10% of its lifetime: prefer a fresh lease.
        lease = _lease(
            exporter="board-1", exporter_name="board-1", begin_seconds_ago=2000
        )
        assert (
            existing_lease_is_reusable(
                lease, "board-1", requested_duration_seconds=7200
            )
            is False
        )

    def test_fresh_lease_with_full_lifetime_is_reused(self) -> None:
        lease = _lease(exporter="board-1", exporter_name="board-1", begin_seconds_ago=5)
        assert (
            existing_lease_is_reusable(
                lease, "board-1", requested_duration_seconds=7200
            )
            is True
        )

    def test_unverifiable_lifetime_is_not_reused(self) -> None:
        lease = _lease(exporter="board-1", exporter_name="board-1", duration=None)
        assert (
            existing_lease_is_reusable(
                lease, "board-1", requested_duration_seconds=7200
            )
            is False
        )


class TestTerminalReasons:
    """Any controller terminal reason must read as ended, case-insensitively."""

    @pytest.mark.parametrize(
        "reason",
        ["Released", "released", "Expired", "EXPIRED", "Cancelled", "canceled"],
    )
    def test_terminal_condition_means_ended(self, reason: str) -> None:
        lease = _lease(
            exporter="board-1",
            exporter_name="board-1",
            conditions=[_condition(status="False", reason=reason)],
        )
        assert existing_lease_is_reusable(lease, "board-1") is False

    def test_non_terminal_false_condition_still_reads_live(self) -> None:
        # NotReady/NotAvailable are transient, not terminal.
        lease = _lease(
            exporter="board-1",
            exporter_name="board-1",
            conditions=[_condition(status="False", reason="NotReady")],
        )
        assert existing_lease_is_reusable(lease, "board-1") is True
