import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    jellyfin_url: str
    jellyfin_api_key: str
    jellyfin_user_id: str
    download_dir: Path
    movies_dir: Path
    tv_dir: Path
    sidecar_host: str
    sidecar_port: int
    nama_base_url: str
    nama_cookie: str
    nama_cookies_file: Path | None
    nama_user_agent: str
    plugin_dir: Path
    keepalive_interval_sec: int
    flaresolverr_url: str
    flaresolverr_session: str
    flaresolverr_timeout_ms: int
    max_concurrent_downloads: int
    subsource_api_key: str
    subtitle_languages: tuple[str, ...]
    telegram_bot_token: str
    telegram_allowed_users: tuple[str, ...]


def _split(value: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in value.split(",") if part.strip())


def load_settings() -> Settings:
    cookies_file = Path(os.environ["NAMA_COOKIES_FILE"]) if os.getenv("NAMA_COOKIES_FILE") else None
    return Settings(
        jellyfin_url=os.getenv("JELLYFIN_URL", "http://jellyfin:8096").rstrip("/"),
        jellyfin_api_key=os.getenv("JELLYFIN_API_KEY", ""),
        jellyfin_user_id=os.getenv("JELLYFIN_USER_ID", ""),
        download_dir=Path(os.getenv("DOWNLOAD_DIR", "/media/downloads")),
        movies_dir=Path(os.getenv("MOVIES_DIR", "/media/Movies")),
        tv_dir=Path(os.getenv("TV_DIR", "/media/TV Shows")),
        sidecar_host=os.getenv("SIDECAR_HOST", "0.0.0.0"),
        sidecar_port=int(os.getenv("SIDECAR_PORT", "8765")),
        nama_base_url=os.getenv("NAMA_BASE_URL", "https://30nama.com").rstrip("/"),
        nama_cookie=os.getenv("NAMA_COOKIE", ""),
        nama_cookies_file=cookies_file,
        nama_user_agent=os.getenv(
            "NAMA_USER_AGENT",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        ),
        plugin_dir=Path(os.getenv("PLUGIN_DIR", "/app/jellyfin-plugin")),
        keepalive_interval_sec=int(os.getenv("KEEPALIVE_INTERVAL_SEC", "1800")),
        flaresolverr_url=os.getenv("FLARESOLVERR_URL", "http://flaresolverr:8191").rstrip("/"),
        flaresolverr_session=os.getenv("FLARESOLVERR_SESSION", "jellygrab"),
        flaresolverr_timeout_ms=int(os.getenv("FLARESOLVERR_TIMEOUT_MS", "60000")),
        # 0 or less would block every download forever, so floor at 1.
        max_concurrent_downloads=max(1, int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "3"))),
        subsource_api_key=os.getenv("SUBSOURCE_API_KEY", "").strip(),
        subtitle_languages=_split(os.getenv("SUBTITLE_LANGUAGES", "fa")),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_allowed_users=_split(os.getenv("TELEGRAM_ALLOWED_USERS", "")),
    )


settings = load_settings()
