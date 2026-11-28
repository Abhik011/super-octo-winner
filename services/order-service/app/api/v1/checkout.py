import hashlib
import json
import logging

from datetime import datetime, timezone
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Response,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import get_http_client
from app.core.security import get_current_user, get_access_token

from app.repositories.checkout_repository import (
    acquire_checkout_lease,
    create_order_from_checkout,
    get_checkout_attempt,
    mark_checkout_compensation_complete,
    mark_checkout_failed,
    renew_checkout_lease,
    save_checkout_reservation,
)
from app.repositories.order_repository import get_user_order_by_id

from app.schemas.checkout import CheckoutRequest
from app.schemas.order import OrderResponse

from app.services.checkout_attempt_service import start_checkout_attempt
from app.services.checkout_client import CheckoutClient
from app.services.checkout_service import CheckoutService

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/checkout",
    tags=["Checkout"],
)


# --------------------------------------------------
# REQUEST HASH
# --------------------------------------------------


def create_request_hash(payload: CheckoutRequest) -> str:
    """Generate a deterministic hash of the complete checkout payload."""

    normalized_payload = payload.model_dump(
        mode="json",
        exclude_none=False,
    )

    encoded = json.dumps(
        normalized_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")

    return hashlib.sha256(encoded).hexdigest()


# --------------------------------------------------
# RESERVATION RESPONSE VALIDATION
# --------------------------------------------------


def parse_reservation_payload(
    payload: dict,
) -> tuple[UUID, str, datetime]:
    """Validate and normalize an Inventory reservation response."""

    if not isinstance(payload, dict):
        raise ValueError("Inventory returned an invalid reservation response")

    reservation_value = payload.get("id") or payload.get("reservation_id")

    if not reservation_value:
        raise ValueError("Inventory response contains no reservation ID")

    try:
        reservation_id = UUID(str(reservation_value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("Inventory returned an invalid reservation ID") from exc

    reservation_status = payload.get("status")

    if not isinstance(reservation_status, str) or not reservation_status.strip():
        raise ValueError("Inventory response contains no reservation status")

    expires_at_value = payload.get("expires_at")

    if not isinstance(expires_at_value, str):
        raise ValueError("Inventory response contains an invalid expiry")

    try:
        expires_at = datetime.fromisoformat(expires_at_value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("Inventory returned an invalid expiry timestamp") from exc

    if expires_at.tzinfo is None:
        raise ValueError("Inventory returned a timezone-naive expiry timestamp")

    return (
        reservation_id,
        reservation_status.strip().lower(),
        expires_at.astimezone(timezone.utc),
    )


def validate_reservation_matches_request(
    payload: dict,
    order_reference: str,
    inventory_items: list,
) -> None:
    """
    Ensure the reservation returned by Inventory belongs to this
    checkout and contains exactly the requested inventory quantities.
    """

    if payload.get("order_reference") != order_reference:
        raise ValueError("Inventory reservation belongs to a different order")

    returned_items = payload.get("items")

    if not isinstance(returned_items, list):
        raise ValueError("Inventory reservation contains invalid items")

    expected = {}

    for item in inventory_items:
        if not isinstance(item, dict):
            raise ValueError("Checkout contains an invalid inventory item")

        try:
            inventory_id = UUID(str(item.get("inventory_item_id")))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("Checkout contains an invalid inventory item ID") from exc

        quantity = item.get("quantity")

        if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0:
            raise ValueError("Checkout contains an invalid inventory quantity")

        if inventory_id in expected:
            raise ValueError("Checkout contains duplicate inventory item IDs")

        expected[inventory_id] = quantity

    actual = {}

    for item in returned_items:

        if not isinstance(item, dict):
            raise ValueError("Inventory returned a malformed reservation item")

        try:
            inventory_id = UUID(str(item.get("inventory_item_id")))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError(
                "Inventory returned an invalid reservation item ID"
            ) from exc

        quantity = item.get("quantity")

        if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0:
            raise ValueError("Inventory returned an invalid reservation quantity")

        if inventory_id in actual:
            raise ValueError("Inventory returned duplicate reservation items")

        actual[inventory_id] = quantity

    if actual != expected:
        raise ValueError("Inventory reservation does not match checkout quantities")


def validate_complete_reservation(
    payload: dict,
    order_reference: str,
    inventory_items: list,
) -> tuple[UUID, str, datetime]:
    """Validate both reservation metadata and requested reservation lines."""

    result = parse_reservation_payload(payload)

    validate_reservation_matches_request(
        payload=payload,
        order_reference=order_reference,
        inventory_items=inventory_items,
    )

    return result


# --------------------------------------------------
# INVENTORY RESERVATION WITH RECONCILIATION
# --------------------------------------------------


async def reserve_inventory_with_reconciliation(
    checkout_client: CheckoutClient,
    order_reference: str,
    inventory_items: list,
    idempotency_key: str,
) -> dict:
    """
    Reserve inventory using one stable idempotency key.

    An uncertain outcome must be reconciled before retrying.
    A failed reconciliation lookup is not proof that no reservation exists.
    """

    first_error = None

    # 1. Initial reservation attempt.

    try:
        reservation = await checkout_client.reserve_stock(
            order_reference=order_reference,
            inventory_items=inventory_items,
            idempotency_key=idempotency_key,
        )

        validate_complete_reservation(
            payload=reservation,
            order_reference=order_reference,
            inventory_items=inventory_items,
        )

        return reservation

    except HTTPException as exc:

        if exc.status_code < 500:
            raise

        first_error = exc

    except Exception as exc:
        first_error = exc

    logger.warning(
        "Inventory reservation outcome uncertain. key=%s",
        idempotency_key,
        exc_info=first_error,
    )

    # 2. First reconciliation lookup.

    try:
        existing = await checkout_client.get_reservation_by_idempotency_key(
            idempotency_key
        )

    except Exception as lookup_error:
        logger.exception(
            "Inventory reconciliation unavailable. key=%s",
            idempotency_key,
        )

        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Inventory reservation outcome is uncertain. "
                "Reconciliation is currently unavailable. "
                "Retry using the same Idempotency-Key."
            ),
        ) from lookup_error

    if existing is not None:

        try:
            validate_complete_reservation(
                payload=existing,
                order_reference=order_reference,
                inventory_items=inventory_items,
            )

            return existing

        except (ValueError, TypeError) as exc:
            logger.exception(
                "Invalid reconciled reservation. key=%s",
                idempotency_key,
            )

            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "Inventory returned an invalid reservation. "
                    "The outcome requires reconciliation."
                ),
            ) from exc

    # 3. No reservation was found.
    # Retry using exactly the same idempotency key and payload.

    retry_error = None

    try:
        reservation = await checkout_client.reserve_stock(
            order_reference=order_reference,
            inventory_items=inventory_items,
            idempotency_key=idempotency_key,
        )

        validate_complete_reservation(
            payload=reservation,
            order_reference=order_reference,
            inventory_items=inventory_items,
        )

        return reservation

    except HTTPException as exc:

        if exc.status_code < 500:
            raise

        retry_error = exc

    except Exception as exc:
        retry_error = exc

    logger.warning(
        "Inventory reservation retry was uncertain. key=%s",
        idempotency_key,
        exc_info=retry_error,
    )

    # 4. Final reconciliation lookup.

    try:
        existing = await checkout_client.get_reservation_by_idempotency_key(
            idempotency_key
        )

    except Exception as lookup_error:
        logger.exception(
            "Final Inventory reconciliation unavailable. key=%s",
            idempotency_key,
        )

        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Inventory reservation could not be reconciled. "
                "Retry using the same Idempotency-Key."
            ),
        ) from lookup_error

    if existing is not None:

        try:
            validate_complete_reservation(
                payload=existing,
                order_reference=order_reference,
                inventory_items=inventory_items,
            )

            return existing

        except (ValueError, TypeError) as exc:
            logger.exception(
                "Final reservation response was invalid. key=%s",
                idempotency_key,
            )

            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "Inventory returned an invalid reservation response. "
                    "The outcome requires reconciliation."
                ),
            ) from exc

    logger.critical(
        "Inventory reservation could not be confirmed. "
        "key=%s first_error=%s retry_error=%s",
        idempotency_key,
        first_error,
        retry_error,
    )

    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=(
            "Inventory reservation could not be confirmed. "
            "Retry checkout using the same Idempotency-Key."
        ),
    ) from (retry_error or first_error)


# --------------------------------------------------
# CHECKOUT ENDPOINT
# --------------------------------------------------


@router.post(
    "",
    response_model=OrderResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_checkout(
    payload: CheckoutRequest,
    response: Response,
    idempotency_key: str = Header(
        ...,
        alias="Idempotency-Key",
        min_length=8,
        max_length=100,
    ),
    user_id: UUID = Depends(get_current_user),
    access_token: str = Depends(get_access_token),
    db: AsyncSession = Depends(get_db),
    http_client=Depends(get_http_client),
):

    # --------------------------------------------------
    # 0. VALIDATE REQUEST
    # --------------------------------------------------

    idempotency_key = idempotency_key.strip()

    if not 8 <= len(idempotency_key) <= 100:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=("Idempotency-Key must contain between " "8 and 100 characters"),
        )

    # Shipping address persistence is not implemented yet.

    if payload.shipping_address_id is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Shipping address support is not available yet",
        )

    request_hash = create_request_hash(payload)

    # --------------------------------------------------
    # 1. CREATE OR RETRIEVE IDEMPOTENT CHECKOUT ATTEMPT
    # --------------------------------------------------

    attempt = await start_checkout_attempt(
        db=db,
        user_id=user_id,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
    )

    # Return existing order for completed attempts.

    if attempt.status == "completed":

        if attempt.order_id is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Completed checkout has no order reference",
            )

        existing_order = await get_user_order_by_id(
            db=db,
            order_id=attempt.order_id,
            user_id=user_id,
        )

        if existing_order is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Previously created order could not be retrieved",
            )

        response.status_code = status.HTTP_200_OK

        return existing_order

    # --------------------------------------------------
    # 2. ACQUIRE CHECKOUT LEASE
    # --------------------------------------------------

    acquired, lease_token = await acquire_checkout_lease(
        db=db,
        attempt_id=attempt.id,
        lease_duration_seconds=120,
    )

    if not acquired:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Checkout is already being processed or requires recovery. "
                "Retry shortly using the same Idempotency-Key."
            ),
        )

    checkout_client = CheckoutClient(http_client)

    checkout_service = CheckoutService(checkout_client)

    reservation_id = None
    reservation_saved = False
    reservation_outcome_ambiguous = False
    compensation_started = False

    # --------------------------------------------------
    # 3. CHECKOUT ORCHESTRATION
    # --------------------------------------------------

    try:

        # ----------------------------------------------
        # 3.1 VALIDATE CART, CATALOG AND INVENTORY
        # ----------------------------------------------

        checkout_data = await checkout_service.validate_cart(
            access_token=access_token,
            user_id=user_id,
        )

        # ----------------------------------------------
        # 3.2 RENEW LEASE
        # ----------------------------------------------

        lease_renewed = await renew_checkout_lease(
            db=db,
            attempt_id=attempt.id,
            lease_token=lease_token,
            lease_duration_seconds=120,
        )

        if not lease_renewed:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Checkout lease expired during cart validation",
            )

        # ----------------------------------------------
        # 3.3 RESERVE INVENTORY
        # ----------------------------------------------

        reservation_key = f"checkout-{attempt.id}"

        reservation_reference = f"CHK-{attempt.id}"

        try:
            inventory_reservation = await reserve_inventory_with_reconciliation(
                checkout_client=checkout_client,
                order_reference=reservation_reference,
                inventory_items=checkout_data["inventory_items"],
                idempotency_key=reservation_key,
            )

        except HTTPException as exc:

            if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
                reservation_outcome_ambiguous = True

            raise

        except Exception as exc:

            reservation_outcome_ambiguous = True

            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "Inventory reservation could not be confirmed. "
                    "Retry using the same Idempotency-Key."
                ),
            ) from exc

        # ----------------------------------------------
        # 3.4 VALIDATE RESERVATION
        # ----------------------------------------------

        (
            reservation_id,
            reservation_status,
            reservation_expires_at,
        ) = validate_complete_reservation(
            payload=inventory_reservation,
            order_reference=reservation_reference,
            inventory_items=checkout_data["inventory_items"],
        )

        # ----------------------------------------------
        # 3.5 SAVE RESERVATION ID
        # ----------------------------------------------

        reservation_saved = await save_checkout_reservation(
            db=db,
            attempt_id=attempt.id,
            lease_token=lease_token,
            reservation_id=reservation_id,
        )

        if not reservation_saved:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Checkout lease expired after inventory reservation. "
                    "The reservation requires recovery."
                ),
            )

        # ----------------------------------------------
        # 3.6 VERIFY RESERVATION STATE
        # ----------------------------------------------

        if reservation_status != "active":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Inventory reservation is not active. " "Checkout cannot continue."
                ),
            )

        if reservation_expires_at <= datetime.now(timezone.utc):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Inventory reservation has expired. " "Checkout cannot continue."
                ),
            )

        # ----------------------------------------------
        # 3.7 CREATE ORDER AND COMPLETE ATTEMPT
        # ----------------------------------------------

        order = await create_order_from_checkout(
            db=db,
            attempt_id=attempt.id,
            lease_token=lease_token,
            checkout_data=checkout_data,
        )

        logger.info(
            "Checkout completed successfully. user_id=%s order_id=%s",
            user_id,
            order.id,
        )

        return order

    # --------------------------------------------------
    # 4. FAILURE HANDLING AND COMPENSATION
    # --------------------------------------------------

    except Exception as exc:

        logger.exception(
            "Checkout failed. user_id=%s attempt_id=%s",
            user_id,
            attempt.id,
        )

        # 4.1 Roll back the current transaction.

        try:
            await db.rollback()
        except Exception:
            logger.exception(
                "Database rollback failed. attempt_id=%s",
                attempt.id,
            )

        # 4.2 Reload the latest attempt.

        try:
            latest_attempt = await get_checkout_attempt(
                db=db,
                user_id=user_id,
                idempotency_key=idempotency_key,
            )
        except Exception as reload_exc:
            logger.exception(
                "Could not reload checkout attempt. attempt_id=%s",
                attempt.id,
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Checkout recovery could not inspect the attempt",
            ) from reload_exc

        # 4.3 An already committed order must never be compensated.

        if latest_attempt is not None and latest_attempt.status == "completed":

            if latest_attempt.order_id is None:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Completed checkout has no order reference",
                )

            existing_order = await get_user_order_by_id(
                db=db,
                order_id=latest_attempt.order_id,
                user_id=user_id,
            )

            if existing_order is not None:
                response.status_code = status.HTTP_200_OK
                return existing_order

        # 4.4 Preserve uncertain inventory outcomes for worker reconciliation.

        if reservation_outcome_ambiguous:
            logger.warning(
                "Checkout requires inventory reconciliation. "
                "attempt_id=%s reservation_key=%s",
                attempt.id,
                f"checkout-{attempt.id}",
            )

            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "Checkout is awaiting inventory reconciliation. "
                    "Retry using the same Idempotency-Key."
                ),
            ) from exc

        # 4.5 A reservation exists but its ID was not persisted.
        # The recovery worker must find it using the stable idempotency key.

        if reservation_id is not None and not reservation_saved:
            logger.critical(
                "Inventory reservation exists but was not saved "
                "to checkout attempt. attempt_id=%s reservation_id=%s",
                attempt.id,
                reservation_id,
            )

            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=(
                    "Inventory reservation may have been created, "
                    "but checkout could not save its reference. "
                    "Retry with the same Idempotency-Key. "
                    "This attempt requires recovery."
                ),
            ) from exc

        # 4.6 Mark failure using the original checkout lease.

        compensation_started = False

        if latest_attempt is None:
            logger.critical(
                "Checkout attempt could not be reloaded. "
                "Recovery may be required after lease expiry. "
                "attempt_id=%s",
                attempt.id,
            )
        else:
            try:
                compensation_started = await mark_checkout_failed(
                    db=db,
                    attempt=latest_attempt,
                    error_message=str(exc),
                    lease_token=lease_token,
                )

                if not compensation_started:
                    logger.warning(
                        "Checkout failure transition was not applied. "
                        "The lease may have expired or ownership changed. "
                        "attempt_id=%s",
                        attempt.id,
                    )

            except Exception:
                logger.exception(
                    "Could not update failed checkout attempt. "
                    "Recovery worker must reconcile it. "
                    "attempt_id=%s",
                    attempt.id,
                )

        # 4.7 Immediately release a persisted reservation.
        # If release fails, compensation_pending remains for the worker.

        if compensation_started and reservation_saved and reservation_id is not None:
            try:
                await checkout_client.release_stock(str(reservation_id))

                await mark_checkout_compensation_complete(
                    db=db,
                    attempt_id=attempt.id,
                    lease_token=None,
                )

                logger.info(
                    "Inventory reservation released after checkout failure. "
                    "attempt_id=%s reservation_id=%s",
                    attempt.id,
                    reservation_id,
                )

            except Exception:
                logger.exception(
                    "Inventory compensation failed. "
                    "Attempt remains pending recovery. "
                    "attempt_id=%s reservation_id=%s",
                    attempt.id,
                    reservation_id,
                )

        # 4.8 Return the original appropriate error.

        if isinstance(exc, HTTPException):
            raise exc

        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Checkout could not be completed. Please retry.",
        ) from exc
