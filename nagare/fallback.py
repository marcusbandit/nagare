"""Borrow a friendlier network when this one is blocked.

YouTube scores some shared exits (campus wifi, VPN pools) as suspicious. The
symptom is not an outright refusal: extraction quietly comes back with the
adaptive formats missing, and the urls it does hand over start returning
``HTTP Error 403`` a few megabytes into the download. No amount of rate
limiting, resuming or client switching helps, because the address is the
problem.

An ordinary residential line is not flagged, so the fix is to borrow one::

    ssh -N -D <port> <host>   ->   yt-dlp --proxy socks5://127.0.0.1:<port>

Only packets travel. The remote side never sees a yt-dlp or an ffmpeg, which
matters because the box on the other end of this is usually a small one that
has neither installed.

One tunnel serves every job that needs it: it is reference counted, brought up
on first use, and torn down as soon as the last holder lets go, so an idle
nagare leaves no ssh behind.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import socket
import time

from . import config, log, ytx

_log = log.get("fallback")


class TunnelError(RuntimeError):
    """The tunnel could not be brought up, with a reason worth showing."""


# Failures that mean "this network is the problem" rather than "this video is
# the problem". Matched case insensitively against yt-dlp's own error text.
# Deliberately absent: "video unavailable" and "private video", which say the
# same thing from every address and would only buy a pointless second attempt.
_BLOCKED_HINTS = (
    "http error 403",
    "forbidden",
    "requested format is not available",
    "unable to download video data",
    "unable to download format",
    "unable to download api page",
    "fragment",
    "http error 429",
    "too many requests",
    "sign in to confirm you",
    "confirm you're not a bot",
    "not available in your country",
    "connection reset",
    "connection refused",
    "read timed out",
    "remote end closed connection",
    "content too short",
    "the download stopped early",  # our own truncation check, see jobs._validate
)


def looks_blocked(text: str) -> bool:
    """Whether this failure is worth retrying from somewhere else."""
    low = (text or "").lower()
    return any(hint in low for hint in _BLOCKED_HINTS)


def available() -> bool:
    """Whether a fallback route is possible at all on this machine."""
    return bool(config.FALLBACK_ENABLED and config.FALLBACK_HOST and shutil.which("ssh"))


def status() -> dict:
    """Small summary for /api/config."""
    return {
        "enabled": available(),
        "host": config.FALLBACK_HOST,
        "up": _proc is not None and _proc.returncode is None,
    }


def last_words() -> str:
    """ssh's last complaint, for when a job fails while the tunnel is up."""
    return _stderr[-1][:200] if _stderr else ""


# ------------------------------------------------------------------ the tunnel

_lock = asyncio.Lock()
_proc: asyncio.subprocess.Process | None = None
_port = 0
_users = 0
_stderr: list[str] = []
_drain_task: asyncio.Task | None = None

_ytx_lock = asyncio.Lock()
_ytx_users = 0


def _free_port() -> int:
    """Ask the kernel for a port nobody is on.

    Racy in principle, but ssh starts immediately after with
    ExitOnForwardFailure, so losing the race surfaces as a clean error instead
    of a tunnel quietly pointing somewhere else. Never a fixed port: the user
    may well have their own ssh -D running already.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _drain(stream, sink: list[str]) -> None:
    if stream is None:
        return
    while True:
        raw = await stream.readline()
        if not raw:
            break
        line = raw.decode(errors="replace").strip()
        if line:
            # ssh only speaks up when something is wrong, so every line it does
            # write is worth a place in the run log. The sink stays a ten line
            # tail: that one is for quoting a reason at the user.
            _log.warning("ssh: %s", line)
            sink.append(line)
            del sink[:-10]


def _reason(proc: asyncio.subprocess.Process, sink: list[str]) -> str:
    return sink[-1][:200] if sink else f"ssh exited {proc.returncode}"


async def _wait_until_listening(proc: asyncio.subprocess.Process, port: int, sink: list[str]) -> None:
    """Wait for the SOCKS port to actually accept a connection.

    ssh opens the listener some way into its handshake, so a port that answers
    is the only honest signal that the tunnel is usable. Bounded by the
    configured timeout: a job must never hang forever on an unreachable box.
    """
    deadline = time.monotonic() + max(config.FALLBACK_TIMEOUT, 1.0)
    while time.monotonic() < deadline:
        if proc.returncode is not None:
            raise TunnelError(_reason(proc, sink))
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            await asyncio.sleep(0.15)
            continue
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        return
    raise TunnelError(
        f"{config.FALLBACK_HOST} did not answer within {config.FALLBACK_TIMEOUT:g}s"
    )


async def _start() -> None:
    global _proc, _port, _stderr, _drain_task

    if not config.FALLBACK_ENABLED:
        raise TunnelError("the fallback route is switched off")
    if not shutil.which("ssh"):
        raise TunnelError("ssh is not installed")

    port = _free_port()
    sink: list[str] = []
    connect_timeout = max(int(config.FALLBACK_TIMEOUT), 1)
    proc = await asyncio.create_subprocess_exec(
        "ssh", "-N", "-D", f"127.0.0.1:{port}",
        # BatchMode so a missing key fails in a second instead of sitting at a
        # password prompt nobody is watching; ExitOnForwardFailure so a taken
        # port is an error rather than a tunnel that forwards nothing.
        "-o", "BatchMode=yes",
        "-o", "ExitOnForwardFailure=yes",
        "-o", f"ConnectTimeout={connect_timeout}",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        config.FALLBACK_HOST,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _log.info("bringing up the tunnel: ssh -N -D 127.0.0.1:%d %s", port, config.FALLBACK_HOST)
    drain = asyncio.create_task(_drain(proc.stderr, sink))
    started = time.monotonic()
    try:
        await _wait_until_listening(proc, port, sink)
    except BaseException as exc:
        _log.warning("tunnel to %s did not come up: %s", config.FALLBACK_HOST, exc)
        drain.cancel()
        await _stop(proc)
        raise
    _log.info(
        "tunnel to %s up on port %d after %.1fs",
        config.FALLBACK_HOST, port, time.monotonic() - started,
    )
    _proc, _port, _stderr, _drain_task = proc, port, sink, drain


async def _stop(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=5)
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    with contextlib.suppress(Exception):
        await proc.wait()


async def _teardown() -> None:
    """Drop the tunnel. Caller holds _lock."""
    global _proc, _port, _users, _drain_task
    proc, _proc = _proc, None
    task, _drain_task = _drain_task, None
    _port = 0
    _users = 0
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    if proc is not None:
        _log.info("tearing the tunnel down")
        await _stop(proc)


@contextlib.asynccontextmanager
async def tunnel():
    """Hold the shared tunnel open for the duration, yielding the proxy url."""
    global _users
    async with _lock:
        if _proc is None or _proc.returncode is not None:
            await _start()
        _users += 1
        url = f"socks5://127.0.0.1:{_port}"
    try:
        yield url
    finally:
        async with _lock:
            _users -= 1
            if _users <= 0:
                await _teardown()


@contextlib.asynccontextmanager
async def ytx_proxy():
    """Also route ytx's in-process yt-dlp calls through the tunnel.

    Downloads run yt-dlp as a subprocess and can just be handed --proxy, but
    search, resolve and metadata go through the python API in ytx, which builds
    its options fresh from one module level dict on every call. Setting the
    proxy there is enough, and saves threading an argument through every
    signature. It is process wide while the block runs, which is the point: if
    extraction is blocked for one caller it is blocked for all of them.
    """
    global _ytx_users
    async with tunnel() as url:
        async with _ytx_lock:
            _ytx_users += 1
            if _ytx_users == 1:
                ytx._BASE_OPTS["proxy"] = url
        try:
            yield url
        finally:
            async with _ytx_lock:
                _ytx_users -= 1
                if _ytx_users <= 0:
                    ytx._BASE_OPTS.pop("proxy", None)


async def shutdown() -> None:
    """Tear the tunnel down on server exit, whoever still thinks they hold it."""
    async with _lock:
        await _teardown()
