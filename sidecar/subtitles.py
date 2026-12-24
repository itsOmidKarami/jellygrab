"""Fetch subtitles from subsource.net for a finished download.

Each language in `SUBTITLE_LANGUAGES` is saved next to the video as
`<video name>.<language>.srt`, which Jellyfin picks up as an external track.
Off unless `SUBSOURCE_API_KEY` is set.

SubSource only documents its endpoints, not their parameters or response fields;
those follow Bazarr's SubSource provider.
"""

import asyncio
import io
import logging
import re
import zipfile
from collections.abc import Iterable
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
MAX_ATTEMPTS = 5  # uploads to try per language before giving up
MAX_SRT_BYTES = 5 * 1024 * 1024
MAX_RATE_LIMIT_WAIT_SEC = 60

# One lookup at a time, so a season pack doesn't burst through the API rate limit.
_lock = asyncio.Lock()


@dataclass(frozen=True)
class Language:
    name: str  # as SubSource spells it
    encoding: str = "cp1252"  # what its non-UTF-8 subtitles usually are
    script: str | None = "a-z\u00c0-\u024f\u1e00-\u1eff"  # its letters; None if it uses several scripts


_ARABIC = "\u0600-\u06ff"
_CYRILLIC = "\u0400-\u04ff"

# Keyed by the code used in SUBTITLE_LANGUAGES and in the file name.
LANGUAGES = {
    "ar": Language("arabic", "cp1256", _ARABIC),
    "bg": Language("bulgarian", "cp1251", _CYRILLIC),
    "bs": Language("bosnian", "cp1250"),
    "ca": Language("catalan"),
    "cs": Language("czech", "cp1250"),
    "da": Language("danish"),
    "de": Language("german"),
    "el": Language("greek", "cp1253", "\u0370-\u03ff"),
    "en": Language("english"),
    "es": Language("spanish"),
    "et": Language("estonian", "cp1257"),
    "eu": Language("basque"),
    "fa": Language("farsi_persian", "cp1256", _ARABIC),
    "fi": Language("finnish"),
    "fr": Language("french"),
    "he": Language("hebrew", "cp1255", "\u0590-\u05ff"),
    "hi": Language("hindi", "utf-8", "\u0900-\u097f"),
    "hr": Language("croatian", "cp1250"),
    "hu": Language("hungarian", "cp1250"),
    "id": Language("indonesian"),
    "is": Language("icelandic"),
    "it": Language("italian"),
    "ja": Language("japanese", "cp932", "\u3040-\u30ff\u4e00-\u9fff"),
    "ko": Language("korean", "cp949", "\uac00-\ud7a3"),
    "ku": Language("kurdish", "cp1256", None),
    "lt": Language("lithuanian", "cp1257"),
    "lv": Language("latvian", "cp1257"),
    "mk": Language("macedonian", "cp1251", _CYRILLIC),
    "ms": Language("malay"),
    "nl": Language("dutch"),
    "no": Language("norwegian"),
    "pl": Language("polish", "cp1250"),
    "pt": Language("portuguese"),
    "pt-BR": Language("brazilian_portuguese"),
    "ro": Language("romanian", "cp1250"),
    "ru": Language("russian", "cp1251", _CYRILLIC),
    "sk": Language("slovak", "cp1250"),
    "sl": Language("slovenian", "cp1250"),
    "sq": Language("albanian"),
    "sr": Language("serbian", "cp1250", None),
    "sv": Language("swedish"),
    "th": Language("thai", "cp874", "\u0e00-\u0e7f"),
    "tr": Language("turkish", "cp1254"),
    "uk": Language("ukrainian", "cp1251", _CYRILLIC),
    "ur": Language("urdu", "cp1256", _ARABIC),
    "vi": Language("vietnamese", "cp1258"),
    "zh": Language("chinese_bg_code", "gb18030", "\u4e00-\u9fff"),
}


def display_name(code: str) -> str:
    special = {"fa": "Persian", "zh": "Chinese"}
    return special.get(code) or LANGUAGES[code].name.replace("_", " ").title()


def _wanted_languages(codes: Iterable[str]) -> list[str]:
    known = {code.lower(): code for code in LANGUAGES}
    wanted = []
    for code in codes:
        match = known.get(code.lower().replace("_", "-"))
        if match is None:
            log.warning("SUBTITLE_LANGUAGES: %r is not supported, ignoring it", code)
        elif match not in wanted:
            wanted.append(match)
    return wanted


@dataclass(frozen=True)
class MediaInfo:
    """What a download is, as needed to look up its subtitles."""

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


def _decode(data: bytes, language: Language) -> str | None:
    """Decode an SRT; None if it isn't one or isn't in the language's script.

    Many subtitles use an old Windows encoding, which players show as gibberish,
    so everything is converted to UTF-8.
    """
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16", errors="replace")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode(language.encoding, errors="replace")
    if "-->" not in text:
        return None
    if language.script:
        letters = sum(c.isalpha() for c in text)
        matching = len(re.findall(f"[{language.script}]", text, re.I))
        if matching * 2 <= letters:
            return None
    return text


def _is_tagged_other(stem: str, code: str) -> bool:
    """Whether a file name ends in another language's code, like `Film.en`."""
    tag = re.split(r"[ ._]", stem)[-1].lower()
    return tag != code.lower() and any(tag in (c.lower(), lang.name) for c, lang in LANGUAGES.items())


def _extract(
    data: bytes, video_name: str, code: str, season: int | None, episode: int | None, exact: bool
) -> str | None:
    """The best SRT for the language in a downloaded archive, or None.

    `exact` means the upload is for this episode alone, so a file without an
    episode number in its name can be trusted to be the right one.
    """
    language = LANGUAGES[code]
    if not zipfile.is_zipfile(io.BytesIO(data)):
        return _decode(data, language) if season is None or exact else None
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
            ranked.append(
                (_is_tagged_other(path.stem, code), -_similarity(video_name, path.stem), len(ranked), info)
            )
        for *_, info in sorted(ranked, key=lambda r: r[:3]):
            with archive.open(info) as fh:
                raw = fh.read(MAX_SRT_BYTES + 1)
            if len(raw) <= MAX_SRT_BYTES and (text := _decode(raw, language)):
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


@dataclass(frozen=True)
class _Match:
    """The SubSource title of a video, with its episode if it is one."""

    movie_id: int
    season: int | None
    episode: int | None


async def _find_title(client: httpx.AsyncClient, video_name: str, media: MediaInfo) -> _Match | None:
    season, episode = media.season, media.episode
    if media.kind != "movie" and (season is None or episode is None):
        n = _numbering(video_name)
        if n and n.season is not None and n.first is not None:
            season, episode = n.season, n.first
    if season is None or episode is None:
        if media.kind == "series":
            log.info("%s: can't tell which episode this is, skipping subtitles", video_name)
            return None
        season = episode = None

    search: dict = {"searchType": "text", "q": media.title.lower()}
    if season is not None:
        search["season"] = season
    movie_id = _pick_title(await _get_list(client, "/movies/search", search), media, season)
    if movie_id is None:
        log.info("%s: %r (%s) not found on SubSource", video_name, media.title, media.year)
        return None
    return _Match(movie_id, season, episode)


async def _find_subtitle(client: httpx.AsyncClient, video_name: str, match: _Match, code: str) -> str | None:
    season, episode = match.season, match.episode
    query: dict = {"movieId": match.movie_id, "language": LANGUAGES[code].name, "limit": 100}
    if season is not None:
        query |= {"seasonNumber": season, "episodeNumber": episode}
    uploads = _rank_uploads(await _get_list(client, "/subtitles", query), video_name, season, episode)
    for item in uploads[:MAX_ATTEMPTS]:
        data = (await _get(client, f"/subtitles/{item['subtitleId']}/download")).content
        exact = season is not None and episode is not None and _names_only_this_episode(item, season, episode)
        try:
            text = _extract(data, video_name, code, season, episode, exact)
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, OSError) as exc:
            log.info("%s: can't unpack SubSource upload %s: %s", video_name, item["subtitleId"], exc)
            continue
        if text:
            return text
        log.info("%s: no usable %s .srt in SubSource upload %s", video_name, code, item["subtitleId"])
    return None


def _save(target: Path, text: str) -> None:
    tmp = target.with_suffix(".srt.part")
    try:
        tmp.write_text(text, encoding="utf-8", newline="")
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)


def _log_failure(video: Path, what: str, exc: Exception) -> None:
    expected = isinstance(exc, httpx.HTTPError | RuntimeError)
    log.warning("%s: %s failed: %s", video.name, what, exc or type(exc).__name__, exc_info=not expected)


async def _fetch_language(
    client: httpx.AsyncClient, video: Path, match: _Match, code: str, target: Path
) -> str:
    try:
        text = await _find_subtitle(client, video.stem, match, code)
        if text is None:
            log.info("%s: no %s subtitle found", video.name, code)
            return "not_found"
        _save(target, text)
    except Exception as exc:  # noqa: BLE001
        # One language failing must not cost the others.
        _log_failure(video, f"{code} subtitle", exc)
        return "failed"
    log.info("%s: subtitle saved -> %s", video.name, target)
    return "downloaded"


async def fetch(video: Path, media: MediaInfo) -> dict[str, str] | None:
    """Save a subtitle beside `video` for each configured language.

    Returns "downloaded", "exists", "not_found" or "failed" by language code, or
    None if subtitles are turned off. Never raises: a missing subtitle must not
    fail the download.
    """
    if not settings.subsource_api_key:
        return None
    targets = {code: video.with_suffix(f".{code}.srt") for code in _wanted_languages(settings.subtitle_languages)}
    results = {code: "exists" if target.exists() else "not_found" for code, target in targets.items()}
    missing = [code for code, result in results.items() if result != "exists"]
    if not missing:
        return results

    try:
        async with _lock, httpx.AsyncClient(
            headers={"X-API-Key": settings.subsource_api_key, "User-Agent": "JellyGrab"}, timeout=30.0
        ) as client:
            match = await _find_title(client, video.stem, media)
            if match is None:
                return results
            for code in missing:
                results[code] = await _fetch_language(client, video, match, code, targets[code])
    except Exception as exc:  # noqa: BLE001
        _log_failure(video, "subtitle lookup", exc)
        return results | dict.fromkeys(missing, "failed")
    return results
