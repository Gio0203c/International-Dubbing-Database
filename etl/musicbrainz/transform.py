"""Defensive normalization of MusicBrainz Core Data (CC0-1.0) artist records."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from etl.musicbrainz.extract import MBID_RE, strip_supplementary_fields
from etl.wikidata.satellites import LOCALE_RE
from etl.wikidata.transform import (
    ISO_COUNTRY_RE,
    PartialDate,
    is_lifespan_order_valid,
    is_valid_partial_date,
)

logger = logging.getLogger(__name__)

MB_DATE_RE = re.compile(r"^([0-9]{4})(?:-([0-9]{2})(?:-([0-9]{2}))?)?$")

MB_ATTRIBUTION_TEXT = (
    "MusicBrainz Core Data (https://musicbrainz.org/doc/About/Data_License) — CC0-1.0"
)

MB_GENDER_MAP: dict[str, str] = {
    "female": "female",
    "male": "male",
    "non-binary": "non_binary",
    "other": "other",
}

MB_ALIAS_TYPE_MAP: dict[str, str] = {
    "legal name": "legal_name",
    "artist name": "stage_name",
    "search hint": "other",
}


@dataclass(frozen=True)
class MusicBrainzAliasRecord:
    """Normalized artist alias from MusicBrainz Core Data (CC0-1.0)."""

    alias_name: str
    alias_type: str = "other"
    locale: str | None = None


@dataclass(frozen=True)
class MusicBrainzArtistRecord:
    """Normalized speaker enrichment record from MusicBrainz Core Data (CC0-1.0)."""

    mbid: str
    source_url: str
    name: str
    sort_name: str | None = None
    legal_name: str | None = None
    gender: str | None = None
    country_code: str | None = None
    birth_year: int | None = None
    birth_month: int | None = None
    birth_day: int | None = None
    death_year: int | None = None
    death_month: int | None = None
    death_day: int | None = None
    aliases: tuple[MusicBrainzAliasRecord, ...] = ()


def _clean_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split())
    return normalized or None


def _parse_mb_partial_date(raw_date: Any) -> PartialDate:
    text = _clean_text(raw_date)
    if not text:
        return PartialDate()
    match = MB_DATE_RE.match(text)
    if not match:
        return PartialDate()
    year = int(match.group(1))
    month = int(match.group(2)) if match.group(2) else None
    day = int(match.group(3)) if match.group(3) else None
    if is_valid_partial_date(year, month, day):
        return PartialDate(year=year, month=month, day=day)
    if month is not None and is_valid_partial_date(year, month, None):
        return PartialDate(year=year, month=month)
    if is_valid_partial_date(year, None, None):
        return PartialDate(year=year)
    return PartialDate()


def _normalize_mb_locale(raw_locale: Any) -> str | None:
    text = _clean_text(raw_locale)
    if not text:
        return None
    # MusicBrainz uses underscore locales like 'en_US' or 'ja_JP' -> convert to BCP-47 hyphen
    normalized = text.replace("_", "-")
    parts = normalized.split("-")
    if len(parts) == 1:
        candidate = parts[0].lower()
    elif len(parts) == 2 and len(parts[1]) == 2:
        candidate = f"{parts[0].lower()}-{parts[1].upper()}"
    elif len(parts) == 2 and len(parts[1]) == 4:
        candidate = f"{parts[0].lower()}-{parts[1].title()}"
    elif len(parts) == 3:
        candidate = f"{parts[0].lower()}-{parts[1].title()}-{parts[2].upper()}"
    else:
        return None
    return candidate if LOCALE_RE.match(candidate) else None


def transform_musicbrainz_artist(raw_payload: dict[str, Any]) -> MusicBrainzArtistRecord | None:
    """Transform a raw MusicBrainz Core artist payload into a validated enrichment record."""
    payload = strip_supplementary_fields(raw_payload)

    # Only enrich human individuals ('Person' or unset type); skip bands/groups/characters
    artist_type = (_clean_text(payload.get("type")) or "").casefold()
    if artist_type and artist_type != "person":
        logger.debug("Skipping non-Person MusicBrainz artist type=%r", artist_type)
        return None

    raw_id = _clean_text(payload.get("id"))
    name = _clean_text(payload.get("name"))
    if not raw_id or not MBID_RE.match(raw_id) or not name:
        return None

    mbid = raw_id.lower()
    source_url = f"https://musicbrainz.org/artist/{mbid}"
    sort_name = _clean_text(payload.get("sort-name"))

    raw_gender = (_clean_text(payload.get("gender")) or "").casefold()
    gender = MB_GENDER_MAP.get(raw_gender)

    raw_country = _clean_text(payload.get("country"))
    country_code = (
        raw_country.upper()
        if raw_country and ISO_COUNTRY_RE.match(raw_country.upper())
        else None
    )

    life_span = payload.get("life-span") if isinstance(payload.get("life-span"), dict) else {}
    birth = _parse_mb_partial_date(life_span.get("begin"))
    death = _parse_mb_partial_date(life_span.get("end"))
    if not is_lifespan_order_valid(birth, death):
        birth = PartialDate()
        death = PartialDate()

    aliases_by_key: dict[tuple[str, str], MusicBrainzAliasRecord] = {}
    legal_name: str | None = None
    for item in payload.get("aliases", []) or []:
        if not isinstance(item, dict):
            continue
        alias_name = _clean_text(item.get("name"))
        if not alias_name:
            continue
        raw_type = (_clean_text(item.get("type")) or "").casefold()
        alias_type = MB_ALIAS_TYPE_MAP.get(raw_type, "other")
        locale = _normalize_mb_locale(item.get("locale"))

        if alias_type == "legal_name" and legal_name is None:
            if alias_name.casefold() != name.casefold():
                legal_name = alias_name

        key = (alias_name.casefold(), locale or "")
        if key not in aliases_by_key:
            aliases_by_key[key] = MusicBrainzAliasRecord(
                alias_name=alias_name,
                alias_type=alias_type,
                locale=locale,
            )

    ordered_aliases = tuple(aliases_by_key[k] for k in sorted(aliases_by_key))
    return MusicBrainzArtistRecord(
        mbid=mbid,
        source_url=source_url,
        name=name,
        sort_name=sort_name,
        legal_name=legal_name,
        gender=gender,
        country_code=country_code,
        birth_year=birth.year,
        birth_month=birth.month,
        birth_day=birth.day,
        death_year=death.year,
        death_month=death.month,
        death_day=death.day,
        aliases=ordered_aliases,
    )
