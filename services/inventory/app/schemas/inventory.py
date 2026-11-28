
import uuid

from pydantic import BaseModel, ConfigDict, Field


MAX_INTEGER = 2_147_483_647


class InventoryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    catalog_product_id: uuid.UUID
    catalog_variant_id: uuid.UUID | None = None

    sku: str = Field(
        min_length=2,
        max_length=100,
    )

    quantity_on_hand: int = Field(
        ge=0,
        le=MAX_INTEGER,
    )


class InventoryAdjust(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quantity_change: int = Field(
        ge=-MAX_INTEGER,
        le=MAX_INTEGER,
    )

    reason: str = Field(
        min_length=3,
        max_length=250,
    )


class InventoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    catalog_product_id: uuid.UUID
    catalog_variant_id: uuid.UUID | None
    sku: str
    quantity_on_hand: int
    quantity_reserved: int
    available_quantity: int
