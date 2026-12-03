# Deployment

Docker Compose is the recommended deployment path.

```bash
docker compose up -d
```

The production container serves the built frontend and API from `http://localhost:8000`.

## Data Persistence

The default `docker-compose.yml` stores persistent data under `./config`:

- `config/library`: uploaded EPUBs and downloaded web novels
- `config/backups`: verified database-and-library backup archives
- `config/fanficfare`: optional FanFicFare user configuration
- `config/pgdata`: PostgreSQL data

The production image runs PostgreSQL inside the app container for simple self-hosting. If you split PostgreSQL into a separate service, set `DATABASE_URL` for the app container (for example `postgresql+psycopg://user:pass@db:5432/story_manager`). When `DATABASE_URL` is set, the container skips the embedded PostgreSQL entirely and runs migrations against your server.

### Container runtime

- **Users.** The API runs as the unprivileged `storymanager` user; the embedded PostgreSQL runs as `postgres`. Set
  `PUID`/`PGID` to match the host user that owns your bind-mounted folders, e.g. `99`/`100` on Unraid. When they are
  unset, the container keeps the current owner of `/app/library` if that is not root, and uses `1000` only for a new or
  root-owned library. At startup the container fixes the ownership of `/app/library`, `/app/backups`, `/app/logs`, and
  any `STORY_MANAGER_BACKUP_DIR`/`STORY_MANAGER_LOG_DIR` override, touching only files that are owned by someone else,
  so upgrading from an image that ran as root needs no manual `chown`. The FanFicFare `personal.ini` must be readable
  by that user; the container logs a warning when it is not.
- **Keeping root.** Set `PUID=0` to run the application as root, as images before this change did. Use this with
  rootless Docker or Podman, where your host files appear root-owned inside the container and re-owning them to
  `1000` would map them to a different host user.
- **Database directory.** PostgreSQL is initialized only into an empty `/tmp/pgdata` (the `config/pgdata` mount). If that directory
  contains files but no `PG_VERSION`, the container exits with an error instead of initializing over them; move the
  unexpected files away or point the mount at the right folder. The container never deletes database files. When the
  mount is a filesystem root that holds only `lost+found`, the cluster is created in a `pgdata` subdirectory instead.
- **Health check.** The image declares a `HEALTHCHECK` that calls `/health` inside the container. Docker reports the
  container as `healthy` once the API is up and the database is reachable; allow up to two minutes on first start.
- **Shutdown.** `tini` runs as PID 1 and forwards `SIGTERM`, so `docker stop` gives in-flight requests up to 8
  seconds and then stops PostgreSQL cleanly, inside Docker's default 10-second stop timeout. Compose sets
  `stop_grace_period: 30s` for extra margin; `--stop-timeout 30` does the same for `docker run`.
- **macOS bind mounts.** Docker Desktop on macOS presents bind-mounted files as root-owned, which PostgreSQL refuses
  to use. Use a named volume for `pgdata` there (`- pgdata:/tmp/pgdata`); Linux hosts are unaffected.

Story Manager keeps a single-container deployment by default: the API, scheduler, and processing workers start in
the same application process. Processing ownership lives in PostgreSQL rather than process memory, so an interrupted
job is reclaimed after its lease expires and multiple application processes can claim different jobs safely.

Each kind of constrained work has its own concurrency setting. All values default to `1`:

| Variable | Work controlled |
|---|---|
| `PROCESSING_CPU_CONCURRENCY` | EPUB cleaning, audiobook import, and chapter matching |
| `PROCESSING_MAINTENANCE_CONCURRENCY` | Web imports, refreshes, covers, and scheduled maintenance |
| `PROCESSING_LLM_CONCURRENCY` | Metadata and AI audiobook analysis jobs |
| `PROCESSING_TTS_CONCURRENCY` | Speech and chapter-preview generation |
| `PROCESSING_TRANSCRIPTION_CONCURRENCY` | Human-audiobook timestamp alignment |

Operational tuning is also available through `PROCESSING_LEASE_SECONDS` (default `60`),
`PROCESSING_HEARTBEAT_SECONDS` (default `15`), `PROCESSING_POLL_SECONDS` (default `1`),
`PROCESSING_REAPER_SECONDS` (default `15`; how often one background reaper cancels or fails expired leases), and
`PROCESSING_RETRY_BACKOFF_SECONDS` (default `5`). A failed job is attempted at most three times with exponential
backoff. User-triggered retry resets that attempt budget. Cancellation is immediate for queued jobs and cooperative
at heartbeat/progress boundaries for running jobs.

Every job type has one resource lane and a stable deduplication key for its target. PostgreSQL rejects a second
queued or running job with that key, while terminal history is retained. Handlers resume from persisted book,
metadata, and audiobook state, so a worker can safely reclaim an expired lease instead of depending on an in-memory
queue notification. Claims use row locks with `SKIP LOCKED`; only the current lease owner may heartbeat or finish a
job.

## Backups and disaster recovery

Open **Settings → Library Tools → Backup & Restore** to create a portable backup. Backup creation is a durable
maintenance job, so its status remains visible after navigation or reload. Story Manager briefly rejects new write
requests and prevents queued workers from starting while it snapshots the database and library. If another job is
already running, backup creation stops with an actionable error instead of capturing partial output.

Each `.story-manager.zip` archive contains:

- a PostgreSQL custom-format dump;
- every file under `/app/library`, including EPUBs, covers, and audiobook files;
- a versioned JSON manifest with sizes and SHA-256 checksums.

The archive is written to a temporary path and checksum-verified before it is atomically published under
`config/backups`. API keys and authentication settings come from environment variables and are not included. Keep a
copy of important backups on another disk or host; a backup stored beside a failed disk is not disaster recovery.

Story Manager keeps the newest 10 backups by default and prunes older managed archives after a new backup succeeds.
Set `STORY_MANAGER_BACKUP_RETENTION_COUNT` to another count, or `0` to keep every backup until it is manually
deleted. Off-host copies are not affected by this policy.

Set `STORY_MANAGER_BACKUP_DIR` to use a different backup directory. The production image also accepts
`STORY_MANAGER_PG_DUMP_PATH` and `STORY_MANAGER_PG_RESTORE_PATH` when PostgreSQL client tools are installed outside
their normal locations.

Local development through `make run-api` automatically runs `pg_dump` inside the `story-manager-db` development
container when PostgreSQL client tools are not installed on the host. Set `STORY_MANAGER_PG_DUMP_CONTAINER` if that
container has a different name.

### Verify a downloaded backup

The UI verifies archives when they are created and can queue a fresh verification later. To verify from the
container without changing application data:

```bash
docker compose run --rm story-manager \
  ./run-container.sh verify /app/backups/<filename>.story-manager.zip
```

### Restore a backup

A restore replaces the current PostgreSQL database and library. It is intentionally unavailable through the web UI
and refuses to run without the explicit confirmation flag.

From the directory containing `docker-compose.yml`:

```bash
docker compose stop story-manager

docker compose run --rm story-manager \
  ./run-container.sh restore \
  /app/backups/<filename>.story-manager.zip \
  --confirm-replace

docker compose up -d story-manager
```

The restore command verifies all paths, sizes, and checksums before changing anything. It stages the restored
library on the same filesystem, swaps it into place, and invokes `pg_restore` in a single transaction. If the
database restore fails, the prior library directory is put back. After a successful restore, migrations are applied
before the recovery container exits.

Do not start the normal Story Manager container until the restore command succeeds. A host using an external
PostgreSQL service should stop every application instance, set `DATABASE_URL` for the recovery container, and run
the Python command directly if its Compose topology differs.

## Admin Authentication

By default, Story Manager preserves the historical local-network behavior: if no admin password is configured, the admin UI and `/api/*` routes do not require built-in login.

To enable built-in admin password auth, set:

```bash
STORY_MANAGER_AUTH_MODE=password
STORY_MANAGER_ADMIN_PASSWORD=change-me
```

The app stores a signed, HTTP-only session cookie after login. To keep sessions valid across container restarts without using the password as the signing key, also set:

```bash
STORY_MANAGER_ADMIN_SESSION_SECRET=long-random-value
```

Sessions last 14 days. Logging out revokes every session issued before it (not only the current browser's), and
changing `STORY_MANAGER_ADMIN_PASSWORD` revokes all sessions as well. After five failed logins from one client address,
that address goes into exponential backoff (up to 15 minutes): wrong passwords get HTTP 429 with `Retry-After`, and its
passwords are checked at most once per second. A correct password still signs in during backoff, so a stranger's bad
guesses cannot lock you out.

Behind a reverse proxy, set `FORWARDED_ALLOW_IPS` to the proxy's address (for example `FORWARDED_ALLOW_IPS=172.18.0.2`,
or a comma-separated list) so the app trusts the proxy's `X-Forwarded-For` header and throttles each visitor separately.
Without it, every visitor appears to come from the proxy and shares one backoff. Only list addresses that are your proxy:
a trusted address can claim any client IP.

Admin cookies automatically use the `Secure` flag when the request is HTTPS. Set `STORY_MANAGER_ADMIN_COOKIE_SECURE=true` to require secure cookies explicitly, or `false` only for a trusted HTTP-only local deployment.

If the app is already protected by a reverse proxy, Tailscale, Authelia, OAuth2 Proxy, or Cloudflare Access, disable built-in auth explicitly:

```bash
STORY_MANAGER_AUTH_MODE=disabled
```

With auth disabled, every admin route and audiobook file is open to anyone who can reach the server, so the app logs a
prominent warning at startup. Only run it this way behind an authenticating proxy.

Invalid authentication modes and password mode without a password stop the application at startup instead of disabling protection.

## FanFicFare Overrides

Story Manager uses FanFicFare's EPUB update mode for tracked web novels. Daily checks can reuse the existing immutable EPUB instead of fetching every chapter again.

To customize FanFicFare behavior, create:

```text
config/fanficfare/personal.ini
```

Story Manager loads configs in this order:

1. Built-in `backend/app/personal.ini`
2. Optional mounted `config/fanficfare/personal.ini`

Later FanFicFare configs override earlier values. To use a different path, set `FFF_USER_CONFIG_PATH`.
Settings under a site section apply only to that site. For example, FlareSolverr settings under
`[www.scribblehub.com]` do not enable it for Royal Road.
Updating the application image does not create or modify your mounted `personal.ini`.

Royal Road downloads and updates automatically handle Anubis proof-of-work challenges through direct requests.
For Royal Road jobs, Story Manager uses direct requests first and disables NSAPA, browser-cache, and CloudScraper fetchers.
If Cloudflare blocks a page, Story Manager retrieves that page through FlareSolverr when `use_flaresolverr_proxy` is enabled.
Other sites retain their configured fetchers.

To enable the Cloudflare fallback, configure your existing FlareSolverr server in `config/fanficfare/personal.ini`:

```ini
[www.royalroad.com]
use_flaresolverr_proxy:true
flaresolverr_proxy_address:flaresolverr
flaresolverr_proxy_port:8191
```

Replace `flaresolverr` with the server address reachable from the Story Manager container.
On Unraid's default bridge network, use the Unraid server's LAN address and published FlareSolverr port.
`localhost` inside Story Manager points to Story Manager itself. Container names work only when both containers
share a user-defined Docker network.
Each blocked GET gets one browser request, with a maximum solve timeout of 60 seconds.
The fallback validates the returned page and rejects errors, empty responses, redirects outside Royal Road, and unresolved challenges.
It does not send login cookies to FlareSolverr or copy browser clearance cookies into direct requests.

The handler supports the `argon2id`, `fast`, and `slow` algorithms and the `css-load` extension.
It keeps clearance cookies in memory and uses the same User-Agent for the challenge and story requests.
Each challenged request gets one solve attempt and one retry, with a ten-second computation limit.
Unsupported or rejected challenges fail the job and preserve the saved EPUB.
Royal Road jobs also disable `continue_on_chapter_error` so errors cannot become chapter content.

To check Royal Road downloads and updates with your application configuration, configure the Royal Road section
above, then run the opt-in smoke test:

```bash
RUN_ROYALROAD_LIVE_TEST=1 PYTHONPATH=. uv run --frozen --extra dev python -m pytest -m integration backend/tests/test_royalroad_anubis_live.py
```

The test downloads three public chapter bodies into a temporary EPUB.
It limits the chapter list to simulate one removed chapter and one new chapter, then verifies that the update preserves the saved text.
The test calls the same download and update entry point as the application and uses `get_fff_config_paths()`.
It does not enable FlareSolverr or supply a proxy address on your behalf, so missing runtime settings fail the test.
It only overrides the output directory, image and login settings, and request rate. It does not change your library.
To test a different configuration file, set `FFF_USER_CONFIG_PATH` to that file's path.

To reproduce an update with a real saved book and the same application configuration, run:

```bash
uv run --frozen python scripts/reproduce-royalroad-update.py "library/Author/immutable_book.epub"
```

Use the immutable FanFicFare EPUB, which retains chapter URL metadata. The command updates a fresh copy under
`.run/royalroad/`, checks that every saved chapter's text survives after whitespace normalization, and verifies
that the original file's SHA-256 hash is unchanged. It prints the copy's path and chapter counts for comparison.
It does not update database records or the original library file.

Remote cover downloads reject loopback, private, link-local, and otherwise non-public destinations. A trusted private-network deployment can opt in to private cover URLs with `STORY_MANAGER_ALLOW_PRIVATE_COVER_URLS=true`.

## Reverse Proxy Hosts

If you access the Vite development UI through a reverse proxy or custom hostname, set `VITE_ALLOWED_HOSTS`:

```bash
VITE_ALLOWED_HOSTS=story-reader.example.com make run-ui
```

The production container serves static frontend assets through FastAPI and does not need Vite host allow-listing.

## Unraid

Use the prebuilt `ghcr.io/jalbertcory/story-manager:latest` image from Unraid's **Add Container** screen. The
[Unraid setup guide](unraid.md) lists the required port and persistent path mappings, optional
authentication variables, and the supported Ollama, OmniVoice, Kokoro, OpenAI, and ElevenLabs configuration for
audiobook generation.
