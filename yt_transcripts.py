#!/usr/bin/env python3
"""Bulk-download YouTube transcripts as clean Markdown files.

v8 — run locally, point -o at a Synology Drive folder (or anywhere).
Prefers manual English captions, falls back to auto en / en-orig.
Does not request translated en.* tracks (those trigger 429s).
"""

from __future__ import annotations

import argparse
import copy
import csv
import fcntl
import hashlib
import html
import json
import os
import random
import re
import shutil
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, TextIO
from urllib.error import HTTPError as UrllibHTTPError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

__version__ = "8.6.0"

# ---------------------------------------------------------------------------
# VTT / caption cleaning (pure; unit-tested in test_vtt.py)
# ---------------------------------------------------------------------------

_TS = r"(?:(\d{2,}):)?(\d{2}):(\d{2})[.,](\d{3})"
_CUE_TIMING = re.compile(rf"^{_TS}\s+-->\s+{_TS}(?:\s+\S.*)?$")
_TAG_RE = re.compile(r"</?[^>]+>")
_HEADER_BLOCK_RE = re.compile(r"^(WEBVTT|NOTE|STYLE|REGION)\b")
# Micro-cues YouTube inserts to "commit" a completed auto-caption window.
_COMMIT_CUE_S = 0.05
# Silence that starts a new paragraph (seconds between previous end and next start).
_PARA_GAP_S = 1.5
_SENTENCE_GAP_S = 0.4
_SENTENCE_END_RE = re.compile(r'[.!?]["\']?$')
# Paragraph length limits. Auto-captions have no punctuation, so without these
# a whole video can come out as one paragraph.
_PARA_SOFT_S = 30.0   # after this long, break at the next sentence end or small pause
_PARA_SOFT_PAUSE_S = 0.25
_PARA_HARD_S = 60.0   # never let a paragraph run longer than this
_PARA_HARD_WORDS = 150

PREFERRED_LANGS = ("en", "en-US", "en-GB", "en-orig", "en-uS", "en-en")
PREFERRED_EXTS = ("vtt", "json3", "srv3")


@dataclass(frozen=True)
class Cue:
    start: float
    end: float
    text: str


@dataclass(frozen=True)
class CaptionTrack:
    lang: str
    kind: str  # "manual" | "auto"
    ext: str
    url: str | None = None
    data: str | bytes | None = None


def _ts_to_seconds(h: str | None, m: str, s: str, ms: str) -> float:
    return int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def parse_timestamp(ts: str) -> float:
    m = re.fullmatch(_TS, ts.strip())
    if not m:
        raise ValueError(f"bad timestamp: {ts!r}")
    return _ts_to_seconds(*m.groups())


def strip_caption_tags(text: str) -> str:
    """Remove VTT/HTML tags and YouTube word-timing tags; unescape entities."""
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    # YouTube sometimes leaves a literal &nbsp; already unescaped to \xa0
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def parse_vtt(vtt: str) -> list[Cue]:
    """Parse a WEBVTT document into cues. Ignores STYLE/NOTE/REGION/header."""
    # Drop UTF-8 BOM and normalize newlines
    raw = vtt.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    chunks = re.split(r"\n\n+", raw.strip())
    cues: list[Cue] = []
    for chunk in chunks:
        lines = chunk.split("\n")
        # Skip header / metadata blocks
        if not lines or _HEADER_BLOCK_RE.match(lines[0]):
            continue
        # Optional cue identifier on the first line
        if lines and not _CUE_TIMING.match(lines[0].strip()):
            lines = lines[1:]
        if not lines or not _CUE_TIMING.match(lines[0].strip()):
            continue
        timing = lines[0].strip()
        m = _CUE_TIMING.match(timing)
        assert m is not None
        start = _ts_to_seconds(*m.group(1, 2, 3, 4))
        end = _ts_to_seconds(*m.group(5, 6, 7, 8))
        text = strip_caption_tags("\n".join(lines[1:]))
        cues.append(Cue(start, end, text))
    return cues


def _last_nonempty_line(text: str) -> str:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def _word_delta(previous: str, current: str) -> str:
    """Return the new words in current that are not a suffix-overlap of previous."""
    if not current:
        return ""
    if not previous:
        return current
    if current == previous:
        return ""
    # Whole previous cue is a prefix of the rolling window
    if current.startswith(previous):
        rest = current[len(previous) :].lstrip()
        # Handle missing space at the join
        return rest
    prev_w = previous.split()
    cur_w = current.split()
    max_ov = min(len(prev_w), len(cur_w))
    overlap = 0
    for n in range(max_ov, 0, -1):
        if prev_w[-n:] == cur_w[:n]:
            overlap = n
            break
    return " ".join(cur_w[overlap:])


def cues_to_pieces(cues: list[Cue], *, rolling: bool) -> list[tuple[float, float, str]]:
    """Collapse cues to (start, end, text) pieces.

    rolling=True (YouTube auto captions): skip 10ms 'commit' cues, take the
    last line of each window, then drop words already emitted (rolling windows
    repeat the previous line / a growing prefix).
    rolling=False (manual captions): keep cue text, drop only exact consecutive
    duplicates.
    """
    pieces: list[tuple[float, float, str]] = []
    emitted = ""
    last_text = ""
    for cue in cues:
        if rolling:
            if (cue.end - cue.start) <= _COMMIT_CUE_S and last_text:
                continue
            text = _last_nonempty_line(cue.text)
        else:
            text = " ".join(
                ln.strip() for ln in cue.text.splitlines() if ln.strip()
            )
        if not text or text == last_text:
            continue
        last_text = text
        if rolling:
            fresh = _word_delta(emitted, text)
            # If the new window is a later line (no overlap), fresh == text
            if not fresh:
                continue
            # When current is a longer version of the same line, append only
            # the new tail. When it's a new line, fresh is the whole line.
            pieces.append((cue.start, cue.end, fresh))
            if emitted and fresh != text and text.startswith(emitted[: min(20, len(emitted))]):
                emitted = text
            else:
                emitted = (emitted + " " + fresh).strip() if emitted else fresh
        else:
            pieces.append((cue.start, cue.end, text))
            emitted = text
    return pieces


def build_paragraphs(
    pieces: list[tuple[float, float, str]],
    gap: float = _PARA_GAP_S,
) -> list[tuple[float, str]]:
    """Group cue pieces into (start, text) paragraphs on pauses / sentence breaks."""
    if not pieces:
        return []

    paras: list[tuple[float, list[str]]] = []
    buf: list[str] = []
    buf_start = pieces[0][0]
    prev_end = pieces[0][0]

    def flush() -> None:
        nonlocal buf, buf_start
        if buf:
            paras.append((buf_start, buf))
            buf = []

    buf_words = 0
    for start, end, text in pieces:
        if buf:
            silence = start - prev_end
            prev_txt = buf[-1].rstrip()
            age = start - buf_start
            sentence_end = bool(_SENTENCE_END_RE.search(prev_txt))
            new_para = (
                silence >= gap
                or (
                    silence >= _SENTENCE_GAP_S
                    and sentence_end
                    and text[:1].isupper()
                )
                or (
                    age >= _PARA_SOFT_S
                    and (sentence_end or silence >= _PARA_SOFT_PAUSE_S)
                )
                or age >= _PARA_HARD_S
                or buf_words >= _PARA_HARD_WORDS
            )
            if new_para:
                flush()
                buf_start = start
                buf_words = 0
        else:
            buf_start = start
        buf.append(text)
        buf_words += len(text.split())
        prev_end = end
    flush()

    out: list[tuple[float, str]] = []
    for start, words in paras:
        body = " ".join(words)
        body = re.sub(r" +", " ", body).strip()
        body = re.sub(r"\s+([,.;:!?])", r"\1", body)
        if body:
            out.append((start, body))
    return out


# Auto-caption filler: YouTube emits [Music] / [Applause] / lone "so"/"um" during
# montages. Applied only to auto tracks; manual "(Applause)" notes are kept.
_FILLER_TAG_RE = re.compile(
    r"\[(?:Music|Applause|Laughter|Cheering|Silence|Singing|Instrumental)\]",
    re.IGNORECASE,
)
_FILLER_WORDS = frozenset(
    {
        "so",
        "um",
        "uh",
        "hmm",
        "mm",
        "mmm",
        "ah",
        "oh",
        "er",
        "erm",
        "huh",
        "mhm",
        "mm-hmm",
        "mmhmm",
    }
)
_TS_PREFIX_RE = re.compile(r"^\[\[?\d+:\d{2}(?::\d{2})?\]\]?(?:\([^)\s]*\))?\s*")


def _meaningful_words(text: str) -> list[str]:
    stripped = _FILLER_TAG_RE.sub(" ", text)
    stripped = re.sub(r"[^\w+\-']+", " ", stripped, flags=re.UNICODE)
    return [w for w in stripped.split() if w.lower() not in _FILLER_WORDS]


def is_filler_paragraph(text: str) -> bool:
    """True if a paragraph is only [Music]/[Applause]/lone so/um (and similar)."""
    body = _TS_PREFIX_RE.sub("", text).strip()
    if not body:
        return True
    return not _meaningful_words(body)


def clean_filler_paragraph(text: str) -> str | None:
    """Drop filler-only paragraphs; strip leading/trailing [Music]-style tags.

    Lone so/um/uh paragraphs are dropped. 'so welcome back...' is kept, including
    the leading 'so'. Manual-style parenthetical notes like '(Applause)' are not
    treated as filler.
    Returns None if the paragraph should be removed.
    """
    prefix = ""
    m = _TS_PREFIX_RE.match(text)
    if m:
        prefix = m.group(0)
        body = text[m.end() :]
    else:
        body = text
    body = body.strip()
    if is_filler_paragraph(body):
        return None
    while True:
        new = re.sub(
            rf"^{_FILLER_TAG_RE.pattern}\s*", "", body, flags=re.IGNORECASE
        )
        new = re.sub(
            rf"\s*{_FILLER_TAG_RE.pattern}$", "", new, flags=re.IGNORECASE
        ).strip()
        if new == body:
            break
        body = new
    if not body or is_filler_paragraph(body):
        return None
    return f"{prefix}{body}"



def drop_filler_paragraphs(paras: list[tuple[float, str]]) -> list[tuple[float, str]]:
    out: list[tuple[float, str]] = []
    for start, text in paras:
        cleaned = clean_filler_paragraph(text)
        if cleaned is not None:
            out.append((start, cleaned))
    return out


@dataclass(frozen=True)
class Chapter:
    start: float
    title: str
    end: float | None = None


def parse_chapters(info: dict[str, Any] | list[dict[str, Any]] | None) -> list[Chapter]:
    """Normalize yt-dlp `chapters` (or a raw list) into Chapter objects."""
    if info is None:
        return []
    raw = info if isinstance(info, list) else (info.get("chapters") or [])
    out: list[Chapter] = []
    for ch in raw:
        if not isinstance(ch, dict):
            continue
        title = str(ch.get("title") or "").strip()
        start = ch.get("start_time")
        if start is None:
            start = ch.get("start")
        if start is None or not title:
            continue
        end = ch.get("end_time")
        if end is None:
            end = ch.get("end")
        try:
            start_f = float(start)
        except (TypeError, ValueError):
            continue
        end_f: float | None
        try:
            end_f = float(end) if end is not None else None
        except (TypeError, ValueError):
            end_f = None
        out.append(Chapter(start=start_f, title=title, end=end_f))
    out.sort(key=lambda c: c.start)
    return out


def attach_chapters(
    paras: list[tuple[float, str]],
    chapters: list[Chapter],
) -> list[tuple[str, object]]:
    """Interleave ##-level chapter markers before the first paragraph at/after each start.

    Returns a list of ('heading', title) and ('para', (start, text)) blocks.
    """
    if not chapters:
        return [("para", p) for p in paras]
    blocks: list[tuple[str, object]] = []
    emitted = 0
    for start, body in paras:
        while emitted < len(chapters) and chapters[emitted].start <= start:
            blocks.append(("heading", chapters[emitted].title))
            emitted += 1
        blocks.append(("para", (start, body)))
    while emitted < len(chapters):
        blocks.append(("heading", chapters[emitted].title))
        emitted += 1
    return blocks


def format_transcript(
    paras: list[tuple[float, str]],
    *,
    timestamps: bool = False,
    chapters: list[Chapter] | None = None,
    drop_filler: bool = False,
) -> str:
    if drop_filler:
        paras = drop_filler_paragraphs(paras)
    blocks = attach_chapters(paras, chapters or [])
    lines: list[str] = []
    for kind, payload in blocks:
        if kind == "heading":
            title = str(payload)
            lines.append(f"## {title}")
        else:
            start, body = payload  # type: ignore[misc]
            if timestamps:
                lines.append(f"{format_timestamp(start)} {body}")
            else:
                lines.append(body)
    return "\n\n".join(lines) + ("\n" if lines else "")


def paragraph_pieces(
    pieces: list[tuple[float, float, str]],
    *,
    timestamps: bool = False,
    gap: float = _PARA_GAP_S,
    chapters: list[Chapter] | None = None,
    drop_filler: bool = False,
) -> str:
    """Join pieces into paragraphs; optional coarse [mm:ss] markers, chapters, filler drop."""
    paras = build_paragraphs(pieces, gap=gap)
    return format_transcript(
        paras, timestamps=timestamps, chapters=chapters, drop_filler=drop_filler
    )


def format_timestamp(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"[{h}:{m:02d}:{sec:02d}]"
    return f"[{m}:{sec:02d}]"


def vtt_to_transcript(
    vtt: str,
    *,
    rolling: bool,
    timestamps: bool = False,
    chapters: list[Chapter] | None = None,
    drop_filler: bool | None = None,
) -> str:
    if drop_filler is None:
        drop_filler = rolling
    cues = parse_vtt(vtt)
    pieces = cues_to_pieces(cues, rolling=rolling)
    return paragraph_pieces(
        pieces, timestamps=timestamps, chapters=chapters, drop_filler=drop_filler
    )


def json3_to_cues(payload: str | bytes) -> list[Cue]:
    """Parse YouTube json3/srv3 caption payloads into cues."""
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8")
    data = json.loads(payload)
    events = data.get("events") or data.get("body") or []
    cues: list[Cue] = []
    for ev in events:
        segs = ev.get("segs") or ev.get("segs".upper()) or []
        text = strip_caption_tags(
            "".join(seg.get("utf8", seg.get("text", "")) for seg in segs)
        )
        if not text or text == "\n":
            continue
        start_ms = ev.get("tStartMs", ev.get("t_start_ms", 0)) or 0
        dur_ms = ev.get("dDurationMs", ev.get("d_duration_ms", 0)) or 0
        start = start_ms / 1000.0
        end = start + (dur_ms / 1000.0)
        cues.append(Cue(start, end, text.replace("\n", " ").strip()))
    return cues


def json3_to_transcript(
    payload: str | bytes,
    *,
    rolling: bool,
    timestamps: bool = False,
    chapters: list[Chapter] | None = None,
    drop_filler: bool | None = None,
) -> str:
    if drop_filler is None:
        drop_filler = rolling
    pieces = cues_to_pieces(json3_to_cues(payload), rolling=rolling)
    return paragraph_pieces(
        pieces, timestamps=timestamps, chapters=chapters, drop_filler=drop_filler
    )


def captions_to_transcript(
    payload: str | bytes,
    ext: str,
    *,
    rolling: bool,
    timestamps: bool = False,
    chapters: list[Chapter] | None = None,
    drop_filler: bool | None = None,
) -> str:
    if isinstance(payload, bytes):
        # json3 is UTF-8; VTT should be too (BOM handled in parse_vtt)
        text = payload.decode("utf-8", errors="replace")
    else:
        text = payload
    ext = ext.lower().lstrip(".")
    if drop_filler is None:
        drop_filler = rolling
    if ext in {"json3", "srv3", "json"}:
        return json3_to_transcript(
            text,
            rolling=rolling,
            timestamps=timestamps,
            chapters=chapters,
            drop_filler=drop_filler,
        )
    return vtt_to_transcript(
        text,
        rolling=rolling,
        timestamps=timestamps,
        chapters=chapters,
        drop_filler=drop_filler,
    )


# ---------------------------------------------------------------------------
# Filenames, Markdown output, index
# ---------------------------------------------------------------------------

_BAD_FS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_INDEX_FIELDS = (
    "id",
    "title",
    "channel",
    "date",
    "url",
    "file",
    "status",
    "captions",
    "error",
)


# "Channel - Title - YYYY-MM-DD [id].md" — stay well under the 255-byte
# SMB / Synology filename limit.
_FILENAME_MAX_BYTES = 200
_FILENAME_CHANNEL_MAX = 60
_FILENAME_TITLE_MAX = 60
_FILENAME_ID_MAX = 20

# Transcripts live in OUT/processed/<Channel>/ so they are separate from
# OUT/raw/. A leftover OUT/_raw from v8.4 is used only when raw/ is absent;
# we never move or rename either folder.
PROCESSED_DIRNAME = "processed"
RAW_DIRNAME = "raw"
LEGACY_RAW_DIRNAME = "_raw"
_RESERVED_DIR_NAMES = {RAW_DIRNAME, LEGACY_RAW_DIRNAME, "__pycache__"}


def sanitize_component(s: str, max_len: int = 80) -> str:
    s = _BAD_FS.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = s.rstrip(" .")
    if len(s) > max_len:
        s = s[:max_len].rstrip(" .")
    return s or "unknown"


def truncate_at_word(s: str, max_chars: int) -> str:
    """Trim to max_chars, breaking at the last space when possible."""
    s = (s or "").strip()
    if max_chars <= 0:
        return ""
    if len(s) <= max_chars:
        return s
    cut = s[:max_chars]
    if " " in cut:
        trimmed = cut.rsplit(" ", 1)[0].rstrip(" .")
        if trimmed:
            return trimmed
    return cut.rstrip(" .") or cut


def _utf8_clip(s: str, max_bytes: int) -> str:
    """Clip a string to at most max_bytes of UTF-8, preferring a word boundary."""
    if max_bytes <= 0:
        return ""
    raw = (s or "").encode("utf-8")
    if len(raw) <= max_bytes:
        return s or ""
    text = raw[:max_bytes].decode("utf-8", errors="ignore")
    if " " in text:
        trimmed = text.rsplit(" ", 1)[0].rstrip(" .")
        if trimmed:
            return trimmed
    return text.rstrip(" .") or text


def format_upload_date(upload_date: str | None) -> str:
    if not upload_date:
        return "unknown"
    raw = str(upload_date).strip()
    if re.fullmatch(r"\d{8}", raw):
        return f"{raw[0:4]}-{raw[4:6]}-{raw[6:8]}"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return raw
    return raw


def format_duration(seconds: float | int | None) -> str:
    if seconds is None:
        return "unknown"
    s = int(round(float(seconds)))
    if s < 0:
        return "unknown"
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{sec:02d}"
    return f"{m}:{sec:02d}"


def transcript_filename(upload_date: str | None, channel: str, title: str, video_id: str) -> str:
    """Build a Synology/SMB-safe transcript filename.

    Format: ``Channel - Title - YYYY-MM-DD [id].md``
    Title is capped at ~60 characters on a word boundary. The video id is
    always kept (used for skip/dedup and rebuild). Total name is capped at
    200 bytes, well under the 255-byte filesystem limit.
    """
    date = format_upload_date(upload_date)
    if date == "unknown":
        date = "unknown-date"
    ch_src = (channel or "").strip() or "Unknown Channel"
    ch = sanitize_component(ch_src, _FILENAME_CHANNEL_MAX)
    ti = truncate_at_word(sanitize_component(title or "", 10_000), _FILENAME_TITLE_MAX)
    if not ti:
        ti = "unknown"
    vid = sanitize_component(video_id, _FILENAME_ID_MAX)
    return _assemble_transcript_filename(ch, ti, date, vid)


def _assemble_transcript_filename(ch: str, ti: str, date: str, vid: str) -> str:
    def build(channel: str, title: str) -> str:
        return f"{channel} - {title} - {date} [{vid}].md"

    name = build(ch, ti)
    if len(name.encode("utf-8")) <= _FILENAME_MAX_BYTES:
        return name
    suffix = f" - {date} [{vid}].md"
    sep = " - "
    budget = _FILENAME_MAX_BYTES - len(suffix.encode("utf-8")) - len(sep.encode("utf-8"))
    if budget < 3:
        # Pathological date/id; keep the id suffix and clip the rest.
        keep = f"[{vid}].md"
        head_budget = _FILENAME_MAX_BYTES - len(keep.encode("utf-8"))
        head = _utf8_clip(f"{ch} - {ti} - {date} ", max(1, head_budget))
        return (head + keep)[: _FILENAME_MAX_BYTES]
    # Shrink the title first, then the channel, so the id and date stay intact.
    ch_bytes = len(ch.encode("utf-8"))
    max_ch = min(ch_bytes, max(8, budget - 8)) if budget > 16 else max(1, budget // 2)
    ch2 = _utf8_clip(ch, max_ch) or ch[:1]
    left = budget - len(ch2.encode("utf-8"))
    ti2 = _utf8_clip(ti, max(1, left)) or "unknown"
    name = build(ch2, ti2)
    if len(name.encode("utf-8")) <= _FILENAME_MAX_BYTES:
        return name
    # Final safety: clip the title harder without word-boundary generosity.
    overflow = len(name.encode("utf-8")) - _FILENAME_MAX_BYTES
    ti3 = _utf8_clip(ti2, max(1, len(ti2.encode("utf-8")) - overflow - 3)) or "x"
    return build(ch2, ti3)


def channel_dirname(channel: str) -> str:
    """SMB-safe folder name for a channel; 'Unknown Channel' when missing."""
    name = sanitize_component(
        (channel or "").strip() or "Unknown Channel", _FILENAME_CHANNEL_MAX
    )
    if name.lower() in {RAW_DIRNAME.lower(), LEGACY_RAW_DIRNAME.lower()}:
        name = sanitize_component(f"{name} channel", _FILENAME_CHANNEL_MAX)
    return name or "Unknown Channel"


def processed_dir(out_dir: Path) -> Path:
    return out_dir / PROCESSED_DIRNAME


def transcript_path(
    out_dir: Path,
    upload_date: str | None,
    channel: str,
    title: str,
    video_id: str,
) -> Path:
    """OUT/processed/<Channel>/<Channel> - <Title> - <date> [id].md"""
    fname = transcript_filename(upload_date, channel, title, video_id)
    return out_dir / PROCESSED_DIRNAME / channel_dirname(channel) / fname


def transcript_relpath(path: Path, out_dir: Path) -> str:
    try:
        return path.resolve().relative_to(out_dir.resolve()).as_posix()
    except ValueError:
        return path.name


def resolve_index_file(
    out_dir: Path,
    file_field: str | None,
    video_id: str | None = None,
) -> Path | None:
    """Resolve an index.csv 'file' value against OUT.

    Accepts current ``processed/Channel/file.md`` entries, v8.4
    ``Channel/file.md``, and flat ``file.md`` basenames. If the stored path
    is missing, falls back to an id search when video_id is given.
    """
    raw = (file_field or "").strip()
    if raw:
        stored = Path(raw)
        if stored.is_absolute() and stored.is_file():
            return stored
        direct = out_dir / raw
        if direct.is_file():
            return direct
        parts = Path(raw.replace("\\", "/")).parts
        if parts and parts[0] != PROCESSED_DIRNAME:
            under_processed = out_dir / PROCESSED_DIRNAME / Path(*parts)
            if under_processed.is_file():
                return under_processed
        if len(parts) == 1:
            # Bare basename: last-resort walk via existing_output if we have an id
            pass
    if video_id:
        return existing_output(out_dir, video_id)
    return None


def yaml_escape(s: str) -> str:
    """Quote a YAML scalar if it would be ambiguous."""
    if s == "" or re.search(r'[:#\[\]{}\-&*?|><!%@`"\',]|^\s|\s$|\n', s):
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'
    return s


@dataclass
class VideoMeta:
    description: str = ""
    tags: list[str] = field(default_factory=list)
    chapters: list[Chapter] = field(default_factory=list)
    view_count: int | None = None


def extract_video_meta(info: dict[str, Any]) -> VideoMeta:
    desc = info.get("description")
    description = desc.strip() if isinstance(desc, str) else ""
    tags: list[str] = []
    seen: set[str] = set()
    for t in info.get("tags") or []:
        s = str(t).strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            tags.append(s)
    views = info.get("view_count")
    view_count: int | None
    try:
        view_count = int(views) if views is not None else None
    except (TypeError, ValueError):
        view_count = None
    return VideoMeta(
        description=description,
        tags=tags,
        chapters=parse_chapters(info),
        view_count=view_count,
    )


def _yaml_str_list(key: str, items: list[str]) -> str:
    if not items:
        return ""
    lines = [f"{key}:"]
    for item in items:
        lines.append(f"  - {yaml_escape(item)}")
    return "\n".join(lines) + "\n"


def _chapter_toc_line(ch: dict[str, Any], video_id: str) -> str:
    start = float(ch.get("start") or 0)
    label = ch.get("start_label") or format_timestamp(start)
    title = str(ch.get("title") or "")
    if video_id:
        return f"- [{label} {_md_link_text(title)}]({_yt_at(video_id, start)})"
    return f"- {label} {title}"


def render_chapters_toc(chapters: list[Chapter], video_id: str = "") -> str:
    if not chapters:
        return ""
    lines = ["## Chapters", ""]
    for ch in chapters:
        if video_id:
            lines.append(
                f"- [{format_timestamp(ch.start)} {_md_link_text(ch.title)}]"
                f"({_yt_at(video_id, ch.start)})"
            )
        else:
            lines.append(f"- {format_timestamp(ch.start)} {ch.title}")
    return "\n".join(lines) + "\n"


def render_markdown(
    *,
    title: str,
    channel: str,
    upload_date: str | None,
    duration: float | int | None,
    url: str,
    video_id: str,
    caption_kind: str,
    caption_lang: str,
    body: str,
    description: str = "",
    tags: list[str] | None = None,
    chapters: list[Chapter] | None = None,
    view_count: int | None = None,
    meta: VideoMeta | None = None,
) -> str:
    if meta is not None:
        description = description or meta.description
        tags = tags if tags is not None else meta.tags
        chapters = chapters if chapters is not None else meta.chapters
        view_count = view_count if view_count is not None else meta.view_count
    tags = tags or []
    chapters = chapters or []
    date = format_upload_date(upload_date)
    dur = format_duration(duration)
    fm = [
        "---",
        f"title: {yaml_escape(title)}",
        f"channel: {yaml_escape(channel)}",
        f"upload_date: {date}",
        f"duration: {dur}",
        f"url: {url}",
        f"video_id: {video_id}",
        f"captions: {caption_kind}",
        f"caption_lang: {caption_lang}",
    ]
    if view_count is not None:
        fm.append(f"view_count: {view_count}")
    fm_text = "\n".join(fm) + "\n"
    fm_text += _yaml_str_list("tags", tags)
    fm_text += "---\n\n"
    parts = [fm_text, f"# {title}\n\n"]
    if description:
        # Keep description as a section under the header, not in front matter
        # (descriptions are often long and messy YAML).
        parts.append("## Description\n\n")
        parts.append(format_description(description) + "\n\n")
    if chapters:
        toc = render_chapters_toc(chapters, video_id=video_id)
        if not toc.endswith("\n"):
            toc += "\n"
        parts.append(toc + "\n")
    if description or chapters:
        parts.append("## Transcript\n\n")
    if video_id:
        body = linkify_timestamps(body, video_id)
    if video_id:
        body = linkify_timestamps(body, video_id)
        body = linkify_chapter_headings(body, chapters, video_id)
    parts.append(body.rstrip() + "\n")
    return "".join(parts)


def _yt_at(video_id: str, seconds: float) -> str:
    return f"https://www.youtube.com/watch?v={video_id}&t={max(0, int(seconds))}s"


def linkify_chapter_headings(body: str, chapters: list[Chapter], video_id: str) -> str:
    """Turn '## Chapter title' lines in the transcript into links to that moment."""
    if not chapters:
        return body
    lines = body.split("\n")
    ci = 0
    for i, ln in enumerate(lines):
        if ci >= len(chapters):
            break
        if ln == f"## {chapters[ci].title}":
            ch = chapters[ci]
            lines[i] = f"## [{_md_link_text(ch.title)}]({_yt_at(video_id, ch.start)})"
            ci += 1
    return "\n".join(lines)


def _md_link_text(text: str) -> str:
    return text.replace("[", "\\[").replace("]", "\\]")


_DESC_BLOCK_RE = re.compile(r"^(\s*)(#+|>|=+\s*$|-{3,}\s*$|\*{3,}\s*$|_{3,}\s*$|\d+[.)]\s)")


def format_description(text: str) -> str:
    """Render a YouTube description as a quoted block that keeps its line breaks
    and can't turn into giant headings ('#hashtag', '====' / '----' underlines)."""
    out: list[str] = []
    for raw in text.rstrip().splitlines():
        # Strip indentation: 4+ leading spaces would render as a code block
        ln = raw.strip()
        if not ln:
            out.append(">")
            continue
        ln = _DESC_BLOCK_RE.sub(lambda m: m.group(1) + "\\" + m.group(2), ln, count=1)
        out.append(f"> {ln}  ")
    while out and out[-1] == ">":
        out.pop()
    return "\n".join(out)


_PLAIN_TS_LINE_RE = re.compile(r"^\[(?:(\d+):)?(\d+):(\d{2})\](?!\()(?=\s)", re.MULTILINE)


def linkify_timestamps(body: str, video_id: str) -> str:
    """Turn a leading [m:ss] / [h:mm:ss] on each paragraph into a clickable
    link that opens the video at that moment: [[m:ss]](...watch?v=ID&t=Ns)."""

    def _sub(m: "re.Match[str]") -> str:
        h = int(m.group(1) or 0)
        secs = h * 3600 + int(m.group(2)) * 60 + int(m.group(3))
        label = m.group(0)[1:-1]
        return f"[[{label}]](https://www.youtube.com/watch?v={video_id}&t={secs}s)"

    return _PLAIN_TS_LINE_RE.sub(_sub, body)



def atomic_write(path: Path, data: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(data, encoding=encoding)
    tmp.replace(path)


class Index:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.rows: dict[str, dict[str, str]] = {}
        self._lock = threading.Lock()
        if path.exists():
            with path.open(newline="", encoding="utf-8") as fh:
                reader = csv.DictReader(fh)
                for row in reader:
                    vid = (row.get("id") or "").strip()
                    if vid:
                        self.rows[vid] = {k: row.get(k, "") or "" for k in _INDEX_FIELDS}

    def upsert(
        self,
        *,
        video_id: str,
        title: str = "",
        channel: str = "",
        date: str = "",
        url: str = "",
        file: str = "",
        status: str,
        captions: str = "",
        error: str = "",
    ) -> None:
        with self._lock:
            prev = self.rows.get(video_id, {})
            self.rows[video_id] = {
                "id": video_id,
                "title": title or prev.get("title", ""),
                "channel": channel or prev.get("channel", ""),
                "date": date or prev.get("date", ""),
                "url": url or prev.get("url", ""),
                "file": file if file or status != "saved" else prev.get("file", ""),
                "status": status,
                "captions": captions,
                "error": error,
            }
            self._flush()

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with tmp.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=_INDEX_FIELDS)
            writer.writeheader()
            for vid in self.rows:
                writer.writerow(self.rows[vid])
        tmp.replace(self.path)

    def get(self, video_id: str) -> dict[str, str] | None:
        with self._lock:
            return self.rows.get(video_id)

    def is_processed(self, video_id: str, *, retry_missing: bool = False) -> bool:
        """True when index.csv records this id as saved (or no_captions)."""
        return is_index_processed(self.get(video_id), retry_missing=retry_missing)


# ---------------------------------------------------------------------------
# yt-dlp wrapper
# ---------------------------------------------------------------------------

class RateLimited(Exception):
    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _http_status(exc: BaseException) -> int | None:
    for e in (exc, getattr(exc, "__cause__", None), getattr(exc, "cause", None)):
        if e is None:
            continue
        for attr in ("status", "code", "status_code"):
            val = getattr(e, attr, None)
            if isinstance(val, int) and val > 0:
                return val
        resp = getattr(e, "response", None) or getattr(e, "fp", None)
        if resp is not None:
            val = getattr(resp, "status", None) or getattr(resp, "code", None)
            if isinstance(val, int) and val > 0:
                return val
    msg = str(exc)
    m = re.search(r"\b(429|503|403)\b", msg)
    if m and ("429" in msg or "Too Many" in msg or "rate" in msg.lower()):
        return int(m.group(1)) if m.group(1) == "429" else int(m.group(1))
    if "429" in msg or "Too Many Requests" in msg:
        return 429
    return None


def _retry_after(exc: BaseException) -> float | None:
    for e in (exc, getattr(exc, "__cause__", None)):
        if e is None:
            continue
        headers = None
        resp = getattr(e, "response", None)
        if resp is not None:
            headers = getattr(resp, "headers", None)
        headers = headers or getattr(e, "headers", None)
        if headers is None:
            continue
        try:
            raw = headers.get("Retry-After") or headers.get("retry-after")
        except Exception:
            raw = None
        if raw is None:
            continue
        try:
            return float(raw)
        except (TypeError, ValueError):
            continue
    return None


def parse_cookies_from_browser(spec: str) -> tuple[str, str | None, str | None, str | None]:
    """Parse yt-dlp's BROWSER[+KEYRING][:PROFILE][::CONTAINER] form."""
    try:
        from yt_dlp.cookies import SUPPORTED_BROWSERS, SUPPORTED_KEYRINGS
    except ImportError as e:  # pragma: no cover
        raise SystemExit("yt-dlp is not installed. pip install -U yt-dlp") from e

    mobj = re.fullmatch(
        r"""(?x)
        (?P<name>[^+:]+)
        (?:\s*\+\s*(?P<keyring>[^:]+))?
        (?:\s*:\s*(?!:)(?P<profile>.+?))?
        (?:\s*::\s*(?P<container>.+))?
        """,
        spec,
    )
    if mobj is None:
        raise argparse.ArgumentTypeError(
            f"invalid --cookies-from-browser value: {spec!r} "
            "(expected BROWSER[+KEYRING][:PROFILE][::CONTAINER])"
        )
    browser_name, keyring, profile, container = mobj.group(
        "name", "keyring", "profile", "container"
    )
    browser_name = browser_name.lower()
    if browser_name not in SUPPORTED_BROWSERS:
        raise argparse.ArgumentTypeError(
            f"unsupported browser {browser_name!r}. "
            f"Supported: {', '.join(sorted(SUPPORTED_BROWSERS))}"
        )
    if keyring is not None:
        keyring = keyring.upper()
        if keyring not in SUPPORTED_KEYRINGS:
            raise argparse.ArgumentTypeError(
                f"unsupported keyring {keyring!r}. "
                f"Supported: {', '.join(sorted(SUPPORTED_KEYRINGS, key=str))}"
            )
    return (browser_name, profile, keyring, container)


def base_ydl_opts(args: argparse.Namespace, *, flat: bool) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "skip_download": True,
        # We only need metadata and captions; signed-in (cookie) sessions often
        # report no playable formats, which must not abort the extraction.
        "ignore_no_formats_error": True,
        "quiet": True,
        "no_warnings": True,
        "no_color": True,
        "ignoreerrors": False,
        "noplaylist": False,
        "extract_flat": "in_playlist" if flat else False,
        "retries": 3,
        "extractor_retries": 3,
        "socket_timeout": 30,
        # Never let yt-dlp pull a basket of translated tracks
        "writesubtitles": False,
        "writeautomaticsub": False,
    }
    if getattr(args, "cookies_from_browser", None):
        opts["cookiesfrombrowser"] = args.cookies_from_browser
    if getattr(args, "cookies", None):
        opts["cookiefile"] = str(args.cookies)
    scan_max = effective_scan_max(args)
    if scan_max and flat:
        opts["playlistend"] = scan_max
    return opts


def _ydl(opts: dict[str, Any]):
    try:
        from yt_dlp import YoutubeDL
    except ImportError as e:  # pragma: no cover
        raise SystemExit("yt-dlp is not installed. pip install -U yt-dlp") from e
    return YoutubeDL(opts)



MAX_WORKERS = 4
DEFAULT_WORKERS = 1
YTDLP_MIN_VERSION = "2025.10.14"
YTDLP_STALE_DAYS = 60

KNOWN_WHISPER_MODELS = frozenset({
    "tiny", "tiny.en", "base", "base.en", "small", "small.en",
    "medium", "medium.en", "large", "large-v1", "large-v2", "large-v3",
    "large-v3-turbo", "turbo",
    "distil-small.en", "distil-medium.en", "distil-large-v2", "distil-large-v3",
    "distil-large-v3.5",
})
_WHISPER_MODEL_RE = re.compile(
    r"^(distil-)?(tiny|base|small|medium|large)(\.en)?(-v[123](\.\d)?(-turbo)?)?$"
    r"|^turbo$",
    re.IGNORECASE,
)

_FAIL_LOG_LOCK = threading.Lock()
_WHISPER_MODEL_LOCK = threading.Lock()
_PRINT_LOCK = threading.Lock()


def locked_log(msg: str, file: TextIO = sys.stderr) -> None:
    with _PRINT_LOCK:
        print(msg, file=file, flush=True)


class SharedRateLimiter:
    """Global pacing + a 429 cooldown that pauses every worker.

    Consecutive request *starts* are at least sleep+jitter apart (jitter
    is sampled per slot). The first start in a run is immediate. A
    cooldown extends the wait for all waiters.
    """

    def __init__(self, *, sleep: float, jitter: float) -> None:
        self.sleep = max(0.0, float(sleep))
        self.jitter = max(0.0, float(jitter))
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._next_ok = 0.0
        self._cooldown_until = 0.0
        self._first = True
        self._stopped = False

    def stop(self) -> None:
        with self._cond:
            self._stopped = True
            self._cond.notify_all()

    @property
    def stopped(self) -> bool:
        return self._stopped

    def start_cooldown(self, seconds: float, log, *, reason: str = "429") -> None:
        seconds = max(0.0, float(seconds))
        with self._cond:
            until = time.monotonic() + seconds
            if until > self._cooldown_until:
                self._cooldown_until = until
                log(f"    global cooldown {seconds:.0f}s ({reason}); all workers pause")
            self._cond.notify_all()

    def wait_turn(self, log=None) -> None:
        """Block until this caller may start a network request."""
        with self._cond:
            while True:
                if self._stopped:
                    raise KeyboardInterrupt
                now = time.monotonic()
                if self._first and now >= self._cooldown_until:
                    self._first = False
                    self._schedule_next(now)
                    return
                wake = max(self._next_ok, self._cooldown_until)
                if now >= wake:
                    self._schedule_next(now)
                    return
                self._cond.wait(timeout=max(0.01, wake - now))

    def _schedule_next(self, now: float) -> None:
        interval = 0.0
        if self.sleep > 0:
            interval = self.sleep + random.uniform(0, self.jitter)
        self._next_ok = now + interval


def effective_workers(args: argparse.Namespace) -> int:
    n = getattr(args, "workers", None)
    if n is None:
        n = DEFAULT_WORKERS
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = DEFAULT_WORKERS
    return max(1, min(MAX_WORKERS, n))


def looks_like_whisper_model(value: str) -> bool:
    """True if `value` is a faster-whisper model name or local model path, not a URL."""
    if not value or value.startswith("-"):
        return False
    low = value.lower()
    if low.startswith(("http://", "https://", "ytsearch", "www.")):
        return False
    if "youtube.com" in low or "youtu.be" in low:
        return False
    if low in KNOWN_WHISPER_MODELS or _WHISPER_MODEL_RE.match(low):
        return True
    # Hugging Face repo or an existing local path
    if "/" in value and not low.startswith("ytsearch"):
        if Path(value).exists():
            return True
        if re.match(r"^[\w.-]+/[\w.-]+$", value):
            return True
    return False


def looks_like_url_or_search(value: str) -> bool:
    low = (value or "").lower()
    if not low:
        return False
    if low.startswith(("http://", "https://", "ytsearch", "www.")):
        return True
    if "youtube.com" in low or "youtu.be" in low:
        return True
    if re.fullmatch(r"[\w-]{11}", value):
        return True
    return False


def normalize_whisper_argv(argv: list[str]) -> list[str]:
    """Rewrite legacy `--whisper [MODEL]` so `--whisper URL` is not a model.

    `--whisper` becomes a boolean flag; a following token that looks like a
    model name (or `--whisper=tiny`) is moved to `--whisper-model`.
    A following URL is left as a positional argument.
    """
    out: list[str] = []
    i = 0
    n = len(argv)
    while i < n:
        a = argv[i]
        if a == "--whisper-model" and i + 1 < n:
            out.append(a)
            out.append(argv[i + 1])
            i += 2
            continue
        if a.startswith("--whisper-model="):
            out.append(a)
            i += 1
            continue
        if a == "--whisper":
            out.append("--whisper")
            if i + 1 < n and not argv[i + 1].startswith("-"):
                nxt = argv[i + 1]
                if looks_like_whisper_model(nxt):
                    out.extend(["--whisper-model", nxt])
                    i += 2
                    continue
                # URL / ytsearch / id: leave it for the positional urls
            i += 1
            continue
        if a.startswith("--whisper=") and not a.startswith("--whisper-model"):
            val = a.split("=", 1)[1]
            out.append("--whisper")
            if looks_like_whisper_model(val):
                out.extend(["--whisper-model", val])
            elif val:
                out.append(val)
            i += 1
            continue
        out.append(a)
        i += 1
    return out


# ---------------------------------------------------------------------------
# Listing order (date early-stop is only safe on newest-first sources)
# ---------------------------------------------------------------------------

def inversion_counts(dates: list[str]) -> tuple[int, int]:
    """Pairs i<j with dates[i] != dates[j], and how many violate newest-first."""
    inversions = 0
    pairs = 0
    for i in range(len(dates)):
        for j in range(i + 1, len(dates)):
            if dates[i] == dates[j]:
                continue
            pairs += 1
            if dates[i] < dates[j]:
                inversions += 1
    return inversions, pairs


def dates_are_newest_first(
    dates: list[str],
    *,
    min_dated: int = 3,
    pin_tolerance: int = 2,
) -> bool | None:
    """True if listing dates look newest-first, False if not, None if unknown.

    A leading pinned/old video (up to pin_tolerance entries) is tolerated.
    """
    clean = [d for d in dates if d and re.fullmatch(r"\d{8}", str(d))]
    if len(clean) < min_dated:
        return None

    def verdict(seq: list[str]) -> bool | None:
        inv, pairs = inversion_counts(seq)
        if pairs == 0:
            return None
        if inv <= pin_tolerance:
            return True
        if inv >= pairs - pin_tolerance:
            return False
        return False

    primary = verdict(clean)
    if primary is True:
        return True
    # Try skipping a short older prefix (channel pin): only if every
    # skipped date is older than the newest video that follows.
    max_skip = min(pin_tolerance, len(clean) - min_dated)
    for skip in range(1, max_skip + 1):
        rest = clean[skip:]
        if max(clean[:skip]) >= max(rest):
            continue
        if verdict(rest) is True:
            return True
    return False if primary is False else primary


def listing_source_hint(source: str, info: dict[str, Any] | None = None) -> str | None:
    """'newest_first' or 'other' from the URL / playlist id; None if unknown."""
    src = (source or "").strip()
    low = src.lower()
    info = info or {}
    pid = str(info.get("id") or "")
    extractor = str(
        info.get("extractor_key") or info.get("extractor") or ""
    ).lower()

    m_search = re.match(r"(ytsearchdate|ytsearch)\d*:", low)
    if m_search or "ytsearchdate" in low or extractor.startswith("youtubesearch"):
        if low.startswith("ytsearchdate") or "ytsearchdate" in low:
            return "newest_first"
        return "other"

    if re.search(r"/(videos|streams|releases)(?:/|\?|$)", low):
        return "newest_first"
    if pid.startswith(("UU", "UUSH", "UULF", "UULV", "UURE")):
        return "newest_first"
    # User/curated playlists are in author order, not upload date
    if pid.startswith("PL") or re.search(r"(?:[?&]list=)PL", src, re.I):
        return "other"
    if "/playlist" in low and "list=uu" not in low:
        return "other"
    return None


def classify_listing_order(
    source: str,
    dates: list[str],
    info: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Return (date_early_stop_ok, reason-if-disabled-or-empty)."""
    hint = listing_source_hint(source, info)
    dated = dates_are_newest_first(dates)

    if hint == "other":
        reason = "listing does not look newest-first"
        low = source.lower()
        if re.match(r"ytsearch\d*:", low) and "ytsearchdate" not in low:
            reason = "ytsearch is relevance-ordered, not newest-first"
        elif listing_source_hint(source, info) == "other":
            if "list=pl" in low or str((info or {}).get("id") or "").startswith("PL"):
                reason = "playlist is in curator order, not newest-first"
        if dated is True:
            # Dates contradict the URL hint: trust dates (e.g. a dated search)
            return True, ""
        return False, reason

    if dated is False:
        return False, "upload dates are not newest-first"
    if dated is True:
        return True, ""
    if hint == "newest_first":
        return True, ""
    # Not enough dates, unknown kind: leave early-stop on (historical default)
    return True, ""



DEFAULT_CHUNK_CHARS = 150_000
SUB_FORMATS = ("srt", "vtt", "txt")


def format_eta(seconds: float | None) -> str | None:
    if seconds is None or seconds < 0 or seconds != seconds:  # noqa: PLR0124
        return None
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    m, rem = divmod(s, 60)
    if m < 60:
        return f"{m}m" if rem == 0 else f"{m}m {rem:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m}m"


def format_progress_line(
    *,
    done: int,
    total: int | None,
    saved: int,
    limit: int | None = None,
    rate_per_min: float | None = None,
    eta_seconds: float | None = None,
    skipped: int | None = None,
) -> str:
    parts: list[str] = ["progress"]
    if total is not None and total > 0:
        parts.append(f"{done}/{total}")
    else:
        parts.append(f"{done} done")
    if limit:
        parts.append(f"saved={saved}/{limit}")
    else:
        parts.append(f"saved={saved}")
    if skipped:
        parts.append(f"skipped={skipped}")
    if rate_per_min is not None and rate_per_min > 0:
        if rate_per_min >= 10:
            parts.append(f"{rate_per_min:.0f}/min")
        else:
            parts.append(f"{rate_per_min:.1f}/min")
    eta = format_eta(eta_seconds)
    if eta:
        parts.append(f"ETA {eta}")
    return "  ".join(parts)


def estimate_progress(
    *,
    done: int,
    total: int | None,
    saved: int,
    limit: int | None,
    elapsed: float,
) -> tuple[float | None, float | None]:
    """Return (rate_per_min, eta_seconds). ETA uses remaining items, or remaining saves when limited."""
    if elapsed < 2.0 or done < 2:
        return None, None
    rate = done / (elapsed / 60.0)
    if rate <= 0:
        return None, None
    remaining = None
    if limit:
        save_rate = saved / (elapsed / 60.0) if saved else 0.0
        need = max(0, limit - saved)
        if save_rate > 0 and need:
            remaining = (need / save_rate) * 60.0
        elif total is not None:
            remaining = max(0, total - done) / rate * 60.0
    elif total is not None:
        remaining = max(0, total - done) / rate * 60.0
    return rate, remaining


class ProgressReporter:
    """A plain stderr progress/ETA line. TTY uses \\r; otherwise periodic lines."""

    def __init__(
        self,
        total: int | None,
        *,
        limit: int | None = None,
        stream: TextIO | None = None,
        quiet: bool = False,
    ) -> None:
        self.total = total
        self.limit = limit
        self.stream = stream if stream is not None else sys.stderr
        self.quiet = quiet
        self._lock = threading.Lock()
        self._t0 = time.monotonic()
        self._done = 0
        self._saved = 0
        self._skipped = 0
        self._active = False
        self._last_emit = 0.0
        self._tty = bool(getattr(self.stream, "isatty", lambda: False)())

    def before_log(self) -> None:
        """End a mid-line progress update so a log message starts cleanly."""
        if self.quiet:
            return
        with self._lock:
            if self._active:
                try:
                    self.stream.write("\n")
                    self.stream.flush()
                except OSError:
                    pass
                self._active = False

    def update(self, done: int, counts: "Counts") -> None:
        with self._lock:
            self._done = done
            self._saved = counts.saved
            self._skipped = counts.skipped
            self._emit(force=False)

    def close(self) -> None:
        with self._lock:
            if self.quiet:
                return
            self._emit(force=True)
            if self._active:
                try:
                    self.stream.write("\n")
                    self.stream.flush()
                except OSError:
                    pass
                self._active = False

    def _emit(self, *, force: bool) -> None:
        if self.quiet:
            return
        elapsed = time.monotonic() - self._t0
        rate, eta = estimate_progress(
            done=self._done,
            total=self.total,
            saved=self._saved,
            limit=self.limit,
            elapsed=elapsed,
        )
        line = format_progress_line(
            done=self._done,
            total=self.total,
            saved=self._saved,
            limit=self.limit,
            rate_per_min=rate,
            eta_seconds=eta,
            skipped=self._skipped,
        )
        if self._tty:
            pad = " " * 8
            try:
                self.stream.write("\r" + line + pad)
                self.stream.flush()
                self._active = True
            except OSError:
                pass
            return
        now = time.monotonic()
        if not force and self._last_emit and (now - self._last_emit) < 15 and (
            self._done % 10 != 0
        ):
            return
        try:
            self.stream.write(line + "\n")
            self.stream.flush()
            self._last_emit = now
        except OSError:
            pass


def parse_subs_value(value: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Normalize --subs / config into a list of 'srt'|'vtt'|'txt'."""
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        parts: list[str] = []
        for item in value:
            parts.extend(parse_subs_value(str(item)))
        # de-dupe, keep order
        out: list[str] = []
        for p in parts:
            if p not in out:
                out.append(p)
        return out
    parts = [p.strip().lower().lstrip(".") for p in str(value).split(",") if p.strip()]
    if "all" in parts:
        return list(SUB_FORMATS)
    unknown = [p for p in parts if p not in SUB_FORMATS]
    if unknown:
        raise SystemExit(
            f"unknown --subs format {unknown[0]!r} (expected srt, vtt, txt, or all)"
        )
    out = []
    for p in parts:
        if p not in out:
            out.append(p)
    return out


def format_cue_time(seconds: float, *, srt: bool = False) -> str:
    if seconds < 0 or seconds != seconds:  # noqa: PLR0124
        seconds = 0.0
    ms = int(round(float(seconds) * 1000))
    s, ms = divmod(ms, 1000)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    sep = "," if srt else "."
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def payload_to_paragraphs(
    payload: str | bytes,
    ext: str,
    *,
    rolling: bool,
    drop_filler: bool | None = None,
) -> list[tuple[float, str]]:
    """Clean caption payload into (start, text) paragraphs (no chapter headings)."""
    if isinstance(payload, bytes):
        text = payload.decode("utf-8", errors="replace")
    else:
        text = payload
    ext = ext.lower().lstrip(".")
    if drop_filler is None:
        drop_filler = rolling
    if ext in {"json3", "srv3", "json"} and not ext.endswith("whisper.json"):
        # whisper.json is handled separately
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict) and "segments" in data and "events" not in data:
            pieces = whisper_segments_to_pieces(data.get("segments") or [])
        else:
            pieces = cues_to_pieces(json3_to_cues(text), rolling=rolling)
    elif ext in {"json3", "srv3", "json"}:
        pieces = cues_to_pieces(json3_to_cues(text), rolling=rolling)
    else:
        pieces = cues_to_pieces(parse_vtt(text), rolling=rolling)
    paras = build_paragraphs(pieces)
    if drop_filler:
        paras = drop_filler_paragraphs(paras)
    return paras


def paragraphs_to_cues(
    paras: list[tuple[float, str]],
    *,
    default_dur: float = 2.0,
) -> list[Cue]:
    cues: list[Cue] = []
    for i, (start, text) in enumerate(paras):
        body = text.strip()
        if not body:
            continue
        # Strip a leading [mm:ss] if the paragraph was formatted with timestamps
        body = _TS_PREFIX_RE.sub("", body).strip() or body
        if i + 1 < len(paras):
            end = float(paras[i + 1][0])
        else:
            end = start + default_dur
        if end <= start:
            end = start + default_dur
        cues.append(Cue(float(start), float(end), body))
    return cues


def whisper_segments_to_cues(segments: list[dict[str, Any]]) -> list[Cue]:
    cues: list[Cue] = []
    for seg in segments:
        if not isinstance(seg, dict):
            start = float(getattr(seg, "start", 0) or 0)
            end = float(getattr(seg, "end", start) or start)
            text = (getattr(seg, "text", None) or "").strip()
        else:
            start = float(seg.get("start") or 0)
            end = float(seg.get("end") or start)
            text = (seg.get("text") or "").strip()
        if not text:
            continue
        if end <= start:
            end = start + 0.5
        cues.append(Cue(start, end, text))
    return cues


def cues_to_vtt(cues: list[Cue]) -> str:
    lines = ["WEBVTT", ""]
    for cue in cues:
        if not cue.text.strip():
            continue
        lines.append(
            f"{format_cue_time(cue.start)} --> {format_cue_time(cue.end)}"
        )
        lines.append(cue.text.strip())
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def cues_to_srt(cues: list[Cue]) -> str:
    blocks: list[str] = []
    n = 0
    for cue in cues:
        if not cue.text.strip():
            continue
        n += 1
        blocks.append(
            f"{n}\n"
            f"{format_cue_time(cue.start, srt=True)} --> {format_cue_time(cue.end, srt=True)}\n"
            f"{cue.text.strip()}\n"
        )
    return "\n".join(blocks).rstrip() + ("\n" if blocks else "")


def cues_to_txt(cues: list[Cue]) -> str:
    lines: list[str] = []
    for cue in cues:
        text = cue.text.strip()
        if not text:
            continue
        lines.append(f"{format_timestamp(cue.start)} {text}")
    return "\n".join(lines) + ("\n" if lines else "")


def render_subtitles(cues: list[Cue], fmt: str) -> str:
    fmt = fmt.lower().lstrip(".")
    if fmt == "vtt":
        return cues_to_vtt(cues)
    if fmt == "srt":
        return cues_to_srt(cues)
    if fmt == "txt":
        return cues_to_txt(cues)
    raise ValueError(f"unknown subtitle format: {fmt}")


def sidecar_path(md_path: Path, fmt: str) -> Path:
    return md_path.with_suffix("." + fmt.lower().lstrip("."))


def existing_sidecars(out_dir: Path, video_id: str) -> list[Path]:
    """Existing srt/vtt/txt sidecars named like the transcript: '* [id].ext'."""
    found: list[Path] = []
    if not out_dir.is_dir():
        return found
    suffixes = tuple(f" [{video_id}].{ext}" for ext in SUB_FORMATS)
    try:
        for p in out_dir.iterdir():
            if p.is_file() and p.name.endswith(suffixes):
                found.append(p)
    except OSError:
        return []
    return found


def write_subs(
    md_path: Path,
    cues: list[Cue],
    formats: list[str],
    *,
    out_dir: Path | None = None,
    video_id: str | None = None,
) -> list[Path]:
    """Write subtitle sidecars next to a transcript Markdown file.

    Replaces leftover sidecars for the same video id (e.g. after a retitle).
    """
    written: list[Path] = []
    keep: set[Path] = set()
    for fmt in formats:
        path = sidecar_path(md_path, fmt)
        atomic_write(path, render_subtitles(cues, fmt))
        written.append(path)
        keep.add(path.resolve())
    # Only replace leftover sidecars in the same folder as the new .md.
    # Do not delete sidecars that still sit in the output root or in another
    # channel folder (no cross-folder cleanup / migration).
    if video_id:
        for old in existing_sidecars(md_path.parent, video_id):
            if old.resolve() not in keep:
                try:
                    old.unlink()
                except OSError:
                    pass
    return written


def apply_listing_policy(
    batch: list["VideoRef"],
    source: str,
    dates: list[str],
    info: dict[str, Any] | None,
    args: argparse.Namespace,
    log,
) -> None:
    """Set date/known early-stop flags on a listing batch and log a notice."""
    if not batch:
        return
    ok, reason = classify_listing_order(source, dates, info)
    explicit = bool(getattr(args, "stop_after_known_explicit", False))
    if ok:
        return
    bits: list[str] = []
    for ref in batch:
        ref.date_early_stop = False
    bits.append("disabling --date-after early-stop")
    if not explicit:
        for ref in batch:
            ref.known_early_stop = False
        bits.append("disabling --stop-after-known")
    else:
        n = getattr(args, "stop_after_known", None)
        if n:
            bits.append(f"--stop-after-known {n} still applies (explicitly set)")
    log(f"  notice: {reason}; " + " and ".join(bits) + " for this source")


# ---------------------------------------------------------------------------
# Chunked combine
# ---------------------------------------------------------------------------

def count_words(text: str) -> int:
    return len(text.split())


def chunk_measure(text: str, *, char_limit: int | None, word_limit: int | None) -> int:
    """Size of text in the active unit (chars or words)."""
    if word_limit is not None:
        return count_words(text)
    return len(text)


def chunk_limit_value(*, char_limit: int | None, word_limit: int | None) -> int:
    if word_limit is not None:
        return word_limit
    return int(char_limit or DEFAULT_CHUNK_CHARS)


def split_paragraphs(text: str) -> list[str]:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    parts = re.split(r"\n\s*\n", text)
    return [p.strip() for p in parts if p.strip()]


def render_combined_preamble(
    records: list[dict[str, Any]],
    *,
    source_dir: Path,
    chunk_index: int | None = None,
    chunk_count: int | None = None,
    continued_note: str | None = None,
) -> str:
    n = len(records)
    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    if chunk_index is not None and chunk_count is not None:
        title = f"# Combined YouTube transcripts (chunk {chunk_index}/{chunk_count})"
    else:
        title = "# Combined YouTube transcripts"
    lines = [
        title,
        "",
        f"{n} video(s) from `{source_dir}` — generated {generated}.",
        "",
    ]
    if continued_note:
        lines.append(continued_note)
        lines.append("")
    lines.extend(["## Contents", ""])
    for i, rec in enumerate(records, 1):
        date = rec.get("upload_date") or "unknown date"
        channel = rec.get("channel") or "unknown"
        title_s = rec.get("title") or rec["id"]
        extra = rec.get("_chunk_part_label") or ""
        lines.append(f"{i}. {date} — {channel} — {title_s} (`{rec['id']}`){extra}")
    lines.append("")
    return "\n".join(lines)


def render_combined_video(
    rec: dict[str, Any],
    *,
    part: int | None = None,
    parts: int | None = None,
    transcript_override: str | None = None,
    body: str = "full",
) -> str:
    title = rec.get("title") or rec["id"]
    if part is not None and parts is not None and parts > 1:
        if part == 1:
            heading = f"# {title} (part {part}/{parts})"
        else:
            heading = f"# {title} (continued, part {part}/{parts})"
    else:
        heading = f"# {title}"
    lines = ["---", "", heading, ""]
    meta_bits = [
        f"**Channel:** {rec.get('channel') or 'unknown'}",
        f"**Uploaded:** {rec.get('upload_date') or 'unknown'}",
        f"**Duration:** {rec.get('duration') or 'unknown'}",
        f"**URL:** {rec.get('url')}",
        f"**ID:** {rec['id']}",
    ]
    if rec.get("captions"):
        lang = rec.get("caption_lang") or ""
        cap = rec["captions"] if not lang else f"{rec['captions']} ({lang})"
        meta_bits.append(f"**Captions:** {cap}")
    if rec.get("view_count") is not None:
        meta_bits.append(f"**Views:** {rec['view_count']}")
    lines.append("  \n".join(meta_bits))
    lines.append("")
    body_mode = (body or "full").strip().lower()
    if body_mode not in {"full", "transcript"}:
        raise SystemExit("--body must be 'transcript' or 'full'")
    include_front = body_mode != "transcript" and not (
        part is not None and parts is not None and part > 1
    )
    if include_front and rec.get("tags"):
        lines.append("**Tags:** " + ", ".join(str(t) for t in rec["tags"]))
        lines.append("")
    if include_front and rec.get("description"):
        lines.append("## Description")
        lines.append("")
        lines.append(format_description(rec["description"]))
        lines.append("")
    if include_front and rec.get("chapters"):
        lines.append("## Chapters")
        lines.append("")
        for ch in rec["chapters"]:
            lines.append(_chapter_toc_line(ch, rec.get("id") or rec.get("video_id") or ""))
        lines.append("")
    if part is not None and parts is not None and part > 1:
        lines.append("## Transcript (continued)")
    else:
        lines.append("## Transcript")
    lines.append("")
    body = transcript_override if transcript_override is not None else (rec.get("transcript") or "")
    lines.append(body.rstrip())
    lines.append("")
    return "\n".join(lines)


def chunk_dest_path(dest: Path, index: int, width: int = 3) -> Path:
    return dest.with_name(f"{dest.stem}_{index:0{width}d}{dest.suffix or '.md'}")


def chunk_manifest_path(dest: Path) -> Path:
    return dest.with_name(f"{dest.stem}_manifest.json")


def pack_combine_chunks(
    records: list[dict[str, Any]],
    *,
    source_dir: Path,
    char_limit: int | None = None,
    word_limit: int | None = None,
    body: str = "full",
) -> list[dict[str, Any]]:
    """Pack videos into chunks. Never split a video unless it exceeds the limit.

    Returns a list of {index, records, sections, overflowed: [(id, part)]}.
    `records` on each chunk are stub dicts with `_chunk_part_label` for the TOC;
    `sections` is a list of (rec, markdown, part, parts).
    """
    limit = chunk_limit_value(char_limit=char_limit, word_limit=word_limit)

    def measure(text: str) -> int:
        return chunk_measure(text, char_limit=char_limit, word_limit=word_limit)

    # We'll render final preambles after we know chunk count; pack by
    # estimating a modest preamble budget so we stay close to the limit.
    preamble_budget = measure(
        render_combined_preamble(records[:1], source_dir=source_dir, chunk_index=1, chunk_count=9)
    ) + 80

    def video_parts(rec: dict[str, Any]) -> list[tuple[int, int, str]]:
        """List of (part, parts_placeholder, section_md) — parts fixed later if split."""
        full = render_combined_video(rec, body=body)
        if measure(full) + preamble_budget <= limit:
            return [(1, 1, full)]
        # Must split at paragraph boundaries. Description/chapters stay on part 1.
        paras = split_paragraphs(rec.get("transcript") or "")
        if not paras:
            return [(1, 1, full)]  # oversized metadata-only; can't split further
        groups: list[list[str]] = []
        current: list[str] = []

        def flush() -> None:
            nonlocal current
            if current:
                groups.append(current)
                current = []

        # Try packing paragraphs into groups that fit with the matching header.
        # We don't yet know parts; assume a 2-digit part label in the heading.
        def section_for(part: int, parts: int, group: list[str]) -> str:
            return render_combined_video(
                rec,
                part=part,
                parts=parts,
                transcript_override="\n\n".join(group),
                body=body,
            )

        # First pass: pack assuming many parts (worst-case heading length).
        guess_parts = max(2, len(paras))
        for para in paras:
            trial = current + [para]
            # part 1 includes description, later parts don't — use part=2 as a
            # conservative size for later groups, part=1 for the first group.
            part_guess = 1 if not groups else 2
            text = section_for(part_guess, guess_parts, trial)
            if current and measure(text) + preamble_budget > limit:
                flush()
                current = [para]
                text = section_for(2 if groups else 1, guess_parts, current)
                if measure(text) + preamble_budget > limit:
                    # Single paragraph exceeds the limit; it gets its own chunk.
                    flush()
                    continue
            else:
                current = trial
        flush()
        if not groups:
            return [(1, 1, full)]
        n = len(groups)
        return [
            (i, n, section_for(i, n, group)) for i, group in enumerate(groups, 1)
        ]

    # Flatten into a work list, then greedy-pack into chunks.
    work: list[tuple[dict[str, Any], int, int, str]] = []
    overflowed: list[str] = []
    for rec in records:
        parts = video_parts(rec)
        if parts and parts[0][1] > 1:
            overflowed.append(rec["id"])
        for part, nparts, md in parts:
            work.append((rec, part, nparts, md))

    packed: list[list[tuple[dict[str, Any], int, int, str]]] = []
    cur: list[tuple[dict[str, Any], int, int, str]] = []
    cur_size = 0

    def cur_measure() -> int:
        # Approximate final file size: preamble for these recs + sections.
        recs_for_toc = [w[0] for w in cur]
        pre = render_combined_preamble(
            recs_for_toc, source_dir=source_dir, chunk_index=1, chunk_count=9
        )
        body = "\n".join(w[3] for w in cur)
        return measure(pre + body)

    for item in work:
        rec, part, nparts, md = item
        if not cur:
            cur = [item]
            continue
        trial = cur + [item]
        recs_for_toc = [w[0] for w in trial]
        pre = render_combined_preamble(
            recs_for_toc, source_dir=source_dir, chunk_index=1, chunk_count=9
        )
        body = "\n".join(w[3] for w in trial)
        if measure(pre + body) > limit:
            packed.append(cur)
            cur = [item]
        else:
            cur = trial
    if cur:
        packed.append(cur)

    chunks: list[dict[str, Any]] = []
    nchunks = len(packed) or 1
    for i, items in enumerate(packed, 1):
        toc_recs: list[dict[str, Any]] = []
        sections: list[tuple[dict[str, Any], str, int, int]] = []
        seen_toc: set[tuple[str, int]] = set()
        for rec, part, nparts, md in items:
            key = (rec["id"], part)
            if key not in seen_toc:
                stub = dict(rec)
                if nparts > 1:
                    stub["_chunk_part_label"] = f" — part {part}/{nparts}"
                toc_recs.append(stub)
                seen_toc.add(key)
            sections.append((rec, md, part, nparts))
        chunks.append(
            {
                "index": i,
                "count": nchunks,
                "toc_records": toc_recs,
                "sections": sections,
                "overflowed": [rec["id"] for rec, _md, part, nparts in sections if nparts > 1],
            }
        )
    return chunks


def render_chunk_markdown(
    chunk: dict[str, Any],
    *,
    source_dir: Path,
) -> str:
    pre = render_combined_preamble(
        chunk["toc_records"],
        source_dir=source_dir,
        chunk_index=chunk["index"],
        chunk_count=chunk["count"],
    )
    body = "\n".join(md for _rec, md, _p, _n in chunk["sections"])
    return pre + body.rstrip() + "\n"


def build_chunk_manifest(
    chunks: list[dict[str, Any]],
    dest_paths: list[Path],
    *,
    source_dir: Path,
    char_limit: int | None,
    word_limit: int | None,
    texts: list[str],
) -> dict[str, Any]:
    out_chunks = []
    for chunk, path, text in zip(chunks, dest_paths, texts):
        videos = []
        for rec, _md, part, parts in chunk["sections"]:
            videos.append(
                {
                    "id": rec["id"],
                    "title": rec.get("title") or "",
                    "channel": rec.get("channel") or "",
                    "upload_date": rec.get("upload_date") or "",
                    "part": part,
                    "parts": parts,
                }
            )
        entry = {
            "file": path.name,
            "chars": len(text),
            "words": count_words(text),
            "videos": videos,
        }
        out_chunks.append(entry)
    return {
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "source": str(source_dir),
        "chunk_chars": char_limit,
        "chunk_words": word_limit,
        "chunk_count": len(out_chunks),
        "chunks": out_chunks,
    }




# ---------------------------------------------------------------------------
# Search: merge overlapping context windows in the same paragraph
# ---------------------------------------------------------------------------

def merge_match_spans(
    spans: list[tuple[int, int]],
    *,
    text_len: int,
    context: int,
    paragraph_of: list[int] | None = None,
) -> list[list[tuple[int, int]]]:
    """Group (start, end) matches whose context windows overlap, same paragraph.

    `paragraph_of[i]` is the paragraph-start offset of spans[i]. Groups never
    cross a paragraph boundary. Returns groups in input (sorted) order.
    """
    if not spans:
        return []
    items = list(zip(spans, paragraph_of or [0] * len(spans)))
    items.sort(key=lambda it: (it[1], it[0][0], it[0][1]))
    groups: list[list[tuple[int, int]]] = []
    cur: list[tuple[int, int]] = []
    cur_para: int | None = None
    cur_win = (0, 0)

    def window(s: int, e: int) -> tuple[int, int]:
        return (max(0, s - context), min(text_len, e + context))

    for (s, e), para in items:
        win = window(s, e)
        if cur and cur_para == para and win[0] <= cur_win[1] and cur_win[0] <= win[1]:
            cur.append((s, e))
            cur_win = (min(cur_win[0], win[0]), max(cur_win[1], win[1]))
        else:
            if cur:
                groups.append(cur)
            cur = [(s, e)]
            cur_para = para
            cur_win = win
    if cur:
        groups.append(cur)
    return groups


def snippet_around_spans(text: str, spans: list[tuple[int, int]], width: int) -> str:
    """Context window around a merged group; each original match is >>marked<<."""
    if not spans:
        return ""
    start = min(s for s, _e in spans)
    end = max(e for _s, e in spans)
    a = max(0, start - width)
    b = min(len(text), end + width)
    pieces: list[str] = []
    pos = a
    for s, e in sorted(spans):
        s = max(s, a)
        e = min(e, b)
        if e <= pos:
            continue
        if s < pos:
            s = pos
        pieces.append(text[pos:s])
        pieces.append(">>")
        pieces.append(text[s:e])
        pieces.append("<<")
        pos = e
    pieces.append(text[pos:b])

    def squash(s: str) -> str:
        return re.sub(r"\s+", " ", s)

    body = squash("".join(pieces)).strip()
    if a > 0:
        body = "…" + body.lstrip()
    if b < len(text):
        body = body.rstrip() + "…"
    return body


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------

def parse_ytdlp_version(version: str) -> datetime | None:
    m = re.match(r"(\d{4})\.(\d{1,2})\.(\d{1,2})", str(version).strip())
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def ytdlp_version_status(version: str, *, now: datetime | None = None) -> tuple[str, str]:
    """Return (level, message). level is ok, warn, or fail."""
    now = now or datetime.now()
    parsed = parse_ytdlp_version(version)
    minimum = parse_ytdlp_version(YTDLP_MIN_VERSION)
    if parsed is None:
        return "warn", f"{version} (could not parse; pip install -U yt-dlp)"
    if minimum and parsed < minimum:
        return (
            "warn",
            f"{version} is older than the required {YTDLP_MIN_VERSION}; "
            "YouTube breaks old yt-dlp. pip install -U yt-dlp",
        )
    age = now - parsed
    if age > timedelta(days=YTDLP_STALE_DAYS):
        return (
            "warn",
            f"{version} is {age.days} days old; YouTube breaks old yt-dlp. "
            "pip install -U yt-dlp",
        )
    return "ok", version


def build_doctor_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="yt_transcripts.py doctor",
        description=(
            "Check the local environment: Python, yt-dlp, ffmpeg, "
            "faster-whisper, config file, and output-dir write access."
        ),
    )
    p.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output directory to test (default: ./transcripts, or config)",
    )
    p.add_argument(
        "--config",
        type=Path,
        help="TOML config file (same search as a download run if omitted)",
    )
    return p


def run_doctor(args: argparse.Namespace, log) -> int:
    rows: list[tuple[str, str, str]] = []  # name, level, detail
    failed = 0
    warned = 0

    def add(name: str, level: str, detail: str) -> None:
        nonlocal failed, warned
        rows.append((name, level, detail))
        if level == "fail":
            failed += 1
        elif level == "warn":
            warned += 1

    py = sys.version.split()[0]
    if sys.version_info < (3, 10):
        add("python", "fail", f"{py}  (need 3.10+)")
    elif sys.version_info < (3, 11):
        add("python", "warn", f"{py}  (3.11+ needed to read a TOML config file)")
    else:
        add("python", "ok", py)

    try:
        import yt_dlp
        ver = getattr(getattr(yt_dlp, "version", None), "__version__", None) or getattr(
            yt_dlp, "__version__", "unknown"
        )
        level, detail = ytdlp_version_status(str(ver))
        add("yt-dlp", level, detail)
    except ImportError:
        add("yt-dlp", "fail", "not installed  (pip install -U yt-dlp)")

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        add("ffmpeg", "ok", ffmpeg)
    else:
        add(
            "ffmpeg",
            "warn",
            "not on PATH  (required for --whisper audio extraction)",
        )

    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        add(
            "faster-whisper",
            "info",
            "not installed  (optional; pip install -r requirements-whisper.txt)",
        )
    else:
        ver = getattr(faster_whisper, "__version__", "present")
        add("faster-whisper", "ok", str(ver))

    cfg_path = getattr(args, "config", None)
    try:
        _cfg, loaded = load_config(cfg_path)
    except SystemExit as exc:
        add("config", "fail", str(exc) or "config error")
        loaded = None
        _cfg = {}
    else:
        if loaded is not None:
            add("config", "ok", str(loaded))
        else:
            add(
                "config",
                "info",
                "none found  (./yt_transcripts.toml or ~/.config/yt_transcripts/)",
            )
    local = local_config_path()
    if local.is_file():
        add("local config", "ok", str(local.resolve()))
    else:
        add(
            "local config",
            "info",
            f"none yet  (first run of download_transcripts.sh will create {local})",
        )

    out_dir = getattr(args, "output", None) or Path("transcripts")
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        probe = out_dir / ".yt_transcripts_doctor"
        probe.write_text("ok\n", encoding="utf-8")
        probe.unlink()
        add("output dir", "ok", f"writable: {out_dir.resolve()}")
    except OSError as exc:
        add("output dir", "fail", f"not writable: {out_dir} ({exc})")

    preferred = out_dir / RAW_DIRNAME
    legacy = out_dir / LEGACY_RAW_DIRNAME
    if preferred.is_dir():
        add("raw dir", "ok", f"{preferred.resolve()}  (using raw/)")
    elif legacy.is_dir():
        add(
            "raw dir",
            "ok",
            f"{legacy.resolve()}  (leftover _raw/; will keep using it until raw/ exists)",
        )
    else:
        add(
            "raw dir",
            "info",
            f"none yet  (--keep-raw will create {preferred})",
        )
    proc = out_dir / PROCESSED_DIRNAME
    if proc.is_dir():
        add("processed dir", "ok", str(proc.resolve()))
    else:
        add("processed dir", "info", f"none yet  (transcripts will go in {proc})")
    try:
        n_md = len(iter_transcript_files(out_dir))
        add(
            "transcripts",
            "ok" if n_md else "info",
            f"{n_md} file(s) under processed/, leftover channel folders, and the output root",
        )
    except OSError as exc:
        add("transcripts", "warn", f"could not scan: {exc}")

    log(f"yt_transcripts doctor {__version__}")
    log("")
    width = max(len(n) for n, _l, _d in rows)
    for name, level, detail in rows:
        log(f"  {name:<{width}}  {level.upper():<7}  {detail}")
    log("")
    if failed:
        log(f"{failed} check(s) failed" + (f", {warned} warning(s)" if warned else "") + ".")
        return 1
    if warned:
        log(f"{warned} warning(s). Ready to run, but see above.")
        return 0
    log("All checks passed.")
    return 0




def with_backoff(
    fn,
    *,
    label: str,
    retries: int,
    base_wait: float,
    log,
    limiter: "SharedRateLimiter | None" = None,
):
    last: BaseException | None = None
    for attempt in range(retries + 1):
        try:
            return fn()
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            last = exc
            status = _http_status(exc)
            # yt-dlp wraps HTTP errors; also look at the message
            is_429 = status == 429 or isinstance(exc, RateLimited)
            is_retryable = is_429 or status in {502, 503, 504}
            if not is_retryable or attempt >= retries:
                if is_429:
                    raise RateLimited(str(exc), _retry_after(exc)) from exc
                raise
            wait = _retry_after(exc)
            if wait is None and isinstance(exc, RateLimited):
                wait = exc.retry_after
            if wait is None:
                wait = base_wait * (2**attempt) + random.uniform(0, 5)
            wait = min(max(wait, 5.0), 600.0)
            log(f"    rate-limited or {status} on {label}; retry {attempt + 1}/{retries} in {wait:.0f}s")
            if limiter is not None:
                limiter.start_cooldown(
                    wait, log, reason=f"{status or '429'} on {label}"
                )
                limiter.wait_turn(log)
            else:
                time.sleep(wait)
    assert last is not None
    raise last


def _limiter_of(args: argparse.Namespace) -> "SharedRateLimiter | None":
    return getattr(args, "_rate_limiter", None)


def iter_input_urls(positional: list[str], url_file: Path | None) -> list[str]:
    urls: list[str] = []
    urls.extend(positional)
    if url_file:
        text = url_file.read_text(encoding="utf-8")
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            urls.append(line)
    # De-dupe, preserve order
    seen: set[str] = set()
    out: list[str] = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


@dataclass
class VideoRef:
    video_id: str
    url: str
    title: str = ""
    source: str = ""
    resolve_error: str | None = None
    from_listing: bool = False
    upload_date: str | None = None  # YYYYMMDD if the listing already has it
    date_early_stop: bool = True  # False when the listing is not newest-first
    known_early_stop: bool = True  # False when implicit --stop-after-known is gated


_YOUTUBE_ID_RE = re.compile(
    r"(?:v=|/shorts/|/live/|youtu\.be/|/embed/)([\w-]{11})"
)


def youtube_id_from_url(url: str) -> str | None:
    text = url.strip()
    if re.fullmatch(r"[\w-]{11}", text):
        return text
    m = _YOUTUBE_ID_RE.search(text)
    return m.group(1) if m else None


def _video_url(video_id: str, fallback: str | None = None) -> str:
    if video_id and re.fullmatch(r"[\w-]{11}", video_id):
        return f"https://www.youtube.com/watch?v={video_id}"
    return fallback or video_id


# --- v7 helpers (spliced into yt_transcripts.py) ---

DEFAULT_JOPLIN_URL = "http://127.0.0.1:41184"
JOPLIN_PUSHED_FILENAME = "joplin_pushed.json"
SYNC_LOG_FILENAME = "sync_log.md"
SYNC_LOCK_FILENAME = ".yt_transcripts_sync.lock"


@dataclass
class WatchSource:
    url: str
    name: str = ""
    limit: int | None = None
    date_after: str | None = None
    notebook: str | None = None
    tags: list[str] = field(default_factory=list)
    whisper: bool | None = None
    whisper_model: str | None = None
    stop_after_known: int | None = None
    channel_id: str | None = None

    def label(self) -> str:
        return self.name or self.url


def parse_watch_tags(val: Any) -> list[str]:
    if val is None or val is False:
        return []
    if isinstance(val, str):
        return [t.strip() for t in val.split(",") if t.strip()]
    if isinstance(val, (list, tuple)):
        out: list[str] = []
        for item in val:
            out.extend(parse_watch_tags(item))
        return out
    return [str(val).strip()] if str(val).strip() else []


def parse_watch_entry(raw: dict[str, Any] | str) -> WatchSource | None:
    if isinstance(raw, str):
        url = raw.strip()
        return WatchSource(url=url) if url and not url.startswith("#") else None
    if not isinstance(raw, dict):
        return None
    data = {normalize_config_key(str(k)): v for k, v in raw.items()}
    url = str(data.get("url") or data.get("source") or "").strip()
    if not url:
        return None
    limit = data.get("limit")
    date_after = data.get("date_after")
    if date_after is not None:
        date_after = str(date_after)
        if ymd(date_after):
            date_after = ymd(date_after)
    tags = parse_watch_tags(data.get("tag") or data.get("tags"))
    whisper = data.get("whisper")
    if whisper is not None and not isinstance(whisper, bool):
        raise SystemExit("[[watch]] whisper must be true or false")
    sak = data.get("stop_after_known")
    return WatchSource(
        url=url,
        name=str(data.get("name") or "").strip(),
        limit=int(limit) if limit is not None else None,
        date_after=date_after,
        notebook=(str(data["notebook"]).strip() if data.get("notebook") else None),
        tags=tags,
        whisper=whisper,
        whisper_model=(str(data["whisper_model"]) if data.get("whisper_model") else None),
        stop_after_known=int(sak) if sak is not None else None,
        channel_id=(
            extract_channel_id(str(data.get("channel_id") or data.get("channelid") or ""))
            or extract_channel_id(url)
        ),
    )


def parse_watch_tables(raw: Any) -> list[WatchSource]:
    if not raw:
        return []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        raise SystemExit("config [[watch]] must be an array of tables")
    out: list[WatchSource] = []
    for item in raw:
        src = parse_watch_entry(item)
        if src:
            out.append(src)
    return out


def parse_watchlist_file(path: Path) -> list[WatchSource]:
    text = path.read_text(encoding="utf-8")
    stripped = text.lstrip()
    if path.suffix.lower() in {".toml", ".tml"} or stripped.startswith("[[watch]]"):
        try:
            import tomllib
        except ImportError:
            raise SystemExit(
                f"Reading {path} requires Python 3.11+ (tomllib)."
            )
        data = tomllib.loads(text)
        return parse_watch_tables(data.get("watch") if isinstance(data, dict) else None)
    out: list[WatchSource] = []
    pending_name = ""
    pending_id = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            meta = line[1:].strip()
            if ":" in meta:
                key, _, val = meta.partition(":")
                key = normalize_config_key(key)
                val = val.strip()
                if key == "name" and val:
                    pending_name = val
                elif key in {"channel_id", "channelid"} and val:
                    pending_id = extract_channel_id(val) or val
            continue
        src = parse_watch_entry(line)
        if src:
            if pending_name and not src.name:
                src.name = pending_name
            if pending_id and not src.channel_id:
                src.channel_id = pending_id
            if not src.channel_id:
                src.channel_id = extract_channel_id(src.url)
            out.append(src)
            pending_name = ""
            pending_id = None
    return out


def load_watch_sources(
    args: argparse.Namespace,
    config: dict[str, Any],
) -> list[WatchSource]:
    """CLI --watchlist, else config [[watch]], else ./watchlist.txt or {output}/watchlist.txt."""
    explicit = getattr(args, "watchlist", None)
    if explicit is not None:
        path = Path(explicit)
        if not path.is_file():
            raise SystemExit(f"watchlist not found: {path}")
        return parse_watchlist_file(path)
    from_cfg = parse_watch_tables((config or {}).get("watch"))
    if from_cfg:
        return from_cfg
    candidates = [
        Path.cwd() / "watchlist.toml",
        Path.cwd() / "watchlist.txt",
    ]
    out_dir = getattr(args, "output", None)
    if out_dir:
        candidates.extend(
            [Path(out_dir) / "watchlist.toml", Path(out_dir) / "watchlist.txt"]
        )
    for path in candidates:
        if path.is_file():
            return parse_watchlist_file(path)
    return []


class RunLock:
    """Exclusive file lock (fcntl) so overlapping sync runs exit immediately."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh: Any = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("a+")
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None
            return False
        self._fh.seek(0)
        self._fh.truncate()
        self._fh.write(f"{os.getpid()}\n")
        self._fh.flush()
        return True

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self._fh.close()
        except OSError:
            pass
        self._fh = None


def format_sync_log_entry(
    started: datetime,
    results: list[dict[str, Any]],
    *,
    search_groups: list[dict[str, Any]] | None = None,
    doctor: tuple[str, str] | None = None,
) -> str:
    """One Markdown section for a sync run (appended to sync_log.md)."""
    stamp = started.strftime("%Y-%m-%d %H:%M")
    lines = [f"## {stamp}", "", "| Source | New | Skipped | Failed | Notes |", "| --- | ---: | ---: | ---: | --- |"]
    for row in results:
        notes = row.get("notes") or ""
        lines.append(
            f"| {row['label']} | {row['saved']} | {row['skipped']} | {row['failed']} | {notes} |"
        )
    lines.append("")
    if doctor:
        lines.append(f"- yt-dlp: {doctor[0]} — {doctor[1]}")
        lines.append("")
    for row in results:
        items = row.get("saved_items") or []
        if not items:
            continue
        lines.append(f"- **{row['label']}**: {len(items)} new")
        for it in items:
            title = it.get("title") or it.get("id")
            date = it.get("date") or ""
            prefix = f"{date} — " if date else ""
            lines.append(f"  - {prefix}{title} [`{it['id']}`]({it.get('url') or _video_url(it['id'])})")
        lines.append("")
    if search_groups:
        lines.append("### Saved searches")
        lines.append("")
        for group in search_groups:
            hits = group.get("hits") or []
            lines.append(
                f"- **{group.get('name') or group.get('query')}** "
                f"(`{group.get('query') or ''}`): {len(hits)} hit(s)"
            )
            for hit in hits[:15]:
                snippet = re.sub(r"\s+", " ", getattr(hit, "snippet", "") or "").strip()
                if len(snippet) > 160:
                    snippet = snippet[:157] + "…"
                title = getattr(hit, "title", None) or getattr(hit, "video_id", "")
                vid = getattr(hit, "video_id", "")
                url = getattr(hit, "url", "") or _video_url(vid)
                extra = f" — {snippet}" if snippet else ""
                lines.append(f"  - {title} [`{vid}`]({url}){extra}")
            if len(hits) > 15:
                lines.append(f"  - … +{len(hits) - 15} more")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n\n"


def append_sync_log(path: Path, entry: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = "# Sync log\n\n"
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    if not existing.strip():
        existing = header
    elif not existing.startswith("#"):
        existing = header + existing
    atomic_write(path, existing.rstrip() + "\n\n" + entry.lstrip())


# --- v8 helpers ---

DEFAULT_NTFY_SERVER = "https://ntfy.sh"
NTFY_MAX_BYTES = 4000
SYNC_STATE_FILENAME = "sync_state.json"
CHANNEL_ID_RE = re.compile(r"(UC[\w-]{22})")


@dataclass
class SavedSearch:
    name: str
    query: str
    regex: bool = False
    channel: str | None = None
    case_sensitive: bool = False


@dataclass
class NtfyConfig:
    topic: str
    server: str = DEFAULT_NTFY_SERVER
    token: str = ""


def extract_channel_id(text: str | None) -> str | None:
    """Pull a UC… channel id from a URL, feed, or bare id."""
    if not text:
        return None
    raw = str(text).strip()
    if re.fullmatch(r"UC[\w-]{22}", raw):
        return raw
    # feeds/videos.xml?channel_id=UC… or /channel/UC…
    parsed = urlparse(raw)
    qs = parse_qs(parsed.query)
    for key in ("channel_id", "channelId", "channel"):
        vals = qs.get(key) or []
        if vals and re.fullmatch(r"UC[\w-]{22}", vals[0].strip()):
            return vals[0].strip()
    m = re.search(r"(?:/channel/|channel_id=)(UC[\w-]{22})", raw)
    if m:
        return m.group(1)
    m = CHANNEL_ID_RE.search(raw)
    return m.group(1) if m else None


def channel_videos_url(channel_id: str) -> str:
    return f"https://www.youtube.com/channel/{channel_id}/videos"


def watch_dedupe_key(src: "WatchSource") -> str:
    cid = src.channel_id or extract_channel_id(src.url)
    if cid:
        return f"id:{cid}"
    url = (src.url or "").strip().rstrip("/").lower()
    url = re.sub(r"^https?://(www\.)?youtube\.com", "https://www.youtube.com", url)
    return f"url:{url}"


def parse_saved_searches(raw: Any) -> list[SavedSearch]:
    if not raw:
        return []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        raise SystemExit("config [[saved-search]] must be an array of tables")
    out: list[SavedSearch] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        data = {normalize_config_key(str(k)): v for k, v in item.items()}
        query = str(data.get("query") or "").strip()
        if not query:
            continue
        name = str(data.get("name") or query).strip()
        channel = data.get("channel")
        out.append(
            SavedSearch(
                name=name,
                query=query,
                regex=bool(data.get("regex", False)),
                channel=(str(channel).strip() if channel else None),
                case_sensitive=bool(data.get("case_sensitive", False)),
            )
        )
    return out


def run_saved_searches(
    records: list[dict[str, Any]],
    searches: list[SavedSearch],
    out_dir: Path,
    *,
    context: int = 80,
    max_hits: int | None = 50,
) -> list[dict[str, Any]]:
    """Run each saved search against `records` (typically newly saved videos)."""
    groups: list[dict[str, Any]] = []
    for ss in searches:
        recs = [
            r
            for r in records
            if record_passes_filters(r, channel=ss.channel)
        ]
        pattern = compile_search_query(
            ss.query, regex=ss.regex, case_sensitive=ss.case_sensitive
        )
        hits = search_records(
            recs,
            pattern,
            out_dir,
            context=context,
            case_sensitive=ss.case_sensitive,
            max_hits=max_hits,
        )
        groups.append({"name": ss.name, "query": ss.query, "hits": hits})
    return groups


def load_sync_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_sync_state(
    path: Path,
    *,
    started: datetime,
    video_ids: list[str],
) -> None:
    atomic_write(
        path,
        json.dumps(
            {
                "last_sync": started.isoformat(timespec="seconds"),
                "video_ids": list(video_ids),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )


def resolve_ntfy_config(
    args: argparse.Namespace | None = None,
    config: dict[str, Any] | None = None,
) -> NtfyConfig | None:
    """Return an ntfy config if notifications are enabled (topic set, not disabled)."""
    config = config or {}
    enabled = None
    if args is not None and getattr(args, "ntfy", None) is not None:
        enabled = bool(args.ntfy)
    elif "ntfy" in config:
        enabled = bool(config.get("ntfy"))
    topic = ""
    if args is not None:
        topic = str(getattr(args, "ntfy_topic", None) or "")
    topic = topic or os.environ.get("NTFY_TOPIC") or str(config.get("ntfy_topic") or "")
    topic = topic.strip().lstrip("/")
    if enabled is False:
        return None
    if not topic:
        return None
    server = ""
    if args is not None:
        server = str(getattr(args, "ntfy_server", None) or "")
    server = (
        server
        or os.environ.get("NTFY_SERVER")
        or os.environ.get("NTFY_URL")
        or str(config.get("ntfy_server") or "")
        or DEFAULT_NTFY_SERVER
    )
    token = ""
    if args is not None:
        token = str(getattr(args, "ntfy_token", None) or "")
    token = token or os.environ.get("NTFY_TOKEN") or str(config.get("ntfy_token") or "")
    return NtfyConfig(topic=topic, server=str(server).rstrip("/"), token=str(token).strip())


def truncate_ntfy_message(text: str, limit: int = NTFY_MAX_BYTES) -> str:
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    cut = text
    while len(cut.encode("utf-8")) > limit - 15 and cut:
        cut = cut[:-1]
    return cut.rstrip() + "\n…"


def format_ntfy_sync(
    results: list[dict[str, Any]],
    *,
    search_groups: list[dict[str, Any]] | None = None,
    doctor: tuple[str, str] | None = None,
    max_titles: int = 8,
) -> tuple[str, str, str] | None:
    """Build (title, body, tags) for a sync notification, or None to skip sending."""
    n_new = sum(int(r.get("saved") or 0) for r in results)
    n_fail = sum(1 for r in results if r.get("failed") or r.get("rc") == 1)
    doctor_level = doctor[0] if doctor else None
    if n_new == 0 and n_fail == 0 and doctor_level not in {"warn", "fail"}:
        return None
    if doctor_level == "fail" and n_new == 0 and n_fail == 0:
        title = "yt-transcripts: yt-dlp check failed"
        tags = "x"
    elif n_fail and n_new:
        title = f"yt-transcripts: {n_new} new, {n_fail} failed"
        tags = "warning"
    elif n_fail:
        title = f"yt-transcripts: {n_fail} source(s) failed"
        tags = "warning"
    elif n_new:
        title = f"yt-transcripts: {n_new} new video(s)"
        tags = "white_check_mark"
    else:
        title = "yt-transcripts: yt-dlp is stale"
        tags = "warning"
    lines: list[str] = []
    if doctor and doctor_level in {"warn", "fail"}:
        lines.append(f"yt-dlp: {doctor[1]}")
        lines.append("")
    titles: list[str] = []
    for row in results:
        for it in row.get("saved_items") or []:
            titles.append(f"- {it.get('title') or it.get('id')} [{it.get('id')}]")
        if row.get("failed") or row.get("rc") == 1:
            lines.append(f"! {row.get('label')}: {row.get('notes') or 'errors'}")
    if titles:
        shown = titles[:max_titles]
        lines.extend(shown)
        if len(titles) > max_titles:
            lines.append(f"  … +{len(titles) - max_titles} more")
    if search_groups:
        any_hits = [g for g in search_groups if g.get("hits")]
        if any_hits:
            lines.append("")
            lines.append("Saved searches:")
            for g in any_hits:
                hits = g["hits"]
                lines.append(f"- {g['name']}: {len(hits)} hit(s)")
                for hit in hits[:5]:
                    snip = re.sub(r"\s+", " ", getattr(hit, "snippet", "") or "").strip()
                    if len(snip) > 120:
                        snip = snip[:117] + "…"
                    label = getattr(hit, "title", None) or getattr(hit, "video_id", "")
                    lines.append(f"  {label}: {snip}" if snip else f"  {label}")
                if len(hits) > 5:
                    lines.append(f"  … +{len(hits) - 5} more")
    body = truncate_ntfy_message("\n".join(lines).strip() or title)
    return title, body, tags


class NtfyError(RuntimeError):
    """Publishing to ntfy failed."""


def ntfy_publish(
    cfg: NtfyConfig,
    *,
    title: str,
    message: str,
    tags: str | None = None,
    priority: str | None = None,
    opener=None,
    timeout: float = 15.0,
) -> None:
    """POST a plain-text message to {server}/{topic} (official ntfy HTTP API)."""
    url = cfg.server.rstrip("/") + "/" + cfg.topic.lstrip("/")
    headers = {
        "Title": title,
        "Content-Type": "text/plain; charset=utf-8",
    }
    if cfg.token:
        headers["Authorization"] = f"Bearer {cfg.token}"
    if tags:
        headers["Tags"] = tags
    if priority:
        headers["Priority"] = priority
    body = truncate_ntfy_message(message).encode("utf-8")
    req = Request(url, data=body, method="POST", headers=headers)
    open_fn = opener or urlopen
    try:
        with open_fn(req, timeout=timeout) as resp:
            resp.read()
    except UrllibHTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        raise NtfyError(f"ntfy POST {url}: HTTP {exc.code} {detail[:200]}") from exc
    except OSError as exc:
        raise NtfyError(f"cannot reach ntfy at {url} ({exc})") from exc


def maybe_notify_sync(
    args: argparse.Namespace,
    config: dict[str, Any],
    log,
    results: list[dict[str, Any]],
    *,
    search_groups: list[dict[str, Any]] | None = None,
    doctor: tuple[str, str] | None = None,
) -> None:
    cfg = resolve_ntfy_config(args, config)
    if cfg is None:
        return
    payload = format_ntfy_sync(results, search_groups=search_groups, doctor=doctor)
    if payload is None:
        return
    title, message, tags = payload
    priority = "high" if (tags in {"warning", "x"} or (doctor and doctor[0] == "fail")) else None
    try:
        ntfy_publish(cfg, title=title, message=message, tags=tags, priority=priority)
        log(f"ntfy: sent to {cfg.server}/{cfg.topic}")
    except NtfyError as exc:
        log(f"  notice: ntfy failed: {exc}")


# --- subscription import (Takeout CSV + OPML) ---

def _norm_csv_header(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def parse_subscriptions_csv(text: str) -> list["WatchSource"]:
    """Google Takeout / Data Portability subscriptions.csv.

    Official columns (order is stable even when header labels are localized):
    Channel ID, Channel URL, Channel Title.
    """
    sample = text.lstrip("\ufeff")
    reader = csv.reader(sample.splitlines())
    rows = list(reader)
    if not rows:
        return []
    header = [_norm_csv_header(c) for c in rows[0]]
    idx_id = idx_url = idx_title = None
    aliases = {
        "id": {"channelid", "channel_id", "id"},
        "url": {"channelurl", "channel_url", "url", "channeluri"},
        "title": {"channeltitle", "channel_title", "title", "name", "channelname"},
    }
    for i, h in enumerate(header):
        if h in aliases["id"] and idx_id is None:
            idx_id = i
        elif h in aliases["url"] and idx_url is None:
            idx_url = i
        elif h in aliases["title"] and idx_title is None:
            idx_title = i
    # Locale-unknown headers: official order is ID, URL, Title
    if idx_id is None and idx_url is None and len(header) >= 3:
        idx_id, idx_url, idx_title = 0, 1, 2
        rows = rows[1:]  # still skip header row
    else:
        rows = rows[1:]
        if idx_id is None:
            idx_id = 0
        if idx_url is None:
            idx_url = 1 if len(header) > 1 else 0
        if idx_title is None:
            idx_title = 2 if len(header) > 2 else idx_url
    out: list[WatchSource] = []
    for row in rows:
        if not row or all(not (c or "").strip() for c in row):
            continue
        def col(i: int | None) -> str:
            if i is None or i >= len(row):
                return ""
            return (row[i] or "").strip()
        cid = extract_channel_id(col(idx_id)) or extract_channel_id(col(idx_url))
        url = col(idx_url)
        title = col(idx_title)
        if cid:
            url = channel_videos_url(cid)
        elif not url:
            continue
        out.append(WatchSource(url=url, name=title, channel_id=cid))
    return out


def parse_subscriptions_opml(text: str) -> list["WatchSource"]:
    """YouTube / NewPipe OPML: outline xmlUrl=…/feeds/videos.xml?channel_id=UC…"""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise SystemExit(f"invalid OPML: {exc}") from exc
    out: list[WatchSource] = []
    for node in root.iter():
        tag = node.tag.split("}", 1)[-1].lower()
        if tag != "outline":
            continue
        xml_url = (
            node.attrib.get("xmlUrl")
            or node.attrib.get("xmlurl")
            or node.attrib.get("url")
            or ""
        )
        html_url = node.attrib.get("htmlUrl") or node.attrib.get("htmlurl") or ""
        title = (
            node.attrib.get("title")
            or node.attrib.get("text")
            or node.attrib.get("name")
            or ""
        ).strip()
        cid = extract_channel_id(xml_url) or extract_channel_id(html_url)
        if not cid and not html_url and not xml_url:
            continue  # folder outline
        if not cid and not (html_url or xml_url):
            continue
        url = channel_videos_url(cid) if cid else (html_url or xml_url)
        # Skip non-YouTube outlines that have no channel id
        blob = f"{xml_url} {html_url}"
        if not cid and "youtube" not in blob.lower():
            continue
        out.append(WatchSource(url=url, name=title, channel_id=cid))
    return out


def read_import_payload(path: Path) -> tuple[str, str]:
    """Return (text, kind) where kind is csv or opml. Accepts a zip or a Takeout folder."""
    if path.is_dir():
        matches = list(path.rglob("subscriptions.csv"))
        if not matches:
            raise SystemExit(f"no subscriptions.csv under {path}")
        path = matches[0]
    if path.is_file() and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            names = [
                n
                for n in zf.namelist()
                if n.replace("\\", "/").lower().endswith("subscriptions.csv")
                or n.lower().endswith((".opml", ".xml"))
            ]
            csvs = [n for n in names if n.replace("\\", "/").lower().endswith("subscriptions.csv")]
            pick = csvs[0] if csvs else (names[0] if names else None)
            if not pick:
                raise SystemExit(f"no subscriptions.csv or OPML in zip {path}")
            text = zf.read(pick).decode("utf-8-sig")
            kind = "csv" if pick.lower().endswith(".csv") else "opml"
            return text, kind
    if not path.is_file():
        raise SystemExit(f"import file not found: {path}")
    text = path.read_text(encoding="utf-8-sig")
    suf = path.suffix.lower()
    stripped = text.lstrip()
    if suf in {".opml", ".xml"} or stripped.startswith("<?xml") or "<opml" in stripped[:300].lower():
        return text, "opml"
    return text, "csv"


def parse_subscription_file(path: Path) -> list["WatchSource"]:
    text, kind = read_import_payload(path)
    if kind == "opml":
        return parse_subscriptions_opml(text)
    return parse_subscriptions_csv(text)


def merge_watch_sources(
    existing: list["WatchSource"],
    incoming: list["WatchSource"],
) -> tuple[list["WatchSource"], int, int]:
    """Merge incoming into existing, deduping by channel id (else URL). Returns (all, added, skipped)."""
    by_key: dict[str, WatchSource] = {}
    order: list[str] = []
    for src in existing:
        # fill channel_id from url when missing
        if not src.channel_id:
            src.channel_id = extract_channel_id(src.url)
        key = watch_dedupe_key(src)
        if key not in by_key:
            by_key[key] = src
            order.append(key)
    added = 0
    skipped = 0
    for src in incoming:
        if not src.channel_id:
            src.channel_id = extract_channel_id(src.url)
        key = watch_dedupe_key(src)
        if key in by_key:
            cur = by_key[key]
            if src.name and not cur.name:
                cur.name = src.name
            if src.channel_id and not cur.channel_id:
                cur.channel_id = src.channel_id
            skipped += 1
            continue
        by_key[key] = src
        order.append(key)
        added += 1
    return [by_key[k] for k in order], added, skipped


def _toml_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def format_watch_toml(sources: list["WatchSource"]) -> str:
    blocks: list[str] = []
    for src in sources:
        lines = ["[[watch]]", f"url = {_toml_quote(src.url)}"]
        if src.name:
            lines.append(f"name = {_toml_quote(src.name)}")
        if src.channel_id:
            lines.append(f"channel_id = {_toml_quote(src.channel_id)}")
        if src.limit is not None:
            lines.append(f"limit = {int(src.limit)}")
        if src.date_after:
            lines.append(f"date-after = {_toml_quote(src.date_after)}")
        if src.notebook:
            lines.append(f"notebook = {_toml_quote(src.notebook)}")
        if src.tags:
            lines.append(f"tag = {_toml_quote(','.join(src.tags))}")
        if src.whisper is not None:
            lines.append(f"whisper = {'true' if src.whisper else 'false'}")
        if src.whisper_model:
            lines.append(f"whisper-model = {_toml_quote(src.whisper_model)}")
        if src.stop_after_known is not None:
            lines.append(f"stop-after-known = {int(src.stop_after_known)}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def format_watchlist_txt(sources: list["WatchSource"]) -> str:
    lines = ["# yt_transcripts watchlist (one source per entry)", ""]
    for src in sources:
        if src.name:
            lines.append(f"# name: {src.name}")
        if src.channel_id:
            lines.append(f"# channel_id: {src.channel_id}")
        lines.append(src.url)
        lines.append("")
    return "\n".join(lines)


def load_watch_file(path: Path) -> list["WatchSource"]:
    if not path.is_file():
        return []
    return parse_watchlist_file(path)


def write_watch_file(path: Path, sources: list["WatchSource"], *, prefix: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() in {".toml", ".tml"} or (path.name == CONFIG_BASENAME):
        body = format_watch_toml(sources)
        text = (prefix.rstrip() + "\n\n" + body).strip() + "\n" if prefix.strip() else body
        if not text.endswith("\n"):
            text += "\n"
        atomic_write(path, text)
        return
    atomic_write(path, format_watchlist_txt(sources))


def split_toml_prefix(text: str) -> str:
    """Keep the part of a TOML file before the first [[watch]] table."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.strip().startswith("[[watch]]"):
            return "\n".join(lines[:i]).rstrip()
    return text.rstrip()


def resolve_watch_store_path(
    args: argparse.Namespace,
    config: dict[str, Any] | None = None,
    config_path: Path | None = None,
) -> Path:
    dest = getattr(args, "dest", None) or getattr(args, "watchlist", None)
    if dest:
        return Path(dest)
    if config_path and parse_watch_tables((config or {}).get("watch")):
        return Path(config_path)
    candidates = [
        Path.cwd() / "watchlist.toml",
        Path.cwd() / "watchlist.txt",
    ]
    out_dir = getattr(args, "output", None)
    if out_dir:
        candidates.extend(
            [Path(out_dir) / "watchlist.toml", Path(out_dir) / "watchlist.txt"]
        )
    for path in candidates:
        if path.is_file():
            return path
    return Path.cwd() / "watchlist.toml"


def inspect_ytdlp(*, now: datetime | None = None) -> tuple[str, str]:
    """(level, detail) for the installed yt-dlp: ok, warn, or fail."""
    try:
        import yt_dlp
    except ImportError:
        return "fail", "not installed  (pip install -U yt-dlp)"
    ver = getattr(getattr(yt_dlp, "version", None), "__version__", None) or getattr(
        yt_dlp, "__version__", "unknown"
    )
    return ytdlp_version_status(str(ver), now=now)


def joplin_content_hash(title: str, body: str, source_url: str = "") -> str:
    h = hashlib.sha256()
    h.update(title.encode("utf-8"))
    h.update(b"\n")
    h.update(body.encode("utf-8"))
    h.update(b"\n")
    h.update((source_url or "").encode("utf-8"))
    return h.hexdigest()



_QUIET_HIDE_RE = re.compile(
    r"(  skip \(already have |"
    r"  saved  |"
    r"  subs  |"
    r"  would fetch  |"
    r"  fetching metadata|"
    r"    sleeping |"
    r"  whisper \()"
)


def is_quiet_hidden(msg: str) -> bool:
    """Routine per-video lines suppressed by --quiet (errors and notices stay)."""
    return bool(_QUIET_HIDE_RE.search(msg))


def format_run_summary(counts: "Counts") -> list[str]:
    lines = [f"Done. {counts.line()}"]
    items = list(getattr(counts, "saved_items", None) or [])
    if items:
        previews = []
        for it in items[:8]:
            title = it.get("title") or it.get("id")
            previews.append(f"{title} [{it['id']}]")
        extra = f" (+{len(items) - 8} more)" if len(items) > 8 else ""
        lines.append("  new: " + "; ".join(previews) + extra)
    if getattr(counts, "failed", 0):
        lines.append("  (see failures.log for details)")
    return lines


# ---------------------------------------------------------------------------
# Joplin Data API (Web Clipper service, default http://127.0.0.1:41184)
# Official endpoints: GET /ping, /folders, /notes, /tags, /search
# Auth: ?token=  (Web Clipper options, or JOPLIN_TOKEN / config joplin-token)
# Notes use source_url + author properties (not YAML front matter).
# ---------------------------------------------------------------------------

class JoplinAPIError(RuntimeError):
    """The Joplin Data API returned an error or was unreachable."""


class JoplinClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        opener=None,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.opener = opener
        self.timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        params = {"token": self.token}
        if query:
            params.update({k: v for k, v in query.items() if v is not None})
        url = self.base_url + path
        if params:
            url += ("&" if "?" in url else "?") + urlencode(params, safe=":*")
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = Request(url, data=data, method=method.upper(), headers=headers)
        opener = self.opener or urlopen
        try:
            with opener(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except UrllibHTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
            raise JoplinAPIError(f"{method} {path}: HTTP {exc.code} {detail[:300]}") from exc
        except OSError as exc:
            raise JoplinAPIError(
                f"cannot reach Joplin Data API at {self.base_url} ({exc}). "
                "Start the Web Clipper service (Tools → Web Clipper, default port 41184)."
            ) from exc
        if not raw:
            return None
        text = raw.decode("utf-8", errors="replace")
        stripped = text.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return text
        return text

    def ping(self) -> str:
        result = self.request("GET", "/ping")
        return str(result).strip()

    def iter_pages(self, path: str, *, query: dict[str, Any] | None = None) -> Iterator[dict[str, Any]]:
        page = 1
        while True:
            q = dict(query or {})
            q["page"] = page
            q.setdefault("limit", 100)
            result = self.request("GET", path, query=q)
            if isinstance(result, list):
                for item in result:
                    if isinstance(item, dict):
                        yield item
                return
            if not isinstance(result, dict):
                return
            items = result.get("items") or []
            for item in items:
                if isinstance(item, dict):
                    yield item
            if not result.get("has_more"):
                return
            page += 1

    def list_folders(self) -> list[dict[str, Any]]:
        result = self.request("GET", "/folders")
        items: list[Any]
        if isinstance(result, dict):
            items = result.get("items") or result.get("folders") or [result]
        elif isinstance(result, list):
            items = result
        else:
            items = []
        return flatten_joplin_folders(items)

    def find_folder(self, title: str) -> dict[str, Any] | None:
        title_l = title.strip().lower()
        exact = None
        for folder in self.list_folders():
            if (folder.get("title") or "") == title:
                return folder
            if (folder.get("title") or "").lower() == title_l and exact is None:
                exact = folder
        if exact:
            return exact
        # Fallback: /search?query=title&type=folder
        for folder in self.iter_pages("/search", query={"query": title, "type": "folder"}):
            if (folder.get("title") or "").lower() == title_l:
                return folder
        return None

    def ensure_folder(self, title: str) -> str:
        found = self.find_folder(title)
        if found and found.get("id"):
            return str(found["id"])
        created = self.request("POST", "/folders", body={"title": title})
        if not isinstance(created, dict) or not created.get("id"):
            raise JoplinAPIError(f"POST /folders did not return an id: {created!r}")
        return str(created["id"])

    def find_note_by_source_url(self, url: str, video_id: str | None = None) -> dict[str, Any] | None:
        queries = []
        if url:
            queries.append(f"sourceurl:{url}")
        if video_id:
            queries.append(f"sourceurl:*{video_id}*")
        for q in queries:
            for note in self.iter_pages(
                "/search",
                query={"query": q, "fields": "id,title,source_url,parent_id"},
            ):
                src = str(note.get("source_url") or "")
                if url and src == url:
                    return note
                if video_id and video_id in src:
                    return note
        return None

    def create_note(
        self,
        *,
        title: str,
        body: str,
        parent_id: str,
        source_url: str = "",
        author: str = "",
        user_created_time: int | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "title": title,
            "body": body,
            "parent_id": parent_id,
        }
        if source_url:
            payload["source_url"] = source_url
        if author:
            payload["author"] = author
        if user_created_time:
            payload["user_created_time"] = user_created_time
        created = self.request("POST", "/notes", body=payload)
        if not isinstance(created, dict) or not created.get("id"):
            raise JoplinAPIError(f"POST /notes did not return an id: {created!r}")
        return str(created["id"])

    def update_note(
        self,
        note_id: str,
        *,
        title: str | None = None,
        body: str | None = None,
        parent_id: str | None = None,
        source_url: str | None = None,
        author: str | None = None,
    ) -> None:
        """PUT /notes/:id — only supplied properties are changed (official API)."""
        payload: dict[str, Any] = {}
        if title is not None:
            payload["title"] = title
        if body is not None:
            payload["body"] = body
        if parent_id is not None:
            payload["parent_id"] = parent_id
        if source_url is not None:
            payload["source_url"] = source_url
        if author is not None:
            payload["author"] = author
        if not payload:
            return
        self.request("PUT", f"/notes/{note_id}", body=payload)

    def get_note(self, note_id: str, *, fields: str = "id,title,body,source_url") -> dict[str, Any] | None:
        try:
            result = self.request("GET", f"/notes/{note_id}", query={"fields": fields})
        except JoplinAPIError:
            return None
        return result if isinstance(result, dict) and result.get("id") else None

    def ensure_tag(self, title: str) -> str:
        title_l = title.strip().lower()
        for tag in self.iter_pages("/tags", query={"fields": "id,title"}):
            if (tag.get("title") or "").lower() == title_l:
                return str(tag["id"])
        for tag in self.iter_pages("/search", query={"query": title, "type": "tag"}):
            if (tag.get("title") or "").lower() == title_l and tag.get("id"):
                return str(tag["id"])
        created = self.request("POST", "/tags", body={"title": title})
        if not isinstance(created, dict) or not created.get("id"):
            raise JoplinAPIError(f"POST /tags did not return an id: {created!r}")
        return str(created["id"])

    def add_tag(self, tag_id: str, note_id: str) -> None:
        self.request("POST", f"/tags/{tag_id}/notes", body={"id": note_id})

    def note_exists(self, note_id: str) -> bool:
        try:
            result = self.request("GET", f"/notes/{note_id}", query={"fields": "id"})
        except JoplinAPIError:
            return False
        return isinstance(result, dict) and bool(result.get("id"))


def flatten_joplin_folders(items: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    def walk(nodes: list[Any]) -> None:
        for node in nodes:
            if not isinstance(node, dict):
                continue
            out.append(node)
            children = node.get("children") or []
            if isinstance(children, list) and children:
                walk(children)

    walk(items)
    return out


def joplin_user_created_ms(upload_date: str | None) -> int | None:
    raw = ymd(upload_date)
    if not raw:
        return None
    try:
        dt = datetime(int(raw[0:4]), int(raw[4:6]), int(raw[6:8]), tzinfo=timezone.utc)
    except ValueError:
        return None
    return int(dt.timestamp() * 1000)


def load_pushed_map(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    notes = data.get("notes") if isinstance(data, dict) else None
    if not isinstance(notes, dict):
        return {}
    return {str(k): (v if isinstance(v, dict) else {"note_id": v}) for k, v in notes.items()}


def save_pushed_map(path: Path, notes: dict[str, dict[str, Any]]) -> None:
    atomic_write(
        path,
        json.dumps({"notes": notes}, ensure_ascii=False, indent=2) + "\n",
    )


def resolve_joplin_token(args: argparse.Namespace, config: dict[str, Any] | None = None) -> str:
    token = getattr(args, "token", None) or os.environ.get("JOPLIN_TOKEN") or ""
    if not token and config:
        token = str(config.get("joplin_token") or "")
    return str(token).strip()


def resolve_joplin_url(args: argparse.Namespace, config: dict[str, Any] | None = None) -> str:
    url = getattr(args, "api_url", None) or os.environ.get("JOPLIN_URL") or ""
    if not url and config:
        url = str(config.get("joplin_url") or "")
    return (str(url).strip() or DEFAULT_JOPLIN_URL).rstrip("/")


def joplin_note_body(rec: dict[str, Any], *, body: str = "full") -> str:
    """Note body for the Data API (no YAML; source_url/author are API fields)."""
    title = rec.get("title") or rec.get("id") or "Untitled"
    return _render_joplin_body(rec, title=title, body_mode=body)


def push_records_to_joplin(
    records: list[dict[str, Any]],
    client: JoplinClient,
    *,
    notebook: str | None = None,
    by_channel: bool = True,
    extra_tags: list[str] | None = None,
    default_youtube: bool = True,
    tag_channel: bool = False,
    body: str = "full",
    pushed_path: Path | None = None,
    dry_run: bool = False,
    log=None,
    update: bool = True,
) -> dict[str, int]:
    """Create or update notes via the Data API.

    Skip if already pushed and the content hash matches. When a transcript was
    re-fetched or rebuilt (hash changed), PUT /notes/:id unless ``update`` is
    False (--no-update). First-seen notes are created as before.
    Skip check: local joplin_pushed.json, then GET /search?query=sourceurl:…
    """
    _log = log or (lambda *_a, **_k: None)
    pushed = load_pushed_map(pushed_path) if pushed_path else {}
    stats = {"created": 0, "updated": 0, "skipped": 0, "failed": 0}
    folder_cache: dict[str, str] = {}
    tag_cache: dict[str, str] = {}

    def folder_id_for(rec: dict[str, Any]) -> str:
        name = joplin_notebook_name(rec, notebook=notebook, by_channel=by_channel)
        if name not in folder_cache:
            if dry_run:
                found = client.find_folder(name)
                folder_cache[name] = str(found["id"]) if found and found.get("id") else f"new:{name}"
            else:
                folder_cache[name] = client.ensure_folder(name)
        return folder_cache[name]

    def record_push(vid: str, note_id: str, url: str, content_hash: str, folder_id: str | None = None) -> None:
        if not vid:
            return
        entry = {
            "note_id": note_id,
            "source_url": url,
            "content_hash": content_hash,
            "pushed": datetime.now().isoformat(timespec="seconds"),
        }
        if folder_id:
            entry["folder_id"] = folder_id
        pushed[vid] = entry

    for rec in records:
        vid = rec.get("id") or ""
        url = rec.get("url") or _video_url(vid)
        title = rec.get("title") or vid or "Untitled"
        note_body = joplin_note_body(rec, body=body)
        content_hash = joplin_content_hash(title, note_body, url)
        already = None
        local = pushed.get(vid) if vid else None
        if local and local.get("note_id"):
            if dry_run or client.note_exists(str(local["note_id"])):
                already = dict(local)
                already.setdefault("id", local.get("note_id"))
            # stale local id: fall through to search
        if already is None:
            found = client.find_note_by_source_url(url, vid or None)
            if found:
                already = found
        if already:
            note_id = str(already.get("id") or already.get("note_id") or "")
            old_hash = (local or {}).get("content_hash") or already.get("content_hash")
            if not old_hash and note_id and not dry_run:
                remote = client.get_note(note_id)
                if remote:
                    old_hash = joplin_content_hash(
                        remote.get("title") or title,
                        remote.get("body") or "",
                        remote.get("source_url") or url,
                    )
            if old_hash == content_hash or not update:
                stats["skipped"] += 1
                _log(f"  skip  {title}  (already in Joplin)")
                if vid and note_id:
                    record_push(vid, note_id, url, old_hash or content_hash, already.get("folder_id") or already.get("parent_id"))
                continue
            if dry_run:
                _log(f"  would update  {title}")
                stats["updated"] += 1
                continue
            try:
                client.update_note(
                    note_id,
                    title=title,
                    body=note_body,
                    source_url=url,
                    author=rec.get("channel") or "",
                )
                record_push(vid, note_id, url, content_hash, already.get("folder_id") or already.get("parent_id"))
                stats["updated"] += 1
                _log(f"  updated  {title}")
            except JoplinAPIError as exc:
                stats["failed"] += 1
                _log(f"  FAIL  {title}: {exc}")
            continue
        parent = folder_id_for(rec)
        if dry_run:
            _log(f"  would create  {title}  in {joplin_notebook_name(rec, notebook=notebook, by_channel=by_channel)}")
            stats["created"] += 1
            continue
        try:
            note_id = client.create_note(
                title=title,
                body=note_body,
                parent_id=parent,
                source_url=url,
                author=rec.get("channel") or "",
                user_created_time=joplin_user_created_ms(rec.get("upload_date")),
            )
            tags = joplin_tags(
                rec,
                extra=extra_tags,
                default_youtube=default_youtube,
                tag_channel=tag_channel,
            )
            for tag in tags:
                if tag not in tag_cache:
                    tag_cache[tag] = client.ensure_tag(tag)
                client.add_tag(tag_cache[tag], note_id)
            record_push(vid, note_id, url, content_hash, parent)
            stats["created"] += 1
            _log(f"  created  {title}")
        except JoplinAPIError as exc:
            stats["failed"] += 1
            _log(f"  FAIL  {title}: {exc}")
    if pushed_path is not None and not dry_run:
        save_pushed_map(pushed_path, pushed)
    return stats


def effective_scan_max(args: argparse.Namespace) -> int | None:
    """How many playlist/channel entries to inspect (newest first).

    --scan-max wins. If only --limit is set, scan far enough to find N new
    videos plus a --stop-after-known streak (floor 200). No cap if neither
    is set, so a first-time full-channel archive still works like v1.
    """
    explicit = getattr(args, "scan_max", None)
    if explicit is not None:
        return explicit
    limit = getattr(args, "limit", None)
    if limit:
        stop = getattr(args, "stop_after_known", 0) or 0
        return max(200, int(limit) + int(stop))
    return None


def note_known_skip(
    *,
    known_streak: int,
    from_listing: bool,
    stop_after_known: int,
) -> tuple[int, bool]:
    """After skipping an already-saved video: new streak, and whether to stop this source."""
    streak = known_streak + 1
    stop = bool(from_listing and stop_after_known and streak >= stop_after_known)
    return streak, stop


def limit_reached(new_saved: int, limit: int | None) -> bool:
    return limit is not None and new_saved >= limit


def note_too_old(
    *,
    old_streak: int,
    from_listing: bool,
    date_stop_after: int,
) -> tuple[int, bool]:
    """After seeing a video older than --date-after: new streak, and whether to stop.

    date_stop_after is the tolerance for pinned / out-of-order entries
    (consecutive too-old videos on a newest-first listing). 0 disables early stop.
    """
    streak = old_streak + 1
    stop = bool(from_listing and date_stop_after and streak >= date_stop_after)
    return streak, stop


def date_from_filename(name: str) -> str | None:
    """YYYYMMDD from a transcript filename.

    Accepts the current ``Channel - Title - YYYY-MM-DD [id].md`` form and the
    pre-v8.3 ``YYYY-MM-DD - Channel - Title [id].md`` form.
    """
    m = re.search(r" - (\d{4}-\d{2}-\d{2}) \[[\w-]{11}\]\.(?:md|srt|vtt|txt)$", name)
    if m:
        return ymd(m.group(1))
    m = re.match(r"(\d{4}-\d{2}-\d{2})\b", name)
    return ymd(m.group(1)) if m else None


def known_upload_ymd(
    ref: "VideoRef",
    prev: dict[str, str] | None,
    existing: Path | None,
) -> str | None:
    """Best date we already have without fetching metadata."""
    if ref.upload_date:
        parsed = ymd(ref.upload_date) or ref.upload_date
        if parsed and re.fullmatch(r"\d{8}", parsed):
            return parsed
    if prev:
        d = ymd(prev.get("date"))
        if d:
            return d
    if existing:
        return date_from_filename(existing.name)
    return None


def resolve_inputs(urls: list[str], args: argparse.Namespace, log) -> list[VideoRef]:
    """Expand playlists, channels, and ytsearch* into a flat list of videos."""
    refs: list[VideoRef] = []
    seen_ids: set[str] = set()
    opts = base_ydl_opts(args, flat=True)
    # Cap each playlist/channel extract with --scan-max (or the default
    # derived from --limit) so a huge channel isn't fully paginated.
    # --limit itself is applied in the run loop as "N new transcripts saved".
    with _ydl(opts) as ydl:
        for src in urls:
            log(f"Resolving {src}")

            def _extract(src=src):
                return ydl.extract_info(src, download=False)

            try:
                info = with_backoff(
                    _extract,
                    label=f"resolve {src}",
                    retries=args.retries,
                    base_wait=args.retry_base,
                    log=log,
                )
            except Exception as exc:
                log(f"  ERROR resolving {src}: {exc}")
                vid = youtube_id_from_url(src) or src
                refs.append(
                    VideoRef(
                        video_id=vid,
                        url=_video_url(vid, src),
                        title="(unresolved)",
                        source=src,
                        resolve_error=str(exc),
                    )
                )
                continue
            if not info:
                log(f"  ERROR: no info for {src}")
                continue
            entries = None
            if info.get("_type") in {"playlist", "multi_video"} or "entries" in info:
                entries = list(info.get("entries") or [])
            if entries is not None:
                n = 0
                for e in entries:
                    if not e:
                        continue
                    vid = e.get("id") or ""
                    # Flat playlist entries sometimes have the URL but an
                    # unexpected id (e.g. a tab id). Prefer a watch URL / 11-char id.
                    url = e.get("url") or e.get("webpage_url") or ""
                    if not vid and url:
                        m = re.search(r"(?:v=|/shorts/|/live/|youtu\.be/)([\w-]{11})", url)
                        if m:
                            vid = m.group(1)
                    if vid and not re.fullmatch(r"[\w-]{11}", vid):
                        m = re.search(r"(?:v=|/shorts/|/live/|youtu\.be/)([\w-]{11})", url or vid)
                        if m:
                            vid = m.group(1)
                    if not vid:
                        continue
                    if vid in seen_ids:
                        continue
                    seen_ids.add(vid)
                    refs.append(
                        VideoRef(
                            video_id=vid,
                            url=_video_url(vid, url or e.get("webpage_url")),
                            title=e.get("title") or "",
                            source=src,
                            from_listing=True,
                            upload_date=parse_upload_yyyymmdd(e),
                        )
                    )
                    n += 1
                log(f"  {n} video(s) from playlist/channel")
                if n:
                    batch = refs[-n:]
                    dates = [r.upload_date for r in batch if r.upload_date]
                    apply_listing_policy(batch, src, dates, info, args, log)
            else:
                vid = info.get("id") or ""
                url = info.get("webpage_url") or info.get("original_url") or src
                if not vid:
                    continue
                if vid in seen_ids:
                    continue
                seen_ids.add(vid)
                refs.append(
                    VideoRef(
                        video_id=vid,
                        url=_video_url(vid, url),
                        title=info.get("title") or "",
                        source=src,
                        upload_date=parse_upload_yyyymmdd(info),
                    )
                )
    return refs


def pick_caption_track(info: dict[str, Any]) -> CaptionTrack | None:
    """Prefer manual English, then auto en / en-orig. Never translated variants."""
    manuals: dict[str, list] = info.get("subtitles") or {}
    autos: dict[str, list] = info.get("automatic_captions") or {}

    def is_english(lang: str) -> bool:
        lang = lang.lower()
        if lang in {"en", "en-orig", "en-us", "en-gb", "en-en"}:
            return True
        # Accept en-US style region tags, reject en-es / en-de translations
        if re.fullmatch(r"en-[a-z]{2}", lang) and lang.split("-")[1] in {
            "us", "gb", "au", "ca", "in", "nz", "ie", "za",
        }:
            return True
        return False

    def pick_fmt(fmts: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not fmts:
            return None
        for ext in PREFERRED_EXTS:
            for f in fmts:
                if (f.get("ext") or "").lower() == ext and (f.get("url") or f.get("data")):
                    return f
        for f in fmts:
            if f.get("url") or f.get("data"):
                return f
        return None

    def search(store: dict[str, list], kind: str) -> CaptionTrack | None:
        # Preferred names first, then any remaining English keys (stable order)
        keys: list[str] = []
        lower_map = {k.lower(): k for k in store}
        for lang in PREFERRED_LANGS:
            if lang.lower() in lower_map:
                keys.append(lower_map[lang.lower()])
        for k in store:
            if k not in keys and is_english(k):
                keys.append(k)
        for lang in keys:
            fmt = pick_fmt(store.get(lang) or [])
            if not fmt:
                continue
            return CaptionTrack(
                lang=lang,
                kind=kind,
                ext=(fmt.get("ext") or "vtt").lower(),
                url=fmt.get("url"),
                data=fmt.get("data"),
            )
        return None

    return search(manuals, "manual") or search(autos, "auto")


def fetch_info(args: argparse.Namespace, url: str, log) -> dict[str, Any]:
    opts = base_ydl_opts(args, flat=False)
    with _ydl(opts) as ydl:

        def _extract():
            return ydl.extract_info(url, download=False)

        info = with_backoff(
            _extract,
            label=f"info {url}",
            retries=args.retries,
            base_wait=args.retry_base,
            log=log,
            limiter=_limiter_of(args),
        )
    if not info:
        raise RuntimeError("extract_info returned nothing")
    return info


def fetch_track_payload(args: argparse.Namespace, track: CaptionTrack, log) -> bytes:
    if track.data is not None:
        return track.data if isinstance(track.data, bytes) else track.data.encode("utf-8")
    if not track.url:
        raise RuntimeError(f"caption track {track.lang} has no URL or data")
    opts = base_ydl_opts(args, flat=False)
    with _ydl(opts) as ydl:

        def _get():
            resp = ydl.urlopen(track.url)
            data = resp.read()
            # Some wrappers may be file-like without raising on 429 until read
            return data

        return with_backoff(
            _get,
            label=f"subs {track.lang}/{track.ext}",
            retries=args.retries,
            base_wait=args.retry_base,
            log=log,
            limiter=_limiter_of(args),
        )


def parse_upload_yyyymmdd(info: dict[str, Any]) -> str | None:
    d = info.get("upload_date")
    if d and re.fullmatch(r"\d{8}", str(d)):
        return str(d)
    ts = info.get("release_timestamp") or info.get("timestamp")
    if ts:
        try:
            return datetime.utcfromtimestamp(int(ts)).strftime("%Y%m%d")
        except (ValueError, OSError, OverflowError):
            return None
    return None


# ---------------------------------------------------------------------------
# CLI / main loop
# ---------------------------------------------------------------------------

@dataclass
class Counts:
    saved: int = 0
    skipped: int = 0
    no_captions: int = 0
    failed: int = 0
    filtered: int = 0
    whispered: int = 0
    saved_items: list[dict[str, Any]] = field(default_factory=list)

    def line(self) -> str:
        s = (
            f"saved={self.saved}  skipped={self.skipped}  "
            f"no_captions={self.no_captions}  failed={self.failed}  "
            f"filtered={self.filtered}"
        )
        if self.whispered:
            s += f"  whispered={self.whispered}"
        return s


def log_failure(path: Path, video_id: str, url: str, error: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().isoformat(timespec="seconds")
    with _FAIL_LOG_LOCK:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{ts}\t{video_id}\t{url}\t{error}\n")


def sleep_between(args: argparse.Namespace, log, *, first: bool) -> None:
    if first or args.sleep <= 0:
        return
    delay = args.sleep + random.uniform(0, max(0.0, args.jitter))
    log(f"    sleeping {delay:.1f}s")
    time.sleep(delay)


def iter_output_files(out_dir: Path) -> Iterator[Path]:
    """Files under OUT, including processed/, leftover channel folders, and the root.

    Skips reserved directories (``raw``, ``_raw``, ``__pycache__``, hidden).
    Does not use Path.glob (square brackets in a video id are a glob class).
    """
    if not out_dir.is_dir():
        return
    try:
        entries = list(out_dir.iterdir())
    except OSError:
        return
    for p in sorted(entries, key=lambda x: x.name):
        if p.is_file():
            yield p
    for p in sorted(entries, key=lambda x: x.name):
        if not p.is_dir() or p.name in _RESERVED_DIR_NAMES or p.name.startswith("."):
            continue
        for dirpath, dirnames, filenames in os.walk(p, followlinks=False):
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in _RESERVED_DIR_NAMES and not d.startswith(".")
            )
            for name in sorted(filenames):
                yield Path(dirpath) / name


def existing_outputs(out_dir: Path, video_id: str) -> list[Path]:
    """All transcript paths whose name ends with ' [id].md' (root + subfolders)."""
    suffix = f" [{video_id}].md"
    found: list[Path] = []
    for p in iter_output_files(out_dir):
        if p.is_file() and p.name.endswith(suffix):
            found.append(p)
    # Prefer processed/<Channel>/, then a leftover v8.4 channel folder, then
    # a leftover flat file at the output root.
    def sort_key(path: Path) -> tuple[int, str]:
        return (_layout_rank(path, out_dir), path.as_posix())
    found.sort(key=sort_key)
    return found


def _layout_rank(path: Path, out_dir: Path) -> int:
    try:
        rel = path.resolve().relative_to(out_dir.resolve())
    except (ValueError, OSError):
        return 3
    parts = rel.parts
    if len(parts) >= 3 and parts[0] == PROCESSED_DIRNAME:
        return 0
    if len(parts) == 2:
        return 1
    if len(parts) == 1:
        return 2
    return 2


def existing_output(out_dir: Path, video_id: str) -> Path | None:
    """Return an existing transcript path whose name ends with ' [id].md'.

    Searches ``processed/``, leftover v8.4 channel folders, and the output
    root. Skips ``raw`` / ``_raw``.
    Do not use Path.glob here: square brackets in the video id are a
    character class in glob syntax, so '*[id].md' never matches the file.
    """
    found = existing_outputs(out_dir, video_id)
    return found[0] if found else None


def unlink_replaced_output(
    old: Path | None,
    dest: Path,
    *,
    video_id: str | None = None,
) -> None:
    """Unlink previous same-folder * [id].md files when the dest name changed.

    This is the pre-existing retitle cleanup, scoped to dest's directory.
    Never deletes a file in a different directory — leftover flat files at
    the output root, or a file in another channel folder, are left alone.
    """
    candidates: list[Path] = []
    if old is not None:
        candidates.append(old)
    if video_id:
        suffix = f" [{video_id}].md"
        try:
            for p in dest.parent.iterdir():
                if p.is_file() and p.name.endswith(suffix):
                    candidates.append(p)
        except OSError:
            pass
    try:
        dest_res = dest.resolve()
        dest_parent = dest.parent.resolve()
    except OSError:
        return
    seen: set[Path] = set()
    for path in candidates:
        try:
            res = path.resolve()
            if res in seen or res == dest_res:
                continue
            seen.add(res)
            if path.parent.resolve() != dest_parent:
                continue
            path.unlink()
        except OSError:
            continue


@dataclass
class WorkResult:
    status: str  # saved, failed, no_captions, filtered, interrupted
    video_id: str
    source: str
    from_listing: bool
    date_early_stop: bool = True
    used_whisper: bool = False
    upload: str | None = None
    exit_code: int | None = None
    title: str = ""
    file: str = ""
    url: str = ""


def process_one_video(
    args: argparse.Namespace,
    ref: VideoRef,
    *,
    prefix: str,
    out_dir: Path,
    index: Index,
    fail_log: Path,
    log,
    stop_event: threading.Event,
    limiter: SharedRateLimiter | None,
) -> WorkResult:
    """Fetch captions (or Whisper) and write one transcript. Thread-safe I/O."""
    result = WorkResult(
        status="failed",
        video_id=ref.video_id,
        source=ref.source,
        from_listing=ref.from_listing,
        date_early_stop=getattr(ref, "date_early_stop", True),
    )

    def interrupted() -> WorkResult:
        result.status = "interrupted"
        result.exit_code = 130
        return result

    if stop_event.is_set() or (limiter is not None and limiter.stopped):
        return interrupted()

    try:
        if limiter is not None:
            limiter.wait_turn(log)
        log(f"{prefix}  fetching metadata")
        info = fetch_info(args, ref.url, log)
    except KeyboardInterrupt:
        return interrupted()
    except Exception as exc:
        err = f"metadata: {exc}"
        log(f"{prefix}  FAIL  {err}")
        log_failure(fail_log, ref.video_id, ref.url, err)
        index.upsert(
            video_id=ref.video_id,
            title=ref.title,
            url=ref.url,
            status="failed",
            error=str(exc)[:500],
        )
        result.status = "failed"
        return result

    vid = info.get("id") or ref.video_id
    title = info.get("title") or ref.title or vid
    channel = info.get("channel") or info.get("uploader") or "Unknown Channel"
    url = info.get("webpage_url") or ref.url
    upload = parse_upload_yyyymmdd(info)
    duration = info.get("duration")
    result.video_id = vid
    result.upload = upload

    if args.date_after and upload and upload < args.date_after:
        log(
            f"{prefix}  skip (upload {format_upload_date(upload)} "
            f"before --date-after {args.date_after})"
        )
        index.upsert(
            video_id=vid,
            title=title,
            channel=channel,
            date=format_upload_date(upload),
            url=url,
            status="filtered",
            error=f"upload {upload} < {args.date_after}",
        )
        result.status = "filtered"
        return result

    track = pick_caption_track(info)
    meta = extract_video_meta(info)
    body = ""
    used_whisper = False
    caption_kind = ""
    caption_lang = ""
    caption_ext = ""
    caption_cues: list[Cue] = []
    whisper_segs: list[dict[str, Any]] = []

    if track and not getattr(args, "whisper_force", False):
        try:
            if stop_event.is_set():
                return interrupted()
            payload = fetch_track_payload(args, track, log)
            if getattr(args, "keep_raw", False):
                write_raw_files(out_dir, vid, payload, track, info, meta=meta)
            body = captions_to_transcript(
                payload,
                track.ext,
                rolling=(track.kind == "auto"),
                timestamps=args.timestamps,
                chapters=meta.chapters,
                drop_filler=(track.kind == "auto"),
            )
            caption_kind, caption_lang, caption_ext = track.kind, track.lang, track.ext
            try:
                caption_cues = paragraphs_to_cues(
                    payload_to_paragraphs(
                        payload,
                        track.ext,
                        rolling=(track.kind == "auto"),
                        drop_filler=(track.kind == "auto"),
                    )
                )
            except Exception:
                caption_cues = []
        except KeyboardInterrupt:
            return interrupted()
        except Exception as exc:
            err = f"captions: {exc}"
            log(f"{prefix}  FAIL  {err}")
            log_failure(fail_log, vid, url, err)
            index.upsert(
                video_id=vid,
                title=title,
                channel=channel,
                date=format_upload_date(upload),
                url=url,
                status="failed",
                error=str(exc)[:500],
            )
            result.status = "failed"
            return result
        if body.strip() and not should_use_whisper(args, has_usable_captions=True):
            pass
        elif not body.strip() and whisper_requested(args):
            log(f"{prefix}  captions empty after cleaning; trying Whisper")

    if should_use_whisper(args, has_usable_captions=bool(body.strip())):
        try:
            if stop_event.is_set():
                return interrupted()
            log(f"{prefix}  whisper ({whisper_model_name(args)}, cpu/int8)")
            wbody, wlang, whisper_segs = run_whisper_for_video(
                args,
                url=url,
                video_id=vid,
                info=info,
                meta=meta,
                out_dir=out_dir,
                log=log,
            )
        except WhisperUnavailable as exc:
            log(str(exc))
            if not body.strip():
                index.upsert(
                    video_id=vid,
                    title=title,
                    channel=channel,
                    date=format_upload_date(upload),
                    url=url,
                    status="failed",
                    error="whisper unavailable",
                )
                result.status = "failed"
                return result
            log(f"{prefix}  continuing with existing captions")
        except KeyboardInterrupt:
            return interrupted()
        except Exception as exc:
            err = f"whisper: {exc}"
            log(f"{prefix}  FAIL  {err}")
            if not body.strip():
                log_failure(fail_log, vid, url, err)
                index.upsert(
                    video_id=vid,
                    title=title,
                    channel=channel,
                    date=format_upload_date(upload),
                    url=url,
                    status="failed",
                    error=str(exc)[:500],
                )
                result.status = "failed"
                return result
            log(f"{prefix}  keeping existing captions")
        else:
            if wbody.strip():
                body = wbody
                caption_kind, caption_lang, caption_ext = "whisper", wlang, "whisper.json"
                used_whisper = True
                caption_cues = whisper_segments_to_cues(whisper_segs)
            elif not body.strip():
                log(f"{prefix}  no English captions  (whisper empty; {title})")
                index.upsert(
                    video_id=vid,
                    title=title,
                    channel=channel,
                    date=format_upload_date(upload),
                    url=url,
                    status="no_captions",
                    error="empty whisper transcript",
                )
                result.status = "no_captions"
                return result

    if not body.strip():
        if track:
            log(
                f"{prefix}  no English captions  "
                f"(empty after cleaning; {track.kind}/{track.lang})"
            )
            err = "empty transcript after cleaning"
        else:
            log(f"{prefix}  no English captions  ({title})")
            err = "no English manual or auto captions"
        index.upsert(
            video_id=vid,
            title=title,
            channel=channel,
            date=format_upload_date(upload),
            url=url,
            status="no_captions",
            error=err,
        )
        result.status = "no_captions"
        return result

    dest = transcript_path(out_dir, upload, channel, title, vid)
    rel = transcript_relpath(dest, out_dir)
    fname = dest.name
    old = existing_output(out_dir, vid)
    md = render_markdown(
        title=title,
        channel=channel,
        upload_date=upload,
        duration=duration,
        url=url,
        video_id=vid,
        caption_kind=caption_kind,
        caption_lang=caption_lang,
        body=body,
        meta=meta,
    )
    atomic_write(dest, md)
    unlink_replaced_output(old, dest, video_id=vid)
    formats = parse_subs_value(getattr(args, "subs", None))
    if formats and caption_cues:
        written_subs = write_subs(
            dest, caption_cues, formats, out_dir=out_dir, video_id=vid
        )
        if written_subs:
            log(
                f"{prefix}  subs  "
                + ", ".join(p.suffix.lstrip(".") for p in written_subs)
            )
    elif formats:
        for stale in existing_sidecars(dest.parent, vid):
            try:
                stale.unlink()
            except OSError:
                pass
    index.upsert(
        video_id=vid,
        title=title,
        channel=channel,
        date=format_upload_date(upload),
        url=url,
        file=rel,
        status="saved",
        captions=f"{caption_kind}/{caption_lang}/{caption_ext}",
    )
    log(
        f"{prefix}  saved  {rel}  ({caption_kind}/{caption_lang}, {len(body)} chars)"
    )
    result.status = "saved"
    result.used_whisper = used_whisper
    result.title = title
    result.file = rel
    result.url = url
    return result


def run(args: argparse.Namespace, log) -> int:
    urls = iter_input_urls(args.urls, args.url_file)
    if not urls:
        log("No URLs given. Pass video/playlist/channel URLs, ytsearchN:query, or -f FILE.")
        return 2

    out_dir: Path = args.output
    out_dir.mkdir(parents=True, exist_ok=True)
    index = Index(out_dir / "index.csv")
    fail_log = out_dir / "failures.log"
    counts = Counts()
    args._run_counts = counts

    _user_log = log
    progress_holder: dict[str, ProgressReporter | None] = {"p": None}

    def log(msg: str, file: TextIO = sys.stderr) -> None:  # noqa: F811
        with _PRINT_LOCK:
            if getattr(args, "quiet", False) and is_quiet_hidden(msg):
                return
            prog = progress_holder["p"]
            if prog is not None:
                prog.before_log()
            _user_log(msg)

    refs = resolve_inputs(urls, args, log)
    if not refs:
        log("No videos found.")
        return 1
    if getattr(args, "skip_processed", False):
        todo, already = partition_processed_refs(
            refs,
            index,
            out_dir,
            retry_missing=bool(getattr(args, "retry_missing", False)),
            force=bool(getattr(args, "force", False)),
        )
        log(
            f"  {len(already)} already processed (index.csv or existing file); "
            f"{len(todo)} remaining"
        )
        args._playlist_ids = [r.video_id for r in refs if r.video_id]
        refs = todo
        if not refs:
            log("Nothing left to download — every listed video is already processed.")
            return 0

    requested_workers = getattr(args, "workers", None)
    workers = effective_workers(args)
    if requested_workers is not None and int(requested_workers) > MAX_WORKERS:
        log(f"  notice: --workers capped at {MAX_WORKERS} (asked for {requested_workers})")

    limiter = SharedRateLimiter(
        sleep=float(args.sleep or 0.0),
        jitter=float(args.jitter or 0.0),
    )
    args._rate_limiter = limiter
    stop_event = threading.Event()

    scan_max = effective_scan_max(args)
    extra = []
    if args.limit:
        extra.append(f"limit={args.limit} new")
    if args.stop_after_known:
        extra.append(f"stop-after-known={args.stop_after_known}")
    if scan_max:
        extra.append(f"scan-max={scan_max}")
    if workers > 1:
        extra.append(f"workers={workers}")
    cap = f" ({', '.join(extra)})" if extra else ""
    log(f"Queued {len(refs)} video(s). Output: {out_dir}{cap}")

    progress = ProgressReporter(
        len(refs),
        limit=args.limit,
        stream=sys.stderr,
        quiet=bool(getattr(args, "quiet", False)),
    )
    progress_holder["p"] = progress
    processed = 0

    dry_new = 0
    known_streak = 0
    old_streak = 0
    current_source: str | None = None
    stop_all = False
    stopped_sources: set[str] = set()
    interrupted = False
    date_stop_default = getattr(args, "date_stop_after", 3) or 0

    inflight: list[tuple[Any, VideoRef]] = []

    def date_stop_for(ref: VideoRef) -> int:
        if not getattr(ref, "date_early_stop", True):
            return 0
        return date_stop_default

    def known_stop_for(ref: VideoRef) -> int:
        if not getattr(ref, "known_early_stop", True):
            return 0
        return args.stop_after_known or 0

    def tick() -> None:
        nonlocal processed
        processed += 1
        progress.update(processed, counts)

    def apply_filtered_date_stop(ref: VideoRef, upload: str | None) -> None:
        nonlocal old_streak
        dsa = date_stop_for(ref)
        if not (args.date_after and ref.from_listing and dsa):
            return
        if upload and upload < args.date_after:
            old_streak, stop_old = note_too_old(
                old_streak=old_streak,
                from_listing=True,
                date_stop_after=dsa,
            )
            if stop_old:
                log(
                    f"    --date-after {args.date_after}: {old_streak} older videos "
                    f"in a row; stopping this source"
                )
                stopped_sources.add(ref.source)
        elif upload and upload >= args.date_after:
            old_streak = 0

    def apply_result(ref: VideoRef, result: WorkResult) -> None:
        nonlocal stop_all, old_streak
        if result.status == "saved":
            counts.saved += 1
            counts.saved_items.append(
                {
                    "id": result.video_id,
                    "title": result.title or result.video_id,
                    "url": result.url or _video_url(result.video_id),
                    "date": format_upload_date(result.upload) if result.upload else "",
                    "file": result.file or "",
                }
            )
            if result.used_whisper:
                counts.whispered += 1
            if args.date_after and result.upload and result.upload >= args.date_after:
                old_streak = 0
            if limit_reached(counts.saved, args.limit):
                log(f"    reached --limit {args.limit} new transcripts; stopping")
                stop_all = True
        elif result.status == "failed":
            counts.failed += 1
        elif result.status == "no_captions":
            counts.no_captions += 1
        elif result.status == "filtered":
            counts.filtered += 1
            apply_filtered_date_stop(ref, result.upload)
        tick()

    def harvest(*, block_one: bool = False) -> None:
        nonlocal interrupted, stop_all
        if not inflight:
            return
        futures = [f for f, _r in inflight]
        if block_one:
            done, _pending = wait(futures, return_when=FIRST_COMPLETED)
        else:
            done = {f for f in futures if f.done()}
        still: list[tuple[Any, VideoRef]] = []
        for fut, ref in inflight:
            if fut not in done and not fut.done():
                still.append((fut, ref))
                continue
            try:
                result = fut.result()
            except KeyboardInterrupt:
                interrupted = True
                stop_all = True
                stop_event.set()
                limiter.stop()
                continue
            except Exception as exc:
                log(f"  FAIL  worker: {exc}")
                log_failure(fail_log, ref.video_id, ref.url, str(exc))
                counts.failed += 1
                index.upsert(
                    video_id=ref.video_id,
                    title=ref.title,
                    url=ref.url,
                    status="failed",
                    error=str(exc)[:500],
                )
                tick()
                continue
            if result.exit_code == 130 or result.status == "interrupted":
                interrupted = True
                stop_all = True
                stop_event.set()
                limiter.stop()
                continue
            apply_result(ref, result)
        inflight[:] = still

    def wait_same_source(source: str) -> None:
        while any(r.source == source for _f, r in inflight):
            harvest(block_one=True)
            if stop_all:
                return

    def shutdown_pool(ex: ThreadPoolExecutor) -> None:
        limiter.stop()
        stop_event.set()
        try:
            ex.shutdown(wait=True, cancel_futures=True)
        except TypeError:
            ex.shutdown(wait=True)

    def loop(ex: ThreadPoolExecutor) -> int:
        nonlocal known_streak, old_streak, current_source, stop_all, dry_new, interrupted
        for i, ref in enumerate(refs, 1):
            harvest(block_one=False)
            if stop_all or interrupted:
                break
            if ref.source != current_source:
                # Finish any previous source's in-flight work before resetting
                # per-source streaks, so date-stop results apply in order.
                if current_source is not None:
                    wait_same_source(current_source)
                current_source = ref.source
                known_streak = 0
                old_streak = 0
            if ref.source in stopped_sources:
                tick()
                continue

            # Bound in-flight work: worker cap, and --limit room
            while inflight and (
                len(inflight) >= workers
                or limit_reached(counts.saved + len(inflight), args.limit)
            ):
                harvest(block_one=True)
                if stop_all:
                    break
            if stop_all:
                break

            prefix = f"[{i}/{len(refs)}] {ref.video_id}"
            if ref.resolve_error:
                err = f"resolve: {ref.resolve_error}"
                log(f"{prefix}  FAIL  {err}")
                log_failure(fail_log, ref.video_id, ref.url, err)
                counts.failed += 1
                index.upsert(
                    video_id=ref.video_id,
                    title=ref.title,
                    url=ref.url,
                    status="failed",
                    error=ref.resolve_error[:500],
                )
                tick()
                continue

            existing = existing_output(out_dir, ref.video_id)
            prev = index.get(ref.video_id)

            if existing and not args.force:
                log(f"{prefix}  skip (already have {existing.name})")
                counts.skipped += 1
                if not prev or prev.get("status") != "saved":
                    index.upsert(
                        video_id=ref.video_id,
                        title=ref.title,
                        url=ref.url,
                        file=transcript_relpath(existing, out_dir),
                        status="saved",
                        error="preexisting",
                    )
                known_streak, stop_src = note_known_skip(
                    known_streak=known_streak,
                    from_listing=ref.from_listing,
                    stop_after_known=known_stop_for(ref),
                )
                known_date = known_upload_ymd(ref, prev, existing)
                dsa = date_stop_for(ref)
                if args.date_after and known_date and known_date < args.date_after:
                    old_streak, stop_old = note_too_old(
                        old_streak=old_streak,
                        from_listing=ref.from_listing,
                        date_stop_after=dsa,
                    )
                    if stop_old:
                        log(
                            f"    --date-after {args.date_after}: {old_streak} older videos "
                            f"in a row; stopping this source"
                        )
                        stopped_sources.add(ref.source)
                elif args.date_after and known_date and known_date >= args.date_after:
                    old_streak = 0
                if stop_src:
                    log(
                        f"    caught up: {known_streak} already-saved in a row "
                        f"for this source; stopping (--stop-after-known {args.stop_after_known})"
                    )
                    stopped_sources.add(ref.source)
                tick()
                continue

            if (
                prev
                and prev.get("status") == "no_captions"
                and not args.force
                and not args.retry_missing
            ):
                log(f"{prefix}  skip (no captions last run; --retry-missing to try again)")
                counts.no_captions += 1
                tick()
                continue

            known_date = known_upload_ymd(ref, prev, existing)
            dsa = date_stop_for(ref)
            if args.date_after and known_date and known_date < args.date_after:
                log(
                    f"{prefix}  skip (upload {format_upload_date(known_date)} "
                    f"before --date-after {args.date_after})"
                )
                counts.filtered += 1
                index.upsert(
                    video_id=ref.video_id,
                    title=ref.title,
                    date=format_upload_date(known_date),
                    url=ref.url,
                    status="filtered",
                    error=f"upload {known_date} < {args.date_after}",
                )
                old_streak, stop_old = note_too_old(
                    old_streak=old_streak,
                    from_listing=ref.from_listing,
                    date_stop_after=dsa,
                )
                if stop_old:
                    log(
                        f"    --date-after {args.date_after}: {old_streak} older videos "
                        f"in a row; stopping this source"
                    )
                    stopped_sources.add(ref.source)
                tick()
                continue

            if args.dry_run:
                log(f"{prefix}  would fetch  {ref.url}")
                known_streak = 0
                dry_new += 1
                if limit_reached(dry_new, args.limit):
                    log(f"    reached --limit {args.limit} new (dry-run); stopping")
                    stop_all = True
                tick()
                continue

            # Serialize same-source metadata when date early-stop needs the
            # upload date and the listing didn't already provide one.
            if (
                args.date_after
                and dsa
                and ref.from_listing
                and not known_date
            ):
                wait_same_source(ref.source)
                if ref.source in stopped_sources or stop_all:
                    if ref.source in stopped_sources:
                        tick()
                    continue

            known_streak = 0
            fut = ex.submit(
                process_one_video,
                args,
                ref,
                prefix=prefix,
                out_dir=out_dir,
                index=index,
                fail_log=fail_log,
                log=log,
                stop_event=stop_event,
                limiter=limiter,
            )
            inflight.append((fut, ref))

        while inflight and not interrupted:
            harvest(block_one=True)

        if interrupted:
            progress.close()
            log("Interrupted.")
            for line in format_run_summary(counts):
                log(line)
            return 130

        progress.close()
        for line in format_run_summary(counts):
            log(line)
        if counts.failed:
            log(f"Failures logged to {fail_log}")
        return 1 if counts.failed and not counts.saved else 0

    try:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="yt") as ex:
            try:
                return loop(ex)
            except KeyboardInterrupt:
                progress.close()
                log("Interrupted.")
                for line in format_run_summary(counts):
                    log(line)
                return 130
            finally:
                limiter.stop()
                stop_event.set()
    except KeyboardInterrupt:
        progress.close()
        log("Interrupted.")
        for line in format_run_summary(counts):
            log(line)
        return 130



# ---------------------------------------------------------------------------
# Combined export (subcommand `combine`, or --combine FILE)
# ---------------------------------------------------------------------------

_VIDEO_FILE_RE = re.compile(r" \[([\w-]{11})\]\.md$")


def ymd(value: str | None) -> str | None:
    """Normalize YYYYMMDD or YYYY-MM-DD to YYYYMMDD. None if missing/unparseable."""
    if not value:
        return None
    raw = str(value).strip()
    if re.fullmatch(r"\d{8}", raw):
        return raw
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", raw)
    if m:
        return "".join(m.groups())
    return None


def _unquote_yaml_scalar(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        return (
            val[1:-1]
            .replace("\\n", "\n")
            .replace('\\"', '"')
            .replace("\\\\", "\\")
        )
    return val


def parse_simple_front_matter(text: str) -> tuple[dict[str, Any], str]:
    """Parse the flat/list YAML front matter this tool writes. Best-effort."""
    if not text.startswith("---"):
        return {}, text
    rest = text[3:].lstrip("\n")
    end = rest.find("\n---")
    if end < 0:
        return {}, text
    fm_raw = rest[:end]
    body = rest[end + 4 :]
    if body.startswith("\n"):
        body = body[1:]
    data: dict[str, Any] = {}
    current_list: str | None = None
    for line in fm_raw.splitlines():
        if current_list and re.match(r"^  - ", line):
            data[current_list].append(_unquote_yaml_scalar(line.strip()[2:]))
            continue
        current_list = None
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip()
        val = val.strip()
        if val == "":
            current_list = key
            data[key] = []
        else:
            data[key] = _unquote_yaml_scalar(val)
    return data, body


def split_body_sections(body: str) -> dict[str, str]:
    """Split a transcript Markdown body into title / description / chapters / transcript."""
    text = body.strip("\n")
    out = {"title": "", "description": "", "chapters": "", "transcript": ""}
    if text.startswith("# "):
        nl = text.find("\n")
        if nl < 0:
            out["title"] = text[2:].strip()
            return out
        out["title"] = text[2:nl].strip()
        text = text[nl + 1 :].lstrip("\n")
    if not text:
        return out

    trans_m = re.search(r"^## Transcript\s*$", text, re.MULTILINE)
    if trans_m:
        out["transcript"] = text[trans_m.end() :].strip("\n")
        before = text[: trans_m.start()]
    else:
        out["transcript"] = text
        before = ""

    if before:
        desc_m = re.search(r"^## Description\s*$", before, re.MULTILINE)
        chap_m = re.search(r"^## Chapters\s*$", before, re.MULTILINE)
        if desc_m:
            if chap_m and chap_m.start() > desc_m.start():
                out["description"] = before[desc_m.end() : chap_m.start()].strip("\n")
            else:
                out["description"] = before[desc_m.end() :].strip("\n")
        if chap_m:
            out["chapters"] = before[chap_m.end() :].strip("\n")
    if out["description"]:
        out["description"] = unformat_description(out["description"])
    return out


def unformat_description(text: str) -> str:
    """Reverse format_description(); plain (v1-v8.1) descriptions pass through."""
    lines = text.splitlines()
    if not lines or not all(ln.startswith(">") for ln in lines if ln.strip()):
        return text
    out: list[str] = []
    for ln in lines:
        ln = ln[1:]
        if ln.startswith(" "):
            ln = ln[1:]
        ln = ln.rstrip()
        ln = re.sub(r"^(\s*)\\(#+|>|=+\s*$|-{3,}\s*$|\*{3,}\s*$|_{3,}\s*$|\d+[.)]\s)", r"\1\2", ln)
        out.append(ln)
    return "\n".join(out)


def parse_chapters_toc(text: str) -> list[dict[str, Any]]:
    """Parse the '- [mm:ss] Title' list under ## Chapters."""
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        ln = line.strip()
        m = re.match(r"^-\s+\[\[(\d+:\d{2}(?::\d{2})?)\]\s+(.*)\]\([^)\s]*\)$", ln)
        if not m:
            m = re.match(r"^-\s+\[(\d+:\d{2}(?::\d{2})?)\]\s+(.*)$", ln)
        if not m:
            continue
        ts, title = m.group(1), m.group(2).strip()
        title = title.replace("\\[", "[").replace("\\]", "]")
        parts = [int(x) for x in ts.split(":")]
        if len(parts) == 2:
            seconds = parts[0] * 60 + parts[1]
        else:
            seconds = parts[0] * 3600 + parts[1] * 60 + parts[2]
        out.append({"start": seconds, "start_label": f"[{ts}]", "title": title})
    return out


def load_transcript_record(path: Path) -> dict[str, Any] | None:
    """Load one saved transcript Markdown into a dict, or None if not a transcript."""
    m = _VIDEO_FILE_RE.search(path.name)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    fm, body = parse_simple_front_matter(text)
    vid = str(fm.get("video_id") or (m.group(1) if m else "")).strip()
    if not vid:
        return None
    sections = split_body_sections(body)
    tags = fm.get("tags") if isinstance(fm.get("tags"), list) else []
    view_raw = fm.get("view_count")
    try:
        view_count = int(view_raw) if view_raw not in (None, "") else None
    except (TypeError, ValueError):
        view_count = None
    chapters = parse_chapters_toc(sections.get("chapters") or "")
    return {
        "id": vid,
        "title": fm.get("title") or sections.get("title") or path.stem,
        "channel": fm.get("channel") or "",
        "upload_date": fm.get("upload_date") or "",
        "duration": fm.get("duration") or "",
        "url": fm.get("url") or _video_url(vid),
        "captions": fm.get("captions") or "",
        "caption_lang": fm.get("caption_lang") or "",
        "view_count": view_count,
        "tags": tags,
        "description": sections.get("description") or "",
        "chapters": chapters,
        "transcript": sections.get("transcript") or "",
        "file": path.name,
        "path": str(path),
    }


_SKIP_MD_NAMES = {"README.md", "index.md", "sync_log.md", "index.csv"}


def iter_transcript_files(out_dir: Path, *, exclude: set[Path] | None = None) -> list[Path]:
    """Saved transcript Markdown files in the OUT root and channel folders."""
    exclude_res = {p.resolve() for p in (exclude or set())}
    if not out_dir.is_dir():
        return []
    files: list[Path] = []
    for p in iter_output_files(out_dir):
        if not p.is_file() or p.suffix.lower() != ".md":
            continue
        try:
            resolved = p.resolve()
        except OSError:
            continue
        if resolved in exclude_res:
            continue
        if p.name in _SKIP_MD_NAMES:
            continue
        if _VIDEO_FILE_RE.search(p.name):
            files.append(p)
            continue
        try:
            if p.read_text(encoding="utf-8", errors="ignore").startswith("---"):
                files.append(p)
        except OSError:
            continue
    return files


def record_passes_filters(
    rec: dict[str, Any],
    *,
    channel: str | None = None,
    date_after: str | None = None,
    date_before: str | None = None,
) -> bool:
    if channel:
        needle = channel.strip().lower()
        if needle not in str(rec.get("channel") or "").lower():
            return False
    rec_ymd = ymd(rec.get("upload_date"))
    after = ymd(date_after)
    before = ymd(date_before)
    if after and (not rec_ymd or rec_ymd < after):
        return False
    if before and (not rec_ymd or rec_ymd > before):
        return False
    return True


def render_combined_markdown(
    records: list[dict[str, Any]],
    *,
    source_dir: Path,
    body: str = "full",
) -> str:
    pre = render_combined_preamble(records, source_dir=source_dir)
    text = "\n".join(render_combined_video(rec, body=body) for rec in records)
    return pre + text.rstrip() + "\n"


def record_to_jsonl(rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": rec["id"],
        "title": rec.get("title") or "",
        "channel": rec.get("channel") or "",
        "upload_date": rec.get("upload_date") or "",
        "duration": rec.get("duration") or "",
        "url": rec.get("url") or "",
        "captions": rec.get("captions") or "",
        "caption_lang": rec.get("caption_lang") or "",
        "view_count": rec.get("view_count"),
        "tags": rec.get("tags") or [],
        "description": rec.get("description") or "",
        "chapters": rec.get("chapters") or [],
        "transcript": rec.get("transcript") or "",
        "file": rec.get("file") or "",
    }


def collect_records(
    out_dir: Path,
    *,
    channel: str | None = None,
    date_after: str | None = None,
    date_before: str | None = None,
    exclude: set[Path] | None = None,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for path in iter_transcript_files(out_dir, exclude=exclude):
        rec = load_transcript_record(path)
        if rec is None:
            continue
        rec["file"] = transcript_relpath(path, out_dir)
        rec["path"] = str(path)
        if record_passes_filters(
            rec, channel=channel, date_after=date_after, date_before=date_before
        ):
            records.append(rec)
    records.sort(
        key=lambda r: (
            ymd(r.get("upload_date")) or "00000000",
            r.get("channel") or "",
            r.get("title") or "",
        )
    )
    return records


def build_combine_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="yt_transcripts.py combine",
        description=(
            "Concatenate saved transcripts from an output directory into one "
            "Markdown file (and optional JSONL) for AI processing."
        ),
    )
    p.add_argument("dest", type=Path, help="Combined Markdown file to write")
    p.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Directory of saved transcripts (default: ./transcripts, or config)",
    )
    p.add_argument(
        "--jsonl",
        type=Path,
        metavar="FILE",
        help="Also write JSONL (one video per line)",
    )
    p.add_argument(
        "--channel",
        help="Only include videos whose channel contains this string (case-insensitive)",
    )
    p.add_argument(
        "--date-after",
        dest="date_after",
        metavar="YYYYMMDD",
        help="Only include videos uploaded on or after this date (YYYYMMDD or YYYY-MM-DD)",
    )
    p.add_argument(
        "--date-before",
        dest="date_before",
        metavar="YYYYMMDD",
        help="Only include videos uploaded on or before this date (YYYYMMDD or YYYY-MM-DD)",
    )
    p.add_argument(
        "--chunk",
        action="store_true",
        help=(
            f"Split the combined export into sized chunks (default {DEFAULT_CHUNK_CHARS} chars) "
            "plus a manifest. Same as --chunk-chars with the default size"
        ),
    )
    p.add_argument(
        "--chunk-chars",
        dest="chunk_chars",
        type=int,
        metavar="N",
        help=(
            f"Split into files of at most N characters (recommended: {DEFAULT_CHUNK_CHARS} "
            "for an AI assistant). Writes dest_001.md, dest_002.md, … and dest_manifest.json"
        ),
    )
    p.add_argument(
        "--chunk-words",
        dest="chunk_words",
        type=int,
        metavar="N",
        help="Split into files of at most N words (mutually exclusive with --chunk-chars)",
    )
    p.add_argument(
        "--body",
        choices=("transcript", "full"),
        default="full",
        help="Video body: 'full' (description, chapters, transcript) or 'transcript' (captions only)",
    )
    return p


def validate_combine_args(args: argparse.Namespace) -> None:
    for name in ("date_after", "date_before"):
        val = getattr(args, name, None)
        if val and ymd(val) is None:
            raise SystemExit(f"--{name.replace('_', '-')} must be YYYYMMDD or YYYY-MM-DD")
    if not args.output.is_dir():
        raise SystemExit(f"transcripts directory not found: {args.output}")
    chars = getattr(args, "chunk_chars", None)
    words = getattr(args, "chunk_words", None)
    if chars is not None and words is not None:
        raise SystemExit("use only one of --chunk-chars or --chunk-words")
    if chars is not None and chars < 1:
        raise SystemExit("--chunk-chars must be >= 1")
    if words is not None and words < 1:
        raise SystemExit("--chunk-words must be >= 1")


def related_combine_outputs(dest: Path) -> set[Path]:
    """dest itself, dest_manifest.json, and any dest_001.md-style siblings."""
    out: set[Path] = {dest, chunk_manifest_path(dest)}
    parent = dest.parent if str(dest.parent) else Path(".")
    suffix = dest.suffix or ".md"
    pat = re.compile(rf"^{re.escape(dest.stem)}_\d+{re.escape(suffix)}$")
    try:
        if parent.is_dir():
            for p in parent.iterdir():
                if p.is_file() and pat.match(p.name):
                    out.add(p)
    except OSError:
        pass
    return out


def run_combine(args: argparse.Namespace, log) -> int:
    dest: Path = args.dest
    jsonl_path: Path | None = getattr(args, "jsonl", None)
    exclude = related_combine_outputs(dest)
    if jsonl_path is not None:
        exclude.add(jsonl_path)
    records = collect_records(
        args.output,
        channel=getattr(args, "channel", None),
        date_after=getattr(args, "date_after", None),
        date_before=getattr(args, "date_before", None),
        exclude=exclude,
    )
    if not records:
        log(f"No matching transcripts in {args.output}")
        return 1

    char_limit = getattr(args, "chunk_chars", None)
    word_limit = getattr(args, "chunk_words", None)
    if getattr(args, "chunk", False) and char_limit is None and word_limit is None:
        char_limit = DEFAULT_CHUNK_CHARS

    dest.parent.mkdir(parents=True, exist_ok=True)

    body_mode = getattr(args, "body", "full") or "full"

    if char_limit or word_limit:
        packed = pack_combine_chunks(
            records,
            source_dir=args.output,
            char_limit=char_limit,
            word_limit=word_limit,
            body=body_mode,
        )
        width = max(3, len(str(len(packed))))
        paths = [chunk_dest_path(dest, c["index"], width) for c in packed]
        texts = [render_chunk_markdown(c, source_dir=args.output) for c in packed]
        overflowed = sorted({vid for c in packed for vid in c.get("overflowed") or []})
        for path, text in zip(paths, texts):
            atomic_write(path, text)
        manifest = build_chunk_manifest(
            packed,
            paths,
            source_dir=args.output,
            char_limit=char_limit,
            word_limit=word_limit,
            texts=texts,
        )
        man_path = chunk_manifest_path(dest)
        atomic_write(man_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        kind = f"{word_limit} words" if word_limit else f"{char_limit} chars"
        log(
            f"Wrote {len(records)} video(s) in {len(paths)} chunk(s) "
            f"(limit {kind}) to {paths[0].name} … plus {man_path.name}"
        )
        if overflowed:
            log(
                f"  notice: {len(overflowed)} video(s) exceeded the chunk size "
                f"and were split at paragraph boundaries: {', '.join(overflowed)}"
            )
    else:
        md = render_combined_markdown(records, source_dir=args.output, body=body_mode)
        atomic_write(dest, md)
        log(f"Wrote {len(records)} video(s) to {dest}")

    if jsonl_path is not None:
        jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = jsonl_path.with_name(jsonl_path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(record_to_jsonl(rec), ensure_ascii=False) + "\n")
        tmp.replace(jsonl_path)
        log(f"Wrote JSONL to {jsonl_path}")
    return 0


# ---------------------------------------------------------------------------
# Raw caption sidecars + rebuild (no network)
# ---------------------------------------------------------------------------

def raw_dir(out_dir: Path) -> Path:
    """Return the raw-captions directory for this output tree.

    Prefers OUT/raw. If that does not exist but a leftover OUT/_raw (v8.4)
    does, read and write there. Never moves or renames either folder. When
    neither exists, new writes create OUT/raw.
    """
    preferred = out_dir / RAW_DIRNAME
    if preferred.is_dir():
        return preferred
    legacy = out_dir / LEGACY_RAW_DIRNAME
    if legacy.is_dir():
        return legacy
    return preferred


def raw_caption_path(out_dir: Path, video_id: str, ext: str) -> Path:
    ext = ext.lower().lstrip(".")
    return raw_dir(out_dir) / f"{video_id}.{ext}"


def raw_info_path(out_dir: Path, video_id: str) -> Path:
    return raw_dir(out_dir) / f"{video_id}.info.json"


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def slim_info_sidecar(
    info: dict[str, Any],
    track: CaptionTrack,
    *,
    meta: VideoMeta | None = None,
) -> dict[str, Any]:
    meta = meta or extract_video_meta(info)
    upload = parse_upload_yyyymmdd(info)
    return {
        "id": info.get("id") or "",
        "title": info.get("title") or "",
        "channel": info.get("channel") or info.get("uploader") or "",
        "upload_date": upload or info.get("upload_date") or "",
        "duration": info.get("duration"),
        "url": info.get("webpage_url") or info.get("original_url") or "",
        "description": meta.description,
        "tags": meta.tags,
        "chapters": [
            {
                "start_time": ch.start,
                **({"end_time": ch.end} if ch.end is not None else {}),
                "title": ch.title,
            }
            for ch in meta.chapters
        ],
        "view_count": meta.view_count,
        "caption_kind": track.kind,
        "caption_lang": track.lang,
        "caption_ext": track.ext,
    }


def write_raw_files(
    out_dir: Path,
    video_id: str,
    payload: bytes,
    track: CaptionTrack,
    info: dict[str, Any],
    *,
    meta: VideoMeta | None = None,
) -> Path:
    """Write {raw|_raw}/{id}.{ext} and {id}.info.json. Returns the caption path."""
    data = payload if isinstance(payload, bytes) else payload.encode("utf-8")
    cap_path = raw_caption_path(out_dir, video_id, track.ext)
    atomic_write_bytes(cap_path, data)
    sidecar = slim_info_sidecar(info, track, meta=meta)
    sidecar_path = raw_info_path(out_dir, video_id)
    atomic_write(
        sidecar_path,
        json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n",
    )
    return cap_path


def find_raw_caption(out_dir: Path, video_id: str, ext_hint: str | None = None) -> Path | None:
    rdir = raw_dir(out_dir)
    if not rdir.is_dir():
        return None
    candidates = []
    if ext_hint:
        p = raw_caption_path(out_dir, video_id, ext_hint)
        if p.is_file():
            return p
    whisper = raw_dir(out_dir) / f"{video_id}.whisper.json"
    if whisper.is_file():
        candidates.append(whisper)
    for ext in PREFERRED_EXTS:
        p = raw_caption_path(out_dir, video_id, ext)
        if p.is_file():
            candidates.append(p)
    if candidates:
        return candidates[0]
    # Any other sidecar-named caption
    for p in rdir.iterdir():
        if p.is_file() and p.stem == video_id and p.suffix.lower() not in {".json", ".tmp"}:
            if p.name.endswith(".info.json"):
                continue
            return p
    return None


def load_info_sidecar(out_dir: Path, video_id: str) -> dict[str, Any] | None:
    path = raw_info_path(out_dir, video_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def list_raw_video_ids(out_dir: Path) -> list[str]:
    rdir = raw_dir(out_dir)
    if not rdir.is_dir():
        return []
    ids: list[str] = []
    seen: set[str] = set()
    for p in sorted(rdir.iterdir(), key=lambda x: x.name):
        if not p.is_file():
            continue
        vid: str | None = None
        if p.name.endswith(".info.json"):
            vid = p.name[: -len(".info.json")]
        elif p.name.endswith(".whisper.json"):
            vid = p.name[: -len(".whisper.json")]
        elif p.suffix.lower().lstrip(".") in set(PREFERRED_EXTS) | {"vtt", "srt", "json"}:
            vid = p.stem
        if vid and vid not in seen:
            seen.add(vid)
            ids.append(vid)
    return ids


# ---------------------------------------------------------------------------
# Whisper fallback (optional; faster-whisper is imported only when requested)
# ---------------------------------------------------------------------------

DEFAULT_WHISPER_MODEL = "base"
WHISPER_INSTALL_HINT = (
    "Whisper fallback requires the optional faster-whisper package.\n"
    "  pip install faster-whisper\n"
    "Then re-run with --whisper [model]. The rest of this tool works without it."
)


class WhisperUnavailable(RuntimeError):
    """faster-whisper is not installed, or the model failed to load."""


def whisper_requested(args: argparse.Namespace) -> bool:
    if getattr(args, "whisper", None) is False:
        # --no-whisper wins unless force/only-missing was also passed
        return bool(
            getattr(args, "whisper_force", False)
            or getattr(args, "whisper_only_missing", False)
        )
    if getattr(args, "whisper", None) or getattr(args, "whisper_model", None):
        return True
    return bool(
        getattr(args, "whisper_force", False)
        or getattr(args, "whisper_only_missing", False)
    )


def whisper_model_name(args: argparse.Namespace) -> str:
    model = getattr(args, "whisper_model", None)
    if model:
        return str(model)
    name = getattr(args, "whisper", None)
    # Back-compat: older callers passed the model name in args.whisper
    if isinstance(name, str) and name and name.lower() not in {"true", "false"}:
        return name
    return DEFAULT_WHISPER_MODEL


def should_use_whisper(args: argparse.Namespace, *, has_usable_captions: bool) -> bool:
    """Default is only-missing; --whisper-force transcribes even when captions exist."""
    if not whisper_requested(args):
        return False
    if getattr(args, "whisper_force", False):
        return True
    return not has_usable_captions


def whisper_segments_to_pieces(
    segments: list[dict[str, Any]],
) -> list[tuple[float, float, str]]:
    pieces: list[tuple[float, float, str]] = []
    for seg in segments:
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        try:
            start = float(seg.get("start") or 0.0)
        except (TypeError, ValueError):
            start = 0.0
        try:
            end = float(seg.get("end") or start)
        except (TypeError, ValueError):
            end = start
        pieces.append((start, end, text))
    return pieces


def whisper_segments_to_transcript(
    segments: list[dict[str, Any]],
    *,
    timestamps: bool = False,
    chapters: list[Chapter] | None = None,
) -> str:
    pieces = whisper_segments_to_pieces(segments)
    return paragraph_pieces(
        pieces,
        timestamps=timestamps,
        chapters=chapters,
        drop_filler=True,
    )


def whisper_payload_to_transcript(
    payload: str | bytes,
    *,
    timestamps: bool = False,
    chapters: list[Chapter] | None = None,
) -> str:
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8")
    data = json.loads(payload)
    if isinstance(data, dict):
        segments = data.get("segments") or []
    elif isinstance(data, list):
        segments = data
    else:
        segments = []
    return whisper_segments_to_transcript(
        segments, timestamps=timestamps, chapters=chapters
    )


def get_whisper_model(model_name: str, log):
    """Load a cached faster-whisper model (CPU, int8). Import is deferred."""
    with _WHISPER_MODEL_LOCK:
        cache = getattr(get_whisper_model, "_cache", None)
        if cache and cache[0] == model_name:
            return cache[1]
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise WhisperUnavailable(WHISPER_INSTALL_HINT) from exc
        log(f"    loading faster-whisper model {model_name!r} (cpu, int8)")
        try:
            model = WhisperModel(model_name, device="cpu", compute_type="int8")
        except Exception as exc:
            raise WhisperUnavailable(
                f"failed to load Whisper model {model_name!r}: {exc}"
            ) from exc
        get_whisper_model._cache = (model_name, model)
        return model


def download_audio_only(
    args: argparse.Namespace,
    url: str,
    dest_dir: Path,
    log,
) -> Path:
    """Download best audio only into dest_dir; return the file path."""
    opts = base_ydl_opts(args, flat=False)
    opts.update(
        {
            "skip_download": False,
            "writesubtitles": False,
            "writeautomaticsub": False,
            "format": "bestaudio/best",
            "outtmpl": str(dest_dir / "%(id)s.%(ext)s"),
            "overwrites": True,
            "keepvideo": False,
        }
    )
    with _ydl(opts) as ydl:

        def _dl():
            return ydl.extract_info(url, download=True)

        info = with_backoff(
            _dl,
            label=f"audio {url}",
            retries=args.retries,
            base_wait=args.retry_base,
            log=log,
            limiter=_limiter_of(args),
        )
    if not info:
        raise RuntimeError("audio download returned no info")
    requested = info.get("requested_downloads") or []
    for item in requested:
        fp = (item or {}).get("filepath")
        if fp and Path(fp).is_file():
            return Path(fp)
    vid = info.get("id") or ""
    for p in dest_dir.iterdir():
        if p.is_file() and (not vid or p.stem == vid or p.stem.startswith(vid)):
            return p
    raise RuntimeError(f"audio download produced no file in {dest_dir}")


def transcribe_audio_file(
    audio_path: Path,
    model_name: str,
    log,
) -> tuple[list[dict[str, Any]], str]:
    model = get_whisper_model(model_name, log)
    log(f"    transcribing {audio_path.name} with {model_name}")
    segments_iter, info = model.transcribe(str(audio_path), language="en")
    segments: list[dict[str, Any]] = []
    for seg in segments_iter:
        text = (getattr(seg, "text", None) or "").strip()
        if not text:
            continue
        segments.append(
            {
                "start": float(getattr(seg, "start", 0.0) or 0.0),
                "end": float(getattr(seg, "end", 0.0) or 0.0),
                "text": text,
            }
        )
    lang = getattr(info, "language", None) or "en"
    return segments, str(lang)


def write_whisper_raw(
    out_dir: Path,
    video_id: str,
    segments: list[dict[str, Any]],
    *,
    model_name: str,
    language: str,
    info: dict[str, Any],
    meta: VideoMeta | None,
) -> Path:
    payload = {
        "model": model_name,
        "language": language,
        "segments": segments,
    }
    cap_path = raw_dir(out_dir) / f"{video_id}.whisper.json"
    atomic_write(cap_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    track = CaptionTrack(lang=language, kind="whisper", ext="whisper.json")
    sidecar = slim_info_sidecar(info, track, meta=meta)
    sidecar["whisper_model"] = model_name
    atomic_write(
        raw_info_path(out_dir, video_id),
        json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n",
    )
    return cap_path


def run_whisper_for_video(
    args: argparse.Namespace,
    *,
    url: str,
    video_id: str,
    info: dict[str, Any],
    meta: VideoMeta,
    out_dir: Path,
    log,
) -> tuple[str, str, list[dict[str, Any]]]:
    """Download audio, transcribe, optionally keep raw segments. Deletes the audio.

    Returns (transcript_body, language, segments).
    """
    model_name = whisper_model_name(args)
    tmp = tempfile.TemporaryDirectory(prefix="yt-whisper-")
    try:
        audio_path = download_audio_only(args, url, Path(tmp.name), log)
        segments, lang = transcribe_audio_file(audio_path, model_name, log)
    finally:
        try:
            tmp.cleanup()
        except OSError:
            pass
    body = whisper_segments_to_transcript(
        segments,
        timestamps=bool(getattr(args, "timestamps", False)),
        chapters=meta.chapters,
    )
    if getattr(args, "keep_raw", False):
        write_whisper_raw(
            out_dir,
            video_id,
            segments,
            model_name=model_name,
            language=lang,
            info=info,
            meta=meta,
        )
    return body, lang, segments


# ---------------------------------------------------------------------------
# Joplin "Markdown + Front Matter" export
# Official keys (Joplin interop_with_frontmatter.md / frontMatter.ts):
#   title, updated, created, source (→ note.source_url), author, tags, …
# Dates as "YYYY-MM-DD HH:MM:SSZ". Extra YAML keys are ignored on import.
# A directory import treats each subfolder as a notebook.
# ---------------------------------------------------------------------------

JOPLIN_FM_KEYS = ("title", "updated", "created", "source", "author", "tags")


def joplin_created(upload_date: str | None) -> str | None:
    """Joplin importer date: 'YYYY-MM-DD 00:00:00Z' from an upload day."""
    raw = ymd(upload_date)
    if not raw:
        return None
    return f"{raw[0:4]}-{raw[4:6]}-{raw[6:8]} 00:00:00Z"


def joplin_tags(
    rec: dict[str, Any],
    *,
    extra: list[str] | None = None,
    default_youtube: bool = True,
    tag_channel: bool = False,
) -> list[str]:
    tags: list[str] = []
    seen: set[str] = set()

    def add(tag: str) -> None:
        t = str(tag).strip()
        if not t:
            return
        key = t.lower()
        if key in seen:
            return
        seen.add(key)
        tags.append(t)

    for t in rec.get("tags") or []:
        add(t)
    if default_youtube:
        add("youtube")
    cap = str(rec.get("captions") or "")
    if cap == "whisper" or cap.startswith("whisper"):
        add("youtube-whisper")
    if tag_channel and rec.get("channel"):
        add(str(rec["channel"]))
    for t in extra or []:
        add(t)
    return tags


def _render_joplin_body(rec: dict[str, Any], *, title: str, body_mode: str = "full") -> str:
    """Note body without YAML front matter (used by folder export and the Data API)."""
    mode = (body_mode or "full").strip().lower()
    if mode not in {"full", "transcript"}:
        raise SystemExit("--body must be 'transcript' or 'full'")
    body_parts: list[str] = [f"# {title}\n"]
    if mode == "full":
        if rec.get("description"):
            body_parts.append("## Description\n")
            body_parts.append(format_description(str(rec["description"])) + "\n")
        if rec.get("chapters"):
            lines = ["## Chapters", ""]
            for ch in rec["chapters"]:
                lines.append(_chapter_toc_line(ch, rec.get("id") or rec.get("video_id") or ""))
            body_parts.append("\n".join(lines) + "\n")
        if rec.get("description") or rec.get("chapters"):
            body_parts.append("## Transcript\n")
    body_parts.append((rec.get("transcript") or "").rstrip() + "\n")
    return "\n".join(body_parts)


def render_joplin_note(
    rec: dict[str, Any],
    *,
    extra_tags: list[str] | None = None,
    default_youtube: bool = True,
    tag_channel: bool = False,
    body: str = "full",
) -> str:
    """A Joplin-importable Markdown file: recognized FM keys, then the note body.

    `source` is the YouTube URL (Joplin stores this as source_url).
    `author` is the channel name. `created` is the upload day at 00:00 UTC.
    There is a blank line after the closing ---, as the importer requires.
    """
    title = rec.get("title") or rec.get("id") or "Untitled"
    tags = joplin_tags(
        rec,
        extra=extra_tags,
        default_youtube=default_youtube,
        tag_channel=tag_channel,
    )
    created = joplin_created(rec.get("upload_date"))
    fm = ["---", f"title: {yaml_escape(title)}"]
    if created:
        fm.append(f"created: {created}")
    url = rec.get("url") or _video_url(rec.get("id") or "")
    if url:
        fm.append(f"source: {url}")
    channel = rec.get("channel") or ""
    if channel:
        fm.append(f"author: {yaml_escape(channel)}")
    fm_text = "\n".join(fm) + "\n"
    fm_text += _yaml_str_list("tags", tags)
    fm_text += "---\n\n"
    return fm_text + _render_joplin_body(rec, title=title, body_mode=body)


def joplin_notebook_name(rec: dict[str, Any], *, notebook: str | None, by_channel: bool) -> str:
    if notebook:
        return sanitize_component(notebook, 80)
    if by_channel:
        return sanitize_component(rec.get("channel") or "unknown", 80)
    return "YouTube"


def joplin_note_filename(rec: dict[str, Any]) -> str:
    vid = rec.get("id") or "unknown"
    date = rec.get("upload_date") or "unknown-date"
    if date != "unknown-date" and ymd(date):
        d = ymd(date)
        date = f"{d[0:4]}-{d[4:6]}-{d[6:8]}" if d else date
    title = sanitize_component(rec.get("title") or vid, 80)
    return f"{date} - {title} [{vid}].md"


def export_joplin(
    records: list[dict[str, Any]],
    dest: Path,
    *,
    notebook: str | None = None,
    by_channel: bool = True,
    extra_tags: list[str] | None = None,
    default_youtube: bool = True,
    tag_channel: bool = False,
    body: str = "full",
) -> list[Path]:
    """Write a folder tree Joplin can import as Markdown + Front Matter (Directory)."""
    written: list[Path] = []
    dest.mkdir(parents=True, exist_ok=True)
    for rec in records:
        nb = joplin_notebook_name(rec, notebook=notebook, by_channel=by_channel)
        folder = dest / nb
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / joplin_note_filename(rec)
        md = render_joplin_note(
            rec,
            extra_tags=extra_tags,
            default_youtube=default_youtube,
            tag_channel=tag_channel,
            body=body,
        )
        atomic_write(path, md)
        written.append(path)
    return written


def build_joplin_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="yt_transcripts.py joplin",
        description=(
            "Export saved transcripts to Joplin: either a 'Markdown + Front Matter' "
            "import folder, or a direct push to the local Data API (Web Clipper service)."
        ),
    )
    p.add_argument(
        "dest",
        nargs="?",
        type=Path,
        help="Destination folder to import into Joplin (optional with --api)",
    )
    p.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Directory of saved transcripts (default: ./transcripts, or config)",
    )
    p.add_argument(
        "--channel",
        help="Only include videos whose channel contains this string (case-insensitive)",
    )
    p.add_argument(
        "--date-after",
        dest="date_after",
        metavar="YYYYMMDD",
        help="Only include videos uploaded on or after this date",
    )
    p.add_argument(
        "--date-before",
        dest="date_before",
        metavar="YYYYMMDD",
        help="Only include videos uploaded on or before this date",
    )
    p.add_argument(
        "--notebook",
        help="Put every note in this single notebook (instead of one per channel)",
    )
    p.add_argument(
        "--tag",
        action="append",
        dest="extra_tags",
        default=None,
        metavar="TAG",
        help="Extra tag to add on every note (repeatable)",
    )
    p.add_argument(
        "--tag-channel",
        action="store_true",
        help="Also tag each note with its channel name",
    )
    p.add_argument(
        "--no-default-tags",
        action="store_true",
        help="Do not add the default 'youtube' (and whisper) tags",
    )
    p.add_argument(
        "--body",
        choices=("transcript", "full"),
        default="full",
        help="Note body: 'full' (description, chapters, transcript) or 'transcript' (captions only)",
    )
    p.add_argument(
        "--api",
        action="store_true",
        help=(
            "Push notes to Joplin's local Data API (Web Clipper service, "
            f"default {DEFAULT_JOPLIN_URL}). Token from --token, env JOPLIN_TOKEN, "
            "or config joplin-token"
        ),
    )
    p.add_argument(
        "--api-url",
        dest="api_url",
        metavar="URL",
        help=f"Joplin Data API base URL (default: {DEFAULT_JOPLIN_URL}, or env JOPLIN_URL)",
    )
    p.add_argument(
        "--token",
        help="Joplin API token (or env JOPLIN_TOKEN / config joplin-token)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="With --api, report what would be created without writing notes",
    )
    p.add_argument(
        "--no-update",
        dest="update",
        action="store_false",
        help="With --api, skip notes already in Joplin even if the transcript changed",
    )
    p.set_defaults(update=True)
    return p


def run_joplin(args: argparse.Namespace, log, config: dict[str, Any] | None = None) -> int:
    if getattr(args, "date_after", None) and ymd(args.date_after) is None:
        log("--date-after must be YYYYMMDD or YYYY-MM-DD")
        return 2
    if getattr(args, "date_before", None) and ymd(args.date_before) is None:
        log("--date-before must be YYYYMMDD or YYYY-MM-DD")
        return 2
    use_api = bool(getattr(args, "api", False))
    dest = getattr(args, "dest", None)
    if dest is None and not use_api:
        log("joplin: dest folder is required unless you pass --api")
        return 2
    if not args.output.is_dir():
        log(f"transcripts directory not found: {args.output}")
        return 2
    records = collect_records(
        args.output,
        channel=getattr(args, "channel", None),
        date_after=getattr(args, "date_after", None),
        date_before=getattr(args, "date_before", None),
    )
    if not records:
        log(f"No matching transcripts in {args.output}")
        return 1
    body = getattr(args, "body", "full") or "full"
    extra_tags = getattr(args, "extra_tags", None)
    notebook = getattr(args, "notebook", None)
    default_youtube = not bool(getattr(args, "no_default_tags", False))
    tag_channel = bool(getattr(args, "tag_channel", False))
    rc = 0
    if dest is not None:
        written = export_joplin(
            records,
            dest,
            notebook=notebook,
            by_channel=not bool(notebook),
            extra_tags=extra_tags,
            default_youtube=default_youtube,
            tag_channel=tag_channel,
            body=body,
        )
        nbs = {p.parent.name for p in written}
        log(
            f"Wrote {len(written)} note(s) in {len(nbs)} notebook(s) to {dest}. "
            "In Joplin: File → Import → MD - Markdown + Front Matter (Directory)."
        )
    if not use_api:
        return rc
    token = resolve_joplin_token(args, config)
    api_url = resolve_joplin_url(args, config)
    if not token:
        log(
            "joplin --api needs a token: --token, env JOPLIN_TOKEN, or config joplin-token"
        )
        return 2
    client = JoplinClient(api_url, token)
    try:
        ping = client.ping()
    except JoplinAPIError as exc:
        log(str(exc))
        return 1
    if "Joplin" not in str(ping):
        log(f"  notice: unexpected /ping response: {ping!r}")
    pushed_path = Path(args.output) / JOPLIN_PUSHED_FILENAME
    stats = push_records_to_joplin(
        records,
        client,
        notebook=notebook,
        by_channel=not bool(notebook),
        extra_tags=extra_tags,
        default_youtube=default_youtube,
        tag_channel=tag_channel,
        body=body,
        pushed_path=pushed_path,
        dry_run=bool(getattr(args, "dry_run", False)),
        log=log,
        update=getattr(args, "update", True),
    )
    log(
        f"Joplin API: created={stats['created']}  updated={stats.get('updated', 0)}  "
        f"skipped={stats['skipped']}  failed={stats['failed']}  ({api_url})"
    )
    if stats["failed"]:
        rc = 1
    return rc


def search_hit_to_jsonl(hit: "SearchHit") -> dict[str, Any]:
    return {
        "id": hit.video_id,
        "title": hit.title,
        "channel": hit.channel,
        "url": hit.url,
        "seconds": hit.seconds,
        "snippet": hit.snippet,
        "file": hit.file,
    }


def write_search_jsonl(path: Path, hits: list["SearchHit"]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for hit in hits:
            fh.write(json.dumps(search_hit_to_jsonl(hit), ensure_ascii=False) + "\n")
    tmp.replace(path)




def resolve_rebuild_channel(
    out_dir: Path,
    video_id: str,
    sidecar: dict[str, Any],
) -> tuple[str, str | None]:
    """Channel for a rebuild: raw info, else existing .md front matter, else a default.

    Returns (channel, warning_or_None). A warning is set when the sidecar has
    no channel so the caller can report it. Does not rename or delete files.
    """
    raw = str(sidecar.get("channel") or sidecar.get("uploader") or "").strip()
    if raw:
        return raw, None
    warning = f"no channel in {raw_dir(out_dir).name}/{video_id}.info.json"
    old = existing_output(out_dir, video_id)
    if old is not None:
        rec = load_transcript_record(old)
        fm_ch = str((rec or {}).get("channel") or "").strip()
        if fm_ch:
            return fm_ch, warning + f"; used front matter from {old.name}"
    return "Unknown Channel", warning + "; used 'Unknown Channel'"


def rebuild_one(
    out_dir: Path,
    video_id: str,
    *,
    timestamps: bool = False,
    index: "Index | None" = None,
    subs: list[str] | None = None,
    log=None,
) -> tuple[Path, str]:
    """Regenerate a clean Markdown transcript from raw/ (or leftover _raw/).

    Writes OUT/processed/<Channel>/<filename>.md. Does not move leftover files.
    Returns (dest_path, relative_path).
    """
    sidecar = load_info_sidecar(out_dir, video_id)
    raw_label = raw_dir(out_dir).name
    if not sidecar:
        raise FileNotFoundError(f"no {raw_label}/{video_id}.info.json")
    ext = str(sidecar.get("caption_ext") or "vtt")
    cap_path = find_raw_caption(out_dir, video_id, ext)
    if cap_path is None:
        raise FileNotFoundError(f"no {raw_label} caption file for {video_id}")
    payload = cap_path.read_bytes()
    kind = str(sidecar.get("caption_kind") or "auto")
    lang = str(sidecar.get("caption_lang") or "en")
    ext = (
        "whisper.json"
        if cap_path.name.endswith(".whisper.json")
        else (cap_path.suffix.lstrip(".") or ext)
    )
    meta = extract_video_meta(sidecar)
    if kind == "whisper" or ext == "whisper.json" or cap_path.name.endswith(".whisper.json"):
        body = whisper_payload_to_transcript(
            payload, timestamps=timestamps, chapters=meta.chapters
        )
        kind = "whisper"
    else:
        body = captions_to_transcript(
            payload,
            ext,
            rolling=(kind == "auto"),
            timestamps=timestamps,
            chapters=meta.chapters,
            drop_filler=(kind == "auto"),
        )
    if not body.strip():
        raise ValueError("empty transcript after cleaning")
    caption_cues: list[Cue] = []
    try:
        if kind == "whisper" or ext == "whisper.json" or cap_path.name.endswith(".whisper.json"):
            data = json.loads(payload.decode("utf-8") if isinstance(payload, bytes) else payload)
            segs = data.get("segments") if isinstance(data, dict) else data
            caption_cues = whisper_segments_to_cues(segs or [])
        else:
            caption_cues = paragraphs_to_cues(
                payload_to_paragraphs(
                    payload,
                    ext,
                    rolling=(kind == "auto"),
                    drop_filler=(kind == "auto"),
                )
            )
    except Exception:
        caption_cues = []
    title = str(sidecar.get("title") or video_id)
    channel, channel_note = resolve_rebuild_channel(out_dir, video_id, sidecar)
    if channel_note and log:
        log(f"{video_id}  notice: {channel_note}")
    upload = parse_upload_yyyymmdd(sidecar) or ymd(str(sidecar.get("upload_date") or ""))
    duration = sidecar.get("duration")
    url = str(sidecar.get("url") or _video_url(video_id))
    dest = transcript_path(out_dir, upload, channel, title, video_id)
    rel = transcript_relpath(dest, out_dir)
    fname = dest.name
    old = existing_output(out_dir, video_id)
    md = render_markdown(
        title=title,
        channel=channel,
        upload_date=upload,
        duration=duration,
        url=url,
        video_id=video_id,
        caption_kind=kind,
        caption_lang=lang,
        body=body,
        meta=meta,
    )
    atomic_write(dest, md)
    unlink_replaced_output(old, dest, video_id=video_id)
    formats = parse_subs_value(subs)
    if formats and caption_cues:
        write_subs(dest, caption_cues, formats, out_dir=out_dir, video_id=video_id)
    if index is not None:
        index.upsert(
            video_id=video_id,
            title=title,
            channel=channel,
            date=format_upload_date(upload),
            url=url,
            file=rel,
            status="saved",
            captions=f"{kind}/{lang}/{ext}",
        )
    return dest, rel


def build_rebuild_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="yt_transcripts.py rebuild",
        description=(
            "Regenerate clean Markdown transcripts from raw/ (or a leftover "
            "_raw/) caption files and .info.json sidecars. No network."
        ),
    )
    p.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Directory containing raw/ or a leftover _raw/ (default: ./transcripts or config)",
    )
    p.add_argument(
        "--timestamps",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Prefix each paragraph with [mm:ss] (overrides config)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="List videos that would be rebuilt; don't write",
    )
    p.add_argument(
        "video_ids",
        nargs="*",
        help="Limit to these video ids (default: every id in raw/ or leftover _raw/)",
    )
    p.add_argument(
        "--subs",
        action="append",
        metavar="FMT",
        help=(
            "Also write caption sidecars next to each .md (srt, vtt, txt, or all). "
            "Repeatable or comma-separated. Built from raw cues / Whisper segments"
        ),
    )
    return p


def run_rebuild(args: argparse.Namespace, log) -> int:
    out_dir: Path = args.output
    ids = list(args.video_ids) if args.video_ids else list_raw_video_ids(out_dir)
    if not ids:
        log(f"No raw caption sidecars in {raw_dir(out_dir)}")
        return 1
    index = Index(out_dir / "index.csv")
    timestamps = bool(getattr(args, "timestamps", False))
    rebuilt = 0
    failed = 0
    for vid in ids:
        if args.dry_run:
            cap = find_raw_caption(out_dir, vid)
            info = raw_info_path(out_dir, vid)
            log(
                f"would rebuild {vid}  "
                f"(caption={'yes' if cap else 'MISSING'}, "
                f"info={'yes' if info.is_file() else 'MISSING'})"
            )
            continue
        try:
            dest, fname = rebuild_one(
                out_dir,
                vid,
                timestamps=timestamps,
                index=index,
                subs=parse_subs_value(getattr(args, "subs", None)),
                log=log,
            )
        except Exception as exc:
            log(f"{vid}  FAIL  {exc}")
            failed += 1
            continue
        rebuilt += 1
        log(f"{vid}  rebuilt  {fname}")
    if args.dry_run:
        log(f"Dry-run: {len(ids)} video(s) in {raw_dir(out_dir)}")
        return 0
    log(f"Done. rebuilt={rebuilt}  failed={failed}")
    return 1 if failed and not rebuilt else 0


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

_CLOCK_RE = re.compile(
    r"^\[?(?:(\d+):)?(\d{1,2}):(\d{2})(?:[.,](\d+))?\]?$"
)
_PARA_CLOCK_RE = re.compile(r"^\[\[?(\d+:\d{2}(?::\d{2})?)\]\]?(?:\([^)\s]*\))?\s*")


def clock_to_seconds(ts: str) -> float | None:
    """Parse [m:ss], [h:mm:ss], or the same without brackets, to seconds."""
    m = _CLOCK_RE.match(ts.strip())
    if not m:
        return None
    h, mm, ss, frac = m.group(1), m.group(2), m.group(3), m.group(4)
    # Ambiguous if only two parts: treat as m:ss (matches format_timestamp).
    minutes = int(mm)
    seconds = int(ss)
    hours = int(h) if h is not None else 0
    extra = float(f"0.{frac}") if frac else 0.0
    return hours * 3600 + minutes * 60 + seconds + extra


def youtube_url_at(video_id: str, seconds: float | None, fallback: str | None = None) -> str:
    base = _video_url(video_id, fallback)
    if seconds is None or seconds < 0:
        return base
    t = int(seconds)
    if re.search(r"[?&]t=", base):
        return base
    joiner = "&" if "?" in base else "?"
    return f"{base}{joiner}t={t}s"


def compile_search_query(query: str, *, regex: bool, case_sensitive: bool) -> re.Pattern[str]:
    flags = 0 if case_sensitive else re.IGNORECASE
    pat = query if regex else re.escape(query)
    try:
        return re.compile(pat, flags)
    except re.error as exc:
        raise SystemExit(f"invalid regex: {exc}") from exc


def snippet_around(text: str, start: int, end: int, width: int) -> str:
    """A single-line context window around [start, end), with the match marked."""
    a = max(0, start - width)
    b = min(len(text), end + width)
    def squash(s: str) -> str:
        return re.sub(r"\s+", " ", s)
    pre = squash(text[a:start])
    mid = squash(text[start:end])
    post = squash(text[end:b])
    if a > 0:
        pre = "…" + pre.lstrip()
    if b < len(text):
        post = post.rstrip() + "…"
    return f"{pre}>>{mid}<<{post}"


def paragraph_at(text: str, index: int) -> tuple[int, str]:
    """Return (paragraph_start_offset, paragraph_text) containing index."""
    a = text.rfind("\n\n", 0, index)
    start = 0 if a < 0 else a + 2
    b = text.find("\n\n", index)
    end = len(text) if b < 0 else b
    return start, text[start:end]


def timestamp_from_markdown(transcript: str, match_start: int) -> float | None:
    """Use a leading [mm:ss] on the paragraph that contains the match."""
    _, para = paragraph_at(transcript, match_start)
    m = _PARA_CLOCK_RE.match(para.lstrip())
    if not m:
        return None
    return clock_to_seconds(m.group(1))


def timestamp_from_raw(
    out_dir: Path,
    video_id: str,
    needle: str,
    *,
    case_sensitive: bool = False,
) -> float | None:
    """Locate `needle` in raw cues/paragraphs and return the start time."""
    if not needle.strip():
        return None
    sidecar = load_info_sidecar(out_dir, video_id) or {}
    ext = str(sidecar.get("caption_ext") or "")
    cap = find_raw_caption(out_dir, video_id, ext or None)
    if cap is None:
        return None
    try:
        payload = cap.read_bytes()
    except OSError:
        return None
    kind = str(sidecar.get("caption_kind") or "")
    suffix = (ext or cap.suffix.lstrip(".")).lower().lstrip(".")
    try:
        if suffix in {"json3", "srv3", "json"}:
            cues = json3_to_cues(payload)
        else:
            cues = parse_vtt(payload.decode("utf-8", errors="replace"))
        pieces = cues_to_pieces(cues, rolling=(kind == "auto"))
    except Exception:
        return None
    paras = build_paragraphs(pieces)
    if kind == "auto":
        paras = drop_filler_paragraphs(paras)
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        pat = re.compile(re.escape(needle), flags)
    except re.error:
        return None
    for start, text in paras:
        if pat.search(text):
            return start
    # Fall back: scan individual pieces
    for start, _end, text in pieces:
        if pat.search(text):
            return start
    return None


def recover_hit_timestamp(
    rec: dict[str, Any],
    transcript: str,
    match_start: int,
    match_text: str,
    out_dir: Path,
    *,
    case_sensitive: bool = False,
) -> float | None:
    ts = timestamp_from_markdown(transcript, match_start)
    if ts is not None:
        return ts
    return timestamp_from_raw(
        out_dir, rec["id"], match_text, case_sensitive=case_sensitive
    )


@dataclass
class SearchHit:
    video_id: str
    title: str
    channel: str
    url: str
    seconds: float | None
    snippet: str
    file: str


def search_records(
    records: list[dict[str, Any]],
    pattern: re.Pattern[str],
    out_dir: Path,
    *,
    context: int = 80,
    case_sensitive: bool = False,
    max_hits: int | None = None,
) -> list[SearchHit]:
    hits: list[SearchHit] = []
    for rec in records:
        transcript = rec.get("transcript") or ""
        if not transcript:
            continue
        raw_spans: list[tuple[int, int]] = []
        para_ofs: list[int] = []
        for m in pattern.finditer(transcript):
            raw_spans.append((m.start(), m.end()))
            para_ofs.append(paragraph_at(transcript, m.start())[0])
        groups = merge_match_spans(
            raw_spans,
            text_len=len(transcript),
            context=context,
            paragraph_of=para_ofs,
        )
        for group in groups:
            # Timestamp from the first (leftmost) match in the paragraph group
            anchor_start, anchor_end = group[0]
            needle = transcript[anchor_start:anchor_end]
            seconds = recover_hit_timestamp(
                rec,
                transcript,
                anchor_start,
                needle,
                out_dir,
                case_sensitive=case_sensitive,
            )
            url = youtube_url_at(rec["id"], seconds, rec.get("url"))
            hits.append(
                SearchHit(
                    video_id=rec["id"],
                    title=rec.get("title") or rec["id"],
                    channel=rec.get("channel") or "",
                    url=url,
                    seconds=seconds,
                    snippet=snippet_around_spans(transcript, group, context),
                    file=rec.get("file") or "",
                )
            )
            if max_hits is not None and len(hits) >= max_hits:
                return hits
    return hits


def format_search_hits(hits: list[SearchHit]) -> str:
    if not hits:
        return "No hits.\n"
    lines: list[str] = []
    current = None
    videos = 0
    for hit in hits:
        if hit.video_id != current:
            current = hit.video_id
            videos += 1
            if lines:
                lines.append("")
            who = hit.title
            if hit.channel:
                who = f"{hit.title}  —  {hit.channel}"
            lines.append(who)
        clock = format_timestamp(hit.seconds) if hit.seconds is not None else "[?]"
        lines.append(f"  {clock}  {hit.url}")
        lines.append(f"    {hit.snippet}")
    lines.append("")
    lines.append(f"{len(hits)} hit(s) in {videos} video(s)")
    return "\n".join(lines) + "\n"


def build_search_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="yt_transcripts.py search",
        description=(
            "Search saved transcripts for a keyword, phrase, or regex. "
            "Prints hits with context, title, and a YouTube URL "
            "(&t= when a timestamp can be recovered from [mm:ss] markers or raw/)."
        ),
    )
    p.add_argument(
        "query",
        nargs="?",
        help="Phrase to find (or a regex with --regex). Optional with --since-last-sync",
    )
    p.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Directory of saved transcripts (default: ./transcripts or config)",
    )
    p.add_argument(
        "--regex",
        action="store_true",
        help="Treat the query as a regular expression",
    )
    p.add_argument(
        "--case-sensitive",
        action="store_true",
        help="Case-sensitive match (default: case-insensitive)",
    )
    p.add_argument(
        "--context",
        type=int,
        default=80,
        metavar="N",
        help="Characters of context on each side of a hit (default: 80)",
    )
    p.add_argument(
        "--channel",
        help="Only search videos whose channel contains this string (case-insensitive)",
    )
    p.add_argument(
        "--date-after",
        dest="date_after",
        metavar="YYYYMMDD",
        help="Only search videos uploaded on or after this date",
    )
    p.add_argument(
        "--date-before",
        dest="date_before",
        metavar="YYYYMMDD",
        help="Only search videos uploaded on or before this date",
    )
    p.add_argument(
        "--max",
        dest="max_hits",
        type=int,
        metavar="N",
        help="Stop after N hits",
    )
    p.add_argument(
        "--jsonl",
        type=Path,
        metavar="FILE",
        help="Also write hits as JSONL (one object per hit)",
    )
    p.add_argument(
        "--since-last-sync",
        dest="since_last_sync",
        action="store_true",
        help="Only search videos saved in the most recent sync (see sync_state.json)",
    )
    return p


def run_search(args: argparse.Namespace, log) -> int:
    if args.context < 0:
        log("--context must be >= 0")
        return 2
    if getattr(args, "date_after", None) and ymd(args.date_after) is None:
        log("--date-after must be YYYYMMDD or YYYY-MM-DD")
        return 2
    if getattr(args, "date_before", None) and ymd(args.date_before) is None:
        log("--date-before must be YYYYMMDD or YYYY-MM-DD")
        return 2
    if not args.output.is_dir():
        log(f"transcripts directory not found: {args.output}")
        return 2
    query = (getattr(args, "query", None) or "").strip()
    since = bool(getattr(args, "since_last_sync", False))
    if not query and not since:
        log("search: a query is required unless you pass --since-last-sync")
        return 2
    records = collect_records(
        args.output,
        channel=getattr(args, "channel", None),
        date_after=getattr(args, "date_after", None),
        date_before=getattr(args, "date_before", None),
    )
    if since:
        state = load_sync_state(Path(args.output) / SYNC_STATE_FILENAME)
        ids = {str(v) for v in (state.get("video_ids") or []) if v}
        if not state:
            log(f"No sync state in {Path(args.output) / SYNC_STATE_FILENAME}. Run sync first.")
            return 2
        records = [r for r in records if r.get("id") in ids]
        stamp = state.get("last_sync") or "last sync"
        log(f"Filtering to {len(records)} video(s) from last sync ({stamp})")
    if not records:
        log(f"No matching transcripts in {args.output}")
        return 1
    if not query:
        # List the last-sync videos (no phrase to search).
        for rec in records:
            title = rec.get("title") or rec.get("id")
            url = rec.get("url") or _video_url(rec.get("id") or "")
            print(f"{title}  {url}")
        print(f"{len(records)} video(s) since last sync")
        return 0
    pattern = compile_search_query(
        query, regex=args.regex, case_sensitive=args.case_sensitive
    )
    hits = search_records(
        records,
        pattern,
        args.output,
        context=args.context,
        case_sensitive=args.case_sensitive,
        max_hits=getattr(args, "max_hits", None),
    )
    text = format_search_hits(hits)
    print(text, end="")
    jsonl_path = getattr(args, "jsonl", None)
    if jsonl_path is not None:
        write_search_jsonl(jsonl_path, hits)
        log(f"Wrote JSONL to {jsonl_path}")
    return 0 if hits else 1


# ---------------------------------------------------------------------------
# Local config (SCRIPT_DIR/yt_transcripts.local.toml) and interactive setup
# ---------------------------------------------------------------------------

LOCAL_CONFIG_BASENAME = "yt_transcripts.local.toml"
DEFAULT_VENV = Path.home() / ".venvs" / "yt-transcripts"
_PROCESSED_INDEX_STATUSES = frozenset({"saved", "no_captions"})

# Brave cookie profile candidates, in the order we offer them as a default.
_BRAVE_PROFILE_CANDIDATES = (
    Path.home() / "snap/brave/current/.config/BraveSoftware/Brave-Browser",
    Path.home() / ".var/app/com.brave.Browser/config/BraveSoftware/Brave-Browser",
    Path.home() / ".config/BraveSoftware/Brave-Browser",
)

# Optional override so tests (and wrappers) can pin the script directory.
# Also honoured via env YT_TRANSCRIPTS_SCRIPT_DIR.
_SCRIPT_DIR_OVERRIDE: Path | None = None


def script_dir() -> Path:
    if _SCRIPT_DIR_OVERRIDE is not None:
        return Path(_SCRIPT_DIR_OVERRIDE)
    env = os.environ.get("YT_TRANSCRIPTS_SCRIPT_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return Path(__file__).resolve().parent


def local_config_path() -> Path:
    return script_dir() / LOCAL_CONFIG_BASENAME


def default_output_dir() -> Path:
    return script_dir() / "output"


def detect_brave_profile() -> Path | None:
    """Return the first existing Brave profile directory, if any."""
    for path in _BRAVE_PROFILE_CANDIDATES:
        try:
            if path.is_dir():
                return path
        except OSError:
            continue
    return None


def default_cookies_spec() -> str:
    profile = detect_brave_profile()
    if profile is not None:
        return f"brave:{profile}"
    return "brave"


@dataclass
class LocalSettings:
    output: Path
    venv: Path
    cookies_from_browser: str
    pending_playlist: str
    path: Path

    def as_toml_data(self) -> dict[str, str]:
        return {
            "output": str(self.output),
            "venv": str(self.venv),
            "cookies-from-browser": self.cookies_from_browser,
            "pending-playlist": self.pending_playlist,
        }


def _toml_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def format_local_toml(data: dict[str, str]) -> str:
    lines = [
        "# yt_transcripts local settings. Generated automatically — re-run the",
        "# script to change these; you should not need to edit this file.",
        f"output = {_toml_quote(str(data.get('output', '')))}",
        f"venv = {_toml_quote(str(data.get('venv', '')))}",
        f"cookies-from-browser = {_toml_quote(str(data.get('cookies-from-browser', data.get('cookies_from_browser', ''))))}",
        f"pending-playlist = {_toml_quote(str(data.get('pending-playlist', data.get('pending_playlist', ''))))}",
        "",
    ]
    return "\n".join(lines)


def write_local_toml(path: Path, data: dict[str, str]) -> None:
    atomic_write(path, format_local_toml(data))


def _unquote_toml_basic(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        inner = val[1:-1]
        out: list[str] = []
        i = 0
        while i < len(inner):
            if inner[i] == "\\" and i + 1 < len(inner):
                nxt = inner[i + 1]
                out.append(nxt)
                i += 2
                continue
            out.append(inner[i])
            i += 1
        return "".join(out)
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1]
    return val


def read_local_toml(path: Path) -> dict[str, str]:
    """Read our flat local TOML (string keys). Does not need tomllib."""
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("["):
            continue
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = normalize_config_key(key)
        out[key] = _unquote_toml_basic(val)
    return out


def parse_local_settings(data: dict[str, str], *, path: Path) -> LocalSettings:
    output = Path(data.get("output") or default_output_dir()).expanduser()
    venv = Path(data.get("venv") or DEFAULT_VENV).expanduser()
    cookies = (data.get("cookies_from_browser") or data.get("cookies-from-browser") or "").strip()
    pending = (data.get("pending_playlist") or data.get("pending-playlist") or "").strip()
    return LocalSettings(
        output=output,
        venv=venv,
        cookies_from_browser=cookies,
        pending_playlist=pending,
        path=path,
    )


@dataclass
class PromptIO:
    """Injectable stdin/TTY so tests can drive first-run prompts."""

    input_fn: Any = None
    stderr: TextIO = field(default_factory=lambda: sys.stderr)

    def isatty(self) -> bool:
        custom = getattr(self, "_isatty", None)
        if custom is not None:
            return bool(custom)
        return bool(getattr(sys.stdin, "isatty", lambda: False)())

    def ask(self, question: str, default: str = "") -> str:
        shown = f"{question} [{default}]: " if default else f"{question}: "
        if self.input_fn is not None:
            # Tests supply a callable that receives the question (no default).
            raw = self.input_fn(question)
            if raw is None:
                raw = ""
            return str(raw).strip() or default
        if not self.isatty():
            raise SystemExit(
                f"Missing local setting for {question.lower()}. "
                f"Run this script from a terminal so it can prompt, or create "
                f"{local_config_path()} by running it once interactively."
            )
        self.stderr.write(shown)
        self.stderr.flush()
        try:
            line = sys.stdin.readline()
        except EOFError as exc:
            raise SystemExit(
                f"No input for {question.lower()}. Run from a terminal, or "
                f"create {local_config_path()} interactively first."
            ) from exc
        if line == "":
            raise SystemExit(
                f"No input for {question.lower()}. Run from a terminal, or "
                f"create {local_config_path()} interactively first."
            )
        return line.strip() or default


def load_local_settings() -> LocalSettings | None:
    path = local_config_path()
    if not path.is_file():
        return None
    return parse_local_settings(read_local_toml(path), path=path)


def save_local_settings(settings: LocalSettings) -> None:
    write_local_toml(settings.path, settings.as_toml_data())


def ensure_local_settings(
    log,
    *,
    io: PromptIO | None = None,
    prompt_playlist: bool = False,
) -> LocalSettings:
    """Load or interactively create SCRIPT_DIR/yt_transcripts.local.toml."""
    io = io or PromptIO()
    path = local_config_path()
    existing = load_local_settings()
    created = existing is None
    if existing is None:
        log(f"No local config found. Creating {path}")
        data: dict[str, str] = {}
    else:
        data = existing.as_toml_data()

    output_default = data.get("output") or str(default_output_dir())
    if "output" not in data or not str(data.get("output") or "").strip():
        data["output"] = io.ask("Output directory", output_default)
    venv_default = data.get("venv") or str(DEFAULT_VENV)
    if "venv" not in data or not str(data.get("venv") or "").strip():
        data["venv"] = io.ask("Python virtualenv", venv_default)
    if "cookies-from-browser" not in data:
        detected = detect_brave_profile()
        default = default_cookies_spec()
        if detected is not None:
            log(f"Brave profile detected: {detected}")
        data["cookies-from-browser"] = io.ask(
            "Cookies from browser (Brave profile, or 'none' to skip)",
            default,
        )

    settings = parse_local_settings(data, path=path)
    if settings.cookies_from_browser.lower() in {"none", "off", "false", "-"}:
        settings.cookies_from_browser = ""
    if not settings.output:
        settings.output = default_output_dir()
    if not settings.venv:
        settings.venv = DEFAULT_VENV
    save_local_settings(settings)
    if created:
        log(f"Saved settings to {path}")
    return settings


def update_pending_playlist(settings: LocalSettings, url: str | None) -> LocalSettings:
    settings.pending_playlist = (url or "").strip()
    save_local_settings(settings)
    return settings


def resolve_playlist_url(
    cli_url: str | None,
    settings: LocalSettings,
    log,
    *,
    io: PromptIO | None = None,
) -> str:
    """CLI url wins (and is saved as pending). Else resume pending. Else prompt."""
    io = io or PromptIO()
    if cli_url and cli_url.strip():
        url = cli_url.strip()
        update_pending_playlist(settings, url)
        log(f"Saved pending playlist: {url}")
        return url
    if settings.pending_playlist:
        log(f"Resuming pending playlist: {settings.pending_playlist}")
        return settings.pending_playlist
    url = io.ask("Playlist URL (paste a YouTube playlist or video URL)", "")
    if not url:
        raise SystemExit(
            "No playlist URL given. Pass one on the command line or paste it when prompted."
        )
    update_pending_playlist(settings, url)
    log(f"Saved pending playlist: {url}")
    return url


def venv_python(venv: Path | str | None) -> Path | None:
    if not venv:
        return None
    path = Path(venv).expanduser() / "bin" / "python"
    return path if path.is_file() and os.access(path, os.X_OK) else None


def maybe_reexec_in_venv(venv: Path | str | None, argv: list[str]) -> None:
    """Re-exec under the configured venv interpreter if we are not already it."""
    target = venv_python(venv)
    if target is None:
        return
    try:
        current = Path(sys.executable).resolve()
        if current == target.resolve():
            return
    except OSError:
        pass
    os.environ["YT_TRANSCRIPTS_SCRIPT_DIR"] = str(script_dir())
    os.execv(str(target), [str(target), str(Path(__file__).resolve()), *argv])


def is_index_processed(row: dict[str, str] | None, *, retry_missing: bool = False) -> bool:
    if not row:
        return False
    status = (row.get("status") or "").strip().lower()
    if status == "saved":
        return True
    if status == "no_captions" and not retry_missing:
        return True
    return False


def video_is_processed(
    video_id: str,
    index: "Index | None",
    out_dir: Path,
    *,
    retry_missing: bool = False,
    force: bool = False,
) -> bool:
    """True if this id is already done (index status or an existing *[id].md)."""
    if force or not video_id:
        return False
    if index is not None and is_index_processed(index.get(video_id), retry_missing=retry_missing):
        return True
    # Fallback for older dirs whose files never made it into index.csv
    return existing_output(out_dir, video_id) is not None


def partition_processed_refs(
    refs: list["VideoRef"],
    index: "Index | None",
    out_dir: Path,
    *,
    retry_missing: bool = False,
    force: bool = False,
) -> tuple[list["VideoRef"], list["VideoRef"]]:
    """Split refs into (todo, already_processed)."""
    todo: list[VideoRef] = []
    done: list[VideoRef] = []
    for ref in refs:
        if ref.resolve_error:
            todo.append(ref)
            continue
        if video_is_processed(
            ref.video_id,
            index,
            out_dir,
            retry_missing=retry_missing,
            force=force,
        ):
            done.append(ref)
        else:
            todo.append(ref)
    return todo, done


def playlist_unprocessed_ids(
    video_ids: list[str],
    index: "Index | None",
    out_dir: Path,
    *,
    retry_missing: bool = False,
    force: bool = False,
) -> list[str]:
    return [
        vid
        for vid in video_ids
        if not video_is_processed(
            vid, index, out_dir, retry_missing=retry_missing, force=force
        )
    ]


def pending_playlist_complete(
    video_ids: list[str],
    index: "Index | None",
    out_dir: Path,
    *,
    retry_missing: bool = False,
) -> bool:
    """True when every listed id is saved or (unless retrying) no_captions."""
    if not video_ids:
        return False
    return not playlist_unprocessed_ids(
        video_ids, index, out_dir, retry_missing=retry_missing
    )



# ---------------------------------------------------------------------------
# Config file: ./yt_transcripts.toml then ~/.config/yt_transcripts/yt_transcripts.toml
# ---------------------------------------------------------------------------

CONFIG_BASENAME = "yt_transcripts.toml"
CONFIG_KEYS = (
    "output",
    "sleep",
    "jitter",
    "cookies_from_browser",
    "limit",
    "stop_after_known",
    "timestamps",
    "keep_raw",
    "date_stop_after",
    "workers",
    "whisper",
    "whisper_model",
    "quiet",
    "subs",
    "joplin_token",
    "joplin_url",
    "ntfy",
    "ntfy_topic",
    "ntfy_server",
    "ntfy_token",
)

DOWNLOAD_DEFAULTS: dict[str, Any] = {
    "output": Path("transcripts"),
    "sleep": 4.0,
    "jitter": 2.0,
    "stop_after_known": 20,
    "timestamps": False,
    "keep_raw": False,
    "date_stop_after": 3,
    "workers": DEFAULT_WORKERS,
    "quiet": False,
}


def config_search_paths() -> list[Path]:
    return [
        Path.cwd() / CONFIG_BASENAME,
        Path.home() / ".config" / "yt_transcripts" / CONFIG_BASENAME,
    ]


def normalize_config_key(key: str) -> str:
    return key.strip().replace("-", "_")


def normalize_config(data: dict[str, Any]) -> dict[str, Any]:
    """Accept hyphen or underscore keys; ignore unknown keys."""
    out: dict[str, Any] = {}
    for raw_key, val in data.items():
        key = normalize_config_key(str(raw_key))
        if key not in CONFIG_KEYS:
            continue
        out[key] = val
    return out


def load_toml_file(path: Path) -> dict[str, Any]:
    try:
        import tomllib
    except ImportError:
        raise SystemExit(
            f"Found config {path} but tomllib requires Python 3.11+. "
            "Upgrade Python, or remove/rename the config file and pass flags on the CLI."
        )
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except OSError as exc:
        raise SystemExit(f"cannot read config {path}: {exc}") from exc
    except Exception as exc:
        raise SystemExit(f"invalid TOML in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise SystemExit(f"invalid config {path}: expected a table at the top level")
    cfg = normalize_config(data)
    cfg["watch"] = parse_watch_tables(data.get("watch"))
    cfg["saved_search"] = parse_saved_searches(
        data.get("saved-search") or data.get("saved_search")
    )
    return cfg


def load_config(explicit: Path | None = None) -> tuple[dict[str, Any], Path | None]:
    """Load config, overlaying SCRIPT_DIR/yt_transcripts.local.toml.

    Search order for the shared file: ``--config``, then ./yt_transcripts.toml,
    then ~/.config/yt_transcripts/yt_transcripts.toml. The local file next to
    the scripts (output, venv, cookies, pending playlist) is then overlaid so
    user-specific paths win and still apply when you run from another cwd.
    """
    shared: dict[str, Any] = {}
    shared_path: Path | None = None
    if explicit is not None:
        if not explicit.is_file():
            raise SystemExit(f"config file not found: {explicit}")
        shared, shared_path = load_toml_file(explicit), explicit
    else:
        for path in config_search_paths():
            if path.is_file():
                shared, shared_path = load_toml_file(path), path
                break
    local_path = local_config_path()
    if local_path.is_file():
        local = read_local_toml(local_path)
        if local.get("output"):
            shared["output"] = local["output"]
        if local.get("cookies_from_browser") or local.get("cookies-from-browser"):
            shared["cookies_from_browser"] = (
                local.get("cookies_from_browser") or local.get("cookies-from-browser")
            )
        if local.get("venv"):
            shared["venv"] = local["venv"]
        if "pending_playlist" in local or "pending-playlist" in local:
            shared["pending_playlist"] = (
                local.get("pending_playlist") or local.get("pending-playlist") or ""
            )
        return shared, local_path
    return shared, shared_path


def coerce_config_value(key: str, val: Any) -> Any:
    if val is None:
        return None
    if key == "output":
        return Path(val)
    if key in {"sleep", "jitter"}:
        return float(val)
    if key in {"limit", "stop_after_known", "date_stop_after", "workers"}:
        return int(val)
    if key in {"timestamps", "keep_raw", "whisper", "quiet"}:
        if not isinstance(val, bool):
            raise SystemExit(f"config key {key} must be a boolean (true/false)")
        return val
    if key == "whisper_model":
        return str(val)
    if key == "subs":
        return parse_subs_value(val)
    if key == "cookies_from_browser":
        if isinstance(val, (tuple, list)):
            return tuple(val)
        return parse_cookies_from_browser(str(val))
    if key in {"joplin_token", "joplin_url", "ntfy_topic", "ntfy_server", "ntfy_token"}:
        return str(val)
    if key == "ntfy":
        if not isinstance(val, bool):
            raise SystemExit("config key ntfy must be a boolean (true/false)")
        return val
    return val


def apply_config_and_defaults(
    args: argparse.Namespace,
    config: dict[str, Any],
    *,
    keys: tuple[str, ...] | None = None,
) -> argparse.Namespace:
    """Fill any args still set to None from config, then from DOWNLOAD_DEFAULTS.

    CLI values already on the namespace (not None) win.
    """
    wanted = keys if keys is not None else tuple(DOWNLOAD_DEFAULTS.keys()) + (
        "cookies_from_browser",
        "limit",
        "whisper",
        "whisper_model",
        "workers",
        "quiet",
        "subs",
    )
    for key in wanted:
        if not hasattr(args, key):
            continue
        current = getattr(args, key)
        if current is not None:
            continue
        if key in config:
            setattr(args, key, coerce_config_value(key, config[key]))
            continue
        if key in DOWNLOAD_DEFAULTS:
            setattr(args, key, DOWNLOAD_DEFAULTS[key])
    return args


def parse_download_argv(
    argv: list[str] | None = None,
    *,
    config: dict[str, Any] | None = None,
    config_file: Path | None = None,
) -> argparse.Namespace:
    """Parse download CLI, apply config + defaults. Used by main and tests."""
    if argv is not None:
        argv = normalize_whisper_argv(list(argv))
    args = build_parser().parse_args(argv)
    cli_stop_explicit = args.stop_after_known is not None
    if config is None:
        explicit = config_file if config_file is not None else getattr(args, "config", None)
        config, _loaded = load_config(explicit)
    config = config or {}
    args.stop_after_known_explicit = cli_stop_explicit or ("stop_after_known" in config)
    apply_config_and_defaults(args, config)
    validate_args(args)
    return args



def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="yt_transcripts.py",
        description=(
            "Download YouTube transcripts in bulk as clean Markdown. "
            "You run this locally and keep the files (e.g. on Synology Drive)."
        ),
    )
    p.add_argument(
        "urls",
        nargs="*",
        help="Video, playlist, or channel URLs, and/or ytsearchN:query",
    )
    p.add_argument(
        "-f",
        "--url-file",
        dest="url_file",
        type=Path,
        help="Text file of URLs (one per line; # comments allowed)",
    )
    p.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output directory (default: ./transcripts, or config)",
    )
    p.add_argument(
        "--limit",
        type=int,
        metavar="N",
        help="Stop after N NEW transcripts saved (already-saved videos do not count)",
    )
    p.add_argument(
        "--date-after",
        dest="date_after",
        metavar="YYYYMMDD",
        help=(
            "Skip videos uploaded before this date. On newest-first channel "
            "listings, stop that source after --date-stop-after consecutive older entries"
        ),
    )
    p.add_argument(
        "--timestamps",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Prefix each paragraph with a coarse [mm:ss] marker (default: off, or config)",
    )
    p.add_argument(
        "--sleep",
        type=float,
        default=None,
        help="Seconds to wait between videos (default: 4, or config). Use 0 to disable",
    )
    p.add_argument(
        "--jitter",
        type=float,
        default=None,
        help="Extra random seconds added to --sleep (default: 2, or config)",
    )
    p.add_argument(
        "--retries",
        type=int,
        default=5,
        help="Retries on 429/5xx with exponential backoff (default: 5)",
    )
    p.add_argument(
        "--retry-base",
        type=float,
        default=30.0,
        help="Base wait in seconds for 429 backoff (default: 30; then 60, 120, ...)",
    )
    p.add_argument(
        "--cookies-from-browser",
        dest="cookies_from_browser",
        metavar="BROWSER[+KEYRING][:PROFILE][::CONTAINER]",
        type=parse_cookies_from_browser,
        help="Pass through to yt-dlp, e.g. firefox, chromium, chrome:Profile\\ 1",
    )
    p.add_argument(
        "--cookies",
        type=Path,
        help="Netscape cookies.txt (alternative to --cookies-from-browser)",
    )
    p.add_argument(
        "--stop-after-known",
        dest="stop_after_known",
        type=int,
        default=None,
        metavar="N",
        help=(
            "For newest-first listings, stop that source after N already-saved "
            "videos in a row (default: 20, or config). 0 disables. The default is "
            "not applied to relevance searches or curator playlists unless you set this flag"
        ),
    )
    p.add_argument(
        "--scan-max",
        dest="scan_max",
        type=int,
        metavar="N",
        help=(
            "Max playlist/channel entries to inspect per source (newest first). "
            "Default: max(200, --limit + --stop-after-known) when --limit is set; "
            "no cap otherwise"
        ),
    )
    p.add_argument(
        "--combine",
        dest="combine",
        type=Path,
        metavar="FILE",
        help="After the run (or alone, with -o), write a combined Markdown file of saved transcripts",
    )
    p.add_argument(
        "--jsonl",
        type=Path,
        metavar="FILE",
        help="With --combine, also write JSONL (one video per line)",
    )
    p.add_argument(
        "--keep-raw",
        dest="keep_raw",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Save raw captions and a .info.json sidecar under raw/ (or leftover _raw/) for later rebuild (default: off, or config)",
    )
    p.add_argument(
        "--date-stop-after",
        dest="date_stop_after",
        type=int,
        default=None,
        metavar="N",
        help=(
            "On newest-first listings, stop a source after N consecutive videos "
            "older than --date-after (default: 3). 0 disables early stop"
        ),
    )
    p.add_argument(
        "--config",
        type=Path,
        help="TOML config file (default: ./yt_transcripts.toml then ~/.config/yt_transcripts/yt_transcripts.toml)",
    )
    p.add_argument(
        "--workers",
        type=int,
        default=None,
        metavar="N",
        help=(
            f"Parallel downloads (default: {DEFAULT_WORKERS}, or config). "
            f"Capped at {MAX_WORKERS}. A shared rate limiter honors --sleep/--jitter; "
            "a 429 cooldown pauses every worker"
        ),
    )
    p.add_argument(
        "--whisper",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "If a video has no English captions, transcribe audio locally with "
            "faster-whisper (optional extra: pip install -r requirements-whisper.txt). "
            f"Model from --whisper-model (default: {DEFAULT_WHISPER_MODEL}). "
            "CPU + int8. Audio is downloaded to a temp dir and deleted after. "
            "Legacy form '--whisper tiny' still works if the next token is a model name; "
            "a following URL is not treated as a model. --no-whisper disables a config default"
        ),
    )
    p.add_argument(
        "--whisper-model",
        dest="whisper_model",
        metavar="MODEL",
        default=None,
        help=(
            f"faster-whisper model name or path (default: {DEFAULT_WHISPER_MODEL}). "
            "Implies --whisper"
        ),
    )
    p.add_argument(
        "--whisper-only-missing",
        dest="whisper_only_missing",
        action="store_true",
        help="Only run Whisper when there are no usable English captions (default when --whisper is set)",
    )
    p.add_argument(
        "--whisper-force",
        dest="whisper_force",
        action="store_true",
        help="Run Whisper even when English captions exist (overrides --whisper-only-missing)",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Redownload even if the transcript file already exists",
    )
    p.add_argument(
        "--retry-missing",
        action="store_true",
        help="Retry videos recorded as no_captions in index.csv",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve inputs and print what would be fetched; don't write transcripts",
    )
    p.add_argument(
        "--quiet",
        action="store_true",
        default=None,
        help=(
            "Hide the progress/ETA line and routine per-video status "
            "(errors, notices, and a final summary still print)"
        ),
    )
    p.add_argument(
        "--subs",
        action="append",
        metavar="FMT",
        help=(
            "Write caption sidecars next to each .md (srt, vtt, txt, or all). "
            "Repeatable or comma-separated. Built from cleaned cues or Whisper segments"
        ),
    )
    p.add_argument(
        "--version",
        action="version",
        version=f"yt_transcripts {__version__}",
    )
    return p


def build_sync_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="yt_transcripts.py sync",
        description=(
            "Sync every source in a watchlist (config [[watch]] tables, or watchlist.txt). "
            "Each source is walked newest-first with --stop-after-known. "
            "A lock file prevents overlapping runs; a summary is appended to sync_log.md."
        ),
    )
    p.add_argument(
        "--watchlist",
        type=Path,
        help="URL list (one per line, # comments). Overrides config [[watch]]",
    )
    p.add_argument(
        "--lock-file",
        dest="lock_file",
        type=Path,
        help=f"Exclusive lock (default: {{output}}/{SYNC_LOCK_FILENAME})",
    )
    p.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output directory (default: ./transcripts, or config)",
    )
    p.add_argument(
        "--config",
        type=Path,
        help="TOML config file",
    )
    p.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="Max new transcripts per source (overridden by [[watch]] limit)",
    )
    p.add_argument(
        "--date-after",
        dest="date_after",
        metavar="YYYYMMDD",
        help="Skip older uploads (overridden by [[watch]] date-after)",
    )
    p.add_argument(
        "--stop-after-known",
        dest="stop_after_known",
        type=int,
        default=None,
        metavar="N",
        help="Stop a source after N already-saved videos in a row (default: 20, or config)",
    )
    p.add_argument("--scan-max", dest="scan_max", type=int, metavar="N")
    p.add_argument("--sleep", type=float, default=None)
    p.add_argument("--jitter", type=float, default=None)
    p.add_argument("--workers", type=int, default=None, metavar="N")
    p.add_argument(
        "--quiet",
        action="store_true",
        default=None,
        help="Hide routine per-video status; print a run summary",
    )
    p.add_argument("--dry-run", action="store_true", help="Resolve and list, don't write transcripts")
    p.add_argument(
        "--whisper",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Local faster-whisper fallback when captions are missing",
    )
    p.add_argument("--whisper-model", dest="whisper_model", default=None, metavar="MODEL")
    p.add_argument(
        "--cookies-from-browser",
        dest="cookies_from_browser",
        metavar="BROWSER[+KEYRING][:PROFILE][::CONTAINER]",
        type=parse_cookies_from_browser,
    )
    p.add_argument("--cookies", type=Path)
    p.add_argument(
        "--timestamps",
        action=argparse.BooleanOptionalAction,
        default=None,
    )
    p.add_argument(
        "--keep-raw",
        dest="keep_raw",
        action=argparse.BooleanOptionalAction,
        default=None,
    )
    p.add_argument("--subs", action="append", metavar="FMT")
    p.add_argument("--force", action="store_true")
    p.add_argument("--retry-missing", action="store_true")
    p.add_argument(
        "--api",
        action="store_true",
        help="After saving, push new transcripts to the Joplin Data API",
    )
    p.add_argument("--api-url", dest="api_url", metavar="URL")
    p.add_argument("--token", help="Joplin API token (or env JOPLIN_TOKEN)")
    p.add_argument(
        "--body",
        choices=("transcript", "full"),
        default="full",
        help="Joplin note body when using --api (default: full)",
    )
    p.add_argument(
        "--no-update",
        dest="update",
        action="store_false",
        help="With --api, skip notes already in Joplin even if the transcript changed",
    )
    p.set_defaults(update=True)
    p.add_argument(
        "--doctor",
        action="store_true",
        help="Preflight: warn (and ntfy if configured) when yt-dlp is stale; abort if missing",
    )
    p.add_argument(
        "--ntfy-topic",
        dest="ntfy_topic",
        help="ntfy topic (enables notifications; or config ntfy-topic / env NTFY_TOPIC)",
    )
    p.add_argument("--ntfy-server", dest="ntfy_server", help="ntfy server URL (default: https://ntfy.sh)")
    p.add_argument("--ntfy-token", dest="ntfy_token", help="ntfy access token (or env NTFY_TOKEN)")
    p.add_argument(
        "--no-ntfy",
        dest="ntfy",
        action="store_false",
        default=None,
        help="Disable ntfy even if a topic is configured",
    )
    return p


def source_to_args(base: argparse.Namespace, src: WatchSource) -> argparse.Namespace:
    """Copy download args and apply per-source overrides."""
    args = copy.copy(base)
    args.urls = [src.url]
    args.url_file = None
    args.combine = None
    if src.limit is not None:
        args.limit = src.limit
    if src.date_after is not None:
        args.date_after = src.date_after
    if src.whisper is not None:
        args.whisper = src.whisper
    if src.whisper_model:
        args.whisper_model = src.whisper_model
        if src.whisper is None and getattr(args, "whisper", None) is None:
            args.whisper = True
    if src.stop_after_known is not None:
        args.stop_after_known = src.stop_after_known
        args.stop_after_known_explicit = True
    args._watch_notebook = src.notebook
    args._watch_tags = list(src.tags)
    return args


def _records_from_saved_items(out_dir: Path, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    recs: list[dict[str, Any]] = []
    for it in items:
        vid = it.get("id") or ""
        path = existing_output(out_dir, vid) if vid else None
        rec = load_transcript_record(path) if path else None
        if rec is None:
            rec = {
                "id": vid,
                "title": it.get("title") or vid,
                "url": it.get("url") or _video_url(vid),
                "upload_date": it.get("date") or "",
                "transcript": "",
                "channel": "",
            }
        recs.append(rec)
    return recs


def run_sync(args: argparse.Namespace, log, config: dict[str, Any] | None = None) -> int:
    config = config or {}
    if getattr(args, "date_after", None):
        parsed = ymd(args.date_after)
        if not parsed:
            log("--date-after must be YYYYMMDD or YYYY-MM-DD")
            return 2
        args.date_after = parsed
    sources = load_watch_sources(args, config)
    if not sources:
        log(
            "No watch sources. Add [[watch]] tables to the config, pass --watchlist FILE, "
            "or create watchlist.txt / watchlist.toml in the current directory (or the output dir)."
        )
        return 2
    if args.output is None:
        args.output = Path("transcripts")
    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    lock_path = Path(args.lock_file) if getattr(args, "lock_file", None) else out_dir / SYNC_LOCK_FILENAME
    lock = RunLock(lock_path)
    if not lock.acquire():
        log(f"Another sync already holds {lock_path}; exiting.")
        return 0
    started = datetime.now()
    results: list[dict[str, Any]] = []
    any_fail = False
    interrupted = False
    doctor_status: tuple[str, str] | None = None
    search_groups: list[dict[str, Any]] = []
    try:
        if getattr(args, "doctor", False):
            doctor_status = inspect_ytdlp()
            level, detail = doctor_status
            log(f"yt-dlp: {level} — {detail}")
            if level == "fail":
                maybe_notify_sync(args, config, log, [], doctor=doctor_status)
                append_sync_log(
                    out_dir / SYNC_LOG_FILENAME,
                    format_sync_log_entry(started, [], doctor=doctor_status),
                )
                return 1
            if level == "warn":
                log("  notice: continuing, but YouTube often breaks stale yt-dlp. pip install -U yt-dlp")

        for i, src in enumerate(sources, 1):
            log(f"=== [{i}/{len(sources)}] {src.label()} ===")
            src_args = source_to_args(args, src)
            try:
                rc = run(src_args, log)
            except KeyboardInterrupt:
                interrupted = True
                rc = 130
            counts = getattr(src_args, "_run_counts", None) or Counts()
            notes: list[str] = []
            if src.notebook:
                notes.append(f"notebook={src.notebook}")
            if src.tags:
                notes.append("tags=" + ",".join(src.tags))
            if rc == 130:
                notes.append("interrupted")
                interrupted = True
            elif rc == 1 or counts.failed:
                notes.append(f"exit={rc}" if rc not in (0, 1) else "errors")
                any_fail = True
            elif rc not in (0, 2):
                notes.append(f"exit={rc}")
                any_fail = True
            results.append(
                {
                    "label": src.label(),
                    "url": src.url,
                    "saved": counts.saved,
                    "skipped": counts.skipped,
                    "failed": counts.failed,
                    "no_captions": counts.no_captions,
                    "notes": "; ".join(notes),
                    "saved_items": list(counts.saved_items),
                    "source": src,
                    "rc": rc,
                }
            )
            if interrupted:
                break

        if getattr(args, "api", False) and not interrupted:
            token = resolve_joplin_token(args, config)
            api_url = resolve_joplin_url(args, config)
            if not token:
                log(
                    "sync --api needs a token: --token, env JOPLIN_TOKEN, or config joplin-token"
                )
                any_fail = True
            else:
                client = JoplinClient(api_url, token)
                try:
                    client.ping()
                except JoplinAPIError as exc:
                    log(str(exc))
                    any_fail = True
                else:
                    pushed_path = out_dir / JOPLIN_PUSHED_FILENAME
                    body = getattr(args, "body", "full") or "full"
                    for row in results:
                        items = row.get("saved_items") or []
                        if not items:
                            continue
                        recs = _records_from_saved_items(out_dir, items)
                        src = row["source"]
                        stats = push_records_to_joplin(
                            recs,
                            client,
                            notebook=src.notebook,
                            by_channel=not bool(src.notebook),
                            extra_tags=src.tags or None,
                            body=body,
                            pushed_path=pushed_path,
                            dry_run=bool(getattr(args, "dry_run", False)),
                            log=log,
                            update=getattr(args, "update", True),
                        )
                        extra = (
                            f"joplin created={stats['created']} "
                            f"updated={stats.get('updated', 0)} "
                            f"skipped={stats['skipped']} failed={stats['failed']}"
                        )
                        row["notes"] = (str(row.get("notes") or "") + "; " + extra).strip("; ")
                        if stats["failed"]:
                            any_fail = True

        all_items = [it for row in results for it in (row.get("saved_items") or [])]
        saved_searches = parse_saved_searches((config or {}).get("saved_search"))
        if all_items and saved_searches and not interrupted:
            recs = _records_from_saved_items(out_dir, all_items)
            search_groups = run_saved_searches(recs, saved_searches, out_dir)
            for group in search_groups:
                n = len(group.get("hits") or [])
                log(f"saved-search {group['name']}: {n} hit(s) in new videos")

        if not interrupted:
            save_sync_state(
                out_dir / SYNC_STATE_FILENAME,
                started=started,
                video_ids=[it["id"] for it in all_items if it.get("id")],
            )

        log_path = out_dir / SYNC_LOG_FILENAME
        append_sync_log(
            log_path,
            format_sync_log_entry(
                started,
                results,
                search_groups=search_groups or None,
                doctor=doctor_status,
            ),
        )
        log(f"Wrote sync log to {log_path}")
        maybe_notify_sync(
            args,
            config,
            log,
            results,
            search_groups=search_groups or None,
            doctor=doctor_status,
        )
        if interrupted:
            return 130
        return 1 if any_fail else 0
    finally:
        lock.release()


def build_watch_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output directory (used to locate watchlist.toml / watchlist.txt)",
    )
    common.add_argument("--config", type=Path, help="TOML config file")
    common.add_argument(
        "--watchlist",
        type=Path,
        help="Watchlist file to read/write (overrides the default search)",
    )
    common.add_argument(
        "--dest",
        type=Path,
        help="Alias for --watchlist: file to write when importing or editing",
    )
    p = argparse.ArgumentParser(
        prog="yt_transcripts.py watch",
        description=(
            "Manage the watchlist: import Google Takeout subscriptions.csv or OPML, "
            "and list/add/remove sources (deduped by channel id)."
        ),
        parents=[common],
    )
    sub = p.add_subparsers(dest="watch_cmd", required=True)
    imp = sub.add_parser(
        "import",
        parents=[common],
        help="Import YouTube subscriptions from Google Takeout subscriptions.csv, a Takeout zip/folder, or OPML",
    )
    imp.add_argument("file", type=Path, help="subscriptions.csv, .opml/.xml, a Takeout zip, or a folder containing the CSV")
    addp = sub.add_parser("add", parents=[common], help="Add a channel or playlist URL")
    addp.add_argument("url", help="Channel, uploads playlist, or videos-tab URL")
    addp.add_argument("--name", help="Display name")
    addp.add_argument("--notebook", help="Joplin notebook for sync --api")
    addp.add_argument("--tag", action="append", dest="tags", metavar="TAG")
    sub.add_parser("list", parents=[common], help="Show current watch sources")
    rem = sub.add_parser("remove", parents=[common], help="Remove a source by channel id, URL, or name")
    rem.add_argument("query", help="Channel id (UC…), URL substring, or name")
    return p


def run_watch(
    args: argparse.Namespace,
    log,
    config: dict[str, Any] | None = None,
    config_path: Path | None = None,
) -> int:
    config = config or {}
    cmd = getattr(args, "watch_cmd", None)
    store = resolve_watch_store_path(args, config, config_path)

    if cmd == "list":
        sources = load_watch_sources(args, config)
        if not sources and store.is_file():
            sources = load_watch_file(store)
        if not sources:
            log("No watch sources.")
            return 1
        for src in sources:
            cid = src.channel_id or extract_channel_id(src.url) or ""
            bits = [src.label()]
            if cid:
                bits.append(cid)
            bits.append(src.url)
            extra = []
            if src.limit is not None:
                extra.append(f"limit={src.limit}")
            if src.notebook:
                extra.append(f"notebook={src.notebook}")
            if src.tags:
                extra.append("tags=" + ",".join(src.tags))
            line = "  ".join(bits)
            if extra:
                line += "  (" + ", ".join(extra) + ")"
            print(line)
        log(f"{len(sources)} source(s)")
        return 0

    # Mutations use the writable store (never invent a second list).
    existing = load_watch_file(store) if store.is_file() else []
    if not existing and store == config_path:
        existing = list(parse_watch_tables((config or {}).get("watch")))
    prefix = ""
    if store.suffix.lower() in {".toml", ".tml"} or (store.name == CONFIG_BASENAME):
        if store.is_file():
            prefix = split_toml_prefix(store.read_text(encoding="utf-8"))

    if cmd == "import":
        incoming = parse_subscription_file(Path(args.file))
        if not incoming:
            log(f"No channels found in {args.file}")
            return 1
        merged, added, skipped = merge_watch_sources(existing, incoming)
        write_watch_file(store, merged, prefix=prefix)
        log(
            f"Imported {len(incoming)} channel(s) from {args.file}: "
            f"{added} added, {skipped} already present. Wrote {store} ({len(merged)} total)."
        )
        return 0

    if cmd == "add":
        url = str(args.url).strip()
        cid = extract_channel_id(url)
        src = WatchSource(
            url=channel_videos_url(cid) if cid else url,
            name=(getattr(args, "name", None) or "").strip(),
            notebook=(getattr(args, "notebook", None) or None),
            tags=parse_watch_tags(getattr(args, "tags", None)),
            channel_id=cid,
        )
        merged, added, skipped = merge_watch_sources(existing, [src])
        write_watch_file(store, merged, prefix=prefix)
        if skipped:
            log(f"Already in the watchlist: {src.label()} ({store})")
            return 0
        log(f"Added {src.label()} to {store} ({len(merged)} total)")
        return 0

    if cmd == "remove":
        query = str(args.query).strip()
        q_l = query.lower()
        q_id = extract_channel_id(query)
        kept: list[WatchSource] = []
        removed: list[WatchSource] = []
        for src in existing:
            cid = src.channel_id or extract_channel_id(src.url)
            hay = " ".join(
                x for x in (src.url, src.name, cid or "", src.label()) if x
            ).lower()
            if (q_id and cid == q_id) or q_l in hay:
                removed.append(src)
            else:
                kept.append(src)
        if not removed:
            log(f"No watch source matched {query!r} in {store}")
            return 1
        write_watch_file(store, kept, prefix=prefix)
        for src in removed:
            log(f"Removed {src.label()}")
        log(f"Wrote {store} ({len(kept)} remaining)")
        return 0

    log(f"unknown watch command: {cmd}")
    return 2


def validate_args(args: argparse.Namespace) -> None:
    if getattr(args, "date_after", None) and not re.fullmatch(r"\d{8}", args.date_after):
        raise SystemExit("--date-after must be YYYYMMDD")
    if getattr(args, "date_before", None) and not re.fullmatch(r"\d{8}", args.date_before):
        raise SystemExit("--date-before must be YYYYMMDD")
    if args.limit is not None and args.limit < 1:
        raise SystemExit("--limit must be >= 1")
    if args.stop_after_known is not None and args.stop_after_known < 0:
        raise SystemExit("--stop-after-known must be >= 0")
    if args.scan_max is not None and args.scan_max < 1:
        raise SystemExit("--scan-max must be >= 1")
    if getattr(args, "date_stop_after", None) is not None and args.date_stop_after < 0:
        raise SystemExit("--date-stop-after must be >= 0")
    if args.sleep is not None and args.sleep < 0:
        raise SystemExit("--sleep must be >= 0")
    if args.jitter is not None and args.jitter < 0:
        raise SystemExit("--jitter must be >= 0")
    if getattr(args, "workers", None) is not None and args.workers < 1:
        raise SystemExit("--workers must be >= 1")
    if args.url_file and not args.url_file.is_file():
        raise SystemExit(f"URL file not found: {args.url_file}")
    if getattr(args, "subs", None):
        args.subs = parse_subs_value(args.subs)



def _cli_has_flag(argv: list[str], *names: str) -> bool:
    return any(a == n or a.startswith(n + "=") for a in argv for n in names)


def run_download_command(
    argv: list[str],
    log,
    *,
    io: PromptIO | None = None,
    run_fn=None,
    reexec: bool = True,
) -> int:
    """Interactive playlist download used by download_transcripts.sh.

    Loads or creates the local config, remembers the pending playlist, skips
    IDs already in index.csv (or leftover * [id].md files), and does not
    apply --stop-after-known (that setting is for channel catch-up and would
    stop a mid-playlist resume after a streak of already-saved videos).
    """
    io = io or PromptIO()
    settings = ensure_local_settings(log, io=io, prompt_playlist=False)
    if reexec:
        maybe_reexec_in_venv(settings.venv, ["download", *argv])

    config, _cfg_path = load_config(_peek_config_path(argv))
    args = parse_download_argv(argv, config=config)
    # Wrapper defaults: keep raw captions and timestamped Markdown, unless the
    # user explicitly opted out on this invocation.
    if not _cli_has_flag(argv, "--no-keep-raw"):
        args.keep_raw = True
    if not _cli_has_flag(argv, "--no-timestamps"):
        args.timestamps = True
    if not _cli_has_flag(argv, "-o", "--output"):
        args.output = settings.output
    if settings.cookies_from_browser and not getattr(args, "cookies_from_browser", None):
        try:
            args.cookies_from_browser = parse_cookies_from_browser(
                settings.cookies_from_browser
            )
        except (SystemExit, Exception) as exc:
            log(f"  notice: could not apply cookies-from-browser {settings.cookies_from_browser!r}: {exc}")

    cli_urls = list(iter_input_urls(getattr(args, "urls", None), getattr(args, "url_file", None)))
    cli_url = cli_urls[0] if cli_urls else None
    if len(cli_urls) > 1:
        log("  notice: extra URLs ignored; the download wrapper processes one playlist at a time")
    playlist = resolve_playlist_url(cli_url, settings, log, io=io)
    args.urls = [playlist]
    args.url_file = None
    # Full listing, skip known IDs, never stop-after-known on this source.
    args.scan_max = None if not _cli_has_flag(argv, "--scan-max") else args.scan_max
    args.stop_after_known = 0
    args.stop_after_known_explicit = True
    args.skip_processed = True

    settings.output.mkdir(parents=True, exist_ok=True)
    runner = run_fn or run
    try:
        rc = runner(args, log)
    except KeyboardInterrupt:
        log("Interrupted. Pending playlist kept — re-run the script to resume.")
        return 130

    index = Index(settings.output / "index.csv")
    all_ids = list(getattr(args, "_playlist_ids", None) or [])
    if not all_ids:
        # run() may have returned before recording ids (e.g. resolve failed)
        log("Pending playlist kept (could not confirm every video is processed).")
        return rc if rc else 1

    retry_missing = bool(getattr(args, "retry_missing", False))
    leftover = playlist_unprocessed_ids(
        all_ids, index, settings.output, retry_missing=retry_missing
    )
    if leftover or rc == 130:
        log(
            f"Pending playlist kept — {len(leftover)} video(s) still unprocessed "
            f"(saved/no_captions count as done; transient failures will be retried). "
            f"Re-run the script to resume."
        )
        return rc if rc else 1

    update_pending_playlist(settings, "")
    log(f"Playlist finished. Pending playlist cleared. ({len(all_ids)} video(s) processed)")
    return 0


def maybe_ensure_wrapper_settings(log, *, io: PromptIO | None = None) -> LocalSettings | None:
    """Create/load local config when invoked from the bash wrappers."""
    if os.environ.get("YT_TRANSCRIPTS_WRAPPER") != "1":
        return load_local_settings()
    settings = ensure_local_settings(log, io=io or PromptIO(), prompt_playlist=False)
    maybe_reexec_in_venv(
        settings.venv,
        list(sys.argv[1:]),
    )
    return settings


def _peek_config_path(argv: list[str]) -> Path | None:
    """Pull a --config path out of argv without a full parse."""
    for i, arg in enumerate(argv):
        if arg == "--config" and i + 1 < len(argv):
            return Path(argv[i + 1])
        if arg.startswith("--config="):
            return Path(arg.split("=", 1)[1])
    return None


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    def log(msg: str, file: TextIO = sys.stderr) -> None:
        print(msg, file=file, flush=True)

    try:
        if argv and argv[0] in {"download", "combine", "search", "rebuild", "joplin", "doctor", "sync", "watch"}:
            command = argv[0]
            if command == "download":
                return run_download_command(argv[1:], log)
            maybe_ensure_wrapper_settings(log)
            config, cfg_path = load_config(_peek_config_path(argv[1:]))
            if command == "watch":
                args = build_watch_parser().parse_args(argv[1:])
                apply_config_and_defaults(args, config, keys=("output",))
                return run_watch(args, log, config, cfg_path)
            if command == "sync":
                sync_args = build_sync_parser().parse_args(argv[1:])
                dl = parse_download_argv([], config=config, config_file=getattr(sync_args, "config", None))
                # Overlay sync CLI flags (None means "leave the download/config default").
                for key in (
                    "output",
                    "limit",
                    "date_after",
                    "stop_after_known",
                    "scan_max",
                    "sleep",
                    "jitter",
                    "workers",
                    "quiet",
                    "whisper",
                    "whisper_model",
                    "cookies_from_browser",
                    "cookies",
                    "timestamps",
                    "keep_raw",
                    "subs",
                ):
                    val = getattr(sync_args, key, None)
                    if val is not None:
                        setattr(dl, key, val)
                for key in ("dry_run", "force", "retry_missing"):
                    if getattr(sync_args, key, False):
                        setattr(dl, key, True)
                if getattr(sync_args, "stop_after_known", None) is not None:
                    dl.stop_after_known_explicit = True
                dl.watchlist = getattr(sync_args, "watchlist", None)
                dl.lock_file = getattr(sync_args, "lock_file", None)
                dl.api = bool(getattr(sync_args, "api", False))
                dl.api_url = getattr(sync_args, "api_url", None)
                dl.token = getattr(sync_args, "token", None)
                dl.body = getattr(sync_args, "body", "full") or "full"
                dl.update = getattr(sync_args, "update", True)
                dl.doctor = bool(getattr(sync_args, "doctor", False))
                dl.ntfy = getattr(sync_args, "ntfy", None)
                dl.ntfy_topic = getattr(sync_args, "ntfy_topic", None)
                dl.ntfy_server = getattr(sync_args, "ntfy_server", None)
                dl.ntfy_token = getattr(sync_args, "ntfy_token", None)
                if getattr(dl, "date_after", None):
                    parsed = ymd(dl.date_after)
                    if parsed:
                        dl.date_after = parsed
                validate_args(dl)
                return run_sync(dl, log, config)
            if command == "doctor":
                args = build_doctor_parser().parse_args(argv[1:])
                apply_config_and_defaults(args, config, keys=("output",))
                if args.output is None:
                    args.output = Path("transcripts")
                return run_doctor(args, log)
            if command == "joplin":
                args = build_joplin_parser().parse_args(argv[1:])
                apply_config_and_defaults(args, config, keys=("output",))
                if args.output is None:
                    args.output = Path("transcripts")
                return run_joplin(args, log, config)
            if command == "combine":
                args = build_combine_parser().parse_args(argv[1:])
                apply_config_and_defaults(args, config, keys=("output",))
                if args.output is None:
                    args.output = Path("transcripts")
                validate_combine_args(args)
                return run_combine(args, log)
            if command == "search":
                args = build_search_parser().parse_args(argv[1:])
                apply_config_and_defaults(args, config, keys=("output",))
                if args.output is None:
                    args.output = Path("transcripts")
                return run_search(args, log)
            args = build_rebuild_parser().parse_args(argv[1:])
            apply_config_and_defaults(args, config, keys=("output", "timestamps"))
            if args.output is None:
                args.output = Path("transcripts")
            if args.timestamps is None:
                args.timestamps = False
            return run_rebuild(args, log)

        args = parse_download_argv(argv)
        urls = iter_input_urls(args.urls, args.url_file)
        if not urls and args.combine:
            # --combine alone: export from -o, no download
            cargs = argparse.Namespace(
                dest=args.combine,
                output=args.output,
                jsonl=args.jsonl,
                channel=None,
                date_after=None,
                date_before=None,
            )
            return run_combine(cargs, log)
        if not urls:
            log(
                "No URLs given. Pass video/playlist/channel URLs, ytsearchN:query, "
                "-f FILE, or a subcommand: download, sync, watch, combine, search, "
                "rebuild, joplin, doctor."
            )
            return 2
        rc = run(args, log)
        if args.combine:
            cargs = argparse.Namespace(
                dest=args.combine,
                output=args.output,
                jsonl=args.jsonl,
                channel=None,
                date_after=None,
                date_before=None,
            )
            rc2 = run_combine(cargs, log)
            return rc or rc2
        return rc
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
