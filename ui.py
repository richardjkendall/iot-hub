"""
Browser UI for the hub, under /ui/. Only adds routes: the device-facing API
(/, /update) and the tooling API (/all, /bin, /dev, /upload) are unchanged.

Messages go through redirect query strings rather than flask.flash, so the UI
needs no secret key (and works across gunicorn workers without one).
"""
import hashlib
import json
import logging
import os
import re
import secrets
import time
import paho.mqtt.client as mqtt
from flask import Blueprint, render_template, request, redirect, url_for, abort
from werkzeug.utils import secure_filename
from store import db, seen, record_seen
from utils import normalise_mac, file_md5

logger = logging.getLogger(__name__)

ui = Blueprint("ui", __name__, url_prefix="/ui")

BIN_DIR = "bin"
MAC_RE = re.compile(r"^[0-9A-F]{2}(-[0-9A-F]{2}){5}$")
# GET / adds these to the response; stored copies would override them
RESERVED_KEYS = ("mac", "configured")
# Configs this size parse fine on an ESP-01 today (~2.3 KB); much bigger
# ones risk running the device out of heap while it parses them
SIZE_WARN_BYTES = 4096
# How long the device page waits for a boot after sending a restart
RESTART_WAIT_SECS = 120


def config_text(config):
  return json.dumps(config, indent=2, sort_keys=True)


def config_hash(config):
  return hashlib.md5(json.dumps(config, sort_keys=True).encode()).hexdigest()


def config_size(config):
  return len(json.dumps(config, separators=(",", ":")).encode())


def images():
  """Firmware images in bin/, newest first."""
  out = []
  for name in os.listdir(BIN_DIR):
    path = os.path.join(BIN_DIR, name)
    if os.path.isfile(path):
      out.append({"name": name, "size": os.path.getsize(path), "modtime": os.path.getmtime(path)})
  return sorted(out, key=lambda i: i["modtime"], reverse=True)


def image_exists(name):
  return bool(name) and secure_filename(name) == name and os.path.isfile(os.path.join(BIN_DIR, name))


def users_of(image):
  return sorted(mac for mac, config in db.items() if config.get("code") == image)


def device_or_404(mac):
  if mac not in db:
    abort(404)
  return db[mac]


def back(endpoint, ok=None, err=None, **kwargs):
  return redirect(url_for(endpoint, ok=ok, err=err, **kwargs))


@ui.app_template_filter("ago")
def ago(ts):
  if not ts:
    return "never"
  secs = int(time.time() - ts)
  for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
    if secs >= size:
      return f"{secs // size}{unit} ago"
  return "just now"


@ui.app_template_filter("utc")
def utc(ts):
  return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(ts)) if ts else ""


class RestartError(Exception):
  pass


def restart_target(config):
  """
  Where to send this device's restart: (broker, topic), or (None, reason).
  Uses the broker from the device's own config, i.e. the one it is
  connected to now.
  """
  prefix = config.get("topicprefix")
  broker = config.get("broker")
  if not prefix:
    return None, "its config has no topicprefix"
  if not isinstance(broker, dict) or not broker.get("host"):
    return None, "its config has no broker.host"
  return broker, f"{prefix}/reset"


def send_restart(config):
  """
  Publish the firmware's restart convention: any message on <prefix>/reset.
  Never retained (a retained reset would restart the device every time it
  reconnects) and from a throwaway client ID (reusing a device's ID would
  disconnect that device).
  """
  broker, topic = restart_target(config)
  if broker is None:
    raise RestartError(f"can't restart: {topic}")
  try:
    port = int(broker.get("port") or 1883)
  except ValueError:
    raise RestartError(f"broker.port {broker.get('port')!r} is not a number")
  client = mqtt.Client(client_id=f"iothub-ui-{secrets.token_hex(4)}", clean_session=True)
  if broker.get("username"):
    client.username_pw_set(broker["username"], broker.get("password"))
  try:
    client.connect(broker["host"], port, keepalive=10)
    client.loop_start()
    info = client.publish(topic, "reset", qos=1, retain=False)
    info.wait_for_publish(timeout=5)
    if not info.is_published():
      raise RestartError(f"broker {broker['host']}:{port} did not acknowledge the restart")
  except RestartError:
    raise
  except Exception as e:
    raise RestartError(f"couldn't reach broker {broker['host']}:{port}: {e}")
  finally:
    client.disconnect()
    client.loop_stop()
  logger.info(f"UI: sent restart to {topic} via {broker['host']}:{port}")
  return topic


def restart_and_note(mac, config):
  """Send the restart and remember when, so the page can wait for the boot."""
  topic = send_restart(config)
  record_seen(mac, "restart", request.remote_addr)
  return topic


def restart_state(entry):
  """What the device page says about the latest restart request, if anything."""
  sent = entry.get("restart")
  if not sent:
    return None
  boot = last_boot(entry)
  now = time.time()
  if boot and boot["at"] >= sent["at"]:
    took = int(boot["at"] - sent["at"])
    # only worth showing for a while after it happened
    return {"state": "booted", "took": took} if now - boot["at"] < 600 else None
  waited = int(now - sent["at"])
  if waited < RESTART_WAIT_SECS:
    return {"state": "waiting", "waited": waited}
  return {"state": "late", "waited": waited} if waited < 3600 else None


def last_boot(entry):
  """Devices only call the hub at boot: the latest of their two calls."""
  calls = [entry[k] for k in ("config", "update") if k in entry]
  return max(calls, key=lambda c: c["at"]) if calls else None


@ui.route("/")
def devices():
  rows = []
  for mac, config in sorted(db.items()):
    code = config.get("code")
    rows.append({
      "mac": mac,
      "topicprefix": config.get("topicprefix"),
      "code": code,
      "image_ok": image_exists(code) if code else None,
      "last_boot": last_boot(seen.get(mac, {})),
    })
  return render_template("devices.html", rows=rows)


def render_device(mac, config, text=None, err=None, status=200):
  size = config_size(config)
  target, why_not = restart_target(config)
  return render_template(
    "device.html", mac=mac, config=config, seen=seen.get(mac, {}),
    text=text if text is not None else config_text(config),
    orig=config_hash(config), size=size, size_warn=size > SIZE_WARN_BYTES,
    images=images(), image_ok=image_exists(config.get("code")), err=err,
    restart_blocked=None if target else why_not,
    restart=restart_state(seen.get(mac, {})), restart_wait=RESTART_WAIT_SECS,
  ), status


@ui.route("/device/<string:mac>")
def device(mac):
  canonical = normalise_mac(mac)
  if canonical != mac:
    return redirect(url_for("ui.device", mac=canonical))
  return render_device(mac, device_or_404(mac))


@ui.route("/device/<string:mac>/save", methods=["POST"])
def save_device(mac):
  current = device_or_404(mac)
  text = request.form.get("config", "")
  try:
    new = json.loads(text)
  except ValueError as e:
    return render_device(mac, current, text, f"Not valid JSON: {e}", 400)
  if not isinstance(new, dict):
    return render_device(mac, current, text, "The config must be a JSON object ({...}).", 400)
  reserved = [k for k in RESERVED_KEYS if k in new]
  if reserved:
    return render_device(mac, current, text,
      f"Remove {', '.join(reserved)}: the hub adds these to GET / itself.", 400)
  if "code" in new and not image_exists(new["code"]):
    return render_device(mac, current, text, f"Image {new['code']!r} is not uploaded.", 400)
  if request.form.get("orig") != config_hash(current):
    return render_device(mac, current, text,
      "This config changed since you opened it (another edit or a deploy). "
      "Your text is below; the current config is shown under Current config.", 409)
  db[mac] = new
  db.commit()
  logger.info(f"UI: replaced config for {mac}")
  if request.form.get("restart"):
    # the device is still on its old config (broker, prefix) until it reboots
    try:
      restart_and_note(mac, current)
    except RestartError as e:
      return back("ui.device", mac=mac, err=f"Config saved, but the restart failed: {e}")
    return back("ui.device", mac=mac, ok="Config saved and restart sent.")
  return back("ui.device", mac=mac, ok="Config saved. The device reads it at its next boot.")


@ui.route("/device/<string:mac>/assign", methods=["POST"])
def assign_image(mac):
  config = device_or_404(mac)
  image = request.form.get("code", "")
  if not image_exists(image):
    return back("ui.device", mac=mac, err=f"Image {image!r} is not uploaded.")
  if request.form.get("orig") != config_hash(config):
    return back("ui.device", mac=mac, err="This config changed since you opened it; nothing was assigned.")
  db[mac] = {**config, "code": image}
  db.commit()
  logger.info(f"UI: assigned {image} to {mac}")
  if request.form.get("restart"):
    try:
      restart_and_note(mac, config)
    except RestartError as e:
      return back("ui.device", mac=mac, err=f"Assigned {image}, but the restart failed: {e}")
    return back("ui.device", mac=mac, ok=f"Assigned {image} and sent a restart; it installs the image as it boots.")
  return back("ui.device", mac=mac, ok=f"Assigned {image}. The device installs it at its next boot.")


@ui.route("/device/<string:mac>/restart", methods=["POST"])
def restart_device(mac):
  config = device_or_404(mac)
  try:
    topic = restart_and_note(mac, config)
  except RestartError as e:
    return back("ui.device", mac=mac, err=str(e))
  return back("ui.device", mac=mac, ok=f"Restart sent on {topic}.")


@ui.route("/device/<string:mac>/boot.json")
def boot_status(mac):
  """Polled by the device page while it waits for a restarted device."""
  device_or_404(mac)
  entry = seen.get(mac, {})
  return {"restart": restart_state(entry), "wait": RESTART_WAIT_SECS}


@ui.route("/device/<string:mac>/delete", methods=["POST"])
def delete_device(mac):
  device_or_404(mac)
  if request.form.get("confirm", "").strip().upper() != mac:
    return back("ui.device", mac=mac, err="Type the MAC address to confirm deleting.")
  del db[mac]
  db.commit()
  try:
    if mac in seen:
      del seen[mac]
      seen.commit()
  except Exception:
    logger.exception(f"Could not clear seen entry for {mac}")
  logger.info(f"UI: deleted config for {mac}")
  return back("ui.devices", ok=f"Deleted {mac}.")


@ui.route("/new", methods=["GET", "POST"])
def new_device():
  if request.method == "GET":
    return render_template("new.html", mac="", text="{\n}", images=images(), err=None)
  mac = normalise_mac(request.form.get("mac", ""))
  text = request.form.get("config", "")

  def fail(msg):
    return render_template("new.html", mac=mac, text=text, images=images(), err=msg), 400

  if not MAC_RE.match(mac):
    return fail("MAC should look like EC-FA-BC-12-34-56 (colons are fine too).")
  if mac in db:
    return fail(f"{mac} already exists.")
  try:
    config = json.loads(text or "{}")
  except ValueError as e:
    return fail(f"Not valid JSON: {e}")
  if not isinstance(config, dict):
    return fail("The config must be a JSON object ({...}).")
  reserved = [k for k in RESERVED_KEYS if k in config]
  if reserved:
    return fail(f"Remove {', '.join(reserved)}: the hub adds these to GET / itself.")
  if "code" in config and not image_exists(config["code"]):
    return fail(f"Image {config['code']!r} is not uploaded.")
  db[mac] = config
  db.commit()
  logger.info(f"UI: created config for {mac}")
  return back("ui.device", mac=mac, ok=f"Created {mac}.")


@ui.route("/firmware")
def firmware():
  rows = [{**i, "md5": file_md5(os.path.join(BIN_DIR, i["name"])), "users": users_of(i["name"])}
          for i in images()]
  return render_template("firmware.html", rows=rows)


@ui.route("/firmware/upload", methods=["POST"])
def upload_image():
  file = request.files.get("file")
  if not file or not file.filename:
    return back("ui.firmware", err="Choose a file to upload.")
  name = secure_filename(request.form.get("name", "").strip() or file.filename)
  if not name.lower().endswith(".bin"):
    return back("ui.firmware", err="Only .bin images can be uploaded.")
  path = os.path.join(BIN_DIR, name)
  if os.path.exists(path):
    return back("ui.firmware", err=f"{name} already exists; give this build a new name (e.g. with its version).")
  file.save(path)
  logger.info(f"UI: uploaded {name}")
  return back("ui.firmware", ok=f"Uploaded {name}.")


@ui.route("/firmware/<string:name>/delete", methods=["POST"])
def delete_image(name):
  if not image_exists(name):
    abort(404)
  users = users_of(name)
  if users:
    return back("ui.firmware", err=f"{name} is assigned to {', '.join(users)}; assign them another image first.")
  os.remove(os.path.join(BIN_DIR, name))
  logger.info(f"UI: deleted image {name}")
  return back("ui.firmware", ok=f"Deleted {name}.")
