import os
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from time import monotonic

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from psycopg import Error

from . import cameras, netdisco
from .model import inventory


def create_app():
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    demo = os.getenv("TRACKER_DEMO") == "1"
    root = Path("examples") if demo else Path(os.environ["TRACKER_DATA"])
    devices = inventory(root / "inventory.yml")
    sample = root / "observations.yml" if demo else None
    lock = Lock()
    cache = {}

    @app.middleware("http")
    async def controls(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/")
    def ui():
        return FileResponse(Path(__file__).with_name("index.html"))

    @app.get("/view.js")
    def script():
        return FileResponse(Path(__file__).with_name("view.js"), media_type="text/javascript")

    @app.get("/view.css")
    def styles():
        return FileResponse(Path(__file__).with_name("view.css"), media_type="text/css")

    def response(rows):
        return {"demo": demo, "checked": datetime.now(UTC).isoformat(), "results": rows}

    @app.get("/api/mac/{value}")
    def history(value: str):
        try:
            return response(netdisco.history(value, devices, sample))
        except ValueError as e:
            raise HTTPException(422, "Invalid MAC") from e
        except Error as e:
            raise HTTPException(503, "Netdisco unavailable") from e

    @app.get("/api/cameras")
    def status():
        with lock:
            if cache.get("expires", 0) < monotonic():
                try:
                    rows = cameras.report(devices, root / "cameras.yml", sample)
                except Error as e:
                    raise HTTPException(503, "Netdisco unavailable") from e
                cache.update(expires=monotonic() + 30, data=response(rows))
            return cache["data"]

    return app
