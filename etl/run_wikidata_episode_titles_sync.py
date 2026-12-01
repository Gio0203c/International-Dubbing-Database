"""Wikidata (CC0-1.0) multilingual episode titles sync runner."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

from etl.db import transaction
from etl.export_attribution import build_attribution_markdown
from etl.run_wikidata_sync import create_etl_run, finish_etl_run
from etl.wikidata.episodes import (
    DEFAULT_EPISODE_LANGS,
    DEFAULT_INTER_REQUEST_DELAY,
    MIN_INTER_REQUEST_DELAY,
    EpisodeTitlesLoadResult,
    build_resolve_series_qids_query,
    build_series_episodes_query,
    fill_missing_series_qids,
    load_series_episode_titles,
    transform_series_episode_bindings,
)
from etl.wikidata.extract import fetch_sparql_bindings
from etl.wikidata.transform import parse_qid

load_dotenv()

logger = logging.getLogger(__name__)

SOURCE_NAME = "wikidata_episode_titles"
RESOLVE_BATCH_SIZE = 50


@dataclass(frozen=True)
class EpisodeTitlesSyncSummary:
    """Outcome summary of one Wikidata multilingual episode titles sync run."""

    run_id: int
    status: str
    series_requested: int
    series_failed: int
    records_extracted: int
    load: EpisodeTitlesLoadResult


def _fetch_db_episodic_series(limit: int | None = None) -> list[dict[str, Any]]:
    sql = """
        SELECT ms.id, ms.original_title, ms.wikidata_qid, ms.imdb_tconst
        FROM public.media_sources ms
        WHERE EXISTS (
            SELECT 1 FROM public.media_episodes me WHERE me.media_source_id = ms.id
        )
        ORDER BY ms.id
    """
    params: tuple[Any, ...] = ()
    if limit is not None:
        sql += " LIMIT %s"
        params = (limit,)
    with transaction() as conn:
        return conn.execute(sql, params).fetchall()


def _fetch_series_by_qids(qids: Sequence[str]) -> dict[str, dict[str, Any]]:
    if not qids:
        return {}
    with transaction() as conn:
        rows = conn.execute(
            """
            SELECT id, original_title, wikidata_qid, imdb_tconst
            FROM public.media_sources
            WHERE wikidata_qid = ANY(%s)
            ORDER BY id
            """,
            (list(qids),),
        ).fetchall()
    return {str(row["wikidata_qid"]): row for row in rows}


def _resolve_missing_series_qids_wdqs(
    imdb_tconsts: Sequence[str],
    *,
    session: requests.Session,
    delay: float,
) -> dict[str, str]:
    resolved: dict[str, str] = {}
    for idx in range(0, len(imdb_tconsts), RESOLVE_BATCH_SIZE):
        batch = imdb_tconsts[idx : idx + RESOLVE_BATCH_SIZE]
        if idx > 0:
            time.sleep(delay)
        query = build_resolve_series_qids_query(batch)
        bindings = fetch_sparql_bindings(query, session=session)
        candidates: dict[str, set[str]] = {}
        for binding in bindings:
            imdb_val = str(binding.get("imdb", {}).get("value", "")).strip()
            series_qid = parse_qid(str(binding.get("series", {}).get("value", "")))
            if imdb_val and series_qid:
                candidates.setdefault(imdb_val, set()).add(series_qid)
        for imdb_val, qid_set in candidates.items():
            if len(qid_set) == 1:
                resolved[imdb_val] = next(iter(qid_set))
    return resolved


def run_wikidata_episode_titles_sync(
    *,
    from_db: bool = False,
    series_qids: Sequence[str] = (),
    langs: Sequence[str] = DEFAULT_EPISODE_LANGS,
    resolve_missing_qids: bool = True,
    limit: int | None = None,
    inter_request_delay: float = DEFAULT_INTER_REQUEST_DELAY,
    dry_run: bool = False,
    export_attribution_path: Path | None = None,
    bindings_override: dict[str, Sequence[dict[str, Any]]] | None = None,
    series_qid_overrides: dict[str, str] | None = None,
) -> EpisodeTitlesSyncSummary:
    """Run Extract -> Transform -> Load -> Provenance for Wikidata episode titles."""
    run_id = 0
    if not dry_run:
        with transaction() as conn:
            run_id = create_etl_run(conn, SOURCE_NAME)

    load_total = EpisodeTitlesLoadResult()
    series_requested = 0
    series_failed = 0
    records_extracted = 0

    try:
        targets: list[dict[str, Any]] = []
        seen_ids: set[int] = set()

        if from_db:
            for row in _fetch_db_episodic_series(limit=limit):
                mid = int(row["id"])
                if mid not in seen_ids:
                    seen_ids.add(mid)
                    targets.append(dict(row))

        cleaned_qids: list[str] = []
        for raw_qid in series_qids:
            qid = parse_qid(raw_qid)
            if not qid:
                raise ValueError(f"Invalid Wikidata series QID: {raw_qid!r}")
            if qid not in cleaned_qids:
                cleaned_qids.append(qid)

        if cleaned_qids:
            by_qid = _fetch_series_by_qids(cleaned_qids)
            for qid in cleaned_qids:
                row = by_qid.get(qid)
                if row is None:
                    logger.warning("Series QID %s not found in public.media_sources; skipping.", qid)
                    continue
                mid = int(row["id"])
                if mid not in seen_ids:
                    seen_ids.add(mid)
                    targets.append(dict(row))

        if not targets:
            raise ValueError(
                "No target episodic series found. Pass --from-db or --series-qid."
            )

        effective_delay = max(MIN_INTER_REQUEST_DELAY, inter_request_delay)

        with requests.Session() as session:
            # Step 1: Optionally resolve missing series QIDs via imdb_tconst.
            missing_imdb = [
                str(t["imdb_tconst"])
                for t in targets
                if t.get("wikidata_qid") is None and t.get("imdb_tconst")
            ]
            if resolve_missing_qids and missing_imdb:
                if series_qid_overrides is not None:
                    imdb_to_qid = dict(series_qid_overrides)
                else:
                    imdb_to_qid = _resolve_missing_series_qids_wdqs(
                        missing_imdb,
                        session=session,
                        delay=effective_delay,
                    )
                if imdb_to_qid:
                    if not dry_run:
                        with transaction() as conn:
                            filled, prov = fill_missing_series_qids(
                                conn, imdb_to_qid, run_id=run_id
                            )
                        load_total.media_qids_filled += filled
                        load_total.provenance_inserted += prov
                    for target in targets:
                        if target.get("wikidata_qid") is None and target.get("imdb_tconst") in imdb_to_qid:
                            target["wikidata_qid"] = imdb_to_qid[str(target["imdb_tconst"])]

            # Step 2: Fetch and load episodes per series with QID.
            qid_targets = [t for t in targets if t.get("wikidata_qid")]
            series_requested = len(qid_targets)
            if series_requested == 0:
                raise RuntimeError("No target series have a Wikidata QID to query.")

            for idx, target in enumerate(qid_targets):
                series_qid = str(target["wikidata_qid"])
                media_source_id = int(target["id"])
                try:
                    if bindings_override is not None:
                        bindings = list(bindings_override.get(series_qid, ()))
                    else:
                        if idx > 0:
                            time.sleep(effective_delay)
                        query = build_series_episodes_query(series_qid, langs=langs)
                        bindings = fetch_sparql_bindings(query, session=session)

                    records = transform_series_episode_bindings(
                        series_qid,
                        bindings,
                        allowed_langs=langs,
                    )
                    records_extracted += len(records)

                    if dry_run:
                        load_total.series_processed += 1
                        continue

                    with transaction() as conn:
                        series_res = load_series_episode_titles(
                            conn,
                            media_source_id,
                            records,
                            run_id=run_id,
                        )
                    load_total.add(series_res)
                except Exception as exc:
                    series_failed += 1
                    logger.warning(
                        "Failed syncing episode titles for %s (%s): %s",
                        series_qid,
                        target.get("original_title"),
                        exc,
                    )

        if series_failed == series_requested:
            raise RuntimeError(
                f"All {series_requested} series failed during Wikidata episode titles sync."
            )

        if dry_run:
            return EpisodeTitlesSyncSummary(
                run_id=0,
                status="dry_run",
                series_requested=series_requested,
                series_failed=series_failed,
                records_extracted=records_extracted,
                load=load_total,
            )

        with transaction() as conn:
            finish_etl_run(
                conn,
                run_id,
                status="succeeded",
                rows_extracted=records_extracted,
                rows_inserted=load_total.titles_inserted,
                rows_updated=load_total.titles_updated + load_total.episodes_enriched + load_total.media_qids_filled,
                rows_discarded=load_total.unmatched_episodes,
            )

        if export_attribution_path is not None:
            with transaction() as conn:
                markdown, _summary = build_attribution_markdown(conn)
            export_attribution_path.parent.mkdir(parents=True, exist_ok=True)
            export_attribution_path.write_text(markdown, encoding="utf-8")

        logger.info(
            "Wikidata episode titles sync run_id=%d succeeded: series=%d/%d (failed=%d) "
            "records=%d matched=%d enriched=%d titles(+%d/~%d/skip=%d) unmatched=%d prov(+%d)",
            run_id,
            load_total.series_processed,
            series_requested,
            series_failed,
            records_extracted,
            load_total.episodes_matched,
            load_total.episodes_enriched,
            load_total.titles_inserted,
            load_total.titles_updated,
            load_total.titles_skipped_verified,
            load_total.unmatched_episodes,
            load_total.provenance_inserted,
        )
        return EpisodeTitlesSyncSummary(
            run_id=run_id,
            status="succeeded",
            series_requested=series_requested,
            series_failed=series_failed,
            records_extracted=records_extracted,
            load=load_total,
        )

    except Exception as exc:
        logger.exception("Wikidata episode titles sync run_id=%d failed: %s", run_id, exc)
        if not dry_run and run_id > 0:
            with transaction() as conn:
                finish_etl_run(
                    conn,
                    run_id,
                    status="failed",
                    rows_extracted=records_extracted,
                    rows_discarded=load_total.unmatched_episodes,
                    error_message=str(exc),
                )
        raise


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync multilingual episode titles from Wikidata (CC0-1.0) into public.media_episode_titles."
    )
    parser.add_argument(
        "--from-db",
        action="store_true",
        help="Target all series in public.media_sources that have rows in public.media_episodes.",
    )
    parser.add_argument(
        "--series-qid",
        nargs="+",
        default=(),
        help="Specific Wikidata series QIDs to sync (must exist in public.media_sources).",
    )
    parser.add_argument(
        "--langs",
        nargs="+",
        default=list(DEFAULT_EPISODE_LANGS),
        help="ISO 639-1 language codes to extract (default: it en fr de es pt ja ko).",
    )
    parser.add_argument(
        "--no-resolve-missing-qids",
        action="store_true",
        help="Do not query WDQS to resolve missing media_sources.wikidata_qid from imdb_tconst.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of DB series to process.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_INTER_REQUEST_DELAY,
        help="Delay in seconds between WDQS requests (minimum 0.5).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Extract and transform without writing to PostgreSQL.",
    )
    parser.add_argument(
        "--export-attribution",
        type=Path,
        default=None,
        help="Optional path to regenerate compliance-checked ATTRIBUTION.md.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = _build_arg_parser().parse_args(argv)
    summary = run_wikidata_episode_titles_sync(
        from_db=args.from_db,
        series_qids=args.series_qid,
        langs=args.langs,
        resolve_missing_qids=not args.no_resolve_missing_qids,
        limit=args.limit,
        inter_request_delay=args.delay,
        dry_run=args.dry_run,
        export_attribution_path=args.export_attribution,
    )
    print(
        f"STATUS={summary.status} run_id={summary.run_id} "
        f"series={summary.load.series_processed}/{summary.series_requested} "
        f"failed={summary.series_failed} qids_filled={summary.load.media_qids_filled} "
        f"ep_matched={summary.load.episodes_matched} ep_enriched={summary.load.episodes_enriched} "
        f"titles_ins={summary.load.titles_inserted} titles_upd={summary.load.titles_updated} "
        f"titles_skip={summary.load.titles_skipped_verified} "
        f"unmatched={summary.load.unmatched_episodes} prov_ins={summary.load.provenance_inserted}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
