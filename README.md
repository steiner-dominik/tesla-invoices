# ⚡ Tesla Invoices

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/icon-dark.png">
  <img src="docs/icon-light.png" alt="Tesla Invoices icon" width="96" align="right">
</picture>

[![CI](https://github.com/steiner-dominik/tesla-invoices/actions/workflows/ci.yml/badge.svg)](https://github.com/steiner-dominik/tesla-invoices/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/steiner-dominik/tesla-invoices)](https://github.com/steiner-dominik/tesla-invoices/releases)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/steiner-dominik/tesla-invoices/badge)](https://scorecard.dev/viewer/?uri=github.com/steiner-dominik/tesla-invoices)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Container](https://img.shields.io/badge/ghcr.io-container-blue)](https://github.com/steiner-dominik/tesla-invoices/pkgs/container/tesla-invoices)

[![GitHub Sponsors](https://img.shields.io/badge/GitHub%20Sponsors-%E2%9D%A4-EA4AAA?logo=githubsponsors&logoColor=white)](https://github.com/sponsors/steiner-dominik)
[![Ko-fi](https://img.shields.io/badge/Ko--fi-donate-FF5E5B?logo=kofi&logoColor=white)](https://ko-fi.com/dominik_steiner)
[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-support-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/dominik.st)

**Automatically download all your Tesla charging & subscription invoices — and actually understand them.**

> ⚠️ **This is an independent community project. It is not affiliated with, endorsed by, or
> supported by Tesla, Inc. in any way.** "Tesla" is used here solely to describe which
> vehicles and accounts the software works with.

Tesla Invoices fetches every Supercharging and subscription invoice from your Tesla account,
stores the PDFs locally, and serves a clean analytics dashboard: monthly energy and cost
charts, price per kWh, multi-vehicle support, CSV export for your expense report, and
optional automatic email forwarding of every new invoice.

Runs anywhere Docker runs — or as a
[Home Assistant app](https://github.com/steiner-dominik/home-assistant-apps) with one click.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshot-dashboard-dark.png">
    <img src="docs/screenshot-dashboard-light.png" alt="The analytics dashboard: summary cards, monthly energy and cost charts, comparison with the year before, cost per location, average price and charging heatmaps (shown with example data)" width="850">
  </picture>
  <br>
  <sub>The dashboard follows your system's light/dark theme — so does this screenshot. All data shown is mock data.</sub>
</p>

---

## ✨ Features

- **Automatic downloads** — checks for new invoices on a configurable interval and keeps
  the full history in sync (nothing is missed at month boundaries).
- **Analytics dashboard** — totals, monthly kWh/cost charts, a comparison with the year
  before, cost per location, average price per kWh, heatmaps of when you charge, and
  filtering, search, and sorting across your whole fleet.
- **Home Assistant sensors** — cost and energy of this month, cost of the last charge, last
  sync and login state
  (Home Assistant app only).
- **Built-in PDF viewer** — view any invoice right in the dashboard, next to its figures,
  Tesla's individual fees and who it was emailed to.
- **Select and send** — pick single invoices or whole months, then email them together or
  download them as ZIP or CSV.
- **CSV and ZIP export** — one click exports what the filters currently show, e.g. one
  car and one year. The CSV opens correctly in Excel, German Excel included.
- **Knows invoices from internal documents** — in Portugal Tesla adds an internal
  document to every charging session; it is labelled, not emailed automatically, and the
  session is counted only once.
- **Email export** — optionally sends every new invoice as an email attachment, exactly
  once; individual invoices can also be mailed on demand to any recipient.
- **Tells you when it stops working** — if the Tesla login expires or syncing keeps
  failing, you get a Home Assistant notification or (standalone, optional) an email.
- **Knows former cars** — sessions of a car that is no longer in your account (sold,
  lease returned) are downloaded too, as far as Tesla still lists them.
- **Charging someone else pays for** — if your company gets the invoices, Tesla does not
  list the sessions in your account. The app then saves what the car reports about its last
  paid charge (date, cost, price per kWh), and adds the next one after every charging stop.
  It also lists free sessions. If an invoice appears later, it replaces the entry.
- **Multi-currency aware** — costs are grouped per currency (never blindly converted),
  with credit notes correctly reducing your totals.
- **English & German** — the dashboard follows the Home Assistant language (or the
  `LANGUAGE` env var / browser language when standalone) and can be switched
  anytime via the EN/DE toggle in the header.
- **Sign in from the dashboard** — no token wrangling: start the app, click
  **Connect Tesla account**, log in on Tesla's own page, and you're done. The
  token is obtained, rotated, and stored automatically with strict file permissions.
- **Several Tesla accounts** — add a partner's or a company account under
  *Maintenance → Add another Tesla account*; every account syncs into the same
  dashboard, and an account filter appears as soon as there is more than one.
  With *Email recipient*, an account's invoices go to its own address instead of `EMAIL_TO`.
  Extra accounts keep their tokens in `secrets/accounts/` next to
  `refresh_token.txt`, so mount the whole `secrets` directory, not just the file.
- **Installable as an app (PWA)** — open the dashboard in your browser and use
  *Install app* (Chrome/Edge) or *Add to Home Screen* (iOS Safari, Android) to
  get it as a standalone app with its own icon and window, no browser chrome.

## 🚀 Quick start (Docker)

**No configuration needed to start.** Just run it:

```bash
docker run -d --name tesla-invoices \
  -p 9000:9000 \
  -v ./invoices:/opt/tesla-invoices/invoices \
  -v ./secrets:/opt/tesla-invoices/secrets \
  ghcr.io/steiner-dominik/tesla-invoices:latest
```

Then open **<http://localhost:9000>** and click **“Connect Tesla account”** —
you log in on Tesla's own website (nothing but the resulting token is ever
stored), and the first sync starts automatically. To fetch your complete
history afterwards, click **“Sync all history”** on the Maintenance tab.

That's the whole setup. Everything else — email export, polling interval,
preferred currency, a login for the web UI — is optional (see
[Configuration](#️-configuration)).

### With Docker Compose

Download [docker-compose.yml](docker-compose.yml) into an empty folder and start it:

```bash
docker compose up -d
```

To change settings, download [example.env](example.env) into the same folder, save it as
`.env`, edit it and run `docker compose up -d` again. The compose file names its project
`tesla-invoices`, so it gets its own network whatever the folder is called.

> 🔄 **Coming from `docker.env`?** Rename it to `.env` when you switch to the new compose
> file. Otherwise its settings, a web UI login included, are no longer used.

> 💡 **Prefer to bring your own token?** You still can: mount
> `secrets/refresh_token.txt` or set `REFRESH_TOKEN` (or a short-lived
> `ACCESS_TOKEN`) — see [Configuration](#️-configuration). The in-app login
> is just the easy path.

> ⚠️ The web UI has **no authentication by default** — only expose port 9000 on
> a trusted network, set `BASIC_AUTH_USER`/`BASIC_AUTH_PASS` to require a
> login, or put it behind your reverse proxy's auth. If you open it under a domain of your
> own without such a login, set `ALLOWED_HOSTS` (see [Security](#-security)).

## 🏠 Home Assistant app

Want this inside Home Assistant, with ingress and the app store handling
updates? Use the companion app repository:

👉 **[steiner-dominik/home-assistant-apps](https://github.com/steiner-dominik/home-assistant-apps)**

The HA app uses the exact same image built from this repository — same
features, same dashboard, zero extra configuration files.

## ⚙️ Configuration

All settings are environment variables (see [example.env](example.env)):

**Everything here is optional** — the app starts with no configuration and you
sign in from the dashboard.

| Variable | Default | Description |
| -------- | ------- | ----------- |
| `REFRESH_TOKEN` | – | Optional Tesla refresh token (or mount `secrets/refresh_token.txt`); usually not needed — sign in from the dashboard instead |
| `ACCESS_TOKEN` | – | Optional; obtained automatically from the refresh token if omitted (see note below) |
| `TZ` | UTC | Time zone for timestamps and month boundaries, e.g. `Europe/Vienna` |
| `POLLING_INTERVAL` | `60` | Minutes between checks for new invoices. Tesla issues them hours after charging, so more often gains nothing |
| `ENABLE_CHARGING_INVOICE` | `true` | Download charging (Supercharging) invoices; disable to only fetch subscription invoices |
| `ENABLE_SUBSCRIPTION_INVOICE` | `true` | Also download subscription invoices (Premium Connectivity, FSD / TAD). Disabling **both** types is allowed and pauses all downloads — syncs then only verify the Tesla connection, and the dashboard shows a banner |
| `DEFAULT_CURRENCY` | auto | Preferred dashboard currency (e.g. `EUR`); auto-detected when empty |
| `LANGUAGE` | browser | Default dashboard language (`en`, `de`); the EN/DE toggle in the dashboard overrides it per user |
| `ENABLE_EMAIL_EXPORT` | `false` | Email every new invoice, exactly once |
| `EMAIL_FROM` / `EMAIL_TO` | – | Sender / recipient for the email export. Separate several recipients with commas; each Tesla account can have its own (Maintenance tab) |
| `EMAIL_SERVER` / `EMAIL_SERVER_PORT` | – / `587` | SMTP server and port. **Maintenance → Send test email** checks the settings |
| `EMAIL_SECURITY` | `auto` | `auto` (TLS on port 465, otherwise STARTTLS), `starttls`, `tls`, or `none` for a relay in your own network without encryption |
| `ALERT_EMAIL_TO` | – | Send a message here when syncing stops working (standalone; Home Assistant shows a notification) |
| `EMAIL_USER` / `EMAIL_PASS` | – | SMTP credentials (leave empty for no login) |
| `BASIC_AUTH_USER` / `BASIC_AUTH_PASS` | – | Optional web UI / API login (HTTP Basic Auth); set both or neither. `/health` stays open for the container healthcheck. Ten wrong passwords lock an address out for a minute |
| `ALLOWED_HOSTS` | – | Domains the web UI may be opened under, comma-separated (`*.example.org` works, `*` allows all). Only needed without a login; IP addresses and local names always work |
| `PUID` / `PGID` | – | User and group id that own the files in the mounted folders, e.g. your own on a NAS |
| `PORT` | `9000` | Web UI port |
| `DEBUG_MODE` | `false` | Show checks for bug reports on the Maintenance tab, and log more (see [Reporting a problem](#-reporting-a-problem)) |
| `INVOICE_PATH` | `/opt/tesla-invoices/invoices` | Where PDFs and metadata are stored |
| `ACCESS_TOKEN_PATH` / `REFRESH_TOKEN_PATH` | `/opt/tesla-invoices/secrets/…` | Token file locations |

**Signing in:** the easiest way is the **Connect Tesla account** button in the
dashboard — it runs Tesla's normal login (on Tesla's own site) and stores the
resulting refresh token for you. Supplying `REFRESH_TOKEN` / a mounted token
file still works and simply pre-fills it. Tokens generated with
[tesla_auth](https://github.com/adriankumpf/tesla_auth) or the iOS
[Auth app for Tesla](https://apps.apple.com/us/app/auth-app-for-tesla/id1552058613)
are accepted too.

**Access token only:** if you prefer not to store a long-lived, account-wide
credential, you can supply just an `ACCESS_TOKEN` and leave `REFRESH_TOKEN`
empty. The app then works until that token expires (typically a few hours) and
stops syncing with a clear error until you provide a fresh one — with a refresh
token this renewal happens automatically.

**Gmail tip:** use an [App Password](https://myaccount.google.com/apppasswords)
(requires 2-step verification) — your normal account password will not work.

## 🔌 API

The dashboard is a thin client over a small REST API you can use directly:

| Endpoint | Description |
| -------- | ----------- |
| `POST /api/sync?month=all\|recent\|cur\|prev\|YYYY-MM&skip_email=true` | Trigger a sync for a month range (`recent`: this and last month, like a scheduled sync); `skip_email` marks new invoices as skipped instead of emailing each one |
| `GET /api/sync` | Sync status and progress only |
| `GET /api/analytics` | All invoice metadata + summary + sync status |
| `GET /api/export.csv?style=plain\|excel\|excel-comma` | CSV export of all invoices (requires the `X-Requested-With` header, see below). `excel-comma` is for systems with a decimal comma |
| `GET /api/export.zip` | All invoice PDFs bundled into one ZIP (requires the `X-Requested-With` header, see below) |
| `POST /api/export.csv`, `POST /api/export.zip` | The same for selected invoices: JSON body `{"filenames": ["…"]}` |
| `GET /api/download/{filename}?inline=true` | Download / view an invoice PDF |
| `POST /api/email/selection` | Email several invoices together (JSON body `{"to": "…", "filenames": ["…"]}`) |
| `GET /api/invoices/{filename}/fees` | Tesla's individual fees of a charging invoice |
| `POST /api/email/{filename}` | Email one invoice; JSON body `{"to": "…"}` overrides the configured recipient |
| `POST /api/email/test` | Send a test message (JSON body `{"to": "…"}` optional) |
| `POST /api/email/send-skipped` | Email all skipped invoices as a combined, batched export: to `{"to": "…"}`, or without it each account's to its recipient |
| `GET /api/files`, `GET /api/files/{filename}/preview` | List stored files; the text of one of them, or the page width of a PDF (Files tab) |
| `DELETE /api/files/{filename}?block=true` | Delete one stored PDF (its metadata and raw data files are deleted too), or the `.json` of a session without an invoice; `block` keeps later syncs from adding it again |
| `POST /api/files/allow-deleted` | Undo `block` for all deleted invoices |
| `POST /api/files/rescan` | Re-extract cost/currency and document type from stored PDFs (409 while a sync runs) |
| `POST /api/auth/login/start` | Begin an interactive Tesla login; returns the URL to open |
| `POST /api/auth/login/complete` | Finish the login (JSON body `{"callback_url": "…"}`) and store the token |
| `POST /api/auth/token` | Store a pasted refresh token (JSON body `{"refresh_token": "…"}`), verified with Tesla first |
| `PATCH /api/accounts/{id}` / `DELETE /api/accounts/{id}` | Change the name (`{"name": "…"}`) or email recipient (`{"email_to": "…"}`, empty for `EMAIL_TO`) of an account, or remove an added one; its invoices stay |
| `POST /api/debug/{check}`, `GET /api/debug` | Only with `DEBUG_MODE`: start one of the fixed checks; whether it is still running, and its report |
| `GET /health` | Health check (used by the HA watchdog and Docker) |

> 👥 **Accounts:** the login and token endpoints take an optional `"account": "<id>"`
> (reconnect that account) or `"name": "…"` (add a new one); neither means the main
> account. `GET /api/analytics` lists them in `summary.accounts`, and every invoice
> records the `account` it came from (none = the main account).

> 🔐 **CSRF protection:** every `POST`/`DELETE` request — and the two
> expensive export `GET`s — must carry an `X-Requested-With` header (any
> value). Without it the API answers 403 — this blocks cross-site request
> forgery, and hot-linking the exports cross-site to burn CPU and disk I/O.
> Example:
>
> ```bash
> curl -X POST -H 'X-Requested-With: cli' 'http://localhost:9000/api/sync?month=2026-06'
> ```

## 🐞 Reporting a problem

### Debug mode

Some problems only show up with your car, country or subscription. For these, the app has
built-in checks whose reports you can post in an issue:

1. Set `DEBUG_MODE=true` in `.env` and run `docker compose up -d`. In Home Assistant, switch
   on **Debug mode** in the app's configuration (it is among the unused optional options)
   and restart the app.
2. Open **Maintenance** in the dashboard, scroll to the bottom and click the check you were
   asked for.
3. Click **Copy report** and paste it into the issue.
4. Switch debug mode off again.

The checks only read. A report describes the *structure* of what Tesla answers: field names,
types and counts, plus product codes, currencies and countries. It is built to leave out
names, VINs, addresses, places, dates and amounts; still, look through it before you post it.
The checks are part of the app ([app/diagnostics.py](app/diagnostics.py)). Nobody needs to
send you code to run, so do not run any that a comment asks you to.

### A wrong invoice

Next to every charging PDF the app saves what Tesla's API reported about it, as
`….raw.json`. If a document is labelled or counted wrongly, download that file from the
**Files** tab and attach it to the issue. The VIN and account ids are masked in it, but it
still contains the time, place and cost of the charging session, so look through it before
posting it publicly. Please do not post the PDF itself: it shows your name and address.
Raw files are written during a sync; if an older invoice has none, run **Sync all history**.

## 🏷️ Versioning & releases

Releases use **calendar versioning** `YYYY.M.N`, e.g. `2026.12.0`: year, month and a
counter within the month. **Actions → Release → Run workflow** cuts the next version
from `main` as a draft, which is published (and from then on immutable) once all images and
assets are attached; the tests run against the
tag, then the multi-arch image is pushed to GHCR as `<version>`, `<year>.<month>` and
`latest`, with SBOM and build provenance (see [release.yml](.github/workflows/release.yml)).
The [Home Assistant app](https://github.com/steiner-dominik/home-assistant-apps)
pins exactly that tag. Releases before December 2026 used `YYYY.MM.DD.N`. Changes are listed in the [changelog](CHANGELOG.md) and the GitHub release notes.

## 🔒 Security

The web UI has **no authentication by default** — only expose port 9000 on a
trusted network, set `BASIC_AUTH_USER`/`BASIC_AUTH_PASS` to require a login,
or put it behind your reverse proxy's auth. The Tesla tokens are stored with
strict file permissions and never leave the container — the browser only ever
talks to this app, not to Tesla. Logs never contain a full VIN.

Basic Auth sends the password with every request, so use HTTPS (a reverse proxy) wherever
the connection leaves your own network. Behind a proxy, set uvicorn's
`FORWARDED_ALLOW_IPS` to the proxy's address, or failed logins count for the proxy as a
whole.

Without a login, the web UI answers only under an IP address or a local name (`nas`,
`tesla.local`, …). Otherwise any website could point its own domain at your local address
and read your invoices through your browser (DNS rebinding). Add your own domains with
`ALLOWED_HOSTS`. In Home Assistant, only the ingress proxy can connect.

To report a vulnerability, use **Report a vulnerability** on the repository's Security tab
instead of a public issue.

Every `POST`/`DELETE` request (and the two
expensive export `GET`s) must carry an `X-Requested-With` header as CSRF
protection (see [API](#-api)).

## 🛠️ Development

Dependencies are managed with [uv](https://docs.astral.sh/uv/); `uv.lock`
pins everything, and the Docker image installs straight from it:

```bash
uv sync            # creates .venv with all (dev) dependencies
uv run ruff check .
uv run pytest

# after editing dependencies in pyproject.toml:
uv lock
```

The app icon set (favicon with automatic light/dark switching, PWA and
Home Assistant icons) is generated from one SVG template — edit and re-run
[scripts/make_icons.py](scripts/make_icons.py)
(`uv run --with cairosvg python scripts/make_icons.py app/static/icons`).

The layout is deliberately small: [app/api.py](app/api.py) (Tesla API client + auth),
[app/downloader.py](app/downloader.py) (invoice download + PDF cost extraction),
[app/last_charge.py](app/last_charge.py) (the last charge as the car reports it),
[app/server.py](app/server.py) (FastAPI backend), [app/access.py](app/access.py) (who may
connect), [app/alerts.py](app/alerts.py) (failure notifications), [app/entities.py](app/entities.py)
(Home Assistant sensors), [app/diagnostics.py](app/diagnostics.py) (checks of the debug mode), [app/emailer.py](app/emailer.py)
(SMTP export), and the dependency-free dashboard in [app/static/](app/static/)
([index.html](app/static/index.html) markup, [css/style.css](app/static/css/style.css),
[js/app.js](app/static/js/app.js) logic, [js/charts.js](app/static/js/charts.js) charts, [js/i18n.js](app/static/js/i18n.js) +
[i18n/](app/static/i18n/) translations).

### 🌍 Contributing a translation

The dashboard languages live in [app/static/i18n/](app/static/i18n/) — one flat
JSON file per language, no code changes needed:

1. Copy [`en.json`](app/static/i18n/en.json) to `<code>.json` (two-letter
   ISO 639-1 code, e.g. `fr.json`) and translate the values. Keep the keys and
   the `{placeholders}` exactly as they are; a missing key silently falls back
   to English.
2. Add the language to [`languages.json`](app/static/i18n/languages.json)
   (`"fr": "Français"`) — that adds the button to the dashboard's language
   toggle.
3. Open a pull request. You can test locally by starting the app and switching
   the language in the top-right corner.

## 📦 Dependencies, SBOM & continuity

Every dependency is pinned: `uv.lock` is the single source of truth — the
Docker image installs exactly that lockfile, with every package verified
against its locked hash. On top of that:

- **Automated updates** — [Dependabot](.github/dependabot.yml) checks
  weekly for new versions of the Python packages, the GitHub Actions (pinned
  to commit SHAs) and the Docker base images, and opens a pull request for
  each; CI runs the tests and a full multi-arch image build on every one.
  Fresh releases wait a few days (a cooldown) before being proposed;
  security fixes are proposed immediately.

- **SBOM per release** — each GitHub release carries an `sbom.cdx.json`
  asset ([CycloneDX](https://cyclonedx.org/)) listing every Python package
  and version in that release, ready for vulnerability scanners.
- **SBOM in the image** — the published Docker images embed an SBOM
  attestation and build provenance; inspect them with
  `docker buildx imagetools inspect ghcr.io/steiner-dominik/tesla-invoices:latest --format '{{ json .SBOM }}'`.

**If this project ever becomes unmaintained**, everything needed to keep it
alive is in this repository — no build secrets, no external services:

1. Fork the repository.
2. Update the dependencies: `uv lock --upgrade`, then run `uv run pytest`
   to confirm nothing broke (or simply merge the Dependabot pull requests,
   which keep coming in your fork too once you enable Dependabot there).
3. Build and run your own image: `docker build -t tesla-invoices .` — the
   [Dockerfile](Dockerfile) has no private inputs. **Actions → Release → Run
   workflow** in your fork builds the multi-arch image on GitHub's
   infrastructure. It calls the reusable workflows of
   [steiner-dominik/.github](https://github.com/steiner-dominik/.github), so
   fork that repository too if it is no longer available.
4. Home Assistant users: fork
   [home-assistant-apps](https://github.com/steiner-dominik/home-assistant-apps)
   too and point `ha-tesla-invoices/config.yaml`'s `image:` key at your own
   GHCR image (`ghcr.io/<your-user>/tesla-invoices`), then add your fork as
   an app repository.

## ❤️ Support the project

If Tesla Invoices is useful to you, you can support its development:

- [GitHub Sponsors](https://github.com/sponsors/steiner-dominik)
- [Ko-fi](https://ko-fi.com/dominik_steiner)
- [Buy Me a Coffee](https://buymeacoffee.com/dominik.st)

## 🙏 Credits

Originally developed by [Dominik Steiner](https://dominik.st/einer) and Andreas
Sauerwein-Schlosser ([aSauerwein/tesla-invoices](https://github.com/aSauerwein/tesla-invoices)).

### Timeline

- 2024: Initial standalone interactive CLI script to download Tesla charging invoices. (Dominik Steiner)
- 2024: Re-Packaged into a container environment and a Home Assistant add-on. (Andreas Sauerwein-Schlosser)
- 2024: Added Tesla subscription invoices download to the add-on. (Andreas Sauerwein-Schlosser)
- 2026: Refactored the complete codebase to improve maintainability and scalability. Added dashboard feature. (Dominik Steiner w/ Claude Fable 5)
- 2026: Fixed broken Tesla Owner-API endpoints. (Dominik Steiner)


## 📄 License

[MIT](LICENSE)

## ⚖️ Disclaimer

**This project is not affiliated with, endorsed by, sponsored by, or in any
way officially connected to Tesla, Inc.** or any of its subsidiaries. All
product names, trademarks and registered trademarks are property of their
respective owners.

This software is provided “as is” and without any warranty. Use at your own
risk.
