#!/usr/bin/env python3
"""
Spotify Downloader Companion Service
A lightweight HTTP server that handles download requests from the Spicetify extension.
Uses yt-dlp to download audio and mutagen to embed Spotify metadata.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import re
import subprocess
import unicodedata
import sys
import threading
import time
import uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import os
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlencode, urlparse
from urllib.request import Request, urlopen

PORT = 8937
DOWNLOAD_DIR = str(Path.home() / "Music")
TIMEOUT = 300  # 5 minutes
PREFER_VIDEO = False  # set via --prefer-video flag
PLAYLIST_DELAY = 0.0
PLAYLIST_WORKERS = 2
DOWNLOAD_RETRIES = 2
OUTPUT_LOCKS = {}
OUTPUT_LOCKS_LOCK = threading.Lock()
ART_CACHE = {}
ART_CACHE_LOCK = threading.Lock()
ART_URL_LOCKS = {}
SPOTIFY_META_CACHE = {}
SPOTIFY_META_LOCK = threading.Lock()
SPOTIFY_EMBED_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}
HTTP_HEADERS = {
    "User-Agent": (
        "SpotifyDownloader/1.0 (local companion service; "
        "https://github.com/grademach/spotify-downloader)"
    ),
    "Accept": "application/json",
}
LRCLIB_HEADERS = {
    "User-Agent": (
        "SpotifyDownloader/1.0 (local companion service; "
        "https://github.com/grademach/spotify-downloader)"
    ),
}
GENIUS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}
MUSICBRAINZ_HEADERS = {
    "User-Agent": (
        "SpotifyDownloader/1.0 (local companion service; "
        "https://github.com/grademach/spotify-downloader)"
    ),
    "Accept": "application/json",
}
RICH_CACHE = {}
RICH_CACHE_LOCK = threading.Lock()
MUSICBRAINZ_LOCK = threading.Lock()
MUSICBRAINZ_LAST_REQUEST = 0.0
JOBS_LOCK = threading.Lock()
QUEUE_CONDITION = threading.Condition()
PLAYLIST_JOBS = {}
PLAYLIST_QUEUE = []
PLAYLIST_WORKER_STARTED = False
MAX_FAILURES_IN_STATUS = 20


def safe_path_segment(value, fallback="Untitled"):
    """Return a filesystem-safe path segment."""
    cleaned = "".join(c for c in str(value or "") if c not in r'<>:"/\|?*').strip()
    cleaned = cleaned.strip(".")
    return cleaned or fallback


_SPOTIFY_ID_RE = re.compile(r"^[0-9A-Za-z]{22}$")
_PLACEHOLDER_NAME_RE = re.compile(
    r"^(album|álbum|playlist|track|faixa)\s+[0-9A-Za-z]{22}$", re.IGNORECASE
)
_GENERIC_ALBUM_NAMES = {
    "album", "álbum", "unknown", "desconhecido", "unknown album",
    "untitled", "sem nome", "sem título", "no album",
}


def _is_placeholder_name(value):
    """True for values the extension uses when a real name is unavailable.

    Album downloads used to fall back to ``Album <spotify-id>`` (and later a
    bare 22-char id), which ended up in the folder name and the TALB tag.
    """
    text = str(value or "").strip()
    if not text:
        return True
    if _SPOTIFY_ID_RE.match(text):
        return True
    if _PLACEHOLDER_NAME_RE.match(text):
        return True
    return text.casefold() in _GENERIC_ALBUM_NAMES


_COPYRIGHT_PREFIX_RE = re.compile(r"^\((P|C)\)\s*", re.IGNORECASE)


def _normalize_copyright(value):
    """Normalize a copyright value into Spotify's ``©``/``℗`` line format."""
    if isinstance(value, (list, tuple, set)):
        lines = [str(item).strip() for item in value]
    else:
        lines = str(value or "").splitlines()
    normalized = []
    seen_payloads = set()
    for line in lines:
        text = str(line or "").strip()
        if not text:
            continue
        match = _COPYRIGHT_PREFIX_RE.match(text)
        if match:
            symbol = "℗" if match.group(1).upper() == "P" else "©"
            text = f"{symbol} {text[match.end():].lstrip()}"
        if text not in normalized:
            # If © and ℗ lines carry the same rights text, keep only one.
            payload = text[1:].strip() if text[:1] in ("©", "℗") else text
            key = payload.casefold()
            if key in seen_payloads:
                continue
            seen_payloads.add(key)
            normalized.append(text)
    return "\n".join(normalized)


LOW_MATCH_THRESHOLD = 18.0
MIN_MATCH_SCORE = 15.0
HIGH_CONFIDENCE_SCORE = 24.0

_STOPWORDS = {
    "the", "a", "an", "and", "of", "feat", "ft", "featuring",
    "official", "oficial", "oficiall", "audio", "video", "music", "lyrics",
    "letra", "hd", "hq", "4k",
}

_BAD_KEYWORDS = (
    "cover", "remix", "karaoke", "instrumental", "sped up", "slowed",
    "nightcore", "reverb", "8d", "8d audio", "mashup", "reaction", "tutorial",
    "parody", "live", "acoustic", "piano", "type beat", "free beat",
    "bass boosted", "bass boost", "spedup", "speed up", "slowed and reverb",
    "extended", "preview",
)

_LYRICS_KEYWORDS = (
    "lyrics", "lyric video", "letra", "paroles", "legendado", "tradução",
    "traduccion", "sub español", "color coded",
)


def _normalize_text(value):
    """Lowercase, strip accents and punctuation for fuzzy comparison."""
    if not value:
        return ""
    text = str(value)
    # Common stylized title chars (e.g. $iara -> siara, Ke$ha -> kesha).
    # Only map symbols that are unambiguously letter stand-ins; digits like
    # "0" are left alone to avoid corrupting numeric titles (24k, P2, 808).
    text = (
        text.replace("$", "s")
        .replace("@", "a")
        .replace("!", "i")
    )
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def _tokens(text):
    return {tok for tok in text.split() if tok not in _STOPWORDS and len(tok) > 1}


def _collapse_repeats(text):
    """Collapse repeated characters for fuzzy title matching (BXXX/BXXXX)."""
    return re.sub(r"(.)\1+", r"\1", str(text or ""))


def _title_similarity(norm_title, candidate_title):
    """Return 0..1 similarity for short/variant titles."""
    if not norm_title or not candidate_title:
        return 0.0
    if norm_title == candidate_title:
        return 1.0
    collapsed_a = _collapse_repeats(norm_title.replace(" ", ""))
    collapsed_b = _collapse_repeats(candidate_title.replace(" ", ""))
    if collapsed_a and collapsed_a == collapsed_b:
        return 0.92
    from difflib import SequenceMatcher
    return SequenceMatcher(None, norm_title, candidate_title).ratio()


def _score_candidate(entry, title, artist, duration_ms, artists=None):
    """Score a YouTube search result against the Spotify track metadata."""
    candidate_title = _normalize_text(entry.get("title"))
    uploader = _normalize_text(entry.get("uploader") or entry.get("channel"))
    norm_title = _normalize_text(title)
    norm_artist = _normalize_text(artist)

    score = 0.0

    title_tokens = _tokens(norm_title)
    candidate_tokens = _tokens(candidate_title)

    # The primary artist is the strongest signal: YouTube uploads are usually
    # titled "Primary - Title", while featured credits are often omitted.
    # Do not dilute the primary match across every featured artist.
    primary_tokens = _tokens(norm_artist)
    feature_tokens = set()
    for name in (artists or [])[1:]:
        feature_tokens |= _tokens(_normalize_text(name))
    credit_tokens = primary_tokens | feature_tokens
    if not credit_tokens:
        credit_tokens = primary_tokens

    if title_tokens:
        overlap = len(title_tokens & candidate_tokens) / len(title_tokens)
        score += 6.0 * overlap

        # Fuzzy fallback for censored/variant titles (e.g. BXXX vs BXXXX,
        # NI**A PLEASE vs Nigga Please) where token overlap is zero/weak.
        if overlap < 1.0:
            sim = _title_similarity(norm_title, candidate_title)
            # Normalization strips punctuation, so "Artist - Title" becomes a
            # flat string. Remove artist tokens to recover the title tail.
            tail_tokens = [tok for tok in candidate_title.split() if tok not in primary_tokens]
            tail = " ".join(tail_tokens).strip() or candidate_title
            tail_sim = _title_similarity(norm_title, tail)
            # Also compare collapsed repeated chars on the tail (BXXX/BXXXX).
            collapsed_tail = _collapse_repeats(tail.replace(" ", ""))
            collapsed_title = _collapse_repeats(norm_title.replace(" ", ""))
            collapsed_match = collapsed_tail == collapsed_title and bool(collapsed_title)
            best_sim = max(sim, tail_sim, 0.95 if collapsed_match else 0.0)
            if best_sim >= 0.88:
                score += 5.5 * best_sim
            elif best_sim >= 0.75:
                score += 2.5 * best_sim

        # Reward an exact title, or the title at the start of the part that
        # follows the artist prefix ("Artist - Title ...").
        if norm_title and norm_title == candidate_title:
            score += 4.0
        else:
            tail = candidate_title
            for separator in (" - ", " – ", " — ", " | "):
                if separator in candidate_title:
                    tail = candidate_title.split(separator, 1)[1].strip()
                    break
            if norm_title and tail.startswith(norm_title):
                score += 3.0
            elif norm_title and norm_title in candidate_title:
                score += 1.0

        # Penalize unrelated words around a short title. This is what stops
        # "Bolsa da Jacquemus" from beating "JACQUEMUS".
        extra = candidate_tokens - title_tokens - credit_tokens
        if extra and overlap >= 1.0:
            score -= min(3.5, 0.7 * len(extra))
        elif extra:
            # Only penalize extra words when we have no strong fuzzy title match.
            sim = _title_similarity(norm_title, candidate_title)
            if sim < 0.88:
                score -= min(3.5, 0.7 * len(extra))

    uploader_tokens = _tokens(uploader)
    haystack = candidate_tokens | uploader_tokens
    if primary_tokens:
        # Full credit for the primary artist when present in the upload title
        # or channel. A partial overlap still counts proportionally.
        score += 5.0 * len(primary_tokens & haystack) / len(primary_tokens)
        # Strong bonus when the uploader *is* the primary artist (official channel).
        if primary_tokens <= uploader_tokens:
            score += 3.0
    if feature_tokens:
        # Features are a bonus only: many official uploads omit the long list
        # of featured artists, so their absence must not sink a correct match.
        score += 1.5 * len(feature_tokens & haystack) / len(feature_tokens)

    candidate_duration = entry.get("duration")
    if duration_ms and candidate_duration:
        diff = abs(float(candidate_duration) - duration_ms / 1000.0)
        if diff <= 3:
            score += 5.0
        elif diff <= 6:
            score += 3.5
        elif diff <= 12:
            score += 1.5
        else:
            score -= min(6.0, diff / 20.0)

    if "topic" in uploader:
        score += 3.5
    if "vevo" in uploader:
        score += 2.0
    if entry.get("channel_is_verified"):
        score += 1.0

    for keyword in _BAD_KEYWORDS:
        if keyword in candidate_title and keyword not in norm_title:
            score -= 4.0 if keyword in {"cover", "karaoke", "remix", "nightcore", "mashup"} else 2.5

    # Lyric videos are usually the correct audio, but an official upload is
    # preferable when both are available.
    for keyword in _LYRICS_KEYWORDS:
        if keyword in candidate_title and keyword not in norm_title:
            score -= 1.5

    return score


def _search_candidates(query, limit=10):
    """Return up to ``limit`` YouTube search results as parsed JSON entries."""
    cmd = [
        "yt-dlp",
        f"ytsearch{limit}:{query}",
        "--dump-json",
        "--flat-playlist",
        "--skip-download",
        "--no-warnings",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        print(f"Warning: candidate search timed out for '{query}'")
        return []

    entries = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries


def _build_search_queries(title, artist, album=""):
    """Build several query phrasings; the plain "Artist - Title" works best."""
    # YouTube search returns no results for queries containing apostrophes
    # (e.g. "Dou Block'O"). Strip them from the query text only; scoring still
    # uses the original Spotify title.
    def _query_text(value, drop_stopwords=False):
        text = str(value or "")
        # Normalize stylized chars for search (YouTube search handles plain
        # letters better than symbols like $ in "$iara").
        text = text.replace("$", "s").replace("@", "a").replace("!", "i")
        text = re.sub(r"['’`]+", " ", text).strip()
        if drop_stopwords:
            # "Trono Oficial" is published on YouTube as "Trono"; keeping the
            # suffix pushes the real upload out of the search results.
            text = " ".join(
                word for word in _normalize_text(text).split()
                if word not in _STOPWORDS and len(word) > 1
            )
        return text

    title = _query_text(title)
    artist = _query_text(artist, drop_stopwords=True)
    album = _query_text(album)
    base = f"{artist} - {title}" if artist else title
    queries = [base]

    if artist:
        if album:
            queries.append(f"{artist} {title} {album}")
            # Broad fallback: some titles are censored/variant on YouTube
            # (e.g. Spotify "BXXX" -> YouTube "BXXXX"), so searching the
            # artist+album and scoring candidates finds the right upload.
            queries.append(f"{artist} {album}")
        queries.append(f"{artist} {title}")
        queries.append(f"{title} {artist}")
    elif album:
        queries.append(f"{title} {album}")

    if PREFER_VIDEO:
        queries.insert(0, f"{base} official video")
    else:
        queries.append(f"{base} audio")

    ordered = []
    seen = set()
    for query in queries:
        key = query.strip().lower()
        if key and key not in seen:
            seen.add(key)
            ordered.append(query)
    return ordered


def _find_best_candidate(title, artist, duration_ms, album="", artists=None):
    """Search several query variants and return the highest scoring match."""
    best_score = None
    best_entry = None
    seen = set()

    queries = _build_search_queries(title, artist, album)
    broad_album_query = f"{_normalize_text(artist)} {_normalize_text(album)}".strip().lower() if (artist and album) else ""
    for query in queries:
        limit = 12
        # Broader artist+album fallback needs more results because the
        # censored/variant title may appear lower in the list.
        if broad_album_query and query.strip().lower() == broad_album_query:
            limit = 20
        entries = _search_candidates(query, limit=limit)
        for entry in entries:
            key = entry.get("id") or entry.get("webpage_url") or entry.get("title")
            if key in seen:
                continue
            seen.add(key)

            score = _score_candidate(entry, title, artist, duration_ms, artists=artists)
            if best_score is None or score > best_score:
                best_score = score
                best_entry = entry

        if best_score is not None and best_score >= HIGH_CONFIDENCE_SCORE:
            break

    return best_score, best_entry


def _public_job(job):
    public = {
        "job_id": job["job_id"],
        "status": job["status"],
        "playlist": job["playlist"],
        "total": job["total"],
        "completed": job["completed"],
        "failed": job["failed"],
        "current": job["current"],
        "output_dir": job.get("output_dir"),
        "message": job.get("message", ""),
        "failures": job["failures"][:MAX_FAILURES_IN_STATUS],
    }
    if len(job["failures"]) > MAX_FAILURES_IN_STATUS:
        public["failure_count_truncated"] = len(job["failures"]) - MAX_FAILURES_IN_STATUS
    return public


def get_playlist_job(job_id):
    with JOBS_LOCK:
        job = PLAYLIST_JOBS.get(job_id)
        return _public_job(job) if job else None


def _first_real_name(values):
    for value in values or []:
        text = str(value or "").strip()
        if text and not _is_placeholder_name(text):
            return text
    return ""


def _resolve_album_identity(tracks, fallback_title=""):
    """Resolve ``(album_artist, album_title)`` for an album download.

    The extension sometimes cannot read the album GraphQL payload and falls
    back to the bare Spotify id, which used to become the folder and TALB
    value. Deezer then iTunes fill the real names in.
    """
    title = ""
    artist = ""
    for track in tracks:
        if not title:
            title = _first_real_name([track.get("album")])
        if not artist:
            artist = _first_real_name([track.get("album_artist")])
            if not artist:
                album_artists = track.get("album_artists")
                if isinstance(album_artists, str):
                    album_artists = [album_artists]
                artist = _first_real_name(album_artists or [])
    if not title:
        title = _first_real_name([fallback_title])

    if not title or not artist:
        for track in tracks[:3]:
            song_title = str(track.get("title") or "").strip()
            if not song_title:
                continue
            album_hint = "" if _is_placeholder_name(track.get("album")) else track.get("album", "")
            try:
                deezer = _deezer_lookup(
                    song_title,
                    track.get("artist", ""),
                    album_hint,
                    str(track.get("isrc") or ""),
                    track.get("duration_ms"),
                )
            except Exception as e:
                print(f"Warning: album identity lookup failed for '{song_title}': {e}")
                deezer = {}
            if deezer.get("album"):
                title = title or deezer["album"]
                artist = artist or deezer.get("album_artist") or ""
            if title and artist:
                break

    if not artist:
        # Last resort: the first track artist, which is correct for the
        # overwhelming majority of single-artist albums.
        artist = _first_real_name(
            [_primary_artist(track.get("artist", "")) for track in tracks]
        )

    return artist, title


def create_playlist_job(playlist, tracks, kind=None):
    global PLAYLIST_WORKER_STARTED

    job_id = uuid.uuid4().hex
    kind = kind or playlist.get("kind") or ""
    playlist_name = playlist.get("name") or playlist.get("uri") or job_id
    if kind == "album":
        album_artist, album_title = _resolve_album_identity(
            tracks, playlist.get("name") or ""
        )
        if album_title:
            if album_artist and not album_title.casefold().startswith(
                album_artist.casefold()
            ):
                playlist_name = f"{album_artist} - {album_title}"
            else:
                playlist_name = album_title
        else:
            playlist_name = str(playlist_name or "").strip() or job_id

        # Keep the track tags consistent with the folder, replacing the
        # id-based placeholder the extension may have sent.
        for track in tracks:
            if album_title and _is_placeholder_name(track.get("album")):
                track["album"] = album_title
            if album_artist and _is_placeholder_name(track.get("album_artist")):
                track["album_artist"] = album_artist
                if not _as_text_list(track.get("album_artists")):
                    track["album_artists"] = [album_artist]
    output_dir = os.path.join(DOWNLOAD_DIR, safe_path_segment(playlist_name, job_id))
    job = {
        "job_id": job_id,
        "kind": kind,
        "status": "queued",
        "playlist": {
            "uri": playlist.get("uri", ""),
            "name": playlist_name if kind == "album" else playlist.get("name", ""),
        },
        "tracks": tracks,
        "total": len(tracks),
        "completed": 0,
        "failed": 0,
        "current": None,
        "output_dir": output_dir,
        "message": "Queued",
        "failures": [],
    }

    with JOBS_LOCK:
        PLAYLIST_JOBS[job_id] = job

    with QUEUE_CONDITION:
        PLAYLIST_QUEUE.append(job_id)
        if not PLAYLIST_WORKER_STARTED:
            worker = threading.Thread(target=playlist_worker, daemon=True)
            worker.start()
            PLAYLIST_WORKER_STARTED = True
        QUEUE_CONDITION.notify()

    return _public_job(job)


def update_playlist_job(job_id, **updates):
    with JOBS_LOCK:
        job = PLAYLIST_JOBS.get(job_id)
        if not job:
            return
        job.update(updates)


def append_playlist_failure(job_id, failure):
    with JOBS_LOCK:
        job = PLAYLIST_JOBS.get(job_id)
        if not job:
            return
        job["failures"].append(failure)
        job["failed"] += 1


def increment_playlist_completed(job_id):
    with JOBS_LOCK:
        job = PLAYLIST_JOBS.get(job_id)
        if job:
            job["completed"] += 1


def get_output_lock(lock_key):
    with OUTPUT_LOCKS_LOCK:
        lock = OUTPUT_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.Lock()
            OUTPUT_LOCKS[lock_key] = lock
        return lock


def get_art_url_lock(art_url):
    with ART_CACHE_LOCK:
        lock = ART_URL_LOCKS.get(art_url)
        if lock is None:
            lock = threading.Lock()
            ART_URL_LOCKS[art_url] = lock
        return lock


def get_cached_album_art(art_url):
    with ART_CACHE_LOCK:
        cover_data = ART_CACHE.get(art_url)
        if cover_data is not None:
            return cover_data

    lock = get_art_url_lock(art_url)
    with lock:
        with ART_CACHE_LOCK:
            cover_data = ART_CACHE.get(art_url)
            if cover_data is not None:
                return cover_data

        request = Request(art_url, headers=SPOTIFY_EMBED_HEADERS)
        with urlopen(request, timeout=30) as response:
            cover_data = response.read()

        with ART_CACHE_LOCK:
            ART_CACHE[art_url] = cover_data
        return cover_data


def _spotify_track_id(metadata):
    """Extract a Spotify track id from the metadata sent by the extension."""
    for key in ("spotify_url", "spotify_uri", "uri"):
        value = metadata.get(key)
        if not value:
            continue
        match = re.search(r"track[:/]([A-Za-z0-9]{10,})", str(value))
        if match:
            return match.group(1)
    return ""


def _fetch_spotify_embed(track_id):
    """Read the public Spotify embed payload for a track (no auth needed)."""
    url = f"https://open.spotify.com/embed/track/{track_id}"
    request = Request(url, headers=SPOTIFY_EMBED_HEADERS)
    with urlopen(request, timeout=15) as response:
        html = response.read().decode("utf-8", "replace")

    match = re.search(
        r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
        html,
        re.S,
    )
    if not match:
        return {}

    data = json.loads(match.group(1))
    return (
        data.get("props", {})
        .get("pageProps", {})
        .get("state", {})
        .get("data", {})
        .get("entity", {})
    ) or {}


def _fetch_spotify_thumbnail(track_id):
    """Fetch the cover thumbnail from Spotify's public oEmbed endpoint."""
    url = f"https://open.spotify.com/oembed?url=https://open.spotify.com/track/{track_id}"
    request = Request(url, headers=SPOTIFY_EMBED_HEADERS)
    with urlopen(request, timeout=15) as response:
        data = json.loads(response.read().decode("utf-8", "replace"))
    return data.get("thumbnail_url") or ""


def _get_spotify_track_info(track_id):
    """Return cached public metadata for a Spotify track id."""
    with SPOTIFY_META_LOCK:
        cached = SPOTIFY_META_CACHE.get(track_id)
        if cached is not None:
            return cached

    info = {}
    try:
        entity = _fetch_spotify_embed(track_id)
    except Exception as e:
        print(f"Warning: Spotify embed lookup failed for {track_id}: {e}")
        entity = {}

    if entity:
        release = entity.get("releaseDate")
        if isinstance(release, dict):
            release_date = release.get("isoString") or release.get("iso8601") or ""
        else:
            release_date = release or ""

        artists = [
            artist.get("name")
            for artist in entity.get("artists") or []
            if artist.get("name")
        ]

        info = {
            "title": entity.get("name") or entity.get("title") or "",
            "artists": artists,
            "date": str(release_date)[:10] if release_date else "",
            "year": str(release_date)[:4] if release_date else "",
            "duration_ms": entity.get("duration"),
            "explicit": entity.get("isExplicit"),
        }

        try:
            info["art_url"] = _fetch_spotify_thumbnail(track_id)
        except Exception as e:
            print(f"Warning: Spotify thumbnail lookup failed for {track_id}: {e}")

    with SPOTIFY_META_LOCK:
        SPOTIFY_META_CACHE[track_id] = info
    return info


def _as_text_list(value):
    """Normalize a value into a de-duplicated list of non-empty strings."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        raw = list(value)
    else:
        raw = [value]
    result = []
    seen = set()
    for item in raw:
        text = str(item or "").strip()
        if not text:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
    return result


def _split_artists(value):
    """Split a credit string such as 'A, B & C feat. D' into names."""
    if not value:
        return []
    parts = re.split(r"\s*(?:,|;|&|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b)\s*", str(value), flags=re.I)
    return _as_text_list(parts)


def _primary_artist(value):
    """Return the first credited artist, used for API searches."""
    names = _split_artists(value)
    return names[0] if names else str(value or "").strip()


def _http_json(url, timeout=20, headers=None):
    request = Request(url, headers=headers or HTTP_HEADERS)
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def _similarity(target, candidate):
    """Fraction of target tokens found in the candidate (0..1)."""
    target_tokens = _tokens(_normalize_text(target))
    candidate_tokens = _tokens(_normalize_text(candidate))
    if not target_tokens or not candidate_tokens:
        return 0.0
    return len(target_tokens & candidate_tokens) / len(target_tokens)


def _deezer_request(path, **params):
    url = "https://api.deezer.com/" + path
    if params:
        url += "?" + urlencode(params)
    data = _http_json(url, timeout=15, headers=HTTP_HEADERS)
    if isinstance(data, dict) and data.get("error"):
        return None
    return data


def _score_deezer_candidate(item, title, artist, album, duration_ms):
    title_score = _similarity(title, item.get("title"))
    artist_score = _similarity(artist, (item.get("artist") or {}).get("name"))
    score = 5.0 * title_score + 4.0 * artist_score

    album_title = (item.get("album") or {}).get("title", "")
    if album:
        score += 2.0 * _similarity(album, album_title)

    if duration_ms and item.get("duration"):
        diff = abs(float(item["duration"]) - float(duration_ms) / 1000.0)
        if diff <= 3:
            score += 3.0
        elif diff <= 8:
            score += 1.5
        elif diff > 30:
            score -= 3.0

    lowered = (item.get("title") or "").casefold()
    for keyword in ("karaoke", "cover", "instrumental", "remix", "live"):
        if keyword in lowered and keyword not in str(title or "").casefold():
            score -= 2.5
    return score


def _deezer_lookup(title, artist, album="", isrc="", duration_ms=None):
    """Find a Deezer track and return rich album/credits metadata.

    Deezer exposes the label, genre, full contributor list and a 1000x1000
    cover, none of which the public Spotify endpoints provide.
    """
    if not title and not artist:
        return {}

    track = None
    if isrc:
        try:
            track = _deezer_request(f"track/isrc:{quote(isrc, safe='')}")
        except Exception:
            track = None

    if not track:
        search_artist = _primary_artist(artist)
        queries = []
        if search_artist and title:
            queries.append(f"{search_artist} {title}")
            if album:
                queries.append(f"{search_artist} {title} {album}")
        else:
            queries.append(title or search_artist)

        best = None
        best_score = 0.0
        seen = set()
        for query in queries:
            data = _deezer_request("search", q=query, limit=10)
            for item in (data or {}).get("data", []):
                track_id = item.get("id")
                if not track_id or track_id in seen:
                    continue
                seen.add(track_id)
                score = _score_deezer_candidate(item, title, search_artist, album, duration_ms)
                if score > best_score:
                    best_score, best = score, item
            if best_score >= 9.0:
                break

        if best and best_score >= 6.5:
            track = best

    if not track:
        return {}

    track_id = track.get("id")
    details = _deezer_request(f"track/{track_id}") or track
    album_id = (details.get("album") or {}).get("id")
    album_data = _deezer_request(f"album/{album_id}") if album_id else {}

    contributors = []
    for contributor in details.get("contributors") or []:
        role = str(contributor.get("role") or "").strip().lower()
        if role in ("", "main", "featured", "artist"):
            name = contributor.get("name")
            if name:
                contributors.append(name)

    album_artists = []
    for contributor in (album_data or {}).get("contributors") or []:
        role = str(contributor.get("role") or "").strip().lower()
        if role in ("", "main", "artist"):
            name = contributor.get("name")
            if name:
                album_artists.append(name)

    genres = [
        genre.get("name")
        for genre in ((album_data or {}).get("genres") or {}).get("data", [])
        if genre.get("name")
    ]

    album_title = (details.get("album") or {}).get("title") or ""
    album_match = True
    if album and album_title:
        album_match = _similarity(album, album_title) >= 0.5

    release_date = details.get("release_date") or (album_data or {}).get("release_date") or ""
    bpm = details.get("bpm")
    if not bpm or float(bpm) <= 0:
        bpm = ""

    # Deezer does not expose nb_discs; derive it from the album track list.
    album_tracks = ((album_data or {}).get("tracks") or {}).get("data") or []
    disc_numbers = [
        int(item["disk_number"])
        for item in album_tracks
        if item.get("disk_number") not in (None, "")
    ]
    if album_data and album_data.get("nb_discs"):
        total_discs = album_data["nb_discs"]
    elif disc_numbers:
        total_discs = max(disc_numbers)
    elif details.get("disk_number"):
        total_discs = 1
    else:
        total_discs = None

    return {
        "album": album_title,
        "album_match": album_match,
        "album_artist": (album_artists[0] if album_artists else ""),
        "album_artists": _as_text_list(album_artists),
        "artists": _as_text_list(contributors),
        "genre": _as_text_list(genres),
        "label": (album_data or {}).get("label") or "",
        "cover_url": (album_data or {}).get("cover_xl") or (album_data or {}).get("cover_big") or "",
        "isrc": details.get("isrc") or isrc,
        "track_number": details.get("track_position"),
        "total_tracks": (album_data or {}).get("nb_tracks"),
        "disc_number": details.get("disk_number"),
        "total_discs": total_discs,
        "date": str(release_date)[:10] if release_date else "",
        "bpm": bpm,
        "explicit": details.get("explicit_lyrics"),
        "duration_ms": int(details["duration"]) * 1000 if details.get("duration") else None,
    }


def _score_itunes_candidate(item, title, artist, album, duration_ms):
    score = 5.0 * _similarity(title, item.get("trackName"))
    score += 4.0 * _similarity(artist, item.get("artistName"))
    if album:
        score += 2.0 * _similarity(album, item.get("collectionName"))
    if duration_ms and item.get("trackTimeMillis"):
        diff = abs(float(item["trackTimeMillis"]) - float(duration_ms)) / 1000.0
        if diff <= 3:
            score += 3.0
        elif diff <= 8:
            score += 1.5
        elif diff > 30:
            score -= 3.0
    return score


def _itunes_lookup(title, artist, album="", duration_ms=None):
    """Fallback metadata source (genre and square 1000x1000 artwork)."""
    search_artist = _primary_artist(artist)
    term = " ".join(part for part in (search_artist, title, album) if part).strip()
    if not term:
        return {}

    url = "https://itunes.apple.com/search?" + urlencode(
        {"term": term, "entity": "song", "limit": 10, "country": "US"}
    )
    data = _http_json(url, timeout=20, headers=HTTP_HEADERS)

    best = None
    best_score = 0.0
    for item in data.get("results") or []:
        score = _score_itunes_candidate(item, title, search_artist, album, duration_ms)
        if score > best_score:
            best_score, best = score, item

    if not best or best_score < 6.5:
        return {}

    art_url = best.get("artworkUrl100") or ""
    if art_url:
        art_url = re.sub(r"/\d+x\d+bb\.(jpg|png)$", r"/1000x1000bb.\1", art_url)
        if not re.search(r"/1000x1000bb\.", art_url):
            art_url = art_url.replace("/100x100bb.", "/1000x1000bb.")

    album_title = best.get("collectionName") or ""
    album_match = True
    if album and album_title:
        album_match = _similarity(album, album_title) >= 0.5

    release_date = best.get("releaseDate") or ""
    return {
        "album": album_title,
        "album_match": album_match,
        "album_artist": best.get("artistName") or "",
        "album_artists": _as_text_list(best.get("artistName")),
        "artists": _as_text_list(best.get("artistName")),
        "genre": _as_text_list(best.get("primaryGenreName")),
        "cover_url": art_url,
        "track_number": best.get("trackNumber"),
        "total_tracks": best.get("trackCount"),
        "disc_number": best.get("discNumber"),
        "total_discs": best.get("discCount"),
        "date": str(release_date)[:10] if release_date else "",
        "duration_ms": best.get("trackTimeMillis"),
        "explicit": best.get("collectionExplicitness") == "explicit"
        or best.get("trackExplicitness") == "explicit",
    }


def _itunes_album_copyright(album, artist):
    """Return the album copyright line reported by the iTunes catalogue.

    iTunes is the only free source used here that exposes a real
    ``copyright`` value (Deezer and MusicBrainz do not).
    """
    album = str(album or "").strip()
    search_artist = _primary_artist(artist)
    if not album:
        return ""

    cache_key = ("copyright", _normalize_text(album), _normalize_text(search_artist))
    with RICH_CACHE_LOCK:
        if cache_key in RICH_CACHE:
            return RICH_CACHE[cache_key]

    term = " ".join(part for part in (search_artist, album) if part).strip()
    url = "https://itunes.apple.com/search?" + urlencode(
        {"term": term, "entity": "album", "limit": 10, "country": "US"}
    )

    copyright_text = ""
    failed = False
    try:
        data = _http_json(url, timeout=20, headers=HTTP_HEADERS)
        best = None
        best_score = 0.0
        for item in data.get("results") or []:
            name_score = _similarity(album, item.get("collectionName"))
            if name_score < 0.6:
                continue
            score = 3.0 * name_score
            if search_artist:
                score += 1.5 * _similarity(search_artist, item.get("artistName"))
            if score > best_score:
                best_score, best = score, item
        if best:
            copyright_text = str(best.get("copyright") or "").strip()
    except Exception as e:
        failed = True
        print(f"Warning: iTunes copyright lookup failed for '{album}': {e}")

    if not failed:
        with RICH_CACHE_LOCK:
            RICH_CACHE[cache_key] = copyright_text
    return copyright_text


def _musicbrainz_request(path, params):
    """Rate-limited (1 req/s) MusicBrainz request with a descriptive UA."""
    global MUSICBRAINZ_LAST_REQUEST

    url = "https://musicbrainz.org/ws/2/" + path
    if params:
        url += "?" + urlencode(params)

    with MUSICBRAINZ_LOCK:
        elapsed = time.time() - MUSICBRAINZ_LAST_REQUEST
        if elapsed < 1.2:
            time.sleep(1.2 - elapsed)
        try:
            for attempt in range(3):
                try:
                    return _http_json(url, timeout=20, headers=MUSICBRAINZ_HEADERS)
                except HTTPError as e:
                    if e.code in (429, 503) and attempt < 2:
                        time.sleep(2.0 * (attempt + 1))
                        continue
                    raise
        finally:
            MUSICBRAINZ_LAST_REQUEST = time.time()


def _musicbrainz_composers(title, artist, album="", duration_ms=None):
    """Return composer/writer credits from MusicBrainz when available."""
    search_artist = _primary_artist(artist)
    if not title or not search_artist:
        return []

    cache_key = (
        "composers",
        _normalize_text(title),
        _normalize_text(search_artist),
        _normalize_text(album),
    )
    with RICH_CACHE_LOCK:
        if cache_key in RICH_CACHE:
            return list(RICH_CACHE[cache_key])

    composers = []
    failed = False
    try:
        # Do not add a `release:` filter here: MusicBrainz frequently returns
        # 503 for that combined query, even for well-known tracks.
        query = f'artist:"{search_artist}" AND recording:"{title}"'
        data = _musicbrainz_request(
            "recording/", {"query": query, "fmt": "json", "limit": 5}
        )
        recording = None
        ranked = []
        for candidate in data.get("recordings") or []:
            similarity = _similarity(title, candidate.get("title"))
            if similarity < 0.8:
                continue
            length_ms = candidate.get("length") or 0
            delta = (
                abs(length_ms / 1000.0 - duration_ms / 1000.0)
                if length_ms and duration_ms
                else 999.0
            )
            ranked.append((similarity, -delta, candidate))
        # Prefer the recording that matches both the title and the duration;
        # compilations often list a longer "album version" first.
        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)

        for _, _, recording in ranked[:3]:
            detail = _musicbrainz_request(
                f"recording/{recording['id']}",
                {"inc": "work-rels", "fmt": "json"},
            )
            for relation in detail.get("relations") or []:
                work = relation.get("work")
                if not work:
                    continue
                work_data = _musicbrainz_request(
                    f"work/{work['id']}", {"inc": "artist-rels", "fmt": "json"}
                )
                names = []
                for work_relation in work_data.get("relations") or []:
                    relation_type = str(work_relation.get("type") or "").lower()
                    if relation_type in ("composer", "writer", "lyricist"):
                        name = (work_relation.get("artist") or {}).get("name")
                        if name:
                            names.append(name)
                if names:
                    composers = _as_text_list(names)
                    break
            if composers:
                break
    except Exception as e:
        failed = True
        print(f"Warning: MusicBrainz lookup failed for '{title}': {e}")

    # Never negative-cache a transient failure: a 503 would otherwise hide the
    # composer credits for the whole life of the service process.
    if not failed:
        with RICH_CACHE_LOCK:
            RICH_CACHE[cache_key] = list(composers)
    return composers


def _strip_synced_lyrics(text):
    lines = []
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if re.match(r"^\[[a-zA-Z#]+:.*\]$", stripped):
            continue
        stripped = re.sub(r"\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\]", "", stripped).strip()
        if stripped:
            lines.append(stripped)
    return "\n".join(lines)


def _genius_clean_lyrics(text):
    lines = []
    for raw in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip()
        if not line:
            if lines and lines[-1] != "":
                lines.append("")
            continue
        # Genius section markers like [Chorus], [Verso 1]
        if re.match(r"^\[.*\]$", line):
            lines.append(line)
            continue
        lines.append(line)
    # trim leading/trailing blanks
    while lines and lines[-1] == "":
        lines.pop()
    while lines and lines[0] == "":
        lines.pop(0)
    return "\n".join(lines)


def _genius_lyrics(title, artist, album="", duration_ms=None):
    """Fetch plain lyrics from Genius (public search + page scrape, no API key)."""
    search_artist = _primary_artist(artist)
    if not title:
        return ""

    cache_key = (
        "genius_lyrics",
        _normalize_text(title),
        _normalize_text(search_artist),
        _normalize_text(album),
    )
    with RICH_CACHE_LOCK:
        if cache_key in RICH_CACHE:
            return RICH_CACHE[cache_key]

    lyrics = ""
    try:
        query = f"{search_artist} {title}".strip()
        search_url = "https://genius.com/api/search/multi?" + urlencode({"q": query, "per_page": 5})
        data = _http_json(search_url, timeout=15, headers=GENIUS_HEADERS)
        sections = ((data or {}).get("response") or {}).get("sections") or []
        hits = []
        for section in sections:
            if section.get("type") in ("song", "top_hit"):
                hits.extend(section.get("hits") or [])
        if not hits:
            # older shape
            hits = (((data or {}).get("response") or {}).get("hits") or [])

        best = None
        best_score = 0.0
        for hit in hits:
            result = hit.get("result") or hit
            if not isinstance(result, dict):
                continue
            r_title = result.get("title") or result.get("full_title") or ""
            r_artist = ((result.get("primary_artist") or {}).get("name") or result.get("artist_names") or "")
            # skip obvious non-song pages
            url = result.get("url") or ""
            if "genius.com/" not in url:
                continue
            score = _similarity(title, r_title) + 0.9 * _similarity(search_artist, r_artist)
            # penalize translations/live versions when looking for original
            low = (r_title + " " + url).lower()
            if "translation" in low or "tradu" in low:
                score -= 0.4
            if score > best_score:
                best_score, best = score, result

        if best and best_score >= 1.1:
            page_url = best.get("url")
            if page_url:
                req = Request(page_url, headers=GENIUS_HEADERS)
                with urlopen(req, timeout=20) as response:
                    html = response.read().decode("utf-8", errors="replace")
                # Genius renders lyrics in data-lyrics-container divs
                containers = re.findall(
                    r'<div[^>]+data-lyrics-container="true"[^>]*>(.*?)</div>',
                    html,
                    flags=re.DOTALL | re.IGNORECASE,
                )
                if containers:
                    parts = []
                    for block in containers:
                        block = re.sub(r'<br\s*/?>', '\n', block, flags=re.IGNORECASE)
                        # section headers are often in <a> or <span> tags
                        block = re.sub(r'<[^>]+>', '', block)
                        block = (
                            block.replace("&amp;", "&")
                            .replace("&quot;", '"')
                            .replace("&#x27;", "'")
                            .replace("&#39;", "'")
                            .replace("&lt;", "<")
                            .replace("&gt;", ">")
                            .replace("&nbsp;", " ")
                        )
                        parts.append(block)
                    lyrics = _genius_clean_lyrics("\n".join(parts))
                # fallback: older Lyrics__Container class
                if not lyrics:
                    containers = re.findall(
                        r'<div class="[^"]*Lyrics__Container[^"]*"[^>]*>(.*?)</div>',
                        html,
                        flags=re.DOTALL | re.IGNORECASE,
                    )
                    if containers:
                        parts = []
                        for block in containers:
                            block = re.sub(r'<br\s*/?>', '\n', block, flags=re.IGNORECASE)
                            block = re.sub(r'<[^>]+>', '', block)
                            block = block.replace("&amp;", "&").replace("&#x27;", "'").replace("&quot;", '"').replace("&#39;", "'").replace("&lt;", "<").replace("&gt;", ">").replace("&nbsp;", " ")
                            parts.append(block)
                        lyrics = _genius_clean_lyrics("\n".join(parts))
    except Exception as e:
        print(f"Warning: Genius lookup failed for '{title}': {e}")
        lyrics = ""

    with RICH_CACHE_LOCK:
        RICH_CACHE[cache_key] = lyrics
    return lyrics


def _lrclib_lyrics(title, artist, album="", duration_ms=None):
    """Fetch plain lyrics from LRCLIB (no API key required)."""
    search_artist = _primary_artist(artist)
    if not title:
        return ""

    cache_key = (
        "lyrics",
        _normalize_text(title),
        _normalize_text(search_artist),
        _normalize_text(album),
    )
    with RICH_CACHE_LOCK:
        if cache_key in RICH_CACHE:
            return RICH_CACHE[cache_key]

    lyrics = ""
    try:
        params = {"track_name": title, "artist_name": search_artist}
        if album:
            params["album_name"] = album
        if duration_ms:
            params["duration"] = int(round(float(duration_ms) / 1000.0))
        data = _http_json(
            "https://lrclib.net/api/get?" + urlencode(params),
            timeout=15,
            headers=LRCLIB_HEADERS,
        )
        if not data.get("instrumental"):
            lyrics = (data.get("plainLyrics") or "").strip()
            if not lyrics and data.get("syncedLyrics"):
                lyrics = _strip_synced_lyrics(data["syncedLyrics"])
    except Exception:
        lyrics = ""

    if not lyrics:
        try:
            data = _http_json(
                "https://lrclib.net/api/search?"
                + urlencode({"track_name": title, "artist_name": search_artist}),
                timeout=15,
                headers=LRCLIB_HEADERS,
            )
            best = None
            best_score = 0.0
            for item in data or []:
                if item.get("instrumental"):
                    continue
                score = _similarity(title, item.get("trackName"))
                score += _similarity(search_artist, item.get("artistName"))
                if album:
                    score += 0.5 * _similarity(album, item.get("albumName"))
                if duration_ms and item.get("duration"):
                    diff = abs(float(item["duration"]) - float(duration_ms) / 1000.0)
                    if diff <= 3:
                        score += 0.5
                    elif diff > 15:
                        score -= 0.5
                if score > best_score:
                    best_score, best = score, item
            if best and best_score >= 1.2:
                lyrics = (best.get("plainLyrics") or "").strip()
                if not lyrics and best.get("syncedLyrics"):
                    lyrics = _strip_synced_lyrics(best["syncedLyrics"])
        except Exception as e:
            print(f"Warning: LRCLIB lookup failed for '{title}': {e}")

    with RICH_CACHE_LOCK:
        RICH_CACHE[cache_key] = lyrics
    return lyrics


def _upgrade_spotify_art(url):
    """Ask Spotify's CDN for the 640px variant instead of the 300px one."""
    if not url:
        return url
    return url.replace("ab67616d00001e02", "ab67616d0000b273")


def enrich_metadata(metadata):
    """Fill missing metadata and add credits, lyrics and high-res artwork.

    The extension supplies Spotify's authoritative identifiers, while Deezer,
    iTunes, MusicBrainz and LRCLIB provide the extra fields Spotify's public
    endpoints do not expose (genre, label, composers, lyrics, 1000x1000 art).
    """
    if not isinstance(metadata, dict):
        return metadata

    enriched = dict(metadata)

    title = str(enriched.get("title") or "").strip()
    artist = str(enriched.get("artist") or "").strip()
    artists = _as_text_list(enriched.get("artists"))
    if not artists and artist:
        artists = _split_artists(artist)
    if not artist and artists:
        artist = artists[0]
    album = str(enriched.get("album") or "").strip()
    if _is_placeholder_name(album):
        # The extension falls back to the Spotify album id when GraphQL fails.
        # Drop it so Deezer/iTunes can supply the real title.
        album = ""
        enriched["album"] = ""
    album_artist = str(enriched.get("album_artist") or "").strip()
    if album_artist and _is_placeholder_name(album_artist):
        album_artist = ""
        enriched["album_artist"] = ""
    album_artists = _as_text_list(enriched.get("album_artists"))
    if album_artists and all(_is_placeholder_name(name) for name in album_artists):
        enriched.pop("album_artists", None)
        album_artists = []
    isrc = str(enriched.get("isrc") or "").strip()
    duration_ms = enriched.get("duration_ms")
    # Use the authoritative first artist for API searches; the full credit
    # string stays intact for filenames and tags.
    search_artist = artists[0] if artists else _primary_artist(artist)

    # Public Spotify embed: fills title, artists, date, duration and a cover
    # for standalone tracks that arrive with a minimal payload.
    track_id = _spotify_track_id(enriched)
    spotify_info = _get_spotify_track_info(track_id) if track_id else {}
    if spotify_info:
        if not title and spotify_info.get("title"):
            title = spotify_info["title"]
        if not artists and spotify_info.get("artists"):
            artists = list(spotify_info["artists"])
        if not artist and artists:
            artist = artists[0]
        if not enriched.get("date") and spotify_info.get("date"):
            enriched["date"] = spotify_info["date"]
        if not enriched.get("year") and spotify_info.get("year"):
            enriched["year"] = spotify_info["year"]
        if not enriched.get("duration_ms") and spotify_info.get("duration_ms"):
            enriched["duration_ms"] = spotify_info["duration_ms"]
            duration_ms = enriched["duration_ms"]
        if enriched.get("explicit") is None and spotify_info.get("explicit") is not None:
            enriched["explicit"] = spotify_info["explicit"]

    # Rich catalog data from Deezer.
    deezer = {}
    try:
        deezer = _deezer_lookup(title, search_artist, album, isrc, duration_ms)
    except Exception as e:
        print(f"Warning: Deezer lookup failed for '{title}': {e}")

    # iTunes fallback for genre/artwork when Deezer is missing them.
    itunes = {}
    if not deezer or not deezer.get("cover_url") or not deezer.get("genre"):
        try:
            itunes = _itunes_lookup(title, search_artist, album, duration_ms)
        except Exception as e:
            print(f"Warning: iTunes lookup failed for '{title}': {e}")

    def fill(key, value):
        if value in (None, "", [], {}):
            return
        if enriched.get(key) in (None, "", [], {}):
            enriched[key] = value

    def fill_list(key, value):
        items = _as_text_list(value)
        if not items:
            return
        merged = _as_text_list(enriched.get(key))
        seen = {item.casefold() for item in merged}
        for item in items:
            if item.casefold() not in seen:
                merged.append(item)
                seen.add(item.casefold())
        enriched[key] = merged

    # Album-level fields.
    fill("album", deezer.get("album") or itunes.get("album"))
    fill("album_artist", deezer.get("album_artist") or itunes.get("album_artist"))
    fill(
        "album_artists",
        deezer.get("album_artists")
        or itunes.get("album_artists")
        or _as_text_list(enriched.get("album_artist")),
    )
    fill("track_number", deezer.get("track_number") or itunes.get("track_number"))
    fill("total_tracks", deezer.get("total_tracks") or itunes.get("total_tracks"))
    fill("disc_number", deezer.get("disc_number") or itunes.get("disc_number"))
    fill("total_discs", deezer.get("total_discs") or itunes.get("total_discs"))
    fill("date", deezer.get("date") or itunes.get("date"))
    fill("isrc", deezer.get("isrc"))
    fill("genre", deezer.get("genre") or itunes.get("genre"))
    fill("label", deezer.get("label") or itunes.get("label"))
    fill("bpm", deezer.get("bpm"))
    if not enriched.get("copyright"):
        copyright_text = _itunes_album_copyright(
            enriched.get("album") or album,
            enriched.get("album_artist") or album_artist or search_artist,
        )
        if copyright_text:
            enriched["copyright"] = copyright_text
    if enriched.get("copyright"):
        enriched["copyright"] = _normalize_copyright(enriched["copyright"])
    if enriched.get("explicit") is None:
        fill("explicit", deezer.get("explicit") if deezer else itunes.get("explicit"))
    if not enriched.get("duration_ms"):
        fill("duration_ms", deezer.get("duration_ms") or itunes.get("duration_ms"))

    # Participating artists: keep Spotify's authoritative list first and add
    # the featured contributors Deezer reports.
    fill_list("artists", artists)
    fill_list("artists", deezer.get("artists"))
    fill_list("artists", itunes.get("artists"))
    if not enriched.get("artist"):
        enriched["artist"] = ", ".join(_as_text_list(enriched.get("artists"))) or artist

    # Cover art: prefer a square 1000x1000 image, then Spotify's 640px variant.
    cover = ""
    if deezer.get("cover_url") and deezer.get("album_match", True):
        cover = deezer["cover_url"]
    if not cover and itunes.get("cover_url") and itunes.get("album_match", True):
        cover = itunes["cover_url"]
    if cover:
        enriched["art_url"] = cover
    else:
        enriched["art_url"] = _upgrade_spotify_art(
            enriched.get("art_url") or spotify_info.get("art_url") or ""
        )

    # Composer credits and lyrics, only when not already supplied.
    if not enriched.get("composer"):
        composers = _musicbrainz_composers(title, search_artist, album, duration_ms)
        if composers:
            enriched["composer"] = composers
    if not enriched.get("lyrics"):
        lyrics = _lrclib_lyrics(title, search_artist, album, duration_ms)
        if not lyrics:
            lyrics = _genius_lyrics(title, search_artist, album, duration_ms)
        if lyrics:
            enriched["lyrics"] = lyrics

    return enriched


def playlist_worker():
    while True:
        with QUEUE_CONDITION:
            while not PLAYLIST_QUEUE:
                QUEUE_CONDITION.wait()
            job_id = PLAYLIST_QUEUE.pop(0)

        process_playlist_job(job_id)


def process_playlist_job(job_id):
    with JOBS_LOCK:
        job = PLAYLIST_JOBS.get(job_id)
        if not job:
            return
        tracks = list(job["tracks"])
        output_dir = job["output_dir"]
        kind = job.get("kind") or ""
        playlist_name = job["playlist"].get("name") or job["playlist"].get("uri") or "playlist"
        job["status"] = "running"
        job["message"] = f"Downloading {playlist_name}"

    with ThreadPoolExecutor(max_workers=PLAYLIST_WORKERS) as executor:
        future_tracks = {}
        for index, track in enumerate(tracks, start=1):
            future = executor.submit(process_playlist_track, job_id, track, output_dir, index, len(tracks), kind)
            future_tracks[future] = (index, track)
            if index < len(tracks) and PLAYLIST_DELAY > 0:
                time.sleep(PLAYLIST_DELAY)

        for future in as_completed(future_tracks):
            try:
                future.result()
            except Exception as e:
                index, track = future_tracks[future]
                append_playlist_failure(
                    job_id,
                    {
                        "index": index,
                        "title": track.get("title", "Untitled"),
                        "artist": track.get("artist", ""),
                        "message": "Download failed",
                        "error": str(e),
                    },
                )

    with JOBS_LOCK:
        job = PLAYLIST_JOBS.get(job_id)
        if not job:
            return
        job["status"] = "completed" if job["failed"] == 0 else "completed_with_errors"
        job["current"] = None
        job["message"] = (
            f"Downloaded {job['completed']}/{job['total']} tracks"
            if job["failed"] == 0
            else f"Downloaded {job['completed']}/{job['total']} tracks; {job['failed']} failed"
        )


def process_playlist_track(job_id, track, output_dir, index, total, kind=""):
    title = track.get("title", "Untitled")
    artist = track.get("artist", "")
    update_playlist_job(
        job_id,
        current={"index": index, "title": title, "artist": artist},
        message=f"Downloading {index}/{total}",
    )

    result = DownloadHandler._download_song(track, output_dir, kind, position=index)

    if result.get("success"):
        increment_playlist_completed(job_id)
    else:
        append_playlist_failure(
            job_id,
            {
                "index": index,
                "title": title,
                "artist": artist,
                "message": result.get("message", "Download failed"),
                "error": result.get("error", ""),
            },
        )


def check_dependencies():
    """Check that yt-dlp and ffmpeg are available."""
    missing = []
    checks = {"yt-dlp": ["yt-dlp", "--version"], "ffmpeg": ["ffmpeg", "-version"]}
    for name, cmd in checks.items():
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=10)
            if result.returncode != 0:
                missing.append(name)
        except FileNotFoundError:
            missing.append(name)
    return missing


class DownloadHandler(BaseHTTPRequestHandler):
    """Handle download requests from the Spicetify extension."""

    def _set_headers(self, status=200, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def _json_response(self, status, data):
        self._set_headers(status)
        self.wfile.write(json.dumps(data).encode())

    def do_OPTIONS(self):
        self._set_headers(204)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self._json_response(200, {"status": "ok", "message": "Companion service is running"})
        elif parsed.path == "/download/status":
            job_id = parse_qs(parsed.query).get("job_id", [""])[0]
            if not job_id:
                self._json_response(400, {"status": "error", "message": "Missing job_id"})
                return

            job = get_playlist_job(job_id)
            if not job:
                self._json_response(404, {"status": "error", "message": "Job not found"})
                return

            self._json_response(200, {"success": True, "job": job})
        else:
            self._json_response(404, {"status": "error", "message": "Not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path not in {"/download", "/download/playlist"}:
            self._json_response(404, {"status": "error", "message": "Not found"})
            return

        data = self._read_json_body()
        if data is None:
            return

        if parsed.path == "/download/playlist":
            self._handle_playlist_download(data)
            return

        self._handle_single_download(data)

    def _read_json_body(self):
        content_length = int(self.headers.get("Content-Length", 0))
        post_data = self.rfile.read(content_length)

        try:
            return json.loads(post_data.decode())
        except json.JSONDecodeError:
            self._json_response(400, {"status": "error", "message": "Invalid JSON"})
            return None

    def _handle_single_download(self, data):
        if not data.get("title"):
            self._json_response(400, {"status": "error", "message": "Missing title"})
            return

        try:
            result = self._download_song(data, DOWNLOAD_DIR)
            self._json_response(200 if result["success"] else 500, result)
        except Exception as e:
            self._json_response(500, {"status": "error", "message": str(e)})

    def _handle_playlist_download(self, data):
        playlist = data.get("playlist")
        tracks = data.get("tracks")

        if not isinstance(playlist, dict):
            self._json_response(400, {"status": "error", "message": "Missing playlist"})
            return
        if not isinstance(tracks, list) or not tracks:
            self._json_response(400, {"status": "error", "message": "Missing tracks"})
            return

        valid_tracks = [track for track in tracks if isinstance(track, dict) and track.get("title")]
        if not valid_tracks:
            self._json_response(400, {"status": "error", "message": "No downloadable tracks"})
            return

        try:
            job = create_playlist_job(playlist, valid_tracks, data.get("kind"))
            self._json_response(202, {"success": True, "job_id": job["job_id"], "total": job["total"], "job": job})
        except Exception as e:
            self._json_response(500, {"status": "error", "message": str(e)})

    @staticmethod
    def _download_song(metadata, output_dir, kind="", position=None):
        """Download a song using yt-dlp and embed Spotify metadata."""
        os.makedirs(output_dir, exist_ok=True)
        metadata = enrich_metadata(metadata)

        title = metadata["title"]
        artist = metadata.get("artist", "")

        # Build output filename. Albums use the real Spotify track number,
        # playlists use their sequential position in the collection.
        safe_artist = safe_path_segment(artist, "")
        safe_title = safe_path_segment(title, "Untitled")
        number = None
        if kind == "album":
            number = metadata.get("track_number")
            if number in (None, "") and position is not None:
                number = position
        elif kind == "playlist":
            number = position

        prefix = ""
        if number not in (None, ""):
            try:
                number = int(number)
            except (TypeError, ValueError):
                pass
            prefix = f"{number}. "
        filename = f"{prefix}{safe_artist} - {safe_title}" if safe_artist else f"{prefix}{safe_title}"
        lock_key = str(Path(output_dir).resolve() / filename)

        with get_output_lock(lock_key):
            return DownloadHandler._download_song_unlocked(metadata, output_dir, filename)

    @staticmethod
    def _download_song_unlocked(metadata, output_dir, filename):
        title = metadata["title"]
        artist = metadata.get("artist", "")
        album = metadata.get("album", "")
        output_template = os.path.join(output_dir, f"{filename}.%(ext)s")

        # Search using the primary artist; long featured-artist credit strings
        # make the YouTube query and the confidence score unnecessarily noisy.
        artists = _as_text_list(metadata.get("artists"))
        search_artist = artists[0] if artists else _primary_artist(artist)

        # Search several query phrasings and pick the best match. If no
        # candidate is confident enough, refuse instead of saving the wrong song.
        duration_ms = metadata.get("duration_ms")
        try:
            best_score, chosen = _find_best_candidate(
                title, search_artist, duration_ms, album, artists=artists
            )
        except Exception as e:
            print(f"Warning: candidate search failed for '{title}': {e}")
            best_score, chosen = None, None

        if not chosen or best_score is None or best_score < MIN_MATCH_SCORE:
            return {
                "success": False,
                "message": (
                    "No confident YouTube match found (best score: "
                    f"{best_score if best_score is not None else 'none'})"
                ),
                "title": title,
                "artist": artist,
            }

        target = chosen.get("webpage_url")
        if not target and chosen.get("id"):
            target = f"https://www.youtube.com/watch?v={chosen['id']}"
        if not target:
            return {
                "success": False,
                "message": "No downloadable YouTube result found",
                "title": title,
                "artist": artist,
            }

        cmd = [
            "yt-dlp",
            target,
            "-f", "bestaudio/best",
            "-x",
            "--audio-format", "mp3",
            "--audio-quality", "320K",
            "-o", output_template,
            "--no-warnings",
            "--print", "after_move:%(title)s",
        ]

        max_attempts = DOWNLOAD_RETRIES + 1
        last_failure = {"success": False, "message": "Download failed"}

        for attempt in range(1, max_attempts + 1):
            try:
                result = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=TIMEOUT
                )
            except subprocess.TimeoutExpired:
                last_failure = {"success": False, "message": "Download timed out"}
            else:
                if result.returncode != 0:
                    last_failure = {
                        "success": False,
                        "message": "yt-dlp download failed",
                        "error": result.stderr,
                    }
                else:
                    matched_title = result.stdout.strip()

                    # Find the downloaded file
                    output_file = Path(output_dir) / f"{filename}.mp3"
                    if not output_file.exists():
                        candidates = list(Path(output_dir).glob(f"{filename}.*"))
                        if candidates:
                            output_file = candidates[0]
                        else:
                            last_failure = {
                                "success": False,
                                "message": "Download completed but output file not found",
                            }
                            if attempt < max_attempts:
                                time.sleep(min(2 * attempt, 10))
                            continue

                    # Embed Spotify metadata
                    try:
                        DownloadHandler._embed_metadata(output_file, metadata)
                    except Exception as e:
                        print(f"Warning: Failed to embed metadata: {e}")

                    result = {
                        "success": True,
                        "message": "Download completed successfully",
                        "matched": matched_title,
                        "file": str(output_file),
                        "attempts": attempt,
                    }
                    if best_score is not None and best_score < LOW_MATCH_THRESHOLD:
                        result["warning"] = (
                            "Low-confidence match — verify the downloaded track"
                        )
                    return result

            if attempt < max_attempts:
                print(
                    f"Retrying download for {title} "
                    f"({attempt}/{max_attempts - 1} retries used): "
                    f"{last_failure.get('message', 'Download failed')}"
                )
                time.sleep(min(2 * attempt, 10))

        last_failure["attempts"] = max_attempts
        return last_failure

    @staticmethod
    def _embed_metadata(file_path, metadata):
        """Embed every available Spotify metadata field into the audio file."""
        from mutagen._file import File as MutagenFile
        from mutagen.id3 import (
            APIC,
            COMM,
            ID3,
            ID3NoHeaderError,
            TALB,
            TBPM,
            TCMP,
            TCOM,
            TCON,
            TCOP,
            TDOR,
            TDRC,
            TIT1,
            TIT2,
            TKEY,
            TLAN,
            TMED,
            TPE1,
            TPE2,
            TPE3,
            TPE4,
            TPOS,
            TPUB,
            TRCK,
            TSOA,
            TSOP,
            TSOT,
            TSRC,
            TXXX,
            USLT,
            WOAS,
        )

        encoding = file_path.suffix[1:].lower()

        def text_values(value):
            """Normalize a metadata value into a list of non-empty strings."""
            if value is None:
                return []
            if isinstance(value, (list, tuple, set)):
                raw = list(value)
            else:
                raw = [value]
            return [str(item).strip() for item in raw if str(item).strip()]

        if encoding == "mp3":
            try:
                audio = ID3(str(file_path))
            except ID3NoHeaderError:
                audio = ID3()

            def set_text(frame_class, *values):
                items = []
                for value in values:
                    items.extend(text_values(value))
                if not items:
                    return
                audio.delall(frame_class.__name__)
                audio.add(frame_class(encoding=3, text=items))

            def set_text_single(frame_class, value):
                items = text_values(value)
                if not items:
                    return
                audio.delall(frame_class.__name__)
                audio.add(frame_class(encoding=3, text=[items[0]]))

            # Core identifiers
            artists = text_values(metadata.get("artists")) or text_values(metadata.get("artist"))
            album_artists = text_values(metadata.get("album_artists")) or text_values(
                metadata.get("album_artist")
            )
            # A standalone track has no explicit album artist; the main track
            # artist is the closest correct value.
            if not album_artists and artists:
                album_artists = artists[:1]
            release_date = metadata.get("date") or metadata.get("year")

            set_text(TIT2, metadata.get("title"))
            set_text(TPE1, artists)
            set_text(TPE2, album_artists)
            set_text(TALB, metadata.get("album"))
            set_text(TDRC, release_date)
            set_text(TDOR, metadata.get("original_date"))

            # Position within album
            track_number = metadata.get("track_number")
            total_tracks = metadata.get("total_tracks")
            if track_number not in (None, ""):
                if total_tracks not in (None, ""):
                    set_text_single(TRCK, f"{track_number}/{total_tracks}")
                else:
                    set_text_single(TRCK, track_number)

            disc_number = metadata.get("disc_number")
            total_discs = metadata.get("total_discs")
            if disc_number not in (None, ""):
                if total_discs not in (None, ""):
                    set_text_single(TPOS, f"{disc_number}/{total_discs}")
                else:
                    set_text_single(TPOS, disc_number)

            # Credits and classification
            set_text(TCON, metadata.get("genre"))
            set_text(TCOM, metadata.get("composer"))
            set_text(TPE3, metadata.get("conductor"))
            set_text(TPE4, metadata.get("remixer"))
            # Always replace the source file's copyright line: YouTube rips
            # often carry a watermark such as the uploader's site name.
            audio.delall("TCOP")
            copyright_lines = [
                line.strip()
                for line in str(metadata.get("copyright") or "").splitlines()
                if line.strip()
            ]
            # Keep Spotify's exact two-line text inside a single ID3 value:
            # passing two values makes mutagen serialize them with "/" between
            # the © and ℗ lines, which no longer matches the source metadata.
            set_text(TCOP, "\n".join(copyright_lines))
            set_text(TPUB, metadata.get("label") or metadata.get("publisher"))
            set_text(TSRC, metadata.get("isrc"))
            set_text(TBPM, metadata.get("bpm"))
            set_text(TKEY, metadata.get("key"))
            set_text(TLAN, metadata.get("language"))
            set_text(TMED, metadata.get("media"))
            set_text(TIT1, metadata.get("grouping"))
            set_text(TSOA, metadata.get("album_sort"))
            set_text(TSOP, metadata.get("artist_sort"))
            set_text(TSOT, metadata.get("title_sort"))

            if metadata.get("compilation"):
                set_text_single(TCMP, "1")

            audio.delall("WOAS")
            if metadata.get("spotify_url"):
                audio.add(WOAS(encoding=3, url=metadata["spotify_url"]))

            if metadata.get("comment"):
                audio.delall("COMM")
                audio.add(
                    COMM(encoding=3, lang="eng", desc="", text=[str(metadata["comment"])])
                )

            # Explicit flag, stored the way iTunes/players expect it.
            if metadata.get("explicit") is not None:
                audio.delall("TXXX:EXPLICIT")
                audio.add(
                    TXXX(
                        encoding=3,
                        desc="EXPLICIT",
                        text=["1" if metadata.get("explicit") else "0"],
                    )
                )

            track_id = _spotify_track_id(metadata)
            if track_id:
                audio.delall("TXXX:SPOTIFY_TRACK_ID")
                audio.add(
                    TXXX(encoding=3, desc="SPOTIFY_TRACK_ID", text=[track_id])
                )

            # Some players read the full artist list from this non-standard
            # frame even when TPE1 only exposes the first value.
            if len(artists) > 1:
                audio.delall("TXXX:ARTISTS")
                audio.add(TXXX(encoding=3, desc="ARTISTS", text=artists))

            # Unsynchronised lyrics (USLT), as plain text.
            lyrics = str(metadata.get("lyrics") or "").strip()
            if lyrics:
                language = str(metadata.get("language") or "und").strip().lower()[:3] or "und"
                audio.delall("USLT")
                audio.add(
                    USLT(
                        encoding=3,
                        lang=language,
                        desc="",
                        text=lyrics,
                    )
                )

            # Embed album art, detecting the real image format.
            art_url = metadata.get("art_url")
            if art_url:
                try:
                    cover_data = get_cached_album_art(art_url)
                except Exception as e:
                    print(f"Warning: Failed to download cover art: {e}")
                    cover_data = b""

                if cover_data:
                    mime = "image/jpeg"
                    if cover_data.startswith(b"\x89PNG\r\n\x1a\n"):
                        mime = "image/png"
                    elif cover_data[:4] == b"RIFF" and cover_data[8:12] == b"WEBP":
                        mime = "image/webp"
                    elif cover_data[:3] == b"GIF":
                        mime = "image/gif"

                    audio.delall("APIC")
                    audio.add(
                        APIC(
                            encoding=3,
                            mime=mime,
                            type=3,
                            desc="Cover",
                            data=cover_data,
                        )
                    )

            audio.save(v2_version=3)
        else:
            # Generic handler for FLAC, OGG, etc. (Vorbis comments)
            audio = MutagenFile(str(file_path))
            if audio is None:
                return

            artists = text_values(metadata.get("artists")) or text_values(metadata.get("artist"))
            album_artists = text_values(metadata.get("album_artists")) or text_values(
                metadata.get("album_artist")
            )
            if not album_artists and artists:
                album_artists = artists[:1]

            if artists:
                audio["artist"] = artists
            if album_artists:
                audio["albumartist"] = album_artists
            if metadata.get("title"):
                audio["title"] = metadata["title"]
            if metadata.get("album"):
                audio["album"] = metadata["album"]
            if metadata.get("date") or metadata.get("year"):
                audio["date"] = metadata.get("date") or metadata.get("year")
            if metadata.get("track_number") not in (None, ""):
                audio["tracknumber"] = str(metadata["track_number"])
            if metadata.get("total_tracks") not in (None, ""):
                audio["tracktotal"] = str(metadata["total_tracks"])
            if metadata.get("disc_number") not in (None, ""):
                audio["discnumber"] = str(metadata["disc_number"])
            if metadata.get("total_discs") not in (None, ""):
                audio["disctotal"] = str(metadata["total_discs"])
            if metadata.get("genre"):
                audio["genre"] = metadata["genre"]
            if metadata.get("composer"):
                audio["composer"] = metadata["composer"]
            if metadata.get("isrc"):
                audio["isrc"] = metadata["isrc"]
            if metadata.get("label") or metadata.get("publisher"):
                audio["organization"] = metadata.get("label") or metadata.get("publisher")
            if metadata.get("copyright"):
                audio["copyright"] = metadata["copyright"]
            if metadata.get("bpm"):
                audio["bpm"] = str(metadata["bpm"])
            if metadata.get("key"):
                audio["key"] = metadata["key"]
            if metadata.get("comment"):
                audio["comment"] = metadata["comment"]
            if metadata.get("lyrics"):
                audio["lyrics"] = metadata["lyrics"]

            audio.save()

    def log_message(self, format, *args):
        print(f"[{self.log_date_time_string()}] {format % args}")


def main():
    global PREFER_VIDEO, DOWNLOAD_DIR, PLAYLIST_DELAY, PLAYLIST_WORKERS, DOWNLOAD_RETRIES

    parser = argparse.ArgumentParser(description="Spotify Downloader Companion Service")
    parser.add_argument("--prefer-video", action="store_true", help="Prefer official video over audio-only results")
    parser.add_argument("--output", default=DOWNLOAD_DIR, help=f"Download directory (default: {DOWNLOAD_DIR})")
    parser.add_argument(
        "--playlist-delay",
        type=float,
        default=PLAYLIST_DELAY,
        help=f"Optional wait between playlist/album track starts (default: {PLAYLIST_DELAY})",
    )
    parser.add_argument(
        "--playlist-workers",
        type=int,
        default=PLAYLIST_WORKERS,
        help=f"Concurrent workers per playlist/album job (default: {PLAYLIST_WORKERS})",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=DOWNLOAD_RETRIES,
        help=f"Retries per track after the first attempt (default: {DOWNLOAD_RETRIES})",
    )
    args = parser.parse_args()

    PREFER_VIDEO = args.prefer_video
    DOWNLOAD_DIR = args.output
    PLAYLIST_DELAY = max(0, args.playlist_delay)
    PLAYLIST_WORKERS = max(1, args.playlist_workers)
    DOWNLOAD_RETRIES = max(0, args.retries)

    missing = check_dependencies()
    if missing:
        print(f"Error: Missing required dependencies: {', '.join(missing)}")
        print("Install them with:")
        if "yt-dlp" in missing:
            print("  pip install yt-dlp  (or: brew install yt-dlp)")
        if "ffmpeg" in missing:
            print("  sudo apt install ffmpeg  (or: brew install ffmpeg)")
        sys.exit(1)

    server_address = ("127.0.0.1", PORT)
    httpd = ThreadingHTTPServer(server_address, DownloadHandler)

    print("╔══════════════════════════════════════════════════╗")
    print("║  Spotify Downloader Companion Service            ║")
    print("╚══════════════════════════════════════════════════╝")
    print("")
    print(f"  Service running on http://127.0.0.1:{PORT}")
    print(f"  Download directory: {DOWNLOAD_DIR}")
    print(f"  Download mode: {'video' if PREFER_VIDEO else 'audio'}")
    print(f"  Playlist delay: {PLAYLIST_DELAY}s")
    print(f"  Playlist workers: {PLAYLIST_WORKERS}")
    print(f"  Retries per track: {DOWNLOAD_RETRIES}")
    print("")
    print("Press Ctrl+C to stop the service")
    print("")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n\nShutting down companion service...")
        httpd.shutdown()
        sys.exit(0)


if __name__ == "__main__":
    main()
