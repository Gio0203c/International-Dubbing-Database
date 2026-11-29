"""Audited TVmaze CC BY-SA 4.0 text-only sync runner for episodic media and original cast."""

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
from etl.run_wikidata_sync import (
    CircuitBreakerError,
    create_etl_run,
    finish_etl_run,
)
from etl.tvmaze.extract import (
    DEFAULT_INTER_REQUEST_DELAY,
    fetch_show_with_embeds,
    lookup_show_by_imdb,
)
from etl.tvmaze.load import TVmazeLoadResult, load_tvmaze_bundles
from etl.tvmaze.transform import TVmazeShowBundle, transform_tvmaze_show

load_dotenv()

logger = logging.getLogger(__name__)

SOURCE_NAME = "tvmaze"


@dataclass(frozen=True)
class TVmazeSyncSummary:
    """Outcome summary of one TVmaze sync execution."""

    run_id: int
    status: str
    shows_requested: int
    shows_matched: int
    shows_not_found: int
    discarded_rows: int
    load: TVmazeLoadResult


def _fetch_db_episodic_imdb_ids(limit: int | None = None) -> list[str]:
    sql = """
        SELECT imdb_tconst
        FROM public.media_sources
        WHERE media_type IN ('tv_series', 'miniseries')
          AND imdb_tconst IS NOT NULL
        ORDER BY id
    """
    params: tuple[Any, ...] = ()
    if limit is not None:
        sql += " LIMIT %s"
        params = (limit,)
    with transaction() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [str(row["imdb_tconst"]) for row in rows]


def run_tvmaze_sync(
    *,
    from_db: bool = False,
    limit: int | None = None,
    imdb_ids: Sequence[str] = (),
    tvmaze_ids: Sequence[int] = (),
    inter_request_delay: float = DEFAULT_INTER_REQUEST_DELAY,
    dry_run: bool = False,
    force: bool = False,
    export_attribution_path: Path | None = None,
    payloads_override: Sequence[dict[str, Any]] | None = None,
) -> TVmazeSyncSummary:
    """Run Extract -> Transform -> Circuit Breaker -> Load -> Provenance for TVmaze."""
    run_id = 0
    if not dry_run:
        with transaction() as conn:
            run_id = create_etl_run(conn, SOURCE_NAME)

    shows_requested = 0
    shows_not_found = 0
    discarded_rows = 0

    try:
        raw_payloads: list[dict[str, Any]] = []
        if payloads_override is not None:
            raw_payloads = list(payloads_override)
            shows_requested = len(raw_payloads)
        else:
            target_imdbs: list[str] = []
            seen_imdb: set[str] = set()
            if from_db:
                for tconst in _fetch_db_episodic_imdb_ids(limit=limit):
                    if tconst not in seen_imdb:
                        seen_imdb.add(tconst)
                        target_imdbs.append(tconst)
            for tconst in imdb_ids:
                cleaned = tconst.strip()
                if cleaned and cleaned not in seen_imdb:
                    seen_imdb.add(cleaned)
                    target_imdbs.append(cleaned)

            target_tvmaze = list(dict.fromkeys(tvmaze_ids))
            shows_requested = len(target_imdbs) + len(target_tvmaze)

            if shows_requested == 0:
                raise ValueError(
                    "No TVmaze targets specified. Pass --from-db, --imdb, or --tvmaze-ids."
                )

            effective_delay = max(0.5, inter_request_delay)
            with requests.Session() as session:
                for idx, tconst in enumerate(target_imdbs):
                    payload = lookup_show_by_imdb(
                        tconst,
                        inter_request_delay=effective_delay,
                        session=session,
                    )
                    if payload is None:
                        shows_not_found += 1
                    else:
                        raw_payloads.append(payload)
                    if idx + 1 < len(target_imdbs):
                        time.sleep(effective_delay)

                for idx, tid in enumerate(target_tvmaze):
                    payload = fetch_show_with_embeds(tid, session=session)
                    if payload is None:
                        shows_not_found += 1
                    else:
                        raw_payloads.append(payload)
                    if idx + 1 < len(target_tvmaze):
                        time.sleep(effective_delay)

        bundles: list[TVmazeShowBundle] = []
        seen_tvmaze_ids: set[int] = set()
        for raw in raw_payloads:
            bundle = transform_tvmaze_show(raw)
            if bundle is None:
                discarded_rows += 1
                continue
            discarded_rows += bundle.discarded_episodes + bundle.discarded_cast
            if bundle.show.tvmaze_id in seen_tvmaze_ids:
                continue
            seen_tvmaze_ids.add(bundle.show.tvmaze_id)
            bundles.append(bundle)

        if not bundles and not force:
            reason = f"Matched zero valid TVmaze shows out of {shows_requested} requested."
            if not dry_run:
                with transaction() as conn:
                    finish_etl_run(
                        conn,
                        run_id,
                        status="aborted_circuit_breaker",
                        rows_extracted=0,
                        rows_discarded=discarded_rows,
                        error_message=reason,
                    )
            raise CircuitBreakerError(reason)

        if dry_run:
            logger.info(
                "TVmaze dry-run matched %d/%d shows (%d not found, %d episodes, %d cast entries).",
                len(bundles),
                shows_requested,
                shows_not_found,
                sum(len(b.episodes) for b in bundles),
                sum(len(b.cast) for b in bundles),
            )
            return TVmazeSyncSummary(
                run_id=0,
                status="dry_run",
                shows_requested=shows_requested,
                shows_matched=len(bundles),
                shows_not_found=shows_not_found,
                discarded_rows=discarded_rows,
                load=TVmazeLoadResult(),
            )

        with transaction() as conn:
            load_res = load_tvmaze_bundles(conn, bundles, run_id=run_id)
            finish_etl_run(
                conn,
                run_id,
                status="succeeded",
                rows_extracted=len(bundles),
                rows_inserted=load_res.total_inserted,
                rows_updated=load_res.total_updated,
                rows_discarded=discarded_rows,
            )

        if export_attribution_path is not None:
            with transaction() as conn:
                markdown, _summary = build_attribution_markdown(conn)
            export_attribution_path.parent.mkdir(parents=True, exist_ok=True)
            export_attribution_path.write_text(markdown, encoding="utf-8")

        logger.info(
            "TVmaze sync run_id=%d succeeded: shows=%d/%d (not_found=%d) "
            "media(+%d/~%d) episodes(+%d/~%d) characters(+%d) actors(+%d/~%d) "
            "cast(+%d/~%d) provenance(+%d)",
            run_id,
            len(bundles),
            shows_requested,
            shows_not_found,
            load_res.media_inserted,
            load_res.media_updated,
            load_res.episodes_inserted,
            load_res.episodes_updated,
            load_res.characters_inserted,
            load_res.actors_inserted,
            load_res.actors_updated,
            load_res.cast_inserted,
            load_res.cast_updated,
            load_res.provenance_inserted,
        )
        return TVmazeSyncSummary(
            run_id=run_id,
            status="succeeded",
            shows_requested=shows_requested,
            shows_matched=len(bundles),
            shows_not_found=shows_not_found,
            discarded_rows=discarded_rows,
            load=load_res,
        )

    except CircuitBreakerError:
        raise
    except Exception as exc:
        logger.exception("TVmaze sync run_id=%d failed: %s", run_id, exc)
        if not dry_run and run_id > 0:
            with transaction() as conn:
                finish_etl_run(
                    conn,
                    run_id,
                    status="failed",
                    rows_extracted=0,
                    rows_discarded=discarded_rows,
                    error_message=str(exc),
                )
        raise


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync text-only episodic metadata and original cast from TVmaze (CC BY-SA 4.0)."
    )
    parser.add_argument(
        "--from-db",
        action="store_true",
        help="Enrich existing tv_series/miniseries in public.media_sources that have imdb_tconst.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional max number of DB series to process with --from-db.",
    )
    parser.add_argument(
        "--imdb",
        nargs="+",
        default=[],
        help="One or more IMDb title IDs (e.g. tt0410975 tt0903747).",
    )
    parser.add_argument(
        "--tvmaze-ids",
        nargs="+",
        type=int,
        default=[],
        help="One or more TVmaze numeric show IDs (e.g. 550 169).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_INTER_REQUEST_DELAY,
        help=f"Polite delay in seconds between TVmaze requests (default: {DEFAULT_INTER_REQUEST_DELAY}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and transform without writing to PostgreSQL.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Bypass the zero-match circuit breaker.",
    )
    parser.add_argument(
        "--export-attribution",
        type=Path,
        default=None,
        help="Optional output path to regenerate ATTRIBUTION.md after a successful sync.",
    )
    return parser


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = _build_arg_parser().parse_args()
    try:
        run_tvmaze_sync(
            from_db=args.from_db,
            limit=args.limit,
            imdb_ids=args.imdb,
            tvmaze_ids=args.tvmaze_ids,
            inter_request_delay=args.delay,
            dry_run=args.dry_run,
            force=args.force,
            export_attribution_path=args.export_attribution,
        )
    except CircuitBreakerError:
        sys.exit(2)


if __name__ == "__main__":
    main()
