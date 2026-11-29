"""Idempotent PostgreSQL loader for TVmaze CC BY-SA 4.0 episodic metadata and provenance."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import psycopg

from etl.tvmaze.transform import (
    TVMAZE_ATTRIBUTION_TEXT,
    TVmazeShowBundle,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TVmazeLoadResult:
    """Row-level counts returned after loading one or more TVmaze show bundles."""

    media_inserted: int = 0
    media_updated: int = 0
    episodes_inserted: int = 0
    episodes_updated: int = 0
    characters_inserted: int = 0
    actors_inserted: int = 0
    actors_updated: int = 0
    cast_inserted: int = 0
    cast_updated: int = 0
    provenance_inserted: int = 0

    @property
    def total_inserted(self) -> int:
        return (
            self.media_inserted
            + self.episodes_inserted
            + self.characters_inserted
            + self.actors_inserted
            + self.cast_inserted
        )

    @property
    def total_updated(self) -> int:
        return (
            self.media_updated
            + self.episodes_updated
            + self.actors_updated
            + self.cast_updated
        )


def _record_tvmaze_provenance(
    cur: psycopg.Cursor[dict[str, Any]],
    *,
    entity_table: str,
    entity_id: int,
    source_url: str,
    run_id: int | None,
) -> int:
    """Insert a deduplicated CC BY-SA 4.0 provenance row for a TVmaze-sourced entity."""
    row = cur.execute(
        """
        INSERT INTO public.provenance_records (
            entity_table,
            entity_id,
            source_type,
            source_lang,
            source_license,
            source_url,
            attribution_text,
            etl_run_id
        )
        VALUES (%s, %s, 'tvmaze', 'en', 'CC-BY-SA-4.0', %s, %s, %s)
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
        (entity_table, entity_id, source_url, TVMAZE_ATTRIBUTION_TEXT, run_id),
    ).fetchone()
    return 1 if row is not None else 0


def _resolve_or_upsert_media_source(
    cur: psycopg.Cursor[dict[str, Any]],
    bundle: TVmazeShowBundle,
    *,
    run_ts: datetime,
    run_id: int | None,
) -> tuple[int, int, int, int]:
    """Resolve media_source by IMDb bridge ID or title+type+year; return (id, ins, upd, prov)."""
    show = bundle.show
    existing: dict[str, Any] | None = None

    if show.imdb_tconst is not None:
        existing = cur.execute(
            """
            SELECT id, original_title, media_type, is_animated, release_year, end_year,
                   original_lang, country_code, imdb_tconst, primary_source, is_verified
            FROM public.media_sources
            WHERE imdb_tconst = %s
            """,
            (show.imdb_tconst,),
        ).fetchone()

    if existing is None:
        existing = cur.execute(
            """
            SELECT id, original_title, media_type, is_animated, release_year, end_year,
                   original_lang, country_code, imdb_tconst, primary_source, is_verified
            FROM public.media_sources
            WHERE lower(btrim(original_title)) = lower(btrim(%s))
              AND media_type = %s
              AND (release_year IS NOT DISTINCT FROM %s)
            ORDER BY id
            LIMIT 1
            """,
            (show.original_title, show.media_type, show.release_year),
        ).fetchone()

    if existing is None:
        row = cur.execute(
            """
            INSERT INTO public.media_sources (
                original_title, media_type, is_animated, release_year, end_year,
                original_lang, country_code, imdb_tconst, primary_source, last_seen_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'tvmaze', %s)
            RETURNING id
            """,
            (
                show.original_title,
                show.media_type,
                show.is_animated,
                show.release_year,
                show.end_year,
                show.original_lang,
                show.country_code,
                show.imdb_tconst,
                run_ts,
            ),
        ).fetchone()
        assert row is not None
        media_id = int(row["id"])
        prov = _record_tvmaze_provenance(
            cur,
            entity_table="media_sources",
            entity_id=media_id,
            source_url=show.source_url,
            run_id=run_id,
        )
        return media_id, 1, 0, prov

    media_id = int(existing["id"])
    if existing["is_verified"]:
        cur.execute(
            "UPDATE public.media_sources SET last_seen_at = %s WHERE id = %s",
            (run_ts, media_id),
        )
        prov = _record_tvmaze_provenance(
            cur,
            entity_table="media_sources",
            entity_id=media_id,
            source_url=show.source_url,
            run_id=run_id,
        )
        return media_id, 0, 0, prov

    # Non-clobbering backfill: preserve existing Wikidata/curated fields and fill only NULLs.
    new_is_animated = (
        existing["is_animated"] if existing["is_animated"] is not None else show.is_animated
    )
    new_release_year = (
        existing["release_year"] if existing["release_year"] is not None else show.release_year
    )
    candidate_end = existing["end_year"] if existing["end_year"] is not None else show.end_year
    if (
        new_release_year is not None
        and candidate_end is not None
        and candidate_end < new_release_year
    ):
        candidate_end = existing["end_year"]
    new_original_lang = (
        existing["original_lang"] if existing["original_lang"] is not None else show.original_lang
    )
    new_country_code = (
        existing["country_code"] if existing["country_code"] is not None else show.country_code
    )
    new_imdb = (
        existing["imdb_tconst"] if existing["imdb_tconst"] is not None else show.imdb_tconst
    )

    changed = (
        existing["is_animated"],
        existing["release_year"],
        existing["end_year"],
        existing["original_lang"],
        existing["country_code"],
        existing["imdb_tconst"],
    ) != (
        new_is_animated,
        new_release_year,
        candidate_end,
        new_original_lang,
        new_country_code,
        new_imdb,
    )
    if changed:
        cur.execute(
            """
            UPDATE public.media_sources
            SET is_animated = %s,
                release_year = %s,
                end_year = %s,
                original_lang = %s,
                country_code = %s,
                imdb_tconst = %s,
                last_seen_at = %s,
                updated_at = NOW()
            WHERE id = %s
            """,
            (
                new_is_animated,
                new_release_year,
                candidate_end,
                new_original_lang,
                new_country_code,
                new_imdb,
                run_ts,
                media_id,
            ),
        )
        prov = _record_tvmaze_provenance(
            cur,
            entity_table="media_sources",
            entity_id=media_id,
            source_url=show.source_url,
            run_id=run_id,
        )
        return media_id, 0, 1, prov

    cur.execute(
        "UPDATE public.media_sources SET last_seen_at = %s WHERE id = %s",
        (run_ts, media_id),
    )
    prov = _record_tvmaze_provenance(
        cur,
        entity_table="media_sources",
        entity_id=media_id,
        source_url=show.source_url,
        run_id=run_id,
    )
    return media_id, 0, 0, prov


def load_tvmaze_bundles(
    conn: psycopg.Connection[dict[str, Any]],
    bundles: Sequence[TVmazeShowBundle],
    *,
    run_id: int | None = None,
    seen_at: datetime | None = None,
) -> TVmazeLoadResult:
    """Idempotently load TVmaze show, episode, character, and original cast bundles."""
    if not bundles:
        return TVmazeLoadResult()

    run_ts = seen_at or datetime.now(timezone.utc)
    media_ins = media_upd = 0
    ep_ins = ep_upd = 0
    char_ins = 0
    actor_ins = actor_upd = 0
    cast_ins = cast_upd = 0
    prov_ins = 0

    with conn.cursor() as cur:
        # Cache existing original_actors deterministically by lower(btrim(display_name))
        existing_actors_rows = cur.execute(
            """
            SELECT id, display_name, country_code, is_verified
            FROM public.original_actors
            ORDER BY id
            """
        ).fetchall()
        actors_by_name: dict[str, dict[str, Any]] = {}
        for row in existing_actors_rows:
            key = str(row["display_name"]).strip().lower()
            actors_by_name.setdefault(key, row)

        for bundle in bundles:
            media_id, m_ins, m_upd, m_prov = _resolve_or_upsert_media_source(
                cur, bundle, run_ts=run_ts, run_id=run_id
            )
            media_ins += m_ins
            media_upd += m_upd
            prov_ins += m_prov

            # 1. Episodes
            if bundle.episodes:
                existing_ep_rows = cur.execute(
                    """
                    SELECT id, COALESCE(season_number, -1) AS season_key, episode_number,
                           episode_code, original_title, air_year, is_verified
                    FROM public.media_episodes
                    WHERE media_source_id = %s
                    """,
                    (media_id,),
                ).fetchall()
                ep_by_key = {
                    (int(row["season_key"]), int(row["episode_number"])): row
                    for row in existing_ep_rows
                }
                unchanged_ep_ids: list[int] = []

                for ep in bundle.episodes:
                    ep_key = (
                        -1 if ep.season_number is None else ep.season_number,
                        ep.episode_number,
                    )
                    existing_ep = ep_by_key.get(ep_key)
                    if existing_ep is None:
                        inserted_ep = cur.execute(
                            """
                            INSERT INTO public.media_episodes (
                                media_source_id, season_number, episode_number,
                                episode_code, original_title, air_year,
                                primary_source, last_seen_at
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, 'tvmaze', %s)
                            RETURNING id
                            """,
                            (
                                media_id,
                                ep.season_number,
                                ep.episode_number,
                                ep.episode_code,
                                ep.original_title,
                                ep.air_year,
                                run_ts,
                            ),
                        ).fetchone()
                        assert inserted_ep is not None
                        ep_id = int(inserted_ep["id"])
                        ep_ins += 1
                        prov_ins += _record_tvmaze_provenance(
                            cur,
                            entity_table="media_episodes",
                            entity_id=ep_id,
                            source_url=ep.source_url,
                            run_id=run_id,
                        )
                    elif existing_ep["is_verified"]:
                        unchanged_ep_ids.append(int(existing_ep["id"]))
                    else:
                        new_code = existing_ep["episode_code"] or ep.episode_code
                        new_title = existing_ep["original_title"] or ep.original_title
                        new_air = (
                            existing_ep["air_year"]
                            if existing_ep["air_year"] is not None
                            else ep.air_year
                        )
                        if (
                            existing_ep["episode_code"],
                            existing_ep["original_title"],
                            existing_ep["air_year"],
                        ) != (new_code, new_title, new_air):
                            cur.execute(
                                """
                                UPDATE public.media_episodes
                                SET episode_code = %s,
                                    original_title = %s,
                                    air_year = %s,
                                    last_seen_at = %s,
                                    updated_at = NOW()
                                WHERE id = %s
                                """,
                                (new_code, new_title, new_air, run_ts, existing_ep["id"]),
                            )
                            ep_upd += 1
                            prov_ins += _record_tvmaze_provenance(
                                cur,
                                entity_table="media_episodes",
                                entity_id=int(existing_ep["id"]),
                                source_url=ep.source_url,
                                run_id=run_id,
                            )
                        else:
                            unchanged_ep_ids.append(int(existing_ep["id"]))

                if unchanged_ep_ids:
                    cur.execute(
                        """
                        UPDATE public.media_episodes
                        SET last_seen_at = %s
                        WHERE id = ANY(%s)
                          AND (last_seen_at IS NULL OR last_seen_at < %s)
                        """,
                        (run_ts, unchanged_ep_ids, run_ts),
                    )

            # 2. Characters + Original Actors + Media Original Cast
            if bundle.cast:
                existing_char_rows = cur.execute(
                    """
                    SELECT id, name
                    FROM public.characters
                    WHERE media_source_id = %s
                    ORDER BY id
                    """,
                    (media_id,),
                ).fetchall()
                chars_by_name: dict[str, int] = {}
                for row in existing_char_rows:
                    chars_by_name.setdefault(str(row["name"]).strip().lower(), int(row["id"]))

                existing_cast_rows = cur.execute(
                    """
                    SELECT id, original_actor_id, COALESCE(character_id, -1) AS char_key,
                           billing_section, credit_order, is_verified
                    FROM public.media_original_cast
                    WHERE media_source_id = %s
                      AND COALESCE(lower(btrim(episode_range)), '') = ''
                    """,
                    (media_id,),
                ).fetchall()
                cast_by_key = {
                    (int(row["original_actor_id"]), int(row["char_key"])): row
                    for row in existing_cast_rows
                }
                unchanged_cast_ids: list[int] = []

                for entry in bundle.cast:
                    actor_key = entry.actor_name.strip().lower()
                    existing_actor = actors_by_name.get(actor_key)
                    if existing_actor is None:
                        inserted_actor = cur.execute(
                            """
                            INSERT INTO public.original_actors (
                                display_name, sort_name, country_code,
                                primary_source, last_seen_at
                            )
                            VALUES (%s, %s, %s, 'tvmaze', %s)
                            RETURNING id, display_name, country_code, is_verified
                            """,
                            (
                                entry.actor_name,
                                entry.actor_name,
                                entry.actor_country_code,
                                run_ts,
                            ),
                        ).fetchone()
                        assert inserted_actor is not None
                        actors_by_name[actor_key] = inserted_actor
                        actor_id = int(inserted_actor["id"])
                        actor_ins += 1
                        prov_ins += _record_tvmaze_provenance(
                            cur,
                            entity_table="original_actors",
                            entity_id=actor_id,
                            source_url=entry.actor_url,
                            run_id=run_id,
                        )
                    else:
                        actor_id = int(existing_actor["id"])
                        if (
                            not existing_actor["is_verified"]
                            and existing_actor["country_code"] is None
                            and entry.actor_country_code is not None
                        ):
                            cur.execute(
                                """
                                UPDATE public.original_actors
                                SET country_code = %s,
                                    last_seen_at = %s,
                                    updated_at = NOW()
                                WHERE id = %s
                                """,
                                (entry.actor_country_code, run_ts, actor_id),
                            )
                            existing_actor["country_code"] = entry.actor_country_code
                            actor_upd += 1
                            prov_ins += _record_tvmaze_provenance(
                                cur,
                                entity_table="original_actors",
                                entity_id=actor_id,
                                source_url=entry.actor_url,
                                run_id=run_id,
                            )
                        else:
                            cur.execute(
                                "UPDATE public.original_actors SET last_seen_at = %s WHERE id = %s",
                                (run_ts, actor_id),
                            )

                    char_id: int | None = None
                    if entry.character_name is not None:
                        char_key_str = entry.character_name.strip().lower()
                        char_id = chars_by_name.get(char_key_str)
                        if char_id is None:
                            inserted_char = cur.execute(
                                """
                                INSERT INTO public.characters (
                                    name, media_source_id, primary_source, last_seen_at
                                )
                                VALUES (%s, %s, 'tvmaze', %s)
                                RETURNING id
                                """,
                                (entry.character_name, media_id, run_ts),
                            ).fetchone()
                            assert inserted_char is not None
                            char_id = int(inserted_char["id"])
                            chars_by_name[char_key_str] = char_id
                            char_ins += 1
                            prov_ins += _record_tvmaze_provenance(
                                cur,
                                entity_table="characters",
                                entity_id=char_id,
                                source_url=entry.character_url or bundle.show.source_url,
                                run_id=run_id,
                            )

                    billing = "Voice Cast" if entry.is_voice else "Main Cast"
                    cast_key = (actor_id, -1 if char_id is None else char_id)
                    existing_cast = cast_by_key.get(cast_key)
                    if existing_cast is None:
                        inserted_cast = cur.execute(
                            """
                            INSERT INTO public.media_original_cast (
                                media_source_id, original_actor_id, character_id,
                                billing_section, credit_order, source, last_seen_at
                            )
                            VALUES (%s, %s, %s, %s, %s, 'tvmaze', %s)
                            RETURNING id
                            """,
                            (
                                media_id,
                                actor_id,
                                char_id,
                                billing,
                                entry.credit_order,
                                run_ts,
                            ),
                        ).fetchone()
                        assert inserted_cast is not None
                        cast_id = int(inserted_cast["id"])
                        cast_by_key[cast_key] = {
                            "id": cast_id,
                            "original_actor_id": actor_id,
                            "char_key": cast_key[1],
                            "billing_section": billing,
                            "credit_order": entry.credit_order,
                            "is_verified": False,
                        }
                        cast_ins += 1
                        prov_ins += _record_tvmaze_provenance(
                            cur,
                            entity_table="media_original_cast",
                            entity_id=cast_id,
                            source_url=bundle.show.source_url,
                            run_id=run_id,
                        )
                    elif existing_cast["is_verified"]:
                        unchanged_cast_ids.append(int(existing_cast["id"]))
                    else:
                        new_billing = existing_cast["billing_section"] or billing
                        new_order = (
                            existing_cast["credit_order"]
                            if existing_cast["credit_order"] is not None
                            else entry.credit_order
                        )
                        if (
                            existing_cast["billing_section"],
                            existing_cast["credit_order"],
                        ) != (new_billing, new_order):
                            cur.execute(
                                """
                                UPDATE public.media_original_cast
                                SET billing_section = %s,
                                    credit_order = %s,
                                    last_seen_at = %s,
                                    updated_at = NOW()
                                WHERE id = %s
                                """,
                                (new_billing, new_order, run_ts, existing_cast["id"]),
                            )
                            cast_upd += 1
                            prov_ins += _record_tvmaze_provenance(
                                cur,
                                entity_table="media_original_cast",
                                entity_id=int(existing_cast["id"]),
                                source_url=bundle.show.source_url,
                                run_id=run_id,
                            )
                        else:
                            unchanged_cast_ids.append(int(existing_cast["id"]))

                if unchanged_cast_ids:
                    cur.execute(
                        """
                        UPDATE public.media_original_cast
                        SET last_seen_at = %s
                        WHERE id = ANY(%s)
                          AND (last_seen_at IS NULL OR last_seen_at < %s)
                        """,
                        (run_ts, unchanged_cast_ids, run_ts),
                    )

    return TVmazeLoadResult(
        media_inserted=media_ins,
        media_updated=media_upd,
        episodes_inserted=ep_ins,
        episodes_updated=ep_upd,
        characters_inserted=char_ins,
        actors_inserted=actor_ins,
        actors_updated=actor_upd,
        cast_inserted=cast_ins,
        cast_updated=cast_upd,
        provenance_inserted=prov_ins,
    )
