
import asyncio
import logging
from uuid import UUID

import httpx

from app.core.database import AsyncSessionLocal
from app.repositories.checkout_repository import (
    attach_reconciled_checkout_reservation,
    claim_checkout_compensations,
    mark_checkout_compensation_complete,
    renew_checkout_lease,
)
from app.services.checkout_client import CheckoutClient


logger = logging.getLogger(__name__)

BATCH_SIZE = 20
POLL_INTERVAL_SECONDS = 5
RECOVERY_LEASE_SECONDS = 120


async def reconcile_orphan_reservation(
    http_client: httpx.AsyncClient,
    attempt_id: UUID,
    lease_token: UUID,
) -> UUID | None:
    """
    Discover an Inventory reservation whose ID was not saved
    by the original checkout request.
    """

    checkout_client = CheckoutClient(http_client)

    idempotency_key = f"checkout-{attempt_id}"
    expected_order_reference = f"CHK-{attempt_id}"

    reservation = (
        await checkout_client.get_reservation_by_idempotency_key(
            idempotency_key
        )
    )

    if reservation is None:
        # A 404 is not proof that no reservation can exist.
        # Defer another lookup by renewing the recovery lease.
        async with AsyncSessionLocal() as db:
            renewed = await renew_checkout_lease(
                db=db,
                attempt_id=attempt_id,
                lease_token=lease_token,
                lease_duration_seconds=RECOVERY_LEASE_SECONDS,
            )

        if not renewed:
            logger.warning(
                "Could not renew orphan reconciliation lease. "
                "attempt_id=%s",
                attempt_id,
            )

        else:
            logger.info(
                "No Inventory reservation found yet; "
                "reconciliation deferred. attempt_id=%s",
                attempt_id,
            )

        return None

    # Never act on a reservation belonging to another checkout.
    if reservation.get("order_reference") != expected_order_reference:
        raise RuntimeError(
            "Inventory reservation order reference does not match "
            f"checkout attempt {attempt_id}"
        )

    try:
        reservation_id = UUID(str(reservation["id"]))
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise RuntimeError(
            "Inventory reconciliation returned an invalid reservation ID"
        ) from exc

    async with AsyncSessionLocal() as db:
        attached = await attach_reconciled_checkout_reservation(
            db=db,
            attempt_id=attempt_id,
            lease_token=lease_token,
            reservation_id=reservation_id,
        )

    if not attached:
        raise RuntimeError(
            "Could not attach reconciled reservation; "
            "recovery lease may no longer be valid"
        )

    logger.warning(
        "Orphan Inventory reservation recovered. "
        "attempt_id=%s reservation_id=%s",
        attempt_id,
        reservation_id,
    )

    return reservation_id


async def process_compensation_claim(
    http_client: httpx.AsyncClient,
    claim: dict,
) -> None:
    attempt_id = UUID(str(claim["attempt_id"]))
    lease_token = UUID(str(claim["lease_token"]))

    reservation_id = claim.get("reservation_id")

    if reservation_id is None:
        reservation_id = await reconcile_orphan_reservation(
            http_client=http_client,
            attempt_id=attempt_id,
            lease_token=lease_token,
        )

        # No reservation found yet. The lease has been renewed
        # so the next reconciliation happens after the grace period.
        if reservation_id is None:
            return

    reservation_id = UUID(str(reservation_id))

    checkout_client = CheckoutClient(http_client)

    # This must confirm released or expired status.
    # A confirmed reservation is not silently treated as released.
    await checkout_client.release_stock(str(reservation_id))

    async with AsyncSessionLocal() as db:
        await mark_checkout_compensation_complete(
            db=db,
            attempt_id=attempt_id,
            lease_token=lease_token,
        )

    logger.info(
        "Checkout compensation completed: "
        "attempt_id=%s reservation_id=%s",
        attempt_id,
        reservation_id,
    )


async def run_compensation_worker(
    http_client: httpx.AsyncClient,
) -> None:
    logger.info("Checkout compensation worker started")

    while True:
        try:
            async with AsyncSessionLocal() as db:
                claims = await claim_checkout_compensations(
                    db,
                    batch_size=BATCH_SIZE,
                    lease_duration_seconds=RECOVERY_LEASE_SECONDS,
                )

            for claim in claims:
                try:
                    await process_compensation_claim(
                        http_client,
                        claim,
                    )

                except asyncio.CancelledError:
                    raise

                except Exception:
                    logger.exception(
                        "Checkout compensation failed; "
                        "recovery lease will expire for retry. "
                        "attempt_id=%s reservation_id=%s",
                        claim.get("attempt_id"),
                        claim.get("reservation_id"),
                    )

        except asyncio.CancelledError:
            logger.info("Checkout compensation worker stopping")
            raise

        except Exception:
            logger.exception(
                "Checkout compensation worker iteration failed"
            )

        await asyncio.sleep(POLL_INTERVAL_SECONDS)
