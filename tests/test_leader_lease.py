from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest

from orchestrator.leader_lease import LeaderLeaseClient


def _http_client(response: MagicMock | httpx.Response) -> MagicMock:
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.post = AsyncMock(return_value=response)
    return client


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (
            b'{"detail":{"reason":"malformed_approval","error":"lease_held"}}',
            "malformed_approval",
        ),
        (b'{"detail":"rejected"}', "rejected"),
        (b"invalid JSON", "unknown conflict"),
    ],
)
@pytest.mark.asyncio
async def test_non_holder_conflict_is_terminal(content: bytes, reason: str) -> None:
    response = httpx.Response(
        409, content=content, request=httpx.Request("POST", "http://state-store")
    )
    client = _http_client(response)
    lease = LeaderLeaseClient("http://state-store", instance_name="test")
    with (
        patch("orchestrator.leader_lease.httpx.AsyncClient", return_value=client),
        pytest.raises(httpx.HTTPStatusError, match=reason) as error,
    ):
        await lease.acquire(max_attempts=3, retry_interval=0)
    assert error.value.response is response
    client.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_lease_lifecycle_uses_untraced_http_client() -> None:
    response = MagicMock(status_code=200, text="")
    response.json.side_effect = [
        {"epoch": 7},
        {"epoch": 7},
        {"released": True},
    ]
    response.raise_for_status = MagicMock()
    client = _http_client(response)
    lease = LeaderLeaseClient(
        "http://state-store",
        instance_name="test-instance",
        session_id=uuid4(),
    )

    with patch("orchestrator.leader_lease.httpx.AsyncClient", return_value=client):
        assert (await lease.acquire())["epoch"] == 7
        assert (await lease.renew())["epoch"] == 7
        assert await lease.release()

    assert client.post.await_count == 3
    response.raise_for_status.assert_called()
