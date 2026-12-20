"""Constants for the ARM Pipeline integration."""
from datetime import timedelta

DOMAIN = "arm_pipeline"
CONF_URL = "url"
CONF_TOKEN = "token"
SCAN_INTERVAL = timedelta(seconds=30)
MAX_BYTES = 256 * 1024          # the summary is a few KB; anything bigger is refused
TIMEOUT = 10
