from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.services import checkout_compensation_worker as worker


class FakeSessionContext:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeCheckoutClient:
    def __init__(self, reservation=None, release_error=None):
        self.reservation = reservation
        self.release_error = release_error
        self.released_ids = []
        self.lookup_keys = []

    async def get_reservation_by_idempotency_key(self, key):
        self.lookup_keys.append(key)
        return self.reservation

    async def release_stock(self, reservation_id):
        self.released_ids.append(reservation_id)

        if self.release_error:
            raise self.release_error

        return {"id": reservation_id, "status": "released"}


@pytest.fixture
def fake_database(monkeypatch):
    monkeypatch.setattr(
        worker,
        "AsyncSessionLocal",
        lambda: FakeSessionContext(),
    )


@pytest.mark.asyncio
async def test_successful_compensation(fake_database, monkeypatch):
    attempt_id = uuid4()
    reservation_id = uuid4()
    lease_token = uuid4()

    client = FakeCheckoutClient()

    mark_complete = AsyncMock()
    monkeypatch.setattr(
        worker,
        "CheckoutClient",
        lambda http_client: client,
    )
    monkeypatch.setattr(
        worker,
        "mark_checkout_compensation_complete",
        mark_complete,
    )

    await worker.process_compensation_claim(
        http_client=None,
        claim={
            "attempt_id": attempt_id,
            "reservation_id": reservation_id,
            "lease_token": lease_token,
        },
    )

    assert client.released_ids == [str(reservation_id)]
    mark_complete.assert_awaited_once()

    kwargs = mark_complete.await_args.kwargs
    assert kwargs["attempt_id"] == attempt_id
    assert kwargs["lease_token"] == lease_token


@pytest.mark.asyncio
async def test_release_failure_does_not_mark_complete(
    fake_database,
    monkeypatch,
):
    attempt_id = uuid4()
    reservation_id = uuid4()
    lease_token = uuid4()

    client = FakeCheckoutClient(
        release_error=RuntimeError("Simulated Inventory failure")
    )

    mark_complete = AsyncMock()

    monkeypatch.setattr(
        worker,
        "CheckoutClient",
        lambda http_client: client,
    )
    monkeypatch.setattr(
        worker,
        "mark_checkout_compensation_complete",
        mark_complete,
    )

    with pytest.raises(RuntimeError):
        await worker.process_compensation_claim(
            http_client=None,
            claim={
                "attempt_id": attempt_id,
                "reservation_id": reservation_id,
                "lease_token": lease_token,
            },
        )

    assert client.released_ids == [str(reservation_id)]
    mark_complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_orphan_reservation_is_reconciled_and_released(
    fake_database,
    monkeypatch,
):
    attempt_id = uuid4()
    reservation_id = uuid4()
    lease_token = uuid4()

    client = FakeCheckoutClient(
        reservation={
            "id": str(reservation_id),
            "order_reference": f"CHK-{attempt_id}",
        }
    )

    attach_reservation = AsyncMock(return_value=True)
    mark_complete = AsyncMock()

    monkeypatch.setattr(
        worker,
        "CheckoutClient",
        lambda http_client: client,
    )
    monkeypatch.setattr(
        worker,
        "attach_reconciled_checkout_reservation",
        attach_reservation,
    )
    monkeypatch.setattr(
        worker,
        "mark_checkout_compensation_complete",
        mark_complete,
    )

    await worker.process_compensation_claim(
        http_client=None,
        claim={
            "attempt_id": attempt_id,
            "reservation_id": None,
            "lease_token": lease_token,
        },
    )

    assert client.lookup_keys == [f"checkout-{attempt_id}"]
    assert client.released_ids == [str(reservation_id)]

    attach_reservation.assert_awaited_once()
    mark_complete.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_orphan_reservation_renews_lease(
    fake_database,
    monkeypatch,
):
    attempt_id = uuid4()
    lease_token = uuid4()

    client = FakeCheckoutClient(reservation=None)

    renew_lease = AsyncMock(return_value=True)
    mark_complete = AsyncMock()

    monkeypatch.setattr(
        worker,
        "CheckoutClient",
        lambda http_client: client,
    )
    monkeypatch.setattr(
        worker,
        "renew_checkout_lease",
        renew_lease,
    )
    monkeypatch.setattr(
        worker,
        "mark_checkout_compensation_complete",
        mark_complete,
    )

    await worker.process_compensation_claim(
        http_client=None,
        claim={
            "attempt_id": attempt_id,
            "reservation_id": None,
            "lease_token": lease_token,
        },
    )

    assert client.lookup_keys == [f"checkout-{attempt_id}"]
    assert client.released_ids == []

    renew_lease.assert_awaited_once()
    mark_complete.assert_not_awaited()
