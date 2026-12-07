"""Runtime configuration.

Every knob the server reads from the environment is resolved here, in one
place, with `.env` support so a deployment sets its secrets in a file or in the
platform's environment tab and never in source. Values are read lazily (plain
functions, not module constants) so tests can redirect the database or the
secret before building an app without an import-order fight.

Variables:
    AEGIS_ENV           dev (default) | prod. Prod refuses to boot on the
                        development pepper.
    AEGIS_DATABASE_URL  postgresql://... selects the Postgres store backend.
                        Anything else is treated as a SQLite file path.
    AEGIS_DB            Legacy SQLite path override; kept because the test
                        suite and existing tooling set it.
    AEGIS_SECRET        Signing pepper for tokens, passwords, offline grants.
    AEGIS_DEMO_MODE     1 enables the scripted rehearsal scenarios. Off by
                        default: the console shows only real traffic.
    AEGIS_SIGNED_IDENTITY
                        1 (default) accepts Ed25519 signed requests (RFC 9421
                        profile) as agent identity alongside bearer tokens.
                        0 runs bearer-only.
    AEGIS_BASE_URL      Where agent processes reach the gateway.
    AEGIS_FX_LIVE       1 enables the live FX refresher. Off by default: the
                        server runs on the persisted last-known-good rates and
                        makes no network calls.
    AEGIS_FX_REFRESH_SECONDS
                        Live refresh interval in seconds (default 3600). Only
                        read when AEGIS_FX_LIVE is on.
    ANTHROPIC_API_KEY   Read by the agent runtime, never by the server.
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

_BACKEND = Path(__file__).resolve().parent
_REPO = _BACKEND.parent

# Real environment variables win over .env files; backend/.env wins over the
# repo-root .env. load_dotenv never overrides an already-set variable, so load
# order encodes that precedence.
load_dotenv(_BACKEND / ".env")
load_dotenv(_REPO / ".env")

DEV_SECRET = "aegis-dev-pepper-change-me"

_TRUTHY = {"1", "true", "yes", "on"}


def env() -> str:
    return os.environ.get("AEGIS_ENV", "dev").strip().lower()


def is_prod() -> bool:
    return env() in ("prod", "production")


def secret() -> str:
    return os.environ.get("AEGIS_SECRET") or DEV_SECRET


def using_dev_secret() -> bool:
    return secret() == DEV_SECRET


def database_url() -> str:
    """Postgres DSN or SQLite file path. AEGIS_DATABASE_URL wins; the legacy
    AEGIS_DB SQLite override stays honored for tests and local tooling."""
    url = os.environ.get("AEGIS_DATABASE_URL", "").strip()
    if url:
        return url
    return os.environ.get("AEGIS_DB", "").strip() or str(_BACKEND / "aegis.db")


def is_postgres_url(url: str) -> bool:
    return url.startswith(("postgres://", "postgresql://"))


def demo_mode() -> bool:
    return os.environ.get("AEGIS_DEMO_MODE", "").strip().lower() in _TRUTHY


def base_url() -> str:
    return os.environ.get("AEGIS_BASE_URL", "http://127.0.0.1:8000").rstrip("/")


def inline_agents() -> bool:
    """Whether the journey engine may run a stage in-process when no external
    agent worker claims it. On by default so a rehearsal or an offline venue
    still runs the whole journey; the console labels which executor acted. Set
    AEGIS_INLINE_AGENTS=0 to require real workers for every action."""
    return os.environ.get("AEGIS_INLINE_AGENTS", "1").strip().lower() in _TRUTHY


def inline_grace_seconds() -> float:
    """How long a task waits for an external worker before the inline fallback
    takes it. A couple of seconds gives real workers first claim without
    stalling a demo. Non-numeric or negative values fall back to the default."""
    raw = os.environ.get("AEGIS_INLINE_GRACE_SECONDS", "").strip()
    try:
        secs = float(raw)
    except ValueError:
        return 2.0
    return secs if secs >= 0 else 2.0


def signed_identity() -> bool:
    """Whether the gateway accepts RFC 9421-style Ed25519 signed requests as an
    agent credential, alongside (never instead of) bearer tokens. On by
    default; set AEGIS_SIGNED_IDENTITY=0 to run bearer-only."""
    return os.environ.get("AEGIS_SIGNED_IDENTITY", "1").strip().lower() in _TRUTHY


def fx_live() -> bool:
    return os.environ.get("AEGIS_FX_LIVE", "0").strip().lower() in _TRUTHY


def fx_refresh_seconds() -> int:
    """Refresh interval in seconds. A missing, non-numeric or non-positive
    value falls back to one hour, so a bad env var never wedges the loop."""
    raw = os.environ.get("AEGIS_FX_REFRESH_SECONDS", "").strip()
    try:
        seconds = int(raw)
    except ValueError:
        return 3600
    return seconds if seconds > 0 else 3600


def assert_boot_safe() -> None:
    """Refuse to start a production server in a state that would betray the
    product's own claims. A warning is not enough: nobody reads a warning on a
    platform dashboard, and this server signs credentials with the pepper."""
    problems: list[str] = []
    if is_prod() and using_dev_secret():
        problems.append("AEGIS_SECRET is unset: refusing to sign credentials "
                        "with the published development pepper in prod.")
    if is_prod() and not is_postgres_url(database_url()):
        problems.append("AEGIS_DATABASE_URL is not Postgres: a prod instance "
                        "on platform-local SQLite loses its audit chain on "
                        "every redeploy.")
    if problems:
        raise SystemExit("[aegis] refusing to boot:\n  - " + "\n  - ".join(problems))
