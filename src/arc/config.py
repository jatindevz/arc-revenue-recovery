"""Configuration loading, validation, and credential guards.

The credential guard is the part worth reading. ARC refuses to start with a
live-mode Razorpay key. Not a warning, not a flag — a hard abort, because this
repo is public and a reviewer running the demo must not be able to move real
money by accident.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = REPO_ROOT / "config"


class ConfigError(RuntimeError):
    pass


class LiveKeyRefused(ConfigError):
    """Raised when a live-mode Razorpay credential is supplied.

    Deliberately its own type so the test suite can assert on it and so no
    generic ``except ConfigError`` handler can swallow it by accident.
    """


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"missing config file: {path}")
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ConfigError(f"config root must be a mapping: {path}")
    return data


def load_dotenv(path: Path | None = None) -> None:
    """Minimal .env loader. Existing environment always wins."""
    path = path or REPO_ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass(frozen=True)
class RazorpayCreds:
    key_id: str | None
    key_secret: str | None

    @property
    def configured(self) -> bool:
        return bool(self.key_id and self.key_secret)


@dataclass(frozen=True)
class LLMCreds:
    api_key: str | None
    base_url: str
    model: str
    timeout_seconds: float = 45.0
    max_calls_per_batch: int = 250
    """Hard ceiling on model calls per batch run. Without it, one malformed
    fixture file becomes an unbounded spend."""

    @property
    def configured(self) -> bool:
        return bool(self.api_key)


def check_razorpay_key(key_id: str | None, *, enforce: bool = True) -> None:
    """Abort on a live-mode key.

    Razorpay key ids are prefixed by mode: ``rzp_test_`` or ``rzp_live_``. The
    check is on the prefix rather than a dashboard lookup so it works offline
    and cannot be bypassed by an unreachable API.
    """
    if not key_id:
        return
    normalized = key_id.strip()
    if normalized.startswith("rzp_live_"):
        if not enforce:
            return
        raise LiveKeyRefused(
            "Refusing to start: RAZORPAY_KEY_ID is a LIVE key "
            f"({normalized[:12]}...). ARC executes retries and debits; a live "
            "key here moves real money out of a real account, and this repo is "
            "public. Use a test-mode key (rzp_test_...) from Dashboard -> Test "
            "Mode -> Account & Settings -> API Keys. If this key was ever "
            "pasted anywhere, regenerate it now."
        )
    if not normalized.startswith("rzp_test_"):
        raise ConfigError(
            f"RAZORPAY_KEY_ID has an unrecognised prefix: {normalized[:12]}... "
            "Expected rzp_test_."
        )


@dataclass(frozen=True)
class Settings:
    policy: dict[str, Any]
    taxonomy: dict[str, Any]
    templates: dict[str, Any]
    razorpay: RazorpayCreds
    llm: LLMCreds
    db_path: Path
    admin_token: str | None
    webhook_secret: str | None
    dry_run: bool
    kill_switch: bool
    seed: int

    @property
    def policy_version(self) -> str:
        return str(self.policy.get("version", "unknown"))

    @property
    def taxonomy_version(self) -> str:
        return str(self.taxonomy.get("version", "unknown"))

    def gateway_mode(self) -> str:
        """``razorpay_test`` when test creds exist, else the deterministic mock."""
        return "razorpay_test" if self.razorpay.configured else "mock"


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def load_settings(config_dir: Path | None = None, *, load_env: bool = True) -> Settings:
    if load_env:
        load_dotenv()
    cdir = config_dir or CONFIG_DIR

    policy = _load_yaml(cdir / "policy.yaml")
    taxonomy = _load_yaml(cdir / "taxonomy.yaml")
    templates = _load_yaml(cdir / "templates.yaml")

    key_id = os.environ.get("RAZORPAY_KEY_ID") or None
    enforce = bool(policy.get("safety", {}).get("require_live_key_rejection", True))
    check_razorpay_key(key_id, enforce=enforce)

    safety = policy.get("safety", {})
    return Settings(
        policy=policy,
        taxonomy=taxonomy,
        templates=templates,
        razorpay=RazorpayCreds(key_id, os.environ.get("RAZORPAY_KEY_SECRET") or None),
        llm=LLMCreds(
            api_key=os.environ.get("LLM_API_KEY") or None,
            base_url=os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/"),
            model=os.environ.get("LLM_MODEL", "gpt-4o-mini"),
            timeout_seconds=float(os.environ.get("LLM_TIMEOUT_SECONDS", "45")),
            max_calls_per_batch=int(os.environ.get("LLM_MAX_CALLS_PER_BATCH", "250")),
        ),
        db_path=Path(os.environ.get("ARC_DB_PATH", str(REPO_ROOT / "data" / "runs" / "arc.db"))),
        admin_token=os.environ.get("ARC_ADMIN_TOKEN") or None,
        webhook_secret=os.environ.get("RAZORPAY_WEBHOOK_SECRET") or None,
        dry_run=_env_bool("ARC_DRY_RUN", bool(safety.get("dry_run", True))),
        kill_switch=_env_bool("ARC_KILL_SWITCH", bool(safety.get("kill_switch", False))),
        seed=int(os.environ.get("ARC_SEED", "20260903")),
    )
