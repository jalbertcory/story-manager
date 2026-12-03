# Development

This project uses Python 3.14, Node.js 24, PostgreSQL 17, `uv`, and `nvm`.

## First-Time Setup

```bash
git clone https://github.com/jalbertcory/story-manager.git
cd story-manager

nvm install

# Installs Python 3.14 if needed and the exact dependency set from uv.lock.
uv sync --frozen --extra dev

cd frontend
npm ci
cd ..
```

Create a root `.env` file for the local database:

```text
DATABASE_URL=postgresql+psycopg://storyuser:storypass@localhost:5432/story_manager
```

## Running Locally

After first-time setup, start every local service with one command:

```bash
make start
```

The command starts only missing services: PostgreSQL, Ollama, the API, the UI,
OmniVoice, Qwen3-TTS, and WhisperX. It waits for health checks, leaves healthy existing
processes alone, and runs detached services with logs under `.run/logs/`.
Check their current state at any time with `make services-status`.

The development UI runs at `http://localhost:5173`; the API runs at
`http://localhost:8000`. The first OmniVoice, Qwen3-TTS, and WhisperX setups can take
several minutes. WhisperX stores downloaded models under
`.run/models/whisperx`. If the recommended Ollama model is missing, install it
with `make pull-ollama-model`.

### Start services individually

Start or create the local PostgreSQL container:

```bash
make ensure-db
```

Run migrations:

```bash
make migrate
```

Start the backend:

```bash
make run-api
```

Start the frontend in a separate terminal:

```bash
make run-ui
```

Local URLs:

- Web UI: `http://localhost:5173`
- API: `http://localhost:8000`
- Health check: `http://localhost:8000/health`

## Optional audio services

`make run-omnivoice` installs and runs the optional official local OmniVoice adapter for real audiobook speech.
See [services/omnivoice/README.md](../services/omnivoice/README.md) for hardware notes and configuration.

`make run-qwen3-tts` runs the optional Qwen3-TTS adapter on port 8003. It supports built-in preset voices,
persistent designed/cloned voices, cross-cast voice-separation checks, and local PEFT LoRA adapters. See
[services/qwen3_tts/README.md](../services/qwen3_tts/README.md) for voice IDs and configuration.

`make run-transcription` installs and runs the local WhisperX word-timestamp
service. See
[services/transcription/README.md](../services/transcription/README.md) for model
and hardware configuration.

## Stack

- Backend: FastAPI, SQLAlchemy, Alembic, APScheduler
- Database: PostgreSQL
- Frontend: React, Vite, TanStack Query
- Packaging: Docker, Docker Compose
- Tooling: `uv`, `nvm`, npm, pytest, Vitest, Playwright

## Database

Local development uses PostgreSQL in Docker:

- Username: `storyuser`
- Password: `storypass`
- Database: `story_manager`
- Port: `5432`

Connect with:

```bash
psql -h localhost -p 5432 -U storyuser -d story_manager
```

Use Alembic migrations for database changes. Do not put one-time schema or data changes in application startup code.

## Tests

Forgejo runs the full suite on PRs targeting `main` and on pushes to `main`.
It checks lockfiles, lint, types, API contracts, and npm and Python dependencies.
It runs backend and frontend unit tests, GPU scheduler tests, PostgreSQL migration
and job-locking tests, and Playwright against the built web UI. Open a PR to get
checks on a feature branch. Check the latest commit's result before merging.

GitHub Actions runs these checks automatically:

- **CI** (`ci.yml`), on every pull request and push to `main`: `make pr-check`, backend and frontend unit tests,
  GPU scheduler tests, and `make test-migrations` when migrations, models, the processing-job queue code, or the
  PostgreSQL test files change. New pushes to a PR cancel its in-progress run.
- **E2E** (`e2e.yml`), nightly, on demand with `workflow_dispatch`, and on pull requests labelled `e2e`.
- **Container publishing** (`docker-publish.yml`) runs only after CI succeeds on `main`, and pushes `:main`,
  `:latest`, and `:sha-<short>` tags. `preview-image.yml` builds a `:sha-<short>` image for any branch on demand.
- AI service images publish from `main` when their path filters match; their PR builds remain manual.

Dependabot opens weekly grouped updates for GitHub Actions, Docker base images, uv, and npm. Actions are pinned by
commit SHA with the version in a trailing comment.

To run the full suite automatically before each push, opt in per clone:

```bash
make install-hooks
```

This sets the clone's `core.hooksPath` to `.githooks` and enables
`storymanager.checkOnPush`. If you use custom hooks, integrate them before installing.
When enabled, the hook requires a clean checkout, checks the commit being pushed,
and blocks the push if `make local-check` fails. To turn it off again, run
`git config --local storymanager.checkOnPush false`.

The full suite requires the development dependencies, network access for audits,
Docker running, and Playwright Chromium (`cd frontend && npx playwright install chromium`).
Migration and E2E tests use throwaway databases on ports `5433` and `5434`; E2E
also uses ports `18000` and `15173`. Keep those application ports free so Playwright
starts the servers against the test database. Run the suite directly at any time:

```bash
make local-check
```

For just the static checks and frontend dependency audits, run:

```bash
make pr-check
```

This validates the frontend lockfile with a dry-run clean install, then runs Python
formatting/linting, Python and frontend type checking, frontend linting, generated
API contract drift checks, and frontend dependency audits. `make audit-python`
audits the active project virtual environment's Python dependencies and is included
in Forgejo CI and `make local-check`.

Run Python type checking on its own:

```bash
make typecheck
```

Mypy runs in strict mode across all application modules in `backend/app` and all
production Python under `services`. Functions need complete signatures, collections
need type arguments, and typed functions cannot silently return `Any` or call
untyped functions. Strict mode also checks incompatible comparisons and requires
explicit public re-exports.
It targets Python 3.12: the app runs on 3.14, but shared service modules also run on
the 3.12/3.13 model images, so code must stay 3.12-compatible. Test fixtures,
Alembic migration scripts, and operational scripts are outside this gate.
New application/service modules are included automatically.

The pinned checker and third-party stubs are installed with the root `dev` extra.
Optional model runtimes remain in their isolated environments; narrow import
exceptions in `pyproject.toml` cover those packages and upstream libraries without
typing metadata. Their APIs are not fully checked, but our adapter code is.
Keep exceptions limited to the external library; do not exclude application modules
or add broad error suppressions. Use precise schemas, `TypedDict`, protocols, and
explicit handling of nullable values when fixing errors. Dynamic JSON and untyped
external libraries still require narrow validation or documented casts at their
boundaries; strict mode does not mean every external value is statically known.

The frontend uses strict TypeScript across all production modules. FastAPI OpenAPI
is the source for request bodies, path/query parameters, and response types. API
wrappers use `openapi-fetch`; UI components import wrappers and let React Query
carry their types through to consumers. External metadata values remain `unknown`
and must be narrowed before display or use.

After changing a backend endpoint schema:

```bash
make api-generate
make typecheck-ui
make api-check
```

Commit `frontend/src/api/schema.d.ts` with the backend changes. Generation imports
FastAPI without running its lifespan, connecting to the database, or starting
services. It excludes conditional SPA/static routes so local build artifacts do
not affect the contract. Request defaults stay optional, while response schemas
include serialized defaults and preserve nullability. The CI contract check rejects stale generated
contracts. Compile-time contract tests also prove wrong requests and response
fields are rejected; existing JavaScript UI tests continue to run in Vitest.

Run backend and frontend unit tests:

```bash
make test
```

Run migrations against a throwaway PostgreSQL container:

```bash
make test-migrations
```

Run Playwright E2E tests:

```bash
make e2e
```

Debug Playwright tests:

```bash
make e2e-debug
```

For local E2E tests, the Makefile starts a throwaway PostgreSQL container on port `5434`. Playwright starts dedicated backend and frontend dev servers on ports `18000` and `15173` unless `CI` is set.
