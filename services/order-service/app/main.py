
import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI

from app.api.v1.checkout import router as checkout_router
from app.api.v1.orders import router as orders_router
from app.core.config import settings
from app.core.database import engine
from app.core.http_client import create_http_client
from app.services.checkout_compensation_worker import (
    run_compensation_worker,
)


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize shared HTTP client.
    app.state.http_client = await create_http_client()

    # Start checkout compensation recovery worker.
    compensation_task = asyncio.create_task(
        run_compensation_worker(app.state.http_client),
        name="checkout-compensation-worker",
    )

    logger.info("Order service started")

    try:
        yield

    finally:
        # Stop background worker before closing shared resources.
        compensation_task.cancel()

        with suppress(asyncio.CancelledError):
            await compensation_task

        # Close HTTP client and database engine.
        await app.state.http_client.aclose()
        await engine.dispose()

        logger.info("Order service shut down")


app = FastAPI(
    title=settings.APP_NAME,
    debug=settings.DEBUG,
    lifespan=lifespan,
)


# Register Orders API.
app.include_router(
    orders_router,
    prefix="/api/v1",
)


# Register Checkout API.
app.include_router(
    checkout_router,
    prefix="/api/v1",
)


@app.get("/health")
async def health():
    return {
        "service": "order-service",
        "status": "healthy",
    }
