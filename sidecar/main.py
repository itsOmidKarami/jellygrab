import asyncio
import json
import logging
from contextlib import asynccontextmanager

import downloader
import keepalive
import telegram_bot
from config import settings
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from jellyfin_client import jellyfin
from job_queue import ACTIVE_STATES, queue
from pydantic import BaseModel
from scrapers import nama as scraper
from session_state import status as session_status
from version import API_VERSION, BUILD_VERSION

log = logging.getLogger("jellygrab.api")


def _ensure_cookies_file() -> None:
    """Create an empty cookies JSON on first boot so users can populate it via the plugin UI."""
    target = settings.nama_cookies_file
    if not target or target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{}")


@asynccontextmanager
async def lifespan(_: FastAPI):
    _ensure_cookies_file()
    await scraper.startup()
    background = [asyncio.create_task(keepalive.loop()), asyncio.create_task(telegram_bot.run(_bot_backend()))]
    try:
        yield
    finally:
        for task in background:
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        await scraper.shutdown()


app = FastAPI(title="JellyGrab Sidecar", version=BUILD_VERSION, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class DownloadRequest(BaseModel):
    title: str
    url: str
    kind: str = "unknown"
    year: str | None = None


class SearchHit(BaseModel):
    title: str
    year: str | None
    poster: str | None
    detail_url: str
    kind: str
    in_library: bool
    library_matches: list[dict]


@app.get("/api/health")
async def health() -> dict:
    return {"ok": True}


@app.get("/api/version")
async def api_version() -> dict:
    return {"api": API_VERSION, "build": BUILD_VERSION}


def _norm_title(s: str) -> str:
    return " ".join((s or "").lower().split())


def _is_library_match(hit_title: str, hit_year: str | None, item: dict) -> bool:
    # Jellyfin's searchTerm is a substring/fuzzy match, so "Friends" returns
    # "Friends with Benefits" too. Require an exact normalized title; if a year
    # is present on both sides, it must also agree.
    if _norm_title(hit_title) != _norm_title(item.get("Name", "")):
        return False
    item_year = item.get("ProductionYear")
    return not (hit_year and item_year and str(item_year) != str(hit_year))


@app.get("/api/search")
async def api_search(q: str) -> list[dict]:
    if not q.strip():
        raise HTTPException(400, "query 'q' is required")
    results = await scraper.search(q)
    hits: list[dict] = []
    for r in results:
        try:
            candidates = await jellyfin.search_library(r.title)
        except Exception:  # noqa: BLE001
            candidates = []
        matches = [c for c in candidates if _is_library_match(r.title, r.year, c)]
        hits.append(
            SearchHit(
                **r.to_dict(),
                in_library=bool(matches),
                library_matches=matches,
            ).model_dump()
        )
    return hits


@app.get("/api/options")
async def api_options(detail_url: str) -> list[dict]:
    options = await scraper.get_download_options(detail_url)
    return [o.__dict__ for o in options]


@app.post("/api/download")
async def api_download(req: DownloadRequest) -> dict:
    url = downloader.clean_url(req.url)
    if not url:
        # Series packs carry an empty `url`; their links are in `episodes`.
        raise HTTPException(
            400, "no valid download URL (series packs must be sent to /api/download/series-pack)"
        )
    job_id = await downloader.enqueue(title=req.title, url=url, kind=req.kind, year=req.year)
    return {"job_id": job_id}


class EpisodeRef(BaseModel):
    episode: str | None = None
    url: str


class SeriesPackRequest(BaseModel):
    title: str
    year: str | None = None
    season: str | None = None
    episodes: list[EpisodeRef]


@app.post("/api/download/series-pack")
async def api_download_series_pack(req: SeriesPackRequest) -> dict:
    if not req.episodes:
        raise HTTPException(400, "episodes is required")
    if not any(downloader.clean_url(ep.url) for ep in req.episodes):
        raise HTTPException(400, "no episode has a valid download URL")
    job_ids, skipped = await downloader.enqueue_series_pack(
        title=req.title,
        year=req.year,
        season=req.season,
        episodes=[ep.model_dump() for ep in req.episodes],
    )
    return {"job_ids": job_ids, "skipped": skipped}


@app.get("/api/status/{job_id}")
async def api_status(job_id: str) -> dict:
    job = queue.get(job_id)
    if job is None:
        raise HTTPException(404, "job not found")
    return job.to_dict()


@app.get("/api/jobs")
async def api_jobs() -> list[dict]:
    return [j.to_dict() for j in queue.list()]


@app.post("/api/jobs/{job_id}/cancel")
async def api_job_cancel(job_id: str) -> dict:
    job = queue.get(job_id)
    if job is None:
        raise HTTPException(404, "job not found")
    if job.state not in ACTIVE_STATES:
        raise HTTPException(409, f"job is already {job.state}")
    if not downloader.cancel(job_id):
        # No task to cancel (should not happen); still stop showing it as active.
        await queue.update(job_id, state="cancelled")
    return {"id": job_id, "cancelled": True}


@app.post("/api/jobs/clear")
async def api_jobs_clear() -> dict:
    cleared = await queue.clear_finished()
    return {"cleared": cleared}


def _bot_backend() -> telegram_bot.Backend:
    """The Telegram bot goes through the same route functions as the web UI."""

    async def download(hit: dict, option: dict) -> dict:
        return await api_download(
            DownloadRequest(title=hit["title"], url=option["url"], kind=hit["kind"], year=hit["year"])
        )

    async def download_pack(hit: dict, option: dict) -> dict:
        return await api_download_series_pack(
            SeriesPackRequest(
                title=hit["title"], year=hit["year"], season=option["season"], episodes=option["episodes"]
            )
        )

    return telegram_bot.Backend(
        search=api_search,
        options=api_options,
        download=download,
        download_pack=download_pack,
        jobs=api_jobs,
        cancel=api_job_cancel,
        clear=api_jobs_clear,
    )


@app.get("/api/session-status")
async def api_session_status() -> dict:
    return session_status.to_dict()


class CookieUpdate(BaseModel):
    raw: str | None = None  # full Cookie: header value, e.g. "name=val; name2=val2"
    jar: dict[str, str] | None = None  # alternative: a {name: value} object


def _parse_cookie_header(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in raw.split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            k = k.strip()
            if k:
                out[k] = v.strip()
    return out


@app.post("/api/cookies")
async def api_set_cookies(update: CookieUpdate) -> dict:
    if not settings.nama_cookies_file:
        raise HTTPException(400, "NAMA_COOKIES_FILE is not configured")

    if update.jar:
        jar = {str(k): str(v) for k, v in update.jar.items()}
    elif update.raw:
        jar = _parse_cookie_header(update.raw)
    else:
        raise HTTPException(400, "either 'raw' or 'jar' is required")
    if not jar:
        raise HTTPException(400, "no cookies parsed from input")

    target = settings.nama_cookies_file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(jar, indent=2, ensure_ascii=False))
    scraper._cookie_jar.cache_clear()
    await scraper.reseed_cookies()
    return {"ok": True, "cookies": len(jar)}


@app.post("/api/keepalive/run")
async def api_keepalive_run() -> dict:
    """Force a fresh keepalive ping right now (don't wait for the next interval)."""
    try:
        await keepalive._ping_once()
    except Exception:
        log.exception("manual keepalive check failed")
        return {"ok": False, "error": "keepalive check failed", "status": session_status.to_dict()}
    return {"ok": True, "status": session_status.to_dict()}


if settings.plugin_dir.exists():
    app.mount("/plugin", StaticFiles(directory=str(settings.plugin_dir)), name="plugin")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host=settings.sidecar_host, port=settings.sidecar_port, reload=False)
