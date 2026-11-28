
from uuid import UUID

from fastapi import HTTPException

from app.services.checkout_client import CheckoutClient


# --------------------------------------------------
# DATABASE AND BUSINESS LIMITS
# --------------------------------------------------

MAX_INTEGER = 2_147_483_647
MAX_BIGINT = 9_223_372_036_854_775_807

MAX_CART_ITEMS = 100
MAX_RESERVATION_ITEMS = 50

MAX_PRODUCT_NAME_LENGTH = 255
MAX_SKU_LENGTH = 100
MAX_VARIANT_NAME_LENGTH = 255


# --------------------------------------------------
# CHECKOUT SERVICE
# --------------------------------------------------

class CheckoutService:

    def __init__(self, client: CheckoutClient):
        self.client = client

    # --------------------------------------------------
    # VALIDATION HELPERS
    # --------------------------------------------------

    @staticmethod
    def _validate_uuid(value, field_name: str) -> str:
        try:
            return str(UUID(str(value)))
        except (ValueError, TypeError, AttributeError) as exc:
            raise HTTPException(
                status_code=409,
                detail=f"Invalid {field_name}",
            ) from exc

    @staticmethod
    def _validate_positive_integer(
        value,
        field_name: str,
        maximum: int = MAX_INTEGER,
    ) -> int:

        if (
            not isinstance(value, int)
            or isinstance(value, bool)
            or value <= 0
            or value > maximum
        ):
            raise HTTPException(
                status_code=400,
                detail=f"Invalid {field_name}",
            )

        return value

    @staticmethod
    def _validate_non_negative_integer(
        value,
        field_name: str,
        maximum: int = MAX_BIGINT,
    ) -> int:

        if (
            not isinstance(value, int)
            or isinstance(value, bool)
            or value < 0
            or value > maximum
        ):
            raise HTTPException(
                status_code=409,
                detail=f"Invalid {field_name}",
            )

        return value

    @staticmethod
    def _validate_string(
        value,
        field_name: str,
        max_length: int,
    ) -> str:

        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value.strip()) > max_length
        ):
            raise HTTPException(
                status_code=409,
                detail=f"Invalid {field_name}",
            )

        return value.strip()

    # --------------------------------------------------
    # VALIDATE CART AND BUILD CHECKOUT DATA
    # --------------------------------------------------

    async def validate_cart(
        self,
        access_token: str,
        user_id: UUID,
    ) -> dict:

        # ----------------------------------------------
        # 1. VALIDATE CUSTOMER
        # ----------------------------------------------

        normalized_user_id = self._validate_uuid(
            user_id,
            "authenticated user ID",
        )

        # ----------------------------------------------
        # 2. RETRIEVE AND VALIDATE CART
        # ----------------------------------------------

        cart = await self.client.get_cart(access_token)

        if not isinstance(cart, dict):
            raise HTTPException(
                status_code=502,
                detail="Cart Service returned an invalid response",
            )

        if str(cart.get("user_id")) != normalized_user_id:
            raise HTTPException(
                status_code=403,
                detail="Cart does not belong to the authenticated customer",
            )

        if cart.get("status") != "active":
            raise HTTPException(
                status_code=409,
                detail="Cart is not active",
            )

        cart_id = self._validate_uuid(
            cart.get("id"),
            "cart ID",
        )

        cart_items = cart.get("items")

        if not isinstance(cart_items, list) or not cart_items:
            raise HTTPException(
                status_code=400,
                detail="Cannot checkout an empty cart",
            )

        if len(cart_items) > MAX_CART_ITEMS:
            raise HTTPException(
                status_code=400,
                detail="Cart contains too many items",
            )

        # ----------------------------------------------
        # 3. INITIALIZE CHECKOUT DATA
        # ----------------------------------------------

        order_items = []
        inventory_quantities = {}

        currency = None
        subtotal_minor = 0

        # ----------------------------------------------
        # 4. VALIDATE EACH CART ITEM
        # ----------------------------------------------

        for cart_item in cart_items:

            if not isinstance(cart_item, dict):
                raise HTTPException(
                    status_code=400,
                    detail="Cart contains an invalid item",
                )

            product_id = self._validate_uuid(
                cart_item.get("product_id"),
                "product ID",
            )

            variant_value = cart_item.get("variant_id")

            variant_id = (
                self._validate_uuid(
                    variant_value,
                    "variant ID",
                )
                if variant_value is not None
                else None
            )

            cart_sku = self._validate_string(
                cart_item.get("sku"),
                "cart SKU",
                MAX_SKU_LENGTH,
            )

            quantity = self._validate_positive_integer(
                cart_item.get("quantity"),
                "cart item quantity",
            )

            # ------------------------------------------
            # 5. VALIDATE CATALOG PRODUCT
            # ------------------------------------------

            product = await self.client.get_product(product_id)

            if not isinstance(product, dict):
                raise HTTPException(
                    status_code=502,
                    detail="Catalog Service returned an invalid product",
                )

            returned_product_id = self._validate_uuid(
                product.get("id"),
                "catalog product ID",
            )

            if returned_product_id != product_id:
                raise HTTPException(
                    status_code=502,
                    detail="Catalog returned a mismatched product",
                )

            if product.get("status") != "active":
                raise HTTPException(
                    status_code=409,
                    detail=f"Product {product_id} is not available",
                )

            product_name = self._validate_string(
                product.get("name"),
                "product name",
                MAX_PRODUCT_NAME_LENGTH,
            )

            selected_variant = None
            variant_name = None

            # ------------------------------------------
            # 6. VALIDATE SELECTED VARIANT
            # ------------------------------------------

            if variant_id is not None:

                variants = await self.client.get_variants(product_id)

                if not isinstance(variants, list):
                    raise HTTPException(
                        status_code=502,
                        detail="Catalog Service returned invalid variants",
                    )

                if any(
                    not isinstance(variant, dict)
                    for variant in variants
                ):
                    raise HTTPException(
                        status_code=502,
                        detail="Catalog Service returned malformed variant data",
                    )

                selected_variant = next(
                    (
                        variant
                        for variant in variants
                        if str(variant.get("id")) == variant_id
                    ),
                    None,
                )

                if selected_variant is None:
                    raise HTTPException(
                        status_code=409,
                        detail="Selected product variant does not exist",
                    )

                returned_variant_id = self._validate_uuid(
                    selected_variant.get("id"),
                    "catalog variant ID",
                )

                returned_variant_product_id = self._validate_uuid(
                    selected_variant.get("product_id"),
                    "variant product ID",
                )

                if (
                    returned_variant_id != variant_id
                    or returned_variant_product_id != product_id
                    or selected_variant.get("is_active") is not True
                ):
                    raise HTTPException(
                        status_code=409,
                        detail="Selected product variant is unavailable",
                    )

                variant_sku = self._validate_string(
                    selected_variant.get("sku"),
                    "variant SKU",
                    MAX_SKU_LENGTH,
                )

                if variant_sku != cart_sku:
                    raise HTTPException(
                        status_code=409,
                        detail="Cart SKU does not match the selected variant",
                    )

                variant_price = selected_variant.get("price_minor")

                unit_price = (
                    variant_price
                    if variant_price is not None
                    else product.get("base_price_minor")
                )

                attributes = selected_variant.get("attributes") or {}

                if not isinstance(attributes, dict):
                    raise HTTPException(
                        status_code=409,
                        detail="Product variant has invalid attributes",
                    )

                if any(
                    not isinstance(key, str)
                    or not key.strip()
                    or not isinstance(value, (str, int, float, bool))
                    for key, value in attributes.items()
                ):
                    raise HTTPException(
                        status_code=409,
                        detail="Product variant has invalid attribute values",
                    )

                variant_name = (
                    ", ".join(
                        f"{key}: {attributes[key]}"
                        for key in sorted(attributes)
                    )
                    if attributes
                    else None
                )

                if (
                    variant_name is not None
                    and len(variant_name) > MAX_VARIANT_NAME_LENGTH
                ):
                    raise HTTPException(
                        status_code=409,
                        detail="Product variant name exceeds the supported limit",
                    )

            else:

                product_sku = self._validate_string(
                    product.get("sku"),
                    "product SKU",
                    MAX_SKU_LENGTH,
                )

                if product_sku != cart_sku:
                    raise HTTPException(
                        status_code=409,
                        detail="Cart SKU does not match the product SKU",
                    )

                unit_price = product.get("base_price_minor")

            unit_price = self._validate_non_negative_integer(
                unit_price,
                "product price",
            )

            # ------------------------------------------
            # 7. VALIDATE PRODUCT CURRENCY
            # ------------------------------------------

            item_currency = product.get("currency")

            if (
                not isinstance(item_currency, str)
                or len(item_currency) != 3
                or not item_currency.isascii()
                or not item_currency.isalpha()
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Product has an invalid currency",
                )

            item_currency = item_currency.upper()

            if currency is None:
                currency = item_currency

            elif currency != item_currency:
                raise HTTPException(
                    status_code=409,
                    detail="Cart contains products with different currencies",
                )

            # ------------------------------------------
            # 8. VALIDATE INVENTORY RECORD
            # ------------------------------------------

            inventory = await self.client.get_inventory_by_sku(cart_sku)

            if not isinstance(inventory, dict):
                raise HTTPException(
                    status_code=502,
                    detail="Inventory Service returned an invalid record",
                )

            inventory_product_id = self._validate_uuid(
                inventory.get("catalog_product_id"),
                "inventory product ID",
            )

            inventory_variant_value = inventory.get("catalog_variant_id")

            inventory_variant_id = (
                self._validate_uuid(
                    inventory_variant_value,
                    "inventory variant ID",
                )
                if inventory_variant_value is not None
                else None
            )

            inventory_sku = self._validate_string(
                inventory.get("sku"),
                "inventory SKU",
                MAX_SKU_LENGTH,
            )

            if (
                inventory_product_id != product_id
                or inventory_sku != cart_sku
                or inventory_variant_id != variant_id
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Inventory record does not match the catalog item",
                )

            inventory_id = self._validate_uuid(
                inventory.get("id"),
                "inventory item ID",
            )

            available_quantity = self._validate_non_negative_integer(
                inventory.get("available_quantity"),
                "inventory available quantity",
                maximum=MAX_INTEGER,
            )

            if available_quantity < quantity:
                raise HTTPException(
                    status_code=409,
                    detail=f"Insufficient stock for SKU {cart_sku}",
                )

            # ------------------------------------------
            # 9. CALCULATE ORDER TOTALS
            # ------------------------------------------

            line_total = unit_price * quantity

            if line_total > MAX_BIGINT:
                raise HTTPException(
                    status_code=409,
                    detail="Order line total exceeds the supported limit",
                )

            subtotal_minor += line_total

            if subtotal_minor > MAX_BIGINT:
                raise HTTPException(
                    status_code=409,
                    detail="Order subtotal exceeds the supported limit",
                )

            # ------------------------------------------
            # 10. AGGREGATE INVENTORY QUANTITIES
            # ------------------------------------------

            aggregated_quantity = (
                inventory_quantities.get(inventory_id, 0) + quantity
            )

            if aggregated_quantity > MAX_INTEGER:
                raise HTTPException(
                    status_code=409,
                    detail="Inventory reservation quantity exceeds the limit",
                )

            inventory_quantities[inventory_id] = aggregated_quantity

            # ------------------------------------------
            # 11. BUILD ORDER ITEM
            # ------------------------------------------

            order_items.append(
                {
                    "product_id": product_id,
                    "variant_id": variant_id,
                    "product_name": product_name,
                    "sku": cart_sku,
                    "variant_name": variant_name,
                    "quantity": quantity,
                    "unit_price_minor": unit_price,
                    "line_total_minor": line_total,
                }
            )

        # ----------------------------------------------
        # 12. BUILD INVENTORY RESERVATION PAYLOAD
        # ----------------------------------------------

        inventory_items = [
            {
                "inventory_item_id": inventory_id,
                "quantity": quantity,
            }
            for inventory_id, quantity in sorted(
                inventory_quantities.items()
            )
        ]

        if len(inventory_items) > MAX_RESERVATION_ITEMS:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Cart exceeds the maximum number of "
                    "inventory reservation items"
                ),
            )

        # ----------------------------------------------
        # 13. RETURN VALIDATED CHECKOUT DATA
        # ----------------------------------------------

        return {
            "user_id": normalized_user_id,
            "cart_id": cart_id,
            "currency": currency,
            "items": order_items,
            "inventory_items": inventory_items,
            "subtotal_minor": subtotal_minor,
        }
