"""Unified multi-country Wikidata sync orchestrator for IDDb.

Discovers speaker QIDs once per market and hydrates speakers, kinship
relationships, aliases, languages, and external IDs in polite fixed-size
VALUES chunks, maintaining independent circuit-breaker baselines per market.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from dotenv import load_dotenv

from etl.run_wikidata_relationships_sync import (
    RelationshipsSyncSummary,
    run_relationships_sync,
)
from etl.run_wikidata_satellites_sync import (
    SatellitesSyncSummary,
    run_satellites_sync,
)
from etl.run_wikidata_sync import (
    DEFAULT_MIN_VOLUME_RATIO,
    CircuitBreakerError,
    SyncSummary,
    run_sync,
)
from etl.wikidata.markets import (
    DEFAULT_CHUNK_SIZE,
    MARKETS,
    fetch_country_speaker_qids,
    get_market,
)

load_dotenv()

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MarketSyncReport:
    """Combined sync report for a single international market."""

    country: str
    discovered_qids: int
    speakers: SyncSummary
    relationships: RelationshipsSyncSummary | None = None
    satellites: SatellitesSyncSummary | None = None


def run_market_sync(
    country: str,
    *,
    include_relationships: bool = True,
    include_satellites: bool = True,
    satellite_targets: Sequence[str] = ("aliases", "languages", "external_ids"),
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    min_volume_ratio: float = DEFAULT_MIN_VOLUME_RATIO,
    force: bool = False,
) -> MarketSyncReport:
    """Run Stage-1 QID discovery once and hydrate all enabled targets for one market."""
    market = get_market(country)
    qids = fetch_country_speaker_qids(market)
    if not qids:
        raise CircuitBreakerError(
            f"Discovered zero Wikidata speaker QIDs for market {market.code}."
        )

    speakers_summary = run_sync(
        country=market.code,
        qids=qids,
        chunk_size=chunk_size,
        min_volume_ratio=min_volume_ratio,
        force=force,
    )

    relationships_summary: RelationshipsSyncSummary | None = None
    if include_relationships:
        relationships_summary = run_relationships_sync(
            country=market.code,
            qids=qids,
            chunk_size=chunk_size,
            min_volume_ratio=min_volume_ratio,
            force=force,
            allow_empty_initial=True,
        )

    satellites_summary: SatellitesSyncSummary | None = None
    if include_satellites and satellite_targets:
        satellites_summary = run_satellites_sync(
            targets=satellite_targets,
            country=market.code,
            qids=qids,
            chunk_size=chunk_size,
            min_volume_ratio=min_volume_ratio,
            force=force,
            allow_empty_initial=True,
        )

    return MarketSyncReport(
        country=market.code,
        discovered_qids=len(qids),
        speakers=speakers_summary,
        relationships=relationships_summary,
        satellites=satellites_summary,
    )


def _expand_country_args(raw_countries: Sequence[str]) -> list[str]:
    selected: list[str] = []
    seen: set[str] = set()
    for token in raw_countries:
        cleaned = token.strip().upper()
        if cleaned == "ALL":
            for code in sorted(MARKETS):
                if code not in seen:
                    seen.add(code)
                    selected.append(code)
            continue
        market = get_market(cleaned)
        if market.code not in seen:
            seen.add(market.code)
            selected.append(market.code)
    return selected


def _build_arg_parser() -> argparse.ArgumentParser:
    supported = ", ".join(sorted(MARKETS))
    parser = argparse.ArgumentParser(
        description=(
            f"Run batched multi-country Wikidata syncs across registered markets ({supported})."
        )
    )
    parser.add_argument(
        "--countries",
        nargs="+",
        required=True,
        help=f"One or more ISO country codes ({supported}) or ALL.",
    )
    parser.add_argument(
        "--skip-relationships",
        action="store_true",
        help="Skip public.speaker_relationships sync.",
    )
    parser.add_argument(
        "--skip-satellites",
        action="store_true",
        help="Skip speaker satellite tables (aliases, languages, external_ids).",
    )
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=DEFAULT_CHUNK_SIZE,
        help=f"QIDs per WDQS hydration chunk (default: {DEFAULT_CHUNK_SIZE}).",
    )
    parser.add_argument(
        "--min-volume-ratio",
        type=float,
        default=DEFAULT_MIN_VOLUME_RATIO,
        help="Minimum allowed ratio vs previous successful run (default: 0.70).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Bypass the volume circuit breaker for deliberate manual runs.",
    )
    return parser


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = _build_arg_parser().parse_args()
    countries = _expand_country_args(args.countries)
    reports: list[MarketSyncReport] = []

    try:
        for code in countries:
            logger.info("=== Syncing market %s ===", code)
            report = run_market_sync(
                code,
                include_relationships=not args.skip_relationships,
                include_satellites=not args.skip_satellites,
                chunk_size=args.chunk_size,
                min_volume_ratio=args.min_volume_ratio,
                force=args.force,
            )
            reports.append(report)
    except CircuitBreakerError:
        sys.exit(2)

    for r in reports:
        rel_ins = r.relationships.rows_inserted if r.relationships else 0
        sat_ins = (
            sum(s.rows_inserted for s in r.satellites.results.values())
            if r.satellites
            else 0
        )
        logger.info(
            "SUMMARY %s: qids=%d speakers(+%d/~%d) relationships(+%d) satellites(+%d)",
            r.country,
            r.discovered_qids,
            r.speakers.rows_inserted,
            r.speakers.rows_updated,
            rel_ins,
            sat_ins,
        )


if __name__ == "__main__":
    main()
