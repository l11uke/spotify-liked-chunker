"""
One-time interactive auth. Run this locally (not on the Pi — needs a browser)
to get a refresh token, then paste that token into the Pi's .env file.

Usage: python get_refresh_token.py
"""
import spotipy
from spotipy.oauth2 import SpotifyOAuth
from dotenv import load_dotenv
import os

load_dotenv()

SCOPE = "user-library-read playlist-modify-public playlist-modify-private ugc-image-upload user-read-private"

sp_oauth = SpotifyOAuth(
    client_id=os.environ["SPOTIFY_CLIENT_ID"],
    client_secret=os.environ["SPOTIFY_CLIENT_SECRET"],
    redirect_uri=os.environ.get("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8080/callback"),
    scope=SCOPE,
    open_browser=True,
    cache_path=".cache-bootstrap",
)

token_info = sp_oauth.get_access_token(as_dict=True)
print("\nRefresh token (put this in .env as SPOTIFY_REFRESH_TOKEN):\n")
print(token_info["refresh_token"])
