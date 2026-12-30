
import hashlib
import hmac
import json
import time
import unicodedata
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

app = FastAPI(title="Xiaozhi Music Server")

# GitHub music library
PLAYLIST_URL = (
    "https://raw.githubusercontent.com/"
    "tbstechbs-netizen/xiaozhi-mp3-library/main/playlist.json"
)

# Must match the firmware's GenerateDynamicKey()
SECRET_KEY = "your-esp32-secret-key-2024"

# Only allow MP3 files from this GitHub repository
ALLOWED_HOST = "raw.githubusercontent.com"
ALLOWED_PATH = (
    "/tbstechbs-netizen/xiaozhi-mp3-library/main/mp3/"
)

playlist_cache = []
playlist_cache_time = 0
PLAYLIST_CACHE_SECONDS = 60


def normalize(text):
    text = str(text or "").lower().replace("đ", "d")
    text = unicodedata.normalize("NFD", text)
    text = "".join(
        char for char in text
        if unicodedata.category(char) != "Mn"
    )
    return " ".join(
        "".join(
            char if char.isalnum() else " "
            for char in text
        ).split()
    )


def verify_device(
    mac: str,
    chip_id: str,
    timestamp: str,
    dynamic_key: str,
):
    if not all([mac, chip_id, timestamp, dynamic_key]):
        return False

    # Match GetDeviceChipId(): remove colons only
    expected_chip_id = mac.replace(":", "")
    if chip_id != expected_chip_id:
        return False

    try:
        int(timestamp)
    except ValueError:
        return False

    data = (
        mac + ":" +
        chip_id + ":" +
        timestamp + ":" +
        SECRET_KEY
    )

    digest = hashlib.sha256(data.encode("utf-8")).digest()
    expected_key = digest[:16].hex().upper()

    return hmac.compare_digest(
        expected_key,
        dynamic_key.upper()
    )


async def get_playlist():
    global playlist_cache, playlist_cache_time

    now = time.monotonic()

    if (
        playlist_cache
        and now - playlist_cache_time < PLAYLIST_CACHE_SECONDS
    ):
        return playlist_cache

    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(PLAYLIST_URL)
            response.raise_for_status()
            data = response.json()

        if not isinstance(data, list):
            raise ValueError("playlist.json must contain a JSON array")

        playlist_cache = data
        playlist_cache_time = now
        return playlist_cache

    except Exception as exc:
        print("Playlist error:", str(exc))
        if playlist_cache:
            return playlist_cache
        raise HTTPException(
            status_code=503,
            detail="Music playlist is temporarily unavailable"
        )


def find_song(playlist, song_name, artist_name):
    song_query = normalize(song_name)
    artist_query = normalize(artist_name)

    if not song_query:
        return None

    candidates = []

    for item in playlist:
        if not isinstance(item, dict):
            continue

        title = normalize(item.get("title", ""))
        artist = normalize(item.get("artist", ""))
        aliases = [
            normalize(alias)
            for alias in item.get("aliases", [])
        ]

        names = [title] + aliases

        title_match = any(
            name and (
                song_query == name
                or song_query in name
                or name in song_query
            )
            for name in names
        )

        if not title_match:
            continue

        # If the playlist has an artist, check the requested artist.
        if artist_query and artist:
            if artist_query not in artist and artist not in artist_query:
                continue

        score = 0

        if song_query == title:
            score += 100

        if song_query in aliases:
            score += 90

        if artist_query and artist_query == artist:
            score += 30

        candidates.append((score, item))

    if not candidates:
        return None

    candidates.sort(key=lambda entry: entry[0], reverse=True)
    return candidates[0][1]


@app.get("/")
async def home():
    return {
        "service": "Xiaozhi Music Server",
        "status": "running"
    }


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/stream_pcm")
async def stream_pcm(
    song: str,
    artist: str = "",
    x_mac_address: str = Header(default="", alias="X-MAC-Address"),
    x_chip_id: str = Header(default="", alias="X-Chip-ID"),
    x_timestamp: str = Header(default="", alias="X-Timestamp"),
    x_dynamic_key: str = Header(default="", alias="X-Dynamic-Key"),
):
    # Verify the four headers sent by ESP32
    if not verify_device(
        x_mac_address,
        x_chip_id,
        x_timestamp,
        x_dynamic_key,
    ):
        raise HTTPException(
            status_code=401,
            detail="Device authentication failed"
        )

    playlist = await get_playlist()
    item = find_song(playlist, song, artist)

    if not item:
        raise HTTPException(
            status_code=404,
            detail="Song not found"
        )

    audio_url = item.get("url", "")

    if not audio_url:
        raise HTTPException(
            status_code=404,
            detail="Song has no audio URL"
        )

    parsed = urlsplit(audio_url)

    if (
        parsed.scheme != "https"
        or parsed.hostname != ALLOWED_HOST
        or not parsed.path.startswith(ALLOWED_PATH)
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid audio URL"
        )

    return {
        "artist": item.get("artist") or artist or "",
        "title": item.get("title") or song,
        "audio_url": "/proxy/stream?url=" + audio_url,
        "lyric_url": "",
        "duration": item.get("duration", 0),
    }


@app.get("/proxy/stream")
async def proxy_stream(url: str, request: Request):
    # Prevent this endpoint from being used as an arbitrary proxy.
    parsed = urlsplit(url)

    if (
        parsed.scheme != "https"
        or parsed.hostname != ALLOWED_HOST
        or not parsed.path.startswith(ALLOWED_PATH)
    ):
        raise HTTPException(
            status_code=400,
            detail="Audio URL is not allowed"
        )

    client = httpx.AsyncClient(
        follow_redirects=True,
        timeout=httpx.Timeout(60, connect=20),
    )

    headers = {}
    range_header = request.headers.get("range")

    if range_header:
        headers["Range"] = range_header

    try:
        upstream_request = client.build_request(
            "GET",
            url,
            headers=headers,
        )

        upstream = await client.send(
            upstream_request,
            stream=True,
        )

        if upstream.status_code not in (200, 206):
            await upstream.aclose()
            await client.aclose()
            raise HTTPException(
                status_code=502,
                detail="Unable to retrieve MP3 from GitHub"
            )

        response_headers = {
            "Accept-Ranges": "bytes",
            "Content-Type": upstream.headers.get(
                "content-type", "audio/mpeg"
            ),
        }

        for header in ("content-length", "content-range"):
            if header in upstream.headers:
                response_headers[header] = upstream.headers[header]

        async def cleanup():
            await upstream.aclose()
            await client.aclose()

        return StreamingResponse(
            upstream.aiter_bytes(),
            status_code=upstream.status_code,
            headers=response_headers,
            background=BackgroundTask(cleanup),
        )

    except HTTPException:
        raise
    except Exception as exc:
        await client.aclose()
        print("Audio proxy error:", str(exc))
        raise HTTPException(
            status_code=502,
            detail="Audio streaming failed"
        )
