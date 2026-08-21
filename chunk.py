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

Playlists are named by Southern Hemisphere season + year of the ADDED_AT
of the 15th track in the batch — i.e. whichever like actually crossed the
threshold and triggered the playlist's creation, NOT the date the script
happened to run. Batches are formed oldest-liked-first, so a run spanning
May through October gets named for whichever season the 15th track landed
in. Summer = Dec/Jan/Feb, Autumn = Mar/Apr/May, Winter = Jun/Jul/Aug,
Spring = Sep/Oct/Nov.
Repeat playlists in the same season get an escalating sarcastic suffix
(see OVERFLOW_SUFFIXES) — "Winter 2026", "Winter 2026 (more)", "Winter
2026 (really? more)", and so on, falling back to a numbered tag once the
list runs out.
"""
import os
import sys
import json
import logging
import argparse
import smtplib
from email.mime.text import MIMEText
from datetime import datetime, timedelta, timezone
import spotipy
from spotipy.oauth2 import SpotifyOAuth
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = os.path.dirname(__file__)
STATE_PATH = os.path.join(BASE_DIR, "state.json")
LOG_PATH = os.path.join(BASE_DIR, "chunk.log")
BATCH_SIZE = int(os.environ.get("BATCH_SIZE", 15))
LOOKBACK_YEARS = float(os.environ.get("LOOKBACK_YEARS", 2.5))
PLAYLIST_PUBLIC = os.environ.get("PLAYLIST_PUBLIC", "false").lower() == "true"
EXCLUDED_SEASONS = {s.strip() for s in os.environ.get("EXCLUDED_SEASONS", "").split(",") if s.strip()}

SEASONS = {
    12: "Summer", 1: "Summer", 2: "Summer",
    3: "Autumn", 4: "Autumn", 5: "Autumn",
    6: "Winter", 7: "Winter", 8: "Winter",
    9: "Spring", 10: "Spring", 11: "Spring",
}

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

SCOPE = "user-library-read playlist-modify-public playlist-modify-private"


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
        "season_counts": {},   # "Winter 2026" -> how many playlists created for that label
        "playlists": [],       # [{id, name, tracks: ["Artist – Title", ...]}] every playlist ever created
    }


def save_state(state: dict) -> None:
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_PATH)  # atomic, avoids a corrupt state file on crash


def fetch_saved_tracks_page(sp, limit=50, offset=0):
    return sp.current_user_saved_tracks(limit=limit, offset=offset)


def season_label(dt: datetime) -> str:
    return f"{SEASONS[dt.month]} {dt.year}"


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


def fetch_track_labels(sp, track_ids: list[str]) -> list[str]:
    """Batch-resolve track IDs to 'Artist – Title' strings. Spotify's
    /tracks endpoint takes up to 50 IDs per call."""
    labels = []
    for i in range(0, len(track_ids), 50):
        chunk = track_ids[i:i + 50]
        result = sp.tracks(chunk)
        for t in result["tracks"]:
            if not t:
                labels.append("(unknown track)")
                continue
            artists = ", ".join(a["name"] for a in t["artists"])
            labels.append(f"{artists} – {t['name']}")
    return labels


def create_playlist(sp, user_id: str, name: str) -> str:
    pl = sp.user_playlist_create(user_id, name, public=PLAYLIST_PUBLIC,
                                  description="Auto-generated batch of liked songs.")
    return pl["id"]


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
        playlist_id = create_playlist(sp, user_id, name)
        sp.playlist_add_items(playlist_id, [t["uri"] for t in batch])

        track_labels = fetch_track_labels(sp, [t["id"] for t in batch])
        state["playlists"].append({"id": playlist_id, "name": name, "tracks": track_labels})
        newly_created.append({"id": playlist_id, "name": name, "tracks": track_labels})

        log.info("Created playlist '%s' (%s) with %d tracks. %d still pending.",
                  name, playlist_id, len(batch), len(state["pending"]))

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


def build_notification_email(newly_created: list[dict]) -> tuple[str, str]:
    n = len(newly_created)
    subject = f"Liked Songs chunker: {n} new playlist{'s' if n != 1 else ''} created"
    lines = [f"{n} playlist(s) created this run:\n"]
    for pl in newly_created:
        lines.append(f"\n{pl['name']}  ({len(pl['tracks'])} tracks)")
        lines.append(f"https://open.spotify.com/playlist/{pl['id']}")
        for t in pl["tracks"]:
            lines.append(f"  - {t}")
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
        season, year = label.rsplit(" ", 1)
        order = {"Summer": 0, "Autumn": 1, "Winter": 2, "Spring": 3}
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

    if args.preview:
        preview_distribution(sp, LOOKBACK_YEARS)
        return

    user_id = sp.current_user()["id"]
    state = load_state()

    if args.bootstrap:
        log.info("Bootstrap: fetching liked tracks from the last %s years...", LOOKBACK_YEARS)
        tracks = fetch_all_within_lookback(sp, LOOKBACK_YEARS)
        log.info("Found %d tracks to chunk.", len(tracks))
    else:
        processed = set(state["processed_ids"])
        log.info("Incremental: fetching tracks liked since last run...")
        tracks = fetch_new_since(sp, processed)
        log.info("Found %d new tracks.", len(tracks))

    state, newly_created = process_tracks(sp, user_id, state, tracks)
    save_state(state)
    total_playlists = sum(state["season_counts"].values())
    log.info("Done. %d total tracks processed, %d playlists so far, %d pending.",
              len(state["processed_ids"]), total_playlists, len(state["pending"]))

    if newly_created:
        subject, body = build_notification_email(newly_created)
        send_email(subject, body)


if __name__ == "__main__":
    main()
