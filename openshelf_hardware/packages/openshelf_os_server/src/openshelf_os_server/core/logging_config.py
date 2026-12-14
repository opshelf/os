"""Structured logging configuration for observability."""
import logging
import os
import sys
from contextvars import ContextVar
from typing import Any, MutableMapping, Mapping, cast

import structlog
from structlog.typing import WrappedLogger
from pythonjsonlogger.json import JsonFormatter

from pathlib import Path

from hardware.motion_log import MotionLog
from openshelf_os.correlation import correlation_id_var

user_id_var: ContextVar[int | None] = ContextVar("user_id", default=None)


class CustomJsonFormatter(JsonFormatter):
	"""Custom JSON formatter that adds context variables."""

	def add_fields(
		self,
		log_record: dict[str, Any],
		record: logging.LogRecord,
		message_dict: dict[str, Any]
	) -> None:
		# No per-line service/environment/device_id: they are constant on a device (the host and
		# the file name say which one), and they were ~30% of each line.
		super().add_fields(log_record, record, message_dict)

		correlation_id = correlation_id_var.get()
		if correlation_id is not None:
			log_record['correlation_id'] = correlation_id

		user_id = user_id_var.get()
		if user_id is not None:
			log_record['user_id'] = user_id


def add_context_to_event_dict(
	logger: WrappedLogger,
	method_name: str,
	event_dict: MutableMapping[str, Any]
) -> Mapping[str, Any]:
	"""Add context variables to structlog event dict."""
	correlation_id = correlation_id_var.get()
	if correlation_id is not None:
		event_dict['correlation_id'] = correlation_id

	user_id = user_id_var.get()
	if user_id is not None:
		event_dict['user_id'] = user_id

	return event_dict


def render_to_log_kwargs_preserve_event(
	logger: WrappedLogger,
	method_name: str,
	event_dict: MutableMapping[str, Any]
) -> Mapping[str, Any]:
	event = event_dict.get("event")
	log_kwargs = structlog.stdlib.render_to_log_kwargs(logger, method_name, event_dict)
	extra = log_kwargs.get("extra")

	if isinstance(extra, dict) is False or event is None:
		return log_kwargs

	extra_dict = cast(dict[str, Any], extra)

	if "event" not in extra_dict:
		extra_dict["event"] = event

	return log_kwargs


# Persistent copy of the log under data/api_log, written by the service process only (the
# launcher sets PERSISTENT_LOG_ENV). docker drops a container's log when the container is
# recreated, which every deploy does, and writes it without fsync, so a power cut can leave
# its tail lost or unreadable. Files per UTC hour and boot, fsynced every 5 s, 1 GiB in all,
# about ten days of continuous cycling. Not the journal: on the robots each journal entry
# costs 50-125 KB of SD writes, and at 7 lines/s docker's journald driver wrote 34 MB per
# 5 min against 13 MB for this writer (bench, 4 KiB pages); fsync every 15 s saves little.
PERSISTENT_LOG_ENV = "OPENSHELF_API_LOG"
PERSISTENT_LOG_DIR = Path(os.getenv("OPENSHELF_DATA_DIR", "data")) / "api_log"
PERSISTENT_LOG_MAX_BYTES = 1024**3
PERSISTENT_LOG_FSYNC_S = 5.0


class PersistentLogHandler(logging.Handler):
	def __init__(self, sink: MotionLog) -> None:
		super().__init__()
		self.sink = sink

	def emit(self, record: logging.LogRecord) -> None:
		# The writer reports its own failures (a full disk) through logging; queueing those back
		# into the failing writer would repeat them every second and flush the docker tail.
		if record.name == "hardware.motion_log":
			return
		try:
			self.sink.write_line(self.format(record))
		except Exception:
			self.handleError(record)

	def close(self) -> None:
		# logging.shutdown() calls this at exit: a deploy stops the container with SIGTERM, and
		# the lines of the last fsync interval would otherwise die with the writer thread.
		self.sink.close()
		super().close()


def configure_logging() -> None:
	"""Configure structured logging for the application."""
	# INFO by default: DEBUG (per-poll door clamps, httpx, SSE echoes) filled the 50 MB container
	# log in under an hour. Set LOG_LEVEL=DEBUG in the checkout .env for a tracing session.
	log_level = os.getenv('LOG_LEVEL', 'INFO').upper()
	app_level = getattr(logging, log_level, logging.INFO)

	logging.basicConfig(
		level=app_level,
		handlers=[
			logging.StreamHandler(sys.stdout)
		]
	)

	if os.getenv(PERSISTENT_LOG_ENV) == "1":
		logging.root.addHandler(
			PersistentLogHandler(
				MotionLog(
					PERSISTENT_LOG_DIR,
					max_bytes=PERSISTENT_LOG_MAX_BYTES,
					prefix="api",
					fsync_interval_s=PERSISTENT_LOG_FSYNC_S,
				)
			)
		)

	for handler in logging.root.handlers:
		handler.setFormatter(
			# `timestamp` (ISO, UTC, microseconds) replaces asctime, which repeated it.
			CustomJsonFormatter(
				'%(name)s %(levelname)s %(message)s',
				timestamp=True
			)
		)

	structlog.configure(
		processors=[
			structlog.contextvars.merge_contextvars,
			structlog.stdlib.filter_by_level,
			structlog.stdlib.add_logger_name,
			structlog.stdlib.add_log_level,
			structlog.stdlib.PositionalArgumentsFormatter(),
			structlog.processors.TimeStamper(fmt="iso"),
			structlog.processors.StackInfoRenderer(),
			structlog.processors.format_exc_info,
			structlog.processors.UnicodeDecoder(),
			add_context_to_event_dict,
			render_to_log_kwargs_preserve_event,
		],
		logger_factory=structlog.stdlib.LoggerFactory(),
		wrapper_class=structlog.stdlib.BoundLogger,
		cache_logger_on_first_use=True,
	)

	for name in ("openshelf_os_server", "openshelf_os", "hardware"):
		logging.getLogger(name).setLevel(app_level)

	third_party_warning = (
		"aiosqlite",
		"asyncio",
		# One INFO line per request: the cycle-test client polls the API every second.
		"httpcore",
		"httpx",
		"pymodbus",
		"serial",
		"serial_asyncio",
		# Its DEBUG chunk echoes were ~98% of the API log, rotating minutes of history away.
		"sse_starlette",
		"urllib3",
	)
	for name in third_party_warning:
		logging.getLogger(name).setLevel(logging.WARNING)

	is_modbus_trace_enabled = os.getenv('MODBUS_TRACE', 'false').lower() == 'true'
	modbus_level = logging.DEBUG if is_modbus_trace_enabled is True else logging.INFO
	logging.getLogger("hardware.controller.controller").setLevel(modbus_level)

	logging.getLogger("uvicorn.access").setLevel(logging.ERROR)
	logging.getLogger("uvicorn.error").setLevel(logging.WARNING)
	logging.getLogger("watchfiles.main").setLevel(logging.ERROR)


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
	"""Get a structured logger instance."""
	logger: structlog.stdlib.BoundLogger = structlog.get_logger(name)
	return logger


def set_correlation_id(correlation_id: str) -> None:
	"""Set correlation ID for current context."""
	correlation_id_var.set(correlation_id)

def get_correlation_id() -> str | None:
    return correlation_id_var.get()


def clear_context() -> None:
	"""Clear all context variables."""
	correlation_id_var.set(None)
	user_id_var.set(None)
