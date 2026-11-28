
from urllib.parse import quote

import httpx
from fastapi import HTTPException

from app.core.config import settings


class CheckoutClient:

    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    # --------------------------------------------------
    # URL HELPERS
    # --------------------------------------------------

    @staticmethod
    def _service_url(base_url: str, path: str) -> str:
        return f"{base_url.rstrip('/')}/{path.lstrip('/')}"

    # --------------------------------------------------
    # RESPONSE HELPERS
    # --------------------------------------------------

    @staticmethod
    def _read_json(
        response: httpx.Response,
        error_message: str,
    ) -> dict:
        """Parse a JSON object response."""

        try:
            data = response.json()
        except ValueError as exc:
            raise HTTPException(
                status_code=502,
                detail=error_message,
            ) from exc

        if not isinstance(data, dict):
            raise HTTPException(
                status_code=502,
                detail=error_message,
            )

        return data

    @staticmethod
    def _read_list_or_items(
        response: httpx.Response,
        error_message: str,
    ) -> list:
        """Parse either a JSON list or an object containing items."""

        try:
            data = response.json()
        except ValueError as exc:
            raise HTTPException(
                status_code=502,
                detail=error_message,
            ) from exc

        if isinstance(data, list):
            result = data
        elif isinstance(data, dict) and isinstance(data.get("items"), list):
            result = data["items"]
        else:
            raise HTTPException(
                status_code=502,
                detail=error_message,
            )

        if not all(isinstance(item, dict) for item in result):
            raise HTTPException(
                status_code=502,
                detail=error_message,
            )

        return result

    @staticmethod
    def _raise_service_error(
        service_name: str,
        exc: httpx.RequestError,
    ):
        """Convert HTTP transport failures into service errors."""

        raise HTTPException(
            status_code=502,
            detail=f"{service_name} is temporarily unavailable",
        ) from exc

    @staticmethod
    def _raise_unexpected_status(
        response: httpx.Response,
        service_name: str,
        error_message: str,
    ):
        """Convert unsuccessful service responses into HTTP errors."""

        if 400 <= response.status_code < 500:
            raise HTTPException(
                status_code=409,
                detail=error_message,
            )

        raise HTTPException(
            status_code=502,
            detail=f"{service_name} returned an unsuccessful response",
        )

    @staticmethod
    def _raise_inventory_uncertain():
        raise HTTPException(
            status_code=502,
            detail=(
                "Inventory operation outcome is uncertain. "
                "Reconcile the operation before retrying."
            ),
        )

    # --------------------------------------------------
    # CART SERVICE
    # --------------------------------------------------

    async def get_cart(self, access_token: str) -> dict:

        url = self._service_url(
            settings.CART_SERVICE_URL,
            "/api/v1/carts/me",
        )

        try:
            response = await self.client.get(
                url,
                headers={
                    "Authorization": f"Bearer {access_token}",
                },
            )

        except httpx.RequestError as exc:
            self._raise_service_error("Cart Service", exc)

        if response.status_code != 200:
            raise HTTPException(
                status_code=502,
                detail="Unable to retrieve customer cart",
            )

        return self._read_json(
            response,
            "Cart Service returned an invalid response",
        )

    # --------------------------------------------------
    # CATALOG SERVICE
    # --------------------------------------------------

    async def get_product(self, product_id: str) -> dict:

        encoded_product_id = quote(str(product_id), safe="")

        url = self._service_url(
            settings.CATALOG_SERVICE_URL,
            f"/api/v1/products/{encoded_product_id}",
        )

        try:
            response = await self.client.get(url)

        except httpx.RequestError as exc:
            self._raise_service_error("Catalog Service", exc)

        if response.status_code == 404:
            raise HTTPException(
                status_code=409,
                detail=f"Product {product_id} is unavailable",
            )

        if response.status_code != 200:
            self._raise_unexpected_status(
                response,
                "Catalog Service",
                f"Product {product_id} is unavailable",
            )

        return self._read_json(
            response,
            "Catalog Service returned an invalid product response",
        )

    async def get_variants(self, product_id: str) -> list:

        encoded_product_id = quote(str(product_id), safe="")

        url = self._service_url(
            settings.CATALOG_SERVICE_URL,
            f"/api/v1/products/{encoded_product_id}/variants",
        )

        try:
            response = await self.client.get(url)

        except httpx.RequestError as exc:
            self._raise_service_error("Catalog Service", exc)

        if response.status_code != 200:
            self._raise_unexpected_status(
                response,
                "Catalog Service",
                "Unable to retrieve product variants",
            )

        return self._read_list_or_items(
            response,
            "Catalog Service returned malformed variant records",
        )

    # --------------------------------------------------
    # INVENTORY SERVICE: LOOKUP BY SKU
    # --------------------------------------------------

    async def get_inventory_by_sku(self, sku: str) -> dict:

        encoded_sku = quote(sku, safe="")

        url = self._service_url(
            settings.INVENTORY_SERVICE_URL,
            f"/api/v1/inventory/by-sku/{encoded_sku}",
        )

        try:
            response = await self.client.get(url)

        except httpx.RequestError as exc:
            self._raise_service_error("Inventory Service", exc)

        if response.status_code == 404:
            raise HTTPException(
                status_code=409,
                detail=f"Inventory unavailable for SKU {sku}",
            )

        if response.status_code != 200:
            self._raise_unexpected_status(
                response,
                "Inventory Service",
                "Unable to retrieve inventory",
            )

        return self._read_json(
            response,
            "Inventory returned an invalid inventory response",
        )

    # --------------------------------------------------
    # INVENTORY SERVICE: RESERVE
    # --------------------------------------------------

    async def reserve_stock(
        self,
        order_reference: str,
        inventory_items: list[dict],
        idempotency_key: str,
    ) -> dict:
        """
        Create an inventory reservation.

        A timeout, server error, unexpected status, or malformed
        success response may occur after Inventory has committed.

        The caller MUST reconcile using the same idempotency key.
        """

        url = self._service_url(
            settings.INVENTORY_SERVICE_URL,
            "/api/v1/reservations/",
        )

        try:
            response = await self.client.post(
                url,
                headers={
                    "Idempotency-Key": idempotency_key,
                },
                json={
                    "order_reference": order_reference,
                    "items": inventory_items,
                },
            )

        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=502,
                detail=(
                    "Inventory reservation outcome is uncertain. "
                    "Reconcile using the same idempotency key."
                ),
            ) from exc

        # A 4xx response represents a definite request rejection.
        if 400 <= response.status_code < 500:
            raise HTTPException(
                status_code=409,
                detail="Inventory rejected the reservation request",
            )

        # Unexpected statuses may represent an ambiguous operation.
        if response.status_code not in (200, 201):
            self._raise_inventory_uncertain()

        # Malformed success responses are also potentially ambiguous.
        return self._read_json(
            response,
            "Inventory reservation response is invalid",
        )

    # --------------------------------------------------
    # INVENTORY SERVICE: RECONCILE RESERVATION
    # --------------------------------------------------

    async def get_reservation_by_idempotency_key(
        self,
        idempotency_key: str,
    ) -> dict | None:
        """
        Retrieve an existing reservation.

        Only HTTP 404 means no reservation was found.
        Other unsuccessful responses must not be treated as absence.
        """

        encoded_key = quote(idempotency_key, safe="")

        url = self._service_url(
            settings.INVENTORY_SERVICE_URL,
            (
                "/api/v1/reservations/"
                f"by-idempotency-key/{encoded_key}"
            ),
        )

        try:
            response = await self.client.get(url)

        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=502,
                detail="Unable to reconcile inventory reservation",
            ) from exc

        if response.status_code == 404:
            return None

        if response.status_code != 200:
            raise HTTPException(
                status_code=502,
                detail="Unable to reconcile inventory reservation",
            )

        return self._read_json(
            response,
            "Inventory returned an invalid reservation lookup response",
        )

    # --------------------------------------------------
    # INVENTORY SERVICE: RELEASE
    # --------------------------------------------------

    async def release_stock(self, reservation_id: str) -> dict:
        """
        Release a reservation.

        The caller must preserve compensation state if the outcome
        cannot be confirmed.
        """

        encoded_reservation_id = quote(
            str(reservation_id),
            safe="",
        )

        url = self._service_url(
            settings.INVENTORY_SERVICE_URL,
            f"/api/v1/reservations/{encoded_reservation_id}/release",
        )

        try:
            response = await self.client.post(url)

        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=502,
                detail="Inventory reservation release outcome is uncertain",
            ) from exc

        if response.status_code != 200:
            raise HTTPException(
                status_code=502,
                detail="Failed to release inventory reservation",
            )

        data = self._read_json(
            response,
            "Inventory returned an invalid release response",
        )

        if data.get("status") not in ("released", "expired"):
            raise HTTPException(
                status_code=502,
                detail="Inventory did not confirm reservation release",
            )

        return data

    # --------------------------------------------------
    # INVENTORY SERVICE: CONFIRM
    # --------------------------------------------------

    async def confirm_stock(self, reservation_id: str) -> dict:
        """
        Confirm a reservation.

        A failed or uncertain confirmation must be reconciled before
        attempting another business transition.
        """

        encoded_reservation_id = quote(
            str(reservation_id),
            safe="",
        )

        url = self._service_url(
            settings.INVENTORY_SERVICE_URL,
            f"/api/v1/reservations/{encoded_reservation_id}/confirm",
        )

        try:
            response = await self.client.post(url)

        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=502,
                detail=(
                    "Inventory reservation confirmation outcome is uncertain"
                ),
            ) from exc

        if response.status_code != 200:
            raise HTTPException(
                status_code=502,
                detail="Failed to confirm inventory reservation",
            )

        data = self._read_json(
            response,
            "Inventory returned an invalid confirmation response",
        )

        if data.get("status") != "confirmed":
            raise HTTPException(
                status_code=502,
                detail="Inventory did not confirm the reservation",
            )

        return data
