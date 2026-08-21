# spotify-liked-chunker

Splits Liked Songs into playlists of 15, arbitrary order within the
playlist but chronological when forming batches. Playlists are named by
Southern Hemisphere season + year of the 15th (trigger) track's like date
— not the date the script happens to run — with an escalating sarcastic
suffix if a season needs more than one playlist.

## Setup

1. `pip install -r requirements.txt` (or `pip install -r requirements.txt --break-system-packages` on the Pi)
2. `cp .env.example .env`, fill in `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET`
3. On a machine with a browser (not the Pi): `python get_refresh_token.py`,
   paste the printed token into `.env` as `SPOTIFY_REFRESH_TOKEN`
4. **Preview first** — read-only, creates nothing, shows how your liked
   songs would batch (matches the real chronological logic exactly):
   ```
   python chunk.py --preview
   ```
5. Once the distribution looks reasonable: `python chunk.py --bootstrap`
   — one-off, processes the full `LOOKBACK_YEARS` window and creates every
   playlist in one run. Cannot be re-run once `state.json` exists (delete
   it first if you genuinely want to redo it — this will not undo already
   created playlists, those need manual deletion).
6. View any playlist's contents any time, from cached state, no API call:
   ```
   python chunk.py --list
   ```
7. Cron (monthly, first-of-month 6:30am — offset from the mirror job so
   they don't hit the API at the same instant):
   ```
   30 6 1 * * /home/admin/spotify-liked-chunker/run.sh
   ```

## Email notifications

If `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`, and `TO_EMAIL` are set in `.env`,
an email is sent any time a run creates one or more playlists — subject
line, playlist name(s), Spotify link, and the full track listing for each.
No playlists created that run = no email. Leave any of the three blank to
disable notifications entirely (a warning is logged, nothing fails).

## State

`state.json` is gitignored — it's runtime state (which tracks are
processed, how many songs are pending, per-season playlist counts, and a
cache of every created playlist's name/id/track listing for `--list` and
email), not source. It lives only on whichever machine runs the job on
schedule (the Pi), never in git.

`.env` is also gitignored and has to exist independently on every machine
that runs this.
