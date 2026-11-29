"""Defensive normalization from text-only TVmaze payloads into IDDb records."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from etl.tvmaze.extract import strip_forbidden_fields

logger = logging.getLogger(__name__)

IMDB_TCONST_RE = re.compile(r"^tt[0-9]+$")
ISO_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
YEAR_RE = re.compile(r"^([0-9]{4})(?:-[0-9]{2}-[0-9]{2})?$")
URL_RE = re.compile(r"^https?://\S+$")

MIN_VALID_YEAR = 1880
MAX_VALID_YEAR = 2100

TVMAZE_ATTRIBUTION_TEXT = "TVmaze API (https://www.tvmaze.com/api) — CC BY-SA 4.0"

TVMAZE_LANGUAGE_MAP: dict[str, str] = {
    "arabic": "ar",
    "catalan": "ca",
    "chinese": "zh",
    "czech": "cs",
    "danish": "da",
    "dutch": "nl",
    "english": "en",
    "finnish": "fi",
    "french": "fr",
    "german": "de",
    "greek": "el",
    "hebrew": "he",
    "hindi": "hi",
    "hungarian": "hu",
    "italian": "it",
    "japanese": "ja",
    "korean": "ko",
    "norwegian": "no",
    "polish": "pl",
    "portuguese": "pt",
    "romanian": "ro",
    "russian": "ru",
    "spanish": "es",
    "swedish": "sv",
    "thai": "th",
    "turkish": "tr",
    "ukrainian": "uk",
}


@dataclass(frozen=True)
class TVmazeShowRecord:
    """Normalized episodic work metadata from TVmaze (CC BY-SA 4.0)."""

    tvmaze_id: int
    source_url: str
    original_title: str
    media_type: str
    is_animated: bool | None = None
    release_year: int | None = None
    end_year: int | None = None
    original_lang: str | None = None
    country_code: str | None = None
    imdb_tconst: str | None = None


@dataclass(frozen=True)
class TVmazeEpisodeRecord:
    """Normalized episode row ready for public.media_episodes."""

    season_number: int | None
    episode_number: int
    episode_code: str | None
    original_title: str | None
    air_year: int | None
    source_url: str


@dataclass(frozen=True)
class TVmazeCastRecord:
    """Normalized original cast entry linking an original actor and optional character."""

    actor_name: str
    actor_country_code: str | None
    actor_url: str
    character_name: str | None
    character_url: str | None
    is_voice: bool
    is_self: bool
    credit_order: int


@dataclass(frozen=True)
class TVmazeShowBundle:
    """Normalized show, episodes, and original cast ready for PostgreSQL loading."""

    show: TVmazeShowRecord
    episodes: list[TVmazeEpisodeRecord]
    cast: list[TVmazeCastRecord]
    discarded_episodes: int = 0
    discarded_cast: int = 0


def _clean_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split())
    return normalized or None


def _clean_url(value: Any, fallback: str) -> str:
    cleaned = _clean_text(value)
    if cleaned and URL_RE.match(cleaned):
        return cleaned
    return fallback


def _parse_year(raw_date: Any) -> int | None:
    text = _clean_text(raw_date)
    if not text:
        return None
    match = YEAR_RE.match(text)
    if not match:
        return None
    year = int(match.group(1))
    return year if MIN_VALID_YEAR <= year <= MAX_VALID_YEAR else None


def _parse_country_code(raw_country: Any) -> str | None:
    if isinstance(raw_country, dict):
        code = _clean_text(raw_country.get("code"))
    else:
        code = _clean_text(raw_country)
    if not code:
        return None
    upper = code.upper()
    return upper if ISO_COUNTRY_RE.match(upper) else None


def _parse_language(raw_lang: Any) -> str | None:
    cleaned = _clean_text(raw_lang)
    if not cleaned:
        return None
    return TVMAZE_LANGUAGE_MAP.get(cleaned.casefold())


def _parse_imdb_tconst(externals: Any) -> str | None:
    if not isinstance(externals, dict):
        return None
    raw = _clean_text(externals.get("imdb"))
    if raw and IMDB_TCONST_RE.match(raw):
        return raw
    return None


def _map_media_type(raw_type: Any) -> str:
    cleaned = (_clean_text(raw_type) or "").casefold()
    if cleaned == "documentary":
        return "documentary"
    if cleaned in {"scripted", "animation", "reality", "talk show", "game show", "variety", "news", "sports", "panel show"}:
        return "tv_series"
    return "tv_series"


def _detect_is_animated(raw_type: Any, raw_genres: Any) -> bool | None:
    cleaned_type = (_clean_text(raw_type) or "").casefold()
    genres = {
        g.casefold()
        for g in (raw_genres if isinstance(raw_genres, list) else [])
        if isinstance(g, str)
    }
    if cleaned_type == "animation" or "anime" in genres:
        return True
    if cleaned_type == "scripted":
        return False
    return None


def _format_episode_code(season: int | None, number: int) -> str:
    if season is not None:
        return f"S{season:02d}E{number:02d}"
    return f"E{number:02d}"


def transform_tvmaze_show(raw_payload: dict[str, Any]) -> TVmazeShowBundle | None:
    """Transform a raw TVmaze show payload (with optional _embedded episodes/cast)."""
    payload = strip_forbidden_fields(raw_payload)
    tvmaze_id = payload.get("id")
    original_title = _clean_text(payload.get("name"))
    if not isinstance(tvmaze_id, int) or tvmaze_id <= 0 or not original_title:
        logger.debug("Discarding TVmaze payload missing valid id or name.")
        return None

    fallback_show_url = f"https://www.tvmaze.com/shows/{tvmaze_id}"
    source_url = _clean_url(payload.get("url"), fallback_show_url)

    release_year = _parse_year(payload.get("premiered"))
    end_year = _parse_year(payload.get("ended"))
    if release_year is not None and end_year is not None and end_year < release_year:
        end_year = None

    network = payload.get("network") if isinstance(payload.get("network"), dict) else None
    web_channel = (
        payload.get("webChannel") if isinstance(payload.get("webChannel"), dict) else None
    )
    country_code = _parse_country_code(
        network.get("country") if network else None
    ) or _parse_country_code(web_channel.get("country") if web_channel else None)

    show = TVmazeShowRecord(
        tvmaze_id=tvmaze_id,
        source_url=source_url,
        original_title=original_title,
        media_type=_map_media_type(payload.get("type")),
        is_animated=_detect_is_animated(payload.get("type"), payload.get("genres")),
        release_year=release_year,
        end_year=end_year,
        original_lang=_parse_language(payload.get("language")),
        country_code=country_code,
        imdb_tconst=_parse_imdb_tconst(payload.get("externals")),
    )

    embedded = payload.get("_embedded") if isinstance(payload.get("_embedded"), dict) else {}

    # Episodes
    episodes_by_key: dict[tuple[int, int], TVmazeEpisodeRecord] = {}
    discarded_episodes = 0
    for ep in embedded.get("episodes", []) or []:
        if not isinstance(ep, dict):
            discarded_episodes += 1
            continue
        raw_num = ep.get("number")
        raw_season = ep.get("season")
        if not isinstance(raw_num, int) or raw_num < 0:
            # TVmaze significant/insignificant specials often carry number=None;
            # skip them rather than inventing synthetic episode numbers.
            discarded_episodes += 1
            continue
        season_num: int | None
        if isinstance(raw_season, int) and raw_season >= 0:
            season_num = raw_season
        else:
            season_num = None

        ep_id = ep.get("id")
        ep_fallback = (
            f"https://www.tvmaze.com/episodes/{ep_id}"
            if isinstance(ep_id, int) and ep_id > 0
            else source_url
        )
        rec = TVmazeEpisodeRecord(
            season_number=season_num,
            episode_number=raw_num,
            episode_code=_format_episode_code(season_num, raw_num),
            original_title=_clean_text(ep.get("name")),
            air_year=_parse_year(ep.get("airdate")),
            source_url=_clean_url(ep.get("url"), ep_fallback),
        )
        key = (-1 if season_num is None else season_num, raw_num)
        episodes_by_key.setdefault(key, rec)

    ordered_episodes = [episodes_by_key[k] for k in sorted(episodes_by_key)]

    # Main cast
    cast_by_key: dict[tuple[str, str], TVmazeCastRecord] = {}
    ordered_cast: list[TVmazeCastRecord] = []
    discarded_cast = 0
    order_counter = 0
    for item in embedded.get("cast", []) or []:
        if not isinstance(item, dict):
            discarded_cast += 1
            continue
        person = item.get("person") if isinstance(item.get("person"), dict) else None
        character = (
            item.get("character") if isinstance(item.get("character"), dict) else None
        )
        if person is None:
            discarded_cast += 1
            continue
        actor_name = _clean_text(person.get("name"))
        if not actor_name:
            discarded_cast += 1
            continue

        is_self = bool(item.get("self"))
        is_voice = bool(item.get("voice"))
        char_name = None if is_self else _clean_text(character.get("name") if character else None)

        person_id = person.get("id")
        actor_fallback = (
            f"https://www.tvmaze.com/people/{person_id}"
            if isinstance(person_id, int) and person_id > 0
            else source_url
        )
        actor_url = _clean_url(person.get("url"), actor_fallback)

        char_url: str | None = None
        if char_name is not None and character is not None:
            char_id = character.get("id")
            char_fallback = (
                f"https://www.tvmaze.com/characters/{char_id}"
                if isinstance(char_id, int) and char_id > 0
                else source_url
            )
            char_url = _clean_url(character.get("url"), char_fallback)

        dedupe_key = (actor_name.casefold(), (char_name or "").casefold())
        if dedupe_key in cast_by_key:
            continue

        order_counter += 1
        cast_rec = TVmazeCastRecord(
            actor_name=actor_name,
            actor_country_code=_parse_country_code(person.get("country")),
            actor_url=actor_url,
            character_name=char_name,
            character_url=char_url,
            is_voice=is_voice,
            is_self=is_self,
            credit_order=order_counter,
        )
        cast_by_key[dedupe_key] = cast_rec
        ordered_cast.append(cast_rec)

    return TVmazeShowBundle(
        show=show,
        episodes=ordered_episodes,
        cast=ordered_cast,
        discarded_episodes=discarded_episodes,
        discarded_cast=discarded_cast,
    )
