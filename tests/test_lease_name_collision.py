"""A lease-name collision must not delete a live lease.

The lease name is derived from the ticket id, so a second allocation for the
same ticket collides with the first. The provider used to delete the existing
lease and recreate it, cancelling an allocation another dispatch was already
provisioning against: the controller reported `reason: Released` and the
platform agent failed with `lease <id> released`.

The decision is a pure function so the test never runs the allocation loop.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from providers.resource.jumpstarter import existing_lease_is_reusable


def _lease(exporter: str = "", ended: bool = False) -> SimpleNamespace:
    return SimpleNamespace(name="perf-abc12345", exporter_name=exporter, ended=ended)


def test_live_lease_bound_to_the_requested_exporter_is_reused() -> None:
    assert existing_lease_is_reusable(_lease("board-1"), "board-1") is True


def test_live_lease_still_pending_an_exporter_is_reused() -> None:
    assert existing_lease_is_reusable(_lease(""), "board-1") is True


def test_unended_lease_is_reused_when_no_exporter_was_requested() -> None:
    assert existing_lease_is_reusable(_lease("board-1"), "") is True


def test_ended_lease_is_not_reused() -> None:
    assert existing_lease_is_reusable(_lease("board-1", ended=True), "board-1") is False


def test_lease_bound_to_another_exporter_is_not_reused() -> None:
    assert existing_lease_is_reusable(_lease("board-2"), "board-1") is False


def test_missing_lease_is_not_reused() -> None:
    assert existing_lease_is_reusable(None, "board-1") is False


@pytest.mark.parametrize(
    ("ended", "exporter", "requested", "reusable"),
    [
        (False, "board-1", "board-1", True),
        (True, "board-1", "board-1", False),
        (False, "board-2", "board-1", False),
        (False, "", "board-1", True),
    ],
)
def test_reuse_matrix(
    ended: bool, exporter: str, requested: str, reusable: bool
) -> None:
    assert existing_lease_is_reusable(_lease(exporter, ended), requested) is reusable
