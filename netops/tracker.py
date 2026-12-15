import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from psycopg import Error
from starlette.concurrency import run_in_threadpool

from . import camera_store, cameras, netdisco
from .identity import ReaderPolicy
from .model import inventory, load


def create_app():
    demo = os.getenv("TRACKER_DEMO") == "1"
    if demo and any(
        os.getenv(name) for name in ("TRACKER_DATA", "NETDISCO_DSN", "CAMERA_DSN", "TRACKER_ISSUER")
    ):
        raise ValueError("run the demo without live service configuration")
    policy = None if demo else ReaderPolicy()
    root = Path("examples") if demo else Path(os.environ["TRACKER_DATA"])
    devices = inventory(root / "inventory.yml")
    sample = root / "observations.yml" if demo else None
    lock = Lock()
    cache = {}
    recorder_cache = {}
    registry = load(root / "cameras.yml")
    cameras.bindings(registry)
    if demo:
        recorder_cache["recorders"] = cameras.read_recorders(registry, load(sample))
    persistent = not demo and bool(os.getenv("CAMERA_DSN"))

    def poll_recorders(stop):
        while not stop.is_set():
            recorder_cache.update(
                recorders=cameras.read_recorders(registry, previous=recorder_cache.get("recorders")),
                checked=monotonic(),
            )
            stop.wait(300)

    @asynccontextmanager
    async def lifespan(_app):
        stop = Event()
        threads = []
        if not demo:
            threads.append(Thread(target=poll_recorders, args=(stop,), daemon=True))
        if persistent:
            threads.append(
                Thread(
                    target=camera_store.refresh,
                    args=(devices, registry, stop, recorder_cache),
                    daemon=True,
                )
            )
        for thread in threads:
            thread.start()
        try:
            yield
        finally:
            stop.set()
            for thread in threads:
                thread.join(timeout=2)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.middleware("http")
    async def controls(request: Request, call_next):
        denied = None
        if policy is not None and request.url.path != "/readyz":
            denied = await run_in_threadpool(policy.deny, request.headers.get("authorization", ""))
        if denied:
            response = JSONResponse(
                {"detail": "Access denied"},
                status_code=denied,
                headers={"WWW-Authenticate": "Bearer"} if denied == 401 else {},
            )
        else:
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

    @app.get("/api/setup")
    def setup():
        from .setup import recorder_keys

        recorders = recorder_keys(root / "cameras.yml")
        configured = sum(
            bool(os.getenv(prefix + "_USER") and os.getenv(prefix + "_PASSWORD"))
            for prefix in recorders.values()
        )
        return {
            "demo": demo,
            "devices": len(devices),
            "recorders": len(recorders),
            "configured": 0 if demo else configured,
        }

    @app.get("/readyz")
    def readiness():
        if demo:
            return {"status": "demo"}
        try:
            netdisco.query("SELECT mac, switch, port, vlan, active, time_last FROM node LIMIT 0", ())
            netdisco.query("SELECT mac, ip, active, time_last FROM node_ip LIMIT 0", ())
            if persistent:
                with camera_store.connect() as conn:
                    conn.execute("SELECT mac FROM netops.camera LIMIT 0")
        except Error as exc:
            raise HTTPException(503, "Netdisco unavailable") from exc
        return {"status": "ready"}

    @app.get("/api/mac/{value}")
    def history(value: str):
        try:
            return response(netdisco.history(value, devices, sample))
        except ValueError as e:
            raise HTTPException(422, "Invalid MAC") from e
        except Error as e:
            raise HTTPException(503, "Netdisco unavailable") from e

    @app.get("/api/recorders")
    def recorders():
        rows = []
        sources = recorder_cache.get("recorders", {})
        for name, info in sorted(registry["recorders"].items()):
            source = sources.get(name)
            rows.append(
                {
                    "name": name,
                    "address": info["address"],
                    "serial": info.get("serial"),
                    "cameras": len(source["items"]) if source and source["checked"] else None,
                    "last_pull": source["checked"] if source else None,
                    "status": source["status"] if source else "Pending",
                }
            )
        return response(rows)

    @app.get("/api/cameras")
    def status(sort: Literal["name", "seen", "mac"] = "name", q: str = ""):
        search = q.strip()
        if len(search) > 165:
            raise HTTPException(422, "Search too long")
        if persistent:
            inventory_rows = recorder_cache.get("inventory", [])
            keys = [r["mac"] for r in inventory_rows if r["mac"]]
            try:
                rows = camera_store.fleet(keys, sort, search) if keys else []
            except Error as exc:
                raise HTTPException(503, "Camera store unavailable") from exc
            unmapped = [r for r in inventory_rows if not r["mac"]]
            if not unmapped:
                return response(rows)
            rows.extend(unmapped)
            data = response(rows)
        else:
            with lock:
                if cache.get("expires", 0) < monotonic():
                    try:
                        snapshot = load(sample) if demo else None
                        inventory_rows = cameras.inventory_rows(
                            registry, recorder_cache.get("recorders", {}), snapshot
                        )
                        rows = cameras.correlate(devices, inventory_rows, snapshot)
                    except Error as exc:
                        raise HTTPException(503, "Netdisco unavailable") from exc
                    cache.update(expires=monotonic() + 5, data=response(rows))
                data = cache["data"]
            rows = data["results"]
        if search:
            try:
                key = netdisco.mac(search)
            except ValueError:
                rows = [row for row in rows if row["name"].lower().startswith(search.lower())]
            else:
                rows = [row for row in rows if row["mac"] == key]
        if sort == "seen":
            rows = sorted(rows, key=lambda r: (r["last"] or {}).get("seen") or "", reverse=True)
        else:
            rows = sorted(rows, key=lambda r: (not r[sort], (r[sort] or "").lower()))
        return {**data, "results": rows}

    return app
