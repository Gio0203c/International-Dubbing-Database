"""Polite, text-only TVmaze API extractor (CC BY-SA 4.0).

Strictly strips images, plot summaries, ratings, and HTML descriptions on
ingestion so only factual structural metadata (titles, episode numbering,
air dates, bridge IDs, and original cast credits) enters the ETL pipeline.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from typing import Any

import requests
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

TVMAZE_API_BASE = "https://api.tvmaze.com"
DEFAULT_TIMEOUT = (10.0, 30.0)
DEFAULT_INTER_REQUEST_DELAY = 0.6  # Free TVmaze limit: 20 calls / 10 seconds
RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})

# Keys explicitly stripped at extraction time for copyright / compliance hygiene:
# TVmaze images are NOT covered by CC BY-SA 4.0, and plot summaries are excluded.
FORBIDDEN_PAYLOAD_KEYS = frozenset(
    {"image", "summary", "schedule", "rating", "weight", "_links", "dvdCountry"}
)


def get_user_agent() -> str:
    """Return a clean User-Agent header for TVmaze API requests."""
    configured = os.getenv("WIKIDATA_USER_AGENT", "").strip()
    if configured:
        return configured
    return "IDDb-ETL/1.0 (https://github.com/Gio0203c/International-Dubbing-Database)"


def strip_forbidden_fields(payload: Any) -> Any:
    """Recursively strip images, summaries, and non-factual fields from a TVmaze JSON payload."""
    if isinstance(payload, dict):
        return {
            key: strip_forbidden_fields(value)
            for key, value in payload.items()
            if key not in FORBIDDEN_PAYLOAD_KEYS
        }
    if isinstance(payload, list):
        return [strip_forbidden_fields(item) for item in payload]
    return payload


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    try:
        return max(0.0, float(header_value.strip()))
    except ValueError:
        return None


def _get_json(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    user_agent: str | None = None,
    timeout: tuple[float, float] = DEFAULT_TIMEOUT,
    max_retries: int = 4,
    base_delay: float = 2.0,
    session: requests.Session | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any] | None:
    """Execute one polite GET request to TVmaze, returning None on HTTP 404."""
    headers = {
        "User-Agent": user_agent or get_user_agent(),
        "Accept": "application/json",
    }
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
                    allow_redirects=True,
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                if attempt >= max_retries:
                    raise RuntimeError(
                        f"TVmaze request failed after {max_retries + 1} attempts: {exc}"
                    ) from exc
                delay = base_delay * (2**attempt)
                logger.warning(
                    "TVmaze network error (%s). Retrying in %.1fs (attempt %d/%d).",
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
                    raise ValueError(f"Unexpected TVmaze JSON object from {url}")
                return strip_forbidden_fields(data)

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < max_retries:
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                delay = (
                    retry_after
                    if retry_after is not None
                    else base_delay * (2**attempt)
                )
                logger.warning(
                    "TVmaze returned HTTP %d for %s. Retrying in %.1fs (attempt %d/%d).",
                    response.status_code,
                    url,
                    delay,
                    attempt + 1,
                    max_retries,
                )
                sleep_fn(delay)
                continue

            response.raise_for_status()

        raise RuntimeError("TVmaze extraction exhausted retries unexpectedly.")
    finally:
        if owns_session:
            client.close()


def fetch_show_with_embeds(
    tvmaze_id: int,
    *,
    api_base: str = TVMAZE_API_BASE,
    session: requests.Session | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any] | None:
    """Fetch one TVmaze show with embedded episodes and main cast (text-only)."""
    if tvmaze_id <= 0:
        raise ValueError(f"tvmaze_id must be positive, got {tvmaze_id!r}")
    url = f"{api_base.rstrip('/')}/shows/{tvmaze_id}"
    return _get_json(
        url,
        params={"embed[]": ["episodes", "cast"]},
        session=session,
        sleep_fn=sleep_fn,
    )


def lookup_show_by_imdb(
    imdb_tconst: str,
    *,
    api_base: str = TVMAZE_API_BASE,
    inter_request_delay: float = DEFAULT_INTER_REQUEST_DELAY,
    session: requests.Session | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any] | None:
    """Resolve an IMDb title ID (tt...) on TVmaze and fetch its embedded episodes and cast."""
    cleaned = imdb_tconst.strip()
    if not cleaned:
        return None
    lookup_url = f"{api_base.rstrip('/')}/lookup/shows"
    basic = _get_json(
        lookup_url,
        params={"imdb": cleaned},
        session=session,
        sleep_fn=sleep_fn,
    )
    if basic is None:
        return None
    show_id = basic.get("id")
    if not isinstance(show_id, int) or show_id <= 0:
        return None
    if inter_request_delay > 0:
        sleep_fn(inter_request_delay)
    return fetch_show_with_embeds(
        show_id,
        api_base=api_base,
        session=session,
        sleep_fn=sleep_fn,
    )
