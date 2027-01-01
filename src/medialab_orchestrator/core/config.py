"""Application configuration loaded from environment variables and an optional .env file.

Every field is optional at import time (CI has no .env and no secrets) but the
service does not function without real downstream URLs/keys at runtime.
"""

from medialab_contracts import DEFAULT_FOLLOW_RESOLUTION, NoticeDetail
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppConfig(BaseSettings):
    """Orchestrator configuration parameters."""

    model_config = SettingsConfigDict(env_file=".env")

    api_key: str | None = Field(default=None)
    api_host: str = Field(default="0.0.0.0")
    api_port: int = Field(default=8000)

    torrent_downloader_url: str | None = Field(default=None)
    torrent_downloader_api_key: str | None = Field(default=None)

    medialab_jellyfin_url: str | None = Field(default=None)
    medialab_jellyfin_api_key: str | None = Field(default=None)

    media_mount_path: str = Field(default="/media")
    # The same folder as the host names it, which is how Jellyfin does too.
    # Deleting from the library is refused without it.
    media_host_dir: str | None = Field(default=None)
    db_path: str = Field(default="./data/orchestrator.db")
    # Runtime setting overrides (see core/settings.py); lives on the data volume.
    settings_path: str = Field(default="./data/settings.json")
    # Last seen credential states and the bot's login report, beside the settings store.
    credentials_path: str = Field(default="./data/credentials.json")

    # Health poll (stuck-download remediation). 0 disables the poll.
    health_poll_interval_seconds: float = Field(default=300.0)
    auto_resume_max: int = Field(default=3)
    auto_retry_max: int = Field(default=2)
    # A job still without a torrent hash this long after submit never reached
    # qBittorrent; the health poll flags it NEEDS_ATTENTION.
    unsubmitted_grace_seconds: float = Field(default=600.0)

    # A download that stopped partway and got no data for so long is asked about when
    # nobody shares it, or after twice as long while a tracker lists somebody; 0 never asks.
    dead_copy_hours: int = Field(default=6)
    # The same for one that never got any data; that is replaced.
    unstarted_copy_hours: int = Field(default=1)

    # Resolution of a one-tap download, unless the title's own options say another.
    preferred_resolution: str = Field(default=DEFAULT_FOLLOW_RESOLUTION)

    # What a general user may add without an admin.
    limit_request_gb: int = Field(default=100)
    limit_free_disk_gb: int = Field(default=50)

    # Follow poll (auto-download of shows and movies). 0 pauses the poll.
    follow_poll_interval_seconds: int = Field(default=21600)
    follow_max_submissions_per_tick: int = Field(default=3)
    follow_delay_hours: int = Field(default=12)
    follow_minimum_seeders: int = Field(default=50)
    movie_check_interval_hours: int = Field(default=12)
    # A movie without a home release date on TMDB counts as out at home this
    # long after its cinema release.
    movie_home_fallback_days: int = Field(default=180)
    # Season packs for the complete seasons of a follow, and the two retry profiles.
    follow_pack_minimum_seeders: int = Field(default=20)
    follow_pack_timeout_seconds: int = Field(default=30)
    follow_pack_retry_timeout_seconds: int = Field(default=90)
    follow_pack_retry_minimum_seeders: int = Field(default=5)

    # Private Discord messages when new media is ready, sent by medialab-bot.
    media_notice_detail: NoticeDetail = Field(default=NoticeDetail.DISCREET)
    notice_overdue_minutes: int = Field(default=60)
    # What the bot answers when someone asks for the web page. No container can
    # see the host's own address, so it is written down.
    web_address: str = Field(default="")

    # Discord channel webhook for credential warnings and missing season packs;
    # unset means neither is posted.
    discord_notify_webhook_url: str | None = Field(default=None)


config: AppConfig = AppConfig()
