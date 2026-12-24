"""The FastAPI application (ADR-016). Step 8a commit 2 serves liveness only; the reader, REST
and the WebSocket arrive in commits 3 and 4."""

from fastapi import FastAPI
from pydantic import BaseModel

from fraudsvc.core.settings import Settings


class Health(BaseModel):
    status: str


def create_app(settings: Settings) -> FastAPI:
    app = FastAPI(
        title="Real-Time Fraud Detection Service",
        version="0.1.0",
        description="Scored transactions from the Redis Streams pipeline (ADR-016).",
    )
    app.state.settings = settings

    @app.get("/health", response_model=Health, tags=["ops"])
    def health() -> Health:
        """Liveness only: answers without touching Redis."""
        return Health(status="ok")

    return app
