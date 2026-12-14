"""uvicorn must not log WebSocket handshakes: their query strings carry auth tokens in clear."""

import logging
import logging.config

from openshelf_os_server.core.logging_config import configure_logging
from openshelf_os_server.launcher import uvicorn_log_config


def test_websocket_handshake_lines_stay_out_of_the_log():
	configure_logging()
	# uvicorn.Config applies its dictConfig after the app configured logging, as on a device.
	logging.config.dictConfig(uvicorn_log_config())

	assert logging.getLogger("uvicorn.error").isEnabledFor(logging.INFO) is False
	assert logging.getLogger("uvicorn.access").isEnabledFor(logging.INFO) is False
