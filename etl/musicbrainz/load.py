"""Conservative, idempotent PostgreSQL loader for MusicBrainz Core (CC0-1.0) enrichment."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import psycopg

from etl.musicbrainz.transform import (
    MB_ATTRIBUTION_TEXT,
    MusicBrainzArtistRecord,
)
from etl.wikidata.load import _merge_partial_date
from etl.wikidata.transform import PartialDate, is_lifespan_order_valid

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MusicBrainzLoadResult:
    """Row-level counts returned after loading MusicBrainz Core enrichment records."""

    speakers_matched: int = 0
    speakers_updated: int = 0
    aliases_inserted: int = 0
    provenance_inserted: int = 0
    unmatched_mbids: int = 0


def _record_mb_provenance(
    cur: psycopg.Cursor[dict[str, Any]],
    *,
    entity_table: str,
    entity_id: int,
    source_url: str,
    run_id: int | None,
) -> int:
    """Insert a deduplicated CC0-1.0 provenance row for a MusicBrainz Core record."""
    row = cur.execute(
        """
        INSERT INTO public.provenance_records (
            entity_table,
            entity_id,
            source_type,
            source_license,
            source_url,
            attribution_text,
            etl_run_id
        )
        VALUES (%s, %s, 'musicbrainz_core', 'CC0-1.0', %s, %s, %s)
        ON CONFLICT (
            entity_table,
            entity_id,
            COALESCE(field_name, ''),
            source_type,
            COALESCE(source_url, ''),
            COALESCE(source_revision_id, ''),
            COALESCE(distribution_edition, ''),
            COALESCE(credit_timecode, '')
        ) DO NOTHING
        RETURNING id
        """,
        (entity_table, entity_id, source_url, MB_ATTRIBUTION_TEXT, run_id),
    ).fetchone()
    return 1 if row is not None else 0


def load_musicbrainz_enrichment(
    conn: psycopg.Connection[dict[str, Any]],
    records: Sequence[MusicBrainzArtistRecord],
    *,
    run_id: int | None = None,
    seen_at: datetime | None = None,
) -> MusicBrainzLoadResult:
    """Conservatively backfill NULL speaker fields and aliases from MusicBrainz Core (CC0-1.0).

    Matches existing speakers strictly via public.speaker_external_ids
    (provider = 'musicbrainz'). Never overwrites verified rows or existing
    non-null Wikidata fields; only upgrades sort_name when it currently equals
    display_name.
    """
    if not records:
        return MusicBrainzLoadResult()

    run_ts = seen_at or datetime.now(timezone.utc)
    mbids = sorted({r.mbid for r in records})

    speakers_matched = 0
    speakers_updated = 0
    aliases_inserted = 0
    provenance_inserted = 0
    unmatched_mbids = 0

    with conn.cursor() as cur:
        rows = cur.execute(
            """
            SELECT
                e.external_id AS mbid,
                s.id,
                s.display_name,
                s.sort_name,
                s.legal_name,
                s.birth_year,
                s.birth_month,
                s.birth_day,
                s.death_year,
                s.death_month,
                s.death_day,
                s.gender,
                s.country_code,
                s.is_verified
            FROM public.speaker_external_ids e
            JOIN public.speakers s ON s.id = e.speaker_id
            WHERE e.provider = 'musicbrainz'
              AND lower(e.external_id) = ANY(%s)
            ORDER BY s.id
            """,
            (mbids,),
        ).fetchall()

        speaker_by_mbid: dict[str, dict[str, Any]] = {}
        for row in rows:
            speaker_by_mbid.setdefault(str(row["mbid"]).strip().lower(), row)

        matched_ids = sorted({int(row["id"]) for row in speaker_by_mbid.values()})
        existing_aliases: set[tuple[int, str, str]] = set()
        if matched_ids:
            alias_rows = cur.execute(
                """
                SELECT speaker_id, alias_name, locale
                FROM public.speaker_aliases
                WHERE speaker_id = ANY(%s)
                """,
                (matched_ids,),
            ).fetchall()
            for arow in alias_rows:
                existing_aliases.add(
                    (
                        int(arow["speaker_id"]),
                        str(arow["alias_name"]).strip().lower(),
                        arow["locale"] or "",
                    )
                )

        for rec in records:
            speaker = speaker_by_mbid.get(rec.mbid)
            if speaker is None:
                unmatched_mbids += 1
                continue

            speakers_matched += 1
            speaker_id = int(speaker["id"])

            if not speaker["is_verified"]:
                new_sort_name = speaker["sort_name"]
                if (
                    speaker["sort_name"] == speaker["display_name"]
                    and rec.sort_name
                    and rec.sort_name != speaker["display_name"]
                ):
                    new_sort_name = rec.sort_name

                new_legal_name = speaker["legal_name"] or rec.legal_name
                new_gender = speaker["gender"] or rec.gender
                new_country = speaker["country_code"] or rec.country_code

                existing_birth = PartialDate(
                    speaker["birth_year"], speaker["birth_month"], speaker["birth_day"]
                )
                incoming_birth = PartialDate(
                    rec.birth_year, rec.birth_month, rec.birth_day
                )
                existing_death = PartialDate(
                    speaker["death_year"], speaker["death_month"], speaker["death_day"]
                )
                incoming_death = PartialDate(
                    rec.death_year, rec.death_month, rec.death_day
                )
                # Conservative merge: existing Wikidata values always take precedence
                merged_birth = _merge_partial_date(
                    existing_birth, incoming_birth, is_verified=True
                )
                merged_death = _merge_partial_date(
                    existing_death, incoming_death, is_verified=True
                )
                if not is_lifespan_order_valid(merged_birth, merged_death):
                    merged_birth = existing_birth
                    merged_death = existing_death

                changed = (
                    speaker["sort_name"],
                    speaker["legal_name"],
                    speaker["gender"],
                    speaker["country_code"],
                    speaker["birth_year"],
                    speaker["birth_month"],
                    speaker["birth_day"],
                    speaker["death_year"],
                    speaker["death_month"],
                    speaker["death_day"],
                ) != (
                    new_sort_name,
                    new_legal_name,
                    new_gender,
                    new_country,
                    merged_birth.year,
                    merged_birth.month,
                    merged_birth.day,
                    merged_death.year,
                    merged_death.month,
                    merged_death.day,
                )
                if changed:
                    cur.execute(
                        """
                        UPDATE public.speakers
                        SET sort_name = %s,
                            legal_name = %s,
                            gender = %s,
                            country_code = %s,
                            birth_year = %s,
                            birth_month = %s,
                            birth_day = %s,
                            death_year = %s,
                            death_month = %s,
                            death_day = %s,
                            last_seen_at = %s,
                            updated_at = NOW()
                        WHERE id = %s
                        """,
                        (
                            new_sort_name,
                            new_legal_name,
                            new_gender,
                            new_country,
                            merged_birth.year,
                            merged_birth.month,
                            merged_birth.day,
                            merged_death.year,
                            merged_death.month,
                            merged_death.day,
                            run_ts,
                            speaker_id,
                        ),
                    )
                    speakers_updated += 1
                    provenance_inserted += _record_mb_provenance(
                        cur,
                        entity_table="speakers",
                        entity_id=speaker_id,
                        source_url=rec.source_url,
                        run_id=run_id,
                    )

            # Aliases (insert only new distinct aliases; skip duplicates of display_name)
            for alias in rec.aliases:
                if alias.alias_name.casefold() == str(speaker["display_name"]).casefold():
                    continue
                akey = (speaker_id, alias.alias_name.strip().lower(), alias.locale or "")
                if akey in existing_aliases:
                    continue
                inserted_alias = cur.execute(
                    """
                    INSERT INTO public.speaker_aliases (
                        speaker_id, alias_name, alias_type, locale, source, last_seen_at
                    )
                    VALUES (%s, %s, %s, %s, 'musicbrainz_core', %s)
                    RETURNING id
                    """,
                    (
                        speaker_id,
                        alias.alias_name,
                        alias.alias_type,
                        alias.locale,
                        run_ts,
                    ),
                ).fetchone()
                assert inserted_alias is not None
                existing_aliases.add(akey)
                aliases_inserted += 1
                provenance_inserted += _record_mb_provenance(
                    cur,
                    entity_table="speaker_aliases",
                    entity_id=int(inserted_alias["id"]),
                    source_url=rec.source_url,
                    run_id=run_id,
                )

    return MusicBrainzLoadResult(
        speakers_matched=speakers_matched,
        speakers_updated=speakers_updated,
        aliases_inserted=aliases_inserted,
        provenance_inserted=provenance_inserted,
        unmatched_mbids=unmatched_mbids,
    )
