"""World Stage song-metadata API client."""

from __future__ import annotations

import functools
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import common


SONG_API_URL = "https://world-stage.org/api/song"
YEAR_API_URL = "https://world-stage.org/api/year"
MEDIA_URL = "https://media.world-stage.org"
HTTP_HEADERS = {"User-Agent": "World Stage recap maker"}


def media_url(filename: str) -> str:
    """Return the public CDN URL for one uploaded World Stage artifact."""
    return f"{MEDIA_URL}/{filename}"


def _error_detail(exc: HTTPError) -> str:
    try:
        body = exc.read().decode("utf-8", "replace")
        value = json.loads(body)
        description = value.get("error", {}).get("description")
        if isinstance(description, str) and description:
            return description
    except (AttributeError, json.JSONDecodeError, OSError):
        pass
    return str(exc)


def _external_link(value: object) -> str | None:
    """Only external web sources can become an entry's original link."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    try:
        url = urlsplit(value)
        if url.scheme in {"http", "https"} and url.hostname and url.hostname != "media.world-stage.org":
            return value
    except ValueError:
        pass
    return None


def _headers(token: str) -> dict[str, str]:
    headers = {**HTTP_HEADERS, "Accept": "application/json", "Cache-Control": "no-cache"}
    if token.strip():
        headers["Authorization"] = f"Bearer {token.strip()}"
    return headers


def _get_result(url: str, token: str, what: str) -> object:
    try:
        with urlopen(Request(url, headers=_headers(token)), timeout=60) as response:
            body = json.load(response)
    except (HTTPError, URLError) as exc:
        detail = _error_detail(exc) if isinstance(exc, HTTPError) else str(exc)
        raise RuntimeError(f"Could not look up {what}: {detail}") from exc
    return body.get("result") if isinstance(body, dict) else None


@functools.cache
def _year(key: str, token: str) -> dict:
    result = _get_result(f"{YEAR_API_URL}/{key}", token, f"World Stage year {key}")
    if not isinstance(result, dict) or type(result.get("year")) is not int:
        raise ValueError(f"Year lookup returned an unexpected response for {key}")
    return result


def resolve_year_id(key: str, token: str = "") -> int:
    """Return the API year ID for a year, a special's negative ID or a special short name."""
    key = common.year_key(key)
    if re.fullmatch(r"-?\d+", key):
        return int(key)
    return _year(key, token.strip())["year"]


def year_label(key: str, token: str = "") -> str:
    """Return the year as people read it: ``2025``, or a special's full name."""
    key = common.year_key(key)
    if not common.is_special_year(key):
        return key
    name = _year(key, token.strip()).get("special_name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"Year lookup returned no name for special {key}")
    return name.strip()


def year_matches(song: dict, year: str) -> bool:
    """Match a song by year ID or by special short name."""
    if re.fullmatch(r"-?\d+", year):
        return str(song.get("year")) == year
    return str(song.get("special_short_name") or "").strip().lower() == year


def find_song(
    token: str, *, year: str, country: str | None = None, entry_code: str | None = None,
) -> dict:
    """Resolve an exact filename identity without choosing an arbitrary entry.

    Special filenames name only the entry code, so ``country`` may be omitted.
    """
    year = common.year_key(year)
    if country is not None and not re.fullmatch(r"[a-z]{2}", country, flags=re.IGNORECASE):
        raise ValueError(f"Song API country must be a two-letter code, got {country!r}")
    code = (entry_code or "").strip().lower()
    label = (f"{country.upper()} " if country else "") + year
    label += f" entry {code}" if code else " (no entry code)"
    # The country/year endpoint returns only the first regular-year entry.
    # Fetch the full year so coded entries and ambiguous matches are visible.
    rows = _get_result(f"{YEAR_API_URL}/{year}/songs", token, f"World Stage song for {label}")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("Song lookup returned an unexpected response; no song selected")
    matches = [
        row for row in rows
        if year_matches(row, year)
        and (country is None or str(row.get("country_id", "")).strip().lower() == country.lower())
        and str(row.get("entry_code") or "").strip().lower() == code
    ]
    if not matches:
        raise ValueError(f"No World Stage song matches {label}. Check the year, country and entry code in the filename.")
    if len(matches) != 1:
        raise ValueError(f"Multiple World Stage songs match {label}. The filename must identify exactly one entry.")
    song_id = matches[0].get("id")
    if type(song_id) is not int or song_id <= 0:
        raise ValueError(f"Song lookup returned an invalid song ID for {label}")
    return matches[0]


def find_song_id(token: str, *, year: str, country: str | None = None, entry_code: str | None = None) -> int:
    return find_song(token, year=year, country=country, entry_code=entry_code)["id"]


def get_song(token: str, song_id: int) -> dict:
    if song_id <= 0:
        raise ValueError(f"Song API id must be positive, got {song_id!r}")
    song = _get_result(f"{SONG_API_URL}/{song_id}", token, f"World Stage song {song_id}")
    if not isinstance(song, dict) or song.get("id") != song_id:
        raise ValueError(f"Song API returned an unexpected response for song {song_id}")
    return song


def update_song_links(
    token: str,
    *,
    song_id: int | None,
    year: str,
    country: str | None,
    video_link: str,
    poster_link: str | None = None,
    entry_code: str | None = None,
    original_link: str | None = None,
    vtt_link: str | None = None,
) -> None:
    """Publish media, retaining the live original link across repeated processing.

    ``original_link`` is only a fallback for an empty original field, never an
    instruction to replace it. Read fresh state even for cached/local inputs.
    """
    if not token.strip():
        raise ValueError("A World Stage song API token is required to update media links")
    if song_id is None:
        raise ValueError(
            f"Song API update requires an id for {(country or '').upper()} {year}"
            + (f" entry {entry_code}" if entry_code is not None else ""),
        )
    if song_id <= 0:
        raise ValueError(f"Song API id must be positive, got {song_id!r}")
    year = common.year_key(year)
    if country is not None and not re.fullmatch(r"[a-z]{2}", country, flags=re.IGNORECASE):
        raise ValueError(f"Song API country must be a two-letter code, got {country!r}")
    label = (f"{country.upper()} " if country else "") + year

    url = f"{SONG_API_URL}/{song_id}"
    headers = {
        **HTTP_HEADERS,
        "Authorization": f"Bearer {token.strip()}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    try:
        with urlopen(Request(url, headers={**headers, "Cache-Control": "no-cache"}), timeout=60) as response:
            body = json.load(response)
        current = body.get("result") if isinstance(body, dict) else None
        if not isinstance(current, dict) or current.get("id") != song_id:
            raise ValueError("Song API returned an unexpected song response; no links updated")
        if not year_matches(current, year) or (
            country is not None and str(current.get("country_id", "")).lower() != country.lower()
        ):
            raise ValueError(f"Song {song_id} does not match {label}; no links updated")
        if entry_code is not None and str(current.get("entry_code") or "").lower() != entry_code.lower():
            raise ValueError(f"Song {song_id} does not match entry {entry_code}; no links updated")

        payload: dict[str, str] = {"video_link": video_link}
        if poster_link is not None:
            payload["poster_link"] = poster_link
        if vtt_link is not None:
            payload["vtt_link"] = vtt_link
        # A missing key can mean the token cannot view moderator-only fields.
        # Never treat an inaccessible original as empty, or echo stale values.
        if "original_link" in current and not str(current["original_link"] or "").strip():
            source = _external_link(current.get("video_link")) or _external_link(original_link)
            if source is not None:
                payload["original_link"] = source
        request = Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="PATCH")
        with urlopen(request, timeout=60):
            pass
    except (HTTPError, URLError) as exc:
        entry = f" entry {entry_code}" if entry_code is not None else ""
        detail = _error_detail(exc) if isinstance(exc, HTTPError) else str(exc)
        message = f"Could not update World Stage song links for {label}{entry}: {detail}"
        print(message, file=common.ERR_HANDLE)
        raise RuntimeError(message) from exc
