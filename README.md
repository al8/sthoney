# sthoney

> [!IMPORTANT]
> **sthoney needs a paid SmartThings Developer Plan.** SmartThings ended free API
> access in late 2026
> ([announcement](https://community.smartthings.com/t/changes-to-the-smartthings-integration-for-home-assistant-what-s-happening-and-what-you-need-to-do/311942),
> [plan details](https://blog.smartthings.com/smartthings-updates/smartthings-api-additional-details-for-developers-and-business-partners/)).
>
> - **Cost:** [$4.99 a month](https://developer.smartthings.com/smartthingsapi) in
>   the US as of December 2026, and only available in some countries.
> - **Limit:** 100,000 API calls a month per account. sthoney's default settings are
>   designed to stay under it; see [API call budget](#api-call-budget).
> - **Without a plan:** since December 15, 2026, SmartThings may limit, pause or
>   discontinue API access.
> - **Usage:** track your calls in the
>   [Developer Center](https://developer.smartthings.com/console/dashboard).

SmartThings to Honeycomb. A small Python service that reads device state from
SmartThings and sends it to [Honeycomb](https://www.honeycomb.io/) as events, so
you can query, graph and alert on your home's sensors (temperature, power, contact,
motion, battery and so on).

![Honeycomb board with a line chart of average temperature over time, one line per sensor](docs/honeycomb-board.png)

*SmartThings temperature readings on a Honeycomb board.*

> **Status:** early. The poller runs locally and in Docker; see
> [Deploying on Windows](#deploying-on-windows-docker).

## Architecture

```
┌──────────────────┐      poll (HTTPS)      ┌──────────────┐     batch POST     ┌────────────┐
│ SmartThings API  │ ◀───────────────────── │   sthoney    │ ─────────────────▶ │ Honeycomb  │
│ api.smartthings  │ ─────────────────────▶ │  (Python)    │                    │  dataset   │
│      .com/v1     │   device status JSON   └──────────────┘                    └────────────┘
└──────────────────┘
```

sthoney runs as one long-lived process (or a cron job). Each cycle has three steps:

1. **Read from SmartThings.** Fetch every device with its current state in one
   request (`GET /v1/devices?includeStatus=true`; more only if SmartThings splits
   the list into pages). Location and room names are cached and refreshed less
   often.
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

### API call budget

SmartThings' Developer Plan allows 100,000 API calls a month per account, shared
with anything else that uses the account's API access. With the default settings,
one location and a device list that fits on one page, sthoney makes about 46,000
requests in a 31-day month: one per minute, plus two per hour for location and
room names. SmartThings doesn't say how it counts a bulk request, so check your
usage in the [Developer Center](https://developer.smartthings.com/console/dashboard).
If the list takes two pages, set `POLL_INTERVAL_SECONDS=120`.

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
- **`skip_categories`**: every device in these categories is dropped before
  sending.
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
| `SMARTTHINGS_TOKEN`       | SmartThings personal access token              | one of this or OAuth |
| `SMARTTHINGS_TOKEN_FILE`  | OAuth token file written by `oauth-login`      | one of this or a token |
| `SMARTTHINGS_CLIENT_ID`   | OAuth client ID (with `SMARTTHINGS_TOKEN_FILE`) | |
| `SMARTTHINGS_CLIENT_SECRET` | OAuth client secret (with `SMARTTHINGS_TOKEN_FILE`) | |
| `HONEYCOMB_API_KEY`       | Honeycomb ingest key                           | (required) |
| `HONEYCOMB_DATASET`       | Target dataset                                 | `smartthings` |
| `POLL_INTERVAL_SECONDS`   | Time between polls                             | `60`       |
| `DEVICE_REFRESH_SECONDS`  | How often to re-read location and room names   | `3600`     |
| `TRANSFORM_CONFIG`        | Path to the transform config (what to send)    | `transform_config.yml` |

## SmartThings authentication

sthoney can authenticate in two ways. Use a personal access token for
development and OAuth for a long-running deployment.

Set **either** `SMARTTHINGS_TOKEN` (personal access token) **or**
`SMARTTHINGS_TOKEN_FILE` with `SMARTTHINGS_CLIENT_ID` and
`SMARTTHINGS_CLIENT_SECRET` (OAuth). Setting both is an error.

### Personal access token (development)

Create a token at <https://account.smartthings.com/tokens> with read access to
devices and locations, and set it as `SMARTTHINGS_TOKEN`.

Personal access tokens created since 30 December 2024 are only valid for
**24 hours**
([SmartThings docs](https://developer.smartthings.com/docs/getting-started/authorization-and-permissions)).
That's fine for a development session but not for a service that runs
unattended: sthoney logs `auth_failed` once the token expires. (Tokens created
before that date may last up to 50 years.)

### OAuth (for deployments)

SmartThings' newer documentation describes a paid "API Access App" for
OAuth, but registration for it is
[not yet available](https://developer.smartthings.com/docs/service-integrations/get-started).
The route that works for an individual account is an **OAuth-In app**
created with the [SmartThings CLI](https://github.com/SmartThingsCommunity/smartthings-cli).
SmartThings staff confirmed this in June 2026 as the way to avoid creating
tokens by hand
([community thread](https://community.smartthings.com/t/403-forbidden-when-using-oauth-authorize-endpoint-for-api-only-smartapp/309689)).

**How the tokens behave:**

- The access token lasts 24 hours.
- The refresh token is **single-use**: each refresh returns a new access
  token *and* a new refresh token, and the old refresh token stops working
  ([token management](https://developer.smartthings.com/docs/service-integrations/token-management)).
  sthoney therefore has to save both new tokens after every refresh.
- An unused refresh token expires after about 29–30 days. Refreshing daily
  keeps it alive.
- Each machine needs its own authorization. If two machines shared one
  refresh token, every refresh on one would break the other. Use a personal
  access token for development and OAuth only on the deployed machine.

**Create the OAuth-In app (one time):**

1. Install the SmartThings CLI. See its
   [README](https://github.com/SmartThingsCommunity/smartthings-cli) for the
   install options.
2. Run `smartthings apps:create` and answer the prompts:
   - App type: **OAuth-In App** (it's created as `API_ONLY`).
   - Display name and description: anything, e.g. `sthoney`.
   - Target URL: leave blank.
   - Scopes: `r:devices:*` and `r:locations:*`. sthoney only reads.
   - Redirect URI: an **HTTPS** address, for example
     `https://httpbin.org/get` (see the note below). Don't use
     `http://localhost`: a 2026 report of `403 Forbidden` involved a localhost
     redirect.
3. Copy the **OAuth Client Id** and **OAuth Client Secret** it prints into a
   password manager. The CLI only shows them once. Don't commit them or paste
   them into chats or logs.

**Check that authorization works:**

Open this link in a browser while signed in to SmartThings, with your client
ID and redirect URI filled in:

```
https://api.smartthings.com/oauth/authorize?client_id=<CLIENT_ID>&response_type=code&redirect_uri=https://httpbin.org/get&scope=r:devices:*%20r:locations:*
```

Approve access for your location. You should end up at the redirect URI with
`?code=…` in the address. That confirms the app works. You don't need to do
anything with this code: it's single-use and expires quickly, and the
`oauth-login` setup command will run this step again when OAuth support is
added. If you get `403 Forbidden` instead, check that the redirect URI exactly
matches the one you registered and that it's HTTPS.

**Get tokens (one time per machine):** run this in your own terminal, not
through a tool that records output:

```sh
uv run --env-file .env python -m sthoney.devtools oauth-login
```

It asks for the client ID, the client secret (hidden as you type) and the
redirect URI (default `https://httpbin.org/get`), unless they're already set as
`SMARTTHINGS_CLIENT_ID`, `SMARTTHINGS_CLIENT_SECRET` and
`SMARTTHINGS_REDIRECT_URI`. It then:

1. opens the authorize link (add `--no-browser` to just print it)
2. asks you to paste the full URL you were redirected to, and checks the
   `state` value in it matches
3. exchanges the code for tokens and saves them to `.smartthings_oauth.json`
   (mode 600, git-ignored); `--token-file` changes the path
4. checks the new token can read your locations, rooms and devices
5. updates `.env`: sets `SMARTTHINGS_CLIENT_ID`, `SMARTTHINGS_CLIENT_SECRET`,
   `SMARTTHINGS_REDIRECT_URI` and `SMARTTHINGS_TOKEN_FILE`, and comments out
   `SMARTTHINGS_TOKEN`. Pass `--env-file ''` to leave `.env` alone.

It never prints the client secret or the tokens. The tokens live in their own
file, not `.env`, because the refresh token changes on every refresh and
sthoney has to rewrite it.

**At run time,** sthoney reads the access token from the token file before
each request. When the token has less than an hour left, it refreshes it and
saves the new pair straight away; only one thread refreshes at a time. If
SmartThings answers 401 anyway, it refreshes once and retries. If a refresh
fails (for example, the refresh token was already used or is over ~30 days
old), the cycle reports `auth_failed` with "run oauth-login again". At startup
it checks the token file can be loaded, and exits if it can't.

Don't point two long-running sthoney processes at the same token file: each
refresh invalidates the other's refresh token. A one-off `devtools fetch`
alongside the poller is fine, because both re-read the file before using it.

**About the httpbin.org redirect:** the community guides use
`https://httpbin.org/get` because it simply shows the URL it was called with,
so you can copy the code out of it. The one-time code does pass through
httpbin's servers, but on its own it's useless: it expires quickly, works only
once, and can't be exchanged without your client secret. If you'd rather avoid
it, register an HTTPS address of your own, such as an
[ngrok](https://ngrok.com/) tunnel.

Endpoints, for reference: authorization at
`https://api.smartthings.com/oauth/authorize` and token exchange and refresh at
`https://api.smartthings.com/oauth/token`, with HTTP Basic auth using the
client ID and secret. These are the paths SmartThings staff and the
[community walkthrough](https://community.smartthings.com/t/smartthings-api-help/294403)
use. The newer docs show the same paths under `/v1/`.

## Error handling

- SmartThings rate limits (HTTP 429): skip that cycle and back off before the
  next one.
- A dropped connection, TLS cut-off or failed DNS lookup on a SmartThings call
  is retried once after half a second (all calls are read-only). Timeouts aren't
  retried.
- If the device request still fails, nothing is sent for that cycle and the next
  cycle tries again.
- If only the location and room names can't be read, events are still sent with
  the last known names (or none).
- A failed Honeycomb send is retried a few times with backoff, then dropped and
  logged. sthoney doesn't buffer to disk.

## Deploying on Windows (Docker)

sthoney runs as a Docker container under Docker Desktop (WSL2), built on the
Windows machine itself from a clone of this repo. Compose restarts it after
crashes and reboots.

### What the machine needs

- **Docker Desktop** with the WSL2 backend. In its settings, turn on
  **Start Docker Desktop when you sign in**: it runs per user, so nothing
  starts until someone is signed in.
- **Automatic sign-in after reboots**, if Windows reboots for updates
  unattended. Otherwise sthoney stays down until someone signs in.
- **Sleep turned off.** A sleeping PC leaves gaps in the data.
- **Git for Windows.** The repo is private; the first `git clone` opens a
  browser to sign in to GitHub (Git Credential Manager remembers it).

### First-time setup

In PowerShell:

```powershell
git clone https://github.com/al8/sthoney.git
cd sthoney
copy .env.production.example .env.production
notepad .env.production
```

Fill in `.env.production`:

- `HONEYCOMB_API_KEY`: an ingest key for the Honeycomb environment you want
  the data in, for example production rather than the `test` environment used
  while developing.
- `SMARTTHINGS_CLIENT_ID` and `SMARTTHINGS_CLIENT_SECRET`: from the OAuth-In
  app (see [OAuth](#oauth-for-deployments)). The same app works on any
  machine.

The file is git-ignored and stays on this machine.

Build the image, then sign in to SmartThings once, inside the container:

```powershell
docker compose build
docker compose run --rm sthoney python -m sthoney.devtools oauth-login --no-browser --no-env-file
```

The login prints a link. Open it in a browser on the Windows machine, approve
access, and paste back the URL you land on. The tokens are saved to the
`sthoney-data` Docker volume (`/data/smartthings_oauth.json` in the
container), where sthoney refreshes them from then on.

Then start it, and watch the first few cycles:

```powershell
docker compose up -d
docker compose logs -f
```

Each minute should log a `cycle:` line with `failed=0`. Press Ctrl-C to stop
watching the logs; sthoney keeps running.

### Day to day

| Task | Command |
| --- | --- |
| See recent logs | `docker compose logs --tail 50` |
| Change what's sent | edit `transform_config.yml`, then `docker compose restart` |
| Update to the latest code | `git pull`, then `docker compose up -d --build` |
| Stop / start | `docker compose stop` / `docker compose start` |
| Sign in again (after `auth_failed` with "run oauth-login again") | the `oauth-login` command above, then `docker compose restart` |

Logs are capped at 3 files of 10 MB. On `docker compose stop`, sthoney gets
90 seconds to finish a send in progress.

### Why the token file is in a Docker volume

sthoney rewrites the token file on every refresh by writing a temporary file
and renaming it over the old one, with 600 permissions. A named volume lives
on WSL2's Linux filesystem, where that's reliable. A bind-mounted Windows
folder may not support it, and a failed save after SmartThings has already
rotated the refresh token would mean signing in again.

### Monitoring

The most reliable check is in Honeycomb itself: add a **trigger** on the
`smartthings` dataset that alerts when `COUNT` drops to 0 over 5 minutes. That
catches every failure (expired sign-in, stopped container, PC asleep or
offline) without logging in to the Windows machine.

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
or rate limited), so it also works from cron.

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
