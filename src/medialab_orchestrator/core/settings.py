"""Runtime settings: the declared tunables, their JSON override store, and the
live application onto ``config``.

Only keys in ``SETTINGS`` are visible to the API. Overrides persist on the
data volume and are applied at import, so a restart keeps them; the health
poll reads ``config`` on every tick, so a change applies at the next tick.
"""

import json
from collections.abc import Callable
from enum import Enum
from pathlib import Path
from typing import Any

from medialab_contracts import (
    PICK_RESOLUTIONS,
    NoticeDetail,
    SettingSource,
    SettingSpec,
    SettingType,
    SettingValue,
    SettingView,
)

from medialab_orchestrator.core.config import AppConfig, config
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.core.web_address import complete_web_address

SERVICE_NAME = "medialab-orchestrator"
_APPLIES_NEXT_TICK = "next health-poll tick"
_APPLIES_NEXT_FOLLOW_TICK = "next follow tick"
_APPLIES_NEXT_DOWNLOAD = "next download"
_ONE_YEAR_DAYS = 365

_APPLIES_NEXT_NOTICE = "next message"

_ONE_HOUR_SECONDS = 3600
_ONE_WEEK_SECONDS = 7 * 24 * _ONE_HOUR_SECONDS
_ONE_WEEK_HOURS = 7 * 24
_MIN_OVERDUE_MINUTES = 5
_MAX_OVERDUE_MINUTES = 24 * 60
_MAX_SUBMISSIONS_PER_TICK = 20
_MAX_SEEDERS = 1000
_MAX_LIMIT_GB = 100_000
# Bounded like torrent-downloader's search_timeout_seconds, which these override per search.
_MIN_SEARCH_TIMEOUT_SECONDS = 5
_MAX_SEARCH_TIMEOUT_SECONDS = 120

SETTINGS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="health_poll_interval_seconds",
        type=SettingType.INT,
        min=0,
        max=3600,
        description="Seconds between health-poll ticks; 0 pauses the poll.",
        applies=_APPLIES_NEXT_TICK,
    ),
    SettingSpec(
        key="auto_resume_max",
        type=SettingType.INT,
        min=0,
        max=10,
        description="How many times a stalled download is resumed before it needs attention.",
        applies=_APPLIES_NEXT_TICK,
    ),
    SettingSpec(
        key="auto_retry_max",
        type=SettingType.INT,
        min=0,
        max=10,
        description="How many times a failed job is retried before it needs attention.",
        applies=_APPLIES_NEXT_TICK,
    ),
    SettingSpec(
        key="dead_copy_hours",
        type=SettingType.INT,
        min=0,
        max=_ONE_WEEK_HOURS,
        description=(
            "Hours without any data after which somebody is asked about a download that stopped "
            "partway and that nobody shares, twice as many while a tracker lists somebody; "
            "0 turns this off."
        ),
        applies=_APPLIES_NEXT_TICK,
    ),
    SettingSpec(
        key="unstarted_copy_hours",
        type=SettingType.INT,
        min=0,
        max=_ONE_WEEK_HOURS,
        description=(
            "Hours after which a download that never got any data and that nobody shares is "
            "replaced, or asked about when a person chose it, twice as many while a tracker "
            "lists somebody; 0 turns this off."
        ),
        applies=_APPLIES_NEXT_TICK,
    ),
    SettingSpec(
        key="preferred_resolution",
        type=SettingType.CHOICE,
        choices=list(PICK_RESOLUTIONS),
        description="Resolution that Add to Library looks for first.",
        applies=_APPLIES_NEXT_DOWNLOAD,
    ),
    SettingSpec(
        key="limit_request_gb",
        type=SettingType.INT,
        min=1,
        max=_MAX_LIMIT_GB,
        description="GB of one title that a general user may add; an admin decides about more.",
        applies=_APPLIES_NEXT_DOWNLOAD,
    ),
    SettingSpec(
        key="limit_free_disk_gb",
        type=SettingType.INT,
        min=0,
        max=_MAX_LIMIT_GB,
        description="GB of the disk that downloads of a general user leave free.",
        applies=_APPLIES_NEXT_DOWNLOAD,
    ),
    SettingSpec(
        key="follow_poll_interval_seconds",
        type=SettingType.INT,
        min=0,
        max=_ONE_WEEK_SECONDS,
        description="Seconds between follow-poll ticks; 0 pauses the poll.",
        applies=_APPLIES_NEXT_FOLLOW_TICK,
    ),
    SettingSpec(
        key="follow_max_submissions_per_tick",
        type=SettingType.INT,
        min=1,
        max=_MAX_SUBMISSIONS_PER_TICK,
        description="How many downloads of one followed show are going at the same time.",
        applies=_APPLIES_NEXT_FOLLOW_TICK,
    ),
    SettingSpec(
        key="follow_delay_hours",
        type=SettingType.INT,
        min=0,
        max=_ONE_WEEK_HOURS,
        description="Hours after an episode's air date before a follow fetches it.",
        applies=_APPLIES_NEXT_FOLLOW_TICK,
    ),
    SettingSpec(
        key="follow_minimum_seeders",
        type=SettingType.INT,
        min=0,
        max=_MAX_SEEDERS,
        description="Seeder floor for automatic picks, separate from manual search.",
        applies=_APPLIES_NEXT_FOLLOW_TICK,
    ),
    SettingSpec(
        key="movie_check_interval_hours",
        type=SettingType.INT,
        min=1,
        max=_ONE_WEEK_HOURS,
        description="Hours between two searches for the same movie.",
        applies=_APPLIES_NEXT_FOLLOW_TICK,
    ),
    SettingSpec(
        key="movie_home_fallback_days",
        type=SettingType.INT,
        min=0,
        max=_ONE_YEAR_DAYS,
        description=(
            "Days after its cinema release a movie counts as out at home when TMDB does not say."
        ),
        applies=_APPLIES_NEXT_FOLLOW_TICK,
    ),
    SettingSpec(
        key="follow_pack_minimum_seeders",
        type=SettingType.INT,
        min=0,
        max=_MAX_SEEDERS,
        description="Seeder floor for a season pack pick.",
        applies=_APPLIES_NEXT_FOLLOW_TICK,
    ),
    SettingSpec(
        key="follow_pack_timeout_seconds",
        type=SettingType.INT,
        min=_MIN_SEARCH_TIMEOUT_SECONDS,
        max=_MAX_SEARCH_TIMEOUT_SECONDS,
        description="Search timeout for a season pack pick.",
        applies=_APPLIES_NEXT_FOLLOW_TICK,
    ),
    SettingSpec(
        key="follow_pack_retry_timeout_seconds",
        type=SettingType.INT,
        min=_MIN_SEARCH_TIMEOUT_SECONDS,
        max=_MAX_SEARCH_TIMEOUT_SECONDS,
        description="Search timeout when the user retries a missing pack with a longer search.",
        applies=_APPLIES_NEXT_FOLLOW_TICK,
    ),
    SettingSpec(
        key="follow_pack_retry_minimum_seeders",
        type=SettingType.INT,
        min=0,
        max=_MAX_SEEDERS,
        description="Seeder floor when the user retries a missing pack with fewer seeders.",
        applies=_APPLIES_NEXT_FOLLOW_TICK,
    ),
    SettingSpec(
        key="media_notice_detail",
        type=SettingType.CHOICE,
        choices=[detail.value for detail in NoticeDetail],
        description=(
            "Discord message when new media is ready: off, discreet (no titles) "
            "or full (names the title)."
        ),
        applies=_APPLIES_NEXT_NOTICE,
    ),
    SettingSpec(
        key="notice_overdue_minutes",
        type=SettingType.INT,
        min=_MIN_OVERDUE_MINUTES,
        max=_MAX_OVERDUE_MINUTES,
        description="Minutes an undelivered message or a silent bot is allowed before a warning.",
        applies="immediately",
    ),
    SettingSpec(
        key="web_address",
        type=SettingType.STR,
        description=(
            "Address of this web page at home, which the Discord bot gives to approved people, "
            "for example http://192.168.1.20:8081. Reserve the computer's address in your router "
            "(DHCP reservation), so that it stays the same."
        ),
        applies="immediately",
    ),
)

_SPECS: dict[str, SettingSpec] = {spec.key: spec for spec in SETTINGS}
# What the type of a setting does not say. Raises ``ValueError`` with the reason.
_COMPLETE: dict[str, Callable[[str], str]] = {"web_address": complete_web_address}


class UnknownSettingError(KeyError):
    """The key is not a declared setting."""


def _wire(value: Any) -> SettingValue:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _typed(key: str, value: SettingValue) -> Any:
    annotation = AppConfig.model_fields[key].annotation
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return annotation(value)
    return value


def _checked(spec: SettingSpec, raw: Any) -> SettingValue:
    value = spec.coerce(raw)
    complete = _COMPLETE.get(spec.key)
    return value if complete is None else complete(str(value))


class SettingsStore:
    """Overrides as one JSON document. Missing or unreadable means no overrides."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def load(self) -> dict[str, SettingValue]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as error:
            app_logger.warning("Settings store unreadable, ignoring it: %s", error)
            return {}
        return data if isinstance(data, dict) else {}

    def save(self, overrides: dict[str, SettingValue]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(overrides, indent=2, sort_keys=True), encoding="utf-8")


class RuntimeSettings:
    """The declared settings applied onto a live ``AppConfig``."""

    def __init__(self, cfg: AppConfig, store: SettingsStore) -> None:
        self._config = cfg
        self._store = store
        for key in _COMPLETE:
            self._check_env(key)
        self._env_values: dict[str, SettingValue] = {
            key: _wire(getattr(cfg, key)) for key in _SPECS
        }
        self._overrides: dict[str, SettingValue] = {}
        for key, raw in store.load().items():
            spec = _SPECS.get(key)
            if spec is None:
                continue
            try:
                self._overrides[key] = _checked(spec, raw)
            except ValueError as error:
                app_logger.warning("Stored setting ignored: %s", error)
        for key, value in self._overrides.items():
            setattr(cfg, key, _typed(key, value))

    def _check_env(self, key: str) -> None:
        """An unusable value in the .env counts as not set."""
        default = AppConfig.model_fields[key].default
        value = getattr(self._config, key)
        if value == default:
            return
        try:
            setattr(self._config, key, _checked(_SPECS[key], value))
        except ValueError as error:
            app_logger.warning("%s in the .env ignored: %s", key.upper(), error)
            setattr(self._config, key, default)

    def spec(self, key: str) -> SettingSpec:
        try:
            return _SPECS[key]
        except KeyError as error:
            raise UnknownSettingError(key) from error

    def view(self, key: str) -> SettingView:
        spec = self.spec(key)
        default = _wire(AppConfig.model_fields[key].default)
        if key in self._overrides:
            source = SettingSource.OVERRIDE
        elif self._env_values[key] != default:
            source = SettingSource.ENV
        else:
            source = SettingSource.DEFAULT
        return SettingView(
            key=key,
            value=_wire(getattr(self._config, key)),
            default=default,
            source=source,
            type=spec.type,
            description=spec.description,
            applies=spec.applies,
            choices=spec.choices,
            min=spec.min,
            max=spec.max,
        )

    def views(self) -> list[SettingView]:
        return [self.view(spec.key) for spec in SETTINGS]

    def set(self, key: str, raw: Any) -> SettingView:
        """Validate, persist, apply. ``ValueError`` carries the reason."""
        value = _checked(self.spec(key), raw)
        self._overrides[key] = value
        self._store.save(self._overrides)
        setattr(self._config, key, _typed(key, value))
        app_logger.info("Setting %s set to %r.", key, value)
        return self.view(key)

    def reset(self, key: str) -> SettingView:
        """Drop the override; the .env value (or default) applies again."""
        self.spec(key)
        if self._overrides.pop(key, None) is not None:
            self._store.save(self._overrides)
        setattr(self._config, key, _typed(key, self._env_values[key]))
        app_logger.info("Setting %s reset.", key)
        return self.view(key)


runtime_settings = RuntimeSettings(config, SettingsStore(Path(config.settings_path)))
