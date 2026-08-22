"""
Splits Liked Songs into playlists of BATCH_SIZE tracks, arbitrary order.
A playlist is only created once BATCH_SIZE tracks are available — no
partial/topped-up playlists. Two modes:

  --bootstrap   One-off. Pulls everything liked in the last LOOKBACK_YEARS,
                chunks it, creates all the playlists. Run this once.

  (no flag)     Incremental. Reads state.json, fetches only tracks liked
                since the last run, adds them to the pending pool, flushes
                any full batches. This is what cron calls.

State is track-ID based (not date based) so it's safe against two tracks
liked in the same second, and safe to re-run after a partial failure —
already-processed IDs are never reprocessed.

Playlists are named by hemisphere-aware season + year of the ADDED_AT of
the 15th track in the batch — i.e. whichever like actually crossed the
threshold and triggered the playlist's creation, NOT the date the script
happened to run. Hemisphere is auto-detected from the Spotify account's
country field (override with HEMISPHERE env var) — see
resolve_hemisphere(). Batches are formed oldest-liked-first, so a run
spanning May through October gets named for whichever season the 15th
track landed in.
Repeat playlists in the same season get an escalating sarcastic suffix
(see OVERFLOW_SUFFIXES) — "2026 Winter", "2026 Winter (more)", "2026
2026 (really? more)", and so on, falling back to a numbered tag once the
list runs out.

Track order WITHIN each playlist is genre-bucketed: Rock, Alternative,
Electronic/Dance, Pop, then Other (unclassifiable/no genre data), each
bucket internally chronological by like-date. This is a rough sort based
on artist genre tags, NOT real audio analysis — Spotify permanently
restricted the Audio Features/Analysis endpoints in November 2024, so
there's no official way to sort by actual heaviness, tempo, or mood.
Genre tags themselves have also become less reliable since then; treat
"Other" as an expected bucket for artists with sparse or missing genre
data, not a bug.
"""
import os
import sys
import io
import json
import base64
import logging
import argparse
import smtplib
import requests
from email.mime.text import MIMEText
from datetime import datetime, timedelta, timezone
from PIL import Image, ImageDraw, ImageFont
import spotipy
from spotipy.oauth2 import SpotifyOAuth
from dotenv import load_dotenv

load_dotenv()

# Tallies external-call health across a single run, reset at the top of
# main(). Populated by the try/except blocks already present around every
# Spotify/Last.fm call — see record_ok()/record_fail() below.
RUN_STATS = {
    "spotify_ok": 0, "spotify_fail": 0,
    "lastfm_ok": 0, "lastfm_fail": 0,
    "errors": [],  # [(context, exception_str), ...]
}


def record_ok(kind: str) -> None:
    RUN_STATS[f"{kind}_ok"] += 1


def record_fail(kind: str, context: str, exc: Exception) -> None:
    RUN_STATS[f"{kind}_fail"] += 1
    RUN_STATS["errors"].append((context, str(exc)))


BASE_DIR = os.path.dirname(__file__)
STATE_PATH = os.path.join(BASE_DIR, "state.json")
LOG_PATH = os.path.join(BASE_DIR, "chunk.log")
BATCH_SIZE = int(os.environ.get("BATCH_SIZE", 15))
LOOKBACK_YEARS = float(os.environ.get("LOOKBACK_YEARS", 2.5))
PLAYLIST_PUBLIC = os.environ.get("PLAYLIST_PUBLIC", "false").lower() == "true"
EXCLUDED_SEASONS = {s.strip() for s in os.environ.get("EXCLUDED_SEASONS", "").split(",") if s.strip()}
LASTFM_API_KEY = os.environ.get("LASTFM_API_KEY", "")

SEASONS_SOUTH = {
    12: "Summer", 1: "Summer", 2: "Summer",
    3: "Autumn", 4: "Autumn", 5: "Autumn",
    6: "Winter", 7: "Winter", 8: "Winter",
    9: "Spring", 10: "Spring", 11: "Spring",
}
SEASONS_NORTH = {
    12: "Winter", 1: "Winter", 2: "Winter",
    3: "Spring", 4: "Spring", 5: "Spring",
    6: "Summer", 7: "Summer", 8: "Summer",
    9: "Autumn", 10: "Autumn", 11: "Autumn",
}

# ISO 3166-1 alpha-2 codes for countries substantially in the Southern
# Hemisphere. Countries straddling the equator (Ecuador, Indonesia, DR
# Congo, Kenya, etc.) are approximated to whichever side holds most of
# their population — this is a rough default, not a precise geographic
# determination. HEMISPHERE env var overrides this entirely.
SOUTHERN_HEMISPHERE_COUNTRIES = frozenset({
    "AU", "NZ", "FJ", "PG", "SB", "VU", "WS", "TO", "NC", "TL",
    "ZA", "NA", "BW", "ZW", "ZM", "MZ", "MG", "LS", "SZ", "MW", "AO", "TZ",
    "AR", "BR", "CL", "UY", "PY", "BO", "PE", "EC",
    "ID", "CD",
})

# Set once, near the start of main(), before any season_label() calls —
# see resolve_hemisphere().
HEMISPHERE = "south"

# Escalating sarcasm for repeat playlists in the same season. Index 0
# applies to the second playlist, index 1 to the third, and so on. Once
# exhausted, falls back to "(seriously, #N)".
OVERFLOW_SUFFIXES = [
    "(more)",
    "(really? more)",
    "(you have a problem (more))",
    "(okay this is excessive)",
    "(at this point it's a lifestyle)",
    "(does anyone need this many songs)",
    "(we need to talk)",
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(LOG_PATH), logging.StreamHandler()],
)
log = logging.getLogger(__name__)

SCOPE = "user-library-read playlist-modify-public playlist-modify-private ugc-image-upload user-read-private"


def get_client() -> spotipy.Spotify:
    required = ["SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET", "SPOTIFY_REFRESH_TOKEN"]
    missing = [v for v in required if not os.environ.get(v)]
    if missing:
        log.error("Missing env vars: %s", ", ".join(missing))
        sys.exit(1)

    auth = SpotifyOAuth(
        client_id=os.environ["SPOTIFY_CLIENT_ID"],
        client_secret=os.environ["SPOTIFY_CLIENT_SECRET"],
        redirect_uri=os.environ.get("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8080/callback"),
        scope=SCOPE,
        cache_path=os.path.join(BASE_DIR, ".cache"),
    )
    auth.cache_handler.save_token_to_cache({
        "refresh_token": os.environ["SPOTIFY_REFRESH_TOKEN"],
        "access_token": "",
        "expires_at": 0,
        "scope": SCOPE,
        "token_type": "Bearer",
    })
    return spotipy.Spotify(auth_manager=auth)


def load_state() -> dict:
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH) as f:
            return json.load(f)
    return {
        "processed_ids": [],   # every track ID ever pulled in, batched or still pending
        "pending": [],         # [{id, uri}] liked but not yet in a playlist
        "season_counts": {},   # "2026 Winter" -> how many playlists created for that label
        "playlists": [],       # [{id, name, tracks: ["Artist – Title", ...]}] every playlist ever created
        "genre_cache": {},     # artist_id -> [genres], persisted so repeat artists don't re-fetch
    }


def save_state(state: dict) -> None:
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_PATH)  # atomic, avoids a corrupt state file on crash


def fetch_saved_tracks_page(sp, limit=50, offset=0):
    result = sp.current_user_saved_tracks(limit=limit, offset=offset)
    record_ok("spotify")
    return result


def season_label(dt: datetime) -> str:
    seasons = SEASONS_SOUTH if HEMISPHERE == "south" else SEASONS_NORTH
    return f"{dt.year} {seasons[dt.month]}"


def resolve_hemisphere(sp) -> None:
    """Sets the module-level HEMISPHERE. HEMISPHERE env var (north/south)
    takes precedence — useful since Spotify account country doesn't always
    match where someone actually lives. Otherwise uses the account's
    country field, already fetched via sp.current_user() elsewhere in this
    script, so this costs no extra API call beyond that."""
    global HEMISPHERE
    override = os.environ.get("HEMISPHERE", "").strip().lower()
    if override in ("north", "south"):
        HEMISPHERE = override
        log.info("Hemisphere set via HEMISPHERE env override: %s", HEMISPHERE)
        return
    try:
        country = sp.current_user().get("country", "")
        record_ok("spotify")
    except Exception as e:
        record_fail("spotify", "resolve_hemisphere: current_user", e)
        log.warning("Could not read account country (%s) — defaulting to Southern Hemisphere.", e)
        country = ""

    if not country:
        # Empty country usually means the refresh token predates the
        # user-read-private scope this needs — see README. Defaulting to
        # South rather than falling through to the "not in the list"
        # North default, since a silent wrong guess here is worse than an
        # explicit warning.
        HEMISPHERE = "south"
        log.warning("Spotify account country is empty — refresh token may be missing the "
                    "user-read-private scope (re-run get_refresh_token.py to fix). "
                    "Defaulting to Southern Hemisphere; set HEMISPHERE in .env to override.")
        return

    HEMISPHERE = "south" if country in SOUTHERN_HEMISPHERE_COUNTRIES else "north"
    log.info("Hemisphere detected as %s (Spotify account country: %s)", HEMISPHERE, country)


def fetch_all_within_lookback(sp, years: float) -> list[dict]:
    """All liked tracks (id, uri, added_at) within the lookback window,
    minus any seasons in EXCLUDED_SEASONS, oldest-liked first. Chronological
    order matters here — it determines which tracks land in the same batch
    and therefore which date drives that batch's name."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=365 * years)
    out = []
    offset = 0
    while True:
        page = fetch_saved_tracks_page(sp, offset=offset)
        items = page["items"]
        if not items:
            break
        stop = False
        for item in items:
            added_at = datetime.fromisoformat(item["added_at"].replace("Z", "+00:00"))
            if added_at < cutoff:
                stop = True
                break
            if season_label(added_at) in EXCLUDED_SEASONS:
                continue
            track = item["track"]
            if track:
                out.append({"id": track["id"], "uri": track["uri"], "added_at": item["added_at"]})
        if stop or page["next"] is None:
            break
        offset += 50
    out.reverse()  # API returns newest-first; we need oldest-first
    return out


def fetch_new_since(sp, processed_ids: set) -> list[dict]:
    """Tracks liked since the last run: page from the top (newest first)
    until hitting a track we've already processed, then stop. Everything
    older than that point is guaranteed already handled. Returned
    oldest-first to match fetch_all_within_lookback. Excluded seasons are
    skipped but NOT added to processed_ids, so this only works safely
    because excluded tracks are always older than the newest processed
    track — see README if that assumption ever breaks."""
    out = []
    offset = 0
    while True:
        page = fetch_saved_tracks_page(sp, offset=offset)
        items = page["items"]
        if not items:
            break
        hit_known = False
        for item in items:
            track = item["track"]
            if not track:
                continue
            if track["id"] in processed_ids:
                hit_known = True
                break
            added_at = datetime.fromisoformat(item["added_at"].replace("Z", "+00:00"))
            if season_label(added_at) in EXCLUDED_SEASONS:
                continue
            out.append({"id": track["id"], "uri": track["uri"], "added_at": item["added_at"]})
        if hit_known or page["next"] is None:
            break
        offset += 50
    out.reverse()
    return out


def next_playlist_name(state: dict, dt: datetime) -> str:
    label = season_label(dt)
    idx = state["season_counts"].get(label, 0)
    state["season_counts"][label] = idx + 1
    if idx == 0:
        return label
    suffix_idx = idx - 1
    if suffix_idx < len(OVERFLOW_SUFFIXES):
        return f"{label} {OVERFLOW_SUFFIXES[suffix_idx]}"
    return f"{label} (seriously, #{idx + 1})"


def fetch_track_details(sp, track_ids: list[str]) -> list[dict]:
    """Resolve track IDs to {id, label, artist_name}. One request per
    track — Spotify removed the batch GET /tracks endpoint in Feb 2026, no
    way around it. artist_name is the primary (first-listed) artist, used
    to query Last.fm for genre tags — Spotify's own artist genres field
    has returned empty for effectively everyone since late 2024."""
    details = []
    for track_id in track_ids:
        try:
            t = sp.track(track_id)
            record_ok("spotify")
        except Exception as e:
            record_fail("spotify", f"fetch_track_details: track {track_id}", e)
            log.warning("Could not fetch track %s: %s", track_id, e)
            details.append({"id": track_id, "label": "(unknown track)", "artist_name": None})
            continue
        artists = ", ".join(a["name"] for a in t["artists"])
        artist_name = t["artists"][0]["name"] if t["artists"] else None
        details.append({"id": track_id, "label": f"{artists} – {t['name']}", "artist_name": artist_name})
    return details


def get_artist_tags_lastfm(artist_name: str, cache: dict) -> list[str]:
    """Cached lookup against Last.fm's artist.getTopTags — community tags,
    not an authoritative genre taxonomy, but it's a live, populated data
    source, which Spotify's own artist genres field no longer reliably is.
    Cache key is the artist name (Last.fm has no concept of Spotify IDs)."""
    key = artist_name.lower()
    if key in cache:
        return cache[key]
    if not LASTFM_API_KEY:
        log.warning("LASTFM_API_KEY not set — skipping genre lookup for %s.", artist_name)
        cache[key] = []
        return []
    try:
        resp = requests.get(
            "https://ws.audioscrobbler.com/2.0/",
            params={
                "method": "artist.gettoptags",
                "artist": artist_name,
                "api_key": LASTFM_API_KEY,
                "format": "json",
            },
            timeout=15,
        )
        data = resp.json()
        tags = data.get("toptags", {}).get("tag", [])
        # Only keep tags with meaningful count — Last.fm returns long tails
        # of near-noise single-vote tags that add nothing to classification.
        names = [t["name"] for t in tags if isinstance(t, dict) and t.get("count", 0) >= 10]
        record_ok("lastfm")
    except Exception as e:
        record_fail("lastfm", f"get_artist_tags_lastfm: {artist_name}", e)
        log.warning("Last.fm lookup failed for %s: %s", artist_name, e)
        names = []
    cache[key] = names
    return names


GENRE_BUCKET_ORDER = ["Rock", "Alternative", "Electronic/Dance", "Pop", "Other"]


def classify_bucket(tags: list[str]) -> str:
    """Rough keyword classification against Last.fm community tags.
    'Other' catches anything unmatched, including artists Last.fm has no
    tag data for at all."""
    text = " ".join(t.lower() for t in tags)
    if any(k in text for k in ("metal", "punk", "grunge", "rock")):
        return "Rock"
    if any(k in text for k in ("indie", "alternative")):
        return "Alternative"
    if any(k in text for k in ("edm", "electro", "house", "techno", "trance",
                                "dubstep", "drum and bass", "dnb", "idm")):
        return "Electronic/Dance"
    if "pop" in text:
        return "Pop"
    return "Other"


def order_batch_by_genre(sp, batch: list[dict], genre_cache: dict) -> tuple[list[dict], dict]:
    """Returns (ordered_batch, bucket_counts). ordered_batch items carry
    id/uri/added_at/label/bucket. Order: GENRE_BUCKET_ORDER, chronological
    (added_at) as the tiebreaker within each bucket — same tiebreaker as
    everywhere else in this script."""
    details = fetch_track_details(sp, [t["id"] for t in batch])
    detail_by_id = {d["id"]: d for d in details}

    merged = []
    for t in batch:
        d = detail_by_id[t["id"]]
        tags = get_artist_tags_lastfm(d["artist_name"], genre_cache) if d["artist_name"] else []
        bucket = classify_bucket(tags)
        merged.append({**t, "label": d["label"], "bucket": bucket})

    bucket_index = {b: i for i, b in enumerate(GENRE_BUCKET_ORDER)}
    merged.sort(key=lambda m: (bucket_index[m["bucket"]], m["added_at"]))

    counts: dict[str, int] = {}
    for m in merged:
        counts[m["bucket"]] = counts.get(m["bucket"], 0) + 1

    return merged, counts


def create_playlist(sp, user_id: str, name: str, description: str) -> str:
    # spotipy's user_playlist_create() calls POST /users/{id}/playlists,
    # which Spotify removed in the Feb 2026 API changes (403 Forbidden).
    # Call the current endpoint directly instead.
    pl = sp._post("me/playlists", payload={
        "name": name,
        "public": PLAYLIST_PUBLIC,
        "description": description,
    })
    record_ok("spotify")
    return pl["id"]


# Southern Hemisphere season -> cover art background colour (RGB).
SEASON_COLORS = {
    "Summer": (214, 138, 30),   # warm gold
    "Autumn": (139, 69, 25),    # rust
    "Winter": (27, 59, 95),     # deep blue
    "Spring": (46, 111, 64),    # green
}

_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",  # Linux / Raspberry Pi OS
    "C:\\Windows\\Fonts\\arialbd.ttf",                        # Windows
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",     # macOS
]


def _load_font(size: int) -> ImageFont.ImageFont:
    for path in _FONT_CANDIDATES:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def generate_cover_image(name: str) -> bytes:
    """Solid-colour JPEG, colour keyed to the season in the name, playlist
    name centred and word-wrapped. No external assets needed — this has to
    run unattended on the Pi with no internet-fetchable images."""
    size = 640
    # Year comes first in the name now, so check for the season word
    # anywhere rather than assuming it's the prefix.
    season = next((s for s in SEASON_COLORS if s in name), None)
    bg = SEASON_COLORS.get(season, (60, 60, 60))

    img = Image.new("RGB", (size, size), color=bg)
    draw = ImageDraw.Draw(img)
    font = _load_font(54)

    # Word-wrap onto lines that fit within ~90% of the image width.
    words = name.split(" ")
    lines, current = [], ""
    max_width = size * 0.88
    for word in words:
        trial = f"{current} {word}".strip()
        bbox = draw.textbbox((0, 0), trial, font=font)
        if bbox[2] - bbox[0] <= max_width or not current:
            current = trial
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)

    line_heights = [draw.textbbox((0, 0), ln, font=font)[3] for ln in lines]
    total_height = sum(line_heights) + (len(lines) - 1) * 12
    y = (size - total_height) / 2
    for ln, h in zip(lines, line_heights):
        bbox = draw.textbbox((0, 0), ln, font=font)
        w = bbox[2] - bbox[0]
        x = (size - w) / 2
        draw.text((x, y), ln, font=font, fill=(255, 255, 255))
        y += h + 12

    buf = io.BytesIO()
    quality = 90
    img.save(buf, format="JPEG", quality=quality)
    # Spotify's 256KB limit — step quality down if a long name pushed us over.
    while buf.tell() > 256 * 1024 and quality > 40:
        quality -= 10
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def upload_cover_image(sp, playlist_id: str, image_bytes: bytes) -> None:
    """This endpoint wants a raw base64 body with Content-Type: image/jpeg
    — NOT the JSON-wrapped payload spotipy's internal _put() sends for
    everything else, which is why this bypasses spotipy entirely and uses
    requests directly. Non-fatal on failure — a missing cover shouldn't
    abort a playlist that was otherwise created successfully."""
    try:
        token = sp.auth_manager.get_access_token(as_dict=False)
        b64 = base64.b64encode(image_bytes).decode("ascii")
        resp = requests.put(
            f"https://api.spotify.com/v1/playlists/{playlist_id}/images",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "image/jpeg"},
            data=b64,
            timeout=30,
        )
        if resp.status_code not in (200, 202):
            record_fail("spotify", f"upload_cover_image: playlist {playlist_id}",
                        Exception(f"HTTP {resp.status_code}: {resp.text[:200]}"))
            log.warning("Cover image upload failed (%s): %s", resp.status_code, resp.text[:200])
        else:
            record_ok("spotify")
            log.info("Cover image uploaded for playlist %s.", playlist_id)
    except Exception as e:
        record_fail("spotify", f"upload_cover_image: playlist {playlist_id}", e)
        log.warning("Cover image upload raised an exception: %s", e)


def build_description(ordered: list[dict], bucket_counts: dict) -> str:
    """Liner-notes-style description: date range + genre breakdown, in the
    order tracks actually appear (GENRE_BUCKET_ORDER)."""
    dates = [datetime.fromisoformat(m["added_at"].replace("Z", "+00:00")) for m in ordered]
    start, end = min(dates).strftime("%b %Y"), max(dates).strftime("%b %Y")
    date_range = start if start == end else f"{start}–{end}"
    breakdown = ", ".join(f"{bucket_counts[b]} {b}" for b in GENRE_BUCKET_ORDER if bucket_counts.get(b))
    return f"{len(ordered)} tracks, taped {date_range}. {breakdown}."


def process_tracks(sp, user_id: str, state: dict, new_tracks: list[dict]) -> tuple[dict, list[dict]]:
    """Returns (state, newly_created) where newly_created is
    [{name, id, tracks: [...]}] for playlists made THIS run — used for
    the email notification."""
    newly_created = []

    if new_tracks:
        state["pending"].extend(new_tracks)
        state["processed_ids"].extend(t["id"] for t in new_tracks)
        # Re-sort in case of any overlap at the incremental fetch boundary —
        # cheap, and guarantees batches always form oldest-liked-first.
        state["pending"].sort(key=lambda t: t["added_at"])
        log.info("Added %d newly liked tracks to the pending pool (%d pending).",
                  len(new_tracks), len(state["pending"]))
    else:
        log.info("No new tracks.")

    while len(state["pending"]) >= BATCH_SIZE:
        batch = state["pending"][:BATCH_SIZE]
        state["pending"] = state["pending"][BATCH_SIZE:]
        # Name by the added_at of the 15th track — the one whose "like"
        # actually crossed the threshold and triggered this playlist.
        trigger_dt = datetime.fromisoformat(batch[-1]["added_at"].replace("Z", "+00:00"))
        name = next_playlist_name(state, trigger_dt)

        genre_cache = state.setdefault("genre_cache", {})
        ordered, bucket_counts = order_batch_by_genre(sp, batch, genre_cache)
        description = build_description(ordered, bucket_counts)

        playlist_id = create_playlist(sp, user_id, name, description)
        sp.playlist_add_items(playlist_id, [m["uri"] for m in ordered])
        record_ok("spotify")

        cover_bytes = generate_cover_image(name)
        upload_cover_image(sp, playlist_id, cover_bytes)

        track_labels = [m["label"] for m in ordered]
        record = {"id": playlist_id, "name": name, "tracks": track_labels, "buckets": bucket_counts}
        state["playlists"].append(record)
        newly_created.append(record)
        save_state(state)  # save immediately — a crash later in this loop
                            # must never leave a real playlist untracked

        log.info("Created playlist '%s' (%s) with %d tracks. Buckets: %s. %d still pending.",
                  name, playlist_id, len(batch), bucket_counts, len(state["pending"]))

    return state, newly_created


def send_email(subject: str, body: str) -> None:
    required = ["GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "TO_EMAIL"]
    missing = [v for v in required if not os.environ.get(v)]
    if missing:
        log.warning("Email not sent — missing env vars: %s", ", ".join(missing))
        return

    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = os.environ["GMAIL_ADDRESS"]
    msg["To"] = os.environ["TO_EMAIL"]

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"])
            server.send_message(msg)
        log.info("Notification email sent.")
    except Exception as e:
        log.error("Failed to send email: %s", e)


def build_run_report(run_type: str, newly_created: list[dict], state: dict,
                      new_track_count: int, crashed: bool = False,
                      crash_summary: str = "") -> tuple[str, str]:
    """Always builds a full run report — every run now emails one,
    success or failure, not just runs that created a playlist. Covers:
    playlists made this run (with genre bucket breakdown and full track
    listing), overall totals, Spotify/Last.fm call health, and any errors
    logged during the run via record_fail()."""
    n = len(newly_created)
    status = "FAILED" if crashed else "OK"
    subject = f"Liked Songs chunker [{status}]: {n} playlist{'s' if n != 1 else ''}, {run_type} run"

    lines = [f"Status: {status}", f"Run type: {run_type}"]
    if crashed:
        lines.append(f"\nRun crashed: {crash_summary}")
        lines.append("Everything below reflects what completed before the crash.")

    lines.append(f"\nNew tracks found this run: {new_track_count}")
    lines.append(f"Playlists created this run: {n}")
    lines.append(f"Total playlists to date: {sum(1 for _ in state.get('playlists', []))}")
    lines.append(f"Tracks still pending (not yet 15): {len(state.get('pending', []))}")

    lines.append(f"\nSpotify API: {RUN_STATS['spotify_ok']} ok, {RUN_STATS['spotify_fail']} failed")
    lines.append(f"Last.fm API: {RUN_STATS['lastfm_ok']} ok, {RUN_STATS['lastfm_fail']} failed")

    if RUN_STATS["errors"]:
        lines.append(f"\nErrors this run ({len(RUN_STATS['errors'])}):")
        for context, exc in RUN_STATS["errors"][:30]:  # cap — a bad run
                                                         # shouldn't produce
                                                         # an unreadable email
            lines.append(f"  - {context}: {exc}")
        if len(RUN_STATS["errors"]) > 30:
            lines.append(f"  ... and {len(RUN_STATS['errors']) - 30} more (see chunk.log on the Pi)")

    if newly_created:
        lines.append(f"\n{'—' * 40}\nPlaylists created this run:")
        for pl in newly_created:
            lines.append(f"\n{pl['name']}  ({len(pl['tracks'])} tracks)")
            lines.append(f"https://open.spotify.com/playlist/{pl['id']}")
            buckets = pl.get("buckets", {})
            if buckets:
                breakdown = ", ".join(f"{buckets[b]} {b}" for b in GENRE_BUCKET_ORDER if buckets.get(b))
                lines.append(f"Buckets: {breakdown}")
            for t in pl["tracks"]:
                lines.append(f"  - {t}")
    else:
        lines.append("\nNo playlists created this run.")

    return subject, "\n".join(lines)


def list_playlists(state: dict) -> None:
    """Read-only: prints every playlist created so far, with track listing,
    from cached state — no API calls needed."""
    if not state["playlists"]:
        print("\nNo playlists created yet.\n")
        return
    for pl in state["playlists"]:
        print(f"\n{pl['name']}  ({len(pl['tracks'])} tracks)")
        print(f"https://open.spotify.com/playlist/{pl['id']}")
        buckets = pl.get("buckets", {})
        if buckets:
            breakdown = ", ".join(f"{buckets[b]} {b}" for b in GENRE_BUCKET_ORDER if buckets.get(b))
            print(f"Buckets: {breakdown}")
        for t in pl["tracks"]:
            print(f"  - {t}")
    print()


def preview_distribution(sp, years: float) -> None:
    """Read-only: simulates the actual chronological batching (oldest-liked
    first, batch named by the 15th track's added_at) and shows how many
    playlists each resulting label would produce, plus any leftover pending
    tracks. Excluded seasons are shown separately, not folded into totals."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=365 * years)
    in_scope = []
    excluded_counts: dict[str, int] = {}
    offset = 0
    while True:
        page = fetch_saved_tracks_page(sp, offset=offset)
        items = page["items"]
        if not items:
            break
        stop = False
        for item in items:
            added_at = datetime.fromisoformat(item["added_at"].replace("Z", "+00:00"))
            if added_at < cutoff:
                stop = True
                break
            if not item["track"]:
                continue
            label = season_label(added_at)
            if label in EXCLUDED_SEASONS:
                excluded_counts[label] = excluded_counts.get(label, 0) + 1
                continue
            in_scope.append(added_at)
        if stop or page["next"] is None:
            break
        offset += 50

    in_scope.sort()  # oldest first, same as the real batching order

    def sort_key(label):
        year, season = label.split(" ", 1)
        order = ({"Summer": 0, "Autumn": 1, "Winter": 2, "Spring": 3} if HEMISPHERE == "south"
                  else {"Winter": 0, "Spring": 1, "Summer": 2, "Autumn": 3})
        return (int(year), order[season])

    if excluded_counts:
        print("\nExcluded (EXCLUDED_SEASONS, not counted below):")
        for label in sorted(excluded_counts, key=sort_key):
            print(f"  {label:16s} {excluded_counts[label]:4d} tracks skipped")

    playlist_counts: dict[str, int] = {}
    i = 0
    while i + BATCH_SIZE <= len(in_scope):
        trigger_dt = in_scope[i + BATCH_SIZE - 1]
        label = season_label(trigger_dt)
        playlist_counts[label] = playlist_counts.get(label, 0) + 1
        i += BATCH_SIZE
    leftover = len(in_scope) - i

    print(f"\n{len(in_scope)} liked tracks in scope over the last {years} years "
          f"-> {sum(playlist_counts.values())} playlist(s), {leftover} left pending:\n")
    for label in sorted(playlist_counts, key=sort_key):
        n = playlist_counts[label]
        print(f"  {label:16s} {n} playlist(s)")
    print()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bootstrap", action="store_true",
                         help="One-off: process the full lookback window from scratch.")
    parser.add_argument("--preview", action="store_true",
                         help="Read-only: show season distribution without creating anything.")
    parser.add_argument("--list", action="store_true",
                         help="Read-only: show every playlist created so far, with tracks.")
    args = parser.parse_args()

    if os.path.exists(STATE_PATH) and args.bootstrap:
        log.error("state.json already exists — bootstrap already ran. "
                   "Delete state.json first if you really want to redo it.")
        sys.exit(1)

    if args.list:
        list_playlists(load_state())
        return

    sp = get_client()
    resolve_hemisphere(sp)

    if args.preview:
        preview_distribution(sp, LOOKBACK_YEARS)
        return

    # Everything from here on is "the run" — always produces an email
    # report, success or crash, per-run stats reset fresh each time.
    run_type = "bootstrap" if args.bootstrap else "incremental"
    RUN_STATS["spotify_ok"] = RUN_STATS["spotify_fail"] = 0
    RUN_STATS["lastfm_ok"] = RUN_STATS["lastfm_fail"] = 0
    RUN_STATS["errors"] = []

    state = load_state()
    newly_created = []
    new_track_count = 0
    crashed = False
    crash_summary = ""

    try:
        user_id = sp.current_user()["id"]
        record_ok("spotify")

        if args.bootstrap:
            log.info("Bootstrap: fetching liked tracks from the last %s years...", LOOKBACK_YEARS)
            tracks = fetch_all_within_lookback(sp, LOOKBACK_YEARS)
            log.info("Found %d tracks to chunk.", len(tracks))
        else:
            processed = set(state["processed_ids"])
            log.info("Incremental: fetching tracks liked since last run...")
            tracks = fetch_new_since(sp, processed)
            log.info("Found %d new tracks.", len(tracks))
        new_track_count = len(tracks)

        state, newly_created = process_tracks(sp, user_id, state, tracks)
        save_state(state)
        total_playlists = sum(state["season_counts"].values())
        log.info("Done. %d total tracks processed, %d playlists so far, %d pending.",
                  len(state["processed_ids"]), total_playlists, len(state["pending"]))
    except Exception as e:
        crashed = True
        crash_summary = f"{type(e).__name__}: {e}"
        log.exception("Run crashed: %s", crash_summary)
        # process_tracks saves state after every playlist it completes, so
        # reload to report accurately on whatever made it to disk before
        # the crash, rather than the in-memory state at the point of failure.
        try:
            state = load_state()
        except Exception:
            pass

    subject, body = build_run_report(run_type, newly_created, state, new_track_count,
                                      crashed=crashed, crash_summary=crash_summary)
    send_email(subject, body)

    if crashed:
        sys.exit(1)


if __name__ == "__main__":
    main()
