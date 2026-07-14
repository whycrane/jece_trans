# DockPilot Offline Production Bundle Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Produce a validated `linux/amd64` DockPilot offline Compose deployment for JCEC 翻译中心 with durable storage, production configuration checks, migrations, readiness checks, and backup/restore tooling.

**Architecture:** Package one versioned application image used by the FastAPI web and RQ worker alongside single-platform PostgreSQL and Redis images. DockPilot owns entry-port allocation; named volumes retain business files and service data. A deployment-only environment file supplies secrets, while application startup validates configuration and upgrades PostgreSQL before serving traffic.

**Tech Stack:** Docker Buildx, Docker Compose, DockPilot compose-bundle, FastAPI, SQLAlchemy, Alembic, PostgreSQL 16, Redis 7, RQ, Bash.

---

### Task 1: Production configuration and readiness

**Files:**
- Create: `production.py`
- Modify: `config.py`
- Modify: `app.py`
- Test: `tests/test_production.py`

- [ ] Add tests proving default secrets, insecure LDAP and inline tasks are rejected in production.
- [ ] Implement a side-effect-free `validate_production_environment()` returning actionable Chinese errors.
- [ ] Add `/ready` checks for PostgreSQL, Redis and writable application storage.
- [ ] Run `python -m pytest tests/test_production.py -v` and confirm all cases pass.

### Task 2: Database migrations and startup entrypoint

**Files:**
- Create: `alembic.ini`
- Create: `migrations/env.py`
- Create: `migrations/script.py.mako`
- Create: `migrations/versions/20260714_0001_initial.py`
- Create: `docker-entrypoint.sh`
- Modify: `requirements.txt`
- Modify: `Dockerfile`

- [ ] Add Alembic and an initial migration matching every table in `models.py`.
- [ ] Make the Web entrypoint validate configuration, run `alembic upgrade head`, then exec Uvicorn.
- [ ] Keep worker startup separate but run the same production validation before starting RQ.
- [ ] Upgrade an empty temporary database and verify the expected tables exist.

### Task 3: DockPilot-safe Compose packaging

**Files:**
- Create: `dockpilot.yml`
- Create: `.env.dockpilot.example`
- Create: `scripts/prepare_dockpilot_env.py`
- Modify: `docker-compose.yml`
- Modify: `.gitignore`
- Modify: `.dockerignore`

- [ ] Add the Compose manifest with entry service `pid-translate`, port 8000, `/health`, and documented access endpoints.
- [ ] Replace project-directory bind mounts with `app-data`, `postgres-data`, and `redis-data` named volumes.
- [ ] Remove fixed host ports and assign explicit versioned images to all services.
- [ ] Add an environment preparation tool that generates random administrator/session/database secrets, requires rotated LDAP credentials, writes mode `0600`, and validates the result.
- [ ] Parse both YAML files and run `docker compose --env-file <test-env> config`.

### Task 4: Backup and restore operations

**Files:**
- Create: `scripts/backup.sh`
- Create: `scripts/restore.sh`
- Create: `docs/DOCKPILOT_DEPLOYMENT.md`

- [ ] Export PostgreSQL with `pg_dump --format=custom` and archive `app-data` into a timestamped backup directory.
- [ ] Restore PostgreSQL and `app-data` only while Web and worker are stopped, with explicit confirmation.
- [ ] Document image transfer, upload, first login, model configuration, smoke testing, backup, restore and rollback.
- [ ] Run shell syntax checks for both scripts.

### Task 5: Tests and manifest validation

**Files:**
- Create: `tests/test_dockpilot_packaging.py`
- Modify: `README.md`

- [ ] Test manifest type, entry service/port, explicit images, named volumes, no unsafe bind mounts, and no real secret in tracked files.
- [ ] Run Python compilation, complete pytest, `git diff --check`, YAML parsing and Compose resolution.
- [ ] Verify the application image can start with a temporary production environment.

### Task 6: Build and assemble the amd64 offline bundle

**Files:**
- Create: `scripts/build_dockpilot_bundle.sh`
- Output: `dist/dockpilot/jcec-protrans-1.0.0.dpcompose.tar.gz`

- [ ] Build `local/jcec-protrans:1.0.0-amd64` with `docker buildx build --platform linux/amd64 --load`.
- [ ] Pull or create single-platform `postgres:16-alpine-amd64` and `redis:7-alpine-amd64` tags.
- [ ] Verify all exact image tags print `x86_64` from `uname -m` and can be saved by `docker image save`.
- [ ] Run `dockpilot compose-bundle --output dist/dockpilot`.
- [ ] Inspect the archive for `dockpilot.yml`, resolved `docker-compose.yml`, and `images.tar`; report a clear blocker if the matching DockPilot CLI is unavailable.
