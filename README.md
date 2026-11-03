# sthoney

SmartThings to Honeycomb. A small Python service that reads device state from
SmartThings and sends it to [Honeycomb](https://www.honeycomb.io/) as events, so
you can query, graph and alert on your home's sensors (temperature, power, contact,
motion, battery and so on).

> **Status:** early. This README describes the intended architecture; the code
> doesn't exist yet.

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
| `device.room` / `device.location`          | `Living Room` / `Home`     |
| `main.temperatureMeasurement.temperature`  | `21.5`                     |
| `main.temperatureMeasurement.temperature.unit` | `C`                    |
| `main.battery.battery`                     | `87`                       |
| `main.contactSensor.contact`               | `closed`                   |

Fields are named `<component>.<capability>.<attribute>`. The event timestamp is the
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

## License

MIT. See [LICENSE](LICENSE).
