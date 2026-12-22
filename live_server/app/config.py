# This file is part of g0v/OpenTransLive.
# Copyright (c) 2025 Sean Gau <rrtw0627@gmail.com>
# Licensed under the GNU AGPL v3.0
# See LICENSE for details.
"""Application configuration, loaded from secret/config.toml.

Copy secret/config.example.toml to secret/config.toml and fill in your values::

    cp app/secret/config.example.toml app/secret/config.toml

This module only parses config.toml into the module-level settings the rest of
the app imports (SETTINGS, EMAIL_SETTINGS, MONGODB_SETTINGS, REALTIME_SETTINGS,
SCRIBE_SETTINGS, REDIS_URL, IS_PRODUCTION), so those imports keep working unchanged.

Any value can be overridden by an environment variable of the same name (e.g.
OPENAI_API_KEY, SMTP_HOST, REDIS_URL); the env value is coerced to match the
type of its configured or committed default value.
"""
import math
import os
import tomllib
from pathlib import Path

_SECRET_DIR = Path(__file__).with_name("secret")

# Deployment mode, shared by every module that needs to behave differently in
# production (Secure cookies, strict Socket.IO CORS, no dev-only debug logging).
# Defined once here so the polarity can't drift between call sites.
IS_PRODUCTION = os.environ.get("ENVIRONMENT", "development").strip().lower() == "production"

SOURCE_CODE_URL = os.environ.get("SOURCE_CODE_URL", "").strip()
if IS_PRODUCTION and not SOURCE_CODE_URL:
    raise RuntimeError(
        "SOURCE_CODE_URL must point to the corresponding source of the deployed version."
    )
if not SOURCE_CODE_URL:
    SOURCE_CODE_URL = "https://github.com/g0v/OpenTransLive"

# Optional operator-provided technical support contact. The homepage always
# lists the project maintainer; this adds an external support link without
# presenting commercial plans or a sales pitch.
PROFESSIONAL_SERVICES_URL = os.environ.get("PROFESSIONAL_SERVICES_URL", "").strip()

# Optional directory of per-deployment template overrides, searched before
# app/templates. A file there with the same relative path (e.g.
# partials/realtime_access.html) replaces the default one, so a community
# instance can carry its own wording without forking the shared templates.
SITE_TEMPLATES_DIR = os.environ.get("SITE_TEMPLATES_DIR", "").strip()
if SITE_TEMPLATES_DIR and not Path(SITE_TEMPLATES_DIR).is_dir():
    raise RuntimeError(f"SITE_TEMPLATES_DIR is not a directory: {SITE_TEMPLATES_DIR}")


def load_secret_toml(name: str, *, example_fallback: bool = False) -> dict:
    """Parse ``secret/<name>.toml`` into a dict.

    When ``example_fallback`` is set and the file is absent, fall back to the
    committed ``secret/<name>.example.toml`` (for files that ship working
    defaults); otherwise a missing file is a hard error prompting the copy.
    """
    path = _SECRET_DIR / f"{name}.toml"
    if example_fallback and not path.exists():
        path = _SECRET_DIR / f"{name}.example.toml"
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        raise RuntimeError(
            f"{path} not found. Copy secret/{name}.example.toml to "
            f"secret/{name}.toml and fill in your values."
        )


_SCRIBE_DEFAULTS = load_secret_toml("config.example")["scribe_settings"]
_CONFIG = load_secret_toml("config")


def _coerce(sample, raw: str):
    """Coerce an env string to match the type of the config.toml value."""
    if isinstance(sample, bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(sample, int):
        return int(raw)
    if isinstance(sample, float):
        return float(raw)
    if isinstance(sample, list):
        return [x.strip() for x in raw.split(",") if x.strip()]
    return raw


def _apply_env(key: str, value):
    """Override a value from the environment, keeping the original type."""
    raw = os.environ.get(key)
    return _coerce(value, raw) if raw is not None else value


for _section in _CONFIG.values():
    if isinstance(_section, dict):
        for _key, _value in _section.items():
            _section[_key] = _apply_env(_key, _value)
    # top-level scalars (e.g. redis_url) handled below

SETTINGS: dict = _CONFIG.get("settings", {})
EMAIL_SETTINGS: dict = _CONFIG.get("email_settings", {})
MONGODB_SETTINGS: dict = _CONFIG.get("mongodb_settings", {})
REALTIME_SETTINGS: dict = _CONFIG.get("realtime_settings", {})

_configured_scribe_settings = _CONFIG.get("scribe_settings", {})
SCRIBE_SETTINGS: dict = dict(_SCRIBE_DEFAULTS)

# Preserve deployments created from the old example, where the partial cadence
# lived under [realtime_settings] as PARTIAL_INTERVAL. An explicitly configured
# new key wins; its environment override is applied below and wins over both.
if "PARTIAL_INTERVAL_SECS" not in _configured_scribe_settings:
    if (legacy_partial_interval := os.environ.get("PARTIAL_INTERVAL")) is not None:
        SCRIBE_SETTINGS["PARTIAL_INTERVAL_SECS"] = _coerce(
            SCRIBE_SETTINGS["PARTIAL_INTERVAL_SECS"], legacy_partial_interval
        )
    elif "PARTIAL_INTERVAL" in REALTIME_SETTINGS:
        SCRIBE_SETTINGS["PARTIAL_INTERVAL_SECS"] = REALTIME_SETTINGS[
            "PARTIAL_INTERVAL"
        ]

SCRIBE_SETTINGS.update(_configured_scribe_settings)
for _key, _value in SCRIBE_SETTINGS.items():
    SCRIBE_SETTINGS[_key] = _apply_env(_key, _value)

for _key in ("RECONNECT_BASE_DELAY_SECS", "RECONNECT_MAX_DELAY_SECS"):
    _value = SCRIBE_SETTINGS[_key]
    if (
        isinstance(_value, bool)
        or not isinstance(_value, (int, float))
        or not math.isfinite(_value)
        or _value <= 0
    ):
        raise RuntimeError(
            f"scribe_settings.{_key} must be a finite number greater than zero"
        )

for _key in ("PARTIAL_MIN_WORDS", "SENTENCE_CUT_SECS", "MAX_SEGMENT_SECS"):
    _value = SCRIBE_SETTINGS[_key]
    if (
        isinstance(_value, bool)
        or not isinstance(_value, (int, float))
        or not math.isfinite(_value)
        or _value < 0
    ):
        raise RuntimeError(
            f"scribe_settings.{_key} must be a finite number of at least zero"
        )

REDIS_URL: str = str(_apply_env("REDIS_URL", _CONFIG.get("redis_url", "redis://redis:6379")))
