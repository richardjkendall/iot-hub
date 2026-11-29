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
import time
from flask import Blueprint, render_template, request, redirect, url_for, abort
from werkzeug.utils import secure_filename
from store import db, seen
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
  return render_template(
    "device.html", mac=mac, config=config, seen=seen.get(mac, {}),
    text=text if text is not None else config_text(config),
    orig=config_hash(config), size=size, size_warn=size > SIZE_WARN_BYTES,
    images=images(), image_ok=image_exists(config.get("code")), err=err,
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
  return back("ui.device", mac=mac, ok=f"Assigned {image}. The device installs it at its next boot.")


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
