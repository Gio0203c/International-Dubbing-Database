"""Audited MusicBrainz Core (CC0-1.0) sync runner for speaker enrichment."""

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
from etl.musicbrainz.extract import (
    DEFAULT_INTER_REQUEST_DELAY,
    MIN_INTER_REQUEST_DELAY,
    fetch_artist_core,
)
from etl.musicbrainz.load import MusicBrainzLoadResult, load_musicbrainz_enrichment
from etl.musicbrainz.transform import (
    MusicBrainzArtistRecord,
    transform_musicbrainz_artist,
)
from etl.run_wikidata_sync import (
    CircuitBreakerError,
    create_etl_run,
    finish_etl_run,
)

load_dotenv()

logger = logging.getLogger(__name__)

SOURCE_NAME = "musicbrainz_core"


@dataclass(frozen=True)
class MusicBrainzSyncSummary:
    """Outcome summary of one MusicBrainz Core sync execution."""

    run_id: int
    status: str
    mbids_requested: int
    mbids_fetched: int
    mbids_not_found: int
    discarded_rows: int
    load: MusicBrainzLoadResult


def _fetch_db_mbids(
    *,
    country: str | None = None,
    only_missing_sort_name: bool = False,
    limit: int | None = None,
) -> list[str]:
    clauses = ["e.provider = 'musicbrainz'"]
    params: list[Any] = []
    if country is not None:
        clauses.append("s.country_code = %s")
        params.append(country.strip().upper())
    if only_missing_sort_name:
        clauses.append("s.sort_name = s.display_name")

    sql = f"""
        SELECT DISTINCT e.external_id, s.id
        FROM public.speaker_external_ids e
        JOIN public.speakers s ON s.id = e.speaker_id
        WHERE {' AND '.join(clauses)}
        ORDER BY s.id
    """
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)

    with transaction() as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
    return [str(row["external_id"]).strip().lower() for row in rows]


def run_musicbrainz_sync(
    *,
    from_db: bool = False,
    country: str | None = None,
    only_missing_sort_name: bool = False,
    limit: int | None = None,
    mbids: Sequence[str] = (),
    inter_request_delay: float = DEFAULT_INTER_REQUEST_DELAY,
    dry_run: bool = False,
    force: bool = False,
    export_attribution_path: Path | None = None,
    payloads_override: Sequence[dict[str, Any]] | None = None,
) -> MusicBrainzSyncSummary:
    """Run Extract -> Transform -> Circuit Breaker -> Load -> Provenance for MusicBrainz Core."""
    run_id = 0
    if not dry_run:
        with transaction() as conn:
            run_id = create_etl_run(conn, SOURCE_NAME)

    mbids_requested = 0
    mbids_not_found = 0
    discarded_rows = 0

    try:
        raw_payloads: list[dict[str, Any]] = []
        if payloads_override is not None:
            raw_payloads = list(payloads_override)
            mbids_requested = len(raw_payloads)
        else:
            targets: list[str] = []
            seen: set[str] = set()
            if from_db:
                for mid in _fetch_db_mbids(
                    country=country,
                    only_missing_sort_name=only_missing_sort_name,
                    limit=limit,
                ):
                    if mid not in seen:
                        seen.add(mid)
                        targets.append(mid)
            for mid in mbids:
                cleaned = mid.strip().lower()
                if cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    targets.append(cleaned)

            mbids_requested = len(targets)
            if mbids_requested == 0:
                raise ValueError(
                    "No MusicBrainz targets specified. Pass --from-db or --mbids."
                )

            effective_delay = max(MIN_INTER_REQUEST_DELAY, inter_request_delay)
            with requests.Session() as session:
                for idx, mid in enumerate(targets):
                    payload = fetch_artist_core(mid, session=session)
                    if payload is None:
                        mbids_not_found += 1
                    else:
                        raw_payloads.append(payload)
                    if idx + 1 < len(targets):
                        time.sleep(effective_delay)

        records: list[MusicBrainzArtistRecord] = []
        seen_ids: set[str] = set()
        for raw in raw_payloads:
            rec = transform_musicbrainz_artist(raw)
            if rec is None:
                discarded_rows += 1
                continue
            if rec.mbid in seen_ids:
                continue
            seen_ids.add(rec.mbid)
            records.append(rec)

        if not records and not force:
            reason = f"Fetched zero valid MusicBrainz Core artist records out of {mbids_requested} requested."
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
                "MusicBrainz dry-run fetched %d/%d artists (%d not found, %d discarded).",
                len(records),
                mbids_requested,
                mbids_not_found,
                discarded_rows,
            )
            return MusicBrainzSyncSummary(
                run_id=0,
                status="dry_run",
                mbids_requested=mbids_requested,
                mbids_fetched=len(records),
                mbids_not_found=mbids_not_found,
                discarded_rows=discarded_rows,
                load=MusicBrainzLoadResult(),
            )

        with transaction() as conn:
            load_res = load_musicbrainz_enrichment(conn, records, run_id=run_id)
            finish_etl_run(
                conn,
                run_id,
                status="succeeded",
                rows_extracted=len(records),
                rows_inserted=load_res.aliases_inserted,
                rows_updated=load_res.speakers_updated,
                rows_discarded=discarded_rows,
            )

        if export_attribution_path is not None:
            with transaction() as conn:
                markdown, _summary = build_attribution_markdown(conn)
            export_attribution_path.parent.mkdir(parents=True, exist_ok=True)
            export_attribution_path.write_text(markdown, encoding="utf-8")

        logger.info(
            "MusicBrainz Core sync run_id=%d succeeded: fetched=%d/%d (not_found=%d) "
            "speakers(matched=%d, updated=%d) aliases(+%d) provenance(+%d) unmatched=%d",
            run_id,
            len(records),
            mbids_requested,
            mbids_not_found,
            load_res.speakers_matched,
            load_res.speakers_updated,
            load_res.aliases_inserted,
            load_res.provenance_inserted,
            load_res.unmatched_mbids,
        )
        return MusicBrainzSyncSummary(
            run_id=run_id,
            status="succeeded",
            mbids_requested=mbids_requested,
            mbids_fetched=len(records),
            mbids_not_found=mbids_not_found,
            discarded_rows=discarded_rows,
            load=load_res,
        )

    except CircuitBreakerError:
        raise
    except Exception as exc:
        logger.exception("MusicBrainz sync run_id=%d failed: %s", run_id, exc)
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
        description="Enrich IDDb speakers from MusicBrainz Core Data (CC0-1.0 only)."
    )
    parser.add_argument(
        "--from-db",
        action="store_true",
        help="Read existing musicbrainz MBIDs from public.speaker_external_ids.",
    )
    parser.add_argument(
        "--country",
        type=str.upper,
        default=None,
        help="Optional ISO 3166-1 alpha-2 country filter with --from-db (e.g. IT, JP, US).",
    )
    parser.add_argument(
        "--only-missing-sort-name",
        action="store_true",
        help="With --from-db, target only speakers whose sort_name still equals display_name.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional max number of DB MBIDs to process with --from-db.",
    )
    parser.add_argument(
        "--mbids",
        nargs="+",
        default=[],
        help="One or more MusicBrainz artist UUIDs.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_INTER_REQUEST_DELAY,
        help=f"Polite delay in seconds between MusicBrainz requests (min 1.0, default {DEFAULT_INTER_REQUEST_DELAY}).",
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
        run_musicbrainz_sync(
            from_db=args.from_db,
            country=args.country,
            only_missing_sort_name=args.only_missing_sort_name,
            limit=args.limit,
            mbids=args.mbids,
            inter_request_delay=args.delay,
            dry_run=args.dry_run,
            force=args.force,
            export_attribution_path=args.export_attribution,
        )
    except CircuitBreakerError:
        sys.exit(2)


if __name__ == "__main__":
    main()
