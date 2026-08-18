"""What happened, written down.

A failed download used to leave one sentence behind: the `error` field in the
job's json, which is the last thing yt-dlp said, trimmed to fit under a progress
bar. That is enough to tell you a video did not arrive and nothing like enough
to tell you why. Everything that would have explained it, the warning naming the
missing token, the client the extractor settled on, the exact argv, which of the
two streams died and how many bytes it had, the route each attempt went out on,
was read into a sixty line buffer and dropped on the floor when the attempt
ended.

So there are two logs here.

`nagare.log` is the run. One rotating file, one line per event, every job
interleaved. Read it to answer "what has this server been doing".

`jobs/<id>.log` is one video's whole story: the argv of every process it
started, and every line those processes wrote on stderr, verbatim and in order,
under a header per attempt saying which route it took. Read it to answer "why
did that one fail". It is written as the lines arrive rather than assembled at
the end, so it survives a kill and can be followed with `tail -f` while the job
is still running.

Neither is behind a debug flag. A flag that has to be set beforehand is always
off when it is needed, because the failures worth a transcript are the ones that
happen once, on a network you are not on, while nobody is watching a terminal.
What keeps that affordable is rotation and a byte cap, not silence.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from . import config

_ROOT_NAME = "nagare"
_configured = False


def get(name: str = "") -> logging.Logger:
    """The logger for one area, e.g. `log.get("jobs")`."""
    return logging.getLogger(f"{_ROOT_NAME}.{name}" if name else _ROOT_NAME)


def _level(name: str, default: int) -> int:
    value = getattr(logging, (name or "").upper(), None)
    return value if isinstance(value, int) else default


def setup() -> Path:
    """Attach the handlers, once, and return the path of the run log."""
    global _configured

    path = config.LOGS / "nagare.log"
    if _configured:
        return path

    (config.LOGS / "jobs").mkdir(parents=True, exist_ok=True)

    logger = get()
    logger.setLevel(min(_level(config.LOG_LEVEL, logging.INFO), logging.INFO))
    # Nothing above us has handlers worth reaching, and propagating would let a
    # library's basicConfig double every line.
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)

    to_file = logging.handlers.RotatingFileHandler(
        path,
        maxBytes=config.LOG_MAX_BYTES,
        backupCount=config.LOG_BACKUPS,
        encoding="utf-8",
    )
    to_file.setLevel(_level(config.LOG_LEVEL, logging.INFO))
    to_file.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)-7s %(name)-14s %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    logger.addHandler(to_file)

    # The terminal is a person, not a record, so it stays quiet by default: the
    # file has everything either way.
    to_console = logging.StreamHandler(sys.stderr)
    to_console.setLevel(_level(config.LOG_CONSOLE_LEVEL, logging.WARNING))
    to_console.setFormatter(logging.Formatter("nagare: %(message)s"))
    logger.addHandler(to_console)

    _configured = True
    prune_job_logs()
    return path


def _version(*argv: str) -> str:
    """One tool's version string, or why it could not be asked."""
    try:
        out = subprocess.run(
            argv, capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"unavailable ({exc})"
    line = (out.stdout or out.stderr or "").strip().splitlines()
    return line[0] if line else "unknown"


def environment() -> None:
    """Everything version dependent, recorded at startup.

    Worth a few seconds of subprocess time exactly once: a download that works
    today and 403s tomorrow is usually a yt-dlp that YouTube moved out from
    under, and the first question anyone asks of a transcript is which build
    produced it. Asked of the interpreter that will actually run the downloads,
    not of whatever `yt-dlp` happens to be first on PATH.
    """
    logger = get("env")
    logger.info("nagare starting, library %s", config.ROOT)
    logger.info("python %s (%s)", sys.version.split()[0], sys.executable)
    logger.info("yt-dlp %s", _version(sys.executable, "-m", "yt_dlp", "--version"))
    logger.info("ffmpeg %s", _version(config.FFMPEG, "-version"))
    logger.info(
        "fallback %s (host %s), concurrency %d, quality %s",
        "on" if config.FALLBACK_ENABLED else "off",
        config.FALLBACK_HOST,
        config.MAX_CONCURRENT,
        config.DEFAULT_QUALITY,
    )
    for name, value in sorted(os.environ.items()):
        if name.startswith("NAGARE_"):
            logger.info("env %s=%s", name, value)


def prune_job_logs() -> None:
    """Keep the newest transcripts and forget the rest.

    By count rather than by age: a library that is used once a month should
    still have its last few failures in it.
    """
    folder = config.LOGS / "jobs"
    try:
        files = sorted(folder.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return
    for stale in files[max(config.JOB_LOG_KEEP, 1):]:
        try:
            stale.unlink()
        except OSError:
            pass


class JobLog:
    """One video's transcript, appended to as its pipeline talks.

    Every write is flushed. That looks wasteful next to a buffered file and is
    not: these are a few hundred short lines over minutes, and the case the
    transcript exists for is a process that is about to be killed, where a
    buffer is the difference between an explanation and an empty file.

    Failing to write must never fail a download, so every operation here
    swallows its own errors. A log that can take a job down with it is worse
    than no log.
    """

    def __init__(self, job_id: str, *, url: str = "", title: str = "", quality: str = "") -> None:
        self.job_id = job_id
        self.path = config.LOGS / "jobs" / f"{job_id}.log"
        self._fh = None
        self._written = 0
        self._capped = False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # A re-queued video appends to its own history rather than erasing
            # it, since "it worked the third time" is itself worth knowing. The
            # cap is what stops that growing without end.
            self._fh = self.path.open("a", encoding="utf-8", errors="replace")
            self._written = self.path.stat().st_size
        except OSError as exc:
            get("log").warning("cannot write %s: %s", self.path, exc)
            return
        self.rule()
        self.note(f"{title or '(untitled)'}  [{job_id}]")
        self.note(f"url      {url}")
        self.note(f"quality  {quality}")
        self.note(f"started  {time.strftime('%Y-%m-%d %H:%M:%S')}")

    # ------------------------------------------------------------------ write

    def _write(self, text: str) -> None:
        if self._fh is None or self._capped:
            return
        try:
            self._fh.write(text)
            self._fh.flush()
        except OSError:
            self._fh = None
            return
        self._written += len(text)
        if self._written >= config.JOB_LOG_MAX_BYTES:
            self._capped = True
            try:
                self._fh.write(
                    f"\n... transcript capped at {config.JOB_LOG_MAX_BYTES} bytes"
                    " (NAGARE_JOB_LOG_MAX_BYTES)\n"
                )
                self._fh.flush()
            except OSError:
                self._fh = None

    def rule(self) -> None:
        self._write("\n" + "=" * 78 + "\n")

    def note(self, text: str) -> None:
        """A line nagare wrote itself, as opposed to one a subprocess wrote."""
        self._write(f"{time.strftime('%H:%M:%S')}  {text}\n")

    def attempt(self, n: int, budget: int, route: str, proxy: str = "") -> None:
        self._write("\n" + "-" * 78 + "\n")
        via = f"via {route} ({proxy})" if proxy else route
        self.note(f"attempt {n}/{budget}  {via}")

    def argv(self, label: str, args: list[str]) -> None:
        """The exact command, quoted so it can be pasted into a shell.

        The single most useful line in the file: it turns "nagare could not
        download this" into something anyone can run by hand and watch fail.
        """
        self.note(f"$ {label}")
        self._write("    " + " ".join(shlex.quote(str(a)) for a in args) + "\n")

    def out(self, tag: str, line: str) -> None:
        """One line of a subprocess's stderr, verbatim, tagged with who said it."""
        self._write(f"  [{tag}] {line}\n")

    def close(self, outcome: str) -> None:
        self.note(outcome)
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None
