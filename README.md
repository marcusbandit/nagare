# nagare

A local YouTube frontend built on yt-dlp. Search, queue, and **watch a video while
it is still downloading**.

Nothing is uploaded anywhere. The server binds to `127.0.0.1`, the library is a
folder of plain mp4 files, and there is no account, no telemetry, and no database.

## Install

You need three things: **ffmpeg** (does the muxing), **[uv](https://docs.astral.sh/uv/)**
(runs the Python side and fetches its own interpreter, so no system Python setup),
and a **JavaScript runtime** (`deno` or `node`), which yt-dlp needs to solve the
signature challenge YouTube puts in front of its good formats. Without one,
downloads fail with `HTTP Error 403: Forbidden`; nagare warns at startup.

```sh
# 1. ffmpeg
sudo pacman -S ffmpeg        # Arch
sudo apt install ffmpeg      # Debian / Ubuntu
sudo dnf install ffmpeg      # Fedora
brew install ffmpeg          # macOS

# 2. uv
curl -LsSf https://astral.sh/uv/install.sh | sh

# 3. a JS runtime
sudo pacman -S deno          # or: apt/dnf install nodejs, brew install deno

# 4. nagare
git clone https://github.com/marcusbandit/nagare
cd nagare
uv run nagare
```

That last command creates the environment, installs the dependencies, starts the
server and opens your browser. It takes a few seconds the first time and is
instant afterwards. There is no build step and no separate install command.

If something is missing, nagare says which binary and the exact command for your
distro instead of failing later mid-download.

### Optional: the desktop app

Same UI in its own window, with hardware video decode, instead of a browser tab.
Needs [bun](https://bun.sh) or npm for the Electron shell:

```sh
./nagare-app
```

The first run installs Electron (~100 MB) and every run after that starts
straight up. Symlink it onto your PATH if you want it as a command:

```sh
ln -s "$PWD/nagare-app" ~/.local/bin/nagare-app
```

### Optional: install as a command

```sh
uv tool install .        # provides `nagare` on your PATH, no checkout needed
```

## Using it

Search in the box, click a result to queue it. It becomes watchable within a few
seconds while the rest downloads in the background. Finished videos live in
`~/Videos/nagare/media` as ordinary mp4 files you can move, copy, or play in
anything. The library is rebuilt from those files on start: rename one and it is
found again by the id in its name, drop one in and it is adopted, so the files
themselves are the source of truth rather than a database that can disagree with
them.

| Env var              | Default             | What                                  |
| -------------------- | ------------------- | ------------------------------------- |
| `NAGARE_HOME`        | `~/Videos/nagare`   | Where the library lives                |
| `NAGARE_PORT`        | `8737`              | Server port                            |
| `NAGARE_HOST`        | `127.0.0.1`         | Bind address                           |
| `NAGARE_QUALITY`     | `1080`              | `2160`/`1440`/`1080`/`720`/`best`/`audio` |
| `NAGARE_CONCURRENCY` | `2`                 | Simultaneous downloads                 |
| `NAGARE_OPEN`        | `1`                 | Open a browser on start; `0` to skip   |
| `NAGARE_FALLBACK`    | `1`                 | Tunnel out when the network is blocked; `0` to never |
| `NAGARE_FALLBACK_HOST` | `homehub`         | ssh host to tunnel through             |
| `NAGARE_ATTEMPTS`    | `6`                 | Tries per download, split across both routes |

```sh
NAGARE_QUALITY=720 NAGARE_HOME=/mnt/media/yt uv run nagare
```

Requires Python 3.11+, though uv handles that for you.

## Troubleshooting

**`ffmpeg not found`** - install it (see above); `ffmpeg` and `ffprobe` both come
from the same package and both are needed.

**`address already in use`** - something else holds 8737. Use
`NAGARE_PORT=9000 uv run nagare`.

**A download fails** - the error says what went wrong, and the row has a retry
button. A job is only marked done once ffprobe agrees every stream inside the
file is as long as the video was supposed to be, so a download that dies partway
now fails loudly instead of leaving a short file that looks complete.

**Everything 403s, or extraction comes back with no formats** - some exits
(campus wifi, VPN pools, datacentre ranges) are flagged by YouTube. nagare
retries such a failure through a SOCKS tunnel over ssh to `NAGARE_FALLBACK_HOST`,
which needs nothing installed but sshd. The queue row shows `via <host>` when the
bytes came the long way round. `--no-fallback` turns it off.

**A download is slow but working** - the direct route is usually much faster than
the tunnel, so nagare spends the first half of its attempts there and only
switches for good once a route shows the ~10 MiB cutoff that means it is capped.

**Every route 403s, including the tunnel** - then the address is not the
problem and no amount of retrying will help. The signature is distinctive in the
transcript (see Logs): audio-only formats refused at byte zero, while the video
format is served for tens of megabytes and then cut off at the same byte on
every attempt. That is YouTube refusing a player client that cannot present a
PO token, and it looks identical from every exit.

nagare's answer is to not use such a client: it extracts as `web_embedded`,
which needs no PO token and, unlike the other two token-free clients, no
cookies either. Falling back to `default` covers what `web_embedded` cannot see.

If it comes back, check for `n challenge solving failed` in the transcript
first. Solving that challenge needs a JS runtime, and if it fails yt-dlp
silently drops to a client YouTube refuses and the 403 returns wearing a
network problem's clothes. Install `deno` (or node), and see
`NAGARE_PLAYER_CLIENT` / `NAGARE_REMOTE_COMPONENTS` to change clients without
editing code.

**Video plays but has no sound, or vice versa** - the `best` ladder can hand back
codecs your browser will not decode. Use the default `1080`, which prefers
H.264/AAC and never takes a muxed stream while an adaptive pair exists.

**Interrupted jobs do not resume.** A restart discards them and their segments;
queue the video again.

## Logs

The row in the queue tells you a download failed. The logs tell you why.

| Path                            | What                                              |
| ------------------------------- | ------------------------------------------------- |
| `~/Videos/nagare/logs/nagare.log` | The run: one line per event, every job interleaved, rotated at 8 MB. |
| `~/Videos/nagare/logs/jobs/<id>.log` | One video's transcript. |

The transcript is the one to read. It holds the exact argv of every process the
job started, quoted so it can be pasted into a shell and watched fail by hand,
and every line those processes wrote on stderr, verbatim, under a header per
attempt saying which route it went out on. It ends with per stream byte counts
and the ffprobe measurement, so "the video stream was cut off at 30 MB while the
audio finished" is distinguishable from "both stopped early". It is written as
the lines arrive, so `tail -f` works on a job that is still running, and the file
survives a kill.

From the browser that queued it, the same thing is at `/api/jobs/<id>/log` as
plain text.

Notably, yt-dlp is **not** run with `--no-warnings`. It says most of what is
wrong with a download in warnings rather than errors: which client it fell back
to, that a client was skipped for want of a PO token, that a JS challenge went
unsolved so formats may be missing. Those explain nearly every 403, and
suppressing them was how a job came to fail with `HTTP Error 403: Forbidden` and
nothing attached to it. They go to the transcript; only a real `ERROR:` line is
ever quoted at the user.

Nothing here is behind a debug flag, because a flag that has to be set
beforehand is always off when it is needed. `NAGARE_LOG_LEVEL` (default `INFO`),
`NAGARE_LOG_CONSOLE` (default `WARNING`, what the terminal sees),
`NAGARE_JOB_LOG_KEEP` (default 60 transcripts) and `NAGARE_LOG_MAX_BYTES` tune
it; deleting the folder is safe at any time.

## How watching-while-downloading works

The interesting part is the pipeline:

```
yt-dlp (video stream) ─┐
                       ├─> ffmpeg -c copy ─> live HLS (fMP4, EVENT playlist) ─> browser
yt-dlp (audio stream) ─┘
```

- **One yt-dlp per stream.** This is a speed decision, not a style one. When a
  single yt-dlp has to merge video and audio it hands the download to ffmpeg,
  which pulls each URL over one plain connection, and YouTube throttles that
  hard: measured **~175 KB/s**. Asking for one format at a time keeps yt-dlp's
  own chunked downloader, which is not throttled: **~1.3 MB/s** on the same
  video, and both streams run in parallel into one muxer.
- **ffmpeg only copies, never re-encodes.** It muxes the two streams into HLS
  segments plus an `EVENT` playlist, which a browser can start playing straight
  away and can seek freely within whatever has landed so far.
- **On completion the segments are concatenated back into one faststart mp4.**
  An HLS fMP4 init segment followed by its media segments already *is* a valid
  fragmented mp4, so this is a byte concatenation plus one stream copy to move
  the index to the front. A two hour video finishes in seconds, not a re-encode.

In practice a video becomes watchable within a few seconds of queueing, and
downloads run at roughly 15x realtime.

Two details that are easy to get wrong and are handled here:

- **AAC needs `aac_adtstoasc`.** Audio arriving as ADTS cannot enter MP4 as-is;
  the muxer rejects the packets outright. A preflight `--simulate` call reports
  the chosen audio codec so the filter is applied only when it applies.
- **The pipe fds must be closed in the parent.** Otherwise ffmpeg never sees EOF
  and every job hangs at 100%.

## Layout

| Path                | What                                                     |
| ------------------- | -------------------------------------------------------- |
| `nagare/config.py`  | Paths, port, quality ladders. All `NAGARE_*` env vars.    |
| `nagare/doctor.py`  | Startup preflight: required binaries and install hints.   |
| `nagare/log.py`     | The run log, and one transcript per job.                  |
| `nagare/ytx.py`     | yt-dlp python API: search, URL/playlist resolve, posters. |
| `nagare/jobs.py`    | The download pipeline and job state machine.              |
| `nagare/server.py`  | FastAPI: API, SSE progress, byte-range media serving.     |
| `electron/main.js`  | Desktop shell: spawns the server, owns its lifetime.      |
| `web/squircle.js`   | The G2 corner primitive. Every rounded shape routes here. |
| `web/app.js`        | UI, SSE client, hls.js player.                            |

## Design

Greensteel: Monocraft, backgrounds only from void/abyss/dark, two font sizes
(18/27), G2 corners via `clip-path` rather than `border-radius`, and
exponentially smoothed progress bars.

## Notes

- Quality defaults to 1080p on the H.264/AAC ladder because a browser can always
  decode it. `best` lets YouTube hand back AV1/VP9 + Opus, which Chrome plays but
  other players may not.
- `mpv` buttons play the growing HLS playlist directly, so the same
  watch-while-downloading works outside the browser.

## License

MIT, see [LICENSE](LICENSE). nagare drives [yt-dlp](https://github.com/yt-dlp/yt-dlp)
(Unlicense) and [ffmpeg](https://ffmpeg.org) (LGPL/GPL depending on build), neither
of which is bundled here; you install them yourself.
