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

Fields are named `<component>.<capability>.<attribute>`. Bookkeeping
capabilities that aren't readings (currently `firmwareUpdate`) are left out. The event timestamp is the
poll time; each attribute's own SmartThings `timestamp` can be kept as a
`….timestamp` field so you can tell stale readings from fresh ones.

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
between that you can inspect or edit. Files go to `snapshots/` by default. That
folder is git-ignored because the files contain your device names and IDs.

**1. Read from SmartThings and save to a file.** Only reads from SmartThings;
it changes nothing there.

```sh
export SMARTTHINGS_TOKEN=…
uv run python -m sthoney.devtools fetch
```

Writes `snapshots/snapshot.json`: the fetch time, location and room names, and
each device's record with its raw status. If a device's status call fails, the
error is saved in that device's entry instead.

**2. See what would be sent to Honeycomb.**

```sh
uv run python -m sthoney.devtools transform
```

Writes `snapshots/events.json` (one event per device) and prints a table of
every field, how many devices have it, and an example value:

```
field                                        devices  example
main.battery.battery                               1  87
main.contactSensor.contact                         1  "closed"
main.temperatureMeasurement.temperature.unit       1  "C"
```

**3. View the Honeycomb calls without sending them.**

```sh
uv run python -m sthoney.devtools send --dry-run
```

Runs the real sender, including batch splitting, but intercepts the HTTP calls.
For each request it prints the URL, the headers with the API key masked, and
the JSON body. No Honeycomb key is needed. Add `-o snapshots/requests.json` to
also save the requests to a file.

Without `--dry-run`, `send` posts the events to Honeycomb for real, using
`HONEYCOMB_API_KEY` and `HONEYCOMB_DATASET`.

Each command takes `-i` / `-o` to use other files, for example
`transform -i old-snapshot.json -o old-events.json`.

## License

MIT. See [LICENSE](LICENSE).
