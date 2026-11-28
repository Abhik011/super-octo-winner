
import uuid

from datetime import datetime, timezone

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
)


MAX_INTEGER = 2_147_483_647


class ReservationLineCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    inventory_item_id: uuid.UUID

    quantity: int = Field(
        gt=0,
        le=MAX_INTEGER,
    )


class ReservationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_reference: str = Field(
        min_length=1,
        max_length=100,
    )

    items: list[ReservationLineCreate] = Field(
        min_length=1,
        max_length=50,
    )

    @field_validator("order_reference")
    @classmethod
    def validate_order_reference(cls, value: str) -> str:
        value = value.strip()

        if not value:
            raise ValueError("Order reference cannot be empty")

        return value


class ReservationItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    inventory_item_id: uuid.UUID
    quantity: int = Field(gt=0, le=MAX_INTEGER)


class ReservationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    order_reference: str
    status: str
    expires_at: datetime
    items: list[ReservationItemResponse]

    @field_validator("expires_at")
    @classmethod
    def validate_expires_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Reservation expiry must include a timezone")

        return value.astimezone(timezone.utc)
