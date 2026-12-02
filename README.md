# yt_transcripts

Bulk-download YouTube transcripts as one clean Markdown file per video. You run this on your laptop and keep the files (point `-o` at a Synology Drive folder, or anywhere).

Requires Python 3.10+ and [yt-dlp](https://github.com/yt-dlp/yt-dlp). No API key, no paid service.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -U -r requirements.txt
# optional: local Whisper fallback for videos with no English captions
pip install -U -r requirements-whisper.txt
```

yt-dlp is also used as a library; keep it current (`pip install -U yt-dlp`). YouTube breaks extractors often. `faster-whisper` is **not** required; the script imports it only when you pass `--whisper`.

## Wrappers and local config

User-specific paths live in `yt_transcripts.local.toml` **next to the scripts**, so you can run them from any directory. You should not need to edit that file; the first run creates it and asks for the values.

```bash
# from any cwd — the scripts locate yt_transcripts.py beside themselves
./download_transcripts.sh
./download_transcripts.sh 'https://www.youtube.com/playlist?list=LIST_ID'
./rebuild_transcripts.sh
```

`download_transcripts.sh` is the daily driver for a (possibly private) playlist. It uses `--keep-raw` and `--timestamps`, and Brave cookies from the local config (same behavior as the earlier hand-written wrapper).

**First run** (a TTY is required). Press Enter to accept a default, or type a different path. To keep using an existing archive, type that folder at the output prompt instead of accepting the default:

```
No local config found. Creating /path/to/yt-transcripts/yt_transcripts.local.toml
Output directory [/path/to/yt-transcripts/output/]: /home/papa/obesity/Drive/Research/Data/YouTube Transcripts
Python virtualenv [/home/you/.venvs/yt-transcripts]:
Brave profile detected: /home/you/snap/brave/current/.config/BraveSoftware/Brave-Browser
Cookies from browser (Brave profile, or 'none' to skip) [brave:/home/you/snap/brave/current/.config/BraveSoftware/Brave-Browser]:
Playlist URL (paste a YouTube playlist or video URL): https://www.youtube.com/playlist?list=PLUgJkD_QaRxtjSAb6B7Fr7XASXuP7UKYi
Saved settings to /path/to/yt-transcripts/yt_transcripts.local.toml
Saved pending playlist: https://www.youtube.com/playlist?list=PLUgJkD_QaRxtjSAb6B7Fr7XASXuP7UKYi
```

Defaults: output is `CURRENT_SCRIPT_DIRECTORY/output/`; the venv is `$HOME/.venvs/yt-transcripts` (Synology Drive cannot hold the venv’s symlinks); cookies default to a detected Brave profile (Snap, then Flatpak, then native `~/.config/BraveSoftware/Brave-Browser`), or `brave` if none is found. Type `none` to skip cookies.

The playlist URL is stored as `pending-playlist`. If a run is interrupted or some videos still failed transiently, just re-run `./download_transcripts.sh` — it resumes that playlist without asking again. When every listed video is `saved` or `no_captions` in `index.csv` (or already has a `*[id].md` on disk), the pending playlist is cleared. Network/`failed` rows are retried on the next run and do **not** clear pending.

Resume is also faster: the wrapper extracts the playlist’s video IDs once, skips IDs already in `index.csv` (and leftover files by video id), and does **not** apply `--stop-after-known`. That flag is meant for channel catch-up (`sync` / a channel `/videos` tab) and would otherwise stop a mid-playlist resume after a streak of already-saved entries, leaving the rest unprocessed. `sync` and a plain `yt_transcripts.py CHANNEL` run are unchanged.

If stdin is not a TTY and the local file is missing, the script exits with a message to run it once from a terminal. `yt_transcripts.local.toml` is listed in `.gitignore` so it is not shared accidentally.

The existing optional `yt_transcripts.toml` (cwd, then `~/.config/yt_transcripts/`) still supplies shared settings (`[[watch]]`, sleep, etc.). The local file overlays `output` and `cookies-from-browser` on top of that.

`download` is also a Python subcommand (`python3 yt_transcripts.py download [URL]`) if you prefer not to use the bash wrapper.

## Usage


```bash
# videos, a playlist, a channel tab, or a search — any mix
python3 yt_transcripts.py \
  'https://www.youtube.com/watch?v=VIDEO_ID' \
  'https://www.youtube.com/playlist?list=LIST_ID' \
  'https://www.youtube.com/@Handle/videos' \
  'ytsearch10:mn storm culvert design'

# URL file: one URL per line, # comments allowed
python3 yt_transcripts.py -f urls.txt -o /path/to/SynologyDrive/transcripts

# weekly channel sync: save up to 25 new videos, stop after 20 already-saved in a row
python3 yt_transcripts.py 'https://www.youtube.com/@Handle/videos' \
  --limit 25 --stop-after-known 20 --date-after 20240101 --timestamps \
  --workers 2 -o ./transcripts

# check the local environment (python, yt-dlp freshness, ffmpeg, whisper, config, -o)
python3 yt_transcripts.py doctor -o ./transcripts

# combine an existing output dir into one file for AI processing
python3 yt_transcripts.py combine -o ./transcripts --jsonl all.jsonl all.md
python3 yt_transcripts.py combine -o ./transcripts --channel TED --date-after 20240101 ted.md
# chunked for an AI assistant (~150k chars); writes all_001.md, all_002.md, all_manifest.json
python3 yt_transcripts.py combine -o ./transcripts --chunk all.md
python3 yt_transcripts.py combine -o ./transcripts --chunk-chars 80000 all.md
python3 yt_transcripts.py combine -o ./transcripts --body transcript captions.md

# search saved transcripts; &t= timestamps come from [mm:ss] markers or raw/
python3 yt_transcripts.py search -o ./transcripts 'culvert pipe'
python3 yt_transcripts.py search -o ./transcripts --regex '15[- ]inch' --channel morgans
python3 yt_transcripts.py search -o ./transcripts 'culvert pipe' --jsonl hits.jsonl
python3 yt_transcripts.py search -o ./transcripts --since-last-sync 'culvert pipe'

# scheduled sync from a watchlist (config [[watch]] or watchlist.txt)
python3 yt_transcripts.py sync -o /path/to/SynologyDrive/transcripts --quiet
python3 yt_transcripts.py sync --watchlist ./watchlist.txt --limit 25 --api --doctor

# import YouTube subscriptions (Google Takeout CSV or OPML) into the watchlist
python3 yt_transcripts.py watch import ~/Downloads/subscriptions.csv
python3 yt_transcripts.py watch import ./subscriptions.opml
python3 yt_transcripts.py watch list
python3 yt_transcripts.py watch add 'https://www.youtube.com/@Handle/videos' --name Handle
python3 yt_transcripts.py watch remove UCkRfArvrzheW2E7b6SVT7vQ

# Joplin import folder (File → Import → MD - Markdown + Front Matter, Directory)
python3 yt_transcripts.py joplin -o ./transcripts ./joplin-import
python3 yt_transcripts.py joplin -o ./transcripts --notebook 'YouTube dumps' --tag culverts ./joplin-import
python3 yt_transcripts.py joplin -o ./transcripts --body transcript ./joplin-import
# or push directly to a local Joplin (Web Clipper service must be running)
python3 yt_transcripts.py joplin --api -o ./transcripts

# optional local Whisper when a video has no English captions (model default: base)
python3 yt_transcripts.py --whisper --whisper-model tiny \
  'https://www.youtube.com/watch?v=VIDEO_ID' -o ./transcripts
# legacy form still works when the next token is a model name, not a URL
python3 yt_transcripts.py --whisper tiny 'https://www.youtube.com/watch?v=VIDEO_ID' -o ./transcripts
# force Whisper even if captions exist (also pass --force to replace a saved file)
python3 yt_transcripts.py --whisper --whisper-model tiny --whisper-force --force --keep-raw \
  'https://www.youtube.com/watch?v=VIDEO_ID' -o ./transcripts

# keep raw captions so you can rebuild later with no network
python3 yt_transcripts.py --keep-raw --timestamps -f urls.txt -o ./transcripts
python3 yt_transcripts.py rebuild -o ./transcripts --timestamps
# SRT/VTT/TXT sidecars next to each .md (also on rebuild)
python3 yt_transcripts.py --subs srt,vtt -f urls.txt -o ./transcripts
python3 yt_transcripts.py rebuild -o ./transcripts --subs all
```

`--limit N` means **N new transcripts saved**. Already-saved videos are skipped and do not count. For newest-first listings (channel `/videos` tabs, `UU…` uploads, `ytsearchdate`), `--stop-after-known N` (default 20; `0` disables) stops that source after N already-saved ids in a row, so a re-run of a channel catches new uploads at the top and quits once it has caught up. Individual watch URLs in a `-f` list are never early-stopped this way. The default of 20 is **not** applied to relevance searches (`ytsearchN:`) or curator `PL…` playlists — those get a notice and walk the listing; pass `--stop-after-known N` (or set it in the config) to force the streak on those sources.

`--scan-max N` caps how many entries are inspected per playlist/channel (newest first). Default when `--limit` is set: `max(200, --limit + --stop-after-known)`. No cap if `--limit` is omitted, so a first-time full-channel archive still works.

`--date-after YYYYMMDD` still skips older uploads. On newest-first listings it also **stops that source** after `--date-stop-after N` consecutive older videos (default 3) so a pinned old video at the top of a channel doesn’t end the walk, but you don’t keep fetching a long tail of pre-cutoff videos. `0` disables early stop (every entry is still filtered individually). If the listing already has an upload date, the skip happens without a metadata fetch.

If a listing is **not** newest-first, `--date-after` early-stop is disabled for that source with a notice (and implicit `--stop-after-known` is gated the same way). Detection uses the first dated entries plus the source type: `ytsearchN:` (relevance order) and curator `PL…` playlists are treated as not newest-first; channel `/videos` tabs, `UU…` uploads playlists, and `ytsearchdate` are. A leading pinned older video on an otherwise newest-first channel still counts as newest-first.

`--workers N` (default 1, capped at 4) downloads in parallel. A shared rate limiter keeps starts at least `--sleep` + jitter apart, and a 429/5xx cooldown pauses **all** workers. `index.csv` and `failures.log` writes are serialized. Ctrl-C sets a stop flag, wakes waiters, and flushes the index (it is already written after each video).

During a run a progress/ETA line is printed on stderr (`12/40  saved=5  2.4/min  ETA 12m`). On a TTY it overwrites itself; otherwise a new line is emitted every 10 items or 15s. `--quiet` hides it. The final tally line is always printed.

## What it writes

Default output dir is `./transcripts` (`-o` to change):

```
transcripts/
  raw/                      # captions + .info.json (--keep-raw)
    abcdefghijk.vtt
    abcdefghijk.info.json
  processed/
    Channel Name/
      Channel Name - Video Title - 2024-03-15 [abcdefghijk].md
  index.csv
  failures.log              # only if something fails
  sync_log.md               # only after sync
```

Transcripts are saved under `OUT/processed/<Channel>/`, with the same filename as v8.3.0/v8.4.0: `Channel - Title - YYYY-MM-DD [id].md`. The folder name uses the same SMB-safe sanitizing as the channel part of the filename; if the channel is missing the folder is `Unknown Channel`. Per-video sidecars (`.srt` / `.vtt` / `.txt`) sit next to their `.md` in that channel folder.

Raw captions live at `OUT/raw/`, separate from `processed/`, so you can delete and rebuild the Markdown without being next to the raw data. If `raw/` is missing but a leftover `OUT/_raw/` from v8.4 exists, the tool reads and writes that folder and does **not** rename or move it.

Shared files that you should not lose stay at the output root: `index.csv`, `failures.log`, `sync_log.md`, the sync lock, `sync_state.json`, and Joplin bookkeeping (`joplin_pushed.json`). Combined exports are written where you point them (typically also at the output root). The Markdown under `processed/` (and its sidecars) is regenerable from `raw/` with `rebuild`.

The title is truncated to about 60 characters at a word boundary; the 11-character video id is always kept (that is how skip/dedup and `rebuild` find a file). Names are stripped of characters illegal on Windows/SMB (`<>:"/\|?*` and control chars), and the whole filename is capped at 200 bytes so it stays safely under the 255-byte Synology/SMB limit. There is no config/CLI filename template; this is the only default.

`rebuild` writes `processed/<Channel>/…` from `raw/{id}.info.json` or a leftover `_raw/{id}.info.json`. To switch over: if you already renamed the captions folder to `_raw`, rename it back to `raw`; delete the old flat `.md` files and the v8.4 `OUT/<Channel>/` folders (and any sidecars) yourself; then run the updated `rebuild_transcripts.sh` (it checks for `OUT/raw` and accepts leftover `_raw`). A normal download run will **not** re-fetch a video that already has a `*[id].md` under `processed/`, in a leftover v8.4 channel folder, or flat at the output root. The tool does not move leftover files into `processed/`.

Each `.md` file has YAML front matter (title, channel, upload date, duration, URL, video id, `captions: manual|auto`, language, plus `view_count` and `tags` when yt-dlp provides them). The description is a `## Description` section under the header, not in front matter. If the video has chapters, a `## Chapters` list (`- [mm:ss] Title`) is included and the transcript itself gets `##` headings at those timestamps, under a `## Transcript` wrapper.

Auto captions are de-duplicated (YouTube rolling windows) and **filler-only paragraphs are dropped**: `[Music]`, `[Applause]`, lone `so` / `um` / `uh`. Leading/trailing `[Music]` tags are stripped from otherwise real paragraphs. Manual captions keep notes like `(Laughter)` and `(Applause)`.

`--timestamps` / `--no-timestamps` prefixes each paragraph with `[mm:ss]` (or `[h:mm:ss]` past one hour). `--keep-raw` / `--no-keep-raw` also writes `raw/{id}.{ext}` and `raw/{id}.info.json` (title, channel, date, description, tags, chapters, view count, caption kind) — or the same files under a leftover `_raw/` if `raw/` does not exist. Whisper runs write `{raw|_raw}/{id}.whisper.json` (segment list) plus a slim sidecar. `rebuild` regenerates the clean `.md` into `processed/<Channel>/` from those files with the current cleaner and chapter logic — no network. Dirs without `raw/` or `_raw/` are unchanged; `rebuild` is a no-op there until you re-download with `--keep-raw`.

`--subs srt`, `--subs vtt`, `--subs txt` (comma-separated or repeatable; `all` for all three) writes caption sidecars next to each `.md` in the channel folder, with the same basename. They are built from cleaned cues (or Whisper segments), not YouTube’s overlapping auto-caption windows. `rebuild --subs` does the same from `raw/` or leftover `_raw/`.

Re-running the same channel only fetches videos that don’t already have a `*[id].md` under `processed/`, in a leftover channel folder, or at the output root. 
Videos previously recorded in `index.csv` as `no_captions` are also skipped unless you pass `--retry-missing`. `--force` redoes everything.

`index.csv` columns are unchanged from v1: `id,title,channel,date,url,file,status,captions,error`. v6 reads v1–v5 indexes and output dirs as-is. Status is `saved`, `no_captions`, `failed`, or `filtered` (`--date-after`).

A run prints a progress/ETA line (unless `--quiet`) and a final tally: `saved=… skipped=… no_captions=… failed=… filtered=…` (plus `whispered=…` when Whisper produced any files).

## Combined export

```bash
python3 yt_transcripts.py combine -o ./transcripts --jsonl all.jsonl all.md
python3 yt_transcripts.py combine -o ./transcripts --chunk all.md
```

Reads saved `*[id].md` files (v1 or later), optional `--channel` (case-insensitive substring), `--date-after` / `--date-before` (`YYYYMMDD` or `YYYY-MM-DD`). Writes one Markdown file with a table of contents plus each video, and optional JSONL (one object per video: id, title, channel, date, url, tags, description, chapters, transcript, …). Same thing via `python3 yt_transcripts.py --combine all.md -o ./transcripts` with no URLs, or pass `--combine` on a download run to export afterwards.

`--chunk` (or `--chunk-chars N`, default 150000) splits the export for handing to an AI assistant: `all_001.md`, `all_002.md`, … plus `all_manifest.json` listing which videos (and which part, if a video was split) sit in each file. Videos are packed whole; a video is only split if it alone exceeds the limit, and then at paragraph boundaries with a `(continued, part 2/3)` header. `--chunk-words N` is the same in word counts (do not combine with `--chunk-chars`). Without `--chunk`, a single dest file is still written (v5 behavior).

`--body transcript` writes captions only (title, metadata, transcript — no Description or Chapters sections). The default `--body full` keeps the current layout. Works with `--chunk` too.

## Search

```bash
python3 yt_transcripts.py search -o ./transcripts 'culvert pipe'
python3 yt_transcripts.py search -o ./transcripts --regex '15[- ]inch' --channel morgans --date-after 20220101
python3 yt_transcripts.py search -o ./transcripts 'culvert pipe' --jsonl hits.jsonl
```

Case-insensitive phrase match by default (`--case-sensitive`, `--regex`). `--context N` characters on each side (default 80); the match is marked `>>like this<<`. `--channel` / `--date-after` / `--date-before` / `--max N` filter or cap results.

Each hit prints the video title, a YouTube URL, and a context snippet. When a timestamp can be recovered, the URL includes `&t=13s` and the line is prefixed `[0:13]`. Recovery uses a leading `[mm:ss]` on the paragraph (so `--timestamps` or a rebuild with `--timestamps` helps) or, if that is missing, a match in `raw/` (or leftover `_raw/`) cues. Overlapping context windows **in the same paragraph** are merged into one hit (each match stays `>>marked<<`). `--jsonl FILE` also writes one JSON object per hit (`id`, `title`, `channel`, `url`, `seconds`, `snippet`, `file`); human output is still printed.

`--since-last-sync` limits the search to videos saved in the most recent `sync` run (ids recorded in `{output}/sync_state.json`). A query is optional with this flag: omit it to list those videos. After `sync`, any `[[saved-search]]` entries in the config are also run against only the newly saved transcripts; hits are appended to `sync_log.md` and included in the ntfy message when notifications are on.

## Joplin export

```bash
python3 yt_transcripts.py joplin -o ./transcripts ./joplin-import
python3 yt_transcripts.py joplin -o ./transcripts --channel TED --date-after 20240101 ./joplin-import
python3 yt_transcripts.py joplin -o ./transcripts --notebook 'YouTube dumps' --tag culverts --tag-channel ./joplin-import
```

Writes a folder you can import in Joplin with **File → Import → MD - Markdown + Front Matter (Directory)**. Each subfolder becomes a notebook (default: one notebook per channel; `--notebook NAME` puts everything in a single notebook).

Front matter uses Joplin’s documented keys, not this tool’s own header: `title`, `created` (`YYYY-MM-DD 00:00:00Z` from the upload date), `source` (the YouTube URL — Joplin maps this to the note’s `source_url`; do **not** use a `source_url` key in the YAML), `author` (channel), and `tags` (a YAML list). Extra keys would be ignored. A blank line follows the closing `---`.

Default tags are `youtube` plus any video tags from the transcript, and `youtube-whisper` when the source was Whisper. `--tag` (repeatable) adds more; `--tag-channel` adds a sanitized channel tag; `--no-default-tags` drops the built-in `youtube` / `youtube-whisper` tags. `--channel` / `--date-after` / `--date-before` filter like `combine`. `--body transcript` writes a captions-only note (title + transcript, no Description/Chapters); the default `--body full` keeps the current layout.

### Joplin Data API (`--api`)

```bash
# token from the desktop app: Tools → Options → Web Clipper
export JOPLIN_TOKEN=your-token
python3 yt_transcripts.py joplin --api -o ./transcripts
python3 yt_transcripts.py joplin --api --body transcript --tag culverts -o ./transcripts
# folder export and API push in one go
python3 yt_transcripts.py joplin --api -o ./transcripts ./joplin-import
```

Talks to Joplin’s local Data API (the Web Clipper service, default `http://127.0.0.1:41184`). Enable it in Joplin under **Tools → Options → Web Clipper**. Auth is `?token=` — pass `--token`, env `JOPLIN_TOKEN`, or config `joplin-token`. Override the URL with `--api-url` or env `JOPLIN_URL`.

The client creates a notebook per channel (or `--notebook NAME`) if it does not already exist, then `POST /notes` with `source_url` (the YouTube URL), `author` (channel), and optional `user_created_time` from the upload date. Tags are created and attached via `POST /tags` and `POST /tags/:id/notes`. Already-pushed notes are recognized via a local `{output}/joplin_pushed.json` (which now stores a content hash) and `GET /search?query=sourceurl:…`. If a transcript was re-fetched or rebuilt and the hash changed, the existing note is updated in place with `PUT /notes/:id` (official API: only supplied properties change). `--no-update` restores the v7 skip-always behavior. API note bodies have no YAML front matter (the API fields carry source/author). `dest` is optional when `--api` is set. `--dry-run` reports what would be created or updated without writing notes.

## Whisper fallback

`--whisper [MODEL]` transcribes audio locally with [faster-whisper](https://github.com/SYSTRAN/faster-whisper) when a video has **no usable English captions**. Default model is `base`; prefer `--whisper tiny` to try it, or `--whisper=small`. The flag is fully optional — without `faster-whisper` installed, downloads work as before, and passing `--whisper` exits with an install hint (`pip install -r requirements-whisper.txt`).

Behavior:

- Default (`--whisper`, or `--whisper-only-missing`): only run when there is no English track, or the track cleaned to an empty body.
- `--whisper-force`: transcribe even when captions exist (captions are kept if Whisper fails). To replace an already-saved `.md`, also pass `--force`.
- Audio is downloaded only (`bestaudio/best`) into a temp dir and deleted afterwards. CPU + int8. Language is forced to English.
- Front matter `captions: whisper`. With `--keep-raw`, `raw/{id}.whisper.json` stores the segment list; `rebuild` can regenerate the Markdown from that file with no network and without faster-whisper.

Requires `ffmpeg` on PATH (yt-dlp uses it to extract audio). First run downloads the chosen CTranslate2 model into the faster-whisper cache. `requirements-whisper.txt` also pins `av>=11,<19` because faster-whisper 1.2.x still passes `metadata_errors=` to `av.open()`, which PyAV 19 removed.

`--whisper` is a boolean (`--no-whisper` overrides a config default). Set the model with `--whisper-model tiny` (default `base`). The legacy form `--whisper tiny URL` still works when the next token looks like a model name. `--whisper URL` enables Whisper and keeps the URL — it is not treated as a model.

## Config

User-specific paths are stored in `yt_transcripts.local.toml` next to the scripts (created on first run; see [Wrappers and local config](#wrappers-and-local-config)). You should not need to edit it.

Optional shared `yt_transcripts.toml`, searched in this order: `./yt_transcripts.toml`, then `~/.config/yt_transcripts/yt_transcripts.toml`. First shared file found is loaded, then the local file overlays `output` and `cookies-from-browser`. `--config FILE` forces the shared path. CLI flags always override both files.

```toml
output = "/path/to/SynologyDrive/transcripts"
sleep = 4.0
jitter = 2.0
cookies-from-browser = "firefox"
limit = 25
stop-after-known = 20
timestamps = true
keep-raw = true
workers = 2
whisper = true
whisper-model = "tiny"
quiet = false
subs = "srt,vtt"
joplin-token = "your-token"
# joplin-url = "http://127.0.0.1:41184"

# optional ntfy notifications (off unless ntfy-topic is set; ntfy = false disables)
# ntfy-topic = "yt-transcripts-ben"
# ntfy-server = "https://ntfy.sh"          # or your self-hosted URL
# ntfy-token = "tk_…"                      # or env NTFY_TOKEN

# watchlist for `sync` (per-source options override the globals above)
[[watch]]
url = "https://www.youtube.com/@Handle/videos"
name = "Handle"
limit = 25
date-after = "2024-01-01"
notebook = "Culverts"
tag = "earthwork"
# whisper = false

[[watch]]
url = "https://www.youtube.com/@TED/videos"
name = "TED"
notebook = "TED talks"

# run against newly saved videos at the end of `sync` (also used by search --since-last-sync for last-run ids)
[[saved-search]]
name = "culverts"
query = "culvert pipe"

[[saved-search]]
name = "15-inch"
query = "15[- ]inch"
regex = true
# channel = "morgans"
```

Or a plain `watchlist.txt` (one URL per line, `#` comments) in the current directory or the output dir. `--watchlist FILE` overrides config `[[watch]]`.

Keys accept hyphens or underscores. Python 3.11+ is required to *read* a config file (`tomllib` is stdlib). On 3.10, if a config file is present the tool exits with a short message; run without one, or upgrade. 3.10 still runs the rest of the tool with CLI flags alone.

## Scheduled sync

`sync` walks every watch source newest-first with `--stop-after-known` (default 20), writes new transcripts into `-o`, and appends a run summary (new videos per source) to `{output}/sync_log.md`. Per-source `limit` / `date-after` / `notebook` / `tag` / `whisper` on a `[[watch]]` table override the globals. Exit `1` if any source had failures, `2` if there are no watch sources, `130` on Ctrl-C. Overlapping runs are blocked with an exclusive lock on `{output}/.yt_transcripts_sync.lock` (override with `--lock-file`); a lock already held is a quiet exit `0` so cron/systemd do not flap. Pass `--api` to push newly saved transcripts to Joplin after the run (notebook/tag from the watch entry are honored). `--doctor` checks yt-dlp first: a stale build is a warning (and an ntfy message if configured); a missing install aborts the run.

### Notifications (ntfy)

Optional and off by default. Set `ntfy-topic` in the config (or `--ntfy-topic` / env `NTFY_TOPIC`) to POST a plain-text message with `urllib` when a sync saves new videos or a source fails (and when `--doctor` finds a stale yt-dlp). The body lists new titles (truncated to stay under ntfy’s 4 KB limit) and any saved-search hits. Default server is `https://ntfy.sh`; set `ntfy-server` / `NTFY_SERVER` for a self-hosted instance. Auth is `Authorization: Bearer` from `ntfy-token` / `NTFY_TOKEN`. On Android, the official [ntfy app](https://ntfy.sh/) is open source and has no subscription requirement for the public server or a self-hosted one. `--no-ntfy` disables notifications even if a topic is configured. A failed ntfy POST is a notice, not a sync failure.

Example systemd user timer (Ubuntu, Ben’s laptop). Create the unit and timer, then enable the timer. Adjust paths to the venv and the Synology Drive folder.

`~/.config/systemd/user/yt-transcripts-sync.service`:

```ini
[Unit]
Description=YouTube transcript sync

[Service]
Type=oneshot
WorkingDirectory=%h/yt-transcripts
# The script’s lock file already prevents overlapping runs.
ExecStart=%h/yt-transcripts/.venv/bin/python3 %h/yt-transcripts/yt_transcripts.py sync -o %h/SynologyDrive/transcripts --quiet --doctor
```

`~/.config/systemd/user/yt-transcripts-sync.timer`:

```ini
[Unit]
Description=Weekly YouTube transcript sync

[Timer]
OnCalendar=Sun *-*-* 07:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now yt-transcripts-sync.timer
# journalctl --user -u yt-transcripts-sync.service
```

Equivalent cron line (America/Chicago). Do **not** wrap this in `flock` on the same `.yt_transcripts_sync.lock` path — the script already holds that file, and an outer `flock` would make every run exit as “already running.”

```cron
# crontab -e
0 7 * * 0  /home/ben/yt-transcripts/.venv/bin/python3 /home/ben/yt-transcripts/yt_transcripts.py sync -o /home/ben/SynologyDrive/transcripts --quiet --doctor >> /home/ben/yt-transcripts/sync.cron.log 2>&1
```

## Watchlist import

`watch import FILE` reads Google Takeout `subscriptions.csv` (official columns, in this order: **Channel ID**, **Channel URL**, **Channel Title** — header labels may be localized, the order is stable) or an OPML file (`xmlUrl` like `https://www.youtube.com/feeds/videos.xml?channel_id=UC…`, as used by NewPipe and RSS readers). A Takeout zip or a folder that contains `subscriptions.csv` is also accepted. Entries are merged into the watchlist and **deduped by channel id**. Existing per-source options (limit, notebook, tags) are kept; a missing name is filled in from the import.

The writable store is `--dest` / `--watchlist`, else the config file if it already has `[[watch]]`, else `./watchlist.toml` (or an existing `watchlist.txt`). `watch list`, `watch add URL`, and `watch remove QUERY` (channel id, URL, or name) edit the same file.

```bash
# Google Takeout: YouTube and YouTube Music → subscriptions → subscriptions.csv
python3 yt_transcripts.py watch import ~/Downloads/takeout/subscriptions/subscriptions.csv
python3 yt_transcripts.py watch import ./subscriptions.opml --dest ./watchlist.toml
python3 yt_transcripts.py watch list
python3 yt_transcripts.py watch add 'https://www.youtube.com/channel/UC…/videos' --name 'Handle' --tag earthwork
python3 yt_transcripts.py watch remove 'Handle'
```

## Rate limits and cookies

Only one English track is requested per video: manual `en` / `en-US` / `en-GB` / `en-orig` first, then auto `en` / `en-orig`. Translated `en-es`-style tracks are ignored — asking for `en.*` is what triggers 429s after a handful of files.

Default pacing is 4s + up to 2s jitter between videos (`--sleep`, `--jitter`; `--sleep 0` disables). HTTP 429/5xx retries with exponential backoff (`--retries 5`, `--retry-base 30` → 30s, 60s, 120s…). Honor `Retry-After` when present.

If YouTube still 429s or hides captions, pass a logged-in session:

```bash
python3 yt_transcripts.py --cookies-from-browser firefox -f urls.txt -o ./transcripts
python3 yt_transcripts.py --cookies-from-browser 'chromium:Default' -f urls.txt
python3 yt_transcripts.py --cookies cookies.txt -f urls.txt
```

`--cookies-from-browser` uses yt-dlp’s exact `BROWSER[+KEYRING][:PROFILE][::CONTAINER]` form.

## Options

| Flag | Default | Purpose |
|---|---|---|
| `-f FILE` | | URL list |
| `-o DIR` | `./transcripts` | Output directory (download or combine) |
| `--limit N` | | Stop after N **new** transcripts saved |
| `--stop-after-known N` | `20` (newest-first only) | Stop a listing source after N already-saved in a row (`0` off). Default is not applied to `ytsearch` / curator playlists unless set |
| `--scan-max N` | see above | Max entries inspected per playlist/channel |
| `--date-after YYYYMMDD` | | Skip older uploads; early-stop listings (see `--date-stop-after`) |
| `--date-stop-after N` | `3` | Consecutive too-old videos before a listing is stopped (`0` off) |
| `--timestamps` / `--no-timestamps` | off | `[mm:ss]` per paragraph |
| `--keep-raw` / `--no-keep-raw` | off | Write `raw/{id}.{ext}` + `.info.json` (or leftover `_raw/`) |
| `--combine FILE` / `--jsonl FILE` | | Combined Markdown / JSONL export |
| `--config FILE` | auto | TOML config path |
| `--sleep SEC` / `--jitter SEC` | `4` / `2` | Pause between videos |
| `--retries` / `--retry-base` | `5` / `30` | 429 backoff |
| `--cookies-from-browser` | | yt-dlp passthrough |
| `--cookies FILE` | | Netscape cookies.txt |
| `--whisper` / `--no-whisper` | off | Local faster-whisper fallback when captions are missing |
| `--whisper-model MODEL` | `base` | Model name or path (implies `--whisper`). Legacy: `--whisper tiny` |
| `--whisper-only-missing` | default with `--whisper` | Only transcribe videos with no usable English captions |
| `--whisper-force` | | Transcribe even when English captions exist |
| `--workers N` | `1` (cap 4) | Parallel downloads with a shared rate limiter and 429 cooldown |
| `--subs FMT` | off | Write `srt`/`vtt`/`txt` sidecars next to each `.md` (`all` for all three) |
| `--quiet` | off | Hide the progress/ETA line and routine per-video status; print a final summary |
| `--force` | | Redownload existing files |
| `--retry-missing` | | Retry `no_captions` rows |
| `--dry-run` | | Resolve and list, don’t write transcripts |

Subcommands: `sync` (`--watchlist`, `--lock-file`, `--limit`, `--date-after`, `--stop-after-known`, `--quiet`, `--api`, `--no-update`, `--doctor`, `--ntfy-topic` / `--ntfy-server` / `--ntfy-token` / `--no-ntfy`, plus the usual download flags), `watch` (`import FILE`, `list`, `add URL`, `remove QUERY`), `combine` (`--channel`, `--date-after`, `--date-before`, `--jsonl`, `--chunk` / `--chunk-chars N` / `--chunk-words N`, `--body transcript|full`), `search` (query, `--regex`, `--case-sensitive`, `--context`, `--channel`, `--date-after`, `--date-before`, `--max`, `--jsonl`, `--since-last-sync`), `rebuild` (`--timestamps`, `--subs`, `--dry-run`, optional video ids), `joplin [DEST]` (`--channel`, `--date-after`, `--date-before`, `--notebook`, `--tag`, `--tag-channel`, `--no-default-tags`, `--body transcript|full`, `--api`, `--api-url`, `--token`, `--dry-run`, `--no-update`), `doctor` (`-o`, `--config`).

Exit status: `0` on success (and when `sync` finds another run already holds the lock), `1` if every attempt failed (or combine found nothing, or `sync` had source/API failures), `2` on bad invocation, `130` on Ctrl-C (index is flushed after each video, so a kill is safe to resume).

## Tests

```bash
python3 -m unittest test_vtt.py
```

No network. Covers VTT cleaning, filler drop, chapters, metadata, channel-sync and date-after / stop-after-known gating, combine/search/JSONL, chunked combine + manifest, `combine --body transcript`, subtitle sidecars, search window merging, Joplin folder export (official MD+FM keys, `--body transcript`), Joplin Data API client against a mocked HTTP server (folders/notes/tags/search, skip via `source_url` and `joplin_pushed.json`, `PUT /notes/:id` update-in-place and `--no-update`), watchlist/`[[watch]]` parsing, Takeout CSV + OPML import with channel-id dedupe, `watch add/list/remove`, `sync` log + lock + exit codes, ntfy POST against a mock server, `[[saved-search]]` on newly saved videos, `search --since-last-sync`, `sync --doctor` preflight, quiet-run summaries, Whisper segment→transcript and rebuild from `.whisper.json` without faster-whisper, the `--whisper URL` footgun, workers/whisper config, the shared rate limiter, progress/ETA formatting, `doctor`, and English-track selection.

## Changelog

### 8.6.0

- `download_transcripts.sh` and `rebuild_transcripts.sh` locate `yt_transcripts.py` beside themselves (`BASH_SOURCE`) and work from any cwd. No hardcoded user paths.
- User-specific settings live in `yt_transcripts.local.toml` next to the scripts. First run creates the file and prompts for output (default `SCRIPT_DIR/output/`), venv (default `$HOME/.venvs/yt-transcripts`), and Brave cookies (auto-detected Snap / Flatpak / native profile). A non-TTY first run fails with a clear message.
- The current playlist is stored as `pending-playlist`. A CLI URL is saved; otherwise a pending URL is resumed; otherwise the script asks you to paste one. On success (every listed id is `saved` or `no_captions` in `index.csv`, or already has a `*[id].md`), pending is cleared. Interruptions and transient failures keep it so a re-run resumes.
- Playlist resume skips known IDs from `index.csv` (plus an existing-file fallback) and disables `--stop-after-known`, so a mid-playlist restart is fast and will not stop early after a streak of already-saved videos. `sync` / channel catch-up still use `--stop-after-known`.
- `download` subcommand: `--keep-raw --timestamps`, cookies from the local config. Layout (`raw/` + `processed/<Channel>/`) is unchanged.

### 8.5.0

- Transcripts move under `OUT/processed/<Channel>/` so they are no longer siblings of the raw captions. The filename is unchanged. Sidecars stay next to the `.md`.
- Raw captions go in `OUT/raw/`. The `_raw` name is no longer the default. If `raw/` is missing but a leftover `OUT/_raw/` exists, that folder is used for reads and writes; it is never renamed or moved automatically.
- Files you should not lose stay at the output root: `index.csv`, `failures.log`, `sync_log.md`, the sync lock, `sync_state.json`, and Joplin bookkeeping. Combined exports are written where you point them. Markdown under `processed/` is regenerable with `rebuild`.
- Skip/dedup, `rebuild`, `combine`, `search`, Joplin export, and `doctor` find `*[id].md` files under `processed/`, leftover v8.4 `OUT/<Channel>/` folders, and the output root, so a normal download will not re-fetch them. No migration or moving of existing files. Same-folder retitle cleanup still only deletes a previous `* [id].md` in the destination folder.
- `index.csv` `file` column stores a path relative to OUT (`processed/Channel/file.md`) and lookups still accept older `Channel/file.md` or bare filename entries. `rebuild_transcripts.sh` checks for `OUT/raw` and accepts leftover `_raw`.

### 8.4.0

- Transcripts are saved in a per-channel folder: `OUT/<Channel>/<Channel> - <Title> - YYYY-MM-DD [id].md`. The filename is unchanged from v8.3.0. Sidecars stay next to the `.md`. Shared files (`index.csv`, `failures.log`, `sync_log.md`, combined exports) stay at the output root.
- Raw captions go in `OUT/_raw/` (sorts first). If `_raw` is missing but a leftover `OUT/raw/` exists, that folder is used for reads and writes; it is never renamed or moved automatically.
- `existing_output`, `rebuild`, `combine`, `search`, Joplin export, and `doctor` find `*[id].md` files recursively in channel folders and still see leftover flat files at the output root, so a normal download will not re-fetch them. The tool does not move or rename existing transcripts; delete the old flat `.md` files yourself and rebuild. Same-folder retitle cleanup still removes a previous `* [id].md` in the destination folder only — it will not delete a leftover file in a different folder.
- `rebuild_transcripts.sh` accepts either `_raw` or `raw`. `index.csv` schema is unchanged (the `file` column now stores the channel-relative path); v1–v8.3 output dirs keep working.

### 8.3.0

- Default transcript filename is now `Channel - Title - YYYY-MM-DD [id].md` (channel first, title capped at ~60 characters on a word boundary, then the date and video id). Names stay SMB/Synology-safe and under 200 bytes. The video id is always kept so skip/dedup and `rebuild` still find files by id, including ones saved under the previous `YYYY-MM-DD - Channel - Title [id].md` layout.
- `rebuild` emits the new names from `raw/` (channel comes from the info sidecar; if that is empty it falls back to the existing `.md` front matter, otherwise `Unknown Channel`, and logs a notice). Delete old `.md` files yourself, then rebuild; `rebuild_transcripts.sh` is unchanged. A download run skips videos already saved under the old name (same video id) unless you pass `--force`.
- `index.csv` schema is unchanged; v1–v8.2 output dirs keep working.

### 8.0.0

- Optional **ntfy** notifications (`ntfy-topic` / `ntfy-server` / `ntfy-token` in config, or env `NTFY_TOPIC` / `NTFY_SERVER` / `NTFY_TOKEN`). Off by default. `urllib` POST to ntfy.sh or a self-hosted server when a sync saves new videos or a source fails; the message lists new titles (truncated) and saved-search hits. `--no-ntfy` disables. A failed POST is a notice, not a sync failure.
- `watch import FILE` reads Google Takeout `subscriptions.csv` (Channel ID, Channel URL, Channel Title) or OPML, and merges into the watchlist with dedupe by channel id. Also `watch list`, `watch add`, and `watch remove`. Accepts a Takeout zip or folder.
- Config `[[saved-search]]` (name, query, regex, optional channel). After `sync`, those searches run against only newly saved videos; hits go into `sync_log.md` and the ntfy body. `search --since-last-sync` uses `{output}/sync_state.json`.
- Joplin `--api` updates in place: `joplin_pushed.json` stores a content hash, and a re-fetched or rebuilt transcript issues `PUT /notes/:id` instead of skipping. `--no-update` keeps the v7 skip-always behavior.
- `sync --doctor` preflights yt-dlp: stale → warn (and ntfy if configured) and continue; missing → abort.
- `index.csv` schema is unchanged; v1–v7 output dirs keep working.

### 7.0.0

- `sync` subcommand: reads a watchlist from config `[[watch]]` tables, `--watchlist FILE`, or `watchlist.txt`. Per-source `limit` / `date-after` / `notebook` / `tag` / `whisper`. Each source is synced newest-first with `--stop-after-known`. Appends a run summary (new videos per source) to `{output}/sync_log.md`. Exit `1` if any source failed. An exclusive lock (`{output}/.yt_transcripts_sync.lock`) makes overlapping cron/systemd runs exit `0`. README includes a systemd user timer and a cron line for Ubuntu.
- `joplin --api` pushes notes to Joplin’s local Data API (Web Clipper service, default `http://127.0.0.1:41184`; token from `--token` / `JOPLIN_TOKEN` / config `joplin-token`). Creates notebooks per channel, sets `source_url` / `author` / tags, and skips notes already pushed (`sourceurl:` search + `{output}/joplin_pushed.json`). Folder export is unchanged; `dest` is optional with `--api`.
- `combine --body transcript` writes captions only (no Description/Chapters). `--quiet` hides routine per-video status and always prints an end-of-run summary (counts + new titles).
- `index.csv` schema is unchanged; v1–v6 output dirs keep working.

### 6.0.0

- Progress/ETA line during downloads (`n/N`, saved, rate, ETA when it can be estimated). TTY overwrites the line; otherwise periodic stderr lines. `--quiet` hides it. No extra dependencies.
- `--subs srt|vtt|txt|all` writes caption sidecars next to each `.md` (cleaned cues or Whisper segments). Also on `rebuild --subs`.
- Implicit `--stop-after-known` (the default 20) is gated like date early-stop: disabled with a notice on relevance searches and curator playlists. Passing `--stop-after-known N` or setting it in the config still applies.
- `combine --chunk` / `--chunk-chars N` (default 150000) / `--chunk-words N` splits the export into `all_001.md`, `all_002.md`, … plus `all_manifest.json`. Videos are kept whole unless one exceeds the limit, then split at paragraph boundaries with a continuation header.
- `joplin --body transcript` writes a captions-only note body; `--body full` is the default.
- `index.csv` schema is unchanged; v1–v5 output dirs keep working.

### 5.0.0

- `--workers N` (default 1, capped at 4): parallel downloads with a shared rate limiter that honors `--sleep`/`--jitter`, and a shared 429 cooldown that pauses every worker. `index.csv` / failure-log writes are serialized. Ctrl-C is safe (stop flag + index already flushed per video).
- Search merges overlapping context windows in the same paragraph into one hit.
- `--date-after` early-stop is disabled (with a notice) when a listing is not newest-first: detected from the first dated entries, plus source type (`ytsearch` relevance, curator `PL…` playlists vs channel `/videos`, `UU…`, `ytsearchdate`). A pinned older video at the top of a newest-first channel is still treated as newest-first.
- Config keys: `workers`, `whisper`, `whisper-model`. `--whisper` is a boolean; `--whisper-model` sets the model. Legacy `--whisper tiny` still works; `--whisper URL` no longer swallows the URL. `--no-whisper` overrides a config default.
- `doctor` subcommand checks Python, yt-dlp freshness (warns if older than 60 days or below the required floor; suggests `pip install -U yt-dlp`), ffmpeg, faster-whisper, config path, and output-dir writability.
- `index.csv` schema is unchanged; v1–v4 output dirs keep working.

### 4.0.0

- `joplin` subcommand writes a Joplin-importable folder (File → Import → MD - Markdown + Front Matter, Directory). One subfolder per notebook (default: per channel, or `--notebook`). Front matter uses Joplin’s official keys: `title`, `created`, `source` (maps to the note `source_url`), `author`, `tags`. Filters match `combine`.
- Optional `--whisper [MODEL]` (default `base`) uses faster-whisper (CPU, int8) when a video has no English captions. Audio-only download, temp files deleted after. `captions: whisper`. `--whisper-only-missing` is the default; `--whisper-force` transcribes even when captions exist. `--keep-raw` stores `raw/{id}.whisper.json`; `rebuild` works from that sidecar without faster-whisper. Install via `requirements-whisper.txt`; the script still runs if it is not installed.
- `search --jsonl FILE` writes one JSON object per hit (human output still printed).
- `index.csv` schema is unchanged; v1–v3 output dirs keep working.

### 3.0.0

- `search` subcommand: phrase or regex across a saved dir, with context, title, and a YouTube `&t=` URL when a timestamp is recoverable from `[mm:ss]` markers or `raw/` cues. `--channel` / `--date-after` / `--date-before`.
- `--keep-raw` stores `raw/{id}.{ext}` plus a slim `.info.json`. `rebuild` regenerates clean `.md` from those files (current cleaner and chapters, no network).
- Optional `yt_transcripts.toml` (`./` then `~/.config/yt_transcripts/`) for output dir, sleep, jitter, cookies-from-browser, limit, stop-after-known, timestamps, keep-raw. CLI overrides. `tomllib` (3.11+); 3.10 gets a clear message if a config file is present.
- `--date-after` early-stops newest-first listings after `--date-stop-after` (default 3) consecutive older entries, so pinned/out-of-order videos don’t cut the walk short.
- `index.csv` schema is unchanged; v1 and v2 output dirs keep working.

### 2.0.0

- `--limit N` is “N new transcripts saved,” not “first N entries.”
- `--stop-after-known` (default 20) ends a channel/playlist/search walk after a streak of already-saved ids. `--scan-max` caps how far a listing is inspected.
- Front matter gains `view_count` and `tags` when available. Description and a chapters TOC are sections under the header. Chapter markers become `##` headings in the transcript.
- `combine` subcommand (also `--combine FILE` / `--jsonl FILE`) builds one Markdown + optional JSONL from a saved dir, filterable by channel and date. Reads v1 files.
- Auto-caption filler-only paragraphs (`[Music]`, `[Applause]`, lone `so`/`um`) are dropped.
- `index.csv` schema is unchanged; v1 output dirs keep working.

### 1.0.0

- Initial release: bulk download, clean Markdown, resume/index, English-track selection, 429 backoff, cookies.

## Version

8.6.0
