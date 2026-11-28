
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Path
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.session import get_db
from app.models.reservation import StockReservation
from app.schemas.reservation import (
    ReservationCreate,
    ReservationResponse,
)
from app.services.inventory_service import (
    reserve_stock,
    change_reservation_status,
)


router = APIRouter(
    prefix="/reservations",
    tags=["Reservations"],
)


async def get_reservation_response(
    db: AsyncSession,
    reservation_id: UUID,
) -> StockReservation:
    result = await db.scalar(
        select(StockReservation)
        .options(
            selectinload(StockReservation.items)
        )
        .where(
            StockReservation.id == reservation_id
        )
    )

    if result is None:
        raise HTTPException(
            status_code=404,
            detail="Reservation not found",
        )

    return result


@router.post(
    "/",
    response_model=ReservationResponse,
    status_code=201,
)
async def create_reservation(
    payload: ReservationCreate,
    idempotency_key: str = Header(
        alias="Idempotency-Key",
        min_length=8,
        max_length=100,
    ),
    db: AsyncSession = Depends(get_db),
):
    reservation = await reserve_stock(
        db=db,
        order_reference=payload.order_reference,
        idempotency_key=idempotency_key,
        requested_items=[
            line.model_dump()
            for line in payload.items
        ],
    )

    return await get_reservation_response(
        db=db,
        reservation_id=reservation.id,
    )


@router.get(
    "/by-idempotency-key/{idempotency_key}",
    response_model=ReservationResponse,
)
async def get_reservation_by_idempotency_key(
    idempotency_key: str = Path(
        ...,
        min_length=8,
        max_length=100,
    ),
    db: AsyncSession = Depends(get_db),
):
    """
    Retrieve a reservation using its idempotency key.

    Used by Checkout Orchestration to reconcile ambiguous
    reservation creation outcomes.
    """

    reservation = await db.scalar(
        select(StockReservation)
        .options(
            selectinload(StockReservation.items)
        )
        .where(
            StockReservation.idempotency_key
            == idempotency_key
        )
    )

    if reservation is None:
        raise HTTPException(
            status_code=404,
            detail="Reservation not found",
        )

    return reservation


@router.post(
    "/{reservation_id}/confirm",
    response_model=ReservationResponse,
)
async def confirm_reservation(
    reservation_id: UUID,
    db: AsyncSession = Depends(get_db),
):
    reservation = await change_reservation_status(
        db=db,
        reservation_id=reservation_id,
        target_status="confirmed",
    )

    return await get_reservation_response(
        db=db,
        reservation_id=reservation.id,
    )


@router.post(
    "/{reservation_id}/release",
    response_model=ReservationResponse,
)
async def release_reservation(
    reservation_id: UUID,
    db: AsyncSession = Depends(get_db),
):
    reservation = await change_reservation_status(
        db=db,
        reservation_id=reservation_id,
        target_status="released",
    )

    return await get_reservation_response(
        db=db,
        reservation_id=reservation.id,
    )
