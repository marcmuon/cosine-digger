"""Shared configuration for the CLI, setup UI and container entry points."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import tempfile
from types import MappingProxyType
from typing import Any, Literal
from urllib.parse import urlparse

from dotenv import load_dotenv

Source = Literal["default", "settings", "env", "legacy"]
YouTubeTarget = Literal["youtube", "youtube_music"]
ENV_VARS = {
    "home": "COSINE_DIGGER_HOME",
    "db_path": "COSINE_DIGGER_DB",
    "cosine_token": "COSINE_API_TOKEN",
    "discogs_token": "DISCOGS_TOKEN",
    "exa_api_key": "EXA_API_KEY",
    "plex_url": "PLEX_URL",
    "plex_token": "PLEX_TOKEN",
    "music_dir": "COSINE_DIGGER_MUSIC_DIR",
    "ytmusic_auth_path": "COSINE_DIGGER_YTMUSIC_AUTH",
    "youtube_target": "COSINE_DIGGER_YOUTUBE_TARGET",
    "daily_time": "COSINE_DIGGER_DAILY_TIME",
    "weekly_day": "COSINE_DIGGER_WEEKLY_DAY",
    "weekly_time": "COSINE_DIGGER_WEEKLY_TIME",
    "daily_size": "COSINE_DIGGER_DAILY_SIZE",
    "weekly_size": "COSINE_DIGGER_WEEKLY_SIZE",
    "ytmusic_sync_feedback": "COSINE_DIGGER_YTMUSIC_SYNC_FEEDBACK",
    "served_cooldown_days": "COSINE_DIGGER_SERVED_COOLDOWN_DAYS",
    "host": "COSINE_DIGGER_HOST",
    "port": "COSINE_DIGGER_PORT",
}
SECRET_FIELDS = frozenset({"cosine_token", "discogs_token", "exa_api_key", "plex_token"})
SETTINGS_KEYS = ENV_VARS.keys() - {"home"}


def helper_env() -> dict[str, str]:
    """Keep Digger credentials out of external programs without changing the server's environment."""
    env = os.environ.copy()
    for key in (*SECRET_FIELDS, "plex_url"):
        env.pop(ENV_VARS[key], None)
    return env


_CREDENTIAL = re.compile(
    r"(?i)\b(cookie|set-cookie|authorization|x-goog-authuser|x-api-key|api[_-]?key|token|sapisid\w*|\w*sid)"
    r"(\s*[:=]\s*)[^\n]*"
)
_BEARER = re.compile(r"(?i)\b(bearer)(\s+)[^\s'\"]+")
_HEADER_SAFE = re.compile(r"[\x21-\x7e]+")


def scrub(text: str) -> str:
    """Blank anything shaped like a credential header, key=value or bearer token in a message."""
    text = _CREDENTIAL.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", text)
    return _BEARER.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", text)


def _validate_plex_url(value: str) -> str:
    raw = value.strip().rstrip("/")
    try:
        parsed = urlparse(raw)
        _ = parsed.port
    except ValueError:
        raise ValueError(
            "PLEX_URL must be a plain http:// or https:// base URL without credentials, query, or fragment"
        ) from None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "PLEX_URL must be a plain http:// or https:// base URL without credentials, query, or fragment"
        )
    return raw


def usable_key(value: str | None, name: str) -> str | None:
    """A key as it may go into an HTTP header: trimmed, and refused (never
    echoed) when it holds spaces, line breaks or other unusual characters,
    since the HTTP library would quote it back in its error."""
    value = (value or "").strip()
    if value and not _HEADER_SAFE.fullmatch(value):
        raise ValueError(f"{name} contains spaces, line breaks or unusual characters: paste it again")
    return value or None


@dataclass(frozen=True)
class AppConfig:
    home: Path
    db_path: Path
    cosine_token: str | None = field(default=None, repr=False)
    discogs_token: str | None = field(default=None, repr=False)
    exa_api_key: str | None = field(default=None, repr=False)
    plex_url: str | None = None
    plex_token: str | None = field(default=None, repr=False)
    music_dir: Path | None = None
    ytmusic_auth_path: Path = Path("~/.cosine-digger/ytmusic_auth.json")
    youtube_target: YouTubeTarget = "youtube"
    daily_time: str = "06:00"
    weekly_day: str = "mon"
    weekly_time: str = "06:00"
    daily_size: int = 20
    weekly_size: int = 50
    ytmusic_sync_feedback: bool = True
    served_cooldown_days: int | None = None
    host: str = "127.0.0.1"
    port: int = 8765
    sources: Mapping[str, Source] = field(default_factory=lambda: MappingProxyType({}))


# "Mon" and "monday" mean mon; the scheduler compares against these seven.
_DAY_NAMES = {name: name[:3] for name in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")}
_DAY_NAMES.update({short: short for short in list(_DAY_NAMES.values())})

_YOUTUBE_TARGETS: dict[str, YouTubeTarget] = {
    "youtube": "youtube",
    "youtube_music": "youtube_music",
    "youtube-music": "youtube_music",
    "ytmusic": "youtube_music",
    "music": "youtube_music",
}


def normalize_youtube_target(value: str | None) -> YouTubeTarget:
    """Normalize a configured YouTube destination ('youtube' or 'youtube_music')."""
    if value is None:
        return "youtube"
    if not isinstance(value, str):
        raise ValueError(f"youtube_target must be 'youtube' or 'youtube_music', not {value!r}")
    cleaned = value.strip().lower()
    if not cleaned:
        return "youtube"
    normalized = _YOUTUBE_TARGETS.get(cleaned)
    if normalized is None:
        raise ValueError(f"youtube_target must be 'youtube' or 'youtube_music', not {value!r}")
    return normalized


def _read_settings(home: Path) -> dict:
    path = home / "settings.json"
    try:
        settings = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise ValueError(f"{path} is not valid JSON ({exc})") from None
    if not isinstance(settings, dict):
        raise ValueError("settings.json must contain a JSON object")
    return settings


def load_env() -> None:
    """Load the current directory's .env without replacing process values.

    Never search upward from the package: in a checkout that finds the repo's
    own .env, whose keys would then beat the keys saved on the Setup page.
    The server `cosine-digger start` launches gets COSINE_DIGGER_NO_DOTENV=1:
    start has already read this folder's .env into the environment it passes on."""
    if os.environ.get("COSINE_DIGGER_NO_DOTENV") == "1":
        return
    load_dotenv(Path.cwd() / ".env", override=False)


def load_config(environ: Mapping[str, str] | None = None) -> AppConfig:
    """Load cwd's .env without replacing process values, then resolve settings.

    An explicit mapping is isolated from both os.environ and dotenv. HOME and
    COSINE_DIGGER_HOME locate settings.json. The legacy DB, when present, takes
    precedence over the saved/default DB, but never over COSINE_DIGGER_DB.
    """
    if environ is None:
        load_env()
        environ = os.environ
    user_home = Path(environ.get("HOME", str(Path.home())))

    def path(value: str | Path) -> Path:
        value = str(value)
        if value == "~":
            return user_home
        if value.startswith("~/"):
            return user_home / value[2:]
        return Path(value).expanduser()

    settings_home = path(environ.get("COSINE_DIGGER_HOME", user_home / ".cosine-digger"))
    settings = _read_settings(settings_home)
    values: dict[str, Any] = {
        "home": settings_home,
        "cosine_token": None,
        "discogs_token": None,
        "exa_api_key": None,
        "plex_url": None,
        "plex_token": None,
        "music_dir": None,
        "youtube_target": "youtube",
        "daily_time": "06:00",
        "weekly_day": "mon",
        "weekly_time": "06:00",
        "daily_size": 20,
        "weekly_size": 50,
        "ytmusic_sync_feedback": True,
        "served_cooldown_days": None,
        "host": "127.0.0.1",
        "port": 8765,
    }
    sources: dict[str, Source] = {key: "default" for key in ENV_VARS}
    for key, env_key in ENV_VARS.items():
        if key in SETTINGS_KEYS and key in settings:
            values[key] = settings[key]
            sources[key] = "settings"
        if env_key in environ:
            values[key] = environ[env_key]
            sources[key] = "env"

    # A pasted key often carries a newline; it would make an illegal HTTP header.
    for key in SECRET_FIELDS:
        if isinstance(values[key], str):
            values[key] = values[key].strip() or None
    values["home"] = path(values["home"])
    values.setdefault("db_path", values["home"] / "taste.db")
    values.setdefault("ytmusic_auth_path", values["home"] / "ytmusic_auth.json")
    legacy_db = user_home / ".cosine-taste" / "taste.db"
    if "COSINE_DIGGER_DB" not in environ and legacy_db.exists():
        values["db_path"] = legacy_db
        sources["db_path"] = "legacy"
    for key in ("db_path", "ytmusic_auth_path"):
        values[key] = path(values[key])
    values["plex_url"] = (
        _validate_plex_url(str(values["plex_url"])) if values["plex_url"] and str(values["plex_url"]).strip() else None
    )
    values["music_dir"] = path(values["music_dir"]) if values["music_dir"] else None
    for key in ("daily_size", "weekly_size", "port"):
        try:
            values[key] = int(values[key])
        except (ValueError, TypeError):
            raise ValueError(f"{key} must be an integer") from None
    raw_sync = values["ytmusic_sync_feedback"]
    if isinstance(raw_sync, bool):
        values["ytmusic_sync_feedback"] = raw_sync
    elif isinstance(raw_sync, str) and raw_sync.strip().lower() in ("1", "true", "yes", "on"):
        values["ytmusic_sync_feedback"] = True
    elif isinstance(raw_sync, str) and raw_sync.strip().lower() in ("0", "false", "no", "off", ""):
        values["ytmusic_sync_feedback"] = False
    else:
        raise ValueError(f"ytmusic_sync_feedback must be a boolean, not {raw_sync!r}")
    raw_cooldown = values["served_cooldown_days"]
    if raw_cooldown is None or (
        isinstance(raw_cooldown, str) and raw_cooldown.strip().lower() in ("", "none", "off", "0")
    ):
        values["served_cooldown_days"] = None
    else:
        if isinstance(raw_cooldown, bool):
            raise ValueError(f"served_cooldown_days must be a positive integer or None, not {raw_cooldown!r}")
        try:
            days = int(raw_cooldown)
        except (ValueError, TypeError):
            raise ValueError(f"served_cooldown_days must be a positive integer or None, not {raw_cooldown!r}") from None
        if days < 0:
            raise ValueError(f"served_cooldown_days must be >= 0, not {days}")
        values["served_cooldown_days"] = days or None
    # The Setup page checks these on save; .env, exported variables and a hand-edited
    # settings.json arrive here unchecked, and a bad one failed every scheduler tick.
    for key in ("daily_time", "weekly_time"):
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", str(values[key])):
            raise ValueError(f"{key} must be a 24-hour HH:MM time such as 06:00, not {values[key]!r}")
    day = str(values["weekly_day"]).strip().lower()
    values["weekly_day"] = _DAY_NAMES.get(day, day)
    if values["weekly_day"] not in _DAY_NAMES.values():
        raise ValueError(f"weekly_day must be one of mon, tue, wed, thu, fri, sat, sun, not {day!r}")
    values["youtube_target"] = normalize_youtube_target(values["youtube_target"])
    return AppConfig(**values, sources=MappingProxyType(sources))


def save_settings(updates: dict, home: Path) -> None:
    """Merge known settings and atomically replace a private settings file."""
    if updates.keys() - SETTINGS_KEYS:
        raise ValueError("Unknown settings keys")
    home = home.expanduser()
    settings = _read_settings(home)
    settings.update(updates)
    payload = json.dumps(settings, indent=2) + "\n"
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    home.chmod(0o700)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=home, delete=False) as tmp:
            temp_path = Path(tmp.name)
            os.fchmod(tmp.fileno(), 0o600)
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        temp_path.replace(home / "settings.json")
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def ensure_env(cfg: AppConfig) -> None:
    """Make saved credentials available to clients that still read the env."""
    for key in SECRET_FIELDS:
        value = getattr(cfg, key)
        if value is not None:
            os.environ.setdefault(ENV_VARS[key], value)
