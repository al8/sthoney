# sthoney

SmartThings to Honeycomb. A small Python service that reads device state from
SmartThings and sends it to [Honeycomb](https://www.honeycomb.io/) as events, so
you can query, graph and alert on your home's sensors (temperature, power, contact,
motion, battery and so on).

> **Status:** early. The poller runs locally; Docker packaging for deployment
> isn't done yet.

## Architecture

```
┌──────────────────┐      poll (HTTPS)      ┌──────────────┐     batch POST     ┌────────────┐
│ SmartThings API  │ ◀───────────────────── │   sthoney    │ ─────────────────▶ │ Honeycomb  │
│ api.smartthings  │ ─────────────────────▶ │  (Python)    │                    │  dataset   │
│      .com/v1     │   device status JSON   └──────────────┘                    └────────────┘
└──────────────────┘
```

sthoney runs as one long-lived process (or a cron job). Each cycle has three steps:

1. **Read from SmartThings.** List devices (`GET /v1/devices`), then fetch each
   device's current state (`GET /v1/devices/{deviceId}/status`). The device list is
   cached and refreshed less often than the status calls.
2. **Transform.** Flatten each device's nested `component → capability → attribute`
   status into one wide event (see [Event shape](#event-shape)).
3. **Send to Honeycomb.** Post the events in batches to the Honeycomb Events API
   (`POST https://api.honeycomb.io/1/batch/{dataset}`) using the
   `X-Honeycomb-Team` API key header.

### Why polling

SmartThings can also push events to a webhook SmartApp. Polling is the starting
point because it needs no public endpoint, no SmartApp registration and no state
beyond credentials. The cost is resolution: changes between polls are missed, which
matters for fast events like motion or button presses. A webhook or subscription
receiver could be added later as a second input that feeds the same transform and
send steps.

### Event shape

One Honeycomb event per device per poll, with flattened fields:

| Field                                      | Example                    |
| ------------------------------------------ | -------------------------- |
| `device.id`                                | `a1b2c3…`                  |
| `device.label`                             | `Living Room Sensor`       |
| `device.category`                          | `MotionSensor`             |
| `device.room` / `device.location`          | `Living Room` / `Home`     |
| `main.temperatureMeasurement.temperature`  | `21.5`                     |
| `main.temperatureMeasurement.temperature.unit` | `C`                    |
| `main.battery.battery`                     | `87`                       |
| `main.contactSensor.contact`               | `closed`                   |

Fields are named `<component>.<capability>.<attribute>`. The event timestamp is
the poll time; each attribute's own SmartThings `timestamp` is kept as a
`….timestamp` field so you can tell stale readings from fresh ones.

What gets sent is set in [transform_config.yml](transform_config.yml):

```yaml
allow:                 # attributes to send, as capability.attribute
  - powerMeter.power
  - temperatureMeasurement.temperature
  - firmwareUpdate.*   # capability.* allows a whole capability
skip_categories:       # device categories to skip entirely
  - Hub
max_age_days: 5        # per-device staleness cutoff
```

- **`allow`**: only these attributes are sent, with their `.unit` and
  `.timestamp` fields. Each entry applies to every component. The defaults keep
  readings such as power, temperature, switches and sensors, and leave out
  bookkeeping such as `firmwareUpdate`, `ocf` metadata and fixed settings.
- **`skip_categories`**: every device in these categories is dropped, and
  skipped devices aren't polled at all.
- **`max_age_days`**: stops dead devices from reporting their last values
  forever. If none of a device's allowed readings has a SmartThings timestamp
  within this many days of the poll, all of them are held back. A device with
  at least one fresh reading sends all its allowed readings, even old ones,
  because many attributes (motion, contact, smoke) only update when they change.
  Readings with no timestamp are always held back. Leave it out to turn the
  check off.

A device left with no readings at all isn't sent. Leftover attributes are
gathered under a `_FILTERED` field, which the sender always removes, so they
show up in the devtools output but never reach Honeycomb.

Wide events suit Honeycomb: you can `GROUP BY device.label` and graph any
attribute without defining metrics up front.

## Configuration

Set through environment variables:

| Variable                  | Purpose                                        | Default    |
| ------------------------- | ---------------------------------------------- | ---------- |
| `SMARTTHINGS_TOKEN`       | SmartThings access token                       | (required) |
| `HONEYCOMB_API_KEY`       | Honeycomb ingest key                           | (required) |
| `HONEYCOMB_DATASET`       | Target dataset                                 | `smartthings` |
| `POLL_INTERVAL_SECONDS`   | Time between polls                             | `60`       |
| `DEVICE_REFRESH_SECONDS`  | How often to re-read the device and room lists | `900`      |
| `TRANSFORM_CONFIG`        | Path to the transform config (what to send)    | `transform_config.yml` |

**SmartThings auth:** a personal access token from
<https://account.smartthings.com/tokens> is the quickest way to start. Newer
personal access tokens expire after 24 hours, though, so a long-running deployment
will need an OAuth app (created with the SmartThings CLI) that refreshes its token.

## Error handling

- SmartThings rate limits (HTTP 429): back off and skip the rest of that cycle
  rather than piling up requests.
- A failed device status call drops that device for that cycle; the others still
  get sent.
- A failed Honeycomb send is retried a few times with backoff, then dropped and
  logged. sthoney doesn't buffer to disk.

## Development

Requires [uv](https://docs.astral.sh/uv/) (`brew install uv` on macOS). uv
installs Python 3.12 and the dependencies into a local `.venv`:

```sh
uv sync                    # install
uv run pytest              # run the tests
uv run ruff check .        # lint
uv run ruff format .       # format
```

Run the poller locally:

```sh
export SMARTTHINGS_TOKEN=…  HONEYCOMB_API_KEY=…
uv run python -m sthoney --once -v   # one cycle, debug logging, then exit
uv run python -m sthoney             # keep polling until Ctrl-C
```

`--once` exits with status 1 if nothing got through (bad token, no device list,
rate limited, or every device failed), so it also works from cron.

### Testing each stage separately

`sthoney.devtools` runs the three stages one at a time, with a JSON file in
between that you can inspect or edit. Each file is named after the stage that
wrote it, and they go to `snapshots/` by default. That folder is git-ignored
because the files contain your device names and IDs.

**1. Read from SmartThings and save to a file.** Only reads from SmartThings;
it changes nothing there.

```sh
export SMARTTHINGS_TOKEN=…
uv run python -m sthoney.devtools fetch
```

Writes `snapshots/fetch.json`: the fetch time, location and room names, and
each device's record with its raw status. If a device's status call fails, the
error is saved in that device's entry instead.

**2. See what would be sent to Honeycomb.**

```sh
uv run python -m sthoney.devtools transform
```

Reads `snapshots/fetch.json`, applies `transform_config.yml` (or
`--config <file>`), and writes two files:

- `snapshots/transform.json`: one event per device, exactly as the sender gets
  it. Attributes the transform config leaves out are kept under `_FILTERED` so you can
  see them.
- `snapshots/transform.md`: Markdown tables for reading, best viewed in a
  Markdown preview (Cmd+Shift+V in VS Code).
  - *Devices*: one section per device category, starting with last update, age
    since that update, label, room and type, then the readings.
  - *Fields*: every field, whether it's sent, how many devices have it, and an
    example value. Use it to decide what to add to `allow`.

**3. View the Honeycomb calls without sending them.**

```sh
uv run python -m sthoney.devtools send --dry-run
```

Reads `snapshots/transform.json` and runs the real sender, including batch
splitting and removing `_FILTERED`, but intercepts the HTTP calls. Prints each
request's URL and headers (API key masked) and writes the full requests, bodies
included, to `snapshots/send.json`. No Honeycomb key is needed.

Without `--dry-run`, `send` posts the events to Honeycomb for real, using
`HONEYCOMB_API_KEY` and `HONEYCOMB_DATASET`.

Each command takes `-i` / `-o` to use other files, for example
`transform -i old-fetch.json -o old-transform.json --table old-transform.md`.

## License

MIT. See [LICENSE](LICENSE).
