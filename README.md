# spotify-liked-chunker

There used to be a discipline to this. You didn't just drag songs into a
folder — you sat with a blank disc and a running order, and you got one
shot at the burn. Fifteen tracks was a side. You put the loud stuff up
front, let it soften as it went, and the last track was the one that
actually meant something. Then you wrote the track list by hand on the
liner, because a mix without liner notes was just a playlist wearing a
costume.

This script does that ritual to your Spotify Liked Songs, on autopilot,
once a month.

## What it actually does

Every time it runs, it looks at what you've liked since the last run and
adds it to a waiting pile. Once that pile hits 15 songs — one side —
it gets pressed into an actual playlist:

- **Sequenced, not shuffled.** Rock first, heaviest wherever the data
  allows it to sound heaviest, sliding into Alternative, then
  Electronic/Dance, then Pop. Anything genre data can't place goes last
  rather than getting guessed into the wrong slot.
- **Named for the moment it was finished**, not the moment you started
  it — year and Southern Hemisphere season, year first, taken from
  whichever like actually filled the fifteenth slot. A side that started
  in May and finished in October is a "2026 Spring" tape, because that's
  when it was done.
- **A cover, drawn fresh every time** — no stock images, no internet
  fetch, just a colour for the season and the name of the tape stamped
  across it, the way you'd scrawl a title on a cassette label.
- **Liner notes, written automatically** — track count, the span of time
  it was recorded across, and what's actually on it.
- **A note when it's finished** — email, if you've set one up, same as
  someone handing you the finished tape.

Nothing is ever left half-done. A side isn't pressed until it's full.

## The honest limits

The genre sequencing is built on Last.fm's community tag data
(`artist.getTopTags`), not real audio analysis. Spotify shut off Audio
Features and Audio Analysis API access for good in November 2024, and by
2026 its own artist genre field was returning empty for effectively
everyone — including Beyoncé — so it stopped being usable at all. Last.fm
tags are crowd-sourced, not a fixed taxonomy, so classification is a
rough sort, not ground truth. Some tracks will still land in "Other"
because Last.fm has no tag data for that artist, not because the
classifier got it wrong.

## Setup

1. `pip install -r requirements.txt` (or `pip install -r requirements.txt --break-system-packages` on the Pi)
2. `cp .env.example .env`, fill in `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET`
3. On a machine with a browser (not the Pi): `python get_refresh_token.py`,
   paste the printed token into `.env` as `SPOTIFY_REFRESH_TOKEN`
4. Register a free Last.fm API key at
   https://www.last.fm/api/account/create, put it in `.env` as
   `LASTFM_API_KEY`. Without it, genre sequencing silently degrades to
   plain chronological order — nothing breaks, it just doesn't sequence.
4. **Preview first** — read-only, creates nothing, shows how your liked
   songs would batch:
   ```
   python chunk.py --preview
   ```
5. Once that looks right: `python chunk.py --bootstrap` — one-off,
   processes the full `LOOKBACK_YEARS` window and presses every side in
   one run. Refuses to run twice — delete `state.json` first if you
   genuinely want to redo it, but that won't undo playlists already
   created; those need manual deletion.
6. Flip through what's been made so far, any time, no API call:
   ```
   python chunk.py --list
   ```
7. Cron (monthly, first-of-month 6:30am — offset from the mirror job so
   they don't hit the API at the same instant):
   ```
   30 6 1 * * /home/admin/spotify-liked-chunker/run.sh
   ```

## Cover art and description

Auto-generated locally with Pillow — a solid colour keyed to the season
(green Spring, gold Summer, rust Autumn, blue Winter), the playlist name
centred on it. No network calls, so it works unattended on the Pi. A
failed upload is logged and skipped, never fatal — a tape without a
label is still a tape.

The description reads like liner notes: track count, date range, genre
breakdown — e.g. "15 tracks, taped Mar 2025–Aug 2025. 6 Rock, 4
Alternative, 3 Electronic/Dance, 2 Pop."

**Cover upload needs the `ugc-image-upload` scope.** If your refresh
token predates this feature, re-run `get_refresh_token.py` and replace
it in `.env` — otherwise cover uploads fail silently (logged as a
warning, doesn't stop the run).

## Email notifications

Set `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`, and `TO_EMAIL` in `.env` and
you'll get an email whenever a side finishes — name, Spotify link, and
the full track listing, in running order. No side finished that run, no
email. Leave any of the three blank to switch it off entirely.

## State

`state.json` is gitignored — it's runtime state (processed tracks,
what's still in the pile, per-season counts, a cache of every finished
tape's name/id/tracklist, and a genre-lookup cache so repeat artists
don't re-fetch), not source. It lives only on whichever machine actually
runs the job on schedule — the Pi — and never in git.

`.env` is also gitignored and has to exist independently on every
machine that runs this.
