from __future__ import annotations

import copy
import os

import uvicorn

from openshelf_os.operating_mode import OperatingMode
from openshelf_os.runtime_state import RuntimeStatePaths, ensure_mode_workspace


def _migrate_legacy_production_config() -> None:
    active = RuntimeStatePaths.current()
    production = RuntimeStatePaths.for_mode(OperatingMode.production, active.data_dir)
    legacy_settings = active.data_dir / "settings.json"

    if production.config_path.exists() or legacy_settings.exists() is False:
        return

    from openshelf_os_server.settings import _migrate_legacy_settings  # noqa: PLC0415

    _migrate_legacy_settings(legacy_settings, production.config_path)


def bootstrap_runtime_state() -> None:
    _migrate_legacy_production_config()
    ensure_mode_workspace()


def uvicorn_log_config() -> dict:
    log_config = copy.deepcopy(uvicorn.config.LOGGING_CONFIG)
    # Through the root handlers like every other logger, so uvicorn's warnings and ASGI
    # tracebacks reach the persistent log as JSON instead of only uvicorn's stderr handler.
    log_config["loggers"]["uvicorn"] = {"handlers": [], "level": "INFO", "propagate": True}
    log_config["loggers"]["uvicorn.access"]["level"] = "ERROR"
    # uvicorn applies this dict after configure_logging, so the WARNING set there would be undone:
    # at INFO it prints every WebSocket handshake with its query string, auth tokens included.
    log_config["loggers"]["uvicorn.error"]["level"] = "WARNING"
    log_config["loggers"]["watchfiles"] = {"level": "ERROR"}
    return log_config


def start() -> None:
    # Fork the production runtime state before serving, and keep uvicorn's
    # reloader parent from importing openshelf_os_server.main (which would
    # otherwise load FastAPI, SQLAlchemy, Sentry, and every router twice).
    bootstrap_runtime_state()

    # Only the service keeps the persistent log: tests, scripts and `docker compose run`
    # one-offs import main too, and must not write into it.
    # (logging_config.PERSISTENT_LOG_ENV; not imported, to keep the reloader parent light.)
    os.environ["OPENSHELF_API_LOG"] = "1"
    log_config = uvicorn_log_config()

    reload_enabled = os.environ.get("UVICORN_RELOAD", "false").lower() == "true"
    reload_dirs = None
    reload_includes = None
    reload_excludes = None

    if reload_enabled is True:
        reload_dirs = [
            "/app/openshelf_hardware/packages/hardware/src/hardware",
            "/app/openshelf_hardware/packages/openshelf_os/src/openshelf_os",
            "/app/openshelf_hardware/packages/openshelf_os_server/src/openshelf_os_server",
        ]
        reload_includes = ["*.py"]
        reload_excludes = ["*.json", "*.db", "*.db-shm", "*.db-wal"]

    uvicorn.run(
        "openshelf_os_server.main:app",
        host="0.0.0.0",
        port=8000,
        reload=reload_enabled,
        reload_dirs=reload_dirs,
        reload_includes=reload_includes,
        reload_excludes=reload_excludes,
        log_config=log_config,
        # Room for in-flight hardware operations (a rail power cycle holds power off for
        # 3s). Persistent streams end on the shutdown signal themselves (SSE through
        # sse-starlette, MJPEG through AppStatus), so the drain stops as soon as the
        # ordinary requests do.
        timeout_graceful_shutdown=5,
    )
