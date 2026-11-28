import hashlib
import json
import uuid

from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.inventory_item import InventoryItem
from app.models.reservation import StockReservation
from app.models.reservation_item import StockReservationItem

MAX_INTEGER = 2_147_483_647
RESERVATION_TTL_MINUTES = 15
MAX_RESERVATION_ITEMS = 50


async def create_stock(
    db: AsyncSession,
    catalog_product_id: uuid.UUID,
    catalog_variant_id: uuid.UUID | None,
    sku: str,
    quantity: int,
):
    if not isinstance(sku, str) or not sku.strip():
        raise HTTPException(422, "SKU is required")

    sku = sku.strip().upper()

    if len(sku) > 100:
        raise HTTPException(422, "SKU is too long")

    if (
        isinstance(quantity, bool)
        or not isinstance(quantity, int)
        or quantity < 0
        or quantity > MAX_INTEGER
    ):
        raise HTTPException(
            422,
            "Stock quantity must be a non-negative integer",
        )

    item = InventoryItem(
        catalog_product_id=catalog_product_id,
        catalog_variant_id=catalog_variant_id,
        sku=sku,
        quantity_on_hand=quantity,
        quantity_reserved=0,
    )

    try:
        db.add(item)
        await db.commit()
        await db.refresh(item)
        return item

    except Exception:
        await db.rollback()
        raise


async def adjust_stock(
    db: AsyncSession,
    item_id: uuid.UUID,
    quantity_change: int,
):
    if isinstance(quantity_change, bool) or not isinstance(quantity_change, int):
        raise HTTPException(
            422,
            "Quantity adjustment must be an integer",
        )

    try:
        item = await db.scalar(
            select(InventoryItem).where(InventoryItem.id == item_id).with_for_update()
        )

        if item is None:
            raise HTTPException(
                404,
                "Inventory item not found",
            )

        new_quantity = item.quantity_on_hand + quantity_change

        if new_quantity < item.quantity_reserved:
            raise HTTPException(
                409,
                "Adjustment would reduce stock below reserved quantity",
            )

        if new_quantity > MAX_INTEGER:
            raise HTTPException(
                422,
                "Resulting stock quantity is too large",
            )

        item.quantity_on_hand = new_quantity

        await db.commit()
        await db.refresh(item)

        return item

    except Exception:
        await db.rollback()
        raise


async def reserve_stock(
    db: AsyncSession,
    order_reference: str,
    idempotency_key: str,
    requested_items: list[dict],
):
    if not isinstance(order_reference, str) or not order_reference.strip():
        raise HTTPException(
            422,
            "Order reference is required",
        )

    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise HTTPException(
            422,
            "Idempotency key is required",
        )

    order_reference = order_reference.strip()
    idempotency_key = idempotency_key.strip()

    if len(order_reference) > 100:
        raise HTTPException(
            422,
            "Order reference is too long",
        )

    if not 8 <= len(idempotency_key) <= 100:
        raise HTTPException(
            422,
            "Idempotency key must be between 8 and 100 characters",
        )

    if not isinstance(requested_items, list) or not requested_items:
        raise HTTPException(
            422,
            "At least one inventory item is required",
        )
    if len(requested_items) > MAX_RESERVATION_ITEMS:
        raise HTTPException(
            422,
            "Too many reservation items",
        )

    # Normalize and combine duplicate inventory IDs.
    quantities: dict[uuid.UUID, int] = {}

    for line in requested_items:
        if not isinstance(line, dict):
            raise HTTPException(
                422,
                "Invalid inventory item or quantity",
            )

        try:
            item_id = uuid.UUID(str(line["inventory_item_id"]))
            quantity = line["quantity"]

        except (KeyError, ValueError, TypeError, AttributeError):
            raise HTTPException(
                422,
                "Invalid inventory item or quantity",
            )

        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise HTTPException(
                422,
                "Quantity must be a positive integer",
            )

        combined_quantity = quantities.get(item_id, 0) + quantity

        if combined_quantity > MAX_INTEGER:
            raise HTTPException(
                422,
                "Combined item quantity is too large",
            )

        quantities[item_id] = combined_quantity

    if len(quantities) > MAX_RESERVATION_ITEMS:
        raise HTTPException(
            422,
            "Too many unique inventory items",
        )

    # Create a deterministic request hash.
    canonical_request = {
        "order_reference": order_reference,
        "items": [
            {
                "inventory_item_id": str(item_id),
                "quantity": quantities[item_id],
            }
            for item_id in sorted(quantities, key=str)
        ],
    }

    request_hash = hashlib.sha256(
        json.dumps(
            canonical_request,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    async def find_existing_reservation():
        return await db.scalar(
            select(StockReservation)
            .options(selectinload(StockReservation.items))
            .where(StockReservation.idempotency_key == idempotency_key)
        )

    def validate_replay(existing: StockReservation):
        if existing.order_reference != order_reference:
            raise HTTPException(
                409,
                "Idempotency key was already used for another order",
            )

        if existing.request_hash is None:
            raise HTTPException(
                409,
                "Existing reservation has no request hash; replay cannot be verified",
            )

        if existing.request_hash != request_hash:
            raise HTTPException(
                409,
                "Idempotency key was reused with a different reservation payload",
            )

    try:
        # Fast path: handle normal retries.
        existing = await find_existing_reservation()

        if existing is not None:
            validate_replay(existing)
            return existing

        # Use PostgreSQL wall-clock time for reservation expiry.
        database_now = await db.scalar(select(func.clock_timestamp()))

        if database_now is None:
            raise RuntimeError("Could not retrieve database timestamp")

        reservation = StockReservation(
            order_reference=order_reference,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            status="active",
            expires_at=(database_now + timedelta(minutes=RESERVATION_TTL_MINUTES)),
        )

        db.add(reservation)
        await db.flush()

        # Lock all inventory rows in a consistent order.
        inventory_ids = sorted(
            quantities,
            key=str,
        )

        result = await db.scalars(
            select(InventoryItem)
            .where(InventoryItem.id.in_(inventory_ids))
            .order_by(InventoryItem.id)
            .with_for_update()
        )

        inventory_items = {item.id: item for item in result.all()}

        # Validate stock availability before modifying quantities.
        for item_id in inventory_ids:
            item = inventory_items.get(item_id)

            if item is None:
                raise HTTPException(
                    404,
                    f"Inventory item {item_id} not found",
                )

            quantity = quantities[item_id]

            if item.quantity_on_hand - item.quantity_reserved < quantity:
                raise HTTPException(
                    409,
                    f"Insufficient stock for SKU {item.sku}",
                )

        # Reserve stock and create reservation lines.
        for item_id in inventory_ids:
            item = inventory_items[item_id]
            quantity = quantities[item_id]

            item.quantity_reserved += quantity

            db.add(
                StockReservationItem(
                    reservation_id=reservation.id,
                    inventory_item_id=item.id,
                    quantity=quantity,
                )
            )

        await db.commit()

        # Re-fetch with reservation lines loaded.
        result = await find_existing_reservation()

        if result is None:
            raise RuntimeError("Reservation was committed but could not be retrieved")

        return result

    except IntegrityError:
        # Another request may have inserted the same idempotency key.
        await db.rollback()

        existing = await find_existing_reservation()

        if existing is not None:
            try:
                validate_replay(existing)
                return existing
            except Exception:
                await db.rollback()
                raise

        raise

    except Exception:
        await db.rollback()
        raise


async def change_reservation_status(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    target_status: str,
):
    if target_status not in ("confirmed", "released"):
        raise HTTPException(
            422,
            "Target status must be confirmed or released",
        )

    expired_confirmation = False

    try:
        # Lock the reservation first.
        reservation = await db.scalar(
            select(StockReservation)
            .where(StockReservation.id == reservation_id)
            .with_for_update()
        )

        if reservation is None:
            raise HTTPException(
                404,
                "Reservation not found",
            )

        # Idempotent confirmation.
        if target_status == "confirmed" and reservation.status == "confirmed":
            await db.commit()
            await db.refresh(reservation)
            return reservation

        # Idempotent release.
        if target_status == "released" and reservation.status in (
            "released",
            "expired",
        ):
            await db.commit()
            await db.refresh(reservation)
            return reservation

        if reservation.status != "active":
            raise HTTPException(
                409,
                f"Cannot {target_status} a {reservation.status} reservation",
            )

        # Use database time instead of application time.
        database_now = await db.scalar(select(func.clock_timestamp()))

        if database_now is None:
            raise RuntimeError("Could not retrieve database timestamp")

        # Fetch reservation lines in a consistent order.
        result = await db.scalars(
            select(StockReservationItem)
            .where(StockReservationItem.reservation_id == reservation.id)
            .order_by(StockReservationItem.inventory_item_id)
        )

        lines = list(result.all())

        if not lines:
            raise HTTPException(
                409,
                "Reservation contains no inventory items",
            )

        inventory_ids = sorted(
            {line.inventory_item_id for line in lines},
            key=str,
        )

        # Lock inventory rows in the same order used by
        # reservation creation and the expiry worker.
        result = await db.scalars(
            select(InventoryItem)
            .where(InventoryItem.id.in_(inventory_ids))
            .order_by(InventoryItem.id)
            .with_for_update()
        )

        inventory_items = {item.id: item for item in result.all()}

        # Validate every inventory record and quantity
        # before modifying any stock.
        for line in lines:
            item = inventory_items.get(line.inventory_item_id)

            if item is None:
                raise HTTPException(
                    409,
                    "Reserved inventory record is missing",
                )

            if line.quantity <= 0 or item.quantity_reserved < line.quantity:
                raise HTTPException(
                    409,
                    "Reserved inventory quantity is inconsistent",
                )

            if target_status == "confirmed" and item.quantity_on_hand < line.quantity:
                raise HTTPException(
                    409,
                    "On-hand inventory quantity is inconsistent",
                )

        # An expired reservation cannot be confirmed.
        if target_status == "confirmed" and reservation.expires_at <= database_now:
            for line in lines:
                item = inventory_items[line.inventory_item_id]

                item.quantity_reserved -= line.quantity

            reservation.status = "expired"
            expired_confirmation = True

        else:
            for line in lines:
                item = inventory_items[line.inventory_item_id]

                item.quantity_reserved -= line.quantity

                if target_status == "confirmed":
                    item.quantity_on_hand -= line.quantity

            reservation.status = target_status

        await db.commit()
        await db.refresh(reservation)

    except Exception:
        await db.rollback()
        raise

    # Commit the expiry and stock release before returning the conflict.
    if expired_confirmation:
        raise HTTPException(
            409,
            "Reservation has expired",
        )

    return reservation
