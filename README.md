# spotify-liked-chunker

Splits Liked Songs into playlists of 15, arbitrary order. Playlists are
named by Southern Hemisphere season + year at creation time (e.g. "Winter
2026"), with an escalating sarcastic suffix if a season needs more than
one playlist.

## Setup

1. `pip install -r requirements.txt` (or `pip install -r requirements.txt --break-system-packages` on the Pi)
2. `cp .env.example .env`, fill in `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET`
3. On a machine with a browser (not the Pi): `python get_refresh_token.py`,
   paste the printed token into `.env` as `SPOTIFY_REFRESH_TOKEN`
4. **Preview first** — read-only, creates nothing, shows how your liked
   songs bucket by season:
   ```
   python chunk.py --preview
   ```
5. Once the distribution looks reasonable: `python chunk.py --bootstrap`
   — one-off, processes the full `LOOKBACK_YEARS` window and creates every
   playlist in one run. Cannot be re-run once `state.json` exists (delete
   it first if you genuinely want to redo it — this will not undo already
   created playlists, those need manual deletion).
6. Cron (weekly, Monday 6am):
   ```
   0 6 * * 1 /home/admin/spotify-liked-chunker/run.sh
   ```

## State

`state.json` is gitignored — it's runtime state (which tracks are
processed, how many songs are pending, per-season playlist counts), not
source. It lives only on whichever machine runs the job on schedule (the
Pi), never in git.

`.env` is also gitignored and has to exist independently on every machine
that runs this.
