"""Fetch a Persian subtitle from subsource.net for a finished download.

The subtitle is saved next to the video as `<video name>.fa.srt`, which Jellyfin
picks up as an external Persian track. Off unless `SUBSOURCE_API_KEY` is set.

SubSource only documents its endpoints, not their parameters or response fields;
those follow Bazarr's SubSource provider.
"""

import asyncio
import io
import logging
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

import httpx
from config import settings

log = logging.getLogger("jellygrab.subtitles")
log.setLevel(logging.INFO)
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    log.addHandler(_h)
    log.propagate = False

API_BASE = "https://api.subsource.net/api/v1"
LANGUAGE = "farsi_persian"
MAX_ATTEMPTS = 5  # uploads to try before giving up on a video
MAX_SRT_BYTES = 5 * 1024 * 1024
MAX_RATE_LIMIT_WAIT_SEC = 60

# One lookup at a time, so a season pack doesn't burst through the API rate limit.
_lock = asyncio.Lock()


@dataclass(frozen=True)
class MediaInfo:
    """What a download is, as needed to look up its subtitle."""

    title: str
    year: str | None = None
    kind: str = "unknown"
    season: int | None = None
    episode: int | None = None


@dataclass(frozen=True)
class _Numbering:
    season: int | None
    first: int | None  # None: a whole season
    last: int | None


_SXXEXX = re.compile(r"(?<![a-z0-9])s(\d{1,2})[ ._-]*e(\d{1,3})(?:[ ._-]*(?:-|e|to)[ ._-]*e?(\d{1,3})(?![0-9a-z]))?", re.I)
_NXNN = re.compile(r"(?<![a-z0-9])(\d{1,2})x(\d{2,3})(?![0-9a-z])", re.I)
_EPISODE = re.compile(r"(?<![a-z0-9])(?:episode|ep|e)[ ._-]*(\d{1,3})(?![0-9a-z])", re.I)
_SEASON = re.compile(r"(?<![a-z0-9])(?:season[ ._-]*|s)(\d{1,2})(?![0-9a-z])", re.I)


def _numbering(name: str) -> _Numbering | None:
    """Season/episode numbers in a release or file name; None if it has none."""
    if m := _SXXEXX.search(name):
        first = int(m[2])
        last = int(m[3]) if m[3] else first
        return _Numbering(int(m[1]), first, last if last >= first else first)
    if m := _NXNN.search(name):
        return _Numbering(int(m[1]), int(m[2]), int(m[2]))
    season_match = _SEASON.search(name)
    season = int(season_match[1]) if season_match else None
    if m := _EPISODE.search(name):
        return _Numbering(season, int(m[1]), int(m[1]))
    if season is not None:
        return _Numbering(season, None, None)
    if re.fullmatch(r"\d{1,2}", name.strip()):  # season packs with "01.srt", "02.srt"
        return _Numbering(None, int(name), int(name))
    return None


def _covers(n: _Numbering, season: int, episode: int) -> bool:
    if n.season is not None and n.season != season:
        return False
    return n.first is None or n.first <= episode <= n.last


def _norm(title: str) -> str:
    return " ".join(re.sub(r"[\W_]+", " ", title.casefold().replace("&", " and ").replace("'", "")).split())


_SEASON_SUFFIX = re.compile(r" (?:season \d+|\w+ season)$")


def _int(value: object) -> int | None:
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def _pick_title(results: list[dict], media: MediaInfo, season: int | None) -> int | None:
    """The movieId of the search result that is this movie or show, or None."""
    is_series = season is not None
    wanted = _norm(media.title)
    year = _int(media.year)
    ranked = []
    for r in results:
        names = {_norm(str(r.get(k) or "")) for k in ("title", "alternateTitle")}
        if is_series:
            names |= {_SEASON_SUFFIX.sub("", n) for n in names}
        if not wanted or wanted not in names or r.get("movieId") is None:
            continue
        kind = str(r.get("type") or "").lower()
        if kind and (kind == "movie") == is_series:
            continue
        r_season = _int(r.get("season"))
        if is_series and r_season and r_season != season:
            continue
        gap = 0
        r_year = _int(r.get("releaseYear"))
        if year and r_year:
            gap = r_year - year
            # Sites disagree by a year on some releases. A show's entry may also
            # carry the year of a later season, but never one before it started.
            if gap < -1 or (gap > 1 and not is_series):
                continue
        ranked.append((abs(gap), len(ranked), r["movieId"]))
    return min(ranked)[2] if ranked else None


_SOURCES = {
    "bluray": ("bluray", "blu ray", "bdrip", "brrip", "bdremux"),
    "web": ("web", "webrip", "webdl", "web dl"),
    "hdtv": ("hdtv", "hdtvrip"),
    "dvd": ("dvd", "dvdrip"),
    "cam": ("cam", "hdcam", "ts", "hdts", "telesync"),
}


def _source(name: str) -> str | None:
    padded = f" {_norm(name)} "
    return next((s for s, words in _SOURCES.items() if any(f" {w} " in padded for w in words)), None)


def _similarity(video_name: str, release: str) -> int:
    """Higher means the release is likelier to be in sync with the video."""
    score = len(set(_norm(video_name).split()) & set(_norm(release).split()))
    ours, theirs = _source(video_name), _source(release)
    if ours and theirs:
        score += 10 if ours == theirs else -10
    return score


def _releases(item: dict) -> list[str]:
    info = item.get("releaseInfo") or []
    return [info] if isinstance(info, str) else [str(r) for r in info]


def _rank_uploads(items: list[dict], video_name: str, season: int | None, episode: int | None) -> list[dict]:
    """Usable uploads, best match first."""
    ranked = []
    for item in items:
        if item.get("subtitleId") is None or item.get("foreignParts"):
            continue
        releases = _releases(item)
        score = max((_similarity(video_name, r) for r in releases), default=0)
        if season is not None and episode is not None:
            numbers = [n for n in map(_numbering, releases) if n]
            if numbers and not any(_covers(n, season, episode) for n in numbers):
                continue
            if not numbers:
                score -= 20
        ranked.append((-score, bool(item.get("hearingImpaired")), len(ranked), item))
    ranked.sort(key=lambda r: r[:3])
    return [r[3] for r in ranked]


def _names_only_this_episode(item: dict, season: int, episode: int) -> bool:
    numbers = [n for n in map(_numbering, _releases(item)) if n]
    return bool(numbers) and all(n.first == n.last == episode and _covers(n, season, episode) for n in numbers)


def _decode(data: bytes) -> str | None:
    """Decode an SRT; None if it isn't one or isn't in Persian script.

    Many Persian subtitles are Windows-1256, which players show as gibberish, so
    everything is converted to UTF-8.
    """
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16", errors="replace")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1256", errors="replace")
    letters = sum(c.isalpha() for c in text)
    persian = sum("\u0600" <= c <= "\u06ff" for c in text)
    return text if "-->" in text and persian * 2 > letters else None


def _extract(data: bytes, video_name: str, season: int | None, episode: int | None, exact: bool) -> str | None:
    """The best Persian SRT in a downloaded archive, or None.

    `exact` means the upload is for this episode alone, so a file without an
    episode number in its name can be trusted to be the right one.
    """
    if not zipfile.is_zipfile(io.BytesIO(data)):
        return _decode(data) if season is None or exact else None
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        ranked = []
        for info in archive.infolist():
            path = Path(info.filename)
            if info.is_dir() or path.suffix.lower() != ".srt" or "__MACOSX" in path.parts:
                continue
            if season is not None and episode is not None:
                n = _numbering(path.stem)
                numbered = n is not None and n.first is not None
                if not (_covers(n, season, episode) if numbered else exact):
                    continue
            ranked.append((-_similarity(video_name, path.stem), len(ranked), info))
        for _, _, info in sorted(ranked, key=lambda r: r[:2]):
            with archive.open(info) as fh:
                raw = fh.read(MAX_SRT_BYTES + 1)
            if len(raw) <= MAX_SRT_BYTES and (text := _decode(raw)):
                return text
    return None


async def _get(client: httpx.AsyncClient, path: str, params: dict | None = None) -> httpx.Response:
    resp = await client.get(API_BASE + path, params=params)
    if resp.status_code == 429:
        wait = _retry_after(resp)
        if wait > MAX_RATE_LIMIT_WAIT_SEC:
            raise RuntimeError(f"SubSource rate limit reached, retry in {wait}s")
        log.info("SubSource rate limit reached, waiting %ss", wait)
        await asyncio.sleep(wait)
        resp = await client.get(API_BASE + path, params=params)
    if resp.status_code in (401, 403):
        raise RuntimeError(f"SubSource refused the request (HTTP {resp.status_code}), check SUBSOURCE_API_KEY")
    if resp.is_error:
        raise RuntimeError(f"HTTP {resp.status_code} from SubSource {path}")
    return resp


def _retry_after(resp: httpx.Response) -> int:
    try:
        return max(1, int(resp.json()["retryAfter"]))
    except (ValueError, KeyError, TypeError):
        return MAX_RATE_LIMIT_WAIT_SEC


async def _get_list(client: httpx.AsyncClient, path: str, params: dict) -> list[dict]:
    body = (await _get(client, path, params)).json()
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list) or body.get("success") is False:
        raise RuntimeError(f"unexpected answer from SubSource {path}: {str(body)[:200]}")
    return data


async def _find(client: httpx.AsyncClient, video_name: str, media: MediaInfo) -> str | None:
    season, episode = media.season, media.episode
    if media.kind != "movie" and (season is None or episode is None):
        n = _numbering(video_name)
        if n and n.season is not None and n.first is not None:
            season, episode = n.season, n.first
    if media.kind == "series" and (season is None or episode is None):
        log.info("%s: can't tell which episode this is, skipping subtitle", video_name)
        return None
    if season is None or episode is None:
        season = episode = None

    search: dict = {"searchType": "text", "q": media.title.lower()}
    if season is not None:
        search["season"] = season
    movie_id = _pick_title(await _get_list(client, "/movies/search", search), media, season)
    if movie_id is None:
        log.info("%s: %r (%s) not found on SubSource", video_name, media.title, media.year)
        return None

    query: dict = {"movieId": movie_id, "language": LANGUAGE, "limit": 100}
    if season is not None:
        query |= {"seasonNumber": season, "episodeNumber": episode}
    uploads = _rank_uploads(await _get_list(client, "/subtitles", query), video_name, season, episode)
    for item in uploads[:MAX_ATTEMPTS]:
        data = (await _get(client, f"/subtitles/{item['subtitleId']}/download")).content
        exact = season is not None and episode is not None and _names_only_this_episode(item, season, episode)
        try:
            text = _extract(data, video_name, season, episode, exact)
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, OSError) as exc:
            log.info("%s: can't unpack SubSource upload %s: %s", video_name, item["subtitleId"], exc)
            continue
        if text:
            return text
        log.info("%s: no usable Persian .srt in SubSource upload %s", video_name, item["subtitleId"])
    return None


async def fetch(video: Path, media: MediaInfo) -> str | None:
    """Save a Persian subtitle beside `video`.

    Returns "downloaded", "exists", "not_found" or "failed", or None if subtitles
    are turned off. Never raises: a missing subtitle must not fail the download.
    """
    if not settings.subsource_api_key:
        return None
    target = video.with_suffix(".fa.srt")
    if target.exists():
        return "exists"
    tmp = target.with_suffix(".srt.part")
    try:
        async with _lock, httpx.AsyncClient(
            headers={"X-API-Key": settings.subsource_api_key, "User-Agent": "JellyGrab"}, timeout=30.0
        ) as client:
            text = await _find(client, video.stem, media)
        if text is None:
            log.info("%s: no Persian subtitle found", video.name)
            return "not_found"
        tmp.write_text(text, encoding="utf-8", newline="")
        tmp.replace(target)
        log.info("%s: subtitle saved -> %s", video.name, target)
        return "downloaded"
    except Exception as exc:  # noqa: BLE001
        expected = isinstance(exc, httpx.HTTPError | RuntimeError)
        log.warning("%s: subtitle lookup failed: %s", video.name, exc or type(exc).__name__, exc_info=not expected)
        return "failed"
    finally:
        tmp.unlink(missing_ok=True)
