# Server Deployment

Take a clean Ubuntu box to an unattended receipt-index service: Postgres in Docker, `receipt-index serve` ingesting as receipts arrive, receipts and nightly and monthly database dumps mirrored to Dropbox.

This is the canonical operations document for the always-on deployment — provisioning, first-launch gates, the one-time cutover from the dev machine, weekly monitoring, upgrades, and disaster recovery.

> **Not this document:** [Production Setup](production-setup.md) describes running against a native PostgreSQL server on the dev machine. That is the arrangement this deployment replaces.

**Contents**

1. [Overview and layout](#1-overview-and-layout)
2. [Server prerequisites](#2-server-prerequisites)
3. [Provisioning](#3-provisioning)
4. [Build and migrate](#4-build-and-migrate)
5. [First-launch Go/No-Go gates](#5-first-launch-gono-go-gates)
6. [Cutover from the dev machine (one-time)](#6-cutover-from-the-dev-machine-one-time)
7. [Weekly monitoring](#7-weekly-monitoring)
8. [Routine operations](#8-routine-operations)
9. [Searching the index](#9-searching-the-index)
10. [Read-only MCP server](#10-read-only-mcp-server)
11. [Sharing the account with another service](#11-sharing-the-account-with-another-service)

---

## 1. Overview and layout

One Docker Compose project, named `receipt-index` (set by `name:` at the top of `deploy/docker-compose.yml`), with three services:

| Service | What it is |
|---|---|
| `db` | `postgres:18`, named volume `pgdata`, published on `127.0.0.1:15432` only |
| `ingest` | The app image running `receipt-index serve`: watches the sources and ingests new items as they arrive, with a healthcheck on `status --check` (see [8.9](#89-cutover-to-serve)) |
| `scheduler` | The app image with `supercronic /app/crontab` as its entrypoint — two rclone mirror lines, a nightly and a monthly `pg_dump` |

**The git clone is the deployment unit.** There is no registry and no CI: the image is built on the server from the checkout, and deploying an update is `git pull` + rebuild. Everything the server needs beyond the clone is a handful of git-ignored files at the clone root.

Documented clone location: **`~/receipt-index`**, in the home directory of the login user you SSH in as. That user should be uid/gid 1000, which is also the image's `appuser` — so the bind-mounted directories need no `sudo` to manage and files written by the container are readable by you. `/srv/receipt-index` works equally well if you prefer a system location; every command below is run from the clone root, so only the `cd` changes, but you will need `sudo` for the `chown` steps.

Layout after provisioning:

```
~/receipt-index/                 <- clone root; all compose commands run from here
├── .env                         <- the scheduler's secrets (git-ignored, chmod 600)
├── .env.db                      <- the owner and superuser credentials (git-ignored, chmod 600)
├── data/
│   ├── receipts/                <- rendered PDF tree      (uid 1000)
│   ├── backups/                 <- nightly and monthly pg_dump files  (uid 1000)
│   └── mcp-logs/                <- MCP access log, never mirrored (uid 1000)
├── rclone-config/               <- Dropbox token          (uid 1000, chmod 700)
└── deploy/
    ├── docker-compose.yml       <- the production compose file
    ├── crontab                  <- supercronic schedule
    ├── backup.sh                <- nightly and monthly dump script
    ├── example.receipt-index.yaml  <- config template (copy + edit, see 3.2b)
    ├── receipt-index.yaml       <- your copy (git-ignored; no secrets, only ${VAR})
    ├── db-init/01-create-roles.sh
    ├── example.env
    ├── example.env.db
    └── rclone-setup.md
```

Compose resolves relative paths against the directory holding the compose file, so `deploy/docker-compose.yml` refers to the state at the clone root with a `../` prefix (`../.env`, `../.env.db`, `../data/receipts`, `../data/backups`, `../rclone-config`) and to its own siblings with `./`. That is why `.env` and `.env.db` belong at the **clone root** and not in `deploy/`.

The two env files keep the database owner's credentials out of the application container. Only the `db` service and the host-side `make migrate-up` read `.env.db`; the scheduler reads `.env`, which holds no owner or superuser credential. Anyone with a shell in the scheduler sees only the application's logins.

Every command in this document assumes:

```bash
cd ~/receipt-index
```

and uses the explicit `-f deploy/docker-compose.yml` form, so the repo-root `docker-compose.yml` (the dev stack: db + GreenMail) is never picked up by accident.

"The laptop" is the operator's own workstation. Commands run from it use **`receipt-server`** as the SSH target, with the operator's ordinary key. Either define that alias in `~/.ssh/config` (recommended) or substitute your server's hostname wherever it appears. Agents never use this alias or key: each has its own alias and a restricted key ([section 10](#10-read-only-mcp-server)).

---

## 2. Server prerequisites

- **Docker Engine + the Compose v2 plugin.** Install from Docker's own apt repository, not the distro `docker.io` package (which lags and does not ship `docker compose`).

  ```bash
  docker --version
  docker compose version        # must print "Docker Compose version v2..." or newer
  ```

- **Docker enabled at boot** — everything about reboot survival depends on this, because the containers' `restart: unless-stopped` policies only apply once the daemon is running:

  ```bash
  sudo systemctl enable --now docker
  systemctl is-enabled docker   # must print "enabled"
  ```

- **The deploy user in the `docker` group** (`sudo usermod -aG docker $USER`, then log out and back in), so `docker compose` works without `sudo`, including in commands sent over SSH.

- **Outbound network**: HTTPS/443 to `api.anthropic.com`, `www.googleapis.com`, `api.dropboxapi.com` and `content.dropboxapi.com`, plus **IMAPS/993** to your IMAP provider. No inbound ports are needed; the database is published on loopback only.

- **`git`, `make`, `curl`** — `make migrate-up` downloads golang-migrate into `.bin/` with curl.

- **`uv`** ([docs.astral.sh/uv](https://docs.astral.sh/uv/)) — only for Gate A, which runs the in-container render tests from the repo's test suite. Skip it if you accept the manual fallback in Gate A.

- **Disk**: the pgdata volume, the receipt tree, nineteen database dumps (seven nightly, twelve monthly), and capped container logs (10 MB × 7 per service). A few GB is plenty; check with `df -h` before starting.

### Rootless Docker

The stack also runs under [rootless Docker](https://docs.docker.com/engine/security/rootless/), where the daemon runs as the deploy user rather than as root. Three things change.

- **The daemon is a user service.** It replaces the system `docker` unit and the `docker` group above:

  ```bash
  systemctl --user enable --now docker
  systemctl --user is-enabled docker   # must print "enabled"
  ```

  Point the CLI at it with the `rootless` context rather than a `DOCKER_HOST` set in a shell startup file, which a command run over SSH, such as the forced MCP command in [section 10](#10-read-only-mcp-server), may not read. Check from the laptop:

  ```bash
  ssh receipt-server docker context use rootless
  ssh receipt-server docker info --format '{{.SecurityOptions}}'   # must include name=rootless
  ```

- **Linger, for reboot survival.** Without it, the user's services, the daemon among them, start only when the user logs in and stop when the last session ends. With it, they start at boot:

  ```bash
  sudo loginctl enable-linger "$USER"
  loginctl show-user "$USER" --property=Linger   # must print "Linger=yes"
  ```

- **Bind-mount ownership.** Container uids map to subordinate host uids, so the container's uid 1000 isn't host uid 1000, and a host-side `chown 1000:1000` gives the directories the wrong owner. Container root is your host user, though, so chown from inside a container. Do this in place of the `chown` and `chmod` in [3.4](#34-create-the-bind-mount-directories-before-the-first-up--d), once [3.5](#35-one-time-rclonedropbox-authorization) has put the rclone config in place:

  ```bash
  cd ~/receipt-index
  docker run --rm -v "$PWD:/w" -w /w busybox \
      chown -R 1000:1000 data/receipts data/backups data/mcp-logs rclone-config
  docker run --rm -v "$PWD:/w" -w /w busybox chmod 700 rclone-config
  ```

  Afterwards your host user can't write into these directories directly, so later changes, such as a new rclone config, go through a container the same way. Gate B's sentinel step proves the result. The same applies to every later `chown 1000:1000` in this guide (6.5, 8.3 and 10.1): run it in the container form. To write into a directory from the host, as the cutover rsync in 6.5 does, hand it to container root first, which is your host user, then back:

  ```bash
  docker run --rm -v "$PWD:/w" -w /w busybox chown -R 0:0 data/receipts
  # ... host-side writes ...
  docker run --rm -v "$PWD:/w" -w /w busybox chown -R 1000:1000 data/receipts
  ```

  The app config is a single read-only file mount, so it needs only to be world-readable ([3.2b](#32b-create-the-server-app-config)).

---

## 3. Provisioning

### 3.1 Clone

```bash
git clone https://github.com/rmorison/shoebox-filer.git ~/receipt-index
cd ~/receipt-index
```

The rest of this guide writes `~/receipt-index` for the clone root. If you cloned somewhere else, use your own path wherever a command names it.

### 3.2 Create `.env` and `.env.db` at the clone root

```bash
(umask 077; cp deploy/example.env .env; cp deploy/example.env.db .env.db)
```

Two files, so that the owner's credentials never reach the application container:

- **`.env.db`** ([`deploy/example.env.db`](../../deploy/example.env.db)): the superuser (`POSTGRES_*`), the three login passwords and `MIGRATION_DATABASE_URL`. Read by the `db` service and by the Makefile, on the host.
- **`.env`** ([`deploy/example.env`](../../deploy/example.env)): the application's URLs, which log in as `receipt_index_write` and `receipt_index_read`, and its other secrets. Read by the scheduler and by the Makefile.

No variable belongs in both. Never put a `POSTGRES_*`, `RECEIPT_INDEX_*PASSWORD` or `MIGRATION_DATABASE_URL` line in `.env`: Gate B's step 5 checks for them.

Real values come from 1Password (both files are git-ignored and never committed). Store both files there:

| Variable | File | Source |
|---|---|---|
| `POSTGRES_PASSWORD` | `.env.db` | Generate: `openssl rand -hex 24` |
| `RECEIPT_INDEX_PASSWORD` | `.env.db` | Generate: `openssl rand -hex 24` — the owner login `receipt_index`; must match the password inside `MIGRATION_DATABASE_URL` |
| `RECEIPT_INDEX_WRITE_PASSWORD` | `.env.db` | Generate: `openssl rand -hex 24` — the application's login `receipt_index_write`; must match the password inside `DATABASE_URL` in `.env` |
| `RECEIPT_INDEX_READ_PASSWORD` | `.env.db` | Generate: `openssl rand -hex 24` — the read login `receipt_index_read`; must match the password inside `RECEIPT_INDEX_READ_DATABASE_URL` and `RECEIPT_INDEX_MCP_DATABASE_URL` in `.env` |
| `IMAP_PASSWORD` | `.env` | 1Password — your IMAP mailbox item |
| `ANTHROPIC_API_KEY` | `.env` | 1Password — your Anthropic API key item |
| `HEALTH_PING_URL` | `.env` | Your monitor's check URL, added at the cutover to `serve` ([8.9](#89-cutover-to-serve)) — keep it with the other secrets |
| `GDRIVE_TOKEN_JSON` | `.env` | Output of `receipt-index auth gdrive --client-credentials <client_secret.json>`, run on the laptop |

### 3.2b Create the server app config

```bash
cp deploy/example.receipt-index.yaml deploy/receipt-index.yaml
```

Edit the copy (it is git-ignored) with your real source definitions: IMAP host, username, and folder, and the Google Drive folder id. Secrets stay as `${VAR}` references into `.env`.

On [rootless Docker](#rootless-docker), the container's uid 1000 isn't your host user and reads this file as "other", so make it world-readable. It holds no secrets:

```bash
chmod 644 deploy/receipt-index.yaml
```

`GDRIVE_CREDENTIALS_JSON` is **not** required on the server. The template deliberately drops that key from the gdrive source, and the OAuth client id/secret needed for refresh already live inside `GDRIVE_TOKEN_JSON`. (The dev config may still interpolate it; do not copy that line over.)

Also do **not** set `PLAYWRIGHT_BROWSERS_PATH` in the server `.env`. The image bakes `/ms-playwright`; the dev value (`.playwright`) is a relative path that does not exist in the container, and if it leaks in, every HTML receipt fails to render and is permanently dead-lettered.

### 3.3 The `$`-in-secrets hazard — read before pasting a password

Docker Compose performs variable expansion on values inside an `env_file`, `.env` and `.env.db` alike. **A secret containing `$` is silently corrupted.** Verified behaviour: a value written as

```
IMAP_PASSWORD=ab$wcd$$ef
```

is delivered to the container as `ab$ef` — `$wcd` expands to the empty string (compose only mutters `The "wcd" variable is not set` on stderr) and `$$` collapses to a literal `$`. Authentication then fails with an error that says nothing about the real cause. `make`, which also reads both files, has the same hazard.

Rules:

- Escape every literal dollar sign by doubling it: `ab$wcd` → `ab$$wcd`.
- Applies to `IMAP_PASSWORD`, `ANTHROPIC_API_KEY`, every Postgres password, and the passwords embedded in the `*_DATABASE_URL` variables.
- Generate the Postgres passwords from an alphanumeric alphabet (`openssl rand -hex 24`) so the question never comes up for those.

Two checks. First, no expansion warnings at all:

```bash
docker compose -f deploy/docker-compose.yml config --quiet     # must print nothing
```

Second — the check that actually proves it, because a *defined* variable expands silently with no warning — compare the value **as the container sees it** against 1Password, hashed so nothing is printed:

```bash
# In the container (uid 1000, real .env, real compose expansion):
docker compose -f deploy/docker-compose.yml run --rm --entrypoint sh scheduler \
    -c 'printf %s "$IMAP_PASSWORD" | sha256sum'

# On the laptop, from 1Password (adjust the field reference to the item):
op read "op://Personal/<your-imap-item>/password" | tr -d '\n' | sha256sum
```

The two digests must match. Repeat for `ANTHROPIC_API_KEY`. Do this **before** Gate D — a corrupted key surfaces there as an opaque auth failure.

### 3.4 Create the bind-mount directories *before* the first `up -d`

Docker creates a missing bind-mount source as an empty directory owned by `root:root`. The container runs as uid 1000 and cannot write to it — and a store-write failure dead-letters receipts exactly like a render gap does. Create them first:

```bash
mkdir -p data/receipts data/backups data/mcp-logs rclone-config
chown -R 1000:1000 data/receipts data/backups data/mcp-logs rclone-config   # sudo if not your uid
chmod 700 rclone-config                                        # holds a standing Dropbox refresh token
```

On [rootless Docker](#rootless-docker), run only the `mkdir` here, and set ownership and mode from inside a container after 3.5.

`chmod 700` on `rclone-config/` is not decoration: `rclone.conf` contains a long-lived Dropbox refresh token with write access to the mirror.

### 3.5 One-time rclone/Dropbox authorization

Follow **[deploy/rclone-setup.md](../../deploy/rclone-setup.md)**: create a dedicated Dropbox app (own client ID — the shared rclone ID is rate-limited during a bulk mirror), enable the four scopes *before* authorizing, run `rclone config` on the laptop, then `scp -r` the config **directory** to `~/receipt-index/rclone-config` and re-apply the ownership and mode above.

The mount is a whole directory, read-write, on purpose: Dropbox access tokens expire in about four hours and rclone refreshes them by writing a temp file and renaming it over `rclone.conf`. A `:ro` mount or a single-file bind mount breaks the rename and the mirror dies silently a few hours after a deploy that looked fine.

---

## 4. Build and migrate

### 4.1 Build the image on the server

```bash
docker compose -f deploy/docker-compose.yml build
```

This tags `receipt-index:latest` (the compose `image: receipt-index` key), which is what Gate A's tests look for by default.

### 4.2 Start only the database

First check that `.env.db` sets all three login passwords. db-init needs them, and it runs only once (below):

```bash
grep -c -E '^RECEIPT_INDEX_(|WRITE_|READ_)PASSWORD=.' .env.db   # must print 3
```

```bash
docker compose -f deploy/docker-compose.yml up -d db
docker compose -f deploy/docker-compose.yml ps          # db must reach "healthy"
```

The scheduler stays down. **Starting the scheduler is what enables the schedule**, and that is the last thing that happens on launch day (see Gate G). Everything before then runs as one-off `docker compose run --rm` commands.

On first boot of an empty volume, `deploy/db-init/01-create-roles.sh` runs once. It creates the three NOLOGIN grant-target roles the migrations reference by name (`receipt_index_dev_all` / `_write` / `_read`) and three logins, one per level of the Database Standards ([8.4](#84-separate-database-logins)):

- `receipt_index`, the owner of the database and of schema `public`, for migrations only;
- `receipt_index_write`, the application's login, a member of `receipt_index_dev_write`;
- `receipt_index_read`, for backups, forensic queries and the MCP server, a member of `receipt_index_dev_read`.

It never runs again — a later role change is an `ALTER ROLE`, by hand. If it fails, for example on a missing password, the `db` logs say so, and the volume is left initialized without the roles: on a **new, empty** server only, remove it with `docker compose -f deploy/docker-compose.yml down -v`, fix `.env.db`, and start again.

### 4.3 Apply migrations — an explicit deploy step

Migrations are **not** run by the container. They are a deliberate host-side step, before the scheduler ever starts, and again after every upgrade.

Set `MIGRATION_DATABASE_URL` in `.env.db`, never in `.env`, which the scheduler reads. It connects over the loopback-published host port, and it **must already contain a `?` query parameter** — the Makefile appends `&x-migrations-table=...` to whatever you give it, so a URL without `?sslmode=disable` is malformed and golang-migrate fails to connect:

```
MIGRATION_DATABASE_URL=postgresql://receipt_index:<RECEIPT_INDEX_PASSWORD>@127.0.0.1:15432/receipt_index?sslmode=disable
```

**Run migrations as the `receipt_index` role, not as the superuser.** `receipt_index` owns the database and schema `public` (via `db-init`), and the cutover dump restores every object owned by `receipt_index`. If migrations run as `postgres`, a freshly built server ends up with schema `receipt` and its tables owned by the superuser while a restored server has them owned by `receipt_index` — two servers with divergent ownership from the same repo. The owner has everything it needs: `pg_trgm` is a *trusted* extension in Postgres 13+, so the database owner can `CREATE EXTENSION` without superuser.

> `deploy/example.env.db` ships this line with the `receipt_index` role already in place — migrations run as the database owner, not the superuser. The superuser credentials (`POSTGRES_PASSWORD`) are still needed separately for the cutover `pg_restore` (section 6).

Then:

```bash
make migrate-up
```

The Makefile auto-exports `.env` and then `.env.db`, downloads golang-migrate v4.18.3 into `.bin/` if absent, and applies both migration directories with separate version tables (`schema_migrations_public`, `schema_migrations_receipt`) — both directories start at `000001`, so a shared table would corrupt the state.

---

## 5. First-launch Go/No-Go gates

Run these in order. **Each is a hard stop**: do not proceed to the next gate until the current one passes.

The ordering is not ceremony. Failed items land in `ingest_log` and are then permanently skipped — the idempotency check is the union of `receipts.source_id` and `ingest_log.source_id`, and nothing ever retries a dead-lettered item. A launch-day environmental failure (missing browser, unwritable mount, bad credential) therefore does not present as an outage; it presents as **receipts that silently never appear**, one per message the scheduler touched while broken. So the 15-minute schedule on real mail is enabled **last**, after everything it depends on has been proven.

### Gate A — rendering works in the server-built image

Both render engines must work *in the image built on this server*, as uid 1000.

```bash
uv sync --all-extras
RECEIPT_INDEX_IMAGE=receipt-index:latest \
    uv run pytest tests/integration/test_docker_render.py -m integration --no-cov
```

**Pass:** all tests green. That covers Playwright/Chromium rendering an HTML receipt, weasyprint rendering a text receipt (which proves the pango/gdk-pixbuf system libraries are present), `PLAYWRIGHT_BROWSERS_PATH` resolving to the image's baked `/ms-playwright` even when the host value is poisoned, and `supercronic` / `rclone` / `pg_dump` all being on `PATH` — with `pg_dump` reporting version 18 (an older client cannot dump a v18 server). Every script asserts `os.getuid() == 1000` internally.

If the tests skip, the image tag is wrong — `docker image inspect receipt-index:latest`.

*Without uv on the server*, the minimum manual equivalent:

```bash
docker run --rm --shm-size=1g --entrypoint python receipt-index:latest -c '
import os
from receipt_index.renderer import _html_to_pdf_playwright
assert os.getuid() == 1000
pdf = _html_to_pdf_playwright("<html><body><h1>smoke</h1></body></html>")
assert pdf[:5] == b"%PDF-"
print("playwright OK", len(pdf))'
```

but prefer the test file — it is the version that stays in sync with the code.

### Gate B — platform

```bash
# 1. Compose file lints and every referenced variable resolves
docker compose -f deploy/docker-compose.yml config --quiet

# 2. Database is healthy
docker compose -f deploy/docker-compose.yml ps

# 3. pgdata is on the volume mounted at /var/lib/postgresql (NOT a subdirectory)
docker compose -f deploy/docker-compose.yml exec db \
    sh -c 'echo "$PGDATA"; ls -d "$PGDATA"'

# 4. Sentinel write as uid 1000 to every writable mount
docker compose -f deploy/docker-compose.yml run --rm --entrypoint python scheduler -c '
import os, pathlib
print(os.getuid())
for d in ("/app/data/receipts", "/app/data/backups", "/app/data/mcp-logs", "/app/.rclone"):
    sentinel = pathlib.Path(d, ".sentinel")
    sentinel.touch()
    sentinel.unlink()
print("ALL-MOUNTS-WRITABLE")'

# 5. The scheduler's environment holds no owner or superuser credential.
#    Prints variable names only, never values.
docker compose -f deploy/docker-compose.yml run --rm --entrypoint sh scheduler -c \
    'found=$( { env | cut -d= -f1 | grep -xE "MIGRATION_DATABASE_URL|POSTGRES_(USER|PASSWORD)|RECEIPT_INDEX_(|WRITE_|READ_)PASSWORD"; env | grep -E "://(receipt_index|postgres)[:@]" | cut -d= -f1; } | sort -u | tr "\n" " "); echo "owner credentials: ${found:-none}"'
```

**Pass:** (1) prints nothing at all — any `variable is not set` warning is a broken `.env` or `.env.db`, and an `env file ... not found` error a missing one; (2) `db` shows `healthy`; (3) `PGDATA` is `/var/lib/postgresql/18/docker`, i.e. *inside* the volume mounted at `/var/lib/postgresql` — if the volume were mounted at `/var/lib/postgresql/data` instead, the cluster would live outside the volume and vanish on the next container restart; (4) prints `1000` then `ALL-MOUNTS-WRITABLE`; a `PermissionError` names the mount that isn't writable; (5) prints exactly `owner credentials: none`. Any name it prints is in `.env` and belongs in `.env.db` ([3.2](#32-create-env-and-envdb-at-the-clone-root)); a `DATABASE_URL` it names logs in as the owner, not as `receipt_index_write`.

A host-side `ls -l` is **not** a substitute for step 4. Only a write from inside the container as uid 1000 proves the thing that matters.

### Gate C — schema

```bash
docker compose -f deploy/docker-compose.yml run --rm --entrypoint sh scheduler -c '
    psql "$RECEIPT_INDEX_READ_DATABASE_URL" -c "SELECT '\''public'\'' AS dir, version, dirty FROM schema_migrations_public
                             UNION ALL
                             SELECT '\''receipt'\'', version, dirty FROM schema_migrations_receipt;"'
```

**Pass — record these numbers in your deploy notes:**

| Migration table | Expected version | dirty |
|---|---|---|
| `schema_migrations_public` | the highest number in `db/migrations/public` (`1`) | `f` |
| `schema_migrations_receipt` | the highest number in `db/migrations/receipt` (`14` as of the separate database logins) | `f` |

(A `dirty = t` means a migration aborted half-applied; fix it before anything else touches the database.)

`make migrate-up` never applies a migration numbered at or below the version a table records, and says nothing about it. A migration added to the repository after a higher-numbered one has been applied is skipped for good, so every new migration takes a number above every applied one.

The query runs as the read login, the one the nightly backup uses, so it also proves that login can read the version tables, which `pg_dump` needs. `permission denied for table schema_migrations_public` means migration 000014 hasn't run.

Then prove the **application** read path — the application's login (`receipt_index_write`), same DSN, same container the scheduler will use:

```bash
docker compose -f deploy/docker-compose.yml run --rm --entrypoint receipt-index scheduler \
    search --vendor zzz-no-such-vendor --output json
```

**Pass:** exit 0 and an empty page. No vendor contains `zzz-no-such-vendor`, so the page is empty whether or not the database holds receipts yet, and you can rerun this check after go-live, for example after an upgrade:

```json
{
  "receipts": [],
  "total": 0,
  "limit": null,
  "offset": 0,
  "next_offset": null
}
```

This is the check that catches an ownership/grant lockout — the failure mode where the schema is perfect and the app still cannot read it.

### Gate D — environment and credentials, with zero writes

```bash
docker compose -f deploy/docker-compose.yml run --rm --entrypoint receipt-index scheduler \
    ingest --dry-run
```

One clean dry run proves three things at once: the config loader resolved every `${VAR}` in `deploy/receipt-index.yaml` (a missing one hard-fails and lists *all* of them), IMAP authenticated, and the Google Drive token refreshed — all with no database writes, no rendering, and therefore no dead-letter exposure.

> **Not a hang.** On an empty database the dry run enumerates the *entire* historical mailbox, because nothing is known yet. It is slow and extremely log-heavy. Let it finish. (This is the known O(N) IMAP enumeration; after cutover it is fast again because the union of known `source_id`s is populated.)

**Pass:** exits 0, having listed the candidate items.

### Gate E — cutover parity and DLQ baseline

Perform **[section 6](#6-cutover-from-the-dev-machine-one-time)** in full, including every verification query.

**Pass:** the distinct `source_id` union count on the server equals the value captured from the source at dump time; the per-status `ingest_log` breakdown is recorded in your deploy notes as the monitoring baseline; every `pdf_path` resolves to a file.

### Gate F — Dropbox

```bash
# Remote listing as uid 1000, through the mounted config directory
docker compose -f deploy/docker-compose.yml run --rm --entrypoint rclone scheduler \
    lsd dropbox: --config /app/.rclone/rclone.conf

# Initial bulk mirror (post-cutover: the full historical tree)
docker compose -f deploy/docker-compose.yml run --rm --entrypoint rclone scheduler \
    copy /app/data/receipts dropbox:receipt-index/receipts \
    --config /app/.rclone/rclone.conf -v

# Count parity
find data/receipts -type f | wc -l
docker compose -f deploy/docker-compose.yml run --rm --entrypoint rclone scheduler \
    size dropbox:receipt-index/receipts --config /app/.rclone/rclone.conf
```

**Pass:** `lsd` succeeds as uid 1000, the bulk copy completes with no `too_many_requests` errors in its output (if you see them, the remote is using rclone's shared client ID — redo `deploy/rclone-setup.md` step 1), and the Dropbox object count equals the server file count.

The bulk mirror is the real stress case, not the one-new-file case, and it must pass **before** the scheduler starts: `rclone copy` is additive and never deletes, so a mirror of a bad cutover does not self-clean.

### Gate G — supervised cycle, then the schedule

```bash
# 1. One supervised cycle, watched end to end
docker compose -f deploy/docker-compose.yml run --rm --entrypoint receipt-index scheduler \
    ingest --limit 1
```

Note the `--entrypoint receipt-index`: the service's entrypoint is `supercronic /app/crontab`, so a bare `run scheduler receipt-index ingest` would append the CLI as *arguments to supercronic*. Once the scheduler is running, `exec` is the more convenient form (`exec` ignores the entrypoint):

```bash
docker compose -f deploy/docker-compose.yml exec scheduler receipt-index ingest --limit 1
```

**Pass:** exit 0, a PDF appears under `data/receipts`, the corresponding `receipts` row exists, and `receipt-index failures` shows nothing new.

```bash
# 2. Enable the schedule — this starts supercronic and all five cron lines
docker compose -f deploy/docker-compose.yml up -d

# 3. Watch two automatic ticks (at :00/:15/:30/:45)
docker compose -f deploy/docker-compose.yml logs -f scheduler
```

**Pass, after two automatic ticks:**

- Zero duplicate `source_id` processing — the first-cycle duplicate query in [section 6.6](#66-verification-queries) still returns `0`.
- No `ingest_log` growth in `failed` or `skipped` beyond the recorded baseline.
- A sync tick (`:07/:22/:37/:52`) mirrors any new file to Dropbox.

While you are here, **record the exact log strings** for a non-zero ingest exit and for supercronic's "falling behind" warning — those literal strings are what the weekly log scan in [section 7](#7-weekly-monitoring) greps for.

```bash
# 4. Reboot test, against the final configuration
sudo reboot
# ... then, after it comes back:
docker compose -f deploy/docker-compose.yml ps        # both services up
docker compose -f deploy/docker-compose.yml logs --since 20m scheduler
```

**Pass:** both services return without human intervention and a scheduled tick fires. On [rootless Docker](#rootless-docker) this needs linger. See [section 7](#7-weekly-monitoring) about the one expected failed tick immediately after a reboot.

---

## 6. Cutover from the dev machine (one-time)

Moves the existing receipt corpus — database rows *and* the rendered PDF tree — from the dev machine's native PostgreSQL 18 (port 5435, database `receipt_index`) to the server. Run it as Gate E, with the scheduler still down.

`ingest_log` is **load-bearing data, not "just a log"**: idempotency is the union of `receipts.source_id` and `ingest_log.source_id`. If only `receipts` made it across, every historically skipped or failed item would be reprocessed — LLM spend, and previously-skipped items may now insert under model drift.

No sequence resync is needed: there are no sequences, `serial`, or identity columns in either schema (UUID v7 defaults throughout).

### 6.1 Preconditions

- [ ] **The server database is empty.** If Gates B–D touched it (they do: `make migrate-up` creates the migration tables), drop and recreate before restoring — `pg_restore` into a schema that already exists collides on everything.
- [ ] **Proven, not assumed:** immediately before the drop, the server's `ingest_log` has **zero rows** (see 6.3). "The scheduler was never up" is a claim; zero rows is evidence.
- [ ] **The rsync target is empty.** `find data/receipts -type f | wc -l` on the server returns `0`. An additive rsync over leftovers strands orphan PDFs: filenames embed the LLM-extracted vendor, and extraction is not deterministic enough for names to collide cleanly.
- [ ] Gates A–D have passed.

### 6.2 Enforce the laptop stop

Not a habit — a lock. Rename the laptop's config so an absent-minded `receipt-index ingest` cannot connect to anything:

```bash
cd /path/to/receipt-index   # your laptop clone
mv .env .env.retired-$(date +%Y%m%d)
mv receipt-index.yaml receipt-index.yaml.retired-$(date +%Y%m%d)
```

Take the dump **strictly after** the last laptop run has completed.

Capture the source-of-truth number *from the source*, at dump time:

```bash
psql "postgresql://receipt_index@localhost:5435/receipt_index" -At -c "
    SELECT count(*) FROM (
        SELECT source_id FROM receipt.receipts
        UNION
        SELECT source_id FROM receipt.ingest_log
    ) AS known;"
```

Write that number down. It is the single strongest cutover check.

### 6.3 Dump

```bash
pg_dump --format=custom --no-password \
    --file=~/receipt-index-cutover-$(date +%Y%m%d).dump \
    "postgresql://receipt_index@localhost:5435/receipt_index"
```

**Retain this file. It is *the* rollback artifact.** If the cutover is aborted, re-restore from this same dump — never take a second dump (by then the laptop database may have drifted, and a fresh dump would launder the very state you are rolling back from).

Copy it to the server:

```bash
scp ~/receipt-index-cutover-*.dump receipt-server:~/
```

On the server, prove emptiness, then drop and recreate:

```bash
cd ~/receipt-index

# Evidence of "paused": both must be 0
docker compose -f deploy/docker-compose.yml run --rm --entrypoint sh scheduler -c '
    psql "$DATABASE_URL" -c "SELECT
        (SELECT count(*) FROM receipt.receipts)   AS receipts,
        (SELECT count(*) FROM receipt.ingest_log) AS ingest_log;"'

# Fresh, empty, owned by receipt_index.
# db-init only runs on first boot of an empty volume, so the database-level
# bits it applied must be re-applied by hand here. The roles are cluster-level
# and survive a DROP DATABASE.
docker compose -f deploy/docker-compose.yml exec db sh -c '
    psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres -c "DROP DATABASE $POSTGRES_DB;"
    psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres -c "CREATE DATABASE $POSTGRES_DB OWNER receipt_index;"
    psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -c "
        GRANT CONNECT ON DATABASE $POSTGRES_DB TO receipt_index_dev_all, receipt_index_dev_write, receipt_index_dev_read, receipt_index_write, receipt_index_read;
        ALTER SCHEMA public OWNER TO receipt_index;"'
```

### 6.4 Restore

```bash
docker compose -f deploy/docker-compose.yml cp \
    ~/receipt-index-cutover-<date>.dump db:/tmp/cutover.dump

docker compose -f deploy/docker-compose.yml exec db sh -c '
    pg_restore --exit-on-error --verbose \
        --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" /tmp/cutover.dump'
```

**Without `--no-owner` and without `--no-acl`** — both omissions are deliberate:

- `--no-owner` would leave every object owned by the superuser, so migrations (connecting as `receipt_index`) could no longer alter them. The dump's `ALTER ... OWNER TO receipt_index` statements succeed precisely because `db-init` pre-created that role.
- `--no-acl` would drop the column-level grants the migrations issue, and with them every privilege the write and read logins have; the only ACLs in the dump target the three `receipt_index_dev_*` roles, which exist.

The dump also carries the `pg_trgm` extension and **both** `schema_migrations_*` tables at their source versions (public `1`, receipt `7` as of 2026-08-01), which is what makes the next step a no-op rather than a re-run.

```bash
make migrate-up
```

**Expect "no change".** If it applies anything, that is a genuine post-v7 migration added in the repo since the laptop last migrated — which is the correct ordering for it to be applied in.

Re-run the Gate C queries: same expected versions, `dirty = f`.

Last, give every restored statement a fresh place in the statement change feed:

```bash
docker compose -f deploy/docker-compose.yml run --rm --entrypoint receipt-index scheduler \
    statements republish --all --yes
```

A client that reads the statement change feed, such as a ledger, keeps a cursor: the last place in the feed it has read. A restored statement's place can sit below that cursor, so the client would never see it again. Republishing gives each statement a fresh place past every cursor, with its revision and content unchanged; the client sees each one once more. It writes no revision. With `serve` running or not: each statement holds the feed's lock only for its own short transaction. It is safe to run again, so a run cut short is simply repeated. See [`statements republish`](cli-reference.md#republish). A database with no statements prints `Republished 0 statements.`

### 6.5 Files

```bash
# On the laptop — -c compares by checksum, not size+mtime
rsync -av -c --info=progress2 \
    /path/to/receipt-index/data/receipts/ \
    receipt-server:receipt-index/data/receipts/

# Counts must match
find /path/to/receipt-index/data/receipts -type f | wc -l   # laptop
ssh receipt-server 'find ~/receipt-index/data/receipts -type f | wc -l'             # server
```

Then on the server:

```bash
chown -R 1000:1000 data/receipts      # sudo if not your uid
```

On [rootless Docker](#rootless-docker), hand `data/receipts` to your host user before the rsync above, and use the container form of this `chown` after it.

The database stores paths **relative to the store root**, so the tree transplants with no database rewriting.

### 6.6 Verification queries

Run these **as the application's login over the app DSN** — that is, inside the container, using `$DATABASE_URL`. Running them as the superuser would pass even when the application is locked out by ownership or grants, which is the exact failure class these are here to catch.

```bash
docker compose -f deploy/docker-compose.yml run --rm --entrypoint sh scheduler -c 'psql "$DATABASE_URL"'
```

**1. Distinct `source_id` union — the strongest single number.** Must equal the value captured in 6.2:

```sql
SELECT count(*) FROM (
    SELECT source_id FROM receipt.receipts
    UNION
    SELECT source_id FROM receipt.ingest_log
) AS known;
```

**2. Per-table counts** — compare against the laptop:

```sql
SELECT 'receipts' AS relation, count(*) FROM receipt.receipts
UNION ALL
SELECT 'ingest_log', count(*) FROM receipt.ingest_log;
```

**3. Per-status `ingest_log` breakdown — RECORD THIS. It is the monitoring baseline** for [section 7](#7-weekly-monitoring):

```sql
SELECT status, count(*) FROM receipt.ingest_log GROUP BY status ORDER BY status;
```

> `receipts` ≫ `ingest_log` is **expected**, not a defect: receipts ingested before the dead-letter log existed have no log rows at all. Do not "fix" it.

**4. Schema integrity** — a partially-errored restore can leave the counts right and the indexes silently missing:

```sql
SELECT extname, extversion FROM pg_extension WHERE extname = 'pg_trgm';

SELECT indexname FROM pg_indexes
WHERE schemaname = 'receipt' AND indexname = 'idx_receipts_vendor';
```

Both must return exactly one row (`idx_receipts_vendor` is the GIN trigram index on `vendor` that every `search --vendor` depends on).

**5. Referential file check** — every `pdf_path` resolves to a real file. Run it in the container, where the store is mounted:

```bash
docker compose -f deploy/docker-compose.yml run --rm --entrypoint sh scheduler -c '
    psql "$DATABASE_URL" -At -c "SELECT pdf_path FROM receipt.receipts" \
    | while IFS= read -r p; do
          [ -f "/app/data/receipts/$p" ] || echo "MISSING $p"
      done | tee /tmp/missing.txt | wc -l'
```

**Must be `0`.** Orphans (files with no row) are counted separately and are tolerable:

```bash
docker compose -f deploy/docker-compose.yml run --rm --entrypoint sh scheduler -c '
    psql "$DATABASE_URL" -At -c "SELECT pdf_path FROM receipt.receipts" | sort > /tmp/db.txt
    ( cd /app/data/receipts && find . -path ./originals -prune -o -type f ! -name ".put.*.tmp" -print | sed "s|^\./||" ) | sort > /tmp/fs.txt
    echo "orphan files: $(comm -13 /tmp/db.txt /tmp/fs.txt | wc -l)"'
```

The count leaves out temp files, and `originals/`, whose files aren't renditions and so never appear in `pdf_path`. The store writes each file to a `.put.<random>.tmp` name in its folder and links it into place, so a temp file is left behind only when an ingest is killed mid-write. Nothing references one, and the Dropbox mirror skips them. Delete any older than an hour, when no write can still be using it:

```bash
docker compose -f deploy/docker-compose.yml run --rm --entrypoint sh scheduler -c '
    find /app/data/receipts -name ".put.*.tmp" -mmin +60 -print -delete'
```

**6. First-cycle duplicate check** — run after Gate G's first automatic ticks. Duplicates cannot appear as double rows (`uq_receipts_source_id` forbids it); they appear as *fresh log rows for old items*. Substitute the cutover timestamp:

```sql
SELECT count(*)
FROM receipt.ingest_log l
JOIN receipt.receipts r ON r.source_id = l.source_id
WHERE l.created_at > TIMESTAMPTZ '2026-08-01 00:00:00+00'   -- cutover mark
  AND r.created_at < TIMESTAMPTZ '2026-08-01 00:00:00+00';
```

**Must be `0`.**

**7. End-to-end, from the laptop** — a known historical receipt is searchable and viewable through the SSH wrapper. That wrapper, `scripts/receipt-search`, was retired later; use the commands in [section 9](#9-searching-the-index) instead:

```bash
scripts/receipt-search search --vendor "Acme Parking (U.S.), LLC"
scripts/receipt-search show <one-of-those-ids>
```

### 6.7 Finish

Proceed to Gate F (Dropbox bulk mirror, count-verified) and only then Gate G. Do not start the scheduler earlier: bringing it up activates *all five* cron lines at once — ingest, both mirrors, and the nightly and monthly backups. If you need the scheduler running with the mirror still off, comment out the two `rclone` lines in `deploy/crontab` locally (leave the edit uncommitted) and restore them after Gate F.

### 6.8 Abort criterion

**The point of no return is the first server cycle that ingests genuinely new mail.**

Before that point — rollback:

```bash
docker compose -f deploy/docker-compose.yml stop scheduler
# drop + recreate the database exactly as in 6.3, then re-restore
# from the SAME retained dump file (6.4). Never take a fresh dump.
```

Then restore the laptop's `.env` / `receipt-index.yaml` from their `.retired-*` names.

After that point, the laptop database is stale: recovery is a *reverse cutover* (dump the server, restore to the laptop), not a rollback. The Dropbox mirror is additive and needs no unwinding in either case.

### 6.9 Retiring the dev PostgreSQL

Keep the dev cluster's `receipt_index` database until the server has earned it. Explicit criterion — **7 consecutive days** of:

- zero growth in `failed` and `skipped` `ingest_log` counts beyond the baseline,
- no supercronic falling-behind warnings,
- Dropbox/server file-count parity holding.

Then, and only then:

```bash
# The ONLY irreversible step in this plan. Take a final dump first.
pg_dump --format=custom --file=~/receipt-index-final-$(date +%Y%m%d).dump \
    "postgresql://receipt_index@localhost:5435/receipt_index"
# Store it somewhere durable, verify it is non-empty, and only then:
psql -p 5435 -c 'DROP DATABASE receipt_index;'
```

---

## 7. Weekly monitoring

Solo-operator routine. Five minutes, once a week.

### 7.1 Per-status `ingest_log` breakdown vs. the recorded baseline

The important one, and the reason it is not just `receipt-index failures`:

**`receipt-index failures` filters `status = 'failed'` only.** A receipt the LLM scored below the confidence threshold is logged as **`skipped`**, the cycle exits **0**, nothing appears in `failures` — and the item is dead-lettered forever, because idempotency counts `ingest_log` rows regardless of status. That is the silent half of the data-loss surface, and it has real precedent in this project (the `amount: 0` saga; payment confirmations not recognized as receipts).

```bash
docker compose -f deploy/docker-compose.yml exec scheduler sh -c '
    psql "$RECEIPT_INDEX_READ_DATABASE_URL" -c "SELECT status, count(*) FROM receipt.ingest_log
                             GROUP BY status ORDER BY status;"'
```

Compare all three numbers against the Gate E baseline. `success` growing is normal. **`skipped` or `failed` growing needs eyeballs:**

```bash
docker compose -f deploy/docker-compose.yml exec scheduler sh -c '
    psql "$RECEIPT_INDEX_READ_DATABASE_URL" -c "
        SELECT created_at, source_type, source_id, email_sender, email_subject, error_message
        FROM receipt.ingest_log
        WHERE status = '\''skipped'\''
          AND created_at > NOW() - INTERVAL '\''8 days'\''
        ORDER BY created_at DESC;"'
```

Read the senders and subjects. A genuine non-receipt is fine. A real receipt in that list means the extraction threshold or prompt needs work, and it is recovered with `receipt-index retry` (see [section 8.2](#82-dlq-recovery)).

Swap `'skipped'` for `'failed'` for the failure side, where `error_message` is populated. The counts are of records, not items: an item that failed and was retried has a record for each attempt.

The same lists, one line per item, come from the CLI:

```bash
docker compose -f deploy/docker-compose.yml exec scheduler \
    receipt-index failures --status skipped --since <date a week ago>
docker compose -f deploy/docker-compose.yml exec scheduler \
    receipt-index failures --status terminal
```

`--status retrying` lists failures still waiting for an automatic retry. Those clear themselves; `terminal` ones don't.

### 7.2 Log scan

```bash
docker compose -f deploy/docker-compose.yml logs --since 168h scheduler \
    | grep -Ei 'level=error|job failed|behind|Traceback'
```

Grep for the exact strings recorded during Gate G; the pattern above is the broad net.

After the cutover to `serve` ([8.9](#89-cutover-to-serve)), ingest logs to the `ingest` service, so scan both. The two notes below are about the cron ingest and no longer apply then; look instead for `Watchdog:` lines, each one a restart of `serve` (see [Troubleshooting](troubleshooting.md#the-watchdog-restarted-serve)):

```bash
docker compose -f deploy/docker-compose.yml logs --since 168h ingest \
    | grep -Ei 'level=error|watchdog|Traceback'
```

Before the cutover, two things to know:

- **One failed ingest tick immediately after every reboot is expected.** Container restart policies do not honour `depends_on` health ordering, so the scheduler can fire its first tick while Postgres is still starting. The run aborts on connection failure *before* any item is processed, so it writes no `ingest_log` rows and dead-letters nothing; the next tick self-heals. A *second* consecutive failure is not expected.
- **Falling-behind warnings** mean a cycle outran its 15-minute interval. supercronic's no-overlap guarantee holds (it will not start an overlapping run), so nothing is corrupted — but this is the early-warning signal for the O(N) mailbox enumeration issue, and the cue to revisit the cadence.

### 7.3 Dropbox freshness

From any device, no SSH: check the newest file under `receipt-index/receipts` in Dropbox. This is the free end-to-end delivery check — it exercises ingest, rendering, the store, and the mirror in one look.

Read it correctly: a fresh file **confirms** delivery. The *absence* of new files is not a health signal, because it is the normal state during a quiet week. Only chase it when you know receipts arrived in the window.

Also glance at `receipt-index/backups`: seven nightly files with day-of-week names (`receipt_index-<1..7>.dump`), the newest dated last night, and up to twelve monthly ones (`receipt_index-month-<01..12>.dump`), the newest dated the 1st of this month. supercronic doesn't retry a missed run, so if the scheduler was stopped or the dump failed on the 1st, that month's file is old or missing until next year: take one by hand with `docker compose -f deploy/docker-compose.yml exec scheduler /app/backup.sh monthly` while the scheduler runs (with it stopped, use the form in [8.6](#86-with-the-scheduler-stopped)). Don't start one from 03:47 UTC on the 1st until the scheduled monthly dump finishes: both would write the same file.

### 7.4 Disk

```bash
df -h /
du -sh ~/receipt-index/data/*
```

Container logs are capped (10 MB × 7 files per service) and the backup directory is bounded at nineteen dumps (seven by day of week, twelve by month), so growth should be dominated by the receipt tree and pgdata.

### 7.5 The monitor

After the cutover to `serve`, the external monitor ([8.9](#89-cutover-to-serve) step 3) pages you when pings stop or a failure ping arrives, instead of waiting for this weekly check. Glance at its history here too, and run `docker compose -f deploy/docker-compose.yml exec ingest receipt-index status`.

---

## 8. Routine operations

### 8.1 Upgrade

The first upgrade to a release that reads `.env.db` needs that file before `up -d`: follow [8.5](#85-split-the-owner-credentials-out-of-env) instead of this section, once. The first upgrade to the release that brings the provenance schema (receipt migrations 000017 and 000018) needs one more step after `up -d`: [8.7](#87-recording-renditions-after-the-provenance-schema). If ingest and the schedule must stay off, change the commands below as [8.6](#86-with-the-scheduler-stopped) says.

These commands are for a server that has made the cutover to `serve` ([8.9](#89-cutover-to-serve)). The upgrade that makes the cutover is 8.9 step 1, which has the cron-era form. A server that hasn't made the cutover yet, or has stayed on cron after a rollback, uses that form of 8.9 step 1 for every upgrade: its compose file has no `ingest` service. First check that the clone is on its branch. After a [rollback](#89-cutover-to-serve) it is on a detached commit, where `git pull` fails and returning to the branch starts `serve` again, so a detached clone follows the routes forward in 8.9 Rollback instead of this section:

```bash
cd ~/receipt-index
git symbolic-ref -q --short HEAD || echo "DETACHED: stop here and see 8.9 Rollback"
```

It prints the branch name. Only then run the upgrade:

```bash
cd ~/receipt-index
git pull
docker compose -f deploy/docker-compose.yml build

# Stop serve and the scheduler BEFORE the migrations and `up -d`.
# `stop ingest` lets serve finish the item in hand (its stop_grace_period is
# 21 minutes; it normally takes seconds), so no item runs while the schema
# changes. Before stopping the scheduler, check that no ad-hoc receipt-index
# command that writes (a backfill, a retry, an unlink, an edit) is running in
# it: stopping the container would kill it mid-item. A read-only one, such as
# an MCP session or a search, is safe to cut. The check looks for the command
# name right after `receipt-index`, so it misses a command run with a global
# option first (`receipt-index --config ... backfill`). The image has no
# pgrep, so the check reads each process's command line from /proc and prints
# `idle` only when the exec ran and found none. `NOT idle` means one is running (let it finish) or the check
# didn't run at all: a stopped container or a failed exec never reads as idle.
# If `ps` shows the scheduler isn't running, there is nothing to wait for. The
# `[b]` keeps grep from matching the shell that runs it.
docker compose -f deploy/docker-compose.yml exec -T scheduler sh -c 'grep -lsaE "[b]in/receipt-index.(ingest|backfill|unlink|link|duplicates|reextract|retry|edit|refund|store)" /proc/[0-9]*/cmdline; echo "check-exit=$?"' </dev/null | grep -qx 'check-exit=1' && echo idle || echo "NOT idle"
```

Repeat it until it prints `idle`, or until `ps` shows the scheduler isn't running. Then:

```bash
docker compose -f deploy/docker-compose.yml stop ingest scheduler

# Migrations before the new code runs (the db service stays up throughout)
make migrate-up && docker compose -f deploy/docker-compose.yml up -d
```

A minute or two later, `ps` shows `ingest` as `(healthy)` and `status --check` prints `ok`:

```bash
docker compose -f deploy/docker-compose.yml ps
docker compose -f deploy/docker-compose.yml logs --since 5m ingest scheduler
docker compose -f deploy/docker-compose.yml exec -T ingest receipt-index status --check </dev/null
```

Rebuild the image on **every** `playwright` version bump — the browser build is pinned per Playwright release, and a mismatch between the pip package and the baked browser breaks HTML rendering (and therefore dead-letters receipts).

After an upgrade that touched the renderer, the Dockerfile, or the config, re-run Gates A–D before walking away. After an upgrade that changed the MCP tools, restart each MCP client ([section 10](#10-read-only-mcp-server)).

**The release with receipt migration 000025 (line items)** needs no extra step. From then on, new receipts have the items they list read and stored; this release has no command that shows them yet. Its prompt is new too, so every receipt already in the index counts as out of date for `reextract`. Nothing is re-read on its own, but a run with `--all` would select the whole catalogue. Try `--dry-run` first. Until ten runs have used the new prompt, its estimate comes from receipts read without items, so it is a little low.

To go back to the release before it, in this order:

1. Stop `ingest` and `scheduler`, with the idle check, as above. The new release fails on the old schema.
2. Still on the release you are leaving, which has the migration's down file, take the receipt directory to version 24: `goto 24`, as [8.7](#87-recording-renditions-after-the-provenance-schema) shows. This drops every stored item.
3. Check out the previous release, `build`, then `up -d`. Where the scheduler must stay off, start the stack as [8.6](#86-with-the-scheduler-stopped) says instead, and skip the idle check in step 1.

To upgrade again later, run `git switch main` first, then 8.1 from the start. Its first check prints `DETACHED` until you do; the routes in 8.9 are for a cutover rollback, not this one.

The extraction history keeps what each run read, but upgrading again doesn't put the items back. Those receipts also count as up to date, since the history says they were read with this prompt, so only `reextract --force` reads them again.

### 8.2 DLQ recovery

A failed item is retried automatically: a transient failure (the LLM overloaded or rate-limited, a network error) after 30 seconds to 15 minutes without using up an attempt, a content failure after 5 and then 30 minutes. The third content failure is **terminal**, and a skipped item (judged not a receipt) is never retried automatically. See [Retries](cli-reference.md#retries) in the CLI reference. Terminal and skipped items stay where they are until they are requeued by hand with `receipt-index retry`. Nothing in `ingest_log` is ever deleted: a requeue adds a `queued` record, and the next `ingest` runs the item again.

Two things happen on their own after the upgrade that adds retries. Items whose processing started but never finished (the run stopped mid-item; the old `ingest` logged a warning about them) are picked up by the next `ingest`: each is recorded as a failure that uses up an attempt, then retried, up to three paid attempts. Failures recorded before the upgrade are not retried until you requeue them. When a retry succeeds over a failure that had already stored a PDF, the old file is left behind and logged; `receipt-index failures --orphans` lists such files.

Only requeue for **environmental** causes: a rendering gap, a permissions problem, a corrupted credential, a bug since fixed. Content failures (the LLM genuinely cannot read the document) will simply fail again, and re-running them costs Anthropic spend for nothing.

1. **Fix the cause first.** Re-run the relevant gate to prove it.

2. **Preview.** `retry` writes nothing without `--yes`. Narrow it by error text, class, date, source or source ID; it refuses a selection that would match every failure unless `--all` is given:

   ```bash
   docker compose -f deploy/docker-compose.yml exec scheduler \
       receipt-index retry --since 2026-08-01 --error-like "<the environmental error substring>"
   ```

   The preview lists each matching item, its error class and attempt. It also lists any **orphaned PDF** for those items, a file stored before a failed database write, which would leave a duplicate PDF once the retry succeeds. Remove an orphan by hand if it's listed; `retry` never deletes files. For failures recorded before files were tracked, it says how many it couldn't check. For those, look for a plausibly-matching file under the receipt's year and month (receipts stored before the `renditions/` layout are under `data/receipts/<YYYY>/<MM>/`):

   ```bash
   ls -l data/receipts/renditions/<YYYY>/<MM>/
   ```

3. **Requeue exactly those.** Run the same command with `--yes`. It lists what it requeued and records the request in `receipt.retry_requests`:

   ```bash
   docker compose -f deploy/docker-compose.yml exec scheduler \
       receipt-index retry --since 2026-08-01 --error-like "<the environmental error substring>" --yes
   ```

   After an LLM outage, `--transient` selects every failure classed as transient. Use `--status skipped` for skipped items that should have been recognized as receipts.

4. **The next scheduled cycle runs them.** Run `receipt-index ingest` by hand to run them at once. After the cutover to `serve` ([8.9](#89-cutover-to-serve)), its retry job runs them within a minute, and a one-shot `ingest` exits 3, because `serve` holds the sources; a few minutes later, read `docker compose -f deploy/docker-compose.yml logs --since 10m ingest` instead. Watch it, then re-check with `receipt-index failures --status queued` (should be empty) and the per-status breakdown. Each requeue is on record:

   ```bash
   docker compose -f deploy/docker-compose.yml exec scheduler sh -c '
       psql "$RECEIPT_INDEX_READ_DATABASE_URL" -c "
           SELECT requested_at, requested_by, filters, matched, requeued
           FROM receipt.retry_requests ORDER BY requested_at DESC LIMIT 10;"'
   ```

### 8.3 Disaster recovery from Dropbox

The full-loss story: the server is gone and Dropbox holds everything — the nightly and monthly dumps under `receipt-index/backups` and the complete receipt tree under `receipt-index/receipts`.

1. Rebuild the host per [section 2](#2-server-prerequisites), then provision per [section 3](#3-provisioning) (clone, `.env` and `.env.db` from 1Password, directories with uid 1000, rclone config). A single `.env` saved before [8.5](#85-split-the-owner-credentials-out-of-env) still holds the owner's lines: split it with 8.5 steps 2 and 3 first.

2. Check that `.env.db` sets all three login passwords, as in [4.2](#42-start-only-the-database). Roles are cluster-level and `pg_dump` doesn't carry them, so the logins come back only from `db-init`, which reads the passwords from `.env.db`. An env file saved before [8.4](#84-separate-database-logins) lacks `RECEIPT_INDEX_WRITE_PASSWORD` and `RECEIPT_INDEX_READ_PASSWORD`: add them from 1Password, or generate new ones and put the same values in the URLs that use them, before going on.

   ```bash
   grep -c -E '^RECEIPT_INDEX_(|WRITE_|READ_)PASSWORD=.' .env.db   # must print 3
   ```

   Then `docker compose -f deploy/docker-compose.yml build && docker compose -f deploy/docker-compose.yml up -d db`. First boot of the empty volume runs `db-init`, creating the `receipt_index` owner role, the write and read logins and the grant-target roles — this must happen **before** the restore, or the dump's `OWNER TO` statements fail and the app is locked out.

3. Pull both trees back:

   ```bash
   docker compose -f deploy/docker-compose.yml run --rm --entrypoint rclone scheduler \
       copy dropbox:receipt-index/backups /app/data/backups \
       --config /app/.rclone/rclone.conf -v

   docker compose -f deploy/docker-compose.yml run --rm --entrypoint rclone scheduler \
       copy dropbox:receipt-index/receipts /app/data/receipts \
       --config /app/.rclone/rclone.conf -v

   ls -l data/backups/          # pick the newest receipt_index-<dow>.dump (or a monthly one, below)
   chown -R 1000:1000 data      # sudo if not your uid
   ```

   On [rootless Docker](#rootless-docker), run this `chown` in the container form.

4. Restore into the fresh, empty database — again **without** `--no-owner` and **without** `--no-acl`:

   ```bash
   docker compose -f deploy/docker-compose.yml cp \
       data/backups/receipt_index-<dow>.dump db:/tmp/restore.dump
   docker compose -f deploy/docker-compose.yml exec db sh -c '
       pg_restore --exit-on-error --verbose \
           --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" /tmp/restore.dump'
   make migrate-up      # no-op, or applies a delta newer than the dump
   ```

   **Restoring from a monthly dump.** Use one when no nightly dump will do: they are all damaged, or the problem you're recovering from was noticed more than seven days late, so every nightly dump already holds it. The steps are the same, with `data/backups/receipt_index-month-<MM>.dump` in the `cp` line. The monthly dump runs at 03:47 UTC on the 1st, and `<MM>` is the month it ran in, not the month it covers: a scheduled `receipt_index-month-11.dump` holds the database as of 03:47 UTC on 1 November, so it covers October. A monthly run by hand later in the month replaces it ([8.6](#86-with-the-scheduler-stopped)), so check the file's date with `ls -l` before restoring. Everything recorded after that dump is lost, not only one day: messages still in the mailbox are ingested again on the next cycles, as in step 6, but anything no longer there, and any edits made by hand since, have to be redone.

5. Run the checks in [8.4](#84-separate-database-logins) step 7 and Gate B step 5: each URL connects as its login, the scheduler holds no owner credential, a backup runs as the read login, and the MCP check passes if the MCP server is set up.

6. Re-run Gates A–D and the verification queries in [6.6](#66-verification-queries), then Gate G. After a nightly restore, expect to lose at most one day of ingest (the window between the last nightly dump and the loss); those messages are still in the mailbox and will be re-ingested on the next cycles, since their `source_id`s went down with the database.

7. Last, give every restored statement a fresh place in the statement change feed:

   ```bash
   docker compose -f deploy/docker-compose.yml run --rm --entrypoint receipt-index scheduler \
       statements republish --all --yes
   ```

   A client that reads the statement change feed, such as a ledger, keeps a cursor: the last place in the feed it has read. A restored statement's place can sit below that cursor, so the client would never see it again. Republishing gives each statement a fresh place past every cursor, with its revision and content unchanged; the client sees each one once more. It writes no revision. With `serve` running or not: each statement holds the feed's lock only for its own short transaction. It is safe to run again, so a run cut short is simply repeated. See [`statements republish`](cli-reference.md#republish).

### 8.4 Separate database logins

The application, the backups and the MCP server each log in with only the privileges they need, at the three levels of the [Database Standards](https://github.com/rmorison/engineering-standards/blob/main/code/database-standards.md):

| Level | Login | Used by | Gets its access from |
|---|---|---|---|
| `_all` | `receipt_index` | migrations (`MIGRATION_DATABASE_URL`) | owns every object |
| `_write` | `receipt_index_write` | the application (`DATABASE_URL`) | membership of `receipt_index_dev_write` |
| `_read` | `receipt_index_read` | the nightly backup and forensic queries (`RECEIPT_INDEX_READ_DATABASE_URL`), the MCP server (`RECEIPT_INDEX_MCP_DATABASE_URL`) | membership of `receipt_index_dev_read` |

Because the application doesn't own the tables, the migrations' column-level grants bind it, and it can't drop or disable the triggers that keep the extraction history append-only. Only the owner can, and only migrations log in as the owner.

**Known deviation from the standard.** The grant-target roles keep `_dev_` in their names (`receipt_index_dev_write`, not `receipt_index_prod_write`). The names are historical: every migration grants to them by name, so renaming them would be a migration change for no gain. The logins carry no environment in their names, to match `receipt_index`.

**Every new table needs a `SELECT` grant to `receipt_index_dev_read`.** The nightly backup runs as the read login, and `pg_dump` stops at the first table it can't read. A missing grant shows only as a failed backup in the scheduler's log.

A server provisioned with this version of `db-init` ([4.2](#42-start-only-the-database)) has these logins from first boot. A server provisioned earlier, where the application still logs in as `receipt_index`, switches once with the steps below. Nothing in the repository changes this by itself. Each step can run while the scheduler runs, apart from step 6, which recreates it between ingest cycles. If the scheduler is stopped and the schedule must stay off, change steps 6 and 7 and the rollback as [8.6](#86-with-the-scheduler-stopped) says.

**1. Check who owns the migration version tables.** Migration 000014 grants on them, and only their owner can:

```bash
docker compose -f deploy/docker-compose.yml exec db sh -c '
    psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -c "
        SELECT tablename, tableowner FROM pg_tables
         WHERE tablename LIKE '\''schema_migrations_%'\'' ORDER BY 1;"'
```

**Pass:** both rows show `receipt_index`. If one doesn't, hand it over before migrating, then re-run the check:

```bash
docker compose -f deploy/docker-compose.yml exec db sh -c '
    psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -c "
        ALTER TABLE public.schema_migrations_public OWNER TO receipt_index;
        ALTER TABLE public.schema_migrations_receipt OWNER TO receipt_index;"'
```

**2. Migrate.** `make migrate-up`, as in [4.3](#43-apply-migrations--an-explicit-deploy-step). It brings in migration 000014, which lets `receipt_index_dev_read` read the two version tables and takes back an `UPDATE` grant on `receipt.ingest_log` that no code used.

**3. Generate two passwords,** one per login, and store each in 1Password:

```bash
openssl rand -hex 24
```

**4. Create the logins.** Open psql in the db container as the superuser:

```bash
docker compose -f deploy/docker-compose.yml exec db sh -c 'psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB"'
```

Run these, and type each password at its `\password` prompt, so it never appears in a command line or the shell history. Each `CREATE ROLE` runs only when the role doesn't exist yet, and the rest can be repeated, so after a partial failure run the whole block again:

```sql
SELECT 'CREATE ROLE receipt_index_write LOGIN'
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'receipt_index_write')
\gexec
GRANT receipt_index_dev_write TO receipt_index_write;
GRANT CONNECT ON DATABASE :"DBNAME" TO receipt_index_write;
\password receipt_index_write

SELECT 'CREATE ROLE receipt_index_read LOGIN'
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'receipt_index_read')
\gexec
GRANT receipt_index_dev_read TO receipt_index_read;
GRANT CONNECT ON DATABASE :"DBNAME" TO receipt_index_read;
\password receipt_index_read

SELECT r.rolname, r.rolsuper, array_agg(g.rolname) AS member_of
  FROM pg_roles r
  JOIN pg_auth_members m ON m.member = r.oid
  JOIN pg_roles g ON g.oid = m.roleid
 WHERE r.rolname IN ('receipt_index_write', 'receipt_index_read')
 GROUP BY r.rolname, r.rolsuper ORDER BY 1;
\q
```

**Pass:** two rows, `receipt_index_read | f | {receipt_index_dev_read}` and `receipt_index_write | f | {receipt_index_dev_write}`. Each login is a member of its one role and nothing else.

**5. Set the two passwords and the three URLs** in an editor. Which file each goes in depends on whether this server has already split its env files ([8.5](#85-split-the-owner-credentials-out-of-env)):

```bash
test -e .env.db && echo split || echo "one file"
```

First keep a copy of `.env`, for rollback: it holds the current `DATABASE_URL` line. No service reads `.env.pre-logins`, and `.env.*` is git-ignored. `cp -p` keeps the file's mode, and `-n` never overwrites an earlier copy:

```bash
test ! -e .env.pre-logins && cp -pn .env .env.pre-logins && echo copied
```

**Pass:** `copied`. If `.env.pre-logins` already exists, an earlier run made it before editing `.env`. Keep it.

The two password lines:

```bash
RECEIPT_INDEX_WRITE_PASSWORD=<write password>
RECEIPT_INDEX_READ_PASSWORD=<read password>
```

The three URL lines:

```bash
DATABASE_URL=postgresql://receipt_index_write:<write password>@db:5432/receipt_index  # pragma: allowlist secret
RECEIPT_INDEX_READ_DATABASE_URL=postgresql://receipt_index_read:<read password>@db:5432/receipt_index  # pragma: allowlist secret
RECEIPT_INDEX_MCP_DATABASE_URL=postgresql://receipt_index_read:<read password>@db:5432/receipt_index  # pragma: allowlist secret
```

- **`one file`**, the usual case, since 8.5 runs after this section: all five lines go in `.env`, and the new `DATABASE_URL` replaces the current one. Leave `RECEIPT_INDEX_PASSWORD` and `MIGRATION_DATABASE_URL` in `.env` as they are: migrations still run as the owner. 8.5 later moves the owner's lines and the two passwords into `.env.db`.
- **`split`**: the two password lines go in `.env.db`, and the three URL lines in `.env`, where the new `DATABASE_URL` replaces the current one. `RECEIPT_INDEX_PASSWORD` and `MIGRATION_DATABASE_URL` stay in `.env.db`.

In either case, don't keep the old `DATABASE_URL` as a comment: the copy holds it, and 8.5 step 3 checks that `.env` has no owner URL, in a comment or not.

Use your `POSTGRES_DB` as the database name if it isn't `receipt_index`. The service doesn't read the two password variables; `db-init` does, on a disaster-recovery rebuild ([8.3](#83-disaster-recovery-from-dropbox)). Then check for expansion warnings, as in [3.3](#33-the--in-secrets-hazard--read-before-pasting-a-password):

```bash
docker compose -f deploy/docker-compose.yml config --quiet
```

**6. Recreate the scheduler** between ingest cycles. Compose reads `env_file` only when it creates a container. When step 5 changed a file `db` reads (the single `.env`, or `.env.db`), `up -d scheduler` recreates `db` too: Postgres restarts on the same volume, which takes seconds, and the scheduler waits for it to be healthy. Go on past the check only when it prints `idle`, as in [8.1](#81-upgrade):

```bash
docker compose -f deploy/docker-compose.yml exec -T scheduler sh -c 'grep -lsa "[r]eceipt-index.ingest" /proc/[0-9]*/cmdline; echo "check-exit=$?"' </dev/null | grep -qx 'check-exit=1' && echo idle || echo "NOT idle"
docker compose -f deploy/docker-compose.yml stop scheduler
docker compose -f deploy/docker-compose.yml up -d scheduler
```

**7. Verify.**

a. Each URL connects as its login:

```bash
docker compose -f deploy/docker-compose.yml exec scheduler sh -c '
    psql "$DATABASE_URL" -Atc "SELECT current_user"
    psql "$RECEIPT_INDEX_READ_DATABASE_URL" -Atc "SELECT current_user"
    psql "$RECEIPT_INDEX_MCP_DATABASE_URL" -Atc "SELECT current_user"'
```

**Pass:** `receipt_index_write`, `receipt_index_read`, `receipt_index_read`.

b. [Gate C](#gate-c--schema): the version query, now through the read login, and the application's search.

c. One supervised ingest. **Pass:** exit 0, and no `permission denied` in its output:

```bash
docker compose -f deploy/docker-compose.yml exec scheduler receipt-index ingest; echo "exit=$?"
```

d. A backup, by hand. It replaces today's dump with a fresh one. **Pass:** `backup: wrote /app/data/backups/receipt_index-<day>.dump (<size> bytes)`, with no `permission denied`:

```bash
docker compose -f deploy/docker-compose.yml exec scheduler /app/backup.sh
```

e. If the MCP server is set up, its check, [10.1](#101-one-time-setup) step 5.

f. The application can't switch off the history guard:

```bash
docker compose -f deploy/docker-compose.yml exec scheduler sh -c '
    psql "$DATABASE_URL" -c "ALTER TABLE receipt.extractions DISABLE TRIGGER trg_extractions_append_only"'
```

**Pass:** `ERROR:  must be owner of table extractions`.

**8. Retire the old MCP login.** If you set up the MCP server before this section existed, it logged in as `receipt_index_mcp`. Once check (e) passes on the read login, drop it in the psql session of step 4. `DROP ROLE` refuses while the role holds any privilege, so `DROP OWNED BY` goes first: it revokes every privilege the role holds in this database, its `CONNECT` included, and drops anything it owns (it should own nothing):

```sql
DROP OWNED BY receipt_index_mcp;
DROP ROLE receipt_index_mcp;
```

**9. Delete the copy** once every check in step 7 passes: `rm .env.pre-logins`.

**Rollback.** Put the old `DATABASE_URL` line back in `.env`, replacing the new one: copy it from `.env.pre-logins` in an editor. If the copy is gone, write it again as `DATABASE_URL=postgresql://receipt_index:<RECEIPT_INDEX_PASSWORD>@db:5432/receipt_index`, taking the password from `.env`, or from `.env.db` on a server that has split. The application logs in as `receipt_index` again, so an owner credential is back in the scheduler's environment, and the check in [8.5](#85-split-the-owner-credentials-out-of-env) step 6 names `DATABASE_URL` until you switch again. Recreate the scheduler as in step 6, and re-run Gate C's search check. Leave `RECEIPT_INDEX_READ_DATABASE_URL` set: backups as the read login don't depend on the application's login. To undo that too, remove the line and recreate the scheduler again, and backups go back to `DATABASE_URL`. `RECEIPT_INDEX_MCP_DATABASE_URL` stays on the read login: the MCP server never used the application's login. The logins and migration 000014 can stay. To remove `receipt_index_write` after a rollback, run `DROP OWNED BY` and `DROP ROLE` for it, as in step 8. Keep `receipt_index_read` while the backup or the MCP server uses it.

### 8.5 Split the owner credentials out of `.env`

A server provisioned with this version of [3.2](#32-create-env-and-envdb-at-the-clone-root) has two env files from the start. A server provisioned earlier keeps every variable in one `.env`, which both containers read, so the scheduler holds the owner's and the superuser's credentials. It moves over once, with the steps below. From this release, `deploy/docker-compose.yml` needs `.env.db`: without it, `docker compose config` and `up` fail with `env file ... not found` before touching a container.

**Precondition: [8.4](#84-separate-database-logins) is done,** so `DATABASE_URL` logs in as `receipt_index_write`. Otherwise `DATABASE_URL` is itself an owner credential and this split protects nothing. On a server still on the owner login, run 8.4 on the current checkout first, **before** `git pull` brings in this release: 8.4 step 6 recreates the scheduler, which needs `.env.db` once the new compose file is in place. Follow 8.4 from this guide as main has it, not from the copy in the server's checkout: an older copy's 8.4 step 5 keeps the old `DATABASE_URL` as a comment, which fails step 3 below, and has no 8.6. Read main's copy on GitHub, or with `git fetch && git show origin/main:docs/user/server-deployment.md | less`.

If the checkout predates 8.4 as well, it has neither 8.4's steps nor its migration. Go first to the last commit whose compose file doesn't need `.env.db`, which has both, and run 8.4 there. The `^1` is that commit, the parent of the merge that first required `.env.db`. `-m` makes `-S` compare each merge with its first parent:

```bash
cd ~/receipt-index
git fetch
git checkout "$(git log -m --first-parent --format=%H -S'../.env.db' origin/main -- deploy/docker-compose.yml | tail -1)^1" &&
    docker compose -f deploy/docker-compose.yml build
```

Then run 8.4, go back with `git checkout main`, and go on with step 1 below. Step 4's `git pull` brings in this release.

If the scheduler is stopped and the schedule must stay off, change steps 5 and 6 and the rollback as [8.6](#86-with-the-scheduler-stopped) says.

Steps 1 and 2 run once. If `.env.pre-split` or `.env.db` already exists, an earlier run got that far: don't run them again, since a second split of the already-split `.env` would replace both files with ones that hold no owner lines. Go on from step 3, or start over: `mv .env.pre-split .env && rm -f .env.db .env.new`, then step 1 again. The commands below refuse to overwrite either file, or a `.env.new` left by an interrupted run.

**1. Keep a copy** of the current file, for rollback. `cp -p` keeps its mode, `-n` never overwrites an earlier copy, and `.env.*` is git-ignored:

```bash
cd ~/receipt-index
test ! -e .env.pre-split && cp -pn .env .env.pre-split && echo copied
```

**Pass:** `copied`.

**2. Move the owner's lines** into `.env.db`. The subshell's `umask` creates both new files mode 600, `set -C` refuses to overwrite an existing `.env.db`, and `grep` writes the lines to files without printing them. The patterns also match a line written as `export NAME=` or indented:

```bash
(set -C; umask 077
 grep -E '^[[:space:]]*(export[[:space:]]+)?(POSTGRES_(USER|PASSWORD|DB)|RECEIPT_INDEX_(|WRITE_|READ_)PASSWORD|MIGRATION_DATABASE_URL)=' .env > .env.db &&
 grep -vE '^[[:space:]]*(export[[:space:]]+)?(POSTGRES_(USER|PASSWORD|DB)|RECEIPT_INDEX_(|WRITE_|READ_)PASSWORD|MIGRATION_DATABASE_URL)=' .env > .env.new &&
 mv .env.new .env)
```

**3. Check by count and by mode,** still printing no values:

```bash
grep -cE '^[[:space:]]*(export[[:space:]]+)?(POSTGRES_(USER|PASSWORD|DB)|RECEIPT_INDEX_(|WRITE_|READ_)PASSWORD|MIGRATION_DATABASE_URL)=' .env.db   # must print 7
grep -cE '^[[:space:]]*(export[[:space:]]+)?(POSTGRES_(USER|PASSWORD|DB)|RECEIPT_INDEX_(|WRITE_|READ_)PASSWORD|MIGRATION_DATABASE_URL)=' .env      # must print 0
grep -cE '^[[:space:]]*(export[[:space:]]+)?DATABASE_URL=' .env   # must print 1
grep -cE '://(receipt_index|postgres)[:@]' .env                   # must print 0
stat -c '%a %n' .env .env.db                                      # both 600
```

The fourth count reads comment lines too. If it isn't 0, `.env` still holds an owner URL, perhaps in a comment: delete that line in an editor. Compose ignores comments, so a comment never reached the container, but `.env` should hold no owner password at all. [8.4](#84-separate-database-logins) keeps its rollback copy in `.env.pre-logins`, not in a comment, so a server that followed 8.4 prints 0 here.

If `.env.db` holds fewer than 7 lines, `.env` lacked one of them: a server provisioned before 8.4 may lack the two login passwords; add them to `.env.db` from 1Password, as 8.3 step 2 says. Store `.env.db` in 1Password next to `.env`.

**4. Pull and check the compose file:**

```bash
git pull
docker compose -f deploy/docker-compose.yml build
docker compose -f deploy/docker-compose.yml config --quiet   # must print nothing
```

**5. Recreate both containers between ingest cycles.** `db`'s environment changed, so `up -d` recreates it as well as the scheduler: Postgres restarts on the same volume, which takes seconds. Stop the scheduler first, as in [8.1](#81-upgrade), so no cycle runs while the database restarts. Go on past the check only when it prints `idle`:

```bash
docker compose -f deploy/docker-compose.yml exec -T scheduler sh -c 'grep -lsa "[r]eceipt-index.ingest" /proc/[0-9]*/cmdline; echo "check-exit=$?"' </dev/null | grep -qx 'check-exit=1' && echo idle || echo "NOT idle"
docker compose -f deploy/docker-compose.yml stop scheduler
make migrate-up      # "no change", or this release's migrations; it reads .env.db
docker compose -f deploy/docker-compose.yml up -d
```

`make migrate-up` succeeding shows the Makefile found `MIGRATION_DATABASE_URL` in `.env.db`.

**6. Verify.**

a. The scheduler's environment holds no owner or superuser credential. The command prints variable names, never values:

```bash
docker compose -f deploy/docker-compose.yml exec scheduler sh -c \
    'found=$( { env | cut -d= -f1 | grep -xE "MIGRATION_DATABASE_URL|POSTGRES_(USER|PASSWORD)|RECEIPT_INDEX_(|WRITE_|READ_)PASSWORD"; env | grep -E "://(receipt_index|postgres)[:@]" | cut -d= -f1; } | sort -u | tr "\n" " "); echo "owner credentials: ${found:-none}"'
```

**Pass:** exactly `owner credentials: none`.

b. [8.4](#84-separate-database-logins) step 7: each URL connects as its login, Gate C, one supervised ingest, a backup by hand, and the MCP check if the MCP server is set up.

**7. Delete the copy** once every check passes: `rm .env.pre-split`.

**Rollback.** Put the old file back and recreate the scheduler between ingest cycles, as in step 5:

```bash
cp -p .env.pre-split .env
docker compose -f deploy/docker-compose.yml exec -T scheduler sh -c 'grep -lsa "[r]eceipt-index.ingest" /proc/[0-9]*/cmdline; echo "check-exit=$?"' </dev/null | grep -qx 'check-exit=1' && echo idle || echo "NOT idle"
docker compose -f deploy/docker-compose.yml stop scheduler
docker compose -f deploy/docker-compose.yml up -d scheduler
```

The scheduler then holds the owner credentials again, as before this section, and `db` keeps reading `.env.db`. To also go back to the previous release, check out its commit and run `up -d`: its compose file reads the restored `.env` for both services, and `.env.db` is ignored.

### 8.6 With the scheduler stopped

Sometimes the schedule has to stay off, so the scheduler isn't running. After the cutover to `serve` ([8.9](#89-cutover-to-serve)) the schedule is only the Dropbox mirror and backup lines, and ingest is the separate `ingest` service, which keeps running unless you stop it too (for example until a backfill finishes). `up -d` and `up -d scheduler` would start supercronic, and the schedule with it, and `exec` needs a running container. To run [8.1](#81-upgrade), [8.4](#84-separate-database-logins) or [8.5](#85-split-the-owner-credentials-out-of-env) and leave the schedule off, change their commands like this:

- **Skip the idle check and `stop scheduler`.** Nothing runs in a stopped scheduler. After the cutover to `serve`, still run `docker compose -f deploy/docker-compose.yml stop ingest` before `make migrate-up`, so `serve` doesn't ingest while the schema changes; before the cutover there is no `ingest` service to stop.
- **Each `exec` becomes a one-off `run`.** The program goes in `--entrypoint` and its arguments after `scheduler`. A one-off container reads `.env` when it starts, so it sees an edit straight away, with no recreate:

  ```bash
  # exec scheduler receipt-index failures --status terminal
  docker compose -f deploy/docker-compose.yml run --rm -T --entrypoint receipt-index scheduler failures --status terminal
  # exec scheduler sh -c '...'     (8.4 step 7a and 7f, 8.5 step 6a)
  docker compose -f deploy/docker-compose.yml run --rm -T --entrypoint sh scheduler -c '...'
  # exec scheduler /app/backup.sh  (8.4 step 7d)
  docker compose -f deploy/docker-compose.yml run --rm -T --entrypoint /app/backup.sh scheduler
  ```

  [10.1](#101-one-time-setup) step 4 gives the same form for the MCP check.
- **`up -d` and `up -d scheduler` become `up -d db`, and after the cutover to `serve`, `up -d db ingest`.** It still recreates `db` when its env file changed (8.4 step 6, 8.5 step 5), starts `serve` again when named, and leaves the scheduler stopped. Leave `scheduler` out of the `logs` and `ps` checks. After the cutover, when ingest must stay off too, use `up -d db`: it leaves `ingest` stopped, and nothing ingests until you run `up -d ingest`.
- **No backup runs, nightly or monthly.** Both dumps are cron lines, so they stop with the scheduler, and supercronic doesn't run a missed one when it starts again. To take one by hand, as the read login like the scheduled ones, run the script in a one-off container. With no argument it writes today's day-of-week name; with `monthly` it writes this month's `receipt_index-month-<MM>.dump`, replacing the one already there:

  ```bash
  docker compose -f deploy/docker-compose.yml run --rm -T --entrypoint /app/backup.sh scheduler
  docker compose -f deploy/docker-compose.yml run --rm -T --entrypoint /app/backup.sh scheduler monthly
  ```

- **Copy a backup made by hand off the host yourself.** The sync cron lines don't run, so a dump made by hand, such as the one from 8.4 step 7d, stays in `data/backups` until the schedule starts. To copy it now:

  ```bash
  docker compose -f deploy/docker-compose.yml run --rm -T --entrypoint rclone scheduler \
      copy /app/data/backups dropbox:receipt-index/backups --exclude "*.tmp" \
      --config /app/.rclone/rclone.conf -v
  ```

When the schedule should start, `up -d` starts it, as in [Gate G](#gate-g--supervised-cycle-then-the-schedule) step 2.

### 8.7 Recording renditions after the provenance schema

Receipt migration 000017 adds the tables that record each stored file, its sha256 and where it lives, and 000018 gives every existing receipt a provenance record (its source item). New ingests write both themselves. The receipts stored before the upgrade still need their renditions recorded, once:

1. **Upgrade as in [8.1](#81-upgrade), with the scheduler stopped before `make migrate-up`.** 000018 runs once and records only the receipts that exist when it runs. A receipt the previous image ingests after it gets no provenance record, so `failures` and `retry` treat it as having none (it is never ingested twice: its `ingest_log` row prevents that).
2. **After `up -d`, try a dry run, then record:**

   ```bash
   docker compose -f deploy/docker-compose.yml exec -T scheduler receipt-index store backfill-hashes --dry-run
   docker compose -f deploy/docker-compose.yml exec -T scheduler receipt-index store backfill-hashes
   ```

   With the scheduler stopped, use the `run --rm -T --entrypoint receipt-index scheduler store backfill-hashes` form from [8.6](#86-with-the-scheduler-stopped). It runs as the application's login and reads the store under `data/receipts`. A catalogue of a few thousand receipts takes well under a minute. It prints how many renditions it recorded. A second run prints `Recorded 0 rendition(s)` and changes nothing.
3. **Exit 1** lists each receipt it couldn't record, by ID: a missing or unreadable file (restore it from the Dropbox mirror and run again), or a file path another receipt's record already holds (look at both receipts by hand). Every other receipt is recorded.
4. **Each existing receipt's `updated_at` changes once**, when its rendition is recorded. MCP clients that read `updated_at` see every receipt as changed on the upgrade day.

**If the previous image ingested after 000018 ran** (step 1 was missed), run 000018 again. It adds a record only for receipts that have none:

```bash
docker compose -f deploy/docker-compose.yml exec -T db sh -c \
    'psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB"' \
    < db/migrations/receipt/000018_backfill_provenance.up.sql
```

This check prints 0 when every receipt has one:

```bash
docker compose -f deploy/docker-compose.yml run --rm --entrypoint sh scheduler -c '
    psql "$RECEIPT_INDEX_READ_DATABASE_URL" -At -c "SELECT count(*) FROM receipt.receipts r
        WHERE NOT EXISTS (SELECT 1 FROM receipt.provenance p WHERE p.receipt_id = r.id)"'
```

**Rolling back.** Take the receipt directory back to version 16 with golang-migrate directly, from the clone root, on the release you are leaving:

```bash
MURL=$(grep '^MIGRATION_DATABASE_URL=' .env.db | cut -d= -f2-)
.bin/migrate -path db/migrations/receipt -database "${MURL}&x-migrations-table=schema_migrations_receipt" goto 16
unset MURL
```

**Don't use `make migrate-down` for this.** It also steps back the public directory, whose only migration creates `set_updated_at()`, the function every `updated_at` trigger runs.

000018's down removes only the provenance records it made. 000017's down drops the new tables, including the records ingest wrote after the upgrade. In this release, that loses nothing, because ingest still writes the same facts to `receipts`. From the release that keeps originals ([8.8](#88-keeping-originals)) on, it also drops the records of every kept original. Then check out the previous release and `up -d` it.

### 8.8 Keeping originals

From the release with receipt migration 000019, each email that becomes a receipt also has its original kept in the store: the message exactly as the mail server served it (`message.eml`) and each attachment, under `data/receipts/originals/YYYY/MM/<received date>__<source>__<hash>/`. The database records each file's sha256 and links it to the receipt's provenance record. A skipped email keeps nothing: it stays in the mailbox. A Drive item keeps nothing yet either. Its provenance record says its original is `pending`, and the Drive file stays where it is.

The upgrade is [8.1](#81-upgrade) with no extra step: 000019 only grants the application's login what it now writes. The store grows by about the size of each email receipt and its attachments. An attachment whose bytes the store already keeps, such as a vendor's terms and conditions, isn't written again, and neither is a second copy within one email. The exception is two emails that bring the same new bytes and are stored at the same moment: each keeps its own file, recorded as one stored file in two places.

**Rolling back** to the release before: `goto 18`, as in [8.7](#87-recording-renditions-after-the-provenance-schema), takes back 000019's grants. The kept files stay under `originals/` and their records stay in the database, so the earlier release ingests as before but keeps no new originals. Going back past 000017 drops those records too. The files stay on disk, but nothing then links them to a receipt.

### 8.9 Cutover to `serve`

From this release, ingest runs all the time in the `ingest` service (`receipt-index serve`) instead of every 15 minutes from cron. `serve` watches IMAP sources with IDLE, polls Drive, runs due retries every minute and writes a heartbeat that its healthcheck reads. An external monitor then tells you when it stops. The steps run in this order. Do each one fully before the next.

**Before you start.** These rollout steps should already be done:

- The cron ingest has run the incremental release (sync state and retries) for a few days, and its runs read only new items.
- The historical failures have had their one retry by hand: `docker compose -f deploy/docker-compose.yml exec scheduler receipt-index retry --status failed --all --yes`.

**1. Deploy `serve` and remove the cron line, in one change.** This is the last upgrade in the cron-era form: the scheduler still runs the cron ingest until it stops, so wait for an idle moment first. Note the commit you're on, for the record:

```bash
cd ~/receipt-index
git rev-parse --short HEAD     # the release before the cutover
git pull
docker compose -f deploy/docker-compose.yml build

# Stop the scheduler between cron ingest runs, with no ad-hoc command that
# writes (a backfill, a retry, an unlink) running in it. Ticks land on
# :00/:15/:30/:45 and normally finish in well under a minute. `idle` means the
# exec ran and found none; `NOT idle` means one is running (wait a minute and
# check again) or the check didn't run. If `ps` shows the scheduler isn't
# running, there is nothing to wait for. The `[b]` keeps grep from matching
# itself.
docker compose -f deploy/docker-compose.yml exec -T scheduler sh -c 'grep -lsaE "[b]in/receipt-index.(ingest|backfill|unlink|link|duplicates|reextract|retry|edit|refund|store)" /proc/[0-9]*/cmdline; echo "check-exit=$?"' </dev/null | grep -qx 'check-exit=1' && echo idle || echo "NOT idle"
```

Repeat it until it prints `idle`, or until `ps` shows the scheduler isn't running. Then:

```bash
docker compose -f deploy/docker-compose.yml stop scheduler

make migrate-up && docker compose -f deploy/docker-compose.yml up -d
```

`up -d` starts the new `ingest` container and recreates the scheduler with the new crontab, which has no ingest line. Every source stays on `archive: false`: archiving is a later step. Your `deploy/receipt-index.yaml` needs no `ingest:` block (every key has a default), and it must not have an uncommented `ping_url` yet.

**2. Check that it runs, and that cron no longer ingests.**

```bash
# `ingest` shows "Up ... (healthy)" a minute or two after it starts.
docker compose -f deploy/docker-compose.yml ps
docker compose -f deploy/docker-compose.yml logs --since 10m ingest
# Run status in the ingest container: it reads serve's heartbeat file there.
docker compose -f deploy/docker-compose.yml exec -T ingest receipt-index status </dev/null
docker compose -f deploy/docker-compose.yml exec -T ingest receipt-index status --check </dev/null   # prints ok
# The crontab the scheduler is running has no ingest line.
docker compose -f deploy/docker-compose.yml exec -T scheduler sh -c 'grep -v "^#" /app/crontab | grep -q "receipt-index ingest" && echo "STILL HAS INGEST" || echo "no ingest line"' </dev/null
# A one-shot ingest now finds every source held by serve and exits 3.
docker compose -f deploy/docker-compose.yml exec -T scheduler receipt-index ingest </dev/null; echo "exit=$?"
```

The crontab check prints `no ingest line`. If it prints `STILL HAS INGEST`, or an error reading `/app/crontab`, the scheduler is still running the old crontab: `up -d` didn't recreate it, so run `docker compose -f deploy/docker-compose.yml up -d --force-recreate scheduler`. The last command prints `source <name> is being watched by a running serve; see receipt-index status` for each source, then `exit=3`: `serve` holds every source, so even a cron line left by mistake fails loudly instead of racing it. Then send yourself a test receipt, wait a minute or two, and find it in `docker compose -f deploy/docker-compose.yml logs --since 5m ingest`.

**3. Set up the monitor.** Use any Healthchecks.io-style service, which alerts when pings stop and accepts a failure ping at the check's URL plus `/fail`.

1. Create a check with a **5-minute period** (`serve` pings every 5 minutes) and a **15-minute grace** (three missed pings). Copy its ping URL. The URL is a capability: anyone holding it can send pings. Keep it out of the repository, notes and chat.
2. Add it to the clone-root `.env` with your editor, and to the copy of `.env` you keep in 1Password ([3.2](#32-create-env-and-envdb-at-the-clone-root)), so a rebuilt server keeps the ping:

   ```bash
   HEALTH_PING_URL=https://hc-ping.example.com/replace-with-check-id
   ```

3. Recreate both app containers so their environment has the variable. Both read `deploy/receipt-index.yaml`, so both need it before the next step:

   ```bash
   docker compose -f deploy/docker-compose.yml up -d
   ```

4. Only now uncomment `ping_url: ${HEALTH_PING_URL}` under `ingest:` → `health:` in `deploy/receipt-index.yaml` (copy the block from `deploy/example.receipt-index.yaml` if your copy has none). The order matters: the config loader refuses a `${VAR}` that isn't set, so the key without the variable stops every command, the healthcheck and a rollback `ingest` included.
5. Restart `serve` so it reads the config. `up -d` alone doesn't, because the config file is a bind mount and compose doesn't see its content change:

   ```bash
   docker compose -f deploy/docker-compose.yml up -d --force-recreate ingest
   ```

6. The monitor shows the first ping within a minute. If it doesn't, read `logs ingest` for a failed ping. A failed ping is logged without the URL and never stops `serve`.

**4. Prove the alert, once.**

```bash
docker compose -f deploy/docker-compose.yml stop ingest
```

`stop` waits for the item in hand, which normally takes seconds (up to 21 minutes for an item at its time limit). Within the check's period plus grace, about 20 minutes, the monitor alerts. Then start it again, and the next ping clears the alert:

```bash
docker compose -f deploy/docker-compose.yml up -d ingest
```

**5. Read `status` and `status --check`.** Run both in the `ingest` container, as above. Run in the scheduler, or with `serve` stopped, `status` says `heartbeat: none (serve isn't running here)` and `--check` fails on it. `--check` prints `ok`, or one line per problem, and exits 1 if there is any. The same lines are the body of a failure ping:

| `status --check` line | What it means | What to do |
|---|---|---|
| `heartbeat missing` | `serve` isn't running in this container, or never started | `ps` and `logs ingest`. A config error stops `serve` at start, with the reason in the log |
| `heartbeat stale 300s` | `serve`'s worker is wedged, or the process is gone | The watchdog exits `serve` once an item runs past `item_timeout_seconds`, and Docker restarts it. If it stays stale, `restart ingest` |
| `source <name> stale 1200s` | No successful read of that source for longer than its threshold (3 × its poll interval by default, 720 s for IMAP) | `status` shows `last error`. A mailbox or Drive outage clears itself; a bad password or token doesn't |
| `source <name> never succeeded` | The source has never had a successful read since `serve` started | As for stale |
| `source <name> paused 900s` | The worker paused the source after transient or config failures, for longer than the threshold | `status` shows the pause and its reason under `Worker` |
| `source <name> lock lost`, `source <name> not held` | Another process holds the source's lock, so `serve` stopped watching it, or never started | Usually a one-shot `ingest` left running; see [Troubleshooting](troubleshooting.md#a-source-lock-is-held-by-another-ingest) |
| `database unreachable` | The database can't be reached | `ps db`, `logs db` |

Terminal failures never fail the check, since they are content problems, not liveness. A new one still turns the next ping into a failure (`terminal 1 in 24h`), which clears itself after a day. Work through them with `failures --status terminal` and `retry`, as in [8.2](#82-dlq-recovery).

**Later, not now.** Archiving (`archive: true`) is a later step, after a week with `status --check` clean and `backfill --dry-run --since <cutover minus 7 days>` reporting no unseen items. It depends on the dropoff archive release, so it isn't part of this cutover. Drive sources follow once the evidence store's Drive backend lands.

**Rollback**, at any step above. Check out the commit just before the cutover merge, then let compose remove the `ingest` container and restart the scheduler with the old crontab:

```bash
cd ~/receipt-index
# The newest merge that changed the crontab: the cutover, unless a later one did too.
M=$(git log --first-parent --merges --format=%h -1 -- deploy/crontab)
git show --first-parent "$M" -- deploy/crontab | grep '^-.*receipt-index ingest'
```

That prints the removed `*/15 * * * * receipt-index ingest` line. If it prints nothing, a later merge changed the crontab too: find the cutover merge in `git log --first-parent --merges --oneline -- deploy/crontab`, set `M` to it, and check again. Then, in the same shell, this runs only when `M` is the cutover merge:

```bash
git show --first-parent "$M" -- deploy/crontab | grep -q '^-.*receipt-index ingest' &&
  git switch --detach "$M^1" &&
  docker compose -f deploy/docker-compose.yml up -d --remove-orphans
```

`$M^1` is the release just before the cutover, so the cutover's `deploy/` changes go back, along with any later `deploy/` change merged since. If step 1's `git pull` brought several releases, the commit you noted there would also undo the others, so use it only when it is that same commit. `--remove-orphans` removes the `ingest` container, since that compose file has no such service, and `up -d` recreates the scheduler with the cron ingest line back. The detached checkout leaves no commit on the server, so its clone never diverges from the repository. A plain `docker compose stop ingest` isn't a rollback: the cron line is still gone, so nothing ingests, and the next `up -d` starts `serve` again. Don't rebuild: the containers keep the image built for this release, and only the files in `deploy/` decide what runs. Nothing in the database needs undoing, and the one-shot `ingest` in that image works against the current schema. If `ping_url` is set, comment it out and pause the monitor's check: with no `serve`, nothing pings.

The clone now sits on a detached commit, and stays there until you take one of these two routes forward. While it is detached, [8.1](#81-upgrade)'s first check prints `DETACHED`: `git pull` fails there, and a plain `git switch main` followed by `up -d` would quietly start `serve` again.

- **Retry the cutover**, once the cause is fixed: `git switch main`, then this section again from step 1.
- **Stay on cron ingest** across later upgrades: revert the cutover change in the repository (a git revert of its merge). Once that has landed, `git switch main`, then upgrade in the cron-era form of step 1, as every later upgrade does until the cutover is retried (pull, build, the idle check, `stop scheduler`, `make migrate-up`, then `up -d --remove-orphans`). By then `main` usually carries other changes too, which need the build and the migrations.

---

### 8.10 Error reporters and debug logging

Statements can carry full account numbers in their text, and the model's output can repeat one before the mask runs. The service keeps both out of its own logs and errors, and three rules keep them out of everything else in the `ingest` container:

- **No tracing or APM agent.** The service refuses statement work while it sees OpenTelemetry instrumentation or a logfire integration loaded, but an agent that patches the HTTP client or the process in its own way loads nothing it knows. Don't add `sentry_sdk` with its httpx integration, `ddtrace`, `newrelic`, `elasticapm`, the `opentelemetry-instrument` launcher, or code-level `@logfire.instrument` decorators to this container.

- **No error reporter that captures frame locals.** While a statement is extracted, its page text, the model request and the model's replies sit in local variables. An error reporter that records frame locals would copy them out of the process: Sentry's default (`include_local_variables`), rich's `show_locals`, or a debugger's post-mortem dump. Don't add one to this container unless it is configured not to capture locals.
- **Debug logging stays out of the model stack.** Setting the app's `logging.level` to `DEBUG` is safe. The service holds the `anthropic`, `httpx` and `httpcore` loggers (and their `httpx2` and `httpcore2` forks) at `INFO` or above, including any child logger given its own level, because at `DEBUG` the SDK logs each request in full. It clamps them at start, whenever it builds an agent and at the start of every statement, so a level lowered by hand while a statement runs holds until the next one. Don't lower one in this container. To debug the SDK itself, do it on a development machine with synthetic files, not here.

### 8.11 Turning on statement intake

From the release with receipt migrations 000023 and 000024, `serve` can read bank, card and loan statements from a Drive folder of their own and serve their lines to the ledger through the [read-only MCP server](#10-read-only-mcp-server). How it works is in the [statement extraction design](../engineering/designs/statement-extraction.md). The release is inert until a statement source is configured: the upgrade itself changes nothing for receipts.

**1. Upgrade.** [8.1](#81-upgrade), with its database dump first. Its migration step applies 000023 (the statement tables) and 000024 (their grants). Check both are applied, as 8.1 does.

**2. Decide whether statement originals stay in the Dropbox mirror.** Do this before any statement source is added. Each statement original is the unmasked PDF, and the scheduler's mirror copies it to Dropbox within 15 minutes and never deletes it there (see **Originals** below). The operator chooses:

- **Keep them in the mirror**, as receipt originals are, so that [8.3](#83-disaster-recovery-from-dropbox) can recover the original a later `statements rerun` needs.
- **Exclude them.** That needs its own change to `deploy/crontab` and to this guide first. 8.3 then restores no statement original; each must be fetched from Drive again, if it is still there.

Don't turn intake on until this is decided and, for an exclusion, that change is deployed.

**3. Create the folder.** A new Google Drive folder, readable by the account behind `GDRIVE_TOKEN_JSON`, that no other source reads. Note its folder ID.

**4. Add the source.** In `deploy/receipt-index.yaml`, add this source under `sources:` and set its folder ID. That file is your own copy, made at provisioning, and `git pull` doesn't change it; the same block, commented out, is in `deploy/example.receipt-index.yaml`:

```yaml
  - name: bank-statements
    type: gdrive
    folder_id: "replace-with-statements-folder-id"
    token_json: ${GDRIVE_TOKEN_JSON}
    documents: statements
```

Every source name must be unique, and the config is refused if the statement source's folder ID is any other source's.

**5. Restart `serve`** so it picks up the source and builds the statement agents:

```bash
docker compose -f deploy/docker-compose.yml restart ingest
docker compose -f deploy/docker-compose.yml exec ingest receipt-index status
```

`status` lists the new source as `gdrive, statements`, with its own counts. A config the loader refuses (a shared folder, a repeated name) keeps `serve` from starting: `docker compose -f deploy/docker-compose.yml logs ingest` names the error. Fix the file, or comment the source out again, and restart. If `serve` refuses to start with statement work refused, a tracing or instrumentation module is loaded in the container: see [8.10](#810-error-reporters-and-debug-logging).

**6. Try two or three statements first.** Drop them in the folder, wait a few minutes, then:

```bash
docker compose -f deploy/docker-compose.yml exec scheduler receipt-index statements list
docker compose -f deploy/docker-compose.yml exec scheduler receipt-index statements show <statement-id>
```

Check each status, and for any account held, its failure class ([Troubleshooting](troubleshooting.md#statements)). Only then drop the backlog. At today's Haiku prices a statement costs about a cent or two of model calls (the design's [Cost](../engineering/designs/statement-extraction.md#cost) section); `statements rerun <statement-id>` without `--yes` shows the current revision's tokens, with no model call and no write.

**7. Tell the ledger** the contract is live. It reads through the MCP server's statement tools under the [statement read contract](../engineering/designs/statement-read-contract.md).

**Originals.** Each statement's PDF is kept write-once in the store, under `data/receipts/originals/`, and the file stays in Drive. The PDF is unmasked: it can carry full account and card numbers. The scheduler's Dropbox mirror (`rclone copy` of `data/receipts`, every 15 minutes) copies it to Dropbox with every other original, and `rclone copy` never deletes there. `statements file <statement-id>` prints its path as the container sees it (`/app/data/receipts/...`, which is `data/receipts/...` in the clone), and records that in the [access log](#102-the-access-log) first. The access log is a record, not a barrier: anything that can read `data/receipts` on the host can read the originals without it.

**Rolling back.** In this order:

1. **Stop intake:** comment the statement source out of `deploy/receipt-index.yaml` and `restart ingest`. Its pending retries stay statement items, and nothing selects them while no statement source is configured. Receipts are untouched throughout.
2. **Then, only if wanted, redeploy the previous release, and if you also want, remove the data with it.** Tell the ledger first: the previous release has no statement tools. Redeploying the previous release and leaving the tables is safe: its image doesn't use them. Don't remove the data without redeploying: the current release's MCP server checks its grants on the statement tables at start, so with the tables gone and the current release still running, `receipt-index mcp` won't start, and the ledger loses receipts as well as statements.
   1. To remove the data: on the release you are leaving, `goto 22` takes back 000024 and 000023 (the statement tables and every row in them), run as [8.7](#87-recording-renditions-after-the-provenance-schema) shows. An older checkout has no down files for 000023 and 000024, so this comes before the checkout.
   2. Then, or on its own, redeploy the previous release. An image from before statements ignores the `documents` key, so with the source still in the config it would read the statement folder as receipts. With the source removed by stopping intake, above, it never picks up a statement item.

   The stored originals stay on disk, in the `stored_files` and `file_locations` tables and in the Dropbox mirror; nothing lists them, so remove them by hand if ever needed.

## 9. Searching the index

**Agents** search through the read-only MCP server, each with its own restricted key. [Section 10](#10-read-only-mcp-server) covers it.

**The operator** can also run the CLI on the server, over their own login. It runs inside the scheduler container:

```bash
docker compose -p receipt-index exec -T scheduler receipt-index search --vendor "Acme Parking (U.S.), LLC"
docker compose -p receipt-index exec -T scheduler receipt-index search --date-from 2026-01-01 --date-to 2026-03-31 --output json
docker compose -p receipt-index exec -T scheduler receipt-index show <receipt-id>
docker compose -p receipt-index exec -T scheduler receipt-index failures
```

See the [CLI Reference](cli-reference.md#search) for the options. `-p receipt-index` finds the container by compose project name, so these work from any directory. The scheduler must be running, which is its normal state. If the command says `service "scheduler" is not running`, check `docker compose -f deploy/docker-compose.yml ps` from the clone.

To send one from the laptop in a single line, put the whole remote command in single quotes. SSH passes the remote shell one string, so without them the quotes around a vendor name are lost:

```bash
ssh receipt-server 'docker compose -p receipt-index exec -T scheduler receipt-index search --vendor "Acme Parking (U.S.), LLC"'
```

If a value contains an apostrophe, log in and run the command there instead, or write the apostrophe as `'\''`.

Most other CLI commands run the same way. The exceptions:

- **Leave ingest to `serve`**, the `ingest` service. While it watches the sources, a one-shot `receipt-index ingest` exits 3 without reading anything.
- **Run `status` in the `ingest` container** (`exec -T ingest receipt-index status`). It reads `serve`'s heartbeat, and anywhere else it says the heartbeat is missing. The count of withheld statement reads is the reverse: only the scheduler container has the [access log](#102-the-access-log), so run `status` there for that line.
- **Run `auth gdrive` on the laptop**, since it opens a browser ([3.2](#32-create-env-and-envdb-at-the-clone-root)).

## 10. Read-only MCP server

`receipt-index mcp` serves the index to MCP clients (agents) over stdio, read-only. See [CLI Reference: mcp](cli-reference.md#mcp) for the tools and for registering it with a client. In production the client launches it **as the account that holds the production credentials**: it SSHes in as the deploy user, with a key restricted to one command, which runs the server in the scheduler container.

**Every agent's key is restricted.** Register an agent's MCP client with its own key, through an SSH host alias with `IdentitiesOnly yes` so the client offers no other ([CLI Reference: mcp](cli-reference.md#mcp)), and give that key a line of this shape in the account's `~/.ssh/authorized_keys`:

```
restrict,from="<client source address>",command="docker compose -p receipt-index exec -T scheduler receipt-index mcp" ssh-ed25519 AAAA... <client-name>
```

`restrict` turns off forwarding and a terminal, `from=` accepts the key only from the client's address, and sshd runs the forced command whatever the client asks for. The client runs that one command and doesn't work in the account. An ordinary key is for the operator's own login only, and is never given to an agent. [11.5](#115-how-the-ledger-reaches-this-service) explains each option and how to read the `from=` address from sshd's log. The ledger on a shared account has its own key of this shape there.

The forced command is this, which the operator can also run by hand over an ordinary login to check it:

```bash
ssh receipt-server docker compose -p receipt-index exec -T scheduler receipt-index mcp
```

The server refuses to start unless its database role is read-only. It logs in as the read login, `receipt_index_read`, a member of `receipt_index_dev_read` only, which `db-init` creates on a new server and [8.4](#84-separate-database-logins) creates on an older one. The application's logins, `receipt_index` and `receipt_index_write`, can write, so the server refuses them.

**Restart MCP clients after an upgrade that changes the tools.** A client loads the tool list and each tool's input schema when it connects, and keeps them until it restarts. Results can carry the new fields at once, but the client won't offer a new tool or filter until it restarts or reconnects to the server.

### 10.1 One-time setup

**1. Create the access-log directory.** File fetches and withheld statement reads are logged to `data/mcp-logs`, a separate bind mount. It is deliberately outside `data/receipts` and `data/backups`, because the crontab copies both of those to Dropbox and a fetch log has no business leaving the host. Skip this if you provisioned with the current [3.4](#34-create-the-bind-mount-directories-before-the-first-up--d).

```bash
cd ~/receipt-index
mkdir -p data/mcp-logs
chown 1000:1000 data/mcp-logs   # sudo if not your uid
```

On [rootless Docker](#rootless-docker), chown it from inside a container instead.

**2. Use the read login.** If the server predates the separate logins, do [8.4](#84-separate-database-logins) first: it creates `receipt_index_read` and sets `RECEIPT_INDEX_MCP_DATABASE_URL` to it. An older setup used its own `receipt_index_mcp` login; 8.4 step 8 retires it. There's one read login, for the backups, forensic queries and this server.

**3. Add the access-log line to the clone-root `.env`,** next to `RECEIPT_INDEX_MCP_DATABASE_URL` (which [8.4](#84-separate-database-logins) step 5, or `deploy/example.env` on a new server, already sets to the read login):

```bash
RECEIPT_INDEX_MCP_ACCESS_LOG=/app/data/mcp-logs/mcp-access.jsonl
```

**4. Recreate the scheduler.** Compose reads `env_file` only when it creates the container, so `exec` won't see the new lines until you recreate it. As in [8.1](#81-upgrade), first check that no command that writes is running in it, going on only when the check prints `idle`:

```bash
docker compose -f deploy/docker-compose.yml exec -T scheduler sh -c 'grep -lsaE "[b]in/receipt-index.(ingest|backfill|unlink|link|duplicates|reextract|retry|edit|refund|store)" /proc/[0-9]*/cmdline; echo "check-exit=$?"' </dev/null | grep -qx 'check-exit=1' && echo idle || echo "NOT idle"
```

Repeat it until it prints `idle`, or until `ps` shows the scheduler isn't running. Then:

```bash
docker compose -f deploy/docker-compose.yml stop scheduler
docker compose -f deploy/docker-compose.yml up -d scheduler
```

`up -d scheduler` also starts supercronic, and with it the mirror and backup schedule. Where the schedule must stay off, as before Gate G, leave the scheduler stopped. A one-off container reads `.env` when it starts, so run the check in step 5 as:

```bash
docker compose -f deploy/docker-compose.yml run --rm -T --entrypoint receipt-index scheduler mcp </dev/null; echo "exit=$?"
```

`exec` needs a running scheduler. While it stays stopped, an agent client's key forces the same one-off form in place of the command in [section 10](#10-read-only-mcp-server). `run` reads the compose file, so the forced command runs it from the clone:

```
restrict,from="<client source address>",command="cd ~/receipt-index && docker compose -p receipt-index -f deploy/docker-compose.yml run --rm -T --entrypoint receipt-index scheduler mcp" ssh-ed25519 AAAA... <client-name>
```

Put the `exec` form back once the scheduler runs. The ledger's key on a shared account stays as it is: its calls fail until the scheduler runs ([11.5](#115-how-the-ledger-reaches-this-service)).

**5. Check it.** Run the startup check with stdin closed, so the server starts and exits at once:

```bash
docker compose -f deploy/docker-compose.yml exec -T scheduler receipt-index mcp </dev/null; echo "exit=$?"
```

**Pass:** `MCP server ready on stdio (access log: /app/data/mcp-logs/mcp-access.jsonl)` and `exit=0`. `Error: the database role can write (...)` means it is connecting as `receipt_index` or `receipt_index_write`: the variable is unset in the container (step 4), so the server falls back to `DATABASE_URL`, or the URL names the wrong login. `lacks SELECT` means the role isn't a member of `receipt_index_dev_read`, or the migrations' grants are missing.

### 10.2 The access log

One JSON line per `get_receipt_file` call: timestamp, receipt ID, stored path, size, whether content was returned, the outcome, and the client's name and version. If the log can't be written, the server withholds the file.

A statement read the server refuses with `withheld` adds a line too, with outcome `withheld`: the statement ID, revision, account and the names of the fields that failed the read check, never their values. `receipt-index status` counts these under MCP, so you see them without reading the log; see [CLI Reference: Statement tools](cli-reference.md#statement-tools). A withheld revision is a stored-data problem: re-extract the statement, or correct the stored rows.

The log is small and isn't rotated. Read it with:

```bash
tail -n 20 data/mcp-logs/mcp-access.jsonl
```

---

## 11. Sharing the account with another service

A second service, the ledger, runs on the same server under the same account as this one, and shares its Docker daemon. On [rootless Docker](#rootless-docker) that means the same user service, the same `rootless` context and the same linger. This section says what is shared and what each service leaves alone. The ledger's own runbook is a separate document.

**No coding agent ever works in this account.** That is the operator's condition for sharing it. Agents work only in development accounts. Every agent's key into the account is restricted, with `restrict`, `from=` and a forced command that runs the MCP server ([section 10](#10-read-only-mcp-server), [11.5](#115-how-the-ledger-reaches-this-service)), so an agent's MCP client runs that one command and doesn't work in the account. An ordinary key is for the operator's own login only, and is never given to an agent.

### 11.1 What belongs to the other service

Leave these alone. Don't stop, remove, rename or edit them:

- the Compose project `footing-ledger-ops`, with its containers, networks and volumes;
- the systemd user timers `footing-ledger-backup`, `footing-ledger-refresh`, `footing-ledger-poll` and `footing-ledger-sync`, and the unit `footing-ledger@.service`;
- the ledger's own clone and files in the home directory.

Anything that acts on the whole daemon or the whole user session acts on both services. Restarting the Docker daemon (`systemctl --user restart docker` on rootless Docker, `sudo systemctl restart docker` otherwise), or turning off linger, stops the ledger as well as this service.

### 11.2 What belongs to this service

Read from `deploy/docker-compose.yml`. The other service avoids these names and ports:

| Resource | This service's |
|---|---|
| Compose project | `receipt-index` (the file's `name:`) |
| Containers | `receipt-index-db-1`, `receipt-index-scheduler-1`, `receipt-index-ingest-1`, one-off `receipt-index-scheduler-run-<id>` containers from this guide's `docker compose run --rm` commands, and short-lived, randomly named `busybox` containers from its `docker run --rm` commands ([rootless Docker](#rootless-docker)) |
| Network | none declared, so Compose's default, `receipt-index_default` |
| Published host port | `127.0.0.1:15432` (the database, loopback only); nothing else. A `POSTGRES_HOST_PORT` in Compose's environment overrides the port ([11.3](#113-compose-commands-project-by-name-never-by-environment)) |
| Named volume | `pgdata`, on the daemon `receipt-index_pgdata` |
| Bind mounts | under the clone root: `data/receipts`, `data/backups`, `data/mcp-logs`, `rclone-config`, and files in `deploy/` |
| Images | `receipt-index`, built locally, `postgres:18`, and `busybox` on rootless Docker |

Image tags aren't scoped to a Compose project: every tag is daemon-wide. A build in the other service that tagged an image `receipt-index` would replace this one's. Public images such as `postgres:18` may be used by both services, so neither removes one without checking that the other service doesn't use it. A check of containers isn't enough: the ledger's timers may use images that have no container between runs, as this service's `busybox` runs do.

### 11.3 Compose commands: project by name, never by environment

**Never export `COMPOSE_PROJECT_NAME` in this account**: not in a shell startup file, not in an SSH command's environment, and not in a `.env` Compose reads. Compose takes the project name from `-p` first, then from `COMPOSE_PROJECT_NAME`, and only then from the file's `name:`. So an exported value overrides `name: receipt-index`, even for the `-f deploy/docker-compose.yml` commands in this guide, and sends every Compose command, `up -d`, `stop`, `down`, `run` and `exec` among them, to the other project. Under the other project's name, `up -d` would replace any of its services that share a name with this file's, such as `db`, with this file's settings, and `down -v` would remove its volumes. The ledger's own scripts refuse to run while it names another project.

**Don't export `POSTGRES_HOST_PORT` in this account either.** The compose file reads it from the environment for the database's published port, so a value set for anything else moves this service's database on its next `up -d`, while `MIGRATION_DATABASE_URL` in `.env.db`, which `make migrate-up` uses, still names the old port.

The commands in this guide are correct while neither variable is set. Where in doubt, add `-p receipt-index`, which wins over `COMPOSE_PROJECT_NAME`. Nothing on the command line in this guide overrides `POSTGRES_HOST_PORT`. Always add `-p receipt-index` to the one command in this guide that deletes a volume, `down -v` in [4.2](#42-start-only-the-database).

### 11.4 No Docker-wide clean-up

Neither service's runbook may use a command that cleans up across the whole daemon: no `docker system prune`, `docker container prune`, `docker network prune`, `docker image prune -a` or `docker volume prune`, with or without `-a`/`--all` or `--volumes`. A stopped container, or a network, volume or image no container uses (for example after a project's `down`), may belong to the other service, and those commands would remove it.

Plain `docker image prune`, without `-a`, is the one exception. It removes only dangling images, which no tag names and no container uses, such as this service's old images after a rebuild in [8.1](#81-upgrade). It removes the other service's dangling images too, but those are unnamed and unused, so neither service loses an image it runs or names by tag. A script that keeps an old build for a rollback must tag it: an image kept only by ID is dangling, and is pruned.

Clean up by project only:

```bash
docker compose -p receipt-index -f deploy/docker-compose.yml down
```

`down` stops and removes this project's containers and network, so it takes the service down: ingest, the schedule and the ledger's route in all stop until the next `up -d`. Use it only when you mean that. With `-v` it would also remove `pgdata`, the database, so never add `-v` unless that is what you mean too. Day-to-day work leaves nothing to clean up: this guide's one-off containers use `run --rm`, which removes them.

### 11.5 How the ledger reaches this service

Only through the read-only MCP server ([section 10](#10-read-only-mcp-server)). The ledger's MCP client runs with no Docker socket, so this key is its only route to this service. It connects over SSH to the server's own address with a key that can run one command and nothing else. Its line in this account's `~/.ssh/authorized_keys` has this shape:

```
restrict,from="<ledger source address>",command="docker compose -p receipt-index exec -T scheduler receipt-index mcp" ssh-ed25519 AAAA... ledger-mcp
```

`restrict` turns off port, agent and X11 forwarding and a terminal, among others. `from=` accepts the key only from the address the ledger connects from, and refuses every other, so a wrong address locks the ledger out. Write addresses, not host names: with sshd's default `UseDNS no`, a host name never matches. Which address sshd sees depends on the setup, so read it from the log rather than guessing:

- **Get the address before the key is in place.** Let the ledger try once while its key isn't in `authorized_keys` yet. The attempt fails, and sshd logs its source address at the default log level, in a line such as `Connection closed by authenticating user ... <address> port ... [preauth]` (`sudo journalctl -u ssh`). Then install the line with that address.
- **Rootless Docker.** The address depends on the network driver and its settings. It may be the host's own address or `127.0.0.1`. Use the one in the log.
- **Rootful Docker.** The address is the ledger container's on its bridge network, which can change when the container is recreated. Pin that network's subnet in the ledger's compose file and write it as a CIDR. A CIDR admits every container on that network, so it is a weaker pin, though each still needs the private key.

`command=` runs the MCP server whatever the client asks for. The ledger holds no database login of its own: the MCP server uses this service's read login. The MCP server runs inside this service's scheduler container, which has no Docker socket mounted.

The forced command runs through the account's non-interactive shell, which may not read a shell startup file. On [rootless Docker](#rootless-docker) it finds the daemon through the `rootless` context that `docker context use rootless` saved, not through a `DOCKER_HOST` set in a startup file.

The forced command names the Compose project `receipt-index` and the service `scheduler`. Renaming either breaks it, so a change that renames one updates this line in the same step. Otherwise leave the line alone: it is the ledger's only way in. The command needs a running scheduler: while it is stopped, as during an [upgrade](#81-upgrade), the ledger's MCP calls fail until it is back up.

### 11.6 Two rules for changes to this service

The shared account is safe only while both hold:

- **No change gives a container control of the Docker daemon or the host.** That means no Docker socket mounted into a container, and nothing equivalent: no `privileged: true`, `pid: host`, `ipc: host`, `userns_mode: host` or `network_mode: host`; no added capabilities (`cap_add`), `devices:`, or disabled confinement such as `security_opt: [seccomp:unconfined]` or `apparmor:unconfined`; on rootful Docker, no `docker` group added alongside a mounted socket; no bind mount of the daemon's runtime directory (on rootless Docker, under `$XDG_RUNTIME_DIR`) or its data root; and no bind mount of any path outside the clone root that the account owns, `~/.ssh` and `~/.config/systemd/user` among them. A container that can write `~/.ssh` can rewrite the ledger's key line (11.5), and on rootless Docker `~/.config/systemd/user` holds the daemon's own unit. Each of these either controls the daemon or reaches past the container into what the account can reach, and with it the other service's containers, volumes, files, ports and networks. On rootless Docker that is everything the account can reach rather than root on the host, which is still both services.
- **No change gives the extraction model tools.** Tools here means anything the model can call or run: tool or function calling, MCP servers, or code execution on the extraction agent ([ADR-0002](../engineering/adr/0002-llm-extraction-via-pydantic-ai.md)). The model reads untrusted email and documents. Without tools, all it can do is return the structured result the service validates.
