
from datetime import timedelta
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.checkout_attempt import CheckoutAttempt
from app.models.order import Order, OrderItem, OrderStatus


# --------------------------------------------------
# DATABASE LIMITS
# --------------------------------------------------

MAX_BIGINT = 9_223_372_036_854_775_807
MAX_INTEGER = 2_147_483_647

MAX_PRODUCT_NAME_LENGTH = 255
MAX_SKU_LENGTH = 100
MAX_VARIANT_NAME_LENGTH = 255

MIN_LEASE_SECONDS = 1
MAX_LEASE_SECONDS = 600


# --------------------------------------------------
# VALIDATION HELPERS
# --------------------------------------------------

def _validate_integer(
    value,
    field_name: str,
    *,
    minimum: int = 0,
    maximum: int = MAX_BIGINT,
) -> int:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or value < minimum
        or value > maximum
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field_name}",
        )

    return value


def _validate_uuid(value, field_name: str) -> UUID:
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field_name}",
        )


def _validate_string(
    value,
    field_name: str,
    *,
    max_length: int,
    allow_none: bool = False,
):
    if value is None and allow_none:
        return None

    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > max_length
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field_name}",
        )

    return value


def _validate_lease_duration(
    lease_duration_seconds: int,
) -> int:
    if (
        not isinstance(lease_duration_seconds, int)
        or isinstance(lease_duration_seconds, bool)
        or not MIN_LEASE_SECONDS
        <= lease_duration_seconds
        <= MAX_LEASE_SECONDS
    ):
        raise ValueError(
            "Lease duration must be between 1 and 600 seconds"
        )

    return lease_duration_seconds


# --------------------------------------------------
# CHECKOUT ATTEMPT: CREATE OR RETRIEVE
# --------------------------------------------------

async def create_or_get_checkout_attempt(
    db: AsyncSession,
    user_id: UUID,
    idempotency_key: str,
    request_hash: str,
):
    user_id = _validate_uuid(user_id, "user ID")

    if (
        not isinstance(idempotency_key, str)
        or not idempotency_key.strip()
        or len(idempotency_key) > 100
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid Idempotency-Key",
        )

    if (
        not isinstance(request_hash, str)
        or len(request_hash) != 64
        or any(
            char not in "0123456789abcdef"
            for char in request_hash
        )
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid checkout request hash",
        )

    statement = (
        insert(CheckoutAttempt)
        .values(
            id=uuid4(),
            user_id=user_id,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            status="processing",
        )
        .on_conflict_do_nothing(
            index_elements=[
                CheckoutAttempt.user_id,
                CheckoutAttempt.idempotency_key,
            ]
        )
        .returning(CheckoutAttempt.id)
    )

    try:
        result = await db.execute(statement)
        created_id = result.scalar_one_or_none()

        await db.commit()

        attempt = await db.scalar(
            select(CheckoutAttempt).where(
                CheckoutAttempt.user_id == user_id,
                CheckoutAttempt.idempotency_key == idempotency_key,
            )
        )

        if attempt is None:
            raise HTTPException(
                status_code=500,
                detail="Unable to create checkout attempt",
            )

        if attempt.request_hash != request_hash:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Idempotency key reused with different checkout data"
                ),
            )

        return attempt, created_id is not None

    except Exception:
        await db.rollback()
        raise


# --------------------------------------------------
# CHECKOUT ATTEMPT: RETRIEVE
# --------------------------------------------------

async def get_checkout_attempt(
    db: AsyncSession,
    user_id: UUID,
    idempotency_key: str,
):
    return await db.scalar(
        select(CheckoutAttempt).where(
            CheckoutAttempt.user_id == user_id,
            CheckoutAttempt.idempotency_key == idempotency_key,
        )
    )


# --------------------------------------------------
# CHECKOUT ATTEMPT: MARK FAILED OR COMPENSATION
# --------------------------------------------------

async def mark_checkout_failed(
    db: AsyncSession,
    attempt: CheckoutAttempt,
    error_message: str,
    lease_token: UUID,
) -> bool:
    
    """
    Transition a checkout into failed or compensation_pending.

    Only the owner of an active checkout lease may perform
    this transition.
    """

    try:
        current_attempt = await db.scalar(
            select(CheckoutAttempt)
            .where(CheckoutAttempt.id == attempt.id)
            .with_for_update()
        )

        if current_attempt is None:
            raise HTTPException(
                status_code=404,
                detail="Checkout attempt not found",
            )

        if current_attempt.status in ("completed", "failed"):
            await db.commit()
            return False

        if (
            current_attempt.status != "processing"
            or current_attempt.lease_token != lease_token
        ):
            await db.commit()
            return False

        active_lease = await db.scalar(
            select(CheckoutAttempt.id).where(
                CheckoutAttempt.id == current_attempt.id,
                CheckoutAttempt.status == "processing",
                CheckoutAttempt.lease_token == lease_token,
                CheckoutAttempt.lease_expires_at
                > func.clock_timestamp(),
            )
        )

        if active_lease is None:
            await db.commit()
            return False

        current_attempt.error_message = (
            str(error_message or "Checkout failed")[:500]
        )

        if current_attempt.reservation_id is not None:
            current_attempt.status = "compensation_pending"
        else:
            current_attempt.status = "failed"

        current_attempt.lease_token = None
        current_attempt.lease_expires_at = None

        await db.commit()

        return True

    except Exception:
        await db.rollback()
        raise


# --------------------------------------------------
# LEASE: ACQUIRE
# --------------------------------------------------

async def acquire_checkout_lease(
    db: AsyncSession,
    attempt_id: UUID,
    lease_duration_seconds: int = 60,
):
    _validate_lease_duration(lease_duration_seconds)

    lease_token = uuid4()
    database_now = func.clock_timestamp()

    statement = (
        update(CheckoutAttempt)
        .where(
            CheckoutAttempt.id == attempt_id,
            CheckoutAttempt.status == "processing",
            (
                CheckoutAttempt.lease_token.is_(None)
                | (
                    CheckoutAttempt.lease_expires_at
                    <= database_now
                )
            ),
        )
        .values(
            lease_token=lease_token,
            lease_expires_at=(
                database_now
                + timedelta(seconds=lease_duration_seconds)
            ),
        )
        .returning(CheckoutAttempt.id)
    )

    try:
        result = await db.execute(statement)
        acquired_id = result.scalar_one_or_none()

        await db.commit()

        return (
            acquired_id is not None,
            lease_token if acquired_id else None,
        )

    except Exception:
        await db.rollback()
        raise


# --------------------------------------------------
# LEASE: RENEW
# --------------------------------------------------

async def renew_checkout_lease(
    db: AsyncSession,
    attempt_id: UUID,
    lease_token: UUID,
    lease_duration_seconds: int = 60,
):
    _validate_lease_duration(lease_duration_seconds)

    database_now = func.clock_timestamp()

    statement = (
        update(CheckoutAttempt)
        .where(
            CheckoutAttempt.id == attempt_id,
            CheckoutAttempt.status == "processing",
            CheckoutAttempt.lease_token == lease_token,
            CheckoutAttempt.lease_expires_at > database_now,
        )
        .values(
            lease_expires_at=(
                database_now
                + timedelta(seconds=lease_duration_seconds)
            ),
        )
        .returning(CheckoutAttempt.id)
    )

    try:
        result = await db.execute(statement)
        renewed_id = result.scalar_one_or_none()

        await db.commit()

        return renewed_id is not None

    except Exception:
        await db.rollback()
        raise


# --------------------------------------------------
# RESERVATION: SAVE
# --------------------------------------------------

async def save_checkout_reservation(
    db: AsyncSession,
    attempt_id: UUID,
    lease_token: UUID,
    reservation_id: UUID,
):
    reservation_id = _validate_uuid(
        reservation_id,
        "inventory reservation ID",
    )

    database_now = func.clock_timestamp()

    statement = (
        update(CheckoutAttempt)
        .where(
            CheckoutAttempt.id == attempt_id,
            CheckoutAttempt.status == "processing",
            CheckoutAttempt.lease_token == lease_token,
            CheckoutAttempt.lease_expires_at > database_now,
            (
                CheckoutAttempt.reservation_id.is_(None)
                | (
                    CheckoutAttempt.reservation_id
                    == reservation_id
                )
            ),
        )
        .values(
            reservation_id=reservation_id,
        )
        .returning(CheckoutAttempt.id)
    )

    try:
        result = await db.execute(statement)
        saved_id = result.scalar_one_or_none()

        await db.commit()

        return saved_id is not None

    except Exception:
        await db.rollback()
        raise


# --------------------------------------------------
# ORDER: ATOMIC CREATION AND CHECKOUT COMPLETION
# --------------------------------------------------

async def create_order_from_checkout(
    db: AsyncSession,
    attempt_id: UUID,
    lease_token: UUID,
    checkout_data: dict,
):
    try:
        attempt = await db.scalar(
            select(CheckoutAttempt)
            .where(CheckoutAttempt.id == attempt_id)
            .with_for_update()
        )

        if attempt is None:
            raise HTTPException(
                status_code=404,
                detail="Checkout attempt not found",
            )

        # Return the existing order for completed checkouts.
        if attempt.status == "completed":
            if attempt.order_id is None:
                raise HTTPException(
                    status_code=500,
                    detail="Completed checkout has no order reference",
                )

            existing_order = await db.scalar(
                select(Order)
                .where(Order.id == attempt.order_id)
                .options(selectinload(Order.items))
            )

            if existing_order is None:
                raise HTTPException(
                    status_code=500,
                    detail="Checkout order could not be retrieved",
                )

            await db.commit()
            return existing_order

        if (
            attempt.status != "processing"
            or attempt.lease_token != lease_token
            or attempt.lease_expires_at is None
            or attempt.reservation_id is None
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Checkout lease or inventory reservation is invalid"
                ),
            )

        lease_is_valid = await db.scalar(
            select(CheckoutAttempt.id).where(
                CheckoutAttempt.id == attempt_id,
                CheckoutAttempt.lease_token == lease_token,
                CheckoutAttempt.lease_expires_at
                > func.clock_timestamp(),
                CheckoutAttempt.status == "processing",
            )
        )

        if lease_is_valid is None:
            raise HTTPException(
                status_code=409,
                detail="Checkout lease has expired",
            )

        if not isinstance(checkout_data, dict):
            raise HTTPException(
                status_code=400,
                detail="Invalid checkout data",
            )

        # ------------------------------------------
        # CUSTOMER AND CART VALIDATION
        # ------------------------------------------

        user_id = _validate_uuid(
            checkout_data.get("user_id"),
            "checkout user ID",
        )

        cart_id = _validate_uuid(
            checkout_data.get("cart_id"),
            "checkout cart ID",
        )

        if user_id != attempt.user_id:
            raise HTTPException(
                status_code=403,
                detail="Checkout customer does not match attempt",
            )

        # ------------------------------------------
        # ITEM VALIDATION
        # ------------------------------------------

        items = checkout_data.get("items")

        if not isinstance(items, list) or not items:
            raise HTTPException(
                status_code=400,
                detail="Cannot create an order without items",
            )

        subtotal_minor = _validate_integer(
            checkout_data.get("subtotal_minor"),
            "checkout subtotal",
        )

        calculated_total = 0
        validated_items = []

        for item in items:
            if not isinstance(item, dict):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid order item",
                )

            product_id = _validate_uuid(
                item.get("product_id"),
                "product ID",
            )

            variant_id = None

            if item.get("variant_id") is not None:
                variant_id = _validate_uuid(
                    item["variant_id"],
                    "variant ID",
                )

            quantity = _validate_integer(
                item.get("quantity"),
                "order item quantity",
                minimum=1,
                maximum=MAX_INTEGER,
            )

            unit_price = _validate_integer(
                item.get("unit_price_minor"),
                "order item price",
            )

            line_total = _validate_integer(
                item.get("line_total_minor"),
                "order item total",
            )

            expected_line_total = unit_price * quantity

            if expected_line_total > MAX_BIGINT:
                raise HTTPException(
                    status_code=400,
                    detail="Order item total exceeds supported limit",
                )

            if line_total != expected_line_total:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid order item total",
                )

            product_name = _validate_string(
                item.get("product_name"),
                "product name",
                max_length=MAX_PRODUCT_NAME_LENGTH,
            )

            sku = _validate_string(
                item.get("sku"),
                "SKU",
                max_length=MAX_SKU_LENGTH,
            )

            variant_name = _validate_string(
                item.get("variant_name"),
                "variant name",
                max_length=MAX_VARIANT_NAME_LENGTH,
                allow_none=True,
            )

            calculated_total += line_total

            if calculated_total > MAX_BIGINT:
                raise HTTPException(
                    status_code=400,
                    detail="Order subtotal exceeds supported limit",
                )

            validated_items.append(
                {
                    "product_id": product_id,
                    "variant_id": variant_id,
                    "product_name": product_name,
                    "sku": sku,
                    "variant_name": variant_name,
                    "quantity": quantity,
                    "unit_price": unit_price,
                    "line_total": line_total,
                }
            )

        if calculated_total != subtotal_minor:
            raise HTTPException(
                status_code=409,
                detail="Checkout subtotal does not match item totals",
            )

        # ------------------------------------------
        # CURRENCY VALIDATION
        # ------------------------------------------

        currency = checkout_data.get("currency")

        if (
            not isinstance(currency, str)
            or len(currency) != 3
            or not currency.isascii()
            or not currency.isalpha()
        ):
            raise HTTPException(
                status_code=400,
                detail="Invalid order currency",
            )

        # ------------------------------------------
        # CREATE ORDER
        # ------------------------------------------

        order = Order(
            order_number=f"ORD-{uuid4().hex[:20].upper()}",
            user_id=user_id,
            cart_id=cart_id,
            status=OrderStatus.PENDING,
            currency=currency.upper(),
            subtotal_amount=subtotal_minor,
            discount_amount=0,
            shipping_amount=0,
            tax_amount=0,
            total_amount=subtotal_minor,
        )

        for item in validated_items:
            order.items.append(
                OrderItem(
                    product_id=item["product_id"],
                    variant_id=item["variant_id"],
                    product_name=item["product_name"],
                    sku=item["sku"],
                    variant_name=item["variant_name"],
                    quantity=item["quantity"],
                    unit_price=item["unit_price"],
                    line_total=item["line_total"],
                )
            )

        db.add(order)

        await db.flush()

        # ------------------------------------------
        # COMPLETE CHECKOUT WITH FINAL LEASE CHECK
        # ------------------------------------------

        completion_statement = (
            update(CheckoutAttempt)
            .where(
                CheckoutAttempt.id == attempt_id,
                CheckoutAttempt.status == "processing",
                CheckoutAttempt.lease_token == lease_token,
                CheckoutAttempt.lease_expires_at
                > func.clock_timestamp(),
                CheckoutAttempt.reservation_id == attempt.reservation_id,
            )
            .values(
                order_id=order.id,
                status="completed",
                lease_token=None,
                lease_expires_at=None,
                error_message=None,
            )
            .returning(CheckoutAttempt.id)
            .execution_options(synchronize_session=False)
        )

        completion_result = await db.execute(completion_statement)
        completed_id = completion_result.scalar_one_or_none()

        if completed_id is None:
            raise HTTPException(
                status_code=409,
                detail="Checkout lease expired before completion",
            )

        # Order and checkout attempt commit atomically.
        await db.commit()

        created_order = await db.scalar(
            select(Order)
            .where(Order.id == order.id)
            .options(selectinload(Order.items))
        )

        if created_order is None:
            raise HTTPException(
                status_code=500,
                detail="Order was created but could not be retrieved",
            )

        return created_order

    except Exception:
        await db.rollback()
        raise


# --------------------------------------------------
# COMPENSATION: CLAIM RECOVERY WORK
# --------------------------------------------------

async def claim_checkout_compensations(
    db: AsyncSession,
    *,
    batch_size: int = 20,
    lease_duration_seconds: int = 120,
) -> list[dict]:
    """
    Claim pending compensations and stale checkout attempts.

    Stale processing attempts without reservation IDs are claimed
    for idempotency-key reconciliation. They remain processing
    until an orphan reservation is actually discovered.
    """

    if (
        not isinstance(batch_size, int)
        or isinstance(batch_size, bool)
        or not 1 <= batch_size <= 100
    ):
        raise ValueError("Batch size must be between 1 and 100")

    _validate_lease_duration(lease_duration_seconds)

    database_now = func.clock_timestamp()

    eligible_lease = or_(
        CheckoutAttempt.lease_token.is_(None),
        CheckoutAttempt.lease_expires_at <= database_now,
    )

    pending_compensation = (
        (CheckoutAttempt.status == "compensation_pending")
        & CheckoutAttempt.reservation_id.is_not(None)
        & eligible_lease
    )

    stale_processing = (
        (CheckoutAttempt.status == "processing")
        & eligible_lease
    )

    try:
        result = await db.scalars(
            select(CheckoutAttempt)
            .where(
                or_(
                    pending_compensation,
                    stale_processing,
                )
            )
            .order_by(CheckoutAttempt.created_at)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )

        attempts = list(result.all())
        claims = []

        for attempt in attempts:
            recovery_token = uuid4()

            # A processing attempt without a reservation ID must
            # remain processing until reconciliation finds one.
            if attempt.reservation_id is not None:
                attempt.status = "compensation_pending"

                if not attempt.error_message:
                    attempt.error_message = (
                        "Recovering checkout with an inventory reservation"
                    )

            attempt.lease_token = recovery_token
            attempt.lease_expires_at = (
                database_now
                + timedelta(seconds=lease_duration_seconds)
            )

            claims.append(
                {
                    "attempt_id": attempt.id,
                    "reservation_id": attempt.reservation_id,
                    "lease_token": recovery_token,
                }
            )

        await db.commit()
        return claims

    except Exception:
        await db.rollback()
        raise


# --------------------------------------------------
# COMPENSATION: ATTACH RECONCILED RESERVATION
# --------------------------------------------------

async def attach_reconciled_checkout_reservation(
    db: AsyncSession,
    attempt_id: UUID,
    lease_token: UUID,
    reservation_id: UUID,
) -> bool:
    """
    Attach an orphan Inventory reservation to its checkout attempt.

    Only the current recovery lease owner can perform this transition.
    Completed or otherwise changed attempts are never overwritten.
    """

    reservation_id = _validate_uuid(
        reservation_id,
        "inventory reservation ID",
    )

    database_now = func.clock_timestamp()

    statement = (
        update(CheckoutAttempt)
        .where(
            CheckoutAttempt.id == attempt_id,
            CheckoutAttempt.status == "processing",
            CheckoutAttempt.lease_token == lease_token,
            CheckoutAttempt.lease_expires_at > database_now,
            (
                CheckoutAttempt.reservation_id.is_(None)
                | (CheckoutAttempt.reservation_id == reservation_id)
            ),
        )
        .values(
            reservation_id=reservation_id,
            status="compensation_pending",
            error_message=(
                "Orphaned inventory reservation recovered; "
                "compensation pending"
            ),
        )
        .returning(CheckoutAttempt.id)
    )

    try:
        result = await db.execute(statement)
        attached_id = result.scalar_one_or_none()
        await db.commit()
        return attached_id is not None

    except Exception:
        await db.rollback()
        raise


# --------------------------------------------------
# COMPENSATION: MARK COMPLETE
# --------------------------------------------------

async def mark_checkout_compensation_complete(
    db: AsyncSession,
    attempt_id: UUID,
    lease_token: UUID | None = None,
):
    """
    Mark checkout failed only after Inventory confirms release.

    Immediate checkout compensation uses lease_token=None because
    mark_checkout_failed clears the original checkout lease.

    Background recovery workers must provide their recovery token.
    """

    try:
        attempt = await db.scalar(
            select(CheckoutAttempt)
            .where(CheckoutAttempt.id == attempt_id)
            .with_for_update()
        )

        if attempt is None:
            raise HTTPException(
                status_code=404,
                detail="Checkout attempt not found",
            )

        # Never change a completed checkout.
        if attempt.status == "completed":
            await db.commit()
            return attempt

        # Idempotent handling for already failed attempts.
        if attempt.status == "failed":
            await db.commit()
            return attempt

        if attempt.status != "compensation_pending":
            raise HTTPException(
                status_code=409,
                detail="Checkout is not awaiting compensation",
            )

        if attempt.reservation_id is None:
            raise HTTPException(
                status_code=409,
                detail="Checkout has no reservation to compensate",
            )

        # Prevent an old worker or immediate handler from completing
        # compensation owned by another recovery worker.
        if attempt.lease_token != lease_token:
            raise HTTPException(
                status_code=409,
                detail="Checkout compensation lease is no longer owned",
            )

        attempt.status = "failed"
        attempt.lease_token = None
        attempt.lease_expires_at = None
        attempt.error_message = "Inventory reservation released"

        await db.commit()
        await db.refresh(attempt)

        return attempt

    except Exception:
        await db.rollback()
        raise
