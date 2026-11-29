"""
Shared state: device configs, plus when devices were last heard from.

`seen` is a separate table in the same file so device configs (which GET /
returns to the device, and /all returns to everyone) never carry UI data.
"""
import logging
import time
from sqlitedict import SqliteDict

logger = logging.getLogger(__name__)

db = SqliteDict("data/kv.db")
seen = SqliteDict("data/kv.db", tablename="seen")


def record_seen(mac, kind, ip):
  """
  Note that device `mac` made a `kind` request ("config" or "update").
  Best effort: a failure here must never affect the device's response.
  """
  try:
    entry = seen.get(mac, {})
    entry[kind] = {"at": time.time(), "ip": ip}
    seen[mac] = entry
    seen.commit()
  except Exception:
    logger.exception(f"Could not record {kind} request from {mac}")
