import asyncio
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Literal

from subtitles import MediaInfo

JobState = Literal["queued", "downloading", "completed", "failed", "cancelled"]
ACTIVE_STATES: frozenset[JobState] = frozenset({"queued", "downloading"})


@dataclass
class JobStatus:
    id: str
    title: str
    url: str
    target_path: str
    state: JobState = "queued"
    bytes_downloaded: int = 0
    bytes_total: int | None = None
    progress: float = 0.0
    speed_bps: float = 0.0
    error: str | None = None
    media: MediaInfo | None = None
    # Outcome per subtitle language; None if the lookup hasn't run or is turned off.
    subtitles: dict[str, str] | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return asdict(self)


class JobQueue:
    def __init__(self) -> None:
        self._jobs: dict[str, JobStatus] = {}
        self._lock = asyncio.Lock()

    async def create(
        self, title: str, url: str, target_path: str, media: MediaInfo | None = None
    ) -> JobStatus:
        async with self._lock:
            return self._add(title, url, target_path, media)

    async def create_unless_active(
        self, title: str, url: str, target_path: str, media: MediaInfo | None = None
    ) -> JobStatus | None:
        """Like `create`, but returns None if a queued/downloading job already
        targets `target_path` — two jobs streaming into the same `.part` file
        would interleave writes and corrupt it. Check and insert share the lock
        so concurrent requests can't both slip past the check.
        """
        async with self._lock:
            if any(j.target_path == target_path and j.state in ACTIVE_STATES for j in self._jobs.values()):
                return None
            return self._add(title, url, target_path, media)

    def _add(self, title: str, url: str, target_path: str, media: MediaInfo | None) -> JobStatus:
        job = JobStatus(
            id=uuid.uuid4().hex,
            title=title,
            url=url,
            target_path=target_path,
            media=media,
        )
        self._jobs[job.id] = job
        return job

    async def update(self, job_id: str, **fields) -> JobStatus | None:
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            for key, value in fields.items():
                setattr(job, key, value)
            if job.bytes_total:
                job.progress = job.bytes_downloaded / job.bytes_total
            job.updated_at = time.time()
            return job

    def get(self, job_id: str) -> JobStatus | None:
        return self._jobs.get(job_id)

    def list(self) -> list[JobStatus]:
        return sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)

    async def clear_finished(self) -> int:
        async with self._lock:
            terminal = {"completed", "failed", "cancelled"}
            to_drop = [jid for jid, j in self._jobs.items() if j.state in terminal]
            for jid in to_drop:
                del self._jobs[jid]
            return len(to_drop)


queue = JobQueue()
