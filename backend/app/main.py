from __future__ import annotations

import hmac
import logging
import os
from datetime import date
from pathlib import Path
from typing import cast

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import RedirectResponse

log = logging.getLogger("phh.auth")
log_refresh = logging.getLogger("phh.refresh")

from .db import Database
from .healthkit import HealthKitStore, register_healthkit_routes
from .healthkit.raw import ensure_supported_raw_schema
from .hub_status import build_status
from .hubanalytics.api import register_analytics_routes
from .hubanalytics.api_extras import register_extra_routes
from .hubanalytics.api_routes import PRIVATE, register_route_routes
from .hubanalytics.energy import EnergyReader, read_energy, register_energy_routes
from .hubanalytics import cgm_refresh, health_refresh
from .hubanalytics.l2 import HK_GLUCOSE
from .hubanalytics.energy_refresh import EnergyRefreshWorker, REFRESH_TYPES, affected_dates
from .hubanalytics.routes import configured_mask_m
from .coach.api import register_coach_routes
from .knowledge.api import register_knowledge_routes
from .checkin import initialize as initialize_checkins, register_checkin_routes, today_hkt
from .calibration import calibration_report

# Expose only known non-location channels on the legacy endpoint. New provider
# streams stay private by default; coordinates are served only by the masked API.
LEGACY_STREAMS = ("timestamp", "time", "power", "watts", "heart_rate", "heartrate", "cadence",
                  "speed", "enhanced_speed", "velocity_smooth")


def _wake_energy(reader: EnergyReader, date_local: str) -> float | None:
    try:
        day = date.fromisoformat(date_local)
    except ValueError:
        return None
    if date.min < day < date.max:
        return read_energy(reader, day)["wake_value"]
    return None


def _private_response(response: Response) -> None:
    response.headers.update(PRIVATE)


def _map_directory(web_dir: Path) -> Path | None:
    raw = os.environ.get("PERSONAL_HEALTH_HUB_MAP_DIR")
    if not raw:
        return None
    directory = Path(raw).expanduser().resolve()
    if directory.is_relative_to(web_dir.resolve()):
        raise ValueError("basemap_directory_must_be_outside_web_root")
    return directory


def default_db_path() -> Path:
    return Path(os.environ.get("PERSONAL_HEALTH_HUB_DB", "~/Library/Application Support/PersonalHealthHub/runtime/health-hub.sqlite3")).expanduser()


def _read_token_from_environment() -> str:
    return os.environ.get("PERSONAL_HEALTH_HUB_READ_TOKEN", "")


def _access_verifier_from_environment():
    """Cloudflare Access user-login JWT support; off (None) without a valid config file."""
    from .access_auth import verifier_from_environment
    try:
        return verifier_from_environment()
    except (ValueError, OSError):
        return None  # unsafe or incomplete config: stay on read-token only (fail closed)


def create_app(db_path: str | Path | None = None, *, enable_raw: bool = False,
               read_token: str | None = None, access_verifier=None) -> FastAPI:
    """Build the hub app.

    Read endpoints under /api/ require Authorization: Bearer <read token>, or a valid Cloudflare
    Access user-login JWT (Cf-Access-Jwt-Assertion; see access_auth.py) when that is configured. The read
    token is separate from the HealthKit ingestion token. With no read token configured
    the read API fails closed (503). /health carries no data and stays open.
    """
    expected_read_token = read_token if read_token is not None else _read_token_from_environment()
    verifier = access_verifier if access_verifier is not None else _access_verifier_from_environment()
    web_dir = Path(__file__).with_name("web")
    analytics_enabled = os.environ.get("PERSONAL_HEALTH_HUB_DISABLE_ENERGY_ROUTES", "").lower() not in {"1", "true", "yes"}
    if analytics_enabled and configured_mask_m() <= 0:
        raise ValueError("track_mask_must_be_positive")
    map_dir = _map_directory(web_dir) if analytics_enabled else None

    def require_read_token(authorization: str | None = Header(default=None),
                           cf_access_jwt_assertion: str | None = Header(default=None)) -> None:
        if verifier is not None and cf_access_jwt_assertion:
            from .access_auth import AccessDenied
            try:
                verifier.verify(cf_access_jwt_assertion)
                return
            except AccessDenied as exc:
                log.warning("access_denied reason=%s", exc)  # reason code only, never the email or token
                if not authorization:
                    raise HTTPException(status_code=401, detail=str(exc)) from None
        if not expected_read_token:
            raise HTTPException(status_code=503, detail="read_api_disabled")
        scheme, _, provided = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not provided or not hmac.compare_digest(
                provided.strip().encode(), expected_read_token.encode()):
            raise HTTPException(status_code=401, detail="unauthorized",
                                headers={"WWW-Authenticate": "Bearer"})

    read_auth = [Depends(require_read_token)]

    def require_signed_in_user(cf_access_jwt_assertion: str | None = Header(default=None)) -> None:
        """Confirmations and calendar writes: only a verified Cloudflare Access user login. The read token alone
        (scripts, agents) cannot confirm anything, and no write secret is ever placed in the web page."""
        if verifier is not None and cf_access_jwt_assertion:
            from .access_auth import AccessDenied
            try:
                verifier.verify(cf_access_jwt_assertion)
                return
            except AccessDenied:
                pass
        raise HTTPException(status_code=403, detail="confirmation_requires_signed_in_user")

    user_write = [Depends(require_signed_in_user)]
    database = Database(db_path or default_db_path())
    if enable_raw:
        ensure_supported_raw_schema(database.connection)
    database.initialize()
    initialize_checkins(database.connection)
    app = FastAPI(title="Personal Health Hub", version="0.1.0")
    app.state.database = database
    healthkit_store = HealthKitStore(connection=database.connection)
    app.state.healthkit_store = healthkit_store
    energy_worker = EnergyRefreshWorker(database.path) if enable_raw and analytics_enabled else None
    app.state.energy_worker = energy_worker
    if energy_worker is not None:
        health_refresh.ensure_schema(database.path)
        cgm_refresh.ensure_schema(database.path)

        def followup(db_path, now=None) -> bool:
            did, failure = False, None
            for job in (health_refresh.run_due, cgm_refresh.run_due):        # one failing never starves the other
                try:
                    did = job(db_path, now) or did
                except Exception as exc:
                    failure = exc
            if failure is not None:
                raise failure
            return did

        energy_worker.followup = followup

    def journal_energy(connection, bodies):
        if energy_worker is not None:
            energy_worker.enqueue({day for body in bodies for day in affected_dates(body)}, connection=connection)
            journal_health(connection, bodies)
            journal_glucose(connection, bodies)

    def journal_glucose(connection, bodies):
        connection.execute("SAVEPOINT cgm_journal")                  # like the health journal: never affects the ACK
        try:
            times = [body.get("start") for body in bodies if body.get("typeID") == HK_GLUCOSE]
            if times:
                days, _ = cgm_refresh.affected(connection, times, today_hkt())
                cgm_refresh.enqueue(connection, days, energy_worker.coalesce_seconds)
        except Exception as exc:
            connection.execute("ROLLBACK TO cgm_journal")
            log_refresh.warning("glucose refresh journal failed: %s", type(exc).__name__)
        finally:
            connection.execute("RELEASE cgm_journal")

    def journal_health(connection, bodies):
        # its own savepoint: a failure here keeps the energy journal and never affects the upload ACK
        connection.execute("SAVEPOINT health_journal")
        try:
            today = today_hkt()
            health_refresh.enqueue(connection, {d for body in bodies for d in health_refresh.affected_dates(body, today)},
                                   energy_worker.coalesce_seconds)
        except Exception as exc:
            connection.execute("ROLLBACK TO health_journal")
            log_refresh.warning("health refresh journal failed: %s", type(exc).__name__)
        finally:
            connection.execute("RELEASE health_journal")

    register_healthkit_routes(
        app, healthkit_store, enable_raw=enable_raw,
        on_raw_commit=journal_energy if energy_worker else None,
        raw_commit_types=REFRESH_TYPES | health_refresh.HEALTH_TYPES | {HK_GLUCOSE},
    )
    if energy_worker:
        app.router.on_startup.append(energy_worker.start)
        app.router.on_shutdown.append(energy_worker.stop)
    # read routes: one connection per worker thread (see PerThreadConnection); ingestion keeps database.connection
    reader = database.reader()
    app.state.reader = reader
    register_checkin_routes(app, reader, read_auth)

    @app.get("/api/analytics/calibration", dependencies=read_auth)
    def checkin_calibration(days: int = Query(365, ge=1, le=365)):
        return calibration_report(reader, today_hkt(), days)

    # Browser UI (static files only, no data; owned by the UI session). Data stays behind /api auth.
    if web_dir.is_dir():
        from fastapi.staticfiles import StaticFiles
        app.mount("/app", StaticFiles(directory=web_dir, html=True), name="web")

        @app.get("/", include_in_schema=False)
        def root() -> RedirectResponse:  # health.<domain>/ opens the web UI instead of a JSON 404
            return RedirectResponse("/app/", status_code=302)

    @app.get("/health")
    def health() -> dict[str, str]:
        try:
            database.connection.execute("select 1").fetchone()
            return {"status": "ok", "database": "ok"}
        except Exception:
            return {"status": "degraded", "database": "error"}

    @app.get("/api/status", dependencies=read_auth)
    def status() -> dict[str, object]:
        count = reader.execute("select count(*) from activities").fetchone()[0]
        last = reader.execute("select status, finished_at from sync_runs order by id desc limit 1").fetchone()
        return {"data_mode": "real_database", "activity_count": count, "latest_sync": dict(last) if last else None}

    @app.get("/api/activities", dependencies=read_auth)
    def activities(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)) -> dict[str, object]:
        rows = reader.execute("select * from activities order by start_time_utc desc limit ? offset ?", (limit, offset)).fetchall()
        total = reader.execute("select count(*) from activities").fetchone()[0]
        return {"items": [dict(row) for row in rows], "limit": limit, "offset": offset, "total": total}

    @app.get("/api/activities/{activity_id}", dependencies=[*read_auth, Depends(_private_response)])
    def activity(activity_id: int) -> dict[str, object]:
        row = (reader.execute("select * from activities where id=?", (activity_id,)).fetchone()
               if 0 < activity_id < 2**63 else None)
        if not row:
            raise HTTPException(status_code=404, detail="activity_not_found", headers=PRIVATE)
        placeholders = ",".join("?" for _ in LEGACY_STREAMS)
        streams = reader.execute(
            "select stream_name, unit, time_basis, values_json from activity_streams "
            f"where activity_id=? and lower(trim(stream_name)) in ({placeholders})",
            (activity_id, *LEGACY_STREAMS)).fetchall()
        result = dict(row)
        result["streams"] = [dict(stream) for stream in streams]
        return result

    @app.get("/api/metrics/summary", dependencies=read_auth)
    def metrics_summary() -> dict[str, object]:
        row = reader.execute("select count(*) as activities, coalesce(sum(duration_s),0) as duration_s, coalesce(sum(distance_m),0) as distance_m from activities").fetchone()
        return dict(row)

    @app.get("/api/hub/status", dependencies=read_auth)
    def hub_status() -> dict[str, object]:
        """Value-free job and data-freshness status."""
        status_dir = os.environ.get("PERSONAL_HEALTH_HUB_STATUS_DIR")
        garmin_root = os.environ.get("PERSONAL_HEALTH_HUB_GARMIN_ROOT")
        status = build_status(reader,
                              status_dir=Path(status_dir) if status_dir else None,
                              garmin_root=Path(garmin_root) if garmin_root else None)
        # only an explicit "staging" changes what the web shows; anything else is treated as the real hub
        if os.environ.get("PERSONAL_HEALTH_HUB_ENVIRONMENT") == "staging":
            status["environment"] = "staging"
        return status

    register_analytics_routes(app, reader, read_auth)
    # Keep legacy stream protection active even when rolling back the new reads.
    if analytics_enabled:
        # PerThreadConnection forwards execute() via __getattr__.
        register_energy_routes(app, cast(EnergyReader, reader), [*read_auth, Depends(_private_response)])
        register_route_routes(app, reader, read_auth, map_dir=map_dir, wake_value_for_date=_wake_energy)
    register_extra_routes(app, reader, [*read_auth, Depends(_private_response)], write_auth=user_write)
    register_coach_routes(app, reader, read_auth)
    register_knowledge_routes(app, database.path, read_auth)

    @app.get("/api/sync/status", dependencies=read_auth)
    def sync_status() -> dict[str, object]:
        rows = reader.execute("select * from sync_runs order by id desc limit 20").fetchall()
        return {"items": [dict(row) for row in rows]}

    return app

def _raw_enabled_from_environment() -> bool:
    return os.environ.get("PERSONAL_HEALTH_HUB_ENABLE_RAW", "").lower() in {"1", "true", "yes"}


app = create_app(enable_raw=_raw_enabled_from_environment())
