import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from psycopg import Error
from starlette.concurrency import run_in_threadpool

from netops_inventory import cameras, netdisco
from netops_inventory.model import inventory, load

from . import camera_store, connectivity
from .identity import ReaderPolicy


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
    recorder_cache = {}
    registry = load(root / "cameras.yml")
    bindings = cameras.bindings(registry)
    excluded = {d.address for d in devices} | {r["address"] for r in registry["recorders"].values()}
    checks = {} if demo else connectivity.approved_checks(bindings, excluded)
    retry_after = {}
    probe_lock = Lock()
    if demo:
        sample_data = load(sample)
        sources = cameras.read_recorders(registry, sample_data)
        recorder_cache["recorders"] = sources
        recorder_cache["fleet"] = camera_store.collect(
            devices, registry, sources, checks, sample=sample_data
        )
    interval = int(os.getenv("TRACKER_REFRESH_SECONDS", "30" if len(devices) > 100 else "5"))
    if not 5 <= interval <= 300:
        raise ValueError("TRACKER_REFRESH_SECONDS must be 5..300")
    persistent = not demo and bool(os.getenv("CAMERA_DSN"))

    def poll_recorders(stop):
        while not stop.is_set():
            recorder_cache.update(
                recorders=cameras.read_recorders(registry, previous=recorder_cache.get("recorders")),
            )
            stop.wait(300)

    @asynccontextmanager
    async def lifespan(_app):
        stop = Event()
        threads = []
        if not demo:
            threads.append(Thread(target=poll_recorders, args=(stop,), daemon=True))
            threads.append(
                Thread(
                    target=camera_store.refresh,
                    args=(devices, registry, stop, recorder_cache, checks, interval),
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
        from netops_inventory.setup import recorder_keys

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
            netdisco.query("SELECT ip, port, status FROM device_port_power LIMIT 0", ())
            netdisco.query("SELECT ip, last_discover FROM device LIMIT 0", ())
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

    @app.post("/api/cameras/http")
    def test_http(request: Request, recorder: str, external_id: str):
        if request.headers.get("x-netops-action") != "test-http":
            raise HTTPException(403, "Explicit check required")
        targets = connectivity.available_checks(checks, recorder_cache.get("recorders", {}))
        address = targets.get((recorder, external_id))
        if not address:
            raise HTTPException(409, "No current approved target")
        with probe_lock:
            now = monotonic()
            if retry_after.get(address, 0) > now:
                raise HTTPException(429, "Wait before checking again")
            retry_after[address] = now + 10
        return connectivity.check_http(address)

    @app.get("/api/cameras")
    def status(
        sort: Literal["name", "seen", "mac"] = "name",
        q: str = Query("", max_length=165),
        state: Literal["all", "attention", "recent", "unmapped", "missing"] = "all",
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=100),
    ):
        fleet = recorder_cache.get("fleet")
        if fleet is None:
            raise HTTPException(503, "Waiting for first inventory update")
        age = (datetime.now(UTC) - datetime.fromisoformat(fleet.checked)).total_seconds()
        if not demo and age > max(90, interval * 3):
            raise HTTPException(503, "Collector overdue")
        return {
            "demo": demo,
            "refresh": interval,
            **fleet.page(q=q, sort=sort, state=state, offset=offset, limit=limit),
        }

    return app
