"""Telegram bot: search, pick a download option and watch the queue from a chat.

Does what the Jellyfin page does, through the same API functions. It polls
Telegram, so the sidecar needs no public address or open port. Off unless
`TELEGRAM_BOT_TOKEN` is set.

When a download ends it messages whoever asked for it, or every allowed user if it
was started in Jellyfin.

Anyone can find and message a bot, so only the users in `TELEGRAM_ALLOWED_USERS`
may use it. Others are just told their own ID, which is how you look yours up.
"""

import asyncio
import logging
import secrets
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field

import httpx
import subtitles
from config import settings
from downloader import Batch, batch_listeners
from fastapi import HTTPException
from job_queue import ACTIVE_STATES, JobStatus

log = logging.getLogger("jellygrab.telegram")
log.setLevel(logging.INFO)
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    log.addHandler(_h)
    log.propagate = False

POLL_SEC = 50
MAX_BACKOFF_SEC = 60
PAGE_SIZE = 8
MAX_SEASON_BUTTONS = 90  # Telegram allows 100 buttons per message
MAX_TEXT = 4096
# Buttons of older searches stop working: their download links may have expired.
SEARCH_TTL_SEC = 3600
MAX_SEARCHES = 50
NOTIFY_ATTEMPTS = 6
STALL_SEC = 60

HELP = (
    "Send me the name of a movie or TV series and I'll search for it.\n\n"
    "/queue shows your downloads. I'll message you when one finishes."
)
EXPIRED = "This search has expired. Send the name again."

Buttons = list[list[tuple[str, str]]]  # rows of (label, callback data)


@dataclass(frozen=True)
class Backend:
    """The sidecar API functions the bot drives."""

    search: Callable[[str], Awaitable[list[dict]]]
    options: Callable[[str], Awaitable[list[dict]]]
    download: Callable[[dict, dict], Awaitable[dict]]  # (search hit, option)
    download_pack: Callable[[dict, dict], Awaitable[dict]]
    jobs: Callable[[], Awaitable[list[dict]]]
    cancel: Callable[[str], Awaitable[dict]]
    clear: Callable[[], Awaitable[dict]]


@dataclass
class _Search:
    id: str
    query: str
    hits: list[dict]
    created_at: float = field(default_factory=time.monotonic)
    options: dict[int, list[dict]] = field(default_factory=dict)  # by hit index
    queued: set[tuple[int, int]] = field(default_factory=set)  # (hit, option) already sent


class TelegramError(Exception):
    def __init__(self, code: int, description: str, retry_after: int | None = None) -> None:
        super().__init__(f"{description} ({code})")
        self.code = code
        self.description = description
        self.retry_after = retry_after


def _allowed_ids(values: Iterable[str]) -> frozenset[int]:
    ids = set()
    for value in values:
        if value.isascii() and value.isdigit():
            ids.add(int(value))
        else:
            log.warning("TELEGRAM_ALLOWED_USERS: %r is not a numeric user ID, ignoring it", value)
    return frozenset(ids)


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _error_text(exc: Exception) -> str:
    return str(exc.detail if isinstance(exc, HTTPException) else exc) or type(exc).__name__


def _title(hit: dict) -> str:
    return f"{hit['title']} ({hit['year']})" if hit.get("year") else hit["title"]


def _option_label(option: dict) -> str:
    return " · ".join(str(p) for p in (option.get("quality"), option.get("size")) if p)


def _season_label(season: str) -> str:
    return f"Season {season.zfill(2)}" if season else "Files"


def _groups(options: list[dict]) -> list[tuple[str, list[int]]]:
    """Option indexes by season, in season order; single files come first as ""."""
    groups: dict[str, list[int]] = {}
    for i, option in enumerate(options):
        season = str(option.get("season") or "?") if option.get("episodes") else ""
        groups.setdefault(season, []).append(i)
    return sorted(groups.items(), key=lambda g: (g[0] != "", not g[0].isdigit(), int(g[0]) if g[0].isdigit() else 0))


def _page(items: list, page: int) -> tuple[list[tuple[int, object]], int, int]:
    """The items of a page with their overall index, the page clamped, and the page count."""
    pages = max(1, -(-len(items) // PAGE_SIZE))
    page = min(max(page, 0), pages - 1)
    start = page * PAGE_SIZE
    return list(enumerate(items))[start : start + PAGE_SIZE], page, pages


def _page_buttons(page: int, pages: int, data: str) -> Buttons:
    row = []
    if page > 0:
        row.append(("← Prev", f"{data}:{page - 1}"))
    if page < pages - 1:
        row.append(("Next →", f"{data}:{page + 1}"))
    return [row] if row else []


def _results_view(search: _Search, page: int) -> tuple[str, Buttons]:
    shown, page, pages = _page(search.hits, page)
    text = f"Results for “{_short(search.query, 100)}”"
    if pages > 1:
        text += f" (page {page + 1} of {pages})"
    buttons: Buttons = []
    for i, hit in shown:
        icon = {"movie": "🎬", "series": "📺"}.get(hit.get("kind"), "▫️")
        in_library = " ✅" if hit.get("in_library") else ""
        buttons.append([(f"{icon} {_short(_title(hit), 50)}{in_library}", f"h:{search.id}:{i}:{page}")])
    if any(hit.get("in_library") for _, hit in shown):
        text += "\n✅ = already in your library"
    return text, buttons + _page_buttons(page, pages, f"r:{search.id}")


def _seasons_view(search: _Search, hit_i: int, results_page: int) -> tuple[str, Buttons]:
    groups = _groups(search.options[hit_i])
    flat = [
        (_season_label(season), f"g:{search.id}:{hit_i}:{results_page}:{g}:0") for g, (season, _) in enumerate(groups)
    ][:MAX_SEASON_BUTTONS]
    rows = [flat[i : i + 3] for i in range(0, len(flat), 3)]
    back = [[("« Results", f"r:{search.id}:{results_page}")]]
    return f"{_title(search.hits[hit_i])}\nPick a season:", rows + back


def _options_view(search: _Search, hit_i: int, results_page: int, group: int, page: int) -> tuple[str, Buttons]:
    options = search.options[hit_i]
    groups = _groups(options)
    season, indexes = groups[group]
    shown, page, pages = _page(indexes, page)

    heading = _title(search.hits[hit_i])
    if season:
        episodes = len(options[indexes[0]]["episodes"])
        heading += f"\n{_season_label(season)} · {episodes} episode{'' if episodes == 1 else 's'}"
    lines = [heading, "", "Pick one to download" + (f" (page {page + 1} of {pages}):" if pages > 1 else ":")]
    buttons: Buttons = []
    for n, option_i in shown:
        option = options[option_i]
        label = _option_label(option) or "Download"
        details = " | ".join(p for p in (option.get("encoder"), ", ".join(map(str, option.get("tags") or []))) if p)
        lines.append(_short(f"{n + 1}. {label}" + (f" | {details}" if details else ""), 300))
        buttons.append([(f"⬇️ {n + 1}. {_short(label, 50)}", f"d:{search.id}:{hit_i}:{option_i}")])
    buttons += _page_buttons(page, pages, f"g:{search.id}:{hit_i}:{results_page}:{group}")
    if len(groups) > 1:
        buttons.append([("« Seasons", f"h:{search.id}:{hit_i}:{results_page}")])
    else:
        buttons.append([("« Results", f"r:{search.id}:{results_page}")])
    return "\n".join(lines), buttons


def _bytes(n: float) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    i = 0
    while n >= 1024 and i < len(units) - 1:
        n /= 1024
        i += 1
    return f"{n:.1f} {units[i]}"


def _age(since: float) -> str:
    s = max(0, round(time.time() - since))
    if s < 60:
        return f"{s}s"
    return f"{s // 60}m" if s < 3600 else f"{s // 3600}h {s // 60 % 60}m"


def _job_text(job: dict) -> str:
    title, state = _short(job["title"], 100), job["state"]
    if state == "downloading":
        if time.time() - job["updated_at"] > STALL_SEC:
            return f"⚠️ {title}\nstalled · no data for {_age(job['updated_at'])}"
        done = _bytes(job["bytes_downloaded"])
        if not job["bytes_total"]:
            return f"⬇️ {title}\n{done}"
        filled = min(10, int(job["progress"] * 10))
        bar = "▓" * filled + "░" * (10 - filled)
        return f"⬇️ {title}\n{bar} {round(job['progress'] * 100)}% · {done} / {_bytes(job['bytes_total'])}"
    if state == "queued":
        return f"⏳ {title}\nqueued · waiting {_age(job['created_at'])}"
    if state == "completed":
        return f"✅ {title}\n{_bytes(job['bytes_downloaded'])}"
    if state == "failed":
        return f"❌ {title}\n{_short(job['error'] or 'failed', 200)}"
    return f"🚫 {title}\n{state}"


def _queue_view(jobs: list[dict], page: int) -> tuple[str, Buttons]:
    if not jobs:
        return "No downloads yet.", [[("🔄 Refresh", "q:0")]]
    # Running first, then waiting in the order they'll start, then finished, newest first.
    order = {"downloading": 0, "queued": 1}
    jobs = sorted(
        jobs,
        key=lambda j: (
            order.get(j["state"], 2),
            j["created_at"] if j["state"] in ACTIVE_STATES else -j["created_at"],
        ),
    )
    shown, page, pages = _page(jobs, page)
    counts = ", ".join(
        f"{n} {state}"
        for state in ("downloading", "queued", "completed", "failed", "cancelled")
        if (n := sum(j["state"] == state for j in jobs))
    )
    text = f"Downloads: {counts}" + (f" (page {page + 1} of {pages})" if pages > 1 else "")
    text += "\n\n" + "\n\n".join(_job_text(job) for _, job in shown)
    buttons: Buttons = [
        [(f"✖️ Cancel {_short(job['title'], 45)}", f"c:{job['id']}:{page}")]
        for _, job in shown
        if job["state"] in ACTIVE_STATES
    ]
    buttons += _page_buttons(page, pages, "q")
    last = [("🔄 Refresh", f"q:{page}")]
    if any(j["state"] not in ACTIVE_STATES for j in jobs):
        last.append(("🧹 Clear finished", "x"))
    return text, [*buttons, last]


def _episode(job: JobStatus) -> str:
    return f"E{job.media.episode:02d}" if job.media and job.media.episode is not None else job.title


def _episodes(jobs: list[JobStatus]) -> str:
    return _short(", ".join(_episode(j) for j in jobs), 300)


def _subtitle_lines(done: list[JobStatus], is_pack: bool) -> list[str]:
    """One line per language with how its lookup went; none if subtitles are off."""
    codes = list(dict.fromkeys(code for job in done for code in job.subtitles or {}))
    lines = []
    for code in codes:
        name = subtitles.display_name(code)
        by_result: dict[str, list[JobStatus]] = {}
        for job in done:
            by_result.setdefault((job.subtitles or {}).get(code, "failed"), []).append(job)
        missing, failed = by_result.get("not_found", []), by_result.get("failed", [])
        found = len(done) - len(missing) - len(failed)
        if not is_pack:
            result = "✅ {}" if found else "❌ {}: not found" if missing else "⚠️ {}: lookup failed"
            lines.append(result.format(name))
        elif found == len(done):
            lines.append(f"✅ {name}: all {found}")
        else:
            line = f"{'⚠️' if found else '❌'} {name}: {found} of {len(done)}"
            if missing:
                line += f", not found: {_episodes(missing)}"
            if failed:
                line += f", lookup failed: {_episodes(failed)}"
            lines.append(line)
    return ["", "Subtitles:", *lines] if lines else []


def _finished_text(batch: Batch) -> str | None:
    """What to say about a finished batch; None if the user cancelled all of it."""
    done = [j for j in batch.jobs if j.state == "completed"]
    failed = [j for j in batch.jobs if j.state == "failed"]
    cancelled = [j for j in batch.jobs if j.state not in ("completed", "failed")]
    if not done and not failed:
        return None
    first = batch.jobs[0]
    title = _title({"title": first.media.title, "year": first.media.year}) if first.media else first.title
    title = _short(title, 200)
    is_pack = first.media is not None and first.media.kind == "series" and first.title != first.media.title
    if not is_pack:
        if failed:
            return f"❌ {title} failed to download\n{_short(first.error or 'unknown error', 500)}"
        lines = [f"✅ {title} has finished downloading", _bytes(first.bytes_downloaded)]
        return "\n".join(lines + _subtitle_lines(done, is_pack))

    season = "?" if first.media.season is None else str(first.media.season)
    total = len(batch.jobs)
    icon = "✅" if len(done) == total else "⚠️" if done else "❌"
    lines = [
        f"{icon} {title} · {_season_label(season)}",
        f"{len(done)} of {total} episode{'' if total == 1 else 's'} downloaded",
    ]
    if done:
        lines[-1] += f" · {_bytes(sum(j.bytes_downloaded for j in done))}"
    if failed:
        lines.append(f"Failed: {_episodes(failed)}\n{_short(failed[0].error or 'unknown error', 300)}")
    if cancelled:
        lines.append(f"Cancelled: {_episodes(cancelled)}")
    return "\n".join(lines + _subtitle_lines(done, is_pack))


class Bot:
    def __init__(self, client: httpx.AsyncClient, token: str, allowed: frozenset[int], backend: Backend) -> None:
        self._client = client
        self._token = token
        self._allowed = allowed
        self._backend = backend
        self._searches: OrderedDict[str, _Search] = OrderedDict()
        self._tasks: set[asyncio.Task] = set()
        self._requesters: dict[str, int] = {}  # chat by job id, for downloads asked for here
        self._finished: asyncio.Queue[Batch] = asyncio.Queue()

    # ---- Telegram API ----

    async def _call(self, method: str, **params: object) -> object:
        resp = await self._client.post(f"https://api.telegram.org/bot{self._token}/{method}", json=params)
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if not body.get("ok"):
            raise TelegramError(
                int(body.get("error_code") or resp.status_code),
                str(body.get("description") or "unexpected answer from Telegram"),
                (body.get("parameters") or {}).get("retry_after"),
            )
        return body["result"]

    async def _send(self, chat_id: int, text: str, buttons: Buttons | None = None) -> int:
        message = await self._call("sendMessage", chat_id=chat_id, **self._content(text, buttons))
        return message["message_id"]

    async def _edit(self, chat_id: int, message_id: int, text: str, buttons: Buttons | None = None) -> None:
        params = {"chat_id": chat_id, "message_id": message_id, **self._content(text, buttons)}
        try:
            await self._call("editMessageText", **params)
        except TelegramError as exc:
            if exc.retry_after and exc.retry_after <= MAX_BACKOFF_SEC:
                await asyncio.sleep(exc.retry_after)
                await self._call("editMessageText", **params)
            elif "not modified" not in exc.description:  # e.g. Refresh with nothing new
                raise

    @staticmethod
    def _content(text: str, buttons: Buttons | None) -> dict:
        rows = [[{"text": label, "callback_data": data} for label, data in row] for row in buttons or []]
        return {
            "text": _short(text, MAX_TEXT),
            "reply_markup": {"inline_keyboard": rows},
            "link_preview_options": {"is_disabled": True},
        }

    # ---- finished downloads ----

    def on_finished(self, batch: Batch) -> None:
        self._finished.put_nowait(batch)

    async def notify(self) -> None:
        """Message people about finished downloads, until cancelled."""
        while True:
            batch = await self._finished.get()
            try:
                asked = {self._requesters.pop(job.id) for job in batch.jobs if job.id in self._requesters}
                text = _finished_text(batch)
                # A private chat has the same ID as its user.
                for chat_id in asked or self._allowed if text else ():
                    await self._deliver(chat_id, text)
            except Exception:
                log.exception("announcing a finished download failed")

    async def _deliver(self, chat_id: int, text: str) -> None:
        wait = 5
        for attempt in range(1, NOTIFY_ATTEMPTS + 1):
            try:
                await self._send(chat_id, text)
                return
            except TelegramError as exc:
                if not exc.retry_after:
                    # Typically 403: this user has never messaged the bot, or blocked it.
                    log.warning("couldn't message user %s: %s", chat_id, exc)
                    return
                delay = exc.retry_after
            except httpx.HTTPError as exc:
                log.warning("couldn't message user %s: %s", chat_id, self._redact(exc))
                delay = wait
                wait *= 2
            if attempt < NOTIFY_ATTEMPTS:
                await asyncio.sleep(delay)
        log.warning("gave up messaging user %s about a finished download", chat_id)

    # ---- polling ----

    async def poll(self) -> None:
        offset = 0
        backoff = 1
        introduced = False
        try:
            while True:
                try:
                    if not introduced:
                        me = await self._call("getMe")
                        await self._call(
                            "setMyCommands",
                            commands=[
                                {"command": "queue", "description": "Show downloads"},
                                {"command": "help", "description": "How to use this bot"},
                            ],
                        )
                        log.info("connected as @%s, %d allowed user(s)", me.get("username"), len(self._allowed))
                        introduced = True
                    updates = await self._call(
                        "getUpdates",
                        offset=offset,
                        timeout=POLL_SEC,
                        allowed_updates=["message", "callback_query"],
                    )
                except TelegramError as exc:
                    if exc.code in (401, 404):
                        log.error("Telegram rejected TELEGRAM_BOT_TOKEN, bot stopped")
                        return
                    wait = exc.retry_after or backoff
                    log.warning("Telegram error: %s, retrying in %ss", exc, wait)
                except httpx.HTTPError as exc:
                    wait = backoff
                    log.warning("can't reach Telegram: %s, retrying in %ss", self._redact(exc), wait)
                else:
                    backoff = 1
                    for update in updates:
                        offset = update["update_id"] + 1
                        # Searches take a while, so don't hold up the next message.
                        task = asyncio.create_task(self.handle(update))
                        self._tasks.add(task)
                        task.add_done_callback(self._tasks.discard)
                    continue
                await asyncio.sleep(wait)
                backoff = min(backoff * 2, MAX_BACKOFF_SEC)
        finally:
            for task in list(self._tasks):
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)

    def _redact(self, exc: Exception) -> str:
        return f"{type(exc).__name__} {exc}".replace(self._token, "<token>").strip()

    async def handle(self, update: dict) -> None:
        try:
            if callback := update.get("callback_query"):
                await self._on_button(callback)
            elif message := update.get("message"):
                await self._on_message(message)
        except (TelegramError, httpx.HTTPError) as exc:
            log.warning("couldn't answer a message: %s", self._redact(exc))
        except Exception:
            log.exception("handling a Telegram message failed")

    # ---- messages and buttons ----

    async def _on_message(self, message: dict) -> None:
        user_id = (message.get("from") or {}).get("id")
        chat = message["chat"]
        if chat.get("type") != "private":
            return
        if user_id not in self._allowed:
            log.info("ignored a message from user %s, not in TELEGRAM_ALLOWED_USERS", user_id)
            await self._send(
                chat["id"],
                f"This bot is private. Your Telegram user ID is {user_id}.\n\n"
                "If it's your bot, add that number to TELEGRAM_ALLOWED_USERS and restart JellyGrab.",
            )
            return
        text = (message.get("text") or "").strip()
        command = text.split(maxsplit=1)[0].split("@")[0].lower() if text.startswith("/") else ""
        if command == "/queue":
            await self._send(chat["id"], *_queue_view(await self._backend.jobs(), 0))
        elif command or not text:
            await self._send(chat["id"], HELP)
        else:
            await self._search(chat["id"], text)

    async def _search(self, chat_id: int, query: str) -> None:
        message_id = await self._send(chat_id, "Searching…")
        try:
            hits = await self._backend.search(query)
        except Exception as exc:  # noqa: BLE001
            log.warning("search failed: %s", _error_text(exc))
            await self._edit(chat_id, message_id, f"Search failed: {_short(_error_text(exc), 500)}")
            return
        if not hits:
            await self._edit(chat_id, message_id, f"Nothing found for “{_short(query, 100)}”.")
            return
        search = _Search(id=secrets.token_hex(4), query=query, hits=hits)
        self._searches[search.id] = search
        while len(self._searches) > MAX_SEARCHES:
            self._searches.popitem(last=False)
        await self._edit(chat_id, message_id, *_results_view(search, 0))

    async def _on_button(self, callback: dict) -> None:
        message = callback.get("message")
        if callback["from"]["id"] not in self._allowed or not message:
            await self._call("answerCallbackQuery", callback_query_id=callback["id"])
            return
        try:
            # Stops the button's spinner. Fails for presses made long ago, which is harmless.
            await self._call("answerCallbackQuery", callback_query_id=callback["id"])
        except TelegramError as exc:
            log.info("couldn't acknowledge a button: %s", exc)

        chat_id, message_id = message["chat"]["id"], message["message_id"]
        action, *args = (callback.get("data") or "").split(":")

        if action in ("q", "c", "x"):
            await self._on_queue_button(chat_id, message_id, action, args)
            return

        search = self._searches.get(args[0]) if args else None
        if search is None or time.monotonic() - search.created_at > SEARCH_TTL_SEC:
            await self._edit(chat_id, message_id, EXPIRED)
            return
        numbers = [int(a) for a in args[1:]]
        if action == "r":
            await self._edit(chat_id, message_id, *_results_view(search, *numbers))
        elif action == "h":
            await self._show_options(chat_id, message_id, search, *numbers)
        elif action == "g":
            await self._edit(chat_id, message_id, *_options_view(search, *numbers))
        elif action == "d":
            await self._download(chat_id, message_id, search, *numbers)

    async def _show_options(
        self, chat_id: int, message_id: int, search: _Search, hit_i: int, results_page: int
    ) -> None:
        hit = search.hits[hit_i]
        if hit_i not in search.options:
            back = ("« Results", f"r:{search.id}:{results_page}")
            retry = ("🔄 Retry", f"h:{search.id}:{hit_i}:{results_page}")
            await self._edit(chat_id, message_id, f"{_title(hit)}\nLoading options…")
            try:
                options = await self._backend.options(hit["detail_url"])
            except Exception as exc:  # noqa: BLE001
                log.warning("loading options failed: %s", _error_text(exc))
                text = f"{_title(hit)}\nCouldn't load options: {_short(_error_text(exc), 500)}"
                await self._edit(chat_id, message_id, text, [[retry, back]])
                return
            if not options:
                await self._edit(chat_id, message_id, f"{_title(hit)}\nNo download links.", [[retry, back]])
                return
            search.options[hit_i] = options
        if len(_groups(search.options[hit_i])) > 1:
            view = _seasons_view(search, hit_i, results_page)
        else:
            view = _options_view(search, hit_i, results_page, 0, 0)
        await self._edit(chat_id, message_id, *view)

    async def _download(self, chat_id: int, message_id: int, search: _Search, hit_i: int, option_i: int) -> None:
        # A second tap before the message changes must not start the download twice.
        if (hit_i, option_i) in search.queued:
            return
        search.queued.add((hit_i, option_i))
        hit, option = search.hits[hit_i], search.options[hit_i][option_i]
        episodes = option.get("episodes")
        what = _title(hit)
        if episodes:
            what += f"\n{_season_label(str(option.get('season') or '?'))}"
        if label := _option_label(option):
            what += f"\n{label}"
        try:
            if episodes:
                result = await self._backend.download_pack(hit, option)
                self._requesters |= dict.fromkeys(result["job_ids"], chat_id)
                status = f"✅ Queued {len(result['job_ids'])} of {len(episodes)} episodes"
                if result["skipped"]:
                    status += f", skipped {result['skipped']} (already downloaded or in progress)"
            else:
                result = await self._backend.download(hit, option)
                self._requesters[result["job_id"]] = chat_id
                status = "✅ Queued"
        except Exception as exc:  # noqa: BLE001
            search.queued.discard((hit_i, option_i))
            log.warning("queueing a download failed: %s", _error_text(exc))
            retry = ("🔄 Retry", f"d:{search.id}:{hit_i}:{option_i}")
            text = f"{what}\n\nCouldn't queue it: {_short(_error_text(exc), 500)}"
            await self._edit(chat_id, message_id, text, [[retry]])
            return
        await self._edit(chat_id, message_id, f"{what}\n\n{status}", [[("📥 Show queue", "q:0")]])

    async def _on_queue_button(self, chat_id: int, message_id: int, action: str, args: list[str]) -> None:
        page = 0
        if action == "q":
            page = int(args[0])
        elif action == "c":
            page = int(args[1])
            try:
                await self._backend.cancel(args[0])
            except HTTPException as exc:
                # Finished or cleared meanwhile; the refreshed list shows what happened.
                log.info("cancel: %s", exc.detail)
            await asyncio.sleep(0.1)  # let the cancelled download update its state
        else:
            await self._backend.clear()
        await self._edit(chat_id, message_id, *_queue_view(await self._backend.jobs(), page))


async def run(backend: Backend) -> None:
    """Run the bot until cancelled. Returns at once if no token is set."""
    if not settings.telegram_bot_token:
        return
    allowed = _allowed_ids(settings.telegram_allowed_users)
    if not allowed:
        log.warning("TELEGRAM_ALLOWED_USERS is empty: message the bot to get your user ID, then add it")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, read=POLL_SEC + 15)) as client:
            bot = Bot(client, settings.telegram_bot_token, allowed, backend)
            batch_listeners.append(bot.on_finished)
            notifier = asyncio.create_task(bot.notify())
            try:
                await bot.poll()
            finally:
                batch_listeners.remove(bot.on_finished)
                notifier.cancel()
    except Exception:
        log.exception("Telegram bot stopped")
