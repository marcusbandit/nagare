"""Download jobs.

The pipeline is what makes watch-while-downloading work:

    yt-dlp -o -   ->   ffmpeg   ->   live HLS (fMP4, EVENT playlist)

yt-dlp muxes the chosen video and audio streams to stdout as they arrive, so ffmpeg
sees a continuous stream from the first second rather than a file that only exists
once the download finishes. ffmpeg copies (never re-encodes) that into HLS segments
plus an EVENT playlist, which a browser can start playing immediately and can seek
freely within whatever has landed so far.

When the stream ends the segments are concatenated back into a single faststart mp4
and the working directory is thrown away. Every step is a stream copy, so finishing
a two hour video costs a couple of seconds, not a re-encode.

Two things guard the end of that pipeline. A download that dies partway leaves a
container that still looks finished from the outside, so the assembled file is
measured stream by stream before it is allowed into the library. And a failure
that looks like the network rather than the video is tried again, several times,
alternating between here and a SOCKS tunnel to a friendlier line (see
fallback.py and _deliver).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import NamedTuple

from . import config, fallback, log, ytx

TERMINAL = {"done", "failed", "cancelled"}

_log = log.get("jobs")

# Structured, newline terminated progress straight from yt-dlp. The parser wants
# fields, not a rendered bar, and the prefix keeps them apart from yt-dlp's own
# narration on the same stream. With -o - yt-dlp logs to stderr, so none of this
# can land in the media.
_PROGRESS_PREFIX = "[nagare]"
_PROGRESS_TEMPLATE = (
    f"download:{_PROGRESS_PREFIX}"
    " %(progress.downloaded_bytes)s %(progress.total_bytes)s"
    " %(progress.total_bytes_estimate)s %(progress.speed)s"
    " %(progress.eta)s %(progress.status)s"
)

# Let yt-dlp absorb what it can before a failure ever reaches the job level.
# Worth knowing what this does and does not cover: in downloader/http.py an
# HTTPError under 500 is re-raised on the spot, so --retries never sees a 403.
# It does cover transport errors (reset connections, timeouts) and 5xx, and
# --extractor-retries covers the API pages that fail before a format is even
# picked. The 403s themselves are handled a level up, in _deliver.
_RETRY_ARGS = [
    "--retries", "10",
    "--fragment-retries", "10",
    "--extractor-retries", "3",
    "--retry-sleep", "http:exp=1:8",
    "--retry-sleep", "fragment:exp=1:8",
]

# The [id] token every media filename carries. It is what lets a file be renamed,
# moved out and moved back, and still be recognised as this video.
_ID_IN_NAME = re.compile(r"\[([A-Za-z0-9_-]{6,})\]")
_MEDIA_EXTS = {".mp4", ".m4a", ".m4v", ".mkv", ".webm"}

# What the ipod muxer (the one that makes a .m4a an .m4a) will actually accept.
_IPOD_CODECS = {"aac", "alac", "mp3"}


class _Track(NamedTuple):
    """One stream inside a finished file, as ffprobe describes it."""

    kind: str      # "video" or "audio"
    codec: str     # "h264", "opus", "aac", ...
    seconds: float


class DownloadFailure(Exception):
    """One attempt failed. The message is meant for the user to read.

    `retryable` means the failure smells like the network rather than the video,
    so it is worth trying again through the fallback route.
    """

    def __init__(self, detail: str, *, retryable: bool = False) -> None:
        super().__init__(detail)
        self.detail = detail or "the download failed"
        self.retryable = retryable


@dataclass
class Job:
    id: str
    url: str
    title: str = ""
    uploader: str = ""
    duration: float = 0.0
    thumbnail: str = ""
    thumb_file: str = ""
    quality: str = config.DEFAULT_QUALITY
    audio_only: bool = False

    state: str = "queued"  # queued | running | finalizing | done | failed | cancelled
    stage: str = ""        # human readable detail under the progress bar
    progress: float = 0.0  # 0..1, bytes when the totals are known, else media time
    fetched_bytes: int = 0
    downloaded_bytes: int = 0  # what yt-dlp has pulled, summed over its streams
    total_bytes: int = 0       # what it expects to pull in total, 0 when unknown
    speed_bps: float = 0.0     # download speed in bytes/sec, 0 when unknown
    eta_seconds: int = 0       # yt-dlp's own estimate, 0 when unknown
    speed: float = 0.0     # ffmpeg's speed multiplier (x realtime)
    via: str = "direct"    # "direct", or the fallback host this went through
    watchable: bool = False
    error: str = ""
    file: str = ""         # final media filename, relative to MEDIA
    hidden: bool = False   # removed from the library, file deliberately kept
    created: float = field(default_factory=time.time)
    finished: float = 0.0

    def public(self) -> dict:
        d = asdict(self)
        d["hls"] = f"/hls/{self.id}/index.m3u8" if self.watchable and self.state not in ("done",) else ""
        d["media"] = f"/media/{self.file}" if self.file else ""
        d["poster"] = f"/thumbs/{self.thumb_file}" if self.thumb_file else self.thumbnail
        return d


@dataclass
class _Stream:
    """What one yt-dlp process has fetched so far."""

    downloaded: int = 0
    total: int = 0
    speed: float = 0.0
    eta: int = 0
    finished: bool = False


class _Meter:
    """The live numbers for one attempt, summed over its yt-dlp processes.

    Video and audio are fetched by separate yt-dlp processes (see _attempt), so
    the only figure that means anything to the user is the sum of the two.
    """

    def __init__(self, count: int) -> None:
        self.streams = [_Stream() for _ in range(max(count, 1))]
        self.media_seconds = 0.0  # how much media ffmpeg has written out
        self.last_emit = 0.0

    def apply(self, job: Job) -> None:
        downloaded = sum(s.downloaded for s in self.streams)
        totals = [s.total for s in self.streams]
        # Partial totals cannot be added up honestly, so they count as unknown.
        total = sum(totals) if all(totals) else 0
        running = [s for s in self.streams if not s.finished]

        job.downloaded_bytes = downloaded
        job.fetched_bytes = downloaded
        job.total_bytes = total
        job.speed_bps = round(sum(s.speed for s in running), 1)
        job.eta_seconds = max((s.eta for s in running), default=0)

        if total > 0:
            fraction = downloaded / total
        elif job.duration > 0 and self.media_seconds > 0:
            fraction = self.media_seconds / job.duration
        else:
            return
        # Never a full bar for a file nothing has checked yet: _finalise spends
        # the last percent once the result has been measured and believed.
        job.progress = min(fraction, 0.99)


class JobManager:
    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self.procs: dict[str, list[asyncio.subprocess.Process]] = {}
        self._subscribers: set[asyncio.Queue] = set()
        self._sem = asyncio.Semaphore(config.MAX_CONCURRENT)
        self._tasks: dict[str, asyncio.Task] = {}
        # "attempt 2/4 via homehub: " while a job is on a retry, so every stage
        # the pipeline reports carries which try and which route it belongs to.
        self._notes: dict[str, str] = {}
        # The open transcript for each running job, so the parts of the pipeline
        # that are handed a process rather than a job can still write to it.
        self._logs: dict[str, log.JobLog] = {}

    # ---------------------------------------------------------------- events

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def _emit(self, job: Job) -> None:
        payload = job.public()
        for q in list(self._subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def _labelled(self, job: Job, stage: str) -> str:
        """Stage text with the retry context in front of it, when there is one.

        Every stage the pipeline reports goes through here, so a retry is visible
        the whole way through rather than for the half second before the next
        stage overwrites it.
        """
        note = self._notes.get(job.id, "")
        return f"{note}{stage}" if note and stage else stage

    def _bare_stage(self, job: Job) -> str:
        """The stage without that note, for the places that compare against it."""
        note = self._notes.get(job.id, "")
        if note and job.stage.startswith(note):
            return job.stage[len(note):]
        return job.stage

    def _update(self, job: Job, **fields) -> None:
        if "stage" in fields:
            fields["stage"] = self._labelled(job, fields["stage"])
        for k, v in fields.items():
            setattr(job, k, v)
        self._emit(job)

    def _tick(self, job: Job, meter: _Meter, force: bool = False) -> None:
        """Fold the meter into the job and tell the client, at most a few times
        a second: two yt-dlp processes and ffmpeg all report far faster than a
        progress bar can mean anything."""
        meter.apply(job)
        if not job.watchable and job.progress > 0:
            job.stage = self._labelled(job, f"fetching {job.progress * 100:.0f}%")
        now = time.monotonic()
        if force or now - meter.last_emit >= 0.3:
            meter.last_emit = now
            self._emit(job)

    def _fail(self, job: Job, detail: str) -> None:
        self._notes.pop(job.id, None)  # the attempt count belongs in the error now
        _log.error("%s failed: %s", job.id, detail)
        joblog = self._logs.get(job.id)
        if joblog:
            joblog.note(f"FAILED: {detail}")
        self._update(job, state="failed", error=detail[:400], stage="failed",
                     watchable=False, speed_bps=0.0, eta_seconds=0)
        self._save(job)
        # Nothing in there is worth keeping once every route has been tried, and
        # a leftover playlist would advertise a stream that is not being written.
        shutil.rmtree(config.WORK / job.id, ignore_errors=True)

    # ------------------------------------------------------------ persistence

    def _meta_path(self, job_id: str) -> Path:
        return config.META / f"{job_id}.json"

    def _save(self, job: Job) -> None:
        self._meta_path(job.id).write_text(json.dumps(asdict(job), indent=2))

    async def load_library(self) -> None:
        """Rehydrate the library from disk, healing what moved and adopting what
        was never indexed.

        The media files are the library; the json beside them is only an index.
        So a record whose file was renamed gets repointed rather than thrown
        away, and a file with no record at all gets one rebuilt from its name.
        Nothing here deletes a record that points at real user data: the README
        promises these are ordinary mp4s you can move around, and a library that
        quietly forgets a file you moved would make a liar of it.
        """
        by_id = _media_by_id()
        claimed: set[str] = set()
        relocated = missing = 0

        for path in sorted(config.META.glob("*.json")):
            try:
                data = json.loads(path.read_text())
            except (json.JSONDecodeError, OSError):
                continue
            known = {f.name for f in Job.__dataclass_fields__.values()}
            job = Job(**{k: v for k, v in data.items() if k in known})
            if job.state != "done":
                # Anything interrupted by a restart is not resumable; forget it.
                path.unlink(missing_ok=True)
                shutil.rmtree(config.WORK / job.id, ignore_errors=True)
                continue
            claimed.add(job.id)
            if job.hidden:
                # Taken out of the library on purpose, file kept. The record
                # stays so the orphan scan below does not adopt it straight back.
                continue
            if not job.file or not (config.MEDIA / job.file).exists():
                found = by_id.get(job.id)
                if not found:
                    # The drive may just be unplugged. Keep the record so it can
                    # heal on a later start.
                    missing += 1
                    continue
                job.file = found
                relocated += 1
                self._save(job)
            self.jobs[job.id] = job

        adopted = await self._adopt_orphans(by_id, claimed)

        if relocated or adopted or missing:
            parts = []
            if relocated:
                parts.append(f"{relocated} relocated")
            if adopted:
                parts.append(f"{adopted} adopted")
            if missing:
                parts.append(f"{missing} missing")
            print(f"nagare: library {len(self.jobs)} items ({', '.join(parts)})", flush=True)

    async def _adopt_orphans(self, by_id: dict[str, str], claimed: set[str]) -> int:
        """Rebuild a library entry from a media file that has no index entry.

        Everything an entry needs is either in the filename (id, title) or in the
        file itself (duration, size), so a lost index is not a lost library:
        delete every json and the next start puts it all back. It is also what
        catches a file that was removed from the library with its file kept and
        then wanted back.
        """
        adopted = 0
        for video_id, name in by_id.items():
            if video_id in claimed or video_id in self.jobs:
                continue
            path = config.MEDIA / name
            try:
                stat = path.stat()
            except OSError:
                continue
            marker = f"[{video_id}]"
            cut = path.stem.rfind(marker)
            title = (path.stem[:cut] if cut > 0 else path.stem).strip() or video_id
            duration = 0.0
            # An audio-only Opus download lands as .mp4 (see _container_for), so
            # the extension cannot say what this is; the streams inside can.
            audio_only = path.suffix.lower() == ".m4a"
            probe = await _ffprobe_streams(path)
            if probe:
                tracks, container = probe
                duration = max([container, *[t.seconds for t in tracks], 0.0])
                if tracks:
                    audio_only = not any(t.kind == "video" for t in tracks)
            thumb = config.THUMBS / f"{video_id}.jpg"
            job = Job(
                id=video_id,
                url=f"https://www.youtube.com/watch?v={video_id}",
                title=title,
                duration=duration,
                thumb_file=thumb.name if thumb.exists() else "",
                audio_only=audio_only,
                state="done",
                progress=1.0,
                file=name,
                fetched_bytes=stat.st_size,
                downloaded_bytes=stat.st_size,
                created=stat.st_mtime,
                finished=stat.st_mtime,
            )
            self.jobs[video_id] = job
            self._save(job)
            adopted += 1
        return adopted

    # ------------------------------------------------------------------- api

    def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def all(self) -> list[dict]:
        return [j.public() for j in sorted(self.jobs.values(), key=lambda j: -j.created)]

    async def enqueue(self, video: dict, quality: str) -> Job:
        quality = quality if quality in config.QUALITIES else config.DEFAULT_QUALITY
        job_id = video.get("id") or ""
        if not job_id:
            raise ValueError("video has no id")

        existing = self.jobs.get(job_id)
        if existing and existing.state not in TERMINAL:
            # Already on its way. Say so again: the client may have asked before
            # its event stream was connected.
            self._emit(existing)
            return existing
        if existing and existing.state == "done":
            # Nothing to download. The event is the whole answer here, because it
            # is what tells the client to play the local file instead of waiting
            # for a stream that will never start.
            self._emit(existing)
            return existing

        job = Job(
            id=job_id,
            url=video.get("url") or f"https://www.youtube.com/watch?v={job_id}",
            title=video.get("title") or job_id,
            uploader=video.get("uploader") or "",
            duration=float(video.get("duration") or 0),
            thumbnail=video.get("thumbnail") or "",
            quality=quality,
            audio_only=config.QUALITIES[quality]["audio_only"],
        )
        self.jobs[job_id] = job
        self._emit(job)
        self._tasks[job_id] = asyncio.create_task(self._supervise(job))
        return job

    async def cancel(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if not job or job.state in TERMINAL:
            return False
        self._update(job, state="cancelled", stage="cancelled")
        for proc in self.procs.get(job_id, []):
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
        task = self._tasks.get(job_id)
        if task:
            task.cancel()
        shutil.rmtree(config.WORK / job_id, ignore_errors=True)
        return True

    async def remove(self, job_id: str, delete_file: bool = True) -> bool:
        job = self.jobs.pop(job_id, None)
        if not job:
            return False
        if job.state not in TERMINAL:
            for proc in self.procs.get(job_id, []):
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
            task = self._tasks.get(job_id)
            if task:
                task.cancel()
        shutil.rmtree(config.WORK / job_id, ignore_errors=True)
        if not delete_file and job.file and (config.MEDIA / job.file).exists():
            # Keeping the file means keeping a record of it: without one the next
            # start would find an unindexed mp4 and adopt it right back in.
            job.hidden = True
            self._save(job)
        else:
            self._meta_path(job_id).unlink(missing_ok=True)
            if delete_file and job.file:
                (config.MEDIA / job.file).unlink(missing_ok=True)
        self._emit(Job(id=job_id, url="", state="removed"))
        return True

    # -------------------------------------------------------------- pipeline

    async def _supervise(self, job: Job) -> None:
        joblog = log.JobLog(
            job.id, url=job.url, title=job.title, quality=job.quality
        )
        self._logs[job.id] = joblog
        _log.info("queued %s %r (%s)", job.id, job.title, job.quality)
        try:
            self._update(job, stage="waiting for a slot")
            async with self._sem:
                await self._deliver(job)
        except asyncio.CancelledError:
            joblog.note("cancelled")
            raise
        except Exception as exc:  # noqa: BLE001 - surface anything to the UI
            # An unexpected exception used to reach the user as one sentence and
            # reach nobody else at all, so the traceback goes to the run log.
            _log.exception("%s died outside the retry loop", job.id)
            joblog.note(f"unexpected error: {exc!r}")
            self._fail(job, str(exc))
        finally:
            self._tasks.pop(job.id, None)
            self._notes.pop(job.id, None)
            self._logs.pop(job.id, None)
            joblog.close(f"{job.state}: {job.error or job.file or job.stage}")
            log.prune_job_logs()

    async def _deliver(self, job: Job) -> None:
        """Keep trying, across both routes, until one attempt yields a whole file.

        A 403 here is a coin toss rather than a verdict. Measured on this network,
        the same request is refused about half the time and served the rest, on
        either route and with no pattern to it, so one refusal must not kill a job
        and must not write off the direct route either: direct is several times
        faster than the tunnel whenever it works.

        What does settle the route is a download that dies after megabytes rather
        than at byte zero. That is the 10 MiB chunk boundary, it will fall in the
        same place every time, and only somebody else's address gets past it, so
        the direct route hands its remaining turns to the tunnel.

        Bounded throughout: config.MAX_ATTEMPTS in total, a growing pause between
        them, and a failure that is not about the network at all (private,
        removed, geo-blocked) still ends the job on the spot.
        """
        joblog = self._logs.get(job.id)
        budget = max(config.MAX_ATTEMPTS, 1)
        # Half the budget to the fast route, the rest to the tunnel. With no
        # tunnel to be had, every attempt is a direct one.
        direct_share = max(budget // 2, 1) if fallback.available() else budget
        capped_hits = 0       # times the direct route cut off partway
        tunnel_down = ""      # ssh could not be brought up, stop asking
        tries: list[tuple[str, str]] = []
        last = ""

        for attempt in range(1, budget + 1):
            use_tunnel = (
                fallback.available()
                and not tunnel_down
                and (capped_hits or attempt > direct_share)
            )
            if capped_hits >= 2 and not use_tunnel:
                # Cut off twice in the same place with nowhere else to go. Once
                # could have been an unlucky request mid download; twice is the
                # cap, and every further attempt would end at the same byte.
                if joblog:
                    joblog.note(
                        f"giving up early: cut off partway {capped_hits} times"
                        f" and no fallback route is available ({tunnel_down or 'not configured'})"
                    )
                break
            route = config.FALLBACK_HOST if use_tunnel else "direct"
            where = f"via {route}" if use_tunnel else "direct"
            self._notes[job.id] = (
                f"attempt {attempt}/{budget} {where}: " if attempt > 1 else ""
            )
            self._update(job, via=route, error="")

            failure = ""
            started = time.monotonic()
            _log.info("%s attempt %d/%d %s", job.id, attempt, budget, where)
            try:
                if use_tunnel:
                    async with fallback.tunnel() as proxy:
                        if joblog:
                            joblog.attempt(attempt, budget, route, proxy)
                        await self._attempt(job, proxy=proxy)
                else:
                    if joblog:
                        joblog.attempt(attempt, budget, route)
                    await self._attempt(job)
                self._notes.pop(job.id, None)
                _log.info(
                    "%s done in %.1fs on attempt %d (%s)",
                    job.id, time.monotonic() - started, attempt, route,
                )
                return
            except fallback.TunnelError as exc:
                tunnel_down = str(exc)
                failure = f"{route} could not be reached: {exc}"
            except DownloadFailure as exc:
                if job.state == "cancelled":
                    self._notes.pop(job.id, None)
                    return
                failure = exc.detail
                if not exc.retryable:
                    # Nothing about this one will be different next time.
                    if joblog:
                        joblog.note(f"not retryable, stopping here: {failure}")
                    _log.warning("%s failed, not retryable: %s", job.id, failure)
                    self._fail(job, failure)
                    return
                if not use_tunnel and job.downloaded_bytes >= config.CAPPED_AFTER_BYTES:
                    capped_hits += 1

            # Where an attempt stopped is the fact that distinguishes a refused
            # request from a served-then-capped one, and it was previously kept
            # only as a >= comparison against CAPPED_AFTER_BYTES that nothing
            # ever wrote down. Both numbers go in, because "it stopped at the
            # same byte every time" is a different diagnosis from "it stopped
            # somewhere different every time", and neither was answerable
            # before.
            if joblog:
                joblog.note(
                    f"attempt {attempt} failed after {time.monotonic() - started:.1f}s"
                    f" at {job.downloaded_bytes} of {job.total_bytes or 'unknown'} bytes"
                    f": {failure}"
                )
            _log.warning(
                "%s attempt %d/%d %s failed at %d bytes: %s",
                job.id, attempt, budget, where, job.downloaded_bytes, failure,
            )
            tries.append((route, failure))
            last = failure
            if attempt < budget:
                delay = min(config.RETRY_BACKOFF * attempt, config.RETRY_BACKOFF_MAX)
                self._notes.pop(job.id, None)
                self._update(job, stage=f"{_short(failure)}, retrying in {delay:.0f}s")
                await asyncio.sleep(delay)

        self._fail(job, _gave_up(last, tries, capped_hits > 0, tunnel_down))

    async def _attempt(self, job: Job, proxy: str = "") -> None:
        """One end to end try at fetching this video, leaving no trace if it fails.

        Raises DownloadFailure on anything that did not produce a whole file, so
        the caller can decide whether another route is worth trying. The working
        directory is this attempt's alone: it goes at the start, in case an
        earlier try left half a video there, and it goes again on any failure, so
        the next try never inherits somebody else's segments and no playlist is
        left advertising a stream nobody is writing.
        """
        workdir = config.WORK / job.id
        shutil.rmtree(workdir, ignore_errors=True)
        workdir.mkdir(parents=True, exist_ok=True)
        try:
            await self._run(job, workdir, proxy)
        except BaseException:
            shutil.rmtree(workdir, ignore_errors=True)
            raise

    async def _run(self, job: Job, workdir: Path, proxy: str = "") -> None:
        """The pipeline itself: probe, spawn, mux, finalise."""
        joblog = self._logs.get(job.id)
        self._update(
            job,
            state="running",
            stage="asking YouTube for the streams",
            watchable=False,
            progress=0.0,
            fetched_bytes=0,
            downloaded_bytes=0,
            total_bytes=0,
            speed_bps=0.0,
            eta_seconds=0,
            speed=0.0,
        )

        thumb = await ytx.cache_thumb(job.id, job.thumbnail)
        if thumb:
            self._update(job, thumb_file=thumb)

        fmt = config.QUALITIES[job.quality]["fmt"]

        format_id, acodec, duration = await self._probe(job, fmt, proxy)
        if duration and not job.duration:
            self._update(job, duration=duration)
        # Which rung of the ladder YouTube actually handed back. When a 1080p
        # request quietly becomes a progressive 360p stream, or an adaptive pair
        # becomes a single muxed one, this line is where it shows.
        if joblog:
            joblog.note(
                f"selector {fmt!r} resolved to format {format_id!r}"
                f" (acodec {acodec or 'unknown'}, duration {duration or job.duration:.0f}s)"
            )
        _log.info("%s selected format %s", job.id, format_id)

        # Each selected stream gets its own yt-dlp. That matters for speed: when a
        # single yt-dlp has to merge, it hands the download to ffmpeg, which pulls
        # each URL over one plain connection and YouTube throttles that to a crawl
        # (measured ~175 KB/s). Asking for one format at a time keeps yt-dlp's own
        # chunked downloader, which is not throttled (~1.3 MB/s on the same video),
        # and running them in parallel into one muxer keeps playback progressive.
        streams = [s for s in format_id.split("+") if s] or [fmt]
        meter = _Meter(len(streams))

        self._update(job, stage="starting the streams")

        proxy_args = ["--proxy", proxy] if proxy else []
        read_fds: list[int] = []
        downloaders: list[asyncio.subprocess.Process] = []
        for spec in streams:
            # Deliberately not --no-warnings. yt-dlp says most of what is wrong
            # with a download in warnings rather than errors: which client it
            # fell back to, that a client was skipped for want of a token, that
            # formats it would have preferred are missing. Suppressing those is
            # what left "HTTP Error 403: Forbidden" standing alone with no
            # explanation attached to it. They go to the transcript, and
            # _first_error still only quotes a real ERROR line at the user.
            argv = [
                sys.executable, "-m", "yt_dlp",
                "--no-playlist", "--no-part",
                *config.ytdlp_client_args(),
                # Not -q: quiet implies no progress, and without progress
                # there is nothing to report. --newline because a bar that
                # redraws with \r never finishes a line to read.
                "--newline", "--progress-delta", "0.4",
                "--progress-template", _PROGRESS_TEMPLATE,
                *_RETRY_ARGS, *proxy_args,
                "-f", spec, "-o", "-", job.url,
            ]
            if joblog:
                joblog.argv(f"yt-dlp stream {len(downloaders)} ({spec})", argv)
            read_fd, write_fd = os.pipe()
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdout=write_fd,
                    stderr=asyncio.subprocess.PIPE,
                )
            finally:
                os.close(write_fd)
            read_fds.append(read_fd)
            downloaders.append(proc)

        inputs: list[str] = []
        for fd in read_fds:
            inputs += ["-i", f"pipe:{fd}"]

        if job.audio_only:
            maps = ["-map", "0:a:0"]
        elif len(read_fds) > 1:
            maps = ["-map", "0:v:0", "-map", "1:a:0"]
        else:
            maps = ["-map", "0:v:0?", "-map", "0:a:0?"]

        # AAC arriving as ADTS cannot enter MP4 as-is; the muxer rejects the
        # packets outright. The filter converts it, and is a no-op when the
        # stream is already in the ASC form MP4 wants.
        abitstream = ["-bsf:a", "aac_adtstoasc"] if _is_aac(acodec) else []
        ffmpeg_cmd = [
            config.FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error",
            *inputs, *maps, "-c", "copy", *abitstream,
            "-f", "hls",
            "-hls_time", str(config.SEGMENT_SECONDS),
            "-hls_playlist_type", "event",
            "-hls_segment_type", "fmp4",
            "-hls_fmp4_init_filename", "init.mp4",
            "-hls_segment_filename", "seg%05d.m4s",
            "-progress", "pipe:1", "-stats_period", "0.4",
            "index.m3u8",
        ]

        if joblog:
            joblog.argv(f"ffmpeg (cwd {workdir})", ffmpeg_cmd)
        try:
            ffmpeg = await asyncio.create_subprocess_exec(
                *ffmpeg_cmd,
                cwd=workdir,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                pass_fds=tuple(read_fds),
            )
        finally:
            # The read ends belong to ffmpeg now. Holding them open here would
            # stop ffmpeg ever seeing EOF, and the job would hang at 100%.
            for fd in read_fds:
                os.close(fd)

        self.procs[job.id] = [*downloaders, ffmpeg]

        yt_err: list[str] = []
        ff_err: list[str] = []
        try:
            await asyncio.gather(
                self._pump_ffmpeg_progress(job, ffmpeg, meter),
                self._drain(ffmpeg.stderr, ff_err, joblog, "ffmpeg"),
                *[
                    self._pump_ytdlp_stderr(job, proc, yt_err, meter, i)
                    for i, proc in enumerate(downloaders)
                ],
            )
            yt_rcs = [await p.wait() for p in downloaders]
            yt_rc = next((rc for rc in yt_rcs if rc != 0), 0)
            ff_rc = await ffmpeg.wait()
        finally:
            self.procs.pop(job.id, None)

        if joblog:
            # Per stream rather than summed. The job only ever carried the sum,
            # which cannot tell "the video stream was cut off at 30 MB while the
            # audio finished" from "both stopped early", and those want
            # different fixes.
            for i, (rc, stream) in enumerate(zip(yt_rcs, meter.streams)):
                joblog.note(
                    f"stream {i} ({streams[i] if i < len(streams) else '?'}):"
                    f" yt-dlp {_rc(rc)}, {stream.downloaded} of"
                    f" {stream.total or 'unknown'} bytes"
                    f"{', finished' if stream.finished else ''}"
                )
            joblog.note(
                f"ffmpeg {_rc(ff_rc)}, wrote {meter.media_seconds:.0f}s of media"
            )

        if job.state == "cancelled":
            return

        # A yt-dlp that died is a failure even once the video is watchable. Its
        # pipe closing looks like a clean end of stream to ffmpeg, which then
        # exits 0 over half a video; believing ffmpeg here is what used to save
        # a truncated file as though it were finished.
        if ff_rc != 0 or yt_rc != 0:
            # yt-dlp's ERROR line is usually the root cause ("Video unavailable");
            # ffmpeg's is the proximate one. Prefer the root cause when there is
            # one, and never quote yt-dlp's narration at the user as though it
            # were an explanation.
            detail = (
                _first_error(yt_err)
                or (_plain(ff_err[-1])[:300] if ff_err else "")
                or _exit_note(yt_rc, ff_rc)
            )
            # Bytes were flowing and then they stopped. That is an interrupted
            # transfer whatever the message happens to say, and it deserves
            # another go even when the process died too abruptly to explain
            # itself. A video that is simply gone never gets a byte, so this
            # stays false for the failures that would only fail again.
            interrupted = job.downloaded_bytes > 0 and (
                job.total_bytes == 0 or job.downloaded_bytes < job.total_bytes
            )
            raise DownloadFailure(
                detail, retryable=fallback.looks_blocked(detail) or interrupted
            )

        await self._finalise(job, workdir)

    async def _probe(self, job: Job, fmt: str, proxy: str = "") -> tuple[str, str, float]:
        """Ask yt-dlp what it is about to hand us, without downloading anything.

        Cheap, and it buys four things: the concrete format ids (so each stream can
        be fetched separately at full speed), the audio codec (so ffmpeg gets the
        right bitstream filter), the real duration (so progress means something when
        the client only pasted a URL), and an early, readable error for videos that
        are private, geo-blocked or gone.

        It takes the proxy too. On a flagged network the format list itself comes
        back short, so resolving from the same address the media will be fetched
        from is the only way the two agree.
        """
        joblog = self._logs.get(job.id)
        proxy_args = ["--proxy", proxy] if proxy else []
        # See the note on the downloaders: warnings stay on, because this is the
        # step where yt-dlp explains which clients it had to skip and why, and
        # that explanation is the whole reason a format list comes back short.
        argv = [
            sys.executable, "-m", "yt_dlp", "--simulate", "--no-playlist",
            *config.ytdlp_client_args(),
            *_RETRY_ARGS, *proxy_args, "-f", fmt,
            "--print", "%(format_id)s|%(acodec)s|%(duration)s",
            job.url,
        ]
        if joblog:
            joblog.argv("yt-dlp probe", argv)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        narration = [ln for ln in err.decode(errors="replace").splitlines() if ln.strip()]
        if joblog:
            for line in narration:
                joblog.out("probe", line.strip())
        if proc.returncode != 0:
            message = _first_error(narration)
            message = message or "yt-dlp could not read that video"
            if joblog:
                joblog.note(f"probe failed, yt-dlp {_rc(proc.returncode or 0)}: {message}")
            _log.warning("%s probe failed: %s", job.id, message)
            raise DownloadFailure(message, retryable=fallback.looks_blocked(message))
        text = out.decode(errors="replace").strip()
        line = text.splitlines()[-1] if text else ""
        parts = line.split("|")
        format_id = parts[0].strip() if parts else ""
        acodec = parts[1].strip() if len(parts) > 1 else ""
        try:
            duration = float(parts[2])
        except (IndexError, ValueError):
            duration = 0.0
        return format_id, acodec, duration

    async def _pump_ffmpeg_progress(
        self, job: Job, proc: asyncio.subprocess.Process, meter: _Meter
    ) -> None:
        """ffmpeg -progress emits key=value lines; out_time_us is what we care about.

        out_time is how much *media* has been written, which is what makes a video
        watchable, and it is the progress fallback for a video whose byte totals
        never showed up.
        """
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode(errors="replace").strip()
            key, _, value = line.partition("=")
            if key == "out_time_us" and value.isdigit():
                meter.media_seconds = int(value) / 1_000_000
                if not job.watchable and (config.WORK / job.id / "index.m3u8").exists():
                    job.watchable = True
                    job.stage = self._labelled(job, "ready to watch")
            elif key == "speed":
                with contextlib.suppress(ValueError):
                    job.speed = float(value.rstrip("x").strip() or 0)
            elif key == "progress":
                if job.watchable and self._bare_stage(job) in ("", "ready to watch", "downloading"):
                    job.stage = self._labelled(job, "downloading")
                self._tick(job, meter)

    async def _pump_ytdlp_stderr(
        self,
        job: Job,
        proc: asyncio.subprocess.Process,
        sink: list[str],
        meter: _Meter,
        index: int,
    ) -> None:
        """yt-dlp reports progress and narrates format selection on stderr.

        Both, on stderr, because -o - puts the media on stdout and switches all
        logging over. The progress lines are ours (see _PROGRESS_TEMPLATE); the
        rest is narration, and all of it goes to the transcript. Only a sixty
        line tail is kept in memory, because that part exists to pick one
        sentence for the user out of, not to be the record.
        """
        assert proc.stderr is not None
        joblog = self._logs.get(job.id)
        stream = meter.streams[min(index, len(meter.streams) - 1)]
        while True:
            raw = await proc.stderr.readline()
            if not raw:
                break
            line = raw.decode(errors="replace").strip()
            if not line or _is_progress_noise(line):
                continue

            parsed = _parse_progress(line)
            if parsed is not None:
                (stream.downloaded, stream.total, stream.speed,
                 stream.eta, stream.finished) = parsed
                self._tick(job, meter)
                continue

            if joblog:
                joblog.out(f"yt-dlp {index}", line)
            sink.append(line)
            if len(sink) > 60:
                del sink[0]
            if not job.watchable and job.downloaded_bytes == 0 and (
                line.startswith("[info]") or "Extracting" in line
            ):
                self._update(job, stage="resolving streams")

    @staticmethod
    async def _drain(
        stream, sink: list[str], joblog: log.JobLog | None = None, tag: str = ""
    ) -> None:
        """Read a stderr to the end, keeping the tail and transcribing all of it.

        The sink is bounded because it only exists to pick a sentence for the
        user out of. The transcript is not: a line is written the moment it is
        read, so the sixty-first line back is still on disk when it turns out to
        be the one that mattered.
        """
        if stream is None:
            return
        while True:
            raw = await stream.readline()
            if not raw:
                break
            text = raw.decode(errors="replace").strip()
            if text:
                if joblog:
                    joblog.out(tag, text)
                sink.append(text)
                if len(sink) > 60:
                    del sink[0]

    async def _finalise(self, job: Job, workdir: Path) -> None:
        """Glue the fMP4 segments back into one seekable file, then believe it.

        An HLS fMP4 init segment followed by its media segments *is* a valid
        fragmented mp4, so concatenating the bytes gives a playable file directly.
        The second pass only rewrites the index to the front (faststart) so the
        browser can seek without fetching the tail first.

        The file is built inside the working directory and only moved into the
        library once it has been measured. A half a video must never be given a
        library name, because from then on it is indistinguishable from a whole
        one.
        """
        self._update(job, state="finalizing", stage="assembling the file",
                     speed_bps=0.0, eta_seconds=0)

        init = workdir / "init.mp4"
        segments = sorted(workdir.glob("seg*.m4s"))
        if not init.exists() or not segments:
            raise DownloadFailure("no media was written", retryable=True)

        joined = workdir / "joined.mp4"
        with joined.open("wb") as out:
            for part in [init, *segments]:
                with part.open("rb") as src:
                    shutil.copyfileobj(src, out, length=1024 * 1024)

        container, ext = _container_for(job, await _ffprobe_streams(joined))
        built = workdir / f"final.{ext}"
        proc = await asyncio.create_subprocess_exec(
            config.FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-i", str(joined), "-c", "copy", "-movflags", "+faststart",
            "-f", container, str(built),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        await proc.communicate()

        if proc.returncode != 0 or not built.exists():
            # Fall back to the concatenated file: less seekable, but complete.
            shutil.move(str(joined), str(built))

        self._update(job, stage="checking the file")
        problem = await self._validate(job, built)
        joblog = self._logs.get(job.id)
        if joblog:
            joblog.note(
                f"assembled {len(segments)} segments into {built.name}"
                f" ({built.stat().st_size if built.exists() else 0} bytes):"
                f" {problem or 'measured whole'}"
            )
        if problem:
            raise DownloadFailure(problem, retryable=True)

        final = config.MEDIA / f"{_safe_name(job.title)} [{job.id}].{ext}"
        final.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(built), str(final))
        shutil.rmtree(workdir, ignore_errors=True)
        self._update(
            job,
            state="done",
            stage="",
            progress=1.0,
            watchable=False,
            file=final.name,
            error="",
            finished=time.time(),
            fetched_bytes=final.stat().st_size if final.exists() else job.fetched_bytes,
        )
        self._save(job)

    async def _validate(self, job: Job, path: Path) -> str:
        """Empty string if the file is whole, otherwise why it is not.

        A truncated download does not look truncated from the outside. When
        yt-dlp dies partway its pipe closes, ffmpeg reads that as a clean end of
        stream, and the container it writes still carries the duration the whole
        video was going to have. Only the stream that stopped early is short, so
        every stream has to be measured, not just the file: one real case had a
        36 second video track inside a 1473 second mp4.
        """
        probe = await _ffprobe_streams(path)
        if probe is None:
            # ffprobe could not be run at all. Not knowing is not the same as
            # knowing it is broken, so say nothing rather than fail a good file.
            return ""
        tracks, container = probe
        joblog = self._logs.get(job.id)
        if joblog:
            # The measurement itself, not just its verdict. "the video stream is
            # 36s of 1473s" is the sentence the user gets; the numbers behind it
            # are what tell you whether the expectation or the file was wrong.
            joblog.note(
                f"ffprobe: container {container:.1f}s, expected {job.duration:.1f}s, "
                + ", ".join(f"{t.kind}/{t.codec} {t.seconds:.1f}s" for t in tracks)
            )
        if not tracks:
            return "the finished file has no playable streams in it"

        kinds = {track.kind for track in tracks}
        if "audio" not in kinds:
            return "the finished file has no audio stream"
        if not job.audio_only and "video" not in kinds:
            return "the finished file has no video stream"

        # What the file should have been: whatever anybody claims is longest.
        # The container header alone is not enough, since it is exactly what a
        # truncated file lies about.
        expected = max([job.duration, container, *[t.seconds for t in tracks], 0.0])
        if expected <= 0:
            return ""
        tolerance = max(expected * config.DURATION_TOLERANCE, config.DURATION_FLOOR)
        for track in tracks:
            if track.seconds <= 0:
                continue  # this container did not record one; nothing to compare
            if expected - track.seconds > tolerance:
                return (
                    f"the download stopped early: the {track.kind} stream is "
                    f"{_clock(track.seconds)} of {_clock(expected)}"
                )
        return ""


def _safe_name(title: str) -> str:
    cleaned = re.sub(r'[/\\:*?"<>|\x00-\x1f]', "_", title).strip(" .")
    return (cleaned or "video")[:120]


def _media_by_id() -> dict[str, str]:
    """Index the media directory by the [id] token in each filename."""
    found: dict[str, str] = {}
    for path in sorted(config.MEDIA.glob("*")):
        if not path.is_file() or path.name.startswith("."):
            continue
        if path.suffix.lower() not in _MEDIA_EXTS:
            continue
        # Last token wins: a title is perfectly entitled to its own brackets.
        ids = _ID_IN_NAME.findall(path.stem)
        if ids:
            found.setdefault(ids[-1], path.name)
    return found


async def _ffprobe_streams(path: Path) -> tuple[list[_Track], float] | None:
    """What is actually in the file, or None if ffprobe could not read it."""
    try:
        proc = await asyncio.create_subprocess_exec(
            config.FFPROBE, "-v", "error", "-of", "json",
            "-show_entries", "format=duration:stream=codec_type,codec_name,duration",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return None
    out, _ = await proc.communicate()
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(out.decode(errors="replace") or "{}")
    except json.JSONDecodeError:
        return None
    tracks = [
        _Track(entry.get("codec_type") or "", entry.get("codec_name") or "",
               _seconds(entry.get("duration")))
        for entry in data.get("streams") or []
    ]
    tracks = [t for t in tracks if t.kind in ("video", "audio")]
    return tracks, _seconds((data.get("format") or {}).get("duration"))


def _container_for(job: Job, probe: tuple[list[_Track], float] | None) -> tuple[str, str]:
    """The ffmpeg output format and file extension this content can live in.

    Video files are mp4 whatever the codecs: h264, VP9 and AV1 all sit in it
    happily, and so does Opus alongside them. The exception is an audio-only
    Opus track, which is a real constraint rather than a preference: the ipod
    muxer that gives .m4a its profile refuses Opus outright ("Could not write
    header"), so that one gets a plain mp4 instead. Chrome and mpv both play
    Opus in mp4; silently degrading the format ladder to avoid the case would
    have cost the more reliable stream.
    """
    if not job.audio_only:
        return "mp4", "mp4"
    tracks = probe[0] if probe else []
    audio = next((t.codec.lower() for t in tracks if t.kind == "audio"), "")
    if audio and audio not in _IPOD_CODECS:
        return "mp4", "mp4"
    return "ipod", "m4a"


def _seconds(value) -> float:
    try:
        return max(float(value), 0.0)
    except (TypeError, ValueError):
        return 0.0


def _clock(seconds: float) -> str:
    total = int(seconds)
    if total >= 3600:
        return f"{total // 3600}:{total // 60 % 60:02d}:{total % 60:02d}"
    return f"{total // 60}:{total % 60:02d}"


def _number(token: str) -> float:
    """yt-dlp renders an unknown field as NA in a progress template."""
    try:
        return float(token)
    except ValueError:
        return 0.0


def _parse_progress(line: str) -> tuple[int, int, float, int, bool] | None:
    """One line of _PROGRESS_TEMPLATE, or None if this is not one."""
    if not line.startswith(_PROGRESS_PREFIX):
        return None
    parts = line[len(_PROGRESS_PREFIX):].split()
    if len(parts) < 6:
        return None
    downloaded = int(_number(parts[0]))
    # total_bytes is exact and total_bytes_estimate is a guess from the bitrate;
    # either is better than pinning the bar at zero.
    total = int(_number(parts[1])) or int(_number(parts[2]))
    return downloaded, total, _number(parts[3]), int(_number(parts[4])), parts[5] == "finished"


def _is_aac(acodec: str) -> bool:
    a = (acodec or "").lower()
    return a.startswith("mp4a") or "aac" in a


def _is_progress_noise(line: str) -> bool:
    """ffmpeg's per-frame stats, which yt-dlp's internal muxer emits on stderr.

    Without this the last line of the buffer is always a stats line, which would
    then be reported to the user as though it were the error.
    """
    return line.startswith(("frame=", "size=", "Press [q]")) or "Last message repeated" in line


def _first_error(lines: list[str]) -> str:
    """The line yt-dlp meant as the explanation, if it wrote one at all.

    Warnings are skipped rather than quoted. Now that they are no longer
    suppressed they are the most useful thing in the transcript, and also the
    most misleading thing to put in front of a user: "these formats may yield
    HTTP Error 403" contains the word Error, arrives before the real failure,
    and describes a possibility rather than what happened. The transcript keeps
    them; this picks what to say out loud.
    """
    for line in lines:
        if line.lstrip().startswith("ERROR"):
            return line.replace("ERROR:", "").strip()[:300]
    for line in lines:
        if "Error" in line and not line.lstrip().upper().startswith("WARNING"):
            return line.strip()[:300]
    return ""


def _plain(line: str) -> str:
    """Strip ffmpeg's component tag, which is an address and helps nobody:
    "[in#0/mov,mp4 @ 0x55aa9c0a9400] partial file" -> "partial file"."""
    return re.sub(r"^\[[^\]]*@\s*0x[0-9a-f]+\]\s*", "", line).strip()


def _short(detail: str) -> str:
    """A failure boiled down to something that fits under a progress bar."""
    text = detail.strip()
    for phrase in ("HTTP Error 403: Forbidden", "Requested format is not available",
                   "the download stopped early", "could not be reached"):
        if phrase.lower() in text.lower():
            return phrase[0].upper() + phrase[1:]
    return text[:60].rstrip(" .,:") or "that attempt failed"


def _gave_up(last: str, tries: list[tuple[str, str]], capped: bool, tunnel_down: str) -> str:
    """The final word: what went wrong, and what was actually tried."""
    if not tries:
        return last or "the download failed"
    counted: dict[str, int] = {}
    for route, _ in tries:
        counted[route] = counted.get(route, 0) + 1
    spread = ", ".join(f"{n} {route}" for route, n in counted.items())
    note = ""
    if capped and tunnel_down:
        note = f"; the direct route cuts off partway and the tunnel was down ({tunnel_down})"
    elif capped:
        note = "; the direct route cuts off partway"
    plural = "" if len(tries) == 1 else "s"
    return f"{last} (gave up after {len(tries)} attempt{plural}: {spread}{note})"


def _exit_note(yt_rc: int, ff_rc: int) -> str:
    """Nobody left an error line, so say who died and how."""
    dead = [f"yt-dlp {_rc(yt_rc)}"] if yt_rc else []
    if ff_rc:
        dead.append(f"ffmpeg {_rc(ff_rc)}")
    return f"the download stopped early ({', '.join(dead)})"


def _rc(code: int) -> str:
    return f"was killed by signal {-code}" if code < 0 else f"exited {code}"


manager = JobManager()
