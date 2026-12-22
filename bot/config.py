from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Telegram
    bot_token: str = Field(..., description="Telegram Bot API token from @BotFather")
    bot_mode: Literal["ALL", "ONLY_MESSAGE", "ONLY_INLINE"] = Field(
        default="ALL",
        description="Operating mode: ALL, ONLY_MESSAGE, or ONLY_INLINE",
    )
    storage_channel_id: int | None = Field(
        default=None,
        description="Private channel ID where the bot uploads audio once to obtain a reusable file_id",
    )
    delete_storage_message: bool = Field(
        default=True,
        description="Delete the uploaded message from storage_channel_id after sending to the user",
    )

    # Spotify API (optional - falls back to iTunes + YouTube Music when unset)
    spotify_client_id: str | None = None
    spotify_client_secret: str | None = None
    spotify_market: str = "US"

    # Performance & storage
    download_workers: int = Field(default=4, ge=1, le=16)
    download_timeout_sec: int = Field(default=25, ge=5, le=120)
    download_cooldown_sec: int = Field(
        default=60,
        ge=0,
        le=3600,
        description="Per-user cooldown in seconds between uncached track downloads (0 = disabled)",
    )
    max_file_size_mb: int = Field(default=49, ge=1, le=50)
    temp_dir: Path = Path("./tmp")
    db_path: Path = Path("./data/sporiler.db")
    inline_results_limit: int = Field(default=10, ge=1, le=20)
    search_cache_ttl_sec: int = Field(default=600, ge=30, le=86400)
    audio_format: Literal["m4a_fast", "mp3"] = "m4a_fast"
    ytdlp_cookies_file: Path | None = None
    proxy_url: str | None = None
    log_level: str = "INFO"

    @field_validator("bot_mode", mode="before")
    @classmethod
    def _normalize_bot_mode(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("storage_channel_id", mode="before")
    @classmethod
    def _empty_int_to_none(cls, value: object) -> object:
        if value in ("", None):
            return None
        return value

    @field_validator(
        "spotify_client_id",
        "spotify_client_secret",
        "ytdlp_cookies_file",
        "proxy_url",
        mode="before",
    )
    @classmethod
    def _empty_str_to_none(cls, value: object) -> object:
        if value == "":
            return None
        return value

    @property
    def has_spotify_credentials(self) -> bool:
        return bool(self.spotify_client_id and self.spotify_client_secret)

    @property
    def has_storage_channel(self) -> bool:
        return self.storage_channel_id is not None

    @property
    def max_file_size_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024

    def ensure_dirs(self) -> None:
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
