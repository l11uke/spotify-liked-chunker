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

This was built assuming you have a Raspberry Pi (or similar always-on
box) sitting on your local network to run the cron job. Nothing about
the core logic requires a Pi specifically — any machine that stays on
and can run Python monthly works — but the setup steps below and the
cron line assume that's what you're deploying to.

This was inspired by [Zan Rowe's curated public playlists](https://data3.lightning.force.com/lightning/r/Report/00OMo00000GAJ3NMAX/view?fv0=701Mo00001M31FL).  I was amazed 
that she was creating playlists, and i was too lazy to do the same, but
I was "liking songs" over time.  Why not create playlists for every 15 
liked songs! - it is a snapshot of that period.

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

## Hemisphere

Season naming defaults to whichever hemisphere your Spotify account's
country field implies (a small lookup table of Southern Hemisphere
country codes — Australia, New Zealand, South Africa, most of South
America, and so on — everything else defaults Northern). Countries that
straddle the equator are approximated, not exact. If the account country
doesn't match where you actually live, or the auto-detection guesses
wrong, set `HEMISPHERE=north` or `HEMISPHERE=south` in `.env` to override
it outright.

**This needs the `user-read-private` scope** — without it, Spotify
returns an empty country field and auto-detection can't work at all. If
your refresh token predates this scope, the log will show a warning
saying so; re-run `get_refresh_token.py` for a new one, or just set
`HEMISPHERE` explicitly in `.env` and skip re-authing. Empty country
data defaults to Southern Hemisphere rather than silently guessing
Northern — a wrong default should be loud, not quiet.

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
every run sends a report — not just runs that finish a side. Each email
covers: any playlists created this run (name, Spotify link, genre bucket
breakdown, full track listing in running order), totals to date, and a
health tally of Spotify and Last.fm API calls for that run. If a run
crashes partway through, you still get an email — subject line flagged
`[FAILED]`, with what actually completed before the crash and the error
that caused it. A run going silent forever, with no signal anything broke,
is worse than an email you sometimes skim past. Leave any of the three
env vars blank to switch email off entirely — the run still happens,
you just won't hear about it.

## Known gaps and dependencies

**No retry or backoff.** A Last.fm rate limit and a genuinely tagless artist produce the same outcome — logged warning, track lands in "Other." Fine at personal-library scale. At a much larger one, a rate-limited burst could misclassify a run of tracks with no way to tell after the fact.

**Private Spotify API workarounds.** `create_playlist` and the cover art upload call `spotipy`'s internal methods directly (`sp._post`, `sp._get`, `sp.auth_manager`), because Spotify's February 2026 API changes broke the public wrapper methods. `requirements.txt` allows any `spotipy>=2.24.0` — a future `spotipy` release changing those internals could break this differently on a fresh install. Pin to the exact working version if that ever happens.

**Untested at large-library scale.** Bootstrap has only run against a library producing 5 playlists. No throttling between playlist creations — a much bigger backlog could create dozens in one run with no pacing, and the resulting email would be long.

**UTC season boundaries.** A track liked right at a season's edge in local time could land in the adjacent season by a few hours, since `added_at` is compared in UTC. Negligible close to UTC, more visible far from it.

**Hemisphere country list is manually curated**, not an authoritative ISO reference. Real gaps are likely for less common Spotify account countries — override with `HEMISPHERE` if yours guesses wrong.

**Spotify Developer app quota.** Each person running this needs their own Spotify Developer app and refresh token. A single app caps at 25 users before Spotify requires a quota extension request — sharing one app across a friend group doesn't scale past that.

**Setup assumes some technical comfort.** Registering a Spotify Developer app, running a script from a terminal, and setting up cron aren't explained from scratch here — this was written for someone already comfortable with that, not a general audience.

## State

`state.json` is gitignored — it's runtime state (processed tracks,
what's still in the pile, per-season counts, a cache of every finished
tape's name/id/tracklist, and a genre-lookup cache so repeat artists
don't re-fetch), not source. It lives only on whichever machine actually
runs the job on schedule — the Pi — and never in git.

`.env` is also gitignored and has to exist independently on every
machine that runs this.
