"""Paths, ports and tunables. Everything configurable via NAGARE_* env vars."""

import os
import shutil
from pathlib import Path

ROOT = Path(os.environ.get("NAGARE_HOME", Path.home() / "Videos" / "nagare")).expanduser()

MEDIA = ROOT / "media"    # finished, browser-playable mp4/m4a
WORK = ROOT / "work"      # per-job live HLS while downloading
META = ROOT / "meta"      # one json per job, the library index
THUMBS = ROOT / "thumbs"  # cached poster images
LOGS = ROOT / "logs"      # the run log, and one transcript per job

WEB = Path(__file__).resolve().parent.parent / "web"

HOST = os.environ.get("NAGARE_HOST", "127.0.0.1")
PORT = int(os.environ.get("NAGARE_PORT", "8737"))
MAX_CONCURRENT = int(os.environ.get("NAGARE_CONCURRENCY", "2"))

# Seconds of media per HLS segment. Smaller means you can start watching sooner
# but costs more files and more playlist churn.
SEGMENT_SECONDS = int(os.environ.get("NAGARE_SEGMENT_SECONDS", "4"))

# A finished file is only believed if every stream inside it is as long as the
# video was supposed to be. The tolerance is a fraction of the duration, with a
# floor so a thirty second clip is not failed over a second of rounding.
DURATION_TOLERANCE = float(os.environ.get("NAGARE_DURATION_TOLERANCE", "0.05"))
DURATION_FLOOR = float(os.environ.get("NAGARE_DURATION_FLOOR", "3"))

# Shared exits (campus wifi, VPN pools, some datacentre ranges) get flagged by
# YouTube: extraction comes back missing every adaptive format, and the media
# urls it does hand over 403 partway through the download. Nothing local fixes
# that, so a failure that looks like it is retried once through a SOCKS tunnel
# over ssh to a machine on a friendlier line. That machine only forwards
# packets: it needs nothing installed but sshd. See fallback.py.
FALLBACK_ENABLED = os.environ.get("NAGARE_FALLBACK", "1").lower() not in (
    "0", "false", "no", "off",
)
FALLBACK_HOST = os.environ.get("NAGARE_FALLBACK_HOST", "homehub")
FALLBACK_TIMEOUT = float(os.environ.get("NAGARE_FALLBACK_TIMEOUT", "20"))

# Those refusals are a coin toss, not a verdict: measured on this network, the
# same request 403s about half the time and succeeds the rest, on either route.
# So a job gets several attempts, spread across the routes, with a short growing
# pause between them. The first half of the budget goes to the direct route,
# which is much faster when it works.
# Six because the refusals are close to independent: measured at roughly one in
# two, four attempts still lose about one job in sixteen, six lose one in sixty.
# A refused attempt costs a couple of seconds (it fails at byte zero), and the
# hopeless cases (private, removed) never get here: they are not retryable.
MAX_ATTEMPTS = int(os.environ.get("NAGARE_ATTEMPTS", "6"))
RETRY_BACKOFF = float(os.environ.get("NAGARE_RETRY_BACKOFF", "2"))
RETRY_BACKOFF_MAX = float(os.environ.get("NAGARE_RETRY_BACKOFF_MAX", "10"))

# A download that dies this far in is not an unlucky request: it is the 10 MiB
# chunk boundary YouTube's own downloader_options set, and it will land in the
# same place next time. That is the one failure worth changing route over for
# good, as opposed to a request refused at byte zero.
CAPPED_AFTER_BYTES = int(os.environ.get("NAGARE_CAPPED_AFTER_BYTES", str(1 << 20)))

# Logging. Always on: the failures worth explaining are the ones that happen
# once, on somebody else's network, while nobody is watching a terminal, so a
# debug flag that has to be turned on beforehand is a flag that is always off
# when it is needed. The cost is bounded by rotation, and the transcripts are
# plain text next to the library where they can be read or deleted by hand.
LOG_LEVEL = os.environ.get("NAGARE_LOG_LEVEL", "INFO").upper()
# What the terminal sees. The file gets everything regardless; this only decides
# how chatty the window nagare was started from is.
LOG_CONSOLE_LEVEL = os.environ.get("NAGARE_LOG_CONSOLE", "WARNING").upper()
LOG_MAX_BYTES = int(os.environ.get("NAGARE_LOG_MAX_BYTES", str(8 << 20)))
LOG_BACKUPS = int(os.environ.get("NAGARE_LOG_BACKUPS", "3"))
# A transcript is per video and most are boring, so they are kept by count and
# each is capped: one pathological job must not fill the disk on its own.
JOB_LOG_KEEP = int(os.environ.get("NAGARE_JOB_LOG_KEEP", "60"))
JOB_LOG_MAX_BYTES = int(os.environ.get("NAGARE_JOB_LOG_MAX_BYTES", str(2 << 20)))

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"
MPV = shutil.which("mpv")

# Above this height YouTube stops publishing h264, so asking for it there would
# quietly hand back a 1080p stream instead of the 4K that was asked for.
AVC1_CEILING = 1080


def _ladder(height: int) -> str:
    """Format selector for one height cap: adaptive pairs first, muxed last.

    The one rule that matters here is `bv`, not `bv*`. The star means "best
    video, including formats that carry audio too", so a progressive format can
    win the video slot; and when it does, yt-dlp drops the now redundant audio
    format from the merge, and the whole `bv*+ba` expression collapses to that
    one progressive stream. On the zoo video that turned a request for 1080p
    into bare format 18.

    Which matters because progressive is the unreliable one. Measured on this
    machine, 8 attempts each: progressive 18 was served 4 times out of 8, while
    adaptive 134 was served 8 out of 8. Same video, same minute, same exit. So
    the ladder never takes a muxed stream while an adaptive pair exists, and
    prefers keeping h264 over keeping AAC when it cannot have both: any adaptive
    pair beats the progressive one, and every combination below (h264 or VP9 or
    AV1, with AAC or Opus) is stream-copyable into the fMP4 the player wants.
    """
    cap = f"[height<={height}]"
    branches = []
    if height <= AVC1_CEILING:
        # h264 plays everywhere, so it is worth one rung of preference, first
        # with AAC and then with whatever adaptive audio the video does have.
        branches += [f"bv{cap}[vcodec^=avc1]+ba[acodec^=mp4a]", f"bv{cap}[vcodec^=avc1]+ba"]
    branches += [
        f"bv{cap}+ba",  # any adaptive pair at all, whatever the codecs
        f"b{cap}",      # progressive, only when nothing adaptive exists
        "b",
    ]
    return "/".join(branches)


# Format selectors. The h264 ladder is the default because a browser can always
# decode it; "best" lets YouTube hand back AV1/VP9 + Opus, which Chrome plays but
# other players may not.
QUALITIES = {
    "2160": {
        "label": "2160p",
        "fmt": _ladder(2160),
        "audio_only": False,
    },
    "1440": {
        "label": "1440p",
        "fmt": _ladder(1440),
        "audio_only": False,
    },
    "1080": {
        "label": "1080p",
        "fmt": _ladder(1080),
        "audio_only": False,
    },
    "720": {
        "label": "720p",
        "fmt": _ladder(720),
        "audio_only": False,
    },
    "best": {
        "label": "best",
        # No avc1 rung: "best" is the one that is allowed to hand back AV1.
        "fmt": "bv+ba/b",
        "audio_only": False,
    },
    "audio": {
        # `ba` is audio-only by definition, so this ladder cannot degrade to a
        # muxed stream until the final `b`. Opus is fine here: _finalise picks a
        # container that can actually hold it.
        "label": "audio",
        "fmt": "ba[acodec^=mp4a]/ba/b",
        "audio_only": True,
    },
}
DEFAULT_QUALITY = os.environ.get("NAGARE_QUALITY", "1080")


def ensure_dirs() -> None:
    for d in (MEDIA, WORK, META, THUMBS, LOGS, LOGS / "jobs"):
        d.mkdir(parents=True, exist_ok=True)
