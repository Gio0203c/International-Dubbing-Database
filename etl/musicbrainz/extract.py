"""Polite MusicBrainz Core Data (CC0-1.0) API extractor.

Strictly queries Core Data endpoints only (?inc=aliases&fmt=json) and strips
any Supplementary Data fields (tags, ratings, genres, annotations, collections),
which are licensed under CC BY-NC-SA and are forbidden in IDDb.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable
from typing import Any

import requests
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

MUSICBRAINZ_API_BASE = "https://musicbrainz.org/ws/2"
DEFAULT_TIMEOUT = (10.0, 30.0)
DEFAULT_INTER_REQUEST_DELAY = 1.1  # MusicBrainz policy: <= 1 request/second
MIN_INTER_REQUEST_DELAY = 1.0
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

MBID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

# MusicBrainz Supplementary Data keys are CC BY-NC-SA (non-commercial) and MUST
# NEVER be ingested or persisted into IDDb.
FORBIDDEN_SUPPLEMENTARY_KEYS = frozenset(
    {
        "annotation",
        "annotations",
        "tags",
        "user-tags",
        "ratings",
        "user-ratings",
        "rating",
        "user-rating",
        "genres",
        "user-genres",
        "collections",
    }
)


def get_user_agent() -> str:
    """Return a MusicBrainz-compliant User-Agent header (App/Version ( contact ))."""
    configured = os.getenv("WIKIDATA_USER_AGENT", "").strip()
    if configured:
        return configured
    return "IDDb-ETL/1.0 ( https://github.com/Gio0203c/International-Dubbing-Database )"


def strip_supplementary_fields(payload: Any) -> Any:
    """Recursively strip CC BY-NC-SA Supplementary Data keys from a MusicBrainz payload."""
    if isinstance(payload, dict):
        return {
            key: strip_supplementary_fields(value)
            for key, value in payload.items()
            if key not in FORBIDDEN_SUPPLEMENTARY_KEYS
        }
    if isinstance(payload, list):
        return [strip_supplementary_fields(item) for item in payload]
    return payload


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    try:
        return max(0.0, float(header_value.strip()))
    except ValueError:
        return None


def fetch_artist_core(
    mbid: str,
    *,
    api_base: str = MUSICBRAINZ_API_BASE,
    user_agent: str | None = None,
    timeout: tuple[float, float] = DEFAULT_TIMEOUT,
    max_retries: int = 4,
    base_delay: float = 2.0,
    session: requests.Session | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any] | None:
    """Fetch one MusicBrainz artist's CC0-1.0 Core Data (including aliases only)."""
    cleaned = mbid.strip().lower()
    if not MBID_RE.match(cleaned):
        logger.debug("Skipping invalid MusicBrainz UUID: %r", mbid)
        return None

    url = f"{api_base.rstrip('/')}/artist/{cleaned}"
    headers = {
        "User-Agent": user_agent or get_user_agent(),
        "Accept": "application/json",
    }
    params = {"inc": "aliases", "fmt": "json"}
    client = session or requests.Session()
    owns_session = session is None

    try:
        for attempt in range(max_retries + 1):
            try:
                response = client.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=timeout,
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                if attempt >= max_retries:
                    raise RuntimeError(
                        f"MusicBrainz request failed after {max_retries + 1} attempts: {exc}"
                    ) from exc
                delay = base_delay * (2**attempt)
                logger.warning(
                    "MusicBrainz network error (%s). Retrying in %.1fs (attempt %d/%d).",
                    exc,
                    delay,
                    attempt + 1,
                    max_retries,
                )
                sleep_fn(delay)
                continue

            if response.status_code == 404:
                return None

            if response.status_code == 200:
                data = response.json()
                if not isinstance(data, dict):
                    raise ValueError(f"Unexpected MusicBrainz JSON object from {url}")
                return strip_supplementary_fields(data)

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < max_retries:
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                delay = (
                    retry_after
                    if retry_after is not None
                    else base_delay * (2**attempt)
                )
                logger.warning(
                    "MusicBrainz returned HTTP %d for %s. Retrying in %.1fs (attempt %d/%d).",
                    response.status_code,
                    cleaned,
                    delay,
                    attempt + 1,
                    max_retries,
                )
                sleep_fn(delay)
                continue

            response.raise_for_status()

        raise RuntimeError("MusicBrainz extraction exhausted retries unexpectedly.")
    finally:
        if owns_session:
            client.close()
