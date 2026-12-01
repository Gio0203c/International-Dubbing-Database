"""Wikidata (CC0-1.0) multilingual episode title extractor, transformer, and loader."""

from __future__ import annotations

import logging
import re
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import psycopg

from etl.wikidata.transform import clean_text, parse_qid, parse_year

LOGGER = logging.getLogger(__name__)

WIKIDATA_EPISODE_ATTRIBUTION = (
    "Wikidata contributors (CC0 1.0 Universal Public Domain Dedication)."
)
DEFAULT_EPISODE_LANGS: tuple[str, ...] = (
    "it",
    "en",
    "fr",
    "de",
    "es",
    "pt",
    "ja",
    "ko",
)
MIN_INTER_REQUEST_DELAY = 0.5
DEFAULT_INTER_REQUEST_DELAY = 0.6

QID_RE = re.compile(r"^Q[1-9][0-9]*$")
IMDB_TCONST_RE = re.compile(r"^tt[0-9]+$")
LANG_TAG_RE = re.compile(r"^([a-z]{2})(?:-([a-zA-Z]{2}|[0-9]{3}))?$")
QID_LIKE_LABEL_RE = re.compile(r"^Q[0-9]+$")
NON_ALNUM_RE = re.compile(r"[^\w\s]", re.UNICODE)
WHITESPACE_RE = re.compile(r"\s+")

MIN_AIR_YEAR = 1880
MAX_AIR_YEAR = 2100
MAX_SMALLINT = 32767


@dataclass(frozen=True)
class LocalizedEpisodeTitle:
    """Normalized localized episode title for public.media_episode_titles."""

    lang_code: str
    region_code: str | None
    localized_title: str


@dataclass(frozen=True)
class WikidataEpisodeRecord:
    """Normalized Wikidata episode record with matching keys and localized titles."""

    series_qid: str
    episode_qid: str
    season_number: int | None
    episode_number: int | None
    overall_episode_number: int | None
    air_year: int | None
    imdb_tconst: str | None
    titles: tuple[LocalizedEpisodeTitle, ...]


@dataclass
class EpisodeTitlesLoadResult:
    """Row-level counters accumulated across one or more series loads."""

    series_processed: int = 0
    media_qids_filled: int = 0
    episodes_matched: int = 0
    episodes_enriched: int = 0
    titles_inserted: int = 0
    titles_updated: int = 0
    titles_skipped_verified: int = 0
    provenance_inserted: int = 0
    unmatched_episodes: int = 0

    def add(self, other: EpisodeTitlesLoadResult) -> None:
        """Accumulate counters from another result in place."""
        self.series_processed += other.series_processed
        self.media_qids_filled += other.media_qids_filled
        self.episodes_matched += other.episodes_matched
        self.episodes_enriched += other.episodes_enriched
        self.titles_inserted += other.titles_inserted
        self.titles_updated += other.titles_updated
        self.titles_skipped_verified += other.titles_skipped_verified
        self.provenance_inserted += other.provenance_inserted
        self.unmatched_episodes += other.unmatched_episodes


def _validate_langs(langs: Sequence[str]) -> tuple[str, ...]:
    cleaned: list[str] = []
    for raw in langs:
        code = raw.strip().lower()
        if not re.fullmatch(r"[a-z]{2}", code):
            raise ValueError(f"Invalid ISO 639-1 language code: {raw!r}")
        if code not in cleaned:
            cleaned.append(code)
    if not cleaned:
        raise ValueError("At least one ISO 639-1 language code is required.")
    return tuple(cleaned)


def build_resolve_series_qids_query(imdb_tconsts: Sequence[str]) -> str:
    """Build a SPARQL query resolving IMDb tt-IDs to non-episode series QIDs."""
    validated: list[str] = []
    for raw in imdb_tconsts:
        tconst = raw.strip()
        if not IMDB_TCONST_RE.fullmatch(tconst):
            raise ValueError(f"Invalid IMDb tconst: {raw!r}")
        if tconst not in validated:
            validated.append(tconst)
    if not validated:
        raise ValueError("At least one IMDb tconst is required.")

    values_block = " ".join(f'"{t}"' for t in validated)
    return (
        "SELECT DISTINCT ?imdb ?series WHERE {\n"
        f"  VALUES ?imdb {{ {values_block} }}\n"
        "  ?series wdt:P345 ?imdb .\n"
        "  FILTER NOT EXISTS { ?series wdt:P31 wd:Q21191270 }\n"
        "}\n"
    )


def build_series_episodes_query(
    series_qid: str,
    langs: Sequence[str] = DEFAULT_EPISODE_LANGS,
) -> str:
    """Build a WDQS SPARQL query fetching episodes and localized titles for a series."""
    qid = series_qid.strip()
    if not QID_RE.fullmatch(qid):
        raise ValueError(f"Invalid Wikidata series QID: {series_qid!r}")
    valid_langs = _validate_langs(langs)
    lang_list = ", ".join(f'"{code}"' for code in valid_langs)

    return (
        "SELECT DISTINCT ?episode ?imdb ?pubDate ?seasonNum ?epInSeason ?overallNum ?labelVal WHERE {\n"
        "  {\n"
        f"    ?episode wdt:P179 wd:{qid} .\n"
        "    FILTER NOT EXISTS { ?episode wdt:P31 wd:Q3464665 }\n"
        "    {\n"
        "      ?episode wdt:P4908 [] .\n"
        "    } UNION {\n"
        "      VALUES ?epType { wd:Q21191270 wd:Q1983062 wd:Q1261214 wd:Q65963104 }\n"
        "      ?episode wdt:P31 ?epType .\n"
        "    }\n"
        "  } UNION {\n"
        f"    ?season wdt:P179 wd:{qid} ;\n"
        "            wdt:P31 wd:Q3464665 .\n"
        "    ?episode wdt:P4908 ?season .\n"
        "  }\n"
        "  OPTIONAL { ?episode wdt:P345 ?imdb . }\n"
        "  OPTIONAL { ?episode wdt:P577 ?pubDate . }\n"
        "  OPTIONAL {\n"
        "    ?episode p:P4908 ?p4908Stmt .\n"
        "    ?p4908Stmt ps:P4908 ?epSeason .\n"
        f"    ?epSeason wdt:P179 wd:{qid} .\n"
        "    OPTIONAL { ?p4908Stmt pq:P1545 ?epInSeason . }\n"
        "    OPTIONAL {\n"
        "      ?epSeason p:P179 ?seasonSeriesStmt .\n"
        f"      ?seasonSeriesStmt ps:P179 wd:{qid} ;\n"
        "                        pq:P1545 ?seasonNumFromQual .\n"
        "    }\n"
        "    OPTIONAL { ?epSeason wdt:P1545 ?seasonNumDirect . }\n"
        "    BIND(COALESCE(?seasonNumFromQual, ?seasonNumDirect) AS ?seasonNum)\n"
        "  }\n"
        "  OPTIONAL {\n"
        "    ?episode p:P179 ?p179Stmt .\n"
        f"    ?p179Stmt ps:P179 wd:{qid} ;\n"
        "              pq:P1545 ?overallNum .\n"
        "  }\n"
        "  {\n"
        "    ?episode rdfs:label ?labelVal .\n"
        "  } UNION {\n"
        "    ?episode wdt:P1476 ?labelVal .\n"
        "  }\n"
        f"  FILTER(LANG(?labelVal) IN ({lang_list}) || LCASE(REPLACE(LANG(?labelVal), \"-.*$\", \"\")) IN ({lang_list}))\n"
        "}\n"
    )


def normalize_title_for_match(title: str) -> str:
    """Normalize an episode title for deterministic case/punctuation-insensitive matching."""
    nfkc = unicodedata.normalize("NFKC", title).lower()
    stripped = NON_ALNUM_RE.sub(" ", nfkc)
    return WHITESPACE_RE.sub(" ", stripped).strip()


def parse_lang_tag(raw_tag: str) -> tuple[str, str | None] | None:
    """Parse a BCP-47 language tag into (lang_code, region_code)."""
    cleaned = raw_tag.strip().lower()
    match = LANG_TAG_RE.fullmatch(cleaned)
    if not match:
        return None
    lang_code = match.group(1)
    raw_region = match.group(2)
    region_code = raw_region.upper() if raw_region else None
    return lang_code, region_code


def parse_non_negative_int(raw: str | None) -> int | None:
    """Parse a non-negative integer within PostgreSQL SMALLINT bounds (0..32767)."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned.isdigit():
        return None
    value = int(cleaned)
    if 0 <= value <= MAX_SMALLINT:
        return value
    return None


def _cell_value(binding: dict[str, Any], key: str) -> str | None:
    cell = binding.get(key)
    if not isinstance(cell, dict):
        return None
    val = cell.get("value")
    return str(val) if val is not None else None


def transform_series_episode_bindings(
    series_qid: str,
    bindings: Sequence[dict[str, Any]],
    *,
    allowed_langs: Sequence[str] = DEFAULT_EPISODE_LANGS,
) -> list[WikidataEpisodeRecord]:
    """Group and normalize raw WDQS episode bindings into WikidataEpisodeRecord items."""
    valid_series_qid = parse_qid(series_qid)
    if not valid_series_qid:
        raise ValueError(f"Invalid series QID: {series_qid!r}")
    allowed_lang_set = set(_validate_langs(allowed_langs))

    grouped: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "seasons": set(),
            "episodes": set(),
            "overalls": set(),
            "years": set(),
            "imdbs": set(),
            "titles": {},
        }
    )

    for binding in bindings:
        ep_qid = parse_qid(_cell_value(binding, "episode"))
        if not ep_qid:
            continue
        bucket = grouped[ep_qid]

        season_num = parse_non_negative_int(_cell_value(binding, "seasonNum"))
        if season_num is not None:
            bucket["seasons"].add(season_num)

        ep_num = parse_non_negative_int(_cell_value(binding, "epInSeason"))
        if ep_num is not None:
            bucket["episodes"].add(ep_num)

        overall_num = parse_non_negative_int(_cell_value(binding, "overallNum"))
        if overall_num is not None:
            bucket["overalls"].add(overall_num)

        air_year = parse_year(_cell_value(binding, "pubDate"))
        if air_year is not None and MIN_AIR_YEAR <= air_year <= MAX_AIR_YEAR:
            bucket["years"].add(air_year)

        raw_imdb = clean_text(_cell_value(binding, "imdb"))
        if raw_imdb and IMDB_TCONST_RE.fullmatch(raw_imdb):
            bucket["imdbs"].add(raw_imdb)

        label_cell = binding.get("labelVal")
        if isinstance(label_cell, dict):
            raw_lang = label_cell.get("xml:lang") or label_cell.get("lang")
            raw_title = clean_text(
                str(label_cell.get("value")) if label_cell.get("value") is not None else None
            )
            if isinstance(raw_lang, str) and raw_title and not QID_LIKE_LABEL_RE.fullmatch(raw_title):
                parsed_lang = parse_lang_tag(raw_lang)
                if parsed_lang is not None:
                    lang_code, region_code = parsed_lang
                    if lang_code in allowed_lang_set:
                        key = (lang_code, region_code)
                        if key not in bucket["titles"]:
                            bucket["titles"][key] = LocalizedEpisodeTitle(
                                lang_code=lang_code,
                                region_code=region_code,
                                localized_title=raw_title,
                            )

    records: list[WikidataEpisodeRecord] = []
    for ep_qid in sorted(grouped.keys()):
        bucket = grouped[ep_qid]
        titles = tuple(
            bucket["titles"][k]
            for k in sorted(bucket["titles"].keys(), key=lambda x: (x[0], x[1] or ""))
        )
        if not titles:
            continue

        season_number = min(bucket["seasons"]) if len(bucket["seasons"]) == 1 else None
        episode_number = min(bucket["episodes"]) if len(bucket["episodes"]) == 1 else None
        overall_episode_number = (
            min(bucket["overalls"]) if len(bucket["overalls"]) == 1 else None
        )
        air_year = min(bucket["years"]) if bucket["years"] else None
        imdb_tconst = min(bucket["imdbs"]) if len(bucket["imdbs"]) == 1 else None

        records.append(
            WikidataEpisodeRecord(
                series_qid=valid_series_qid,
                episode_qid=ep_qid,
                season_number=season_number,
                episode_number=episode_number,
                overall_episode_number=overall_episode_number,
                air_year=air_year,
                imdb_tconst=imdb_tconst,
                titles=titles,
            )
        )

    return records


def _wikidata_entity_url(qid: str) -> str:
    return f"https://www.wikidata.org/wiki/{qid}"


def _record_wikidata_provenance(
    cur: psycopg.Cursor[dict[str, Any]],
    *,
    entity_table: str,
    entity_id: int,
    source_url: str,
    source_lang: str | None,
    run_id: int | None,
) -> int:
    """Insert a deduplicated CC0-1.0 provenance row for a Wikidata-sourced record."""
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
        VALUES (%s, %s, 'wikidata', %s, 'CC0-1.0', %s, %s, %s)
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
        (
            entity_table,
            entity_id,
            source_lang,
            source_url,
            WIKIDATA_EPISODE_ATTRIBUTION,
            run_id,
        ),
    ).fetchone()
    return 1 if row is not None else 0


def fill_missing_series_qids(
    conn: psycopg.Connection[dict[str, Any]],
    imdb_to_qid: dict[str, str],
    *,
    run_id: int | None = None,
) -> tuple[int, int]:
    """Conservatively fill NULL wikidata_qid on public.media_sources from IMDb matches."""
    if not imdb_to_qid:
        return 0, 0

    filled = 0
    prov_inserted = 0
    run_ts = datetime.now(timezone.utc)

    with conn.cursor() as cur:
        existing_qids = {
            str(row["wikidata_qid"])
            for row in cur.execute(
                "SELECT wikidata_qid FROM public.media_sources WHERE wikidata_qid IS NOT NULL"
            ).fetchall()
        }
        missing_rows = cur.execute(
            """
            SELECT id, imdb_tconst
            FROM public.media_sources
            WHERE wikidata_qid IS NULL
              AND imdb_tconst IS NOT NULL
            ORDER BY id
            """
        ).fetchall()

        for row in missing_rows:
            tconst = str(row["imdb_tconst"])
            qid = imdb_to_qid.get(tconst)
            if not qid or not QID_RE.fullmatch(qid) or qid in existing_qids:
                continue
            media_id = int(row["id"])
            cur.execute(
                """
                UPDATE public.media_sources
                SET wikidata_qid = %s,
                    last_seen_at = %s,
                    updated_at = NOW()
                WHERE id = %s
                  AND wikidata_qid IS NULL
                """,
                (qid, run_ts, media_id),
            )
            existing_qids.add(qid)
            filled += 1
            prov_inserted += _record_wikidata_provenance(
                cur,
                entity_table="media_sources",
                entity_id=media_id,
                source_url=_wikidata_entity_url(qid),
                source_lang=None,
                run_id=run_id,
            )

    return filled, prov_inserted


def _years_compatible(ep_year: int | None, wd_year: int | None) -> bool:
    if ep_year is None or wd_year is None:
        return False
    return abs(ep_year - wd_year) <= 1


def _titles_compatible(ep_title: str | None, wd_record: WikidataEpisodeRecord) -> bool:
    if not ep_title:
        return False
    norm_ep = normalize_title_for_match(ep_title)
    if not norm_ep:
        return False
    return any(normalize_title_for_match(t.localized_title) == norm_ep for t in wd_record.titles)


def _match_episode(
    record: WikidataEpisodeRecord,
    *,
    by_qid: dict[str, dict[str, Any]],
    by_imdb: dict[str, dict[str, Any]],
    by_season_ep: dict[tuple[int | None, int], dict[str, Any]],
    regular_by_ordinal: dict[int, dict[str, Any]],
    by_norm_title: dict[str, list[dict[str, Any]]],
    original_lang: str | None,
) -> dict[str, Any] | None:
    if record.episode_qid in by_qid:
        return by_qid[record.episode_qid]

    if record.imdb_tconst and record.imdb_tconst in by_imdb:
        return by_imdb[record.imdb_tconst]

    if record.season_number is not None and record.episode_number is not None:
        matched = by_season_ep.get((record.season_number, record.episode_number))
        if matched is not None:
            return matched

    if record.overall_episode_number is not None:
        candidate = regular_by_ordinal.get(record.overall_episode_number)
        if candidate is not None:
            if _years_compatible(candidate["air_year"], record.air_year) or _titles_compatible(
                candidate["original_title"], record
            ):
                return candidate

    preferred_langs = {"en"}
    if original_lang:
        preferred_langs.add(original_lang)
    candidate_ids: dict[int, dict[str, Any]] = {}
    for title in record.titles:
        if title.lang_code not in preferred_langs:
            continue
        norm = normalize_title_for_match(title.localized_title)
        if not norm:
            continue
        for ep in by_norm_title.get(norm, ()):
            if (
                ep["air_year"] is None
                or record.air_year is None
                or _years_compatible(ep["air_year"], record.air_year)
            ):
                candidate_ids[int(ep["id"])] = ep

    if len(candidate_ids) == 1:
        return next(iter(candidate_ids.values()))

    return None


def load_series_episode_titles(
    conn: psycopg.Connection[dict[str, Any]],
    media_source_id: int,
    records: Sequence[WikidataEpisodeRecord],
    *,
    run_id: int | None = None,
) -> EpisodeTitlesLoadResult:
    """Match Wikidata episode records to public.media_episodes and upsert localized titles."""
    result = EpisodeTitlesLoadResult(series_processed=1)
    run_ts = datetime.now(timezone.utc)

    with conn.cursor() as cur:
        media_row = cur.execute(
            "SELECT original_lang FROM public.media_sources WHERE id = %s",
            (media_source_id,),
        ).fetchone()
        if media_row is None:
            raise ValueError(f"Unknown media_source_id: {media_source_id}")
        original_lang = media_row["original_lang"]

        episodes = cur.execute(
            """
            SELECT id, season_number, episode_number, original_title, air_year,
                   wikidata_qid, imdb_tconst
            FROM public.media_episodes
            WHERE media_source_id = %s
            ORDER BY season_number NULLS FIRST, episode_number, id
            """,
            (media_source_id,),
        ).fetchall()

        claimed_qids = {
            str(r["wikidata_qid"])
            for r in cur.execute(
                "SELECT wikidata_qid FROM public.media_episodes WHERE wikidata_qid IS NOT NULL"
            ).fetchall()
        }
        claimed_imdbs = {
            str(r["imdb_tconst"])
            for r in cur.execute(
                "SELECT imdb_tconst FROM public.media_episodes WHERE imdb_tconst IS NOT NULL"
            ).fetchall()
        }

        by_qid: dict[str, dict[str, Any]] = {}
        by_imdb: dict[str, dict[str, Any]] = {}
        by_season_ep: dict[tuple[int | None, int], dict[str, Any]] = {}
        regular_by_ordinal: dict[int, dict[str, Any]] = {}
        by_norm_title: dict[str, list[dict[str, Any]]] = defaultdict(list)

        regular_idx = 0
        for ep in episodes:
            if ep["wikidata_qid"]:
                by_qid[str(ep["wikidata_qid"])] = ep
            if ep["imdb_tconst"]:
                by_imdb[str(ep["imdb_tconst"])] = ep
            by_season_ep[(ep["season_number"], int(ep["episode_number"]))] = ep
            if ep["season_number"] is None or int(ep["season_number"]) > 0:
                regular_idx += 1
                regular_by_ordinal[regular_idx] = ep
            if ep["original_title"]:
                norm = normalize_title_for_match(str(ep["original_title"]))
                if norm:
                    by_norm_title[norm].append(ep)

        matched_episode_ids: set[int] = set()
        for record in records:
            matched = _match_episode(
                record,
                by_qid=by_qid,
                by_imdb=by_imdb,
                by_season_ep=by_season_ep,
                regular_by_ordinal=regular_by_ordinal,
                by_norm_title=by_norm_title,
                original_lang=original_lang,
            )
            if matched is None:
                result.unmatched_episodes += 1
                continue

            ep_id = int(matched["id"])
            matched_episode_ids.add(ep_id)
            ep_url = _wikidata_entity_url(record.episode_qid)

            # Conservatively enrich missing Bridge IDs on media_episodes.
            new_qid = (
                record.episode_qid
                if matched["wikidata_qid"] is None and record.episode_qid not in claimed_qids
                else None
            )
            new_imdb = (
                record.imdb_tconst
                if matched["imdb_tconst"] is None
                and record.imdb_tconst is not None
                and record.imdb_tconst not in claimed_imdbs
                else None
            )
            if new_qid is not None or new_imdb is not None:
                cur.execute(
                    """
                    UPDATE public.media_episodes
                    SET wikidata_qid = COALESCE(wikidata_qid, %s),
                        imdb_tconst = COALESCE(imdb_tconst, %s),
                        last_seen_at = %s,
                        updated_at = NOW()
                    WHERE id = %s
                    """,
                    (new_qid, new_imdb, run_ts, ep_id),
                )
                if new_qid is not None:
                    claimed_qids.add(new_qid)
                    matched["wikidata_qid"] = new_qid
                    by_qid[new_qid] = matched
                if new_imdb is not None:
                    claimed_imdbs.add(new_imdb)
                    matched["imdb_tconst"] = new_imdb
                    by_imdb[new_imdb] = matched
                result.episodes_enriched += 1
                result.provenance_inserted += _record_wikidata_provenance(
                    cur,
                    entity_table="media_episodes",
                    entity_id=ep_id,
                    source_url=ep_url,
                    source_lang=None,
                    run_id=run_id,
                )

            # Upsert localized episode titles.
            for title in record.titles:
                existing = cur.execute(
                    """
                    SELECT id, localized_title, source, is_verified
                    FROM public.media_episode_titles
                    WHERE episode_id = %s
                      AND lang_code = %s
                      AND COALESCE(region_code, '') = COALESCE(%s, '')
                    """,
                    (ep_id, title.lang_code, title.region_code),
                ).fetchone()

                if existing is None:
                    inserted = cur.execute(
                        """
                        INSERT INTO public.media_episode_titles (
                            episode_id,
                            lang_code,
                            region_code,
                            localized_title,
                            source,
                            last_seen_at
                        )
                        VALUES (%s, %s, %s, %s, 'wikidata', %s)
                        RETURNING id
                        """,
                        (
                            ep_id,
                            title.lang_code,
                            title.region_code,
                            title.localized_title,
                            run_ts,
                        ),
                    ).fetchone()
                    assert inserted is not None
                    title_id = int(inserted["id"])
                    result.titles_inserted += 1
                    result.provenance_inserted += _record_wikidata_provenance(
                        cur,
                        entity_table="media_episode_titles",
                        entity_id=title_id,
                        source_url=ep_url,
                        source_lang=title.lang_code,
                        run_id=run_id,
                    )
                    continue

                title_id = int(existing["id"])
                if existing["is_verified"] or existing["source"] == "end_credits":
                    result.titles_skipped_verified += 1
                    continue

                if existing["localized_title"] != title.localized_title:
                    cur.execute(
                        """
                        UPDATE public.media_episode_titles
                        SET localized_title = %s,
                            source = 'wikidata',
                            last_seen_at = %s,
                            updated_at = NOW()
                        WHERE id = %s
                        """,
                        (title.localized_title, run_ts, title_id),
                    )
                    result.titles_updated += 1
                else:
                    cur.execute(
                        """
                        UPDATE public.media_episode_titles
                        SET last_seen_at = %s
                        WHERE id = %s
                        """,
                        (run_ts, title_id),
                    )

                result.provenance_inserted += _record_wikidata_provenance(
                    cur,
                    entity_table="media_episode_titles",
                    entity_id=title_id,
                    source_url=ep_url,
                    source_lang=title.lang_code,
                    run_id=run_id,
                )

        result.episodes_matched = len(matched_episode_ids)

    return result
