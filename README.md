# iot-hub

A small API that manages a fleet of ESP8266 IoT devices. It does two jobs:

1. **Configuration** – stores a JSON config document per device (keyed by MAC
   address). Devices fetch it at boot to learn their MQTT broker, topic prefix
   and any application settings.
2. **Firmware (OTA)** – stores firmware images and serves each device the image
   assigned to it, using the ESP8266 core's standard `ESPhttpUpdate` protocol.
   A device only downloads when the assigned image's MD5 differs from what it
   is running.

Day-to-day control of devices happens over MQTT; the hub is only involved at
boot (and when you change a config or roll out firmware).

## Device firmware

| Repo | Use it for |
|---|---|
| [iot-base](https://github.com/richardjkendall/iot-base) | **Recommended starting point.** Bootstrap firmware for a blank ESP-01: brings up a Wi-Fi setup portal, saves the Wi-Fi + hub settings to `/config.json` on flash, then pulls the device's real application firmware from this hub. No credentials in the code. |
| [iot-base-esp8266](https://github.com/richardjkendall/iot-base-esp8266) | The original base sketch: Wi-Fi and hub address are compiled in (blank in the repo – fill them in locally, never commit them). Fetches its config from the hub, connects to MQTT, drives a relay. Still used by older devices. |

Application firmware builds on the same pattern: read the Wi-Fi/hub settings
from `/config.json`, check `/update` at boot, fetch config from `/`, then talk
MQTT. For a complete worked example – firmware, an MQTT web controller,
`make release`/`make deploy` OTA tooling with rollback, and a PCB – see
[iot-fairy-lights](https://github.com/richardjkendall/iot-fairy-lights).

## Device lifecycle

```
 1. Flash iot-base over serial (make factory)          blank ESP-01
 2. Join its "ESP-SETUP-xxxxxx" AP, enter Wi-Fi + hub  -> /config.json saved, reboot
 3. Register the device on the hub:                    POST /dev/<MAC>  {config + "code"}
    and upload its application image:                 POST /upload
 4. Device boots, GET /update -> image differs ->      downloads, flashes, reboots
 5. Application firmware boots:
      GET /update   (304: already up to date)
      GET /         (x-client-mac) -> its config
      connects to MQTT, publishes <prefix>/status
```

To roll out new firmware later: upload the new image under a **new filename**,
point the device's `code` at it, then restart the device (it only checks for
updates at boot – publish a *non-retained* message to `<prefix>/reset`, or
power-cycle it).

## API

MAC addresses are stored upper case with dashes, e.g. `EC-FA-BC-12-34-56`.
Every endpoint normalises the MAC it is given (case, `:` → `-`, surrounding
whitespace) to that form, so `ec:fa:bc:12:34:56` finds the same config.
`GET /` echoes the normalised form in `mac`.

### `GET /`  – a device's config

Header `x-client-mac: <MAC>`. Returns the stored config merged with
`{"mac": ..., "configured": "yes"}`, or `{"mac": ..., "configured": "no"}` for an
unknown device. Without the header: `{"error": "no mac address in header"}`
(HTTP 200).

### `POST /dev/<MAC>`  – create / update a device's config

JSON body. For a new device it becomes the config; for an existing one it is
**merged at the top level** – each key you send replaces that whole key, so to
change one field inside an object (e.g. `led.count`) send the complete object.
Returns the resulting config.

```sh
curl -X POST -H 'Content-Type: application/json' \
  -d '{"code": "my-app-1.2.3.bin"}' http://<hub>/dev/EC-FA-BC-12-34-56
```

### `PUT /dev/<MAC>`  – replace a device's config

JSON object body; it becomes the whole config (unlike `POST`, keys you leave
out are removed). Anything other than a JSON object → `400`. Returns the
resulting config.

### `GET /all`  – every device's config

`{"<MAC>": {config}, ...}`. Note this includes any MQTT credentials stored in
configs.

### `POST /upload`  – upload a firmware image

Multipart form, field `file`, `.bin` files only. **Refuses to overwrite** an
existing filename (`Failed, file exists.`), so give every build a new name
(e.g. include the version). `GET /upload` serves a simple upload form.

```sh
curl -F "file=@build/my-app.ino.bin;filename=my-app-1.2.3.bin" http://<hub>/upload
```

### `GET /bin`  – list firmware images

`{"<file>": {"name": ..., "hash": "<md5>", "modtime": <epoch>}, ...}`

### `GET /update`  – OTA check (called by devices)

Implements the ESP8266 `ESPhttpUpdate` protocol. Requires the headers the core
sends: `x-ESP8266-STA-MAC`, `x-ESP8266-AP-MAC`, `x-ESP8266-free-space`,
`x-ESP8266-sketch-size`, `x-ESP8266-sketch-md5`, `x-ESP8266-chip-size`,
`x-ESP8266-sdk-version` (any missing → `403`).

| Situation | Response |
|---|---|
| Device unknown, or no `code` in its config | `304` |
| `code` names an image that isn't uploaded | `304` (error logged) |
| Image MD5 == `x-ESP8266-sketch-md5` | `304` |
| Otherwise | `200`, the image, header `x-MD5` |

## Web UI

Browse to `/ui/` for:

- **Devices** – every config with its topic prefix, assigned image (flagged if
  the file isn't uploaded) and when the device last booted (devices only call
  the hub at boot; the device page shows the config fetch and update check
  separately).
- **A device** – restart it, assign an image, edit the config as JSON (saving replaces the
  whole config; invalid JSON, `mac`/`configured` keys and unknown images are
  refused, and so is saving over a config that changed since the page was
  opened), or delete it.
- **Firmware** – upload (never overwrites), see which devices use each image,
  delete images no device uses.

Changes take effect when a device next boots. **Restart** (alone, or as
“Save and restart” / “Assign and restart”) publishes the firmware's reset
convention – a non-retained message on `<topicprefix>/reset` – to the broker
in the device's own config (`broker.host`/`port`/`username`/`password`; for a
save, the config from *before* the save, since that is what the device is
running), from a throwaway client ID so no device is disconnected. The page
then waits up to two minutes for the device to boot, i.e. to call the hub. “Last fetched” times are only
recorded from devices (ESP8266 user agents and `/update`), in a separate
`seen` table in `data/kv.db`, so configs and `/all` are unchanged by it. The UI
has no authentication – see Security.

## Device config conventions

The hub stores whatever JSON you give it; the firmware in this ecosystem reads:

```json
{
  "code": "my-app-1.2.3.bin",
  "broker": {
    "host": "<mqtt broker>",
    "port": "1883",
    "clientname": "unique-client-id",
    "username": "optional",
    "password": "optional"
  },
  "topicprefix": "area/device-name"
}
```

plus any application-specific keys (the fairy-lights firmware adds `led`,
`patterns`, `defaultPattern`, `powerState`). `broker.port` is a string.
`clientname` must be unique per device – MQTT brokers disconnect a client when
another connects with the same ID.

MQTT conventions used by the firmware:

| Topic | Direction | Notes |
|---|---|---|
| `<prefix>/status` | device → | Retained JSON: `code` (running image MD5), `fh` (free heap), `uptime` (ms); newer firmware adds `version` and `mac` |
| `<prefix>/reset` | → device | Any message restarts the device. **Never publish it retained** – the device would restart every time it reconnects |

## Running

```sh
pip install -r requirements.txt
mkdir -p data bin          # config store and firmware images
python app.py              # dev server on :5001
```

Production runs in Docker under gunicorn on port 8000:

```sh
docker build -t iothub .
docker run -p 8000:8000 -v iothub-data:/data -v iothub-bin:/bin iothub
```

State lives in two directories relative to the working directory (`/` in the
container):

- `data/kv.db` – device configs (`sqlitedict`)
- `bin/` – firmware images

Both must be persistent volumes. Note that in the container these are `/data`
and `/bin`, so the firmware volume is mounted over the image's `/bin`; the app
only needs Python (in `/usr/local/bin`), but shell tools inside the container
won't be available.

## Security

There is no authentication: anyone who can reach the hub can read every
device's config (including MQTT credentials), change configs and upload
firmware that devices will install. Run it only on a trusted network, and
don't expose it to the internet.

The web UI makes the same changes point-and-click, and has no CSRF
protection: a malicious web page opened in a browser that can reach the hub
could submit its forms. Put it behind an authenticating proxy before giving it
a hostname or ingress.

## License

MIT – see [LICENSE](LICENSE).
