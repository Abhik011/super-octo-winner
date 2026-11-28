
from uuid import UUID

from fastapi import HTTPException

from app.models.checkout_attempt import CheckoutAttempt
from app.repositories.checkout_repository import (
    create_or_get_checkout_attempt,
)


async def start_checkout_attempt(
    db,
    user_id: UUID,
    idempotency_key: str,
    request_hash: str,
) -> CheckoutAttempt:
    """
    Create or retrieve an idempotent checkout attempt.

    Existing processing attempts may continue after their lease expires.
    Completed attempts return their existing order through the checkout route.
    Failed and compensation-pending attempts cannot start a new checkout.
    """

    attempt, created = await create_or_get_checkout_attempt(
        db=db,
        user_id=user_id,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )

    if created:
        return attempt

    # Allow the checkout route to handle lease acquisition.
    if attempt.status == "processing":
        return attempt

    # The checkout route returns the previously created order.
    if attempt.status == "completed":
        return attempt

    # A failed attempt must use a new idempotency key.
    if attempt.status == "failed":
        raise HTTPException(
            status_code=409,
            detail=(
                "Previous checkout failed. "
                "Use a new Idempotency-Key to start another checkout."
            ),
        )

    # Do not restart checkout while inventory compensation is pending.
    if attempt.status == "compensation_pending":
        raise HTTPException(
            status_code=409,
            detail=(
                "Checkout requires inventory compensation. "
                "The existing reservation must be reconciled first."
            ),
        )

    raise HTTPException(
        status_code=409,
        detail="Checkout attempt cannot be continued.",
    )
