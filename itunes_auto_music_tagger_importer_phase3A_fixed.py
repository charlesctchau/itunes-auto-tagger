#!/usr/bin/env python3
"""
iTunes Auto Music Tagger & Importer (Multi-Source + Scoped + Smoke Test + Dry-Run Preview)
==========================================================================================
Requirements: Python 3.10+
Install dependencies:
    pip install requests mutagen pywin32
Recommended (for Traditional <-> Simplified Chinese normalization & conversion):
    pip install opencc-python-reimplemented

Workflow:
    1. Choose source:
       [1] Windows iTunes Library (filtered by iTunes 'Date Added' for locally downloaded songs)
       [2] Local folder on disk (filtered by file creation/modification timestamp)
    2. Set date scope & optional Smoke Test (2 songs) or Custom Batch Limit.
    3. Multi-source waterfall lookup in memory (Read-Only):
       - Metadata & Artwork: Apple iTunes Store (HK -> TW -> US) -> Deezer -> MusicBrainz / Cover Art Archive
       - Lyrics & Composer: LRCLIB -> NetEase Cloud Music -> MusicBrainz nested work relations
    4. Mandatory Dry-Run Preview with confidence scores & per-song approval ('all', 'ok', '1,3-5', 'all-2').
    5. Automatic JSON tag backup before writing ID3v2.3 (.mp3) / MP4 (.m4a) tags and syncing iTunes.
"""

from __future__ import annotations

import argparse
import atexit
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import csv
from email.utils import parsedate_to_datetime
import hashlib
import html
import io
import json
import logging
import os
import plistlib
import random
import re
import struct
import sys
import tempfile
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests
from mutagen import File as MutagenFile
from mutagen.id3 import (
    APIC,
    ID3,
    ID3NoHeaderError,
    TALB,
    TCOM,
    TCON,
    TDRC,
    TIT2,
    TPE1,
    TPE2,
    TPOS,
    TRCK,
    TXXX,
    USLT,
)
from mutagen.mp4 import MP4, MP4Cover

# Ensure UTF-8 console input/output on Windows terminals
for _stream in (sys.stdin, sys.stdout, sys.stderr):
    try:
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8")
    except Exception:
        pass

# Optional Windows COM support for iTunes automation
try:
    import win32com.client

    HAS_WIN32 = True
except ImportError:
    HAS_WIN32 = False

# Optional Pillow support for image dimension inspection
try:
    from PIL import Image

    HAS_PIL = True
except ImportError:
    HAS_PIL = False

# Optional OpenCC for Traditional <-> Simplified Chinese normalization & conversion
try:
    from opencc import OpenCC

    _CC_T2S = OpenCC("t2s")
    try:
        _CC_S2T = OpenCC("s2hk")
    except Exception:
        try:
            _CC_S2T = OpenCC("s2twp")
        except Exception:
            _CC_S2T = OpenCC("s2t")
except Exception:
    _CC_T2S = None
    _CC_S2T = None

# ==============================================================================
# CONFIGURATION & CONSTANTS
# ==============================================================================
ITUNES_STOREFRONTS = ["hk", "tw", "us"]
NETEASE_API_BASE = "https://music.163.com/api"  # Official endpoint (or replace with self-hosted NeteaseCloudMusicApi)
STRIP_LYRIC_TIMESTAMPS = True
SUPPORTED_EXTENSIONS = {".mp3", ".m4a"}
API_REQUEST_DELAY = 2.2  # Respect Apple iTunes Search API (~20 req/min)
DURATION_TOLERANCE_SEC = 6.0
CONF_OK = 70  # Minimum score shown as [OK] and selected by 'ok'
CONF_STOP_SEARCH = 75  # Stop querying further storefronts once reached
CONF_MIN_ACCEPT = 50  # Minimum score to accept a fallback-source match
CONF_MIN_CANDIDATE = 45  # Minimum score for an iTunes search candidate
CONF_ALIAS_CAP = 68  # Cap for unverified CJK/Hangul <-> Latin artist aliases
CONF_CAP_REVIEW = 69  # Cap for matches that must be reviewed manually
TAGGER_MARKER_VERSION = "v4"
RESUME_CACHE_PATH = Path(__file__).resolve().parent / "resume_cache.json"
RESUME_CACHE_FLUSH_INTERVAL = 5
ITUNES_DISK_CACHE_PATH = Path(__file__).resolve().parent / "itunes_search_cache.json"
ITUNES_DISK_CACHE_TTL_SEC = 7 * 24 * 3600
_ITUNES_DISK_CACHE_ENV = os.environ.get("ITUNES_DISK_CACHE", "").strip().lower()
ENABLE_ITUNES_DISK_CACHE = _ITUNES_DISK_CACHE_ENV not in {"0", "false", "no", "off"}
PREFER_LOCAL_ARTIST_SPELLING = True
ENABLE_COVER_ART_ARCHIVE = True
DEEZER_FETCH_DETAILS = True
ENABLE_PARALLEL_ENRICHMENT = True
ENRICHMENT_MAX_WORKERS = 3
ITUNES_LIBRARY_XML_PATH = os.environ.get("ITUNES_LIBRARY_XML", "")
_USE_ITUNES_XML_ENV = os.environ.get("USE_ITUNES_XML", "").strip().lower()
USE_ITUNES_XML = False if _USE_ITUNES_XML_ENV in {"0", "false", "no", "off"} else True
MAX_ARTWORK_BYTES = 8 * 1024 * 1024  # 8 MB cap
MIN_ARTWORK_DIMENSION = 300  # Reject thumbnails smaller than 300x300
MAX_ARTWORK_CACHE_ITEMS = 64
KEEP_HIGHER_RES_ARTWORK = True
GENRE_POLICY = "normalize_en"  # Options: "keep_existing", "store", "normalize_en"
MUSICBRAINZ_CONTACT = os.environ.get(
    "MUSICBRAINZ_CONTACT",
    "https://github.com/local-music-organizer",
)
FILE_LOCK_RETRY_DELAYS = (0.5, 1.0, 2.0)

SLASH_ARTIST_EXCEPTIONS = {
    "ac/dc",
    "24/7",
}

JUNK_TAGS_COMMON = {
    "unknown",
    "<unknown>",
    "untitled",
}

JUNK_TAGS_BY_FIELD = {
    "artist": JUNK_TAGS_COMMON | {"unknown artist", "artist", "various artists", "va"},
    "album_artist": JUNK_TAGS_COMMON | {"unknown artist", "artist"},
    "title": JUNK_TAGS_COMMON | {"unknown title", "title"},
    "album": JUNK_TAGS_COMMON | {"unknown album", "album"},
    "generic": JUNK_TAGS_COMMON | {"unknown artist", "unknown album", "unknown title", "artist", "title", "album"},
}

PLACEHOLDER_COMPOSERS = {
    "未知",
    "佚名",
    "無",
    "无",
    "暂无",
    "暫無",
    "n/a",
    "na",
    "none",
    "unknown",
    "-",
    "--",
    "—",
}

CJK_GENRE_TO_ENGLISH = {
    "國語流行樂": "Mandopop",
    "国语流行乐": "Mandopop",
    "華語流行樂": "Mandopop",
    "华语流行乐": "Mandopop",
    "粵語流行樂": "Cantopop",
    "粤语流行乐": "Cantopop",
    "廣東歌/香港流行樂": "Cantopop",
    "广东歌/香港流行乐": "Cantopop",
    "流行樂": "Pop",
    "流行乐": "Pop",
    "流行": "Pop",
    "搖滾": "Rock",
    "摇滚": "Rock",
    "搖滾樂": "Rock",
    "摇滚乐": "Rock",
    "嘻哈/饒舌": "Hip-Hop/Rap",
    "嘻哈/说唱": "Hip-Hop/Rap",
    "節奏藍調/靈魂樂": "R&B/Soul",
    "节奏布鲁斯/灵魂乐": "R&B/Soul",
    "電子樂": "Electronic",
    "电子乐": "Electronic",
    "電子音樂": "Electronic",
    "爵士樂": "Jazz",
    "爵士乐": "Jazz",
    "古典樂": "Classical",
    "古典乐": "Classical",
    "原聲帶": "Soundtrack",
    "原声带": "Soundtrack",
    "電影原聲帶": "Soundtrack",
    "日本流行樂": "J-Pop",
    "日本流行乐": "J-Pop",
    "韓國流行樂": "K-Pop",
    "韩国流行乐": "K-Pop",
    "另類音樂": "Alternative",
    "另类音乐": "Alternative",
    "民謠": "Folk",
    "民谣": "Folk",
    "鄉村音樂": "Country",
    "乡村音乐": "Country",
    "舞曲": "Dance",
    "輕音樂": "Easy Listening",
    "轻音乐": "Easy Listening",
    "動畫": "Anime",
    "动画": "Anime",
    "獨立音樂": "Indie",
    "独立音乐": "Indie",
    "藍調": "Blues",
    "布鲁斯": "Blues",
    "雷鬼": "Reggae",
    "拉丁音樂": "Latin",
    "拉丁音乐": "Latin",
    "世界音樂": "World",
    "世界音乐": "World",
    "金屬樂": "Metal",
    "金属乐": "Metal",
    "新世紀": "New Age",
    "新世纪": "New Age",
    "兒童音樂": "Children's Music",
    "儿童音乐": "Children's Music",
    "節日音樂": "Holiday",
    "节日音乐": "Holiday",
}

LATIN_EDITION_KEYWORDS = (
    "live",
    "karaoke",
    "instrumental",
    "acoustic",
    "remix",
    "cover",
    "demo",
    "radio edit",
    "tv size",
    "short ver",
    "off vocal",
    "inst.",
    "piano version",
    "unplugged",
    "session",
    "medley",
    "dj",
    "nightcore",
    "slowed",
    "sped up",
    "8d",
    "reverb",
    "mandarin version",
    "cantonese version",
    "japanese version",
)

CJK_EDITION_KEYWORDS = (
    "現場",
    "现场",
    "演唱會",
    "演唱会",
    "伴奏",
    "純音樂",
    "纯音乐",
    "翻唱",
    "清唱",
    "國語版",
    "国语版",
    "粵語版",
    "粤语版",
    "日語版",
    "日语版",
    "日文版",
    "英文版",
    "混音",
    "串燒",
    "串烧",
)

# Minimal built-in Traditional -> Simplified fallback map if OpenCC is not installed
_BASIC_T2S_MAP = str.maketrans(
    "陳張黃劉楊趙周吳徐孫馬朱胡郭何高林羅鄭梁謝宋唐許韓馮鄧曹彭曾蕭田董袁潘於蔣蔡余杜葉程蘇魏呂丁任沈姚盧姜崔鍾譚陸汪範金石廖賈夏韋付方白鄒孟熊秦邱江尹薛閆段雷侯龍史陶黎賀顧毛郝龔邵萬錢嚴覃武戴莫孔向湯愛國華東風雲飛夢戀情歌聲樂無語聽說誰錯對還這進過開關點頭臉體會學實當發變記認讓請謝謝",
    "陈张黄刘杨赵周吴徐孙马朱胡郭何高林罗郑梁谢宋唐许韩冯邓曹彭曾萧田董袁潘于蒋蔡余杜叶程苏魏吕丁任沈姚卢姜崔钟谭陆汪范金石廖贾夏韦付方白邹孟熊秦邱江尹薛闫段雷侯龙史陶黎贺顾毛郝龚邵萬钱严覃武戴莫孔向汤爱国华东风云飞梦恋情歌声乐无语听说谁错对还这进过开关点头脸体会学实当发变记认让请谢谢",
)

HEADERS = {
    "User-Agent": "iTunesAutoTagger/4.0 (https://github.com/local-music-organizer)"
}
MB_HEADERS = {
    "User-Agent": f"iTunesAutoTagger/4.0 ({MUSICBRAINZ_CONTACT})"
}

LOGGER = logging.getLogger("itunes_auto_tagger")


def setup_logging(verbose: bool = False) -> Path | None:
    """
    Configures module-level logging with a console handler (INFO, or DEBUG when
    verbose=True) and a UTF-8 log file handler (DEBUG) in ./logs/ (falling back
    to ~/.itunes_auto_tagger_logs).
    """
    LOGGER.setLevel(logging.DEBUG)
    LOGGER.propagate = False
    for h in list(LOGGER.handlers):
        LOGGER.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    console_handler.setFormatter(logging.Formatter("%(message)s"))
    LOGGER.addHandler(console_handler)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_dirs = [
        Path(__file__).resolve().parent / "logs",
        Path.home() / ".itunes_auto_tagger_logs",
    ]
    for log_dir in log_dirs:
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = log_dir / f"tagger_{ts}.log"
            file_handler = logging.FileHandler(log_path, encoding="utf-8")
            file_handler.setLevel(logging.DEBUG)
            file_handler.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
            )
            LOGGER.addHandler(file_handler)
            return log_path
        except Exception:
            continue
    return None


def build_arg_parser() -> argparse.ArgumentParser:
    """Builds the CLI argument parser while keeping interactive mode as the default."""
    parser = argparse.ArgumentParser(
        description="iTunes Auto Music Tagger & Importer (Multi-Source + Dry-Run Preview)"
    )
    parser.add_argument(
        "--source",
        choices=["itunes", "folder"],
        help="Track source: 'itunes' (Windows iTunes Library) or 'folder' (local directory).",
    )
    parser.add_argument(
        "--folder",
        type=str,
        help="Local folder path to scan (implies --source folder if --source is omitted).",
    )
    parser.add_argument(
        "--since",
        type=str,
        help="Date filter: YYYY-MM-DD, 'today', or relative days like '7d' / '30d'.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        help="Maximum number of matched songs to process.",
    )
    parser.add_argument(
        "--no-musicbrainz",
        action="store_true",
        help="Disable MusicBrainz fallback lookups.",
    )
    parser.add_argument(
        "--fill-empty",
        action="store_true",
        help="Fill empty metadata fields only (protect existing tags and artwork).",
    )
    parser.add_argument(
        "--dry-run-only",
        action="store_true",
        help="Run lookup and preview only; exit without modifying any files.",
    )
    parser.add_argument(
        "--restore",
        type=str,
        metavar="BACKUP_JSON",
        help="Restore tags, lyrics, and artwork from a backup JSON file.",
    )
    parser.add_argument(
        "--list-backups",
        action="store_true",
        help="List available backup JSON files and exit.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose debug logging on console.",
    )
    return parser


def parse_since_arg(since_str: str) -> datetime:
    """Parses --since values: 'today', '<N>d' (e.g. '7d', '30d'), or 'YYYY-MM-DD'."""
    raw = (since_str or "").strip().lower()
    now = datetime.now()
    if raw == "today":
        return datetime(now.year, now.month, now.day)
    m_days = re.fullmatch(r"(\d+)d", raw)
    if m_days:
        return now - timedelta(days=int(m_days.group(1)))
    return datetime.strptime(raw, "%Y-%m-%d")


def list_backups() -> list[Path]:
    """Lists available backup JSON files from script and home backup directories."""
    search_dirs = [
        Path(__file__).resolve().parent / "tag_backups",
        Path.home() / ".itunes_auto_tagger_backups",
    ]
    found: list[Path] = []
    seen: set[str] = set()
    for d in search_dirs:
        if not d.exists() or not d.is_dir():
            continue
        for p in sorted(d.glob("backup_tags_*.json"), reverse=True):
            key = os.path.normcase(str(p.resolve()))
            if key not in seen:
                seen.add(key)
                found.append(p)

    if not found:
        LOGGER.info("[Info] No backup JSON files found.")
        return []

    LOGGER.info("Available tag backups (%d):", len(found))
    for idx, p in enumerate(found, start=1):
        try:
            records = json.loads(p.read_text(encoding="utf-8"))
            count_str = f"{len(records)} song(s)" if isinstance(records, list) else "invalid format"
        except Exception:
            count_str = "unreadable"
        mtime_str = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        LOGGER.info("  [%d] %s  (%s, %s)", idx, p, mtime_str, count_str)
    return found


def build_http_session() -> requests.Session:
    """Creates a shared HTTP session with connection pooling and default headers."""
    session = requests.Session()
    session.headers.update(HEADERS)
    return session


SESSION = build_http_session()


# ==============================================================================
# TEXT NORMALIZATION, FILENAME PARSING & TAG READING
# ==============================================================================
def is_junk_tag_value(val: str, field: str = "generic") -> bool:
    """
    Returns True if an embedded tag value is empty or a generic placeholder for the
    given field ('artist', 'album_artist', 'title', 'album', or 'generic').
    Allows 'Various Artists' for album_artist and legitimate names like 'None'/'Null'.
    """
    if not val:
        return True
    low = val.strip().lower()
    if not low:
        return True
    junk_set = JUNK_TAGS_BY_FIELD.get(field, JUNK_TAGS_BY_FIELD["generic"])
    if low in junk_set:
        return True
    if field in {"title", "generic"} and re.match(r"^(?:track|audio|song)\s*\d+$", low):
        return True
    return False


def apply_genre_policy(existing_genre: str, fetched_genre: str, policy: str = GENRE_POLICY) -> str:
    """
    Resolves final genre according to GENRE_POLICY:
      - 'keep_existing': keep non-empty local genre; fall back to fetched genre.
      - 'store': use storefront genre as-is.
      - 'normalize_en': map CJK storefront genres to consistent English names.
    """
    cur = (existing_genre or "").strip()
    new = (fetched_genre or "").strip()
    if policy == "keep_existing":
        return cur or new
    if policy == "normalize_en":
        if new in CJK_GENRE_TO_ENGLISH:
            return CJK_GENRE_TO_ENGLISH[new]
        return new
    return new


def _strip_latin_accents(text: str) -> str:
    """Strips combining diacritics ONLY from Latin letters so Korean Hangul and Japanese Kana stay intact."""
    out: list[str] = []
    for ch in text:
        decomposed = unicodedata.normalize("NFD", ch)
        if len(decomposed) > 1 and "LATIN" in unicodedata.name(decomposed[0], ""):
            out.append("".join(c for c in decomposed if unicodedata.category(c) != "Mn"))
        else:
            out.append(ch)
    return "".join(out)


def normalize_text(text: str, preserve_edition_words: set[str] | None = None) -> str:
    """
    Normalizes CJK/Latin strings for reliable comparison:
    - Applies NFKC normalization for full-width characters
    - Converts Traditional Chinese to Simplified (via OpenCC or built-in fallback)
    - Strips Latin diacritics, bracketed & non-bracketed featured artist clauses,
      and bracketed/trailing edition tags
    """
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text.strip())
    if _CC_T2S:
        try:
            s = _CC_T2S.convert(s)
        except Exception:
            s = s.translate(_BASIC_T2S_MAP)
    else:
        s = s.translate(_BASIC_T2S_MAP)

    s = _strip_latin_accents(s).lower()
    # Remove bracketed featured artist clauses like '(feat. ...)' or '(with ...)'
    s = re.sub(r"[\(\[【（]\s*(?:feat\.?|ft\.?|with)\s+[^)\]】）]+[\)\]】）]", "", s, flags=re.IGNORECASE)
    # Remove non-bracketed featured artist clauses like 'Song feat. Artist' or 'Song ft. Artist'
    s = re.sub(r"\s+(?:feat\.?|ft\.?|featuring)\s+[^\-–—\(\[【（]+", "", s, flags=re.IGNORECASE)
    # Strip bracketed noise/remaster tags without merging language/edition versions (e.g. 國語版/粵語版/DJ版)
    s = re.sub(
        r"[\(\[【（][^)\]】）]*?(?:\bofficial\b|\bmv\b|\bvideo\b|\blyric(?:s)?\b|\baudio\b|\bremaster(?:ed)?\b|\b(?:album|single|original)\s+ver(?:sion)?\b|\b320k\b|\bflac\b|\bmp3\b|\bhq\b|\bhd\b|(?:高清|无损|完整|歌词|官方|正式|纯净|纯享|试听|高音质|超清|数码|数字)版)[^)\]】）]*?[\)\]】）]",
        "",
        s,
        flags=re.IGNORECASE,
    )
    # Strip trailing non-bracketed edition suffixes like " - Remastered 2011", " - Radio Edit", " - Mono"
    m_trail = re.search(r"\s+[-–—]\s+([^-–—]+)$", s)
    if m_trail:
        clause = m_trail.group(1).strip()
        if clause and re.fullmatch(
            r"^(?:\d{4}\s+)?(?:remaster(?:ed)?|radio|single|album|original|extended|mono|stereo|stereo mix|mono mix)?(?:\s+(?:\d{4}|version|edit|mix|remaster(?:ed)?))*$",
            clause,
            flags=re.IGNORECASE,
        ):
            matched_words = set(
                re.findall(
                    r"\b(?:remastered|remaster|version|edit|mix|mono|stereo|single)\b",
                    clause,
                    flags=re.IGNORECASE,
                )
            )
            if matched_words and not (preserve_edition_words and (matched_words & preserve_edition_words)):
                s = s[: m_trail.start()]
    s = s.replace("&", "and")
    s = re.sub(r"[\s\-–—_·•・,，.。!！?？'\"“”‘’()（）\[\]【】/\\:：;；]+", "", s)
    if not s:
        raw = unicodedata.normalize("NFKC", text).strip().lower()
        if not any(ch.isalnum() for ch in raw):
            return raw
    return s


def strip_filename_track_prefix(stem: str, known_track_num: int = 0) -> str:
    """
    Safely strips track prefixes ONLY from filenames:
    - Keeps numeric band names like '112 - Peaches & Cream' or '311 - Amber' intact.
    - Preserves titles like '007 Theme', '7 Years', '21 Guns', '9 to 5'.
    - Strips zero-padded prefixes ('01 - Song', '01 Song' when matching TRCK or no TRCK) and disc-tracks ('1-42 Song').
    """
    s = stem.strip()
    # 1) Disc-track prefix: "1-42 Song" or "1-42 - Song"
    m_disc = re.match(r"^\d{1,2}-\d{1,3}(?:\s*[-–—._]\s*|\s+)(.+)$", s)
    if m_disc:
        return m_disc.group(1).strip()

    # 2) Zero-padded 2-digit track prefix with explicit separator: "01 - Song" or "01. Song"
    m_zp_punct = re.match(r"^0\d\s*[-–—._]\s*(.+)$", s)
    if m_zp_punct:
        return m_zp_punct.group(1).strip()

    # 3) Zero-padded 2-digit track prefix with space: "01 Song" or "01 Artist - Title"
    m_zp_space = re.match(r"^(0\d)\s+(.+)$", s)
    if m_zp_space:
        prefix_num = int(m_zp_space.group(1))
        rest = m_zp_space.group(2).strip()
        if (
            re.search(r"\s+[-–—]\s+", rest)
            or (known_track_num == 0 and prefix_num > 0)
            or (known_track_num > 0 and prefix_num == known_track_num)
        ):
            return rest

    # 4) Non-padded track number ONLY if the remainder still contains 'Artist - Title'
    m_num = re.match(r"^\d{1,3}\s*[-–—._]\s*(.+)$", s)
    if m_num and re.search(r"\s+[-–—]\s+", m_num.group(1)):
        return m_num.group(1).strip()

    return s


def clean_release_noise(raw_title: str) -> str:
    """Strips common download/video suffixes like '(Official Music Video)' or '[Remastered 2011]'."""
    if not raw_title:
        return ""
    t = re.sub(
        r"\s*[\(\[【（](?:official\s*(?:music\s*)?video|official\s*mv|official\s*audio|lyric(?:s)?\s*video|lyrics|audio|320k|flac|hq|hd|mp3|remaster(?:ed)?(?:\s*\d{4})?)[\)\]】）]\s*$",
        "",
        raw_title,
        flags=re.IGNORECASE,
    )
    return t.strip()


def clean_filename_title(raw_title: str) -> str:
    """Strips file-level release noise from a filename-derived title."""
    return clean_release_noise(raw_title)


def read_current_tags(filepath: Path) -> dict:
    """Reads existing ID3 (.mp3) or MP4 (.m4a) metadata tags, duration, and tagger marker."""
    info = {
        "title": "",
        "artist": "",
        "album_artist": "",
        "album": "",
        "composer": "",
        "genre": "",
        "year": "",
        "track_number": 0,
        "track_count": 0,
        "disc_number": 0,
        "disc_count": 0,
        "has_art": False,
        "has_lyrics": False,
        "tagger_marker": "",
        "duration_sec": 0.0,
    }
    ext = filepath.suffix.lower()
    try:
        mfile = MutagenFile(filepath)
        if mfile is not None and getattr(mfile, "info", None):
            info["duration_sec"] = float(getattr(mfile.info, "length", 0.0) or 0.0)

        if ext == ".mp3":
            try:
                audio = ID3(filepath)
            except ID3NoHeaderError:
                return info

            info["title"] = str(audio["TIT2"].text[0]) if "TIT2" in audio else ""
            info["artist"] = str(audio["TPE1"].text[0]) if "TPE1" in audio else ""
            info["album_artist"] = str(audio["TPE2"].text[0]) if "TPE2" in audio else ""
            info["album"] = str(audio["TALB"].text[0]) if "TALB" in audio else ""
            info["composer"] = str(audio["TCOM"].text[0]) if "TCOM" in audio else ""
            info["genre"] = str(audio["TCON"].text[0]) if "TCON" in audio else ""
            info["year"] = str(audio["TDRC"].text[0])[:4] if "TDRC" in audio else ""

            if "TRCK" in audio:
                trck_parts = str(audio["TRCK"].text[0]).split("/")
                if trck_parts[0].isdigit():
                    info["track_number"] = int(trck_parts[0])
                if len(trck_parts) > 1 and trck_parts[1].isdigit():
                    info["track_count"] = int(trck_parts[1])

            if "TPOS" in audio:
                tpos_parts = str(audio["TPOS"].text[0]).split("/")
                if tpos_parts[0].isdigit():
                    info["disc_number"] = int(tpos_parts[0])
                if len(tpos_parts) > 1 and tpos_parts[1].isdigit():
                    info["disc_count"] = int(tpos_parts[1])

            for frame in audio.getall("TXXX"):
                if getattr(frame, "desc", "") == "TAGGER_VERSION" and frame.text:
                    info["tagger_marker"] = str(frame.text[0])

            info["has_art"] = len(audio.getall("APIC")) > 0
            uslt_frames = audio.getall("USLT")
            info["has_lyrics"] = any(bool(getattr(f, "text", "").strip()) for f in uslt_frames)

        elif ext == ".m4a":
            audio = MP4(filepath)
            tags = audio.tags or {}
            info["title"] = str(tags.get("\xa9nam", [""])[0])
            info["artist"] = str(tags.get("\xa9ART", [""])[0])
            info["album_artist"] = str(tags.get("aART", [""])[0])
            info["album"] = str(tags.get("\xa9alb", [""])[0])
            info["composer"] = str(tags.get("\xa9wrt", [""])[0])
            info["genre"] = str(tags.get("\xa9gen", [""])[0])
            info["year"] = str(tags.get("\xa9day", [""])[0])[:4]

            if "trkn" in tags and tags["trkn"]:
                info["track_number"], info["track_count"] = tags["trkn"][0]
            if "disk" in tags and tags["disk"]:
                info["disc_number"], info["disc_count"] = tags["disk"][0]

            marker_raw = tags.get("----:com.apple.iTunes:TAGGER_VERSION", [])
            if marker_raw:
                val = marker_raw[0]
                info["tagger_marker"] = val.decode("utf-8", errors="ignore") if isinstance(val, bytes) else str(val)

            info["has_art"] = len(tags.get("covr", [])) > 0
            lyr_list = tags.get("\xa9lyr", [])
            info["has_lyrics"] = any(bool(str(x).strip()) for x in lyr_list)
    except Exception as e:
        print(f"    [!] Warning reading existing tags for {filepath.name}: {e}")

    return info


def parse_filename(filepath: Path, current_tags: dict | None = None) -> tuple[str, str]:
    """
    Extracts (artist, title):
    - Strips track prefixes from the filename stem BEFORE splitting on ' - ' or ' – '.
    - Ignores junk embedded tags ('Unknown Artist', 'Track 01') in favor of clean filenames.
    - Also splits embedded title tags formatted like 'Artist - Title' when artist tag is empty.
    """
    tags = current_tags or read_current_tags(filepath)
    raw_tag_artist = tags.get("artist", "").strip()
    raw_tag_title = tags.get("title", "").strip()

    tag_artist = "" if is_junk_tag_value(raw_tag_artist, field="artist") else raw_tag_artist
    tag_title = "" if is_junk_tag_value(raw_tag_title, field="title") else raw_tag_title

    # Handle downloaded files where Title tag itself contains "Artist - Title"
    if tag_title and not tag_artist:
        tag_split = re.split(r"\s+[-–—]\s+", tag_title, maxsplit=1)
        if len(tag_split) == 2 and not is_junk_tag_value(tag_split[0], field="artist"):
            tag_artist = tag_split[0].strip()
            tag_title = tag_split[1].strip()

    cleaned_stem = strip_filename_track_prefix(filepath.stem, tags.get("track_number", 0))
    file_artist = ""
    file_title = cleaned_stem

    dash_match = re.split(r"\s+[-–—]\s+", cleaned_stem, maxsplit=1)
    if len(dash_match) == 2:
        file_artist = dash_match[0].strip()
        file_title = clean_filename_title(dash_match[1])
    else:
        file_title = clean_filename_title(cleaned_stem)

    artist = tag_artist or file_artist
    title = clean_release_noise(tag_title) if tag_title else file_title
    return artist, title


def is_instrumental_placeholder(text: str) -> bool:
    """Detects placeholder strings returned by NetEase/LRCLIB for instrumental tracks."""
    if not text:
        return True
    low = text.strip().lower()
    placeholders = (
        "纯音乐，请欣赏",
        "純音樂，請欣賞",
        "纯音乐,请欣赏",
        "暂无歌词",
        "暫無歌詞",
        "此歌曲为没有填词的纯音乐",
        "此歌曲為沒有填詞的純音樂",
    )
    return any(p in low for p in placeholders)


def clean_lyrics_text(raw_lyrics: str, convert_to_trad: bool = False) -> str:
    """
    Strips LRC timestamps ([00:12.34]), enhanced word timestamps (<00:12.340>),
    and LRC header metadata lines ([ti:], [ar:], [al:], [by:], [offset:]).
    Rejects instrumental placeholder text and optionally converts Simplified -> Traditional
    (only when the lyrics do not contain Japanese Kana or Korean Hangul).
    """
    if not raw_lyrics or is_instrumental_placeholder(raw_lyrics):
        return ""
    lines_out: list[str] = []
    for raw_line in raw_lyrics.splitlines():
        line = raw_line.strip()
        if re.match(r"^\[[a-zA-Z]{1,10}\s*:.*\]$", line):
            continue
        if STRIP_LYRIC_TIMESTAMPS:
            line = re.sub(r"\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\]", "", line)
            line = re.sub(r"<\d{1,2}:\d{2}(?:[.:]\d{1,3})?>", "", line)
        line = line.strip()
        if is_instrumental_placeholder(line):
            continue
        if not line and (not lines_out or not lines_out[-1]):
            continue
        lines_out.append(line)

    result = "\n".join(lines_out).strip()
    if is_instrumental_placeholder(result):
        return ""
    has_kana_or_hangul = bool(re.search(r"[\u3040-\u30ff\uac00-\ud7af]", result))
    if convert_to_trad and _CC_S2T and result and not has_kana_or_hangul:
        try:
            t2s_text = _CC_T2S.convert(result) if _CC_T2S else result.translate(_BASIC_T2S_MAP)
            s2t_text = _CC_S2T.convert(result)
            # Only convert when the text genuinely looks Simplified rather than already Traditional
            trad_diffs = sum(1 for a, b in zip(result, t2s_text) if a != b)
            simp_diffs = sum(1 for a, b in zip(result, s2t_text) if a != b)
            if simp_diffs > trad_diffs:
                result = s2t_text
        except Exception:
            pass
    return result


def extract_composer_and_clean_credits(lyrics: str, strip_credit_lines: bool = True) -> tuple[str, str]:
    """
    Parses composer credits from Cantopop/Mandopop lyric headers (e.g., '作曲：陳輝陽'),
    ignoring NetEase instrumental placeholders and placeholder composers ('未知', '佚名', 'N/A', '-').
    Restricts credit-line stripping strictly to the top header block so body lyric lines are never deleted.
    """
    if not lyrics:
        return "", ""
    found: list[str] = []
    cleaned_lines: list[str] = []
    credit_line_re = re.compile(
        r"^(?:作曲|作词|作詞|编曲|編曲|监制|監製|制作人|製作人|曲|词|詞|Composer|Lyricist|Arranger|Producer)\s*[：:]\s*(.+)$",
        flags=re.IGNORECASE,
    )
    composer_re = re.compile(r"^(?:作曲|曲|Composer)\s*[：:]\s*(.+)$", flags=re.IGNORECASE)

    in_header = True
    non_credit_header_lines = 0
    seen_credit = False
    for idx, raw_line in enumerate(lyrics.splitlines()):
        stripped = raw_line.strip()
        if idx >= 18:
            in_header = False

        if in_header:
            m_comp = composer_re.match(stripped)
            if m_comp:
                val = m_comp.group(1).strip()
                if (
                    val
                    and val.lower() not in PLACEHOLDER_COMPOSERS
                    and not is_instrumental_placeholder(val)
                    and val not in found
                ):
                    found.append(val)
            if credit_line_re.match(stripped):
                seen_credit = True
                if strip_credit_lines:
                    continue
            elif stripped:
                non_credit_header_lines += 1
                # After credits have started, only "label: value" lines (unlisted
                # credits such as producers) may continue the header block.
                lyric_after_credits = seen_credit and not re.search(r"[：:]", stripped)
                if non_credit_header_lines >= 3 or lyric_after_credits:
                    in_header = False
            elif found:
                # Blank line after header credits marks the start of the lyric body
                in_header = False

        cleaned_lines.append(raw_line)

    final_lyrics = "\n".join(cleaned_lines).strip()
    return " / ".join(found), final_lyrics


# ==============================================================================
# SOURCE SCOPING: WINDOWS ITUNES LIBRARY & LOCAL FOLDER
# ==============================================================================
def _get_itunes_persistent_id(itunes_app, track) -> tuple[int, int] | None:
    """Extracts the (high, low) persistent ID tuple for an iTunes COM track object."""
    try:
        res = itunes_app.GetITObjectPersistentIDs(track)
        if isinstance(res, tuple) and len(res) == 2:
            return int(res[0]), int(res[1])
    except Exception:
        pass
    return None


def _resolve_itunes_track_by_pid(library_playlist, persistent_id: tuple[int, int] | list[int] | None):
    """Re-resolves a Windows iTunes COM track from its stored (high, low) persistent ID."""
    if not persistent_id or len(persistent_id) != 2:
        return None
    try:
        return library_playlist.Tracks.ItemByPersistentID(int(persistent_id[0]), int(persistent_id[1]))
    except Exception:
        return None


def _find_itunes_library_xml() -> Path | None:
    """Locates the iTunes Music Library XML file if present on disk."""
    candidates: list[Path] = []
    if ITUNES_LIBRARY_XML_PATH:
        candidates.append(Path(ITUNES_LIBRARY_XML_PATH))
    home = Path.home()
    candidates.extend([
        home / "Music" / "iTunes" / "iTunes Music Library.xml",
        home / "Music" / "iTunes" / "iTunes Library.xml",
    ])
    userprofile = os.environ.get("USERPROFILE")
    if userprofile:
        up = Path(userprofile)
        candidates.extend([
            up / "Music" / "iTunes" / "iTunes Music Library.xml",
            up / "Music" / "iTunes" / "iTunes Library.xml",
        ])
    for p in candidates:
        try:
            if p.exists() and p.is_file():
                return p
        except OSError:
            continue
    return None


def _parse_itunes_xml_location(loc_url: str) -> Path | None:
    """Converts an iTunes XML file:// URL into a local Path."""
    if not loc_url:
        return None
    try:
        parsed = urlparse(loc_url)
        if parsed.scheme != "file":
            return None
        path_str = unquote(parsed.path)
        if sys.platform == "win32" and len(path_str) >= 3 and path_str[0] == "/" and path_str[2] == ":":
            path_str = path_str[1:]
        return Path(path_str)
    except Exception:
        return None


def _hex_pid_to_tuple(pid_hex: str) -> tuple[int, int] | None:
    """Converts a 16-hex-char iTunes XML Persistent ID into signed 32-bit (high, low) ints."""
    if not pid_hex:
        return None
    try:
        val = int(pid_hex.strip(), 16)
        high = (val >> 32) & 0xFFFFFFFF
        low = val & 0xFFFFFFFF
        if high >= 0x80000000:
            high -= 0x100000000
        if low >= 0x80000000:
            low -= 0x100000000
        return high, low
    except ValueError:
        return None


def get_itunes_tracks_from_xml(cutoff_dt: datetime, xml_path: Path | None = None) -> list[dict] | None:
    """
    Fast-scans 'iTunes Music Library.xml' via plistlib and returns locally downloaded
    tracks whose Date Added >= cutoff_dt.
    - Prints the XML modified time and warns if stale (>24h old, older than sibling
      'iTunes Library.itl', or earlier than cutoff_dt + 1 day, or than cutoff_dt itself
      when that day has not ended yet), letting the user
      switch to COM scan (defaulting to COM when mtime < cutoff_dt + 1 day).
    - After scanning, cheaply cross-checks XML track count against COM
      LibraryPlaylist.Tracks.Count when HAS_WIN32 is available, offering COM scan
      if COM has more tracks.
    Returns None if XML is unavailable, unreadable, or the user chooses COM scan.
    """
    target_xml = xml_path or _find_itunes_library_xml()
    if target_xml is None:
        return None

    try:
        xml_mtime = datetime.fromtimestamp(target_xml.stat().st_mtime)
    except OSError as e:
        print(f"[!] Could not stat iTunes Library XML ({e}); falling back to COM scan...")
        return None

    print(
        f"Found iTunes Library XML: {target_xml} "
        f"(modified: {xml_mtime.strftime('%Y-%m-%d %H:%M:%S')})"
    )

    itl_mtime: datetime | None = None
    itl_path = target_xml.parent / "iTunes Library.itl"
    try:
        if itl_path.exists() and itl_path.is_file():
            itl_mtime = datetime.fromtimestamp(itl_path.stat().st_mtime)
    except OSError:
        itl_mtime = None

    now = datetime.now()
    older_than_24h = (now - xml_mtime) > timedelta(hours=24)
    older_than_itl = itl_mtime is not None and xml_mtime < itl_mtime
    window_end = cutoff_dt + timedelta(days=1)
    window_label = "cutoff + 1 day"
    if window_end > now:
        # A same-day cutoff would always look stale; require the XML to predate the cutoff instead.
        window_end = cutoff_dt
        window_label = "cutoff"
    older_than_cutoff_window = xml_mtime < window_end

    if older_than_24h or older_than_itl or older_than_cutoff_window:
        reasons: list[str] = []
        if older_than_24h:
            age_hours = int((now - xml_mtime).total_seconds() // 3600)
            reasons.append(f"XML is ~{age_hours}h old (>24h)")
        if older_than_itl and itl_mtime is not None:
            reasons.append(
                f"older than iTunes Library.itl ({itl_mtime.strftime('%Y-%m-%d %H:%M:%S')})"
            )
        if older_than_cutoff_window:
            reasons.append(
                f"modified earlier than {window_label} ({window_end.strftime('%Y-%m-%d %H:%M')})"
            )
        print(f"[!] Warning: iTunes Library XML may be stale ({'; '.join(reasons)}).")
        default_choice = "c" if older_than_cutoff_window else "x"
        while True:
            ans = input(
                f"Choose: [x] use XML anyway / [c] use COM scan (slower, always current) "
                f"[default: {default_choice}]: "
            ).strip().lower()
            if not ans:
                ans = default_choice
            if ans in {"x", "c"}:
                break
            print("Invalid choice. Please enter 'x' or 'c'.")
        if ans == "c":
            print("-> Switching to COM scan...")
            return None

    print(f"Fast-scanning iTunes Library XML: {target_xml}")
    try:
        with target_xml.open("rb") as fh:
            plist_data = plistlib.load(fh)
        tracks_dict = plist_data.get("Tracks")
        if not isinstance(tracks_dict, dict):
            return None

        candidates: list[dict] = []
        cloud_only_skipped = 0
        total = len(tracks_dict)
        for idx, track_info in enumerate(tracks_dict.values(), start=1):
            if idx % 2000 == 0:
                print(f"  ... scanned {idx}/{total} XML entries")
            if not isinstance(track_info, dict):
                continue
            if track_info.get("Track Type") not in (None, "File"):
                continue

            raw_date = track_info.get("Date Added")
            if not isinstance(raw_date, datetime):
                continue
            if raw_date.tzinfo is not None:
                added_dt = raw_date.astimezone().replace(tzinfo=None)
            else:
                added_dt = raw_date.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)

            if added_dt < cutoff_dt:
                continue

            loc_url = track_info.get("Location") or ""
            if not loc_url:
                cloud_only_skipped += 1
                continue

            path = _parse_itunes_xml_location(loc_url)
            if path and path.suffix.lower() in SUPPORTED_EXTENSIONS and path.exists():
                pid = _hex_pid_to_tuple(str(track_info.get("Persistent ID") or ""))
                candidates.append({
                    "path": path,
                    "date_added": added_dt,
                    "itunes_track": None,
                    "itunes_persistent_id": pid,
                })

        if HAS_WIN32:
            itunes = None
            try:
                itunes = win32com.client.Dispatch("iTunes.Application")
                com_total = int(itunes.LibraryPlaylist.Tracks.Count)
                if com_total > total:
                    diff = com_total - total
                    print(
                        f"[!] Warning: iTunes XML appears stale "
                        f"(XML has {total} tracks vs COM Library {com_total} tracks; "
                        f"{diff} track(s) missing from XML)."
                    )
                    switch_ans = input(
                        "Switch to COM scan (slower, always current)? (y/n) [default: y]: "
                    ).strip().lower()
                    if switch_ans in {"", "y", "yes"}:
                        print("-> Switching to COM scan...")
                        return None
            except Exception as com_chk_err:
                print(f"[!] Notice: Could not cross-check XML track count against COM ({com_chk_err}).")
            finally:
                itunes = None

        if cloud_only_skipped > 0:
            print(
                f"[!] Notice: Skipped {cloud_only_skipped} iCloud-only song(s) in this date range "
                "because they are not downloaded to disk yet."
            )
        candidates.sort(key=lambda x: x["date_added"], reverse=True)
        return candidates
    except Exception as e:
        print(f"[!] Could not parse iTunes Library XML ({e}); falling back to COM scan...")
        return None


def get_itunes_tracks_by_date_added(cutoff_dt: datetime) -> list[dict]:
    """
    Returns locally downloaded iTunes tracks whose DateAdded >= cutoff_dt.
    Uses fast 'iTunes Music Library.xml' parsing when USE_ITUNES_XML is True and XML
    is available/current, falling back to Windows iTunes COM iteration with progress
    output. Stores persistent IDs instead of live COM objects so references stay
    valid even if iTunes restarts.
    """
    if USE_ITUNES_XML:
        xml_candidates = get_itunes_tracks_from_xml(cutoff_dt)
        if xml_candidates is not None:
            return xml_candidates
    else:
        print("[Info] USE_ITUNES_XML is disabled; using Windows iTunes COM scan.")

    if not HAS_WIN32:
        print("[Error] 'pywin32' is required for iTunes Library COM fallback. Run: pip install pywin32")
        return []

    candidates: list[dict] = []
    cloud_only_skipped = 0
    com_error_count = 0

    try:
        itunes = win32com.client.Dispatch("iTunes.Application")
        tracks = itunes.LibraryPlaylist.Tracks
        total = tracks.Count
        print(f"Scanning {total} tracks in iTunes Library via COM (this may take a moment)...")

        for i in range(1, total + 1):
            if i % 500 == 0 or i == total:
                print(f"  ... scanned {i}/{total} COM tracks ({len(candidates)} matched)")
            try:
                track = tracks.Item(i)
                if getattr(track, "Kind", 0) != 1:
                    continue

                raw_date = getattr(track, "DateAdded", None)
                if raw_date is None:
                    continue

                if getattr(raw_date, "tzinfo", None) is not None:
                    local_dt = raw_date.astimezone()
                    added_dt = local_dt.replace(tzinfo=None)
                else:
                    added_dt = datetime(
                        raw_date.year,
                        raw_date.month,
                        raw_date.day,
                        raw_date.hour,
                        raw_date.minute,
                        raw_date.second,
                    )

                if added_dt < cutoff_dt:
                    continue

                loc = getattr(track, "Location", "") or ""
                if not loc:
                    cloud_only_skipped += 1
                    continue

                path = Path(loc)
                if path.suffix.lower() in SUPPORTED_EXTENSIONS and path.exists():
                    pid = _get_itunes_persistent_id(itunes, track)
                    candidates.append({
                        "path": path,
                        "date_added": added_dt,
                        "itunes_track": None,
                        "itunes_persistent_id": pid,
                    })
            except Exception:
                com_error_count += 1
                continue

        if cloud_only_skipped > 0:
            print(
                f"[!] Notice: Skipped {cloud_only_skipped} iCloud-only song(s) in this date range "
                "because they are not downloaded to disk yet. Download them in iTunes first."
            )
        if com_error_count > 0:
            print(f"[!] Notice: {com_error_count} library item(s) could not be read via COM.")
    except Exception as e:
        print(f"[Error] Could not connect to Windows iTunes: {e}")

    candidates.sort(key=lambda x: x["date_added"], reverse=True)
    return candidates


def get_folder_files_by_date(
    folder: Path,
    cutoff_dt: datetime,
    recursive: bool = False,
    use_ctime_only: bool = False,
) -> list[dict]:
    """
    Scans a local folder (optionally including album subfolders) for .mp3/.m4a
    files whose timestamp is >= cutoff_dt.
    Uses creation time only when use_ctime_only=True, otherwise max(ctime, mtime).
    Reports unsupported audio files and skips unreadable entries safely.
    """
    candidates: list[dict] = []
    unsupported_count = 0
    unsupported_exts = {".flac", ".wav", ".aac", ".ogg", ".wma", ".m4p", ".alac"}
    iterator = folder.rglob("*") if recursive else folder.iterdir()

    try:
        for entry in iterator:
            try:
                if not entry.is_file():
                    continue
                ext = entry.suffix.lower()
                if ext not in SUPPORTED_EXTENSIONS:
                    if ext in unsupported_exts:
                        unsupported_count += 1
                    continue
                stat = entry.stat()
                ts = stat.st_ctime if use_ctime_only else max(stat.st_ctime, stat.st_mtime)
                file_dt = datetime.fromtimestamp(ts)
                if file_dt >= cutoff_dt:
                    candidates.append({
                        "path": entry,
                        "date_added": file_dt,
                        "itunes_track": None,
                        "itunes_persistent_id": None,
                    })
            except (PermissionError, OSError):
                continue
    except (PermissionError, OSError) as e:
        print(f"[!] Warning scanning folder: {e}")

    if unsupported_count > 0:
        print(f"[!] Notice: Skipped {unsupported_count} unsupported audio file(s) (only .mp3 and .m4a are supported).")

    candidates.sort(key=lambda x: x["date_added"], reverse=True)
    return candidates


def deduplicate_candidates(candidates: list[dict]) -> list[dict]:
    """Removes duplicate candidate entries pointing to the same resolved file path."""
    seen: set[str] = set()
    unique: list[dict] = []
    for entry in candidates:
        try:
            key = os.path.normcase(str(entry["path"].resolve()))
        except OSError:
            key = os.path.normcase(str(entry["path"]))
        if key not in seen:
            seen.add(key)
            unique.append(entry)
    return unique


# ==============================================================================
# MATCH SCORING & RATE-LIMITED HTTP HELPERS
# ==============================================================================
def _has_edition_keyword(text: str) -> set[str]:
    low = unicodedata.normalize("NFKC", text).lower()
    found = set()
    for kw in LATIN_EDITION_KEYWORDS:
        if kw[-1].isalnum():
            pattern = rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])"
        else:
            pattern = rf"(?<![a-z0-9]){re.escape(kw)}(?=\s|$|[\)\]】）\-_,])"
        if re.search(pattern, low):
            found.add(kw)
    for kw in CJK_EDITION_KEYWORDS:
        if kw in low:
            found.add(kw)
    return found


def _is_cjk_or_hangul(text: str) -> bool:
    """Returns True if text contains CJK Hanzi, Hiragana/Katakana, or Korean Hangul."""
    return bool(re.search(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", text))


def score_candidate_match(
    query_artist: str,
    query_title: str,
    local_duration: float,
    cand_artist: str,
    cand_title: str,
    cand_duration: float,
) -> int:
    """
    Computes a 0-100 confidence score:
    - Falls back to NFKC-lowercase comparison for symbol-only titles/artists (e.g. '∞', '!!!')
      when normalize_text() returns ''.
    - Requires length ratio >= 0.6 for substring matches so short 4-char CJK
      titles don't false-match long unrelated titles.
    - Requires minimum length (>= 3) and length ratio (>= 0.4) for artist substring
      matches so 1-2 char artist names don't match unrelated artists.
    - Caps score at 69 (< 70 'ok' threshold) when query artist is empty or when
      unwanted Live/Karaoke/Remix editions are detected.
    - Caps unverified CJK/Hangul <-> Latin artist alias matches at 68.
    """
    q_trailing_words = set(
        re.findall(
            r"\b(?:remastered|remaster|version|edit|mix|mono|stereo|single)\b",
            query_title.lower(),
        )
    )
    q_title = normalize_text(query_title, preserve_edition_words=q_trailing_words)
    if not q_title and query_title and query_title.strip():
        q_title = unicodedata.normalize("NFKC", query_title.strip()).lower()
    c_title = normalize_text(cand_title, preserve_edition_words=q_trailing_words)
    if not c_title and cand_title and cand_title.strip():
        c_title = unicodedata.normalize("NFKC", cand_title.strip()).lower()

    q_artist = normalize_text(query_artist)
    if not q_artist and query_artist and query_artist.strip():
        q_artist = unicodedata.normalize("NFKC", query_artist.strip()).lower()
    c_artist = normalize_text(cand_artist)
    if not c_artist and cand_artist and cand_artist.strip():
        c_artist = unicodedata.normalize("NFKC", cand_artist.strip()).lower()

    if not q_title or not c_title:
        return 0

    score = 0
    exact_title = q_title == c_title
    if exact_title:
        score += 55
    else:
        min_len = min(len(q_title), len(c_title))
        max_len = max(len(q_title), len(c_title))
        len_ratio = (min_len / max_len) if max_len > 0 else 0.0
        if min_len >= 4 and len_ratio >= 0.6 and (q_title in c_title or c_title in q_title):
            score += 35
        else:
            return 0

    # Penalize unwanted Live/Karaoke/Instrumental/Remix versions
    q_editions = _has_edition_keyword(query_title)
    c_editions = _has_edition_keyword(cand_title)
    unwanted_editions = c_editions - q_editions
    if unwanted_editions:
        score -= 30

    dur_diff = abs(local_duration - cand_duration) if (local_duration > 0 and cand_duration > 0) else 999.0
    used_unverified_alias = False
    empty_query_artist = not q_artist

    # Artist matching + CJK/Hangul <-> Latin alias handling (check raw strings before normalization)
    if q_artist and c_artist:
        if q_artist == c_artist:
            score += 30
        else:
            min_art_len = min(len(q_artist), len(c_artist))
            max_art_len = max(len(q_artist), len(c_artist))
            art_ratio = (min_art_len / max_art_len) if max_art_len > 0 else 0.0
            if min_art_len >= 3 and art_ratio >= 0.4 and (q_artist in c_artist or c_artist in q_artist):
                score += 22
            else:
                q_is_asian = _is_cjk_or_hangul(query_artist)
                c_is_asian = _is_cjk_or_hangul(cand_artist)
                if (q_is_asian != c_is_asian) and exact_title and dur_diff <= 3.0:
                    score += 10
                    used_unverified_alias = True
                else:
                    score -= 22
    elif not q_artist:
        score += 15

    # Duration match
    if local_duration > 0 and cand_duration > 0:
        if dur_diff <= 3.0:
            score += 15
        elif dur_diff <= DURATION_TOLERANCE_SEC:
            score += 8
        elif dur_diff > 15.0:
            score -= 15

    final_score = max(0, min(100, score))
    if empty_query_artist and final_score >= CONF_OK:
        final_score = CONF_CAP_REVIEW
    if unwanted_editions and final_score >= CONF_OK:
        final_score = CONF_CAP_REVIEW
    if used_unverified_alias and final_score >= CONF_OK:
        final_score = CONF_ALIAS_CAP
    return final_score


_LAST_ITUNES_CALL_TS = 0.0
_ITUNES_CIRCUIT_OPEN_UNTIL = 0.0
_HOST_MIN_INTERVALS: dict[str, float] = {
    "itunes.apple.com": API_REQUEST_DELAY,
    "musicbrainz.org": 1.05,
    "coverartarchive.org": 1.05,
    "api.deezer.com": 0.35,
    "music.163.com": 0.5,
    "lrclib.net": 0.3,
}
_HOST_LAST_CALL_TS: dict[str, float] = {}
_HOST_PACE_LOCK = threading.Lock()
_MB_NEGATIVE_CACHE: set[tuple[str, str]] = set()
_MB_CACHE_LOCK = threading.Lock()
_ITUNES_SEARCH_CACHE: dict[tuple[str, str], list[dict]] = {}
_ITUNES_ALBUM_CACHE: dict[int, list[dict]] = {}
_ITUNES_CACHE_LOCK = threading.RLock()
_ITUNES_DISK_CACHE_MEM: dict | None = None
_ITUNES_DISK_CACHE_DIRTY_COUNT = 0


def _pace_host(url: str) -> None:
    """Enforces per-host minimum delay between consecutive HTTP requests (thread-safe)."""
    host = (urlparse(url).hostname or "").lower()
    min_interval = _HOST_MIN_INTERVALS.get(host, 0.0)
    if min_interval <= 0.0:
        return
    with _HOST_PACE_LOCK:
        now = time.monotonic()
        last_ts = _HOST_LAST_CALL_TS.get(host, 0.0)
        target_ts = max(now, last_ts + min_interval)
        wait_time = target_ts - now
        _HOST_LAST_CALL_TS[host] = target_ts
    if wait_time > 0.0:
        time.sleep(wait_time)


def _parse_retry_after(header_val: str | None, default_sec: float) -> float:
    """Parses Retry-After header (numeric seconds or HTTP-date), capped at 60s."""
    if not header_val:
        return min(60.0, default_sec)
    raw = header_val.strip()
    if raw.isdigit():
        return max(1.0, min(60.0, float(int(raw))))
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is not None:
            now_dt = datetime.now(dt.tzinfo)
        else:
            now_dt = datetime.now()
        delta = (dt - now_dt).total_seconds()
        if delta > 0:
            return max(1.0, min(60.0, delta))
    except Exception:
        pass
    return min(60.0, default_sec)


def get_with_retry(
    url: str,
    params: dict | None = None,
    timeout: int | float | tuple[float, float] = 12,
    max_retries: int = 3,
    headers: dict | None = None,
    is_itunes_api: bool = False,
    stream: bool = False,
) -> requests.Response:
    """
    HTTP GET with per-host rate limiting, timed circuit-breaker cooldown (60s) on
    sustained Apple throttling, capped Retry-After (numeric or HTTP-date),
    (connect, read) timeout tuples, and jittered transient retries.
    """
    global _LAST_ITUNES_CALL_TS, _ITUNES_CIRCUIT_OPEN_UNTIL

    if is_itunes_api and time.monotonic() < _ITUNES_CIRCUIT_OPEN_UNTIL:
        raise requests.HTTPError("Apple iTunes API cooling down due to rate limit.")

    timeout_tuple: tuple[float, float] = (
        timeout if isinstance(timeout, tuple) else (5.0, float(timeout))
    )

    for attempt in range(1, max_retries + 1):
        _pace_host(url)
        if is_itunes_api:
            _LAST_ITUNES_CALL_TS = time.monotonic()

        try:
            resp = SESSION.get(
                url,
                params=params,
                headers=headers,
                timeout=timeout_tuple,
                stream=stream,
            )
        except requests.RequestException:
            if attempt == max_retries:
                raise
            time.sleep((1.5 * attempt) + random.uniform(0.2, 0.8))
            continue

        if resp.status_code == 429 or (is_itunes_api and resp.status_code == 403):
            if stream:
                resp.close()
            if attempt == max_retries:
                if is_itunes_api:
                    _ITUNES_CIRCUIT_OPEN_UNTIL = time.monotonic() + 60.0
                    print("    [!] Apple API rate limit persisted; cooling down Apple queries for 60s.")
                raise requests.HTTPError(f"HTTP {resp.status_code} rate limit persisted.")
            wait_sec = _parse_retry_after(
                resp.headers.get("Retry-After"),
                default_sec=(10.0 * attempt) + random.uniform(0.5, 2.5),
            )
            print(
                f"    [!] Rate limited (HTTP {resp.status_code}). "
                f"Waiting {wait_sec:.1f}s before retry ({attempt}/{max_retries})..."
            )
            time.sleep(wait_sec)
            continue

        if resp.status_code >= 500:
            if stream:
                resp.close()
            if attempt == max_retries:
                resp.raise_for_status()
            time.sleep((1.5 * attempt) + random.uniform(0.2, 0.8))
            continue

        try:
            resp.raise_for_status()
        except Exception:
            if stream:
                resp.close()
            raise
        return resp

    raise requests.HTTPError("Request failed after retries.")


def split_primary_artist(artist: str) -> str:
    """Extracts primary artist while preserving configured slash band names like 'AC/DC'."""
    if not artist:
        return ""
    stripped = artist.strip()
    if stripped.lower() in SLASH_ARTIST_EXCEPTIONS:
        return stripped
    return re.split(r"[;/_、]|\s+feat\.?\s+|\s+ft\.?\s+", stripped, flags=re.IGNORECASE)[0].strip()


# ==============================================================================
# MULTI-SOURCE ONLINE METADATA, ARTWORK & LYRICS WATERFALL
# ==============================================================================
def _load_itunes_disk_cache() -> dict:
    """Returns the in-memory copy of the on-disk search cache, dropping expired or malformed entries."""
    global _ITUNES_DISK_CACHE_MEM
    with _ITUNES_CACHE_LOCK:
        if _ITUNES_DISK_CACHE_MEM is None:
            entries: dict = {}
            try:
                data = json.loads(ITUNES_DISK_CACHE_PATH.read_text(encoding="utf-8"))
                now = time.time()
                entries = {
                    key: val
                    for key, val in data.items()
                    if isinstance(val, dict)
                    and isinstance(val.get("results"), list)
                    and isinstance(val.get("ts"), (int, float))
                    and 0 <= now - val["ts"] < ITUNES_DISK_CACHE_TTL_SEC
                }
            except Exception as e:
                LOGGER.debug("iTunes disk cache not loaded: %s", e)
            _ITUNES_DISK_CACHE_MEM = entries
        return _ITUNES_DISK_CACHE_MEM


def _flush_itunes_disk_cache() -> None:
    """Writes the on-disk search cache atomically if it has new entries."""
    global _ITUNES_DISK_CACHE_DIRTY_COUNT
    with _ITUNES_CACHE_LOCK:
        if _ITUNES_DISK_CACHE_MEM is None or _ITUNES_DISK_CACHE_DIRTY_COUNT <= 0:
            return
        try:
            _write_json_atomic(ITUNES_DISK_CACHE_PATH, _ITUNES_DISK_CACHE_MEM)
            _ITUNES_DISK_CACHE_DIRTY_COUNT = 0
        except Exception as e:
            LOGGER.debug("iTunes disk cache not saved: %s", e)


atexit.register(_flush_itunes_disk_cache)


def _search_itunes_storefront(term: str, country: str) -> list[dict]:
    """Queries a single Apple iTunes Search storefront (cached per term+storefront, in memory and on disk)."""
    global _ITUNES_DISK_CACHE_DIRTY_COUNT
    cache_key = (term.strip().lower(), country.lower())
    if cache_key in _ITUNES_SEARCH_CACHE:
        return _ITUNES_SEARCH_CACHE[cache_key]
    disk_key = f"{cache_key[1]}|{cache_key[0]}"
    if ENABLE_ITUNES_DISK_CACHE:
        stored = _load_itunes_disk_cache().get(disk_key)
        if stored and time.time() - stored["ts"] < ITUNES_DISK_CACHE_TTL_SEC:
            with _ITUNES_CACHE_LOCK:
                _ITUNES_SEARCH_CACHE[cache_key] = stored["results"]
            return stored["results"]
    resp = get_with_retry(
        "https://itunes.apple.com/search",
        params={"term": term, "country": country, "entity": "song", "limit": 8},
        timeout=12,
        max_retries=3,
        is_itunes_api=True,
    )
    results = resp.json().get("results", [])
    with _ITUNES_CACHE_LOCK:
        _ITUNES_SEARCH_CACHE[cache_key] = results
    # Empty results are not persisted so newly released songs are found on the next run
    if ENABLE_ITUNES_DISK_CACHE and results:
        with _ITUNES_CACHE_LOCK:
            _load_itunes_disk_cache()[disk_key] = {"ts": time.time(), "results": results}
            _ITUNES_DISK_CACHE_DIRTY_COUNT += 1
            if _ITUNES_DISK_CACHE_DIRTY_COUNT >= RESUME_CACHE_FLUSH_INTERVAL:
                _flush_itunes_disk_cache()
    return results


def fetch_itunes_album_tracks(collection_id: int, country: str = "hk") -> list[dict]:
    """
    Fetches all tracks for an iTunes album once via lookup?id=<collectionId>&entity=song
    and caches the result in _ITUNES_ALBUM_CACHE for sibling songs.
    """
    if not collection_id or collection_id <= 0:
        return []
    if collection_id in _ITUNES_ALBUM_CACHE:
        return _ITUNES_ALBUM_CACHE[collection_id]
    if time.monotonic() < _ITUNES_CIRCUIT_OPEN_UNTIL:
        return []
    try:
        resp = get_with_retry(
            "https://itunes.apple.com/lookup",
            params={"id": collection_id, "entity": "song", "country": country.lower()},
            timeout=12,
            max_retries=2,
            is_itunes_api=True,
        )
        results = resp.json().get("results", [])
        tracks = [
            item for item in results
            if item.get("wrapperType") == "track" and item.get("kind") == "song"
        ]
        with _ITUNES_CACHE_LOCK:
            _ITUNES_ALBUM_CACHE[collection_id] = tracks
        return tracks
    except Exception as e:
        print(f"    [!] iTunes album lookup warning (collectionId={collection_id}): {e}")
        return []


def _match_from_album_tracks(
    album_tracks: list[dict],
    artist: str,
    title: str,
    local_duration: float = 0.0,
    country: str = "hk",
) -> dict | None:
    """
    Matches a sibling song against cached tracks from an iTunes album lookup.
    Returns a metadata dict if a confident match (>= 70) is found, else None.
    """
    if not album_tracks:
        return None
    clean_artist = split_primary_artist(artist)
    best_item = None
    best_sc = 0
    for item in album_tracks:
        cand_title = item.get("trackName", "")
        cand_artist = item.get("artistName", "")
        cand_dur = float(item.get("trackTimeMillis") or 0) / 1000.0
        sc = score_candidate_match(
            clean_artist, title, local_duration, cand_artist, cand_title, cand_dur
        )
        if sc > best_sc:
            best_sc = sc
            best_item = item

    if not best_item or best_sc < CONF_OK:
        return None

    raw_art_url = best_item.get("artworkUrl100", "")
    artwork_url = raw_art_url.replace("100x100bb", "1000x1000bb") if raw_art_url else ""
    artwork_fallback = raw_art_url.replace("100x100bb", "600x600bb") if raw_art_url else ""
    release_date = best_item.get("releaseDate", "")
    release_year = release_date[:4] if len(release_date) >= 4 else ""
    resolved_artist = best_item.get("artistName", artist)
    resolved_album_artist = best_item.get("collectionArtistName") or resolved_artist

    return {
        "title": best_item.get("trackName", title),
        "artist": resolved_artist,
        "album_artist": resolved_album_artist,
        "album": best_item.get("collectionName", ""),
        "collection_id": int(best_item.get("collectionId") or 0),
        "composer": "",
        "genre": best_item.get("primaryGenreName", ""),
        "year": release_year,
        "track_number": int(best_item.get("trackNumber") or 0),
        "track_count": int(best_item.get("trackCount") or 0),
        "disc_number": int(best_item.get("discNumber") or 0),
        "disc_count": int(best_item.get("discCount") or 0),
        "artwork_url": artwork_url,
        "artwork_url_fallback": artwork_fallback if artwork_fallback != artwork_url else raw_art_url,
        "confidence": best_sc,
        "source": f"iTunes Album Cache ({country.upper()})",
    }


def fetch_deezer_metadata(artist: str, title: str, local_duration: float = 0.0) -> dict | None:
    """
    Fallback Source 2: Queries Deezer Public API with strict artist+title
    scoring, album-tier ranking (penalizing compilations/Various Artists),
    top-3 alternative candidate tracking, and optional /track/{id} + /album/{id}
    detail lookup for year, genre, and track/disc numbers.
    """
    try:
        safe_title = title.replace('"', "").strip()
        safe_artist = artist.replace('"', "").strip()
        q = f'artist:"{safe_artist}" track:"{safe_title}"' if safe_artist else f'track:"{safe_title}"'
        resp = get_with_retry(
            "https://api.deezer.com/search",
            params={"q": q, "limit": 8},
            timeout=10,
            max_retries=2,
        )
        data = resp.json().get("data", [])
        if not data:
            return None

        scored_items: list[tuple[tuple[int, int], int, dict]] = []
        for item in data:
            cand_title = item.get("title", "")
            cand_artist = (item.get("artist") or {}).get("name", "")
            cand_dur = float(item.get("duration") or 0)
            sc = score_candidate_match(
                artist, title, local_duration, cand_artist, cand_title, cand_dur
            )
            if sc < CONF_MIN_ACCEPT:
                continue
            alb_title = ((item.get("album") or {}).get("title") or "").lower()
            tier = _album_priority_tier({"collectionName": alb_title, "collectionArtistName": cand_artist})
            scored_items.append(((sc, tier), sc, item))

        if not scored_items:
            return None

        scored_items.sort(key=lambda x: x[0], reverse=True)
        _, best_score, best_item = scored_items[0]

        album_obj = best_item.get("album") or {}
        artist_obj = best_item.get("artist") or {}
        cover_url = album_obj.get("cover_xl") or album_obj.get("cover_big") or ""
        cover_fallback = album_obj.get("cover_big") or album_obj.get("cover_medium") or ""

        track_number = 0
        track_count = 0
        disc_number = 0
        release_year = ""
        genre_name = ""

        if DEEZER_FETCH_DETAILS:
            track_id = best_item.get("id")
            if track_id:
                try:
                    t_resp = get_with_retry(
                        f"https://api.deezer.com/track/{track_id}",
                        timeout=8,
                        max_retries=1,
                    )
                    t_data = t_resp.json()
                    track_number = int(t_data.get("track_position") or 0)
                    disc_number = int(t_data.get("disk_number") or 0)
                    rel_date = str(t_data.get("release_date") or "")
                    if len(rel_date) >= 4 and rel_date[:4].isdigit():
                        release_year = rel_date[:4]
                except Exception:
                    pass

            album_id = album_obj.get("id")
            if album_id:
                try:
                    a_resp = get_with_retry(
                        f"https://api.deezer.com/album/{album_id}",
                        timeout=8,
                        max_retries=1,
                    )
                    a_data = a_resp.json()
                    track_count = int(a_data.get("nb_tracks") or 0)
                    if not release_year:
                        a_rel = str(a_data.get("release_date") or "")
                        if len(a_rel) >= 4 and a_rel[:4].isdigit():
                            release_year = a_rel[:4]
                    genres_data = (a_data.get("genres") or {}).get("data") or []
                    if genres_data and isinstance(genres_data[0], dict):
                        genre_name = str(genres_data[0].get("name") or "")
                except Exception:
                    pass

        alternatives: list[dict] = []
        seen_keys = {
            (
                normalize_text(best_item.get("title", "")),
                normalize_text(artist_obj.get("name", "")),
                normalize_text(album_obj.get("title", "")),
            )
        }
        for _, alt_sc, alt_item in scored_items[1:]:
            if len(alternatives) >= 3:
                break
            alt_alb = alt_item.get("album") or {}
            alt_art = alt_item.get("artist") or {}
            alt_key = (
                normalize_text(alt_item.get("title", "")),
                normalize_text(alt_art.get("name", "")),
                normalize_text(alt_alb.get("title", "")),
            )
            if alt_key in seen_keys:
                continue
            seen_keys.add(alt_key)
            alt_cov = alt_alb.get("cover_xl") or alt_alb.get("cover_big") or ""
            alt_cov_fb = alt_alb.get("cover_big") or alt_alb.get("cover_medium") or ""
            alternatives.append({
                "title": alt_item.get("title", title),
                "artist": alt_art.get("name", artist),
                "album_artist": alt_art.get("name", artist),
                "album": alt_alb.get("title", ""),
                "collection_id": 0,
                "composer": "",
                "genre": "",
                "year": "",
                "track_number": 0,
                "track_count": 0,
                "disc_number": 0,
                "disc_count": 0,
                "artwork_url": alt_cov,
                "artwork_url_fallback": alt_cov_fb if alt_cov_fb != alt_cov else "",
                "confidence": alt_sc,
                "source": "Deezer",
            })

        return {
            "title": best_item.get("title", title),
            "artist": artist_obj.get("name", artist),
            "album_artist": artist_obj.get("name", artist),
            "album": album_obj.get("title", ""),
            "collection_id": 0,
            "composer": "",
            "genre": genre_name,
            "year": release_year,
            "track_number": track_number,
            "track_count": track_count,
            "disc_number": disc_number,
            "disc_count": 0,
            "artwork_url": cover_url,
            "artwork_url_fallback": cover_fallback if cover_fallback != cover_url else "",
            "confidence": best_score,
            "source": "Deezer",
            "alternatives": alternatives,
        }
    except Exception as e:
        LOGGER.warning("    [!] Deezer lookup error (%s): %s", type(e).__name__, e)
        return None


def fetch_musicbrainz_credits(
    artist: str,
    title: str,
    local_duration: float = 0.0,
    check_cover: bool = True,
    need_composer: bool = True,
) -> dict:
    """
    Fallback Source 3: Queries MusicBrainz (paced via per-host rate limiter):
    - Uses thread-safe negative cache to avoid repeating lookups for unmatched songs.
    - Escapes Lucene backslashes and double quotes in title and artist.
    - Scores recordings by title, artist, and duration instead of blindly taking [0].
    - Filters for Official releases and selects the EARLIEST valid release year.
    - Only queries Cover Art Archive when check_cover and ENABLE_COVER_ART_ARCHIVE are True.
    - Only performs the recording detail call when need_composer is True.
    """
    extra = {"composer": "", "year": "", "artwork_url": ""}
    neg_key = (normalize_text(artist), normalize_text(title))
    with _MB_CACHE_LOCK:
        if neg_key in _MB_NEGATIVE_CACHE:
            return extra

    max_valid_year = datetime.now().year + 1
    try:
        esc_title = title.replace("\\", "\\\\").replace('"', '\\"').strip()
        esc_artist = artist.replace("\\", "\\\\").replace('"', '\\"').strip()
        query = f'recording:"{esc_title}"' + (f' AND artist:"{esc_artist}"' if esc_artist else "")
        resp = get_with_retry(
            "https://musicbrainz.org/ws/2/recording/",
            params={"query": query, "fmt": "json", "limit": 5},
            headers=MB_HEADERS,
            timeout=10,
            max_retries=2,
        )
        recordings = resp.json().get("recordings", [])
        if not recordings:
            with _MB_CACHE_LOCK:
                _MB_NEGATIVE_CACHE.add(neg_key)
            return extra

        best_rec = None
        best_sc = 0
        for rec in recordings:
            r_title = rec.get("title", "")
            r_artists = " ".join(
                ac.get("name", "") for ac in rec.get("artist-credit", []) if isinstance(ac, dict)
            )
            r_dur = float(rec.get("length") or 0) / 1000.0
            sc = score_candidate_match(artist, title, local_duration, r_artists, r_title, r_dur)
            if sc > best_sc:
                best_sc = sc
                best_rec = rec

        if not best_rec or best_sc < CONF_MIN_ACCEPT:
            with _MB_CACHE_LOCK:
                _MB_NEGATIVE_CACHE.add(neg_key)
            return extra

        releases = best_rec.get("releases", [])
        official_releases = [r for r in releases if (r.get("status") or "").lower() == "official"]
        target_releases = official_releases or releases

        years = []
        for rel in target_releases:
            d = rel.get("date", "")
            if len(d) >= 4 and d[:4].isdigit():
                yr = int(d[:4])
                if 1900 <= yr <= max_valid_year:
                    years.append(str(yr))
        if years:
            extra["year"] = min(years)

        if check_cover and ENABLE_COVER_ART_ARCHIVE and target_releases:
            for rel in target_releases[:3]:
                rel_id = rel.get("id")
                if not rel_id:
                    continue
                caa_url = f"https://coverartarchive.org/release/{rel_id}/front-500"
                try:
                    _pace_host(caa_url)
                    head = SESSION.head(caa_url, allow_redirects=True, timeout=(5.0, 6.0))
                    if head.status_code == 200:
                        extra["artwork_url"] = caa_url
                        break
                except Exception:
                    continue

        rec_id = best_rec.get("id")
        if rec_id and need_composer:
            detail_resp = get_with_retry(
                f"https://musicbrainz.org/ws/2/recording/{rec_id}",
                params={"fmt": "json", "inc": "artist-rels+work-rels+work-level-rels"},
                headers=MB_HEADERS,
                timeout=10,
                max_retries=2,
            )
            composers: list[str] = []
            top_rels = detail_resp.json().get("relations", [])
            for rel in top_rels:
                if rel.get("type") == "composer" and "artist" in rel:
                    name = rel["artist"].get("name")
                    if name and name not in composers:
                        composers.append(name)
                if "work" in rel and isinstance(rel["work"], dict):
                    for w_rel in rel["work"].get("relations", []):
                        if w_rel.get("type") == "composer" and "artist" in w_rel:
                            name = w_rel["artist"].get("name")
                            if name and name not in composers:
                                composers.append(name)
            if composers:
                extra["composer"] = " / ".join(composers)
    except Exception as e:
        print(f"    [!] MusicBrainz lookup warning ({type(e).__name__}): {e}")
    return extra


def _album_priority_tier(item: dict) -> int:
    """
    Ranks release types when scores tie:
      2 = Full Studio Album
      1 = Single / EP ('- Single')
      0 = Compilation / Greatest Hits / Various Artists
    """
    alb = (item.get("collectionName") or "").lower()
    alb_art = (item.get("collectionArtistName") or "").lower()
    if "various artists" in alb_art:
        return 0
    comp_words = ("greatest hits", "best of", "collection", "anthology", "精選", "精选", "合輯", "合辑")
    if any(w in alb for w in comp_words):
        return 0
    if alb.endswith("- single") or alb.endswith("(single)"):
        return 1
    return 2


def _build_itunes_meta(item: dict, conf: int, storefront: str, artist: str, title: str) -> dict:
    """Converts one iTunes Search result into the internal metadata dict."""
    raw_art = item.get("artworkUrl100", "")
    art_url = raw_art.replace("100x100bb", "1000x1000bb") if raw_art else ""
    art_fb = raw_art.replace("100x100bb", "600x600bb") if raw_art else ""
    rel_date = item.get("releaseDate", "")
    rel_year = rel_date[:4] if len(rel_date) >= 4 else ""
    res_artist = item.get("artistName", artist)
    res_alb_artist = item.get("collectionArtistName") or res_artist
    return {
        "title": item.get("trackName", title),
        "artist": res_artist,
        "album_artist": res_alb_artist,
        "album": item.get("collectionName", ""),
        "collection_id": int(item.get("collectionId") or 0),
        "composer": "",
        "genre": item.get("primaryGenreName", ""),
        "year": rel_year,
        "track_number": int(item.get("trackNumber") or 0),
        "track_count": int(item.get("trackCount") or 0),
        "disc_number": int(item.get("discNumber") or 0),
        "disc_count": int(item.get("discCount") or 0),
        "artwork_url": art_url,
        "artwork_url_fallback": art_fb if art_fb != art_url else raw_art,
        "confidence": conf,
        "source": f"iTunes ({storefront.upper()})",
    }


def _evaluate_results(
    items: list[dict],
    artist: str,
    clean_artist: str,
    title: str,
    local_duration: float,
    preferred_collection_id: int | None,
    country: str,
) -> tuple[dict | None, tuple[int, int, int, int], int, list[tuple[tuple[int, int, int, int], dict]]]:
    """
    Scores and ranks one storefront result list.
    Returns (best_item, best_rank_tuple, best_item_conf, ranked_candidates).
    """
    best_item: dict | None = None
    best_rank_tuple = (-1, 0, 0, -9999)
    best_item_conf = 0
    candidates: list[tuple[tuple[int, int, int, int], dict]] = []
    for item in items:
        cand_title = item.get("trackName", "")
        cand_artist = item.get("artistName", "")
        cand_dur = float(item.get("trackTimeMillis") or 0) / 1000.0
        sc = score_candidate_match(
            clean_artist, title, local_duration, cand_artist, cand_title, cand_dur
        )
        if sc < CONF_MIN_CANDIDATE:
            continue
        same_collection = (
            1
            if (preferred_collection_id and item.get("collectionId") == preferred_collection_id)
            else 0
        )
        album_tier = _album_priority_tier(item)
        rel_date = item.get("releaseDate") or "9999-12-31"
        rank_tuple = (
            sc + (15 if same_collection else 0),
            same_collection,
            album_tier,
            -int(rel_date[:4]) if rel_date[:4].isdigit() else -9999,
        )
        candidates.append((rank_tuple, _build_itunes_meta(item, sc, country, artist, title)))
        if rank_tuple > best_rank_tuple:
            best_rank_tuple = rank_tuple
            best_item = item
            best_item_conf = sc
    return best_item, best_rank_tuple, best_item_conf, candidates


def fetch_itunes_metadata(
    artist: str,
    title: str,
    local_duration: float = 0.0,
    preferred_collection_id: int | None = None,
) -> dict | None:
    """
    Multi-Source Metadata Waterfall:
      1. Apple iTunes Storefronts (HK -> TW -> US). Continues checking subsequent
         storefronts if the current best score is < 75. Collects top-3 distinct
         alternative candidates for low-confidence preview selection.
      2. Deezer Public API fallback if Apple has no confident match or lacks artwork.
    """
    clean_artist = split_primary_artist(artist)
    query = f"{clean_artist} {title}".strip() if clean_artist else title

    best_overall_meta: dict | None = None
    best_overall_rank = (-1, 0, 0, -9999)
    best_overall_conf = 0
    collected_candidates: list[tuple[tuple[int, int, int, int], dict]] = []

    if time.monotonic() < _ITUNES_CIRCUIT_OPEN_UNTIL:
        rem = int(_ITUNES_CIRCUIT_OPEN_UNTIL - time.monotonic())
        LOGGER.warning("    [!] Apple API cooling down (%ds left); falling back to Deezer...", rem)

    for idx, country in enumerate(ITUNES_STOREFRONTS):
        if time.monotonic() < _ITUNES_CIRCUIT_OPEN_UNTIL:
            break
        try:
            results = _search_itunes_storefront(query, country)
            eval_args = (artist, clean_artist, title, local_duration, preferred_collection_id, country)
            best_item, best_rank_tuple, best_item_conf, ranked = _evaluate_results(results, *eval_args)
            collected_candidates.extend(ranked)

            if best_item is None and clean_artist and idx == 0:
                results_title_only = _search_itunes_storefront(title, country)
                best_item, best_rank_tuple, best_item_conf, ranked = _evaluate_results(
                    results_title_only, *eval_args
                )
                collected_candidates.extend(ranked)

            if best_item is not None and best_rank_tuple > best_overall_rank:
                best_overall_rank = best_rank_tuple
                best_overall_conf = best_item_conf
                best_overall_meta = _build_itunes_meta(best_item, best_item_conf, country, artist, title)
                # Stop searching additional storefronts once we have a high-confidence hit
                if best_overall_conf >= CONF_STOP_SEARCH:
                    break
        except Exception as e:
            LOGGER.warning("    [!] iTunes (%s) lookup warning for '%s': %s", country.upper(), query, e)

    meta = best_overall_meta
    if meta:
        # Attach up to 3 distinct alternative candidates ranked immediately below the primary hit
        collected_candidates.sort(key=lambda x: x[0], reverse=True)
        alternatives: list[dict] = []
        seen_keys = {
            (
                normalize_text(meta.get("title", "")),
                normalize_text(meta.get("artist", "")),
                normalize_text(meta.get("album", "")),
            )
        }
        for _, cand_meta in collected_candidates:
            if len(alternatives) >= 3:
                break
            ckey = (
                normalize_text(cand_meta.get("title", "")),
                normalize_text(cand_meta.get("artist", "")),
                normalize_text(cand_meta.get("album", "")),
            )
            if ckey in seen_keys:
                continue
            seen_keys.add(ckey)
            alternatives.append(cand_meta)
        meta["alternatives"] = alternatives

    if not meta:
        meta = fetch_deezer_metadata(clean_artist, title, local_duration)

    if not meta:
        return None

    if not meta.get("artwork_url"):
        dz = fetch_deezer_metadata(meta["artist"], meta["title"], local_duration)
        if dz and dz.get("artwork_url"):
            meta["artwork_url"] = dz["artwork_url"]
            meta["source"] += " + Deezer Art"

    return meta


def detect_image_format(image_bytes: bytes) -> tuple[str, int] | None:
    """
    Inspects magic bytes to ensure downloaded bytes are a valid JPEG or PNG image.
    Returns (mime_type, MP4Cover_format) or None if invalid/HTML error page.
    """
    if not image_bytes or len(image_bytes) < 16:
        return None
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", MP4Cover.FORMAT_JPEG
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", MP4Cover.FORMAT_PNG
    return None


def get_image_dimensions(image_bytes: bytes) -> tuple[int, int] | None:
    """
    Extracts (width, height) from JPEG or PNG bytes.
    Uses Pillow when installed, falling back to lightweight PNG/JPEG header parsing.
    """
    if not image_bytes or len(image_bytes) < 24:
        return None
    if HAS_PIL:
        try:
            with Image.open(io.BytesIO(image_bytes)) as img:
                return int(img.width), int(img.height)
        except Exception:
            pass
    # PNG IHDR chunk: bytes 16..24 are big-endian width, height
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n") and image_bytes[12:16] == b"IHDR":
        w, h = struct.unpack(">II", image_bytes[16:24])
        return int(w), int(h)
    # JPEG SOF marker scan
    if image_bytes.startswith(b"\xff\xd8"):
        idx = 2
        n = len(image_bytes)
        sof_markers = {
            0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
            0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
        }
        while idx + 4 < n:
            if image_bytes[idx] != 0xFF:
                idx += 1
                continue
            while idx < n and image_bytes[idx] == 0xFF:
                idx += 1
            if idx >= n:
                break
            marker = image_bytes[idx]
            idx += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if idx + 2 > n:
                break
            seg_len = struct.unpack(">H", image_bytes[idx : idx + 2])[0]
            if seg_len < 2 or idx + seg_len > n:
                break
            if marker in sof_markers and seg_len >= 7:
                h, w = struct.unpack(">HH", image_bytes[idx + 3 : idx + 7])
                return int(w), int(h)
            idx += seg_len
    return None


_ARTWORK_CACHE: OrderedDict[str, bytes] = OrderedDict()
_ARTWORK_CACHE_LOCK = threading.Lock()


def fetch_artwork_bytes(artwork_url: str, fallback_url: str = "") -> bytes | None:
    """
    Downloads album cover image (thread-safe LRU-cached, bounded by MAX_ARTWORK_CACHE_ITEMS),
    enforces MAX_ARTWORK_BYTES size cap, validates Content-Type + image magic bytes,
    rejects thumbnails smaller than MIN_ARTWORK_DIMENSION, and falls back to
    fallback_url if the primary URL fails.
    """
    urls_to_try = [u for u in (artwork_url, fallback_url) if u]
    if not urls_to_try:
        return None

    for url in urls_to_try:
        with _ARTWORK_CACHE_LOCK:
            if url in _ARTWORK_CACHE:
                _ARTWORK_CACHE.move_to_end(url)
                return _ARTWORK_CACHE[url]
        try:
            resp = get_with_retry(url, timeout=15, max_retries=2, stream=True)
            try:
                ctype = resp.headers.get("Content-Type", "").lower()
                if ctype and not ctype.startswith("image/"):
                    continue
                content_len = resp.headers.get("Content-Length")
                if content_len and content_len.isdigit() and int(content_len) > MAX_ARTWORK_BYTES:
                    print(f"    [!] Artwork too large ({int(content_len) // (1024 * 1024)} MB); skipping.")
                    continue
                chunks: list[bytes] = []
                total_size = 0
                too_large = False
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total_size += len(chunk)
                    if total_size > MAX_ARTWORK_BYTES:
                        too_large = True
                        break
                    chunks.append(chunk)
                if too_large:
                    print("    [!] Artwork exceeded size cap during download; skipping.")
                    continue
                raw_bytes = b"".join(chunks)
            finally:
                resp.close()

            if detect_image_format(raw_bytes) is None:
                continue
            dims = get_image_dimensions(raw_bytes)
            if dims and (dims[0] < MIN_ARTWORK_DIMENSION or dims[1] < MIN_ARTWORK_DIMENSION):
                print(f"    [!] Rejecting low-res thumbnail artwork ({dims[0]}x{dims[1]}).")
                continue

            with _ARTWORK_CACHE_LOCK:
                _ARTWORK_CACHE[url] = raw_bytes
                _ARTWORK_CACHE.move_to_end(url)
                while len(_ARTWORK_CACHE) > MAX_ARTWORK_CACHE_ITEMS:
                    _ARTWORK_CACHE.popitem(last=False)
            return raw_bytes
        except Exception as e:
            print(f"    [!] Artwork download warning ({type(e).__name__}): {e}")
            continue
    return None


def _fetch_netease_lyrics(
    artist: str,
    title: str,
    local_duration: float = 0.0,
    convert_to_trad: bool = False,
) -> str:
    """
    Fallback Lyrics Source: Queries official NetEase Cloud Music API (or configured
    self-hosted mirror), verifying title/artist/duration match and filtering placeholders.
    """
    ne_headers = {
        "Referer": "https://music.163.com/",
        "User-Agent": HEADERS["User-Agent"],
    }
    try:
        resp = get_with_retry(
            # "/search/get/web" returns an encrypted string as "result"; this path returns plain JSON
            f"{NETEASE_API_BASE}/search/get",
            params={"s": f"{artist} {title}".strip(), "type": 1, "limit": 6},
            headers=ne_headers,
            timeout=10,
            max_retries=2,
        )
        songs = resp.json().get("result", {}).get("songs", [])
        if not songs:
            return ""

        best_song_id = None
        best_sc = 0
        for s in songs:
            s_title = s.get("name", "")
            s_artists = " ".join(a.get("name", "") for a in s.get("artists", []))
            s_dur = float(s.get("duration") or 0) / 1000.0
            sc = score_candidate_match(artist, title, local_duration, s_artists, s_title, s_dur)
            if sc > best_sc:
                best_sc = sc
                best_song_id = s.get("id")

        if not best_song_id or best_sc < CONF_MIN_ACCEPT:
            return ""

        lyr_resp = get_with_retry(
            f"{NETEASE_API_BASE}/song/lyric",
            params={"id": best_song_id, "lv": 1, "kv": 1, "tv": -1},
            headers=ne_headers,
            timeout=10,
            max_retries=2,
        )
        raw_lrc = lyr_resp.json().get("lrc", {}).get("lyric", "")
        return clean_lyrics_text(raw_lrc, convert_to_trad=convert_to_trad)
    except Exception as e:
        print(f"    [!] NetEase lyrics lookup warning ({type(e).__name__}): {e}")
        return ""


def fetch_lyrics(
    artist: str,
    title: str,
    local_duration: float = 0.0,
    convert_to_trad: bool = False,
) -> tuple[str, str]:
    """
    Multi-Source Lyrics Waterfall with title/artist/duration verification
    and instrumental filtering:
      1. LRCLIB exact match (/api/get with duration, then without duration on 404),
         verified via score_candidate_match and DURATION_TOLERANCE_SEC.
      2. LRCLIB search (/api/search)
      3. NetEase Cloud Music (/api/song/lyric)
    """
    clean_artist = split_primary_artist(artist)
    for use_dur in ([True, False] if local_duration > 0 else [False]):
        try:
            params: dict = {"artist_name": clean_artist, "track_name": title}
            if use_dur:
                params["duration"] = int(round(local_duration))
            resp = get_with_retry("https://lrclib.net/api/get", params=params, timeout=10, max_retries=2)
            data = resp.json()
            if not data.get("instrumental", False):
                c_title = data.get("trackName", "")
                c_artist = data.get("artistName", "")
                c_dur = float(data.get("duration") or 0.0)
                sc = score_candidate_match(
                    clean_artist, title, local_duration, c_artist, c_title, c_dur
                )
                dur_ok = (
                    local_duration <= 0
                    or c_dur <= 0
                    or abs(local_duration - c_dur) <= DURATION_TOLERANCE_SEC
                )
                if sc >= CONF_MIN_ACCEPT and dur_ok:
                    lyrics = clean_lyrics_text(
                        data.get("plainLyrics") or data.get("syncedLyrics") or "",
                        convert_to_trad=convert_to_trad,
                    )
                    if lyrics:
                        return lyrics, "LRCLIB"
            break
        except requests.HTTPError as e:
            if getattr(e.response, "status_code", None) == 404:
                continue
            print(f"    [!] LRCLIB exact lookup warning: {e}")
            break
        except Exception as e:
            print(f"    [!] LRCLIB exact lookup warning ({type(e).__name__}): {e}")
            break

    try:
        search_resp = get_with_retry(
            "https://lrclib.net/api/search",
            params={"q": f"{clean_artist} {title}".strip()},
            timeout=10,
            max_retries=2,
        )
        results = search_resp.json()
        if isinstance(results, list):
            best_lyr = ""
            best_sc = 0
            for item in results[:6]:
                if item.get("instrumental", False):
                    continue
                c_title = item.get("trackName", "")
                c_artist = item.get("artistName", "")
                c_dur = float(item.get("duration") or 0.0)
                sc = score_candidate_match(
                    clean_artist, title, local_duration, c_artist, c_title, c_dur
                )
                lyr_txt = clean_lyrics_text(
                    item.get("plainLyrics") or item.get("syncedLyrics") or "",
                    convert_to_trad=convert_to_trad,
                )
                if lyr_txt and sc > best_sc:
                    best_sc = sc
                    best_lyr = lyr_txt
            if best_lyr and best_sc >= CONF_MIN_ACCEPT:
                return best_lyr, "LRCLIB Search"
    except Exception as e:
        print(f"    [!] LRCLIB search warning ({type(e).__name__}): {e}")

    netease_lyrics = _fetch_netease_lyrics(
        clean_artist, title, local_duration, convert_to_trad=convert_to_trad
    )
    if netease_lyrics:
        return netease_lyrics, "NetEase Cloud"

    return "", ""


def _merge_fill_empty_only(current: dict, fetched: dict) -> dict:
    """
    In 'fill empty fields only' mode, preserves non-empty existing local tags.
    Keeps (track_number, track_count) and (disc_number, disc_count) as pairs so
    an existing track/disc number is never mixed with an online count from another album.
    """
    merged = dict(fetched)
    for key in ("title", "artist", "album_artist", "album", "composer", "genre", "year"):
        field_name = key if key in JUNK_TAGS_BY_FIELD else "generic"
        if current.get(key) and not is_junk_tag_value(str(current[key]), field=field_name):
            merged[key] = current[key]
    if current.get("track_number", 0) > 0:
        merged["track_number"] = int(current["track_number"])
        merged["track_count"] = int(current.get("track_count") or 0)
    if current.get("disc_number", 0) > 0:
        merged["disc_number"] = int(current["disc_number"])
        merged["disc_count"] = int(current.get("disc_count") or 0)
    return merged


def _is_noop_update(current: dict, meta: dict, artwork_bytes: bytes | None, lyrics: str) -> bool:
    """
    Returns True only if every text field to be written already matches the current
    tag (strip + NFKC compare), track/disc numbers match, there is no new artwork,
    and there are no new or different lyrics. A tagger_marker mismatch alone does
    not make this a non-noop (handled cheaply via stamp_tagger_marker).
    """
    if artwork_bytes:
        return False

    if lyrics and lyrics.strip():
        if not current.get("has_lyrics"):
            return False
        cur_lyr = unicodedata.normalize("NFKC", str(current.get("lyrics") or "").strip())
        new_lyr = unicodedata.normalize("NFKC", lyrics.strip())
        if cur_lyr != new_lyr:
            return False

    for key in ("title", "artist", "album_artist", "album", "composer", "genre", "year"):
        new_val = unicodedata.normalize("NFKC", str(meta.get(key) or "").strip())
        cur_val = unicodedata.normalize("NFKC", str(current.get(key) or "").strip())
        if new_val and new_val != cur_val:
            return False

    new_trk = int(meta.get("track_number") or 0)
    if new_trk > 0:
        if (new_trk, int(meta.get("track_count") or 0)) != (
            int(current.get("track_number") or 0),
            int(current.get("track_count") or 0),
        ):
            return False

    new_disc = int(meta.get("disc_number") or 0)
    if new_disc > 0:
        if (new_disc, int(meta.get("disc_count") or 0)) != (
            int(current.get("disc_number") or 0),
            int(current.get("disc_count") or 0),
        ):
            return False

    return True


_RESUME_CACHE_MEM: dict | None = None
_RESUME_CACHE_DIRTY_COUNT = 0


def _write_json_atomic(path: Path, data) -> None:
    """Atomically writes JSON to disk via a temporary file in the same directory + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            json.dump(data, tmp, ensure_ascii=False, indent=2)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp_path = tmp.name
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def _load_resume_cache() -> dict:
    """Loads RESUME_CACHE_PATH safely; returns {} if missing, empty, corrupt, or non-dict."""
    if not RESUME_CACHE_PATH.exists():
        return {}
    try:
        raw_text = RESUME_CACHE_PATH.read_text(encoding="utf-8").strip()
        if not raw_text:
            return {}
        data = json.loads(raw_text)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _flush_resume_cache() -> None:
    """Flushes the in-memory resume cache to disk atomically if dirty."""
    global _RESUME_CACHE_DIRTY_COUNT
    if _RESUME_CACHE_MEM is None or _RESUME_CACHE_DIRTY_COUNT <= 0:
        return
    try:
        _write_json_atomic(RESUME_CACHE_PATH, _RESUME_CACHE_MEM)
        _RESUME_CACHE_DIRTY_COUNT = 0
    except Exception as e:
        print(f"      [!] Warning flushing resume cache: {e}")


atexit.register(_flush_resume_cache)


def _append_resume_cache(
    filepath: Path,
    meta: dict,
    lyrics: str,
    artwork_url: str,
    signature: dict | None = None,
) -> None:
    """Buffers a song's fetched result in memory and flushes every RESUME_CACHE_FLUSH_INTERVAL songs."""
    global _RESUME_CACHE_MEM, _RESUME_CACHE_DIRTY_COUNT
    try:
        if _RESUME_CACHE_MEM is None:
            raw = _load_resume_cache()
            entries = raw["entries"] if isinstance(raw.get("entries"), dict) else {}
            stored_sig = raw.get("signature") if isinstance(raw.get("signature"), dict) else None
            _RESUME_CACHE_MEM = {"signature": stored_sig, "entries": entries}

        if signature is not None:
            _RESUME_CACHE_MEM["signature"] = signature

        _RESUME_CACHE_MEM["entries"][str(filepath.resolve())] = {
            "file": str(filepath),
            "meta": meta,
            "lyrics": lyrics,
            "artwork_url": artwork_url,
        }
        _RESUME_CACHE_DIRTY_COUNT += 1
        if _RESUME_CACHE_DIRTY_COUNT >= RESUME_CACHE_FLUSH_INTERVAL:
            _flush_resume_cache()
    except Exception as e:
        print(f"      [!] Warning buffering resume cache: {e}")


def _clear_resume_cache(applied_paths: list[Path] | None = None) -> None:
    """Removes applied entries from RESUME_CACHE_PATH, or deletes the cache file completely."""
    global _RESUME_CACHE_MEM, _RESUME_CACHE_DIRTY_COUNT
    _flush_resume_cache()
    try:
        if applied_paths is None:
            _RESUME_CACHE_MEM = None
            _RESUME_CACHE_DIRTY_COUNT = 0
            RESUME_CACHE_PATH.unlink(missing_ok=True)
            return

        cache_data = _RESUME_CACHE_MEM if _RESUME_CACHE_MEM is not None else _load_resume_cache()
        entries = cache_data.get("entries") if isinstance(cache_data.get("entries"), dict) else {}
        for p in applied_paths:
            entries.pop(str(p.resolve()), None)
        if entries:
            payload = {"signature": cache_data.get("signature"), "entries": entries}
            _RESUME_CACHE_MEM = payload
            _RESUME_CACHE_DIRTY_COUNT = 0
            _write_json_atomic(RESUME_CACHE_PATH, payload)
        else:
            _RESUME_CACHE_MEM = None
            _RESUME_CACHE_DIRTY_COUNT = 0
            RESUME_CACHE_PATH.unlink(missing_ok=True)
    except Exception:
        pass


def process_candidate_batch(
    candidates: list[dict],
    use_musicbrainz: bool = True,
    fill_empty_only: bool = False,
    convert_lyrics_to_trad: bool = True,
    resumed_cache: dict | None = None,
    update_plan_out: list[dict] | None = None,
    failed_entries_out: list[dict] | None = None,
    error_entries_out: list[dict] | None = None,
    noop_marker_paths_out: list[Path] | None = None,
) -> tuple[list[dict], list[dict], list[dict]]:
    """
    Fetches online metadata, artwork, and lyrics across multiple sources for a list
    of candidate songs without modifying any files on disk.
    - Uses iTunes album lookup caching for sibling tracks from the same local album.
    - Retries swapped 'Title - Artist' filename parsing when no artist tag exists
      and the initial match is missing or low confidence.
    - Optionally runs artwork and lyrics enrichment in parallel via ThreadPoolExecutor
      while keeping Apple iTunes calls sequential and paced.
    - Appends to caller-supplied output lists so partial results survive Ctrl+C.
    Returns (update_plan, failed_entries, error_entries).
    """
    update_plan: list[dict] = update_plan_out if update_plan_out is not None else []
    failed_entries: list[dict] = failed_entries_out if failed_entries_out is not None else []
    error_entries: list[dict] = error_entries_out if error_entries_out is not None else []
    album_collection_ids: dict[tuple[str, str], tuple[int, str]] = {}
    cache_signature = {
        "fill_empty_only": fill_empty_only,
        "convert_lyrics_to_trad": convert_lyrics_to_trad,
        "use_musicbrainz": use_musicbrainz,
        "TAGGER_MARKER_VERSION": TAGGER_MARKER_VERSION,
    }

    def _extract_storefront_code(source_str: str) -> str:
        m = re.search(r"\(([A-Z]{2})\)", source_str or "")
        return m.group(1).lower() if m else ITUNES_STOREFRONTS[0]

    try:
        with ThreadPoolExecutor(max_workers=ENRICHMENT_MAX_WORKERS) as executor:
            for idx, entry in enumerate(candidates, start=1):
                filepath = entry["path"]
                cache_key = str(filepath.resolve())
                current_tags = entry.get("current_tags") or read_current_tags(filepath)
                local_album = (current_tags.get("album") or "").strip()

                if resumed_cache and cache_key in resumed_cache:
                    print(f"  ({idx}/{len(candidates)}) Resuming from cache: {filepath.name}")
                    try:
                        cached = resumed_cache[cache_key]
                        meta = dict(cached.get("meta") or {})
                        lyrics = cached.get("lyrics") or ""
                        cached_art_url = cached.get("artwork_url") or ""
                        artwork_bytes = fetch_artwork_bytes(cached_art_url) if cached_art_url else None

                        if local_album and not is_junk_tag_value(local_album, field="album") and meta.get("collection_id"):
                            norm_alb = normalize_text(local_album)
                            norm_art = normalize_text(
                                split_primary_artist(current_tags.get("artist") or meta.get("artist", ""))
                            )
                            if norm_alb and norm_art:
                                album_collection_ids.setdefault(
                                    (norm_art, norm_alb),
                                    (int(meta["collection_id"]), _extract_storefront_code(meta.get("source", ""))),
                                )

                        noop_check_tags = current_tags
                        if lyrics and lyrics.strip() and current_tags.get("has_lyrics"):
                            existing_lyr, _ = _read_existing_lyrics_and_artwork(filepath)
                            noop_check_tags = {**current_tags, "lyrics": existing_lyr}

                        if _is_noop_update(noop_check_tags, meta, artwork_bytes, lyrics):
                            print(f"      [=] Already up-to-date (no changes needed): {filepath.name}")
                            if (
                                current_tags.get("tagger_marker") != TAGGER_MARKER_VERSION
                                and noop_marker_paths_out is not None
                            ):
                                noop_marker_paths_out.append(filepath)
                            continue

                        update_plan.append({
                            "path": filepath,
                            "date_added": entry["date_added"],
                            "itunes_track": None,
                            "itunes_persistent_id": entry.get("itunes_persistent_id"),
                            "current": current_tags,
                            "meta": meta,
                            "artwork_bytes": artwork_bytes,
                            "lyrics": lyrics,
                        })
                    except Exception as song_err:
                        print(f"      [!] Error loading cached entry for {filepath.name}: {song_err}")
                        error_entries.append(entry)
                    continue

                print(f"  ({idx}/{len(candidates)}) Searching multi-source for: {filepath.name}")
                try:
                    local_dur = current_tags.get("duration_sec", 0.0)

                    if entry.get("manual_override"):
                        artist, title = entry["manual_override"]
                    else:
                        artist, title = parse_filename(filepath, current_tags)

                    album_key = None
                    preferred_cid: int | None = None
                    preferred_country = ITUNES_STOREFRONTS[0]
                    if local_album and not is_junk_tag_value(local_album, field="album"):
                        norm_alb = normalize_text(local_album)
                        norm_art = normalize_text(split_primary_artist(artist))
                        if norm_alb and norm_art:
                            album_key = (norm_art, norm_alb)
                            if album_key in album_collection_ids:
                                preferred_cid, preferred_country = album_collection_ids[album_key]

                    meta: dict | None = None
                    # Reuse whole-album iTunes lookup for sibling tracks before issuing a new Search API call
                    if preferred_cid:
                        album_tracks = fetch_itunes_album_tracks(preferred_cid, country=preferred_country)
                        meta = _match_from_album_tracks(
                            album_tracks,
                            artist,
                            title,
                            local_duration=local_dur,
                            country=preferred_country,
                        )

                    if meta is None:
                        meta = fetch_itunes_metadata(
                            artist,
                            title,
                            local_dur,
                            preferred_collection_id=preferred_cid,
                        )

                    # Retry swapped 'Title - Artist' filename order when no embedded artist tag exists
                    has_artist_tag = not is_junk_tag_value(current_tags.get("artist", ""), field="artist")
                    if (
                        not entry.get("manual_override")
                        and not has_artist_tag
                        and artist
                        and title
                        and normalize_text(artist) != normalize_text(title)
                        and (meta is None or meta.get("confidence", 0) < CONF_OK)
                    ):
                        swapped_meta = fetch_itunes_metadata(
                            title,
                            artist,
                            local_dur,
                            preferred_collection_id=preferred_cid,
                        )
                        if swapped_meta and (
                            meta is None or swapped_meta.get("confidence", 0) > meta.get("confidence", 0)
                        ):
                            print(
                                f"      [i] Swapped 'Title - Artist' matched better: "
                                f"'{title} - {artist}' ({swapped_meta.get('confidence', 0)}%)"
                            )
                            meta = swapped_meta

                    if not meta:
                        print(f"      [-] No confident match found for '{artist} - {title}'. Queued for manual retry.")
                        failed_entries.append(entry)
                        continue

                    if (
                        album_key
                        and album_key not in album_collection_ids
                        and meta.get("collection_id")
                        and meta.get("confidence", 0) >= CONF_OK
                    ):
                        album_collection_ids[album_key] = (
                            int(meta["collection_id"]),
                            _extract_storefront_code(meta.get("source", "")),
                        )

                    need_art_fetch = not (fill_empty_only and current_tags.get("has_art"))
                    need_lyr_fetch = not (fill_empty_only and current_tags.get("has_lyrics"))

                    if ENABLE_PARALLEL_ENRICHMENT and need_art_fetch and need_lyr_fetch:
                        art_fut = executor.submit(
                            fetch_artwork_bytes,
                            meta.get("artwork_url", ""),
                            meta.get("artwork_url_fallback", ""),
                        )
                        lyr_fut = executor.submit(
                            fetch_lyrics,
                            meta["artist"],
                            meta["title"],
                            local_dur,
                            convert_lyrics_to_trad,
                        )
                        artwork_bytes = art_fut.result()
                        lyrics, lyrics_source = lyr_fut.result()
                    else:
                        if need_art_fetch:
                            artwork_bytes = fetch_artwork_bytes(
                                meta.get("artwork_url", ""),
                                fallback_url=meta.get("artwork_url_fallback", ""),
                            )
                        else:
                            artwork_bytes = None

                        if need_lyr_fetch:
                            lyrics, lyrics_source = fetch_lyrics(
                                meta["artist"],
                                meta["title"],
                                local_dur,
                                convert_to_trad=convert_lyrics_to_trad,
                            )
                        else:
                            lyrics, lyrics_source = "", ""
                    meta["lyrics_source"] = lyrics_source

                    # Step A: Extract Composer from lyrics credits and strip credit header lines
                    lyrics_composer, cleaned_lyrics = extract_composer_and_clean_credits(lyrics, strip_credit_lines=True)
                    lyrics = cleaned_lyrics
                    if lyrics_composer:
                        meta["composer"] = lyrics_composer

                    # Step B: Optionally query MusicBrainz if Year, Composer, or Artwork is still missing
                    need_art = (
                        artwork_bytes is None
                        and not (fill_empty_only and current_tags.get("has_art"))
                        and ENABLE_COVER_ART_ARCHIVE
                    )
                    need_composer = not meta.get("composer")
                    if use_musicbrainz and (not meta.get("year") or need_composer or need_art):
                        mb_extra = fetch_musicbrainz_credits(
                            meta["artist"],
                            meta["title"],
                            local_duration=local_dur,
                            check_cover=need_art,
                            need_composer=need_composer,
                        )
                        if not meta.get("year") and mb_extra["year"]:
                            meta["year"] = mb_extra["year"]
                        if need_composer and mb_extra["composer"]:
                            meta["composer"] = mb_extra["composer"]
                            meta["source"] += " + MusicBrainz"
                        if need_art and mb_extra["artwork_url"]:
                            artwork_bytes = fetch_artwork_bytes(mb_extra["artwork_url"])
                            if artwork_bytes:
                                meta["artwork_url"] = mb_extra["artwork_url"]
                                meta["source"] += " + CAA Art"

                    # Preserve local artist spelling when online artist differs only by script/normalization
                    if PREFER_LOCAL_ARTIST_SPELLING:
                        local_art = (current_tags.get("artist") or "").strip()
                        if (
                            local_art
                            and not is_junk_tag_value(local_art, field="artist")
                            and normalize_text(local_art) == normalize_text(meta.get("artist", ""))
                        ):
                            old_online_art = meta.get("artist", "")
                            meta["artist"] = local_art
                            if normalize_text(meta.get("album_artist", "")) == normalize_text(old_online_art):
                                meta["album_artist"] = local_art
                        local_alb_art = (current_tags.get("album_artist") or "").strip()
                        if (
                            local_alb_art
                            and not is_junk_tag_value(local_alb_art, field="album_artist")
                            and normalize_text(local_alb_art) == normalize_text(meta.get("album_artist", ""))
                        ):
                            meta["album_artist"] = local_alb_art

                    # Apply genre policy
                    meta["genre"] = apply_genre_policy(
                        current_tags.get("genre", ""),
                        meta.get("genre", ""),
                        policy=GENRE_POLICY,
                    )

                    # Optionally keep existing embedded art if its resolution is >= new artwork
                    if KEEP_HIGHER_RES_ARTWORK and artwork_bytes and current_tags.get("has_art"):
                        _, existing_art_bytes = _read_existing_lyrics_and_artwork(filepath)
                        if existing_art_bytes:
                            old_dims = get_image_dimensions(existing_art_bytes)
                            new_dims = get_image_dimensions(artwork_bytes)
                            if old_dims and new_dims and (old_dims[0] * old_dims[1]) >= (new_dims[0] * new_dims[1]):
                                artwork_bytes = None

                    if fill_empty_only:
                        meta = _merge_fill_empty_only(current_tags, meta)

                    cached_art_url = (
                        "" if (artwork_bytes is None and current_tags.get("has_art")) else (meta.get("artwork_url") or "")
                    )
                    _append_resume_cache(filepath, meta, lyrics, cached_art_url, signature=cache_signature)

                    noop_check_tags = current_tags
                    if lyrics and lyrics.strip() and current_tags.get("has_lyrics"):
                        existing_lyr, _ = _read_existing_lyrics_and_artwork(filepath)
                        noop_check_tags = {**current_tags, "lyrics": existing_lyr}

                    if _is_noop_update(noop_check_tags, meta, artwork_bytes, lyrics):
                        print(f"      [=] Already up-to-date (no changes needed): {filepath.name}")
                        if (
                            current_tags.get("tagger_marker") != TAGGER_MARKER_VERSION
                            and noop_marker_paths_out is not None
                        ):
                            noop_marker_paths_out.append(filepath)
                        continue

                    update_plan.append({
                        "path": filepath,
                        "date_added": entry["date_added"],
                        "itunes_track": None,
                        "itunes_persistent_id": entry.get("itunes_persistent_id"),
                        "current": current_tags,
                        "meta": meta,
                        "artwork_bytes": artwork_bytes,
                        "lyrics": lyrics,
                    })
                except Exception as song_err:
                    print(f"      [!] Error processing {filepath.name}: {song_err}")
                    error_entries.append(entry)
    finally:
        _flush_resume_cache()
        _flush_itunes_disk_cache()

    return update_plan, failed_entries, error_entries


# ==============================================================================
# BACKUP & SAFE TAG WRITER (MP3 ID3 & M4A MP4)
# ==============================================================================
def _read_all_existing_artworks(filepath: Path) -> list[dict]:
    """Reads all embedded artwork frames from an .mp3 or .m4a file for lossless backup."""
    ext = filepath.suffix.lower()
    artworks: list[dict] = []
    try:
        if ext == ".mp3":
            audio = ID3(filepath)
            for frame in audio.getall("APIC"):
                if getattr(frame, "data", None):
                    artworks.append({
                        "data": frame.data,
                        "mime": getattr(frame, "mime", "image/jpeg") or "image/jpeg",
                        "type": int(getattr(frame, "type", 3)),
                        "desc": str(getattr(frame, "desc", "") or ""),
                    })
        elif ext == ".m4a":
            audio = MP4(filepath)
            tags = audio.tags or {}
            for idx, cov in enumerate(tags.get("covr", [])):
                raw = bytes(cov)
                img_info = detect_image_format(raw)
                mime = img_info[0] if img_info else "image/jpeg"
                artworks.append({
                    "data": raw,
                    "mime": mime,
                    "type": 3 if idx == 0 else 0,
                    "desc": "Cover",
                })
    except Exception:
        pass
    return artworks


def _read_existing_lyrics_and_artwork(filepath: Path) -> tuple[str, bytes | None]:
    """Reads existing embedded lyrics text and primary/front-cover artwork bytes from an .mp3 or .m4a file."""
    ext = filepath.suffix.lower()
    lyrics_text = ""
    art_bytes: bytes | None = None
    try:
        if ext == ".mp3":
            audio = ID3(filepath)
            for frame in audio.getall("USLT"):
                if getattr(frame, "text", "").strip():
                    lyrics_text = frame.text
                    break
            apic_frames = audio.getall("APIC")
            front = [f for f in apic_frames if getattr(f, "type", 3) == 3 and getattr(f, "data", None)]
            chosen = front[0] if front else (apic_frames[0] if apic_frames else None)
            if chosen and getattr(chosen, "data", None):
                art_bytes = chosen.data
        elif ext == ".m4a":
            audio = MP4(filepath)
            tags = audio.tags or {}
            for lyr in tags.get("\xa9lyr", []):
                if str(lyr).strip():
                    lyrics_text = str(lyr)
                    break
            covr_list = tags.get("covr", [])
            if covr_list:
                art_bytes = bytes(covr_list[0])
    except Exception:
        pass
    return lyrics_text, art_bytes


def save_metadata_backup(update_plan: list[dict]) -> Path | None:
    """
    Saves a restorable JSON snapshot of original text tags, lyrics, all embedded
    artwork frames, and iTunes persistent IDs alongside the script directory,
    falling back to the user's home directory if read-only.
    """
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate_dirs = [
        Path(__file__).resolve().parent / "tag_backups",
        Path.home() / ".itunes_auto_tagger_backups",
    ]
    for backup_dir in candidate_dirs:
        try:
            backup_dir.mkdir(parents=True, exist_ok=True)
            art_subfolder_name = f"backup_tags_{ts}_artwork"
            art_dir = backup_dir / art_subfolder_name
            payload = []

            for item in update_plan:
                filepath = item["path"]
                orig_lyrics, _ = _read_existing_lyrics_and_artwork(filepath)
                all_artworks = _read_all_existing_artworks(filepath)
                art_rel_path = ""
                art_records: list[dict] = []

                if all_artworks:
                    art_dir.mkdir(parents=True, exist_ok=True)
                    path_hash = hashlib.sha256(str(filepath).encode("utf-8")).hexdigest()
                    for art_idx, art in enumerate(all_artworks):
                        raw_bytes = art["data"]
                        img_info = detect_image_format(raw_bytes)
                        art_ext = ".png" if (img_info and img_info[0] == "image/png") else ".jpg"
                        suffix = "" if art_idx == 0 else f"_{art_idx}"
                        art_file = art_dir / f"{path_hash}{suffix}{art_ext}"
                        art_file.write_bytes(raw_bytes)
                        rel = f"{art_subfolder_name}/{art_file.name}"
                        if art_idx == 0:
                            art_rel_path = rel
                        art_records.append({
                            "file": rel,
                            "mime": art["mime"],
                            "type": art["type"],
                            "desc": art["desc"],
                        })

                pid = item.get("itunes_persistent_id")
                payload.append({
                    "file": str(filepath),
                    "itunes_persistent_id": list(pid) if pid else None,
                    "original_tags": item["current"],
                    "original_lyrics": orig_lyrics,
                    "original_artwork_file": art_rel_path,
                    "original_artworks": art_records,
                })

            backup_path = backup_dir / f"backup_tags_{ts}.json"
            _write_json_atomic(backup_path, payload)
            return backup_path
        except Exception:
            continue
    print("[!] Could not write tag backup JSON to disk.")
    return None


def _record_com_backup_in_file(backup_file: Path | None, filepath: Path, com_snapshot: dict) -> None:
    """Appends original iTunes COM metadata for a metadata-matched track into the backup JSON."""
    if not backup_file or not backup_file.exists():
        return
    try:
        records = json.loads(backup_file.read_text(encoding="utf-8"))
        if not isinstance(records, list):
            return
        target_norm = os.path.normcase(str(filepath))
        for rec in records:
            if os.path.normcase(str(rec.get("file", ""))) == target_norm:
                rec["com_backup"] = com_snapshot
                _write_json_atomic(backup_file, records)
                return
    except Exception as e:
        print(f"    [!] Warning recording COM backup snapshot: {e}")


def restore_from_backup(json_path: str | Path) -> None:
    """
    Restores original text tags, lyrics, and artwork (all backed-up APIC frames,
    backward-compatible with older single-artwork backups) back into .mp3/.m4a files.
    Handles moved iTunes files via stored persistent IDs and reverts COM metadata
    changes recorded for metadata-matched tracks.
    """
    backup_file = Path(json_path).resolve()
    if not backup_file.exists() or not backup_file.is_file():
        print(f"[Error] Backup file not found: {backup_file}")
        return

    try:
        records = json.loads(backup_file.read_text(encoding="utf-8"))
        if not isinstance(records, list):
            print("[Error] Invalid backup JSON format (expected a list of records).")
            return
    except Exception as e:
        print(f"[Error] Could not read backup JSON: {e}")
        return

    restored_count = 0
    failed_count = 0
    restored_files: list[tuple[Path, dict, dict, list[int] | None]] = []
    com_backups_to_restore: list[dict] = []
    backup_dir = backup_file.parent

    # Lazy iTunes COM connection if needed to resolve moved files by persistent ID
    itunes_lookup = None
    lib_playlist_lookup = None

    print(f"Restoring {len(records)} file(s) from backup: {backup_file}")
    for rec in records:
        if isinstance(rec.get("com_backup"), dict):
            com_backups_to_restore.append(rec["com_backup"])

        filepath = Path(rec.get("file", ""))
        rec_pid = rec.get("itunes_persistent_id")
        if not filepath.exists() and rec_pid and sys.platform == "win32" and HAS_WIN32:
            try:
                if itunes_lookup is None:
                    itunes_lookup = win32com.client.Dispatch("iTunes.Application")
                    lib_playlist_lookup = itunes_lookup.LibraryPlaylist
                resolved_track = _resolve_itunes_track_by_pid(lib_playlist_lookup, rec_pid)
                if resolved_track is not None:
                    moved_loc = getattr(resolved_track, "Location", "") or ""
                    if moved_loc and Path(moved_loc).exists():
                        print(f"  [i] Resolved moved file via iTunes persistent ID: {moved_loc}")
                        filepath = Path(moved_loc)
            except Exception:
                pass

        if not filepath.exists():
            print(f"  [!] Missing file, skipping: {filepath}")
            failed_count += 1
            continue

        pre_restore_tags = read_current_tags(filepath)
        orig = rec.get("original_tags") or {}
        orig_lyrics = rec.get("original_lyrics") or ""

        # Support both new multi-artwork backups and legacy single original_artwork_file
        art_entries_to_restore: list[dict] = []
        if isinstance(rec.get("original_artworks"), list) and rec["original_artworks"]:
            for art_rec in rec["original_artworks"]:
                rel = art_rec.get("file") or ""
                art_path = backup_dir / rel
                if rel and art_path.exists():
                    art_entries_to_restore.append({
                        "data": art_path.read_bytes(),
                        "mime": art_rec.get("mime") or "image/jpeg",
                        "type": int(art_rec.get("type", 3)),
                        "desc": str(art_rec.get("desc", "Cover") or ""),
                    })
                elif rel:
                    print(f"  [!] Warning: Backup artwork file missing for {filepath.name}: {art_path}")
        else:
            orig_art_rel = rec.get("original_artwork_file") or ""
            if orig_art_rel:
                art_path = backup_dir / orig_art_rel
                if art_path.exists():
                    raw_b = art_path.read_bytes()
                    img_info = detect_image_format(raw_b)
                    art_entries_to_restore.append({
                        "data": raw_b,
                        "mime": img_info[0] if img_info else "image/jpeg",
                        "type": 3,
                        "desc": "Cover",
                    })
                else:
                    print(f"  [!] Warning: Backup artwork file missing for {filepath.name}: {art_path}")

        ext = filepath.suffix.lower()
        restored_ok = False
        for attempt in range(len(FILE_LOCK_RETRY_DELAYS) + 1):
            try:
                if ext == ".mp3":
                    try:
                        audio = ID3(filepath)
                    except ID3NoHeaderError:
                        audio = ID3()

                    for frame_id, key, cls in (
                        ("TIT2", "title", TIT2),
                        ("TPE1", "artist", TPE1),
                        ("TPE2", "album_artist", TPE2),
                        ("TALB", "album", TALB),
                        ("TCOM", "composer", TCOM),
                        ("TCON", "genre", TCON),
                        ("TDRC", "year", TDRC),
                    ):
                        audio.delall(frame_id)
                        val = str(orig.get(key) or "").strip()
                        if val:
                            audio.add(cls(encoding=3, text=val))

                    audio.delall("TRCK")
                    if orig.get("track_number", 0) > 0:
                        tc = orig.get("track_count", 0)
                        trck_val = f"{orig['track_number']}/{tc}" if tc > 0 else str(orig["track_number"])
                        audio.add(TRCK(encoding=3, text=trck_val))

                    audio.delall("TPOS")
                    if orig.get("disc_number", 0) > 0:
                        dc = orig.get("disc_count", 0)
                        tpos_val = f"{orig['disc_number']}/{dc}" if dc > 0 else str(orig["disc_number"])
                        audio.add(TPOS(encoding=3, text=tpos_val))

                    audio.delall("TXXX:TAGGER_VERSION")
                    if orig.get("tagger_marker"):
                        audio.add(TXXX(encoding=3, desc="TAGGER_VERSION", text=str(orig["tagger_marker"])))

                    audio.delall("USLT")
                    if orig_lyrics and orig_lyrics.strip():
                        audio.add(
                            USLT(
                                encoding=3,
                                lang=_detect_lyrics_lang(orig_lyrics),
                                desc="",
                                text=orig_lyrics,
                            )
                        )

                    if art_entries_to_restore:
                        audio.delall("APIC")
                        for art_e in art_entries_to_restore:
                            audio.add(
                                APIC(
                                    encoding=3,
                                    mime=art_e["mime"],
                                    type=art_e["type"],
                                    desc=art_e["desc"],
                                    data=art_e["data"],
                                )
                            )
                    elif not orig.get("has_art"):
                        audio.delall("APIC")

                    audio.save(filepath, v2_version=3)
                    restored_ok = True
                    break

                elif ext == ".m4a":
                    audio = MP4(filepath)
                    for atom, key in (
                        ("\xa9nam", "title"),
                        ("\xa9ART", "artist"),
                        ("aART", "album_artist"),
                        ("\xa9alb", "album"),
                        ("\xa9wrt", "composer"),
                        ("\xa9gen", "genre"),
                        ("\xa9day", "year"),
                    ):
                        val = str(orig.get(key) or "").strip()
                        if val:
                            audio[atom] = [val]
                        else:
                            audio.pop(atom, None)

                    if orig.get("track_number", 0) > 0:
                        audio["trkn"] = [(int(orig["track_number"]), int(orig.get("track_count") or 0))]
                    else:
                        audio.pop("trkn", None)

                    if orig.get("disc_number", 0) > 0:
                        audio["disk"] = [(int(orig["disc_number"]), int(orig.get("disc_count") or 0))]
                    else:
                        audio.pop("disk", None)

                    marker_key = "----:com.apple.iTunes:TAGGER_VERSION"
                    if orig.get("tagger_marker"):
                        audio[marker_key] = [str(orig["tagger_marker"]).encode("utf-8")]
                    else:
                        audio.pop(marker_key, None)

                    if orig_lyrics and orig_lyrics.strip():
                        audio["\xa9lyr"] = [orig_lyrics]
                    else:
                        audio.pop("\xa9lyr", None)

                    if art_entries_to_restore:
                        covers = []
                        for art_e in art_entries_to_restore:
                            img_info = detect_image_format(art_e["data"])
                            mp4_fmt = img_info[1] if img_info else MP4Cover.FORMAT_JPEG
                            covers.append(MP4Cover(art_e["data"], imageformat=mp4_fmt))
                        audio["covr"] = covers
                    elif not orig.get("has_art"):
                        audio.pop("covr", None)

                    audio.save()
                    restored_ok = True
                    break
                else:
                    print(f"  [!] Unsupported file extension for restore: {filepath.name}")
                    break
            except PermissionError:
                if attempt < len(FILE_LOCK_RETRY_DELAYS):
                    time.sleep(FILE_LOCK_RETRY_DELAYS[attempt])
                    continue
                print(f"  [!] Failed restoring {filepath.name}: File is locked (PermissionError).")
                break
            except Exception as e:
                print(f"  [!] Failed restoring {filepath.name}: {e}")
                break

        if restored_ok:
            print(f"  [OK] Restored: {filepath.name}")
            restored_files.append((filepath, pre_restore_tags, orig, rec_pid))
            restored_count += 1
        else:
            failed_count += 1

    itunes_lookup = None
    lib_playlist_lookup = None
    print(f"\n[DONE] Restored {restored_count} file(s) ({failed_count} failed/skipped).")

    if (restored_files or com_backups_to_restore) and sys.platform == "win32" and HAS_WIN32:
        refresh_ans = input("\nRefresh restored songs in iTunes now? (y/n): ").strip().lower()
        if refresh_ans in {"y", "yes"}:
            itunes = None
            refreshed_count = 0
            com_reverted_count = 0
            try:
                itunes = win32com.client.Dispatch("iTunes.Application")
                library_playlist = itunes.LibraryPlaylist
                for filepath, pre_tags, orig_tags, rec_pid in restored_files:
                    try:
                        track = _resolve_itunes_track_by_pid(library_playlist, rec_pid)
                        if track is None:
                            orig_meta = {
                                "title": orig_tags.get("title", ""),
                                "artist": orig_tags.get("artist", ""),
                            }
                            track, match_reason = _find_existing_itunes_track(
                                library_playlist, filepath, pre_tags, orig_meta
                            )
                            if match_reason != "exact_path":
                                track = None
                                found = library_playlist.Search(filepath.stem, 0)
                                if found is not None:
                                    for i in range(1, found.Count + 1):
                                        t = found.Item(i)
                                        loc = getattr(t, "Location", "") or ""
                                        if loc and os.path.exists(loc):
                                            try:
                                                if os.path.samefile(loc, str(filepath)):
                                                    track = t
                                                    break
                                            except Exception:
                                                pass
                        if track is not None:
                            track.UpdateInfoFromFile()
                            refreshed_count += 1
                    except Exception as track_err:
                        print(f"  [!] Failed refreshing {filepath.name} in iTunes: {track_err}")

                for com_rec in com_backups_to_restore:
                    try:
                        t = _resolve_itunes_track_by_pid(library_playlist, com_rec.get("persistent_id"))
                        if t is not None:
                            t.Name = com_rec.get("Name", "")
                            t.Artist = com_rec.get("Artist", "")
                            t.AlbumArtist = com_rec.get("AlbumArtist", "")
                            t.Album = com_rec.get("Album", "")
                            t.Composer = com_rec.get("Composer", "")
                            t.Genre = com_rec.get("Genre", "")
                            t.Year = int(com_rec.get("Year") or 0)
                            t.TrackNumber = int(com_rec.get("TrackNumber") or 0)
                            t.TrackCount = int(com_rec.get("TrackCount") or 0)
                            t.DiscNumber = int(com_rec.get("DiscNumber") or 0)
                            t.DiscCount = int(com_rec.get("DiscCount") or 0)
                            if "Lyrics" in com_rec:
                                try:
                                    t.Lyrics = com_rec.get("Lyrics", "")
                                except Exception:
                                    pass
                            com_reverted_count += 1
                    except Exception as com_err:
                        print(f"  [!] Failed reverting COM metadata snapshot: {com_err}")

                print(f"[DONE] Refreshed {refreshed_count} of {len(restored_files)} restored song(s) in iTunes.")
                if com_reverted_count > 0:
                    print(f"[DONE] Reverted {com_reverted_count} COM metadata-matched track(s) in iTunes.")
            except Exception as e:
                print(f"[!] Could not communicate with iTunes COM interface: {e}")
            finally:
                itunes = None


def _detect_lyrics_lang(text: str) -> str:
    """Detects ISO 639-2 language code ('jpn', 'kor', 'zho', or 'eng') from lyrics script."""
    if re.search(r"[\u3040-\u30ff]", text):
        return "jpn"
    if re.search(r"[\uac00-\ud7af]", text):
        return "kor"
    if re.search(r"[\u4e00-\u9fff]", text):
        return "zho"
    return "eng"


def write_tags_to_file(
    filepath: Path,
    metadata: dict,
    artwork_bytes: bytes | None,
    lyrics: str,
    error_out: list[str] | None = None,
) -> bool:
    """
    Safely embeds metadata, cover artwork, and lyrics into an .mp3 or .m4a file:
    - Retries with short backoff if the file is temporarily locked (PermissionError).
    - Only replaces front-cover APIC (type == 3) on MP3 so secondary artwork frames stay intact.
    - Never deletes existing artwork or lyrics unless valid replacement data is present.
    - Sets accurate JPEG vs PNG MIME types from magic bytes.
    - Writes a TAGGER_VERSION marker so reruns can skip completed files.
    """
    ext = filepath.suffix.lower()
    img_info = detect_image_format(artwork_bytes) if artwork_bytes else None

    for attempt in range(len(FILE_LOCK_RETRY_DELAYS) + 1):
        try:
            if ext == ".mp3":
                try:
                    audio = ID3(filepath)
                except ID3NoHeaderError:
                    audio = ID3()

                audio.add(TIT2(encoding=3, text=metadata["title"]))
                audio.add(TPE1(encoding=3, text=metadata["artist"]))
                if metadata.get("album_artist"):
                    audio.add(TPE2(encoding=3, text=metadata["album_artist"]))
                if metadata.get("album"):
                    audio.add(TALB(encoding=3, text=metadata["album"]))
                if metadata.get("composer"):
                    audio.add(TCOM(encoding=3, text=metadata["composer"]))
                if metadata.get("genre"):
                    audio.add(TCON(encoding=3, text=metadata["genre"]))
                if metadata.get("year"):
                    audio.add(TDRC(encoding=3, text=str(metadata["year"])))

                if metadata.get("track_number", 0) > 0:
                    tc = metadata.get("track_count", 0)
                    trck_val = f"{metadata['track_number']}/{tc}" if tc > 0 else str(metadata["track_number"])
                    audio.add(TRCK(encoding=3, text=trck_val))

                if metadata.get("disc_number", 0) > 0:
                    dc = metadata.get("disc_count", 0)
                    tpos_val = f"{metadata['disc_number']}/{dc}" if dc > 0 else str(metadata["disc_number"])
                    audio.add(TPOS(encoding=3, text=tpos_val))

                if artwork_bytes and img_info:
                    mime_type, _ = img_info
                    # Preserve non-front-cover APIC frames (e.g., back cover / booklet)
                    non_front_apics = [f for f in audio.getall("APIC") if getattr(f, "type", 3) != 3]
                    audio.delall("APIC")
                    audio.add(
                        APIC(
                            encoding=3,
                            mime=mime_type,
                            type=3,
                            desc="Cover",
                            data=artwork_bytes,
                        )
                    )
                    for other_apic in non_front_apics:
                        audio.add(other_apic)

                if lyrics and lyrics.strip():
                    audio.delall("USLT")
                    audio.add(
                        USLT(
                            encoding=3,
                            lang=_detect_lyrics_lang(lyrics),
                            desc="",
                            text=lyrics,
                        )
                    )

                audio.delall("TXXX:TAGGER_VERSION")
                audio.add(TXXX(encoding=3, desc="TAGGER_VERSION", text=TAGGER_MARKER_VERSION))

                audio.save(filepath, v2_version=3)
                return True

            elif ext == ".m4a":
                audio = MP4(filepath)
                audio["\xa9nam"] = [metadata["title"]]
                audio["\xa9ART"] = [metadata["artist"]]
                if metadata.get("album_artist"):
                    audio["aART"] = [metadata["album_artist"]]
                if metadata.get("album"):
                    audio["\xa9alb"] = [metadata["album"]]
                if metadata.get("composer"):
                    audio["\xa9wrt"] = [metadata["composer"]]
                if metadata.get("genre"):
                    audio["\xa9gen"] = [metadata["genre"]]
                if metadata.get("year"):
                    audio["\xa9day"] = [str(metadata["year"])]

                if metadata.get("track_number", 0) > 0:
                    audio["trkn"] = [(int(metadata["track_number"]), int(metadata.get("track_count") or 0))]
                if metadata.get("disc_number", 0) > 0:
                    audio["disk"] = [(int(metadata["disc_number"]), int(metadata.get("disc_count") or 0))]

                if artwork_bytes and img_info:
                    _, mp4_fmt = img_info
                    audio["covr"] = [MP4Cover(artwork_bytes, imageformat=mp4_fmt)]

                if lyrics and lyrics.strip():
                    audio["\xa9lyr"] = [lyrics]

                audio["----:com.apple.iTunes:TAGGER_VERSION"] = [TAGGER_MARKER_VERSION.encode("utf-8")]

                audio.save()
                return True
            else:
                msg = f"Unsupported extension: {ext}"
                if error_out is not None:
                    error_out.append(msg)
                return False

        except PermissionError as perm_err:
            if attempt < len(FILE_LOCK_RETRY_DELAYS):
                wait = FILE_LOCK_RETRY_DELAYS[attempt]
                print(f"    [!] File locked ({filepath.name}); retrying in {wait}s...")
                time.sleep(wait)
                continue
            msg = f"File locked (PermissionError): {perm_err}"
            print(f"    [!] Error saving tags to {filepath.name}: {msg}")
            if error_out is not None:
                error_out.append(msg)
            return False
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            print(f"    [!] Error saving tags to {filepath.name}: {msg}")
            if error_out is not None:
                error_out.append(msg)
            return False

    return False


def verify_written_tags(
    filepath: Path,
    metadata: dict,
    artwork_bytes: bytes | None,
    lyrics: str,
) -> list[str]:
    """
    Post-write verification pass: re-reads tags from disk and returns a list of
    mismatch descriptions (empty list means all intended fields verified).
    """
    mismatches: list[str] = []
    actual = read_current_tags(filepath)

    for key in ("title", "artist", "album_artist", "album", "composer", "genre", "year"):
        expected = unicodedata.normalize("NFKC", str(metadata.get(key) or "").strip())
        if not expected:
            continue
        got = unicodedata.normalize("NFKC", str(actual.get(key) or "").strip())
        if got != expected:
            mismatches.append(f"{key}: expected '{expected}', got '{got}'")

    if int(metadata.get("track_number") or 0) > 0:
        exp_t = (int(metadata["track_number"]), int(metadata.get("track_count") or 0))
        got_t = (int(actual.get("track_number") or 0), int(actual.get("track_count") or 0))
        if got_t != exp_t:
            mismatches.append(f"track: expected {exp_t}, got {got_t}")

    if int(metadata.get("disc_number") or 0) > 0:
        exp_d = (int(metadata["disc_number"]), int(metadata.get("disc_count") or 0))
        got_d = (int(actual.get("disc_number") or 0), int(actual.get("disc_count") or 0))
        if got_d != exp_d:
            mismatches.append(f"disc: expected {exp_d}, got {got_d}")

    if artwork_bytes and not actual.get("has_art"):
        mismatches.append("artwork: expected embedded cover, but none found")

    if lyrics and lyrics.strip() and not actual.get("has_lyrics"):
        mismatches.append("lyrics: expected embedded lyrics, but none found")

    if actual.get("tagger_marker") != TAGGER_MARKER_VERSION:
        mismatches.append(
            f"tagger_marker: expected '{TAGGER_MARKER_VERSION}', got '{actual.get('tagger_marker')}'"
        )

    return mismatches


def stamp_tagger_marker(filepath: Path) -> bool:
    """
    Cheaply stamps ONLY the TAGGER_VERSION marker into an .mp3 or .m4a file without
    rewriting any other tags, artwork, or lyrics. Retries on PermissionError.
    """
    ext = filepath.suffix.lower()
    for attempt in range(len(FILE_LOCK_RETRY_DELAYS) + 1):
        try:
            if ext == ".mp3":
                try:
                    audio = ID3(filepath)
                except ID3NoHeaderError:
                    audio = ID3()
                audio.delall("TXXX:TAGGER_VERSION")
                audio.add(TXXX(encoding=3, desc="TAGGER_VERSION", text=TAGGER_MARKER_VERSION))
                audio.save(filepath, v2_version=3)
                return True
            elif ext == ".m4a":
                audio = MP4(filepath)
                audio["----:com.apple.iTunes:TAGGER_VERSION"] = [TAGGER_MARKER_VERSION.encode("utf-8")]
                audio.save()
                return True
            return False
        except PermissionError:
            if attempt < len(FILE_LOCK_RETRY_DELAYS):
                time.sleep(FILE_LOCK_RETRY_DELAYS[attempt])
                continue
            print(f"    [!] Error stamping marker on {filepath.name}: File is locked (PermissionError).")
            return False
        except Exception as e:
            print(f"    [!] Error stamping marker on {filepath.name}: {e}")
            return False
    return False


# ==============================================================================
# WINDOWS ITUNES AUTOMATION (COM INTERFACE WITH SMART DEDUPLICATION)
# ==============================================================================
def _find_existing_itunes_track(library_playlist, path: Path, current_tags: dict, meta: dict):
    """
    Finds an existing iTunes track by:
      1. Exact file path via os.path.samefile
      2. Tight metadata match: exact normalized title, artist match, duration <= 2.0s,
         and matching edition keywords.
    """
    local_dur = current_tags.get("duration_sec", 0.0)
    orig_artist, orig_title = parse_filename(path, current_tags)
    search_queries = []
    if orig_title:
        search_queries.append((f"{orig_title} {orig_artist}".strip(), orig_title, orig_artist))
    new_q = f"{meta['title']} {meta['artist']}".strip()
    if new_q and new_q not in [sq[0] for sq in search_queries]:
        search_queries.append((new_q, meta["title"], meta["artist"]))

    for query_str, ref_title, ref_artist in search_queries:
        try:
            found = library_playlist.Search(query_str, 0)  # 0 = ITPlaylistSearchFieldAll
            if found is None:
                continue
            q_title = normalize_text(ref_title)
            q_artist = normalize_text(ref_artist)
            ref_editions = _has_edition_keyword(ref_title)
            for i in range(1, found.Count + 1):
                t = found.Item(i)
                loc = getattr(t, "Location", "") or ""
                if loc and os.path.exists(loc):
                    try:
                        if os.path.samefile(loc, str(path)):
                            return t, "exact_path"
                    except Exception:
                        pass
                t_raw_name = getattr(t, "Name", "") or ""
                t_title = normalize_text(t_raw_name)
                t_artist = normalize_text(getattr(t, "Artist", "") or "")
                t_dur = float(getattr(t, "Duration", 0) or 0)
                if t_title != q_title:
                    continue
                if _has_edition_keyword(t_raw_name) != ref_editions:
                    continue
                if q_artist and not (q_artist == t_artist or (min(len(q_artist), len(t_artist)) >= 3 and (q_artist in t_artist or t_artist in q_artist))):
                    continue
                if local_dur > 0 and t_dur > 0 and abs(local_dur - t_dur) > 2.0:
                    continue
                return t, "metadata_match"
        except Exception:
            continue
    return None, ""


def sync_with_windows_itunes(
    plan_items: list[dict],
    is_itunes_source: bool,
    backup_file: Path | None = None,
) -> None:
    """
    Syncs modified tracks with Windows iTunes:
    - Re-resolves iTunes tracks from stored persistent IDs so stale COM references never crash.
    - For metadata-matched tracks at a different path, asks per item whether to
      [u] update existing, [i] import as new, or [s] skip, and records original COM
      values in backup_file so --restore can revert them.
    - Polls AddFile() with a 15-second timeout so iTunes dialogs never hang indefinitely.
    """
    if not plan_items:
        return

    if not HAS_WIN32:
        print("\n[!] 'pywin32' is not installed. Skipping automatic iTunes sync.")
        return

    print("\n============================================================")
    print("Syncing changes with Windows iTunes...")
    print("(Note: iCloud Matched/Uploaded tracks may take a minute to propagate to iCloud.)")
    itunes = None
    try:
        itunes = win32com.client.Dispatch("iTunes.Application")
        library_playlist = itunes.LibraryPlaylist

        synced_count = 0
        still_importing_count = 0
        skipped_count = 0
        failed_count = 0
        for item in plan_items:
            path = item["path"]
            meta = item["meta"]
            track = _resolve_itunes_track_by_pid(library_playlist, item.get("itunes_persistent_id"))
            match_reason = "library_source" if track is not None else ""
            if track is None:
                track, match_reason = _find_existing_itunes_track(
                    library_playlist, path, item["current"], meta
                )

            try:
                if track is not None and match_reason == "metadata_match":
                    existing_loc = getattr(track, "Location", "(unknown)")
                    existing_name = getattr(track, "Name", "")
                    existing_artist = getattr(track, "Artist", "")
                    print(
                        f"\n  [?] Metadata match for {path.name}:\n"
                        f"      Existing iTunes track: '{existing_artist} - {existing_name}'\n"
                        f"      Existing location    : {existing_loc}"
                    )
                    while True:
                        action = input(
                            "      Action: [u] update existing track / [i] import as new / [s] skip: "
                        ).strip().lower()
                        if action in {"u", "i", "s"}:
                            break
                        print("      Please enter 'u', 'i', or 's'.")
                    if action == "s":
                        skipped_count += 1
                        continue
                    elif action == "i":
                        track = None
                        match_reason = ""

                if track is not None:
                    if match_reason == "metadata_match":
                        # Save original COM values into backup JSON before overwriting
                        com_pid = _get_itunes_persistent_id(itunes, track)
                        com_snapshot = {
                            "persistent_id": list(com_pid) if com_pid else None,
                            "location": getattr(track, "Location", "") or "",
                            "Name": getattr(track, "Name", "") or "",
                            "Artist": getattr(track, "Artist", "") or "",
                            "AlbumArtist": getattr(track, "AlbumArtist", "") or "",
                            "Album": getattr(track, "Album", "") or "",
                            "Composer": getattr(track, "Composer", "") or "",
                            "Genre": getattr(track, "Genre", "") or "",
                            "Year": int(getattr(track, "Year", 0) or 0),
                            "TrackNumber": int(getattr(track, "TrackNumber", 0) or 0),
                            "TrackCount": int(getattr(track, "TrackCount", 0) or 0),
                            "DiscNumber": int(getattr(track, "DiscNumber", 0) or 0),
                            "DiscCount": int(getattr(track, "DiscCount", 0) or 0),
                        }
                        try:
                            com_snapshot["Lyrics"] = getattr(track, "Lyrics", "") or ""
                        except Exception:
                            pass
                        _record_com_backup_in_file(backup_file, path, com_snapshot)

                        track.Name = meta["title"]
                        track.Artist = meta["artist"]
                        if meta.get("album_artist"):
                            track.AlbumArtist = meta["album_artist"]
                        if meta.get("album"):
                            track.Album = meta["album"]
                        if meta.get("composer"):
                            track.Composer = meta["composer"]
                        if meta.get("genre"):
                            track.Genre = meta["genre"]
                        if meta.get("year") and str(meta["year"]).isdigit():
                            track.Year = int(meta["year"])
                        if meta.get("track_number", 0) > 0:
                            track.TrackNumber = int(meta["track_number"])
                        if meta.get("track_count", 0) > 0:
                            track.TrackCount = int(meta["track_count"])
                        if meta.get("disc_number", 0) > 0:
                            track.DiscNumber = int(meta["disc_number"])
                        if meta.get("disc_count", 0) > 0:
                            track.DiscCount = int(meta["disc_count"])
                    else:
                        print(f"  -> Updating existing iTunes track: {path.name}")
                        track.UpdateInfoFromFile()

                    if item["lyrics"] and item["lyrics"].strip():
                        try:
                            track.Lyrics = item["lyrics"]
                        except Exception as lyr_err:
                            print(f"    [!] Warning: COM Lyrics update failed for {path.name}: {lyr_err}")

                    if item["artwork_bytes"] and getattr(track.Artwork, "Count", 0) == 0:
                        img_info = detect_image_format(item["artwork_bytes"])
                        if img_info:
                            suffix = ".png" if img_info[0] == "image/png" else ".jpg"
                            tmp_path = None
                            try:
                                with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                                    tmp.write(item["artwork_bytes"])
                                    tmp_path = tmp.name
                                track.AddArtworkFromFile(tmp_path)
                            except Exception as art_err:
                                print(f"    [!] Warning: COM Artwork update failed for {path.name}: {art_err}")
                            finally:
                                if tmp_path and os.path.exists(tmp_path):
                                    os.remove(tmp_path)
                    synced_count += 1
                else:
                    abs_file_str = str(path.resolve())
                    print(f"  -> Importing new file into iTunes: {abs_file_str}")
                    op_status = library_playlist.AddFile(abs_file_str)
                    timed_out = False
                    if op_status is not None:
                        deadline = time.monotonic() + 15.0
                        while op_status.InProgress and time.monotonic() < deadline:
                            time.sleep(0.3)
                        if op_status.InProgress:
                            timed_out = True
                    if timed_out:
                        still_importing_count += 1
                        print(f"    [!] Timed out waiting for AddFile(); {path.name} may still be importing in background.")
                    else:
                        synced_count += 1
            except Exception as track_err:
                failed_count += 1
                print(f"    [!] Failed syncing {path.name} in iTunes: {track_err}")

        print(
            f"\n[DONE] Synced {synced_count} song(s) in iTunes "
            f"({still_importing_count} still importing, {skipped_count} skipped, {failed_count} failed)."
        )
        print("Tip: In iTunes, go to File > Library > Update Cloud Library if iCloud doesn't start immediately.")
    except Exception as e:
        print(f"\n[!] Could not communicate with iTunes COM interface: {e}")
    finally:
        itunes = None


# ==============================================================================
# INTERACTIVE PREVIEW & MAIN WORKFLOW
# ==============================================================================
def prompt_date_cutoff() -> datetime:
    """Prompts user to select a valid Date Added cutoff with strict input validation."""
    print("\n--- STEP 2: SCOPE BY DATE ADDED ---")
    print("  [1] Last 7 days")
    print("  [2] Last 30 days (Monthly batch)")
    print("  [3] Custom date (YYYY-MM-DD)")
    print("  [4] Today only")
    while True:
        choice = input("Choose date filter (1-4): ").strip()
        if choice in {"1", "2", "3", "4"}:
            break
        print("Invalid choice. Please enter 1, 2, 3, or 4.")

    now = datetime.now()
    if choice == "1":
        return now - timedelta(days=7)
    elif choice == "2":
        return now - timedelta(days=30)
    elif choice == "3":
        while True:
            date_str = input("Enter start date (YYYY-MM-DD, e.g., 2026-10-26): ").strip()
            try:
                return datetime.strptime(date_str, "%Y-%m-%d")
            except ValueError:
                print("Invalid date format. Please use YYYY-MM-DD (e.g., 2026-10-26).")
    else:
        return datetime(now.year, now.month, now.day)


def display_dry_run_preview(plan: list[dict], compact: bool = False) -> None:
    """
    Prints a Before -> After comparison table with confidence & source info.
    - When compact=True, prints only fields that actually change.
    - For low-confidence songs (< 70%), displays up to 3 alternative candidates
      labeled a/b/c so the user can switch via e.g. '3b'.
    """
    mode_label = "COMPACT (CHANGED FIELDS ONLY)" if compact else "FULL"
    LOGGER.info("\n=========================================================================")
    LOGGER.info(
        "   DRY-RUN PREVIEW [%s]: %d SONG(S) READY TO UPDATE (NO FILES EDITED YET)",
        mode_label,
        len(plan),
    )
    LOGGER.info("=========================================================================")
    for idx, item in enumerate(plan, start=1):
        cur = item["current"]
        new = item["meta"]
        conf = new.get("confidence", 0)
        conf_flag = "[? LOW CONFIDENCE]" if conf < CONF_OK else "[OK]"
        art_status = (
            f"YES ({len(item['artwork_bytes']) // 1024} KB)"
            if item["artwork_bytes"]
            else ("KEEP EXISTING" if cur["has_art"] else "None")
        )
        lyr_lines = len(item["lyrics"].splitlines()) if item["lyrics"] else 0
        lyr_src = new.get("lyrics_source") or "None"
        lyr_status = (
            f"YES ({lyr_lines} lines via {lyr_src})"
            if lyr_lines > 0
            else ("KEEP EXISTING" if cur["has_lyrics"] else "None")
        )
        sample_lyric = (
            item["lyrics"].splitlines()[0][:55] + ("..." if len(item["lyrics"].splitlines()[0]) > 55 else "")
            if lyr_lines > 0
            else "(none)"
        )
        cur_trck = f"{cur['track_number']}/{cur['track_count']}" if cur["track_number"] else "-"
        new_trck = (
            f"{new.get('track_number') or 0}/{new.get('track_count') or 0}"
            if new.get("track_number")
            else cur_trck
        )
        cur_disc = f"{cur['disc_number']}/{cur['disc_count']}" if cur["disc_number"] else "-"
        new_disc = (
            f"{new.get('disc_number') or 0}/{new.get('disc_count') or 0}"
            if new.get("disc_number")
            else cur_disc
        )

        LOGGER.info(
            "\n[%d] File: %s  (Added: %s)",
            idx,
            item["path"].name,
            item["date_added"].strftime("%Y-%m-%d %H:%M"),
        )
        LOGGER.info("    Match       : %s %d%% via %s", conf_flag, conf, new.get("source", "Online"))

        field_rows = [
            ("Title       ", cur["title"], new.get("title", "")),
            ("Artist      ", cur["artist"], new.get("artist", "")),
            ("Album Artist", cur["album_artist"], new.get("album_artist", "")),
            ("Album       ", cur["album"], new.get("album", "")),
            ("Composer    ", cur["composer"], new.get("composer", "")),
        ]
        for label, cur_v, new_v in field_rows:
            cur_norm = unicodedata.normalize("NFKC", str(cur_v or "").strip())
            new_norm = unicodedata.normalize("NFKC", str(new_v or "").strip())
            if compact and (not new_norm or new_norm == cur_norm):
                continue
            LOGGER.info("    %s: %s  --->  %s", label, cur_v or "(empty)", new_v or "(unchanged)")

        new_yr = new.get("year") or cur["year"]
        new_gen = new.get("genre") or cur["genre"]
        if not compact or (new_yr != cur["year"]) or (new_gen != cur["genre"]):
            LOGGER.info(
                "    Year / Genre: %s/%s  --->  %s/%s",
                cur["year"] or "-",
                cur["genre"] or "-",
                new_yr or "-",
                new_gen or "-",
            )

        if not compact or (new_trck != cur_trck) or (new_disc != cur_disc):
            LOGGER.info(
                "    Track / Disc: Trk %s | Disc %s  --->  Trk %s | Disc %s",
                cur_trck,
                cur_disc,
                new_trck,
                new_disc,
            )

        if not compact or item["artwork_bytes"] is not None:
            LOGGER.info(
                "    Artwork     : %s  --->  %s",
                "Has Art" if cur["has_art"] else "No Art",
                art_status,
            )

        if not compact or lyr_lines > 0:
            LOGGER.info(
                "    Lyrics      : %s  --->  %s",
                "Has Lyrics" if cur["has_lyrics"] else "No Lyrics",
                lyr_status,
            )
            if lyr_lines > 0 or not compact:
                LOGGER.info("    Lyric Sample: %s", sample_lyric)

        # Show top-3 alternative candidates for low-confidence songs
        alts = new.get("alternatives") or []
        if conf < CONF_OK and alts:
            LOGGER.info("    Alternatives (type e.g. '%da' to switch):", idx)
            for alt_i, alt in enumerate(alts[:3]):
                letter = chr(ord("a") + alt_i)
                LOGGER.info(
                    "      [%d%s] %d%% | %s - %s | Album: %s (%s) [%s]",
                    idx,
                    letter,
                    alt.get("confidence", 0),
                    alt.get("artist", ""),
                    alt.get("title", ""),
                    alt.get("album", "") or "-",
                    alt.get("year", "") or "-",
                    alt.get("source", ""),
                )
    LOGGER.info("\n=========================================================================")


def _select_alternative_candidate(
    item: dict,
    alt_index: int,
    fill_empty_only: bool,
    convert_lyrics_to_trad: bool,
) -> bool:
    """
    Switches a preview plan item to one of its top-3 alternative candidates (0=a, 1=b, 2=c),
    preserving the previous primary choice as an alternative and refreshing artwork/lyrics.
    """
    old_meta = item["meta"]
    alts = old_meta.get("alternatives") or []
    if alt_index < 0 or alt_index >= len(alts):
        LOGGER.warning("    [!] No alternative candidate at that slot.")
        return False

    chosen = dict(alts[alt_index])
    old_primary_clean = {k: v for k, v in old_meta.items() if k != "alternatives"}
    new_alts = [old_primary_clean] + [
        dict(a) for i, a in enumerate(alts) if i != alt_index
    ]
    chosen["alternatives"] = new_alts[:3]

    cur = item["current"]
    filepath = item["path"]
    local_dur = cur.get("duration_sec", 0.0)

    if PREFER_LOCAL_ARTIST_SPELLING:
        local_art = (cur.get("artist") or "").strip()
        if (
            local_art
            and not is_junk_tag_value(local_art, field="artist")
            and normalize_text(local_art) == normalize_text(chosen.get("artist", ""))
        ):
            old_online_art = chosen.get("artist", "")
            chosen["artist"] = local_art
            if normalize_text(chosen.get("album_artist", "")) == normalize_text(old_online_art):
                chosen["album_artist"] = local_art

    chosen["genre"] = apply_genre_policy(
        cur.get("genre", ""),
        chosen.get("genre", ""),
        policy=GENRE_POLICY,
    )

    if fill_empty_only and cur.get("has_art"):
        artwork_bytes = None
    else:
        artwork_bytes = fetch_artwork_bytes(
            chosen.get("artwork_url", ""),
            fallback_url=chosen.get("artwork_url_fallback", ""),
        )
        if KEEP_HIGHER_RES_ARTWORK and artwork_bytes and cur.get("has_art"):
            _, existing_art_bytes = _read_existing_lyrics_and_artwork(filepath)
            if existing_art_bytes:
                old_dims = get_image_dimensions(existing_art_bytes)
                new_dims = get_image_dimensions(artwork_bytes)
                if old_dims and new_dims and (old_dims[0] * old_dims[1]) >= (new_dims[0] * new_dims[1]):
                    artwork_bytes = None

    if fill_empty_only and cur.get("has_lyrics"):
        lyrics, lyrics_source = "", ""
    else:
        lyrics, lyrics_source = fetch_lyrics(
            chosen["artist"],
            chosen["title"],
            local_dur,
            convert_to_trad=convert_lyrics_to_trad,
        )
    chosen["lyrics_source"] = lyrics_source
    lyrics_composer, cleaned_lyrics = extract_composer_and_clean_credits(lyrics, strip_credit_lines=True)
    lyrics = cleaned_lyrics
    if lyrics_composer:
        chosen["composer"] = lyrics_composer

    if fill_empty_only:
        chosen = _merge_fill_empty_only(cur, chosen)
        chosen["alternatives"] = new_alts[:3]

    item["meta"] = chosen
    item["artwork_bytes"] = artwork_bytes
    item["lyrics"] = lyrics
    LOGGER.info(
        "    [OK] Switched %s to: %s - %s (%s)",
        filepath.name,
        chosen.get("artist", ""),
        chosen.get("title", ""),
        chosen.get("album", ""),
    )
    return True


def _edit_plan_item_interactive(item: dict) -> bool:
    """Interactively edits one metadata field of a preview plan item."""
    editable_fields = [
        "title",
        "artist",
        "album_artist",
        "album",
        "composer",
        "genre",
        "year",
        "track_number",
        "track_count",
        "disc_number",
        "disc_count",
    ]
    int_fields = {"track_number", "track_count", "disc_number", "disc_count"}
    meta = item["meta"]

    LOGGER.info("\nEditing item: %s", item["path"].name)
    for i, field in enumerate(editable_fields, start=1):
        LOGGER.info("  [%d] %-12s : %s", i, field, meta.get(field, ""))

    choice = input("Choose field number or name to edit (Enter to cancel): ").strip().lower()
    if not choice:
        return False

    target_field = ""
    if choice.isdigit():
        idx = int(choice) - 1
        if 0 <= idx < len(editable_fields):
            target_field = editable_fields[idx]
    elif choice in editable_fields:
        target_field = choice

    if not target_field:
        LOGGER.warning("    [!] Invalid field selection.")
        return False

    new_val = input(f"Enter new value for '{target_field}' (current: '{meta.get(target_field, '')}'): ").strip()
    if target_field in {"title", "artist"} and not new_val:
        LOGGER.warning("    [!] '%s' cannot be empty; nothing changed.", target_field)
        return False
    if target_field in int_fields:
        if not new_val.isdigit():
            LOGGER.warning("    [!] '%s' must be a non-negative integer.", target_field)
            return False
        meta[target_field] = int(new_val)
    else:
        meta[target_field] = new_val

    LOGGER.info("    [OK] Updated '%s' to '%s'.", target_field, meta[target_field])
    return True


def export_preview_csv(plan: list[dict], out_path: Path | None = None) -> Path | None:
    """Exports the current dry-run preview plan to a UTF-8 CSV file (Excel-friendly BOM)."""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    targets = [out_path] if out_path else [
        Path(__file__).resolve().parent / "reports" / f"preview_{ts}.csv",
        Path.home() / ".itunes_auto_tagger_reports" / f"preview_{ts}.csv",
    ]
    headers = [
        "Index",
        "File",
        "Confidence",
        "Source",
        "Old Title",
        "New Title",
        "Old Artist",
        "New Artist",
        "Old Album",
        "New Album",
        "Old Composer",
        "New Composer",
        "Old Year",
        "New Year",
        "Old Genre",
        "New Genre",
        "Artwork",
        "Lyrics Source",
    ]
    for dest in targets:
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(headers)
                for idx, item in enumerate(plan, start=1):
                    cur = item["current"]
                    new = item["meta"]
                    writer.writerow([
                        idx,
                        str(item["path"]),
                        new.get("confidence", 0),
                        new.get("source", ""),
                        cur.get("title", ""),
                        new.get("title", ""),
                        cur.get("artist", ""),
                        new.get("artist", ""),
                        cur.get("album", ""),
                        new.get("album", ""),
                        cur.get("composer", ""),
                        new.get("composer", ""),
                        cur.get("year", ""),
                        new.get("year", ""),
                        cur.get("genre", ""),
                        new.get("genre", ""),
                        f"{len(item['artwork_bytes']) // 1024} KB" if item["artwork_bytes"] else "Keep/None",
                        new.get("lyrics_source", "") or "Keep/None",
                    ])
            return dest
        except Exception:
            continue
    LOGGER.warning("[!] Could not export preview CSV.")
    return None


def export_preview_html(plan: list[dict], out_path: Path | None = None) -> Path | None:
    """Exports the current dry-run preview plan to a self-contained HTML report."""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    targets = [out_path] if out_path else [
        Path(__file__).resolve().parent / "reports" / f"preview_{ts}.html",
        Path.home() / ".itunes_auto_tagger_reports" / f"preview_{ts}.html",
    ]
    rows_html: list[str] = []
    for idx, item in enumerate(plan, start=1):
        cur = item["current"]
        new = item["meta"]
        conf = new.get("confidence", 0)
        row_cls = "low" if conf < CONF_OK else "ok"
        e = html.escape
        rows_html.append(
            f"<tr class='{row_cls}'>"
            f"<td>{idx}</td>"
            f"<td>{e(item['path'].name)}</td>"
            f"<td>{conf}%<br><small>{e(str(new.get('source', '')))}</small></td>"
            f"<td><span class='old'>{e(cur.get('title', '') or '(empty)')}</span> &rarr; <b>{e(new.get('title', ''))}</b></td>"
            f"<td><span class='old'>{e(cur.get('artist', '') or '(empty)')}</span> &rarr; <b>{e(new.get('artist', ''))}</b></td>"
            f"<td><span class='old'>{e(cur.get('album', '') or '(empty)')}</span> &rarr; <b>{e(new.get('album', ''))}</b></td>"
            f"<td>{e(str(new.get('year') or cur.get('year') or '-'))} / {e(str(new.get('genre') or cur.get('genre') or '-'))}</td>"
            f"<td>{'YES' if item['artwork_bytes'] else ('Keep' if cur.get('has_art') else 'None')}</td>"
            f"<td>{e(str(new.get('lyrics_source') or ('Keep' if cur.get('has_lyrics') else 'None')))}</td>"
            f"</tr>"
        )

    doc = (
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
        "<title>iTunes Auto Tagger Preview</title>"
        "<style>"
        "body{font-family:system-ui,-apple-system,sans-serif;margin:24px;background:#f8fafc;color:#0f172a;}"
        "table{border-collapse:collapse;width:100%;background:#fff;box-shadow:0 1px 3px rgba(0,0,0,.08);}"
        "th,td{border:1px solid #e2e8f0;padding:8px 10px;text-align:left;font-size:13px;vertical-align:top;}"
        "th{background:#1e293b;color:#fff;} tr.low{background:#fef3c7;} .old{color:#64748b;}"
        "</style></head><body>"
        f"<h2>Dry-Run Preview ({len(plan)} song(s))</h2>"
        "<table><thead><tr>"
        "<th>#</th><th>File</th><th>Match</th><th>Title</th><th>Artist</th>"
        "<th>Album</th><th>Year / Genre</th><th>Art</th><th>Lyrics</th>"
        "</tr></thead><tbody>"
        + "".join(rows_html)
        + "</tbody></table></body></html>"
    )
    for dest in targets:
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(doc, encoding="utf-8")
            return dest
        except Exception:
            continue
    LOGGER.warning("[!] Could not export preview HTML.")
    return None


def write_final_summary_report(
    applied_items: list[dict],
    write_failures: list[tuple[str, str]],
    skipped_count: int,
    verify_warnings: list[tuple[str, list[str]]],
    failed_entries: list[dict],
    error_entries: list[dict],
    update_plan: list[dict],
) -> Path | None:
    """
    Logs the final run summary counts and writes a CSV report of any failed lookups,
    processing errors, write failures, or low-confidence matches for later manual work.
    """
    low_conf_items = [item for item in update_plan if item["meta"].get("confidence", 0) < CONF_OK]

    LOGGER.info("\n============================================================")
    LOGGER.info("FINAL RUN SUMMARY")
    LOGGER.info("  Applied OK       : %d", len(applied_items))
    LOGGER.info("  Write Failed     : %d", len(write_failures))
    LOGGER.info("  Skipped          : %d", skipped_count)
    LOGGER.info("  Lookup Unmatched : %d", len(failed_entries))
    LOGGER.info("  Lookup Errors    : %d", len(error_entries))
    LOGGER.info("  Low Confidence   : %d", len(low_conf_items))
    if verify_warnings:
        LOGGER.warning("  Verify Warnings  : %d", len(verify_warnings))
    if write_failures:
        LOGGER.warning("  Failure details:")
        for fname, reason in write_failures:
            LOGGER.warning("    - %s: %s", fname, reason)
    LOGGER.info("============================================================")

    review_rows: list[list[str]] = []
    for f_item in failed_entries:
        review_rows.append(["unmatched", str(f_item["path"]), "", "", "No confident online match"])
    for e_item in error_entries:
        review_rows.append(["lookup_error", str(e_item["path"]), "", "", "Processing error during lookup"])
    for fname, reason in write_failures:
        review_rows.append(["write_failed", fname, "", "", reason])
    for item in low_conf_items:
        m = item["meta"]
        review_rows.append([
            "low_confidence",
            str(item["path"]),
            str(m.get("confidence", 0)),
            f"{m.get('artist', '')} - {m.get('title', '')}",
            str(m.get("source", "")),
        ])

    if not review_rows:
        return None

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    targets = [
        Path(__file__).resolve().parent / "reports" / f"manual_review_{ts}.csv",
        Path.home() / ".itunes_auto_tagger_reports" / f"manual_review_{ts}.csv",
    ]
    for dest in targets:
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(["Category", "File", "Confidence", "Proposed Match", "Details"])
                writer.writerows(review_rows)
            LOGGER.info("[Report] Manual review CSV saved to: %s", dest)
            return dest
        except Exception:
            continue
    return None


def parse_selection_indices(selection: str, max_len: int) -> list[int] | None:
    """
    Parses selection syntax strictly (any invalid or out-of-range token returns None):
    - Comma-separated numbers and ranges: '1,3-5,8'
    - Exclusion syntax: 'all-2,5' (all items except 2 and 5)
    """
    sel = selection.strip().lower()
    if not sel:
        return None
    if sel.startswith("all-"):
        rest = sel[4:].strip()
        if not rest:
            print("    [!] Missing item numbers after 'all-'.")
            return None
        excluded = parse_selection_indices(rest, max_len)
        if excluded is None:
            return None
        excluded_set = set(excluded)
        return [i for i in range(max_len) if i not in excluded_set]

    chosen: set[int] = set()
    tokens = [t.strip() for t in sel.split(",")]
    if any(not tok for tok in tokens):
        print(f"    [!] Invalid empty token in selection: '{selection}'")
        return None

    for tok in tokens:
        if "-" in tok:
            parts = tok.split("-")
            if len(parts) != 2 or not parts[0].strip().isdigit() or not parts[1].strip().isdigit():
                print(f"    [!] Invalid range: '{tok}'")
                return None
            start, end = int(parts[0].strip()), int(parts[1].strip())
            if 1 <= start <= end <= max_len:
                for n in range(start, end + 1):
                    chosen.add(n - 1)
            else:
                print(f"    [!] Out-of-range selection: '{tok}' (valid: 1-{max_len})")
                return None
        elif tok.isdigit():
            val = int(tok)
            if 1 <= val <= max_len:
                chosen.add(val - 1)
            else:
                print(f"    [!] Out-of-range item: '{tok}' (valid: 1-{max_len})")
                return None
        else:
            print(f"    [!] Unrecognized token: '{tok}'")
            return None
    return sorted(chosen)


def main():
    args = build_arg_parser().parse_args()
    log_file = setup_logging(verbose=args.verbose)
    if log_file:
        LOGGER.debug("Log file initialized at %s", log_file)

    if args.list_backups:
        list_backups()
        return

    if args.restore:
        restore_from_backup(args.restore)
        return

    LOGGER.info("============================================================")
    LOGGER.info("   iTunes Auto Music Tagger (Scoped + Smoke Test + Preview)")
    LOGGER.info("============================================================")
    if _CC_T2S is None:
        LOGGER.warning(
            "[!] Notice: 'opencc-python-reimplemented' is not installed. "
            "Install it for full Traditional <-> Simplified Chinese matching."
        )

    # STEP 1: Choose Source (CLI flag or interactive)
    if args.source:
        is_itunes_source = args.source == "itunes"
    elif args.folder:
        is_itunes_source = False
    else:
        LOGGER.info("\n--- STEP 1: SELECT SOURCE ---")
        LOGGER.info("  [1] Filter directly from Windows iTunes Library (by iTunes 'Date Added')")
        LOGGER.info("  [2] Filter from a local folder on disk (by File Date)")
        while True:
            source_choice = input("Choose source (1 or 2): ").strip()
            if source_choice in {"1", "2"}:
                break
            LOGGER.info("Invalid choice. Please enter 1 or 2.")
        is_itunes_source = source_choice == "1"

    # STEP 2: Scope by Date (CLI --since or interactive)
    if args.since:
        try:
            cutoff_dt = parse_since_arg(args.since)
        except ValueError:
            LOGGER.error("[Error] Invalid --since value '%s'. Use YYYY-MM-DD, 'today', or e.g. '7d'.", args.since)
            return
    else:
        cutoff_dt = prompt_date_cutoff()
    LOGGER.info("\nFiltering songs added on or after: %s", cutoff_dt.strftime("%Y-%m-%d %H:%M:%S"))

    if is_itunes_source:
        candidates = get_itunes_tracks_by_date_added(cutoff_dt)
    else:
        if args.folder:
            target_dir = Path(args.folder)
            if not target_dir.exists() or not target_dir.is_dir():
                LOGGER.error("[Error] Directory not found: %s", target_dir)
                return
            candidates = get_folder_files_by_date(
                target_dir,
                cutoff_dt,
                recursive=True,
                use_ctime_only=False,
            )
        else:
            folder_input = input("Enter folder path: ").strip().strip('"')
            target_dir = Path(folder_input)
            if not target_dir.exists() or not target_dir.is_dir():
                LOGGER.error("[Error] Directory not found: %s", target_dir)
                return
            rec_ans = input("Include album subfolders recursively? (y/n): ").strip().lower()
            ctime_ans = input("Filter by file creation time ONLY (ignore modification time)? (y/n): ").strip().lower()
            candidates = get_folder_files_by_date(
                target_dir,
                cutoff_dt,
                recursive=(rec_ans in {"y", "yes"}),
                use_ctime_only=(ctime_ans in {"y", "yes"}),
            )

    if not candidates:
        LOGGER.info("\n[Info] No matching local audio files found in that date range.")
        return

    raw_count = len(candidates)
    candidates = deduplicate_candidates(candidates)
    if len(candidates) < raw_count:
        LOGGER.info("[!] Removed %d duplicate file reference(s).", raw_count - len(candidates))

    LOGGER.info("\nFound %d song(s) matching your date scope.", len(candidates))

    # Cache existing tags once to avoid redundant disk reads
    for c in candidates:
        c["current_tags"] = read_current_tags(c["path"])

    skip_marker = input(
        f"Skip songs already processed by tagger {TAGGER_MARKER_VERSION}? (y/n): "
    ).strip().lower()
    if skip_marker in {"y", "yes"}:
        before_count = len(candidates)
        candidates = [
            c for c in candidates
            if c["current_tags"]["tagger_marker"] != TAGGER_MARKER_VERSION
        ]
        LOGGER.info(
            "-> Skipped %d tagger-marked song(s); %d remaining.",
            before_count - len(candidates),
            len(candidates),
        )
        if not candidates:
            LOGGER.info("\n[Info] All songs in this date range are already processed!")
            return

    skip_complete = input(
        "Skip songs that already have BOTH artwork and lyrics? (y/n): "
    ).strip().lower()
    if skip_complete in {"y", "yes"}:
        before_count = len(candidates)
        candidates = [
            c for c in candidates
            if not (c["current_tags"]["has_art"] and c["current_tags"]["has_lyrics"])
        ]
        LOGGER.info(
            "-> Skipped %d song(s) with existing art + lyrics; %d remaining.",
            before_count - len(candidates),
            len(candidates),
        )
        if not candidates:
            LOGGER.info("\n[Info] All remaining songs already have artwork and lyrics!")
            return

    if args.fill_empty:
        fill_empty_only = True
    else:
        fill_empty_ans = input(
            "Fill EMPTY fields only (protect existing Title/Artist/Album/Artwork)? (y/n): "
        ).strip().lower()
        fill_empty_only = fill_empty_ans in {"y", "yes"}

    if args.no_musicbrainz:
        use_musicbrainz = False
    else:
        mb_ans = input(
            "Enable MusicBrainz fallback for missing Composer/Year/Cover? (~2s extra per song) (y/n): "
        ).strip().lower()
        use_musicbrainz = mb_ans in {"y", "yes"}

    trad_ans = input(
        "Convert Simplified Chinese lyrics to Traditional Chinese (HK/TW)? (y/n): "
    ).strip().lower()
    convert_lyrics_to_trad = trad_ans in {"y", "yes"}

    current_cache_signature = {
        "fill_empty_only": fill_empty_only,
        "convert_lyrics_to_trad": convert_lyrics_to_trad,
        "use_musicbrainz": use_musicbrainz,
        "TAGGER_MARKER_VERSION": TAGGER_MARKER_VERSION,
    }
    resumed_cache: dict = {}
    existing_cache = _load_resume_cache()
    if existing_cache:
        cached_sig = existing_cache.get("signature") if isinstance(existing_cache.get("signature"), dict) else None
        cached_entries = existing_cache.get("entries") if isinstance(existing_cache.get("entries"), dict) else {}
        if cached_sig != current_cache_signature:
            LOGGER.info("\n[Info] Cache was created with different options; ignoring it.")
            _clear_resume_cache()
        elif cached_entries:
            LOGGER.info("\n[Info] Found previous run cache with %d song(s).", len(cached_entries))
            resume_ans = input("Resume previous run? (y/n): ").strip().lower()
            if resume_ans in {"y", "yes"}:
                resumed_cache = cached_entries
            else:
                _clear_resume_cache()

    # STEP 3: Smoke Test or Batch Limit (CLI --limit or interactive)
    if args.limit is not None:
        if args.limit <= 0:
            LOGGER.error("[Error] --limit must be a positive integer.")
            return
        candidates = candidates[: args.limit]
        LOGGER.info("-> CLI --limit active: Limiting scope to %d song(s).", len(candidates))
    else:
        LOGGER.info("\n--- STEP 3: SMOKE TEST OR BATCH LIMIT ---")
        LOGGER.info("  [1] Smoke Test (Process ONLY the newest 2 songs first)")
        LOGGER.info("  [2] Custom Limit (Specify max number of songs, e.g., 5 or 10)")
        LOGGER.info("  [3] Process all %d matched song(s)", len(candidates))
        while True:
            limit_choice = input("Choose limit option (1-3): ").strip()
            if limit_choice in {"1", "2", "3"}:
                break
            LOGGER.info("Invalid choice. Please enter 1, 2, or 3.")

        if limit_choice == "1":
            candidates = candidates[:2]
            LOGGER.info("-> Smoke Test active: Limiting scope to 2 songs.")
        elif limit_choice == "2":
            while True:
                raw_n = input("Enter max number of songs to test/process: ").strip()
                if raw_n.isdigit() and int(raw_n) > 0:
                    candidates = candidates[: int(raw_n)]
                    LOGGER.info("-> Custom Limit active: Limiting scope to %d songs.", len(candidates))
                    break
                LOGGER.info("Please enter a positive integer.")

    # STEP 4: Fetch Online Metadata in Memory + Interactive Manual Retry for Failed Songs
    LOGGER.info("\nFetching online metadata & lyrics for %d song(s) (Read-Only)...", len(candidates))
    update_plan: list[dict] = []
    failed_entries: list[dict] = []
    error_entries: list[dict] = []
    noop_marker_paths: list[Path] = []
    try:
        process_candidate_batch(
            candidates,
            use_musicbrainz=use_musicbrainz,
            fill_empty_only=fill_empty_only,
            convert_lyrics_to_trad=convert_lyrics_to_trad,
            resumed_cache=resumed_cache,
            update_plan_out=update_plan,
            failed_entries_out=failed_entries,
            error_entries_out=error_entries,
            noop_marker_paths_out=noop_marker_paths,
        )
    except KeyboardInterrupt:
        LOGGER.warning(
            "\n[!] Interrupted by user (Ctrl+C). Proceeding to preview with %d already-fetched song(s)...",
            len(update_plan),
        )

    while failed_entries and not args.dry_run_only:
        LOGGER.info("\n[!] %d song(s) had no confident online match:", len(failed_entries))
        for f_item in failed_entries:
            LOGGER.info("    - %s", f_item["path"].name)
        retry_ans = input("Enter manual 'Artist - Title' queries for these failed songs? (y/n): ").strip().lower()
        if retry_ans not in {"y", "yes"}:
            break
        manual_queue = []
        for f_item in failed_entries:
            custom_q = input(
                f"  Query for [{f_item['path'].name}] (e.g. '陳奕迅 - 富士山下', or Enter to skip): "
            ).strip()
            if not custom_q:
                continue
            parts = re.split(r"\s+[-–—]\s+", custom_q, maxsplit=1)
            if len(parts) == 2:
                f_item["manual_override"] = (parts[0].strip(), parts[1].strip())
            else:
                f_item["manual_override"] = ("", custom_q)
            manual_queue.append(f_item)

        if not manual_queue:
            break
        retried_ok: list[dict] = []
        retried_failed: list[dict] = []
        retried_errors: list[dict] = []
        try:
            process_candidate_batch(
                manual_queue,
                use_musicbrainz=use_musicbrainz,
                fill_empty_only=fill_empty_only,
                convert_lyrics_to_trad=convert_lyrics_to_trad,
                update_plan_out=retried_ok,
                failed_entries_out=retried_failed,
                error_entries_out=retried_errors,
                noop_marker_paths_out=noop_marker_paths,
            )
            update_plan.extend(retried_ok)
            failed_entries = retried_failed
            error_entries.extend(retried_errors)
        except KeyboardInterrupt:
            update_plan.extend(retried_ok)
            failed_entries = retried_failed
            error_entries.extend(retried_errors)
            LOGGER.warning(
                "\n[!] Interrupted by user (Ctrl+C) during manual retry. "
                "Proceeding to preview with %d already-fetched song(s)...",
                len(update_plan),
            )
            break

    if error_entries:
        LOGGER.warning("\n[!] %d song(s) encountered unexpected processing errors and were skipped:", len(error_entries))
        for err_item in error_entries:
            LOGGER.warning("    - %s", err_item["path"].name)

    if noop_marker_paths and not args.dry_run_only:
        stamp_ans = input(
            f"\n[Info] {len(noop_marker_paths)} song(s) are already up-to-date but lack the "
            f"tagger {TAGGER_MARKER_VERSION} marker.\n"
            f"Stamp only the {TAGGER_MARKER_VERSION} marker so future runs skip them? (y/n): "
        ).strip().lower()
        if stamp_ans in {"y", "yes"}:
            stamped = sum(1 for p in noop_marker_paths if stamp_tagger_marker(p))
            LOGGER.info("-> Stamped marker on %d/%d file(s).", stamped, len(noop_marker_paths))

    if not update_plan:
        LOGGER.info("\n[Info] No online metadata changes were found to apply.")
        write_final_summary_report([], [], 0, [], failed_entries, error_entries, [])
        return

    # STEP 5: Mandatory Preview + Interactive Preview UX + Per-Song Approval
    compact_mode = False
    display_dry_run_preview(update_plan, compact=compact_mode)

    if args.dry_run_only:
        LOGGER.info("[DRY-RUN ONLY] Zero files were modified.")
        write_final_summary_report([], [], len(update_plan), [], failed_entries, error_entries, update_plan)
        return

    def _print_approval_help():
        low_c = sum(1 for it in update_plan if it["meta"].get("confidence", 0) < CONF_OK)
        if low_c > 0:
            LOGGER.info(
                "[!] Note: %d of %d item(s) are marked [? LOW CONFIDENCE] (< %d%%).",
                low_c,
                len(update_plan),
                CONF_OK,
            )
        LOGGER.info("Approval & Preview Options:")
        LOGGER.info("  - 'all'          : apply ALL items above (including low-confidence matches)")
        LOGGER.info("  - 'ok'           : apply ONLY high-confidence items (Confidence >= %d%%)", CONF_OK)
        LOGGER.info("  - '1,3-5' / 'all-2,4' : apply selected items")
        LOGGER.info("  - '3a'/'3b'/'3c' : switch item #3 to an alternative candidate")
        LOGGER.info("  - 'e3'           : edit a metadata field of item #3")
        LOGGER.info("  - 'c'            : toggle compact mode (changed fields only)")
        LOGGER.info("  - 'csv' / 'html' : export preview to CSV or HTML")
        LOGGER.info("  - 'no'           : cancel without modifying any files")

    _print_approval_help()

    approved_plan: list[dict] = []
    while True:
        selection = input("Your choice: ").strip().lower()
        if selection in {"no", "n"}:
            LOGGER.info("\n[CANCELLED] Zero files were modified.")
            write_final_summary_report([], [], len(update_plan), [], failed_entries, error_entries, update_plan)
            return
        if not selection:
            LOGGER.info("    [!] Empty input. Enter 'all', 'ok', item numbers/ranges, a preview command, or 'no'.")
            continue

        if selection == "c":
            compact_mode = not compact_mode
            display_dry_run_preview(update_plan, compact=compact_mode)
            _print_approval_help()
            continue

        if selection == "csv":
            csv_path = export_preview_csv(update_plan)
            if csv_path:
                LOGGER.info("    [OK] Preview exported to CSV: %s", csv_path)
            continue

        if selection == "html":
            html_path = export_preview_html(update_plan)
            if html_path:
                LOGGER.info("    [OK] Preview exported to HTML: %s", html_path)
            continue

        m_alt = re.fullmatch(r"(\d+)([a-c])", selection)
        if m_alt:
            item_idx = int(m_alt.group(1)) - 1
            alt_idx = ord(m_alt.group(2)) - ord("a")
            if 0 <= item_idx < len(update_plan):
                if _select_alternative_candidate(
                    update_plan[item_idx],
                    alt_idx,
                    fill_empty_only=fill_empty_only,
                    convert_lyrics_to_trad=convert_lyrics_to_trad,
                ):
                    display_dry_run_preview(update_plan, compact=compact_mode)
                    _print_approval_help()
            else:
                LOGGER.warning("    [!] Item #%d is out of range (1-%d).", item_idx + 1, len(update_plan))
            continue

        m_edit = re.fullmatch(r"e(\d+)", selection)
        if m_edit:
            item_idx = int(m_edit.group(1)) - 1
            if 0 <= item_idx < len(update_plan):
                if _edit_plan_item_interactive(update_plan[item_idx]):
                    display_dry_run_preview(update_plan, compact=compact_mode)
                    _print_approval_help()
            else:
                LOGGER.warning("    [!] Item #%d is out of range (1-%d).", item_idx + 1, len(update_plan))
            continue

        if selection == "all":
            chosen_indices: list[int] | None = list(range(len(update_plan)))
        elif selection == "ok":
            chosen_indices = [
                i for i, item in enumerate(update_plan) if item["meta"].get("confidence", 0) >= CONF_OK
            ]
            if not chosen_indices:
                LOGGER.info(
                    "    [!] No items met the >= %d%% confidence threshold. Choose another option or 'no' to cancel.",
                    CONF_OK,
                )
                continue
        else:
            chosen_indices = parse_selection_indices(selection, len(update_plan))
            if chosen_indices is None:
                LOGGER.info("    [!] Invalid selection. Please try again (or type 'no' to cancel).")
                continue
            if not chosen_indices:
                LOGGER.info("    [!] Selection resulted in 0 items. Please try again (or type 'no' to cancel).")
                continue

        selected_nums = ", ".join(f"#{i + 1}" for i in chosen_indices)
        LOGGER.info("Selected %d item(s): %s", len(chosen_indices), selected_nums)
        confirm_sel = input(
            f"Proceed with writing tags to these {len(chosen_indices)} item(s)? (y/n): "
        ).strip().lower()
        if confirm_sel not in {"y", "yes"}:
            LOGGER.info("    Selection not confirmed. Re-enter your choice (or type 'no' to cancel).")
            continue

        approved_plan = [update_plan[i] for i in chosen_indices]
        selected_low_conf = sum(1 for item in approved_plan if item["meta"].get("confidence", 0) < CONF_OK)
        if selected_low_conf > 0:
            confirm_low = input(
                f"Confirm applying {selected_low_conf} LOW-CONFIDENCE item(s) in your selection? (yes/no): "
            ).strip().lower()
            if confirm_low not in {"yes", "y"}:
                LOGGER.info("    Low-confidence items not confirmed. Re-enter your choice (or type 'no' to cancel).")
                continue
        break

    # Save backup JSON of original tags before modifying files
    backup_file = save_metadata_backup(approved_plan)
    if backup_file:
        LOGGER.info("\n[Backup] Original tags saved to: %s", backup_file)
    else:
        LOGGER.warning("\n[!] WARNING: Could not save metadata backup!")
        no_backup_confirm = input(
            "Type 'yes, continue without backup' to proceed anyway (anything else aborts): "
        ).strip()
        if no_backup_confirm != "yes, continue without backup":
            LOGGER.info("\n[ABORTED] Zero files were modified.")
            return

    # STEP 6: Write Tags & Sync with iTunes
    LOGGER.info("\nApplying changes to %d local file(s)...", len(approved_plan))
    applied_items = []
    write_failures: list[tuple[str, str]] = []
    verify_warnings: list[tuple[str, list[str]]] = []

    for item in approved_plan:
        path = item["path"]
        err_msgs: list[str] = []
        ok = write_tags_to_file(path, item["meta"], item["artwork_bytes"], item["lyrics"], error_out=err_msgs)
        if ok:
            mismatches = verify_written_tags(path, item["meta"], item["artwork_bytes"], item["lyrics"])
            if mismatches:
                LOGGER.warning("  [!] Updated with verification warnings: %s (%s)", path.name, "; ".join(mismatches))
                verify_warnings.append((path.name, mismatches))
            else:
                LOGGER.info("  [OK] Updated & verified: %s", path.name)
            applied_items.append(item)
        else:
            reason = err_msgs[0] if err_msgs else "Unknown write error"
            write_failures.append((path.name, reason))

    skipped_unselected = len(update_plan) - len(approved_plan)
    write_final_summary_report(
        applied_items=applied_items,
        write_failures=write_failures,
        skipped_count=skipped_unselected,
        verify_warnings=verify_warnings,
        failed_entries=failed_entries,
        error_entries=error_entries,
        update_plan=update_plan,
    )

    if applied_items:
        _clear_resume_cache([item["path"] for item in applied_items])
        sync_choice = input(
            f"\nRefresh/Import {len(applied_items)} updated song(s) in Windows iTunes now? (y/n): "
        ).strip().lower()
        if sync_choice in {"y", "yes"}:
            sync_with_windows_itunes(applied_items, is_itunes_source, backup_file=backup_file)


if __name__ == "__main__":
    main()