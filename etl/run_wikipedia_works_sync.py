"""Anti-data-laundering Wikipedia work dubbing credits sync runner (CC BY-SA 4.0)."""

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
from etl.wikidata.extract import fetch_sparql_bindings
from etl.wikidata.transform import parse_qid
from etl.wikipedia.extract import RawWikipediaPage, fetch_pages_batch, save_raw_pages
from etl.wikipedia.transform import detect_compliance_flags
from etl.wikipedia.works import (
    WikipediaWorkCreditsBundle,
    WikipediaWorksLoadResult,
    build_work_sitelinks_query,
    extract_work_dubbing_credits,
    load_wikipedia_work_credits,
)

load_dotenv()

logger = logging.getLogger(__name__)

SOURCE_NAME = "wikipedia_work_credits"
SITELINK_BATCH_SIZE = 100


@dataclass(frozen=True)
class WikipediaWorksSyncSummary:
    """Outcome summary of one Wikipedia work dubbing credits sync run."""

    run_id: int
    status: str
    works_targeted: int
    pages_fetched: int
    credits_extracted: int
    load: WikipediaWorksLoadResult


def _fetch_db_work_qids(limit: int | None = None) -> list[str]:
    sql = """
        SELECT wikidata_qid
        FROM public.media_sources
        WHERE wikidata_qid IS NOT NULL
        ORDER BY id
    """
    params: tuple[Any, ...] = ()
    if limit is not None:
        sql += " LIMIT %s"
        params = (limit,)
    with transaction() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [str(row["wikidata_qid"]) for row in rows]


def _resolve_work_titles_wdqs(
    qids: Sequence[str],
    *,
    wiki_lang: str,
    session: requests.Session,
) -> dict[str, str]:
    qid_to_title: dict[str, str] = {}
    for idx in range(0, len(qids), SITELINK_BATCH_SIZE):
        batch = qids[idx : idx + SITELINK_BATCH_SIZE]
        if idx > 0:
            time.sleep(0.6)
        query = build_work_sitelinks_query(batch, wiki_lang=wiki_lang)
        bindings = fetch_sparql_bindings(query, session=session)
        for b in bindings:
            qid = parse_qid(str(b.get("work", {}).get("value", "")))
            title = str(b.get("title", {}).get("value", "")).strip()
            if qid and title:
                qid_to_title[qid] = title
    return qid_to_title


def run_wikipedia_works_sync(
    *,
    from_db: bool = False,
    qids: Sequence[str] = (),
    wiki_lang: str = "it",
    limit: int | None = None,
    dry_run: bool = False,
    export_attribution_path: Path | None = None,
    pages_override: Sequence[RawWikipediaPage] | None = None,
) -> WikipediaWorksSyncSummary:
    """Run Extract -> Transform (anti-data-laundering) -> Load -> Provenance for Wikipedia works."""
    run_id = 0
    if not dry_run:
        with transaction() as conn:
            run_id = create_etl_run(conn, SOURCE_NAME)

    works_targeted = 0
    pages_fetched = 0
    credits_extracted = 0

    try:
        if pages_override is not None:
            raw_pages = list(pages_override)
            works_targeted = len(raw_pages)
        else:
            target_qids: list[str] = []
            seen: set[str] = set()
            if from_db:
                for q in _fetch_db_work_qids(limit=limit):
                    if q not in seen:
                        seen.add(q)
                        target_qids.append(q)
            for raw_q in qids:
                q = parse_qid(raw_q)
                if not q:
                    raise ValueError(f"Invalid Wikidata QID: {raw_q!r}")
                if q not in seen:
                    seen.add(q)
                    target_qids.append(q)

            if not target_qids:
                raise ValueError("No target works specified. Pass --from-db or --qid.")

            works_targeted = len(target_qids)
            with requests.Session() as session:
                qid_to_title = _resolve_work_titles_wdqs(
                    target_qids, wiki_lang=wiki_lang, session=session
                )
                titles = list(dict.fromkeys(qid_to_title.values()))
                raw_pages = (
                    fetch_pages_batch(wiki_lang, titles, session=session)
                    if titles
                    else []
                )

        pages_fetched = len(raw_pages)
        bundles: list[WikipediaWorkCreditsBundle] = []
        for page in raw_pages:
            bundle = extract_work_dubbing_credits(page)
            bundles.append(bundle)
            credits_extracted += len(bundle.credits)

        if dry_run:
            skipped = sum(1 for b in bundles if b.skipped_reason is not None)
            return WikipediaWorksSyncSummary(
                run_id=0,
                status="dry_run",
                works_targeted=works_targeted,
                pages_fetched=pages_fetched,
                credits_extracted=credits_extracted,
                load=WikipediaWorksLoadResult(works_skipped_compliance=skipped),
            )

        flags_by_page_id: dict[int, tuple[str, ...]] = {}
        for page, bundle in zip(raw_pages, bundles):
            page_flags = list(detect_compliance_flags(page.wikitext, page.wiki_lang))
            if bundle.skipped_reason and bundle.skipped_reason not in page_flags:
                page_flags.append(bundle.skipped_reason)
            flags_by_page_id[page.page_id] = tuple(page_flags)

        with transaction() as conn:
            save_raw_pages(conn, run_id, raw_pages, flags_by_page_id)
            load_res = load_wikipedia_work_credits(conn, bundles, run_id=run_id)
            finish_etl_run(
                conn,
                run_id,
                status="succeeded",
                rows_extracted=credits_extracted,
                rows_inserted=(
                    load_res.credits_inserted
                    + load_res.editions_inserted
                    + load_res.characters_inserted
                    + load_res.original_actors_inserted
                ),
                rows_updated=0,
                rows_discarded=load_res.credits_unmatched_speaker,
            )

        if export_attribution_path is not None:
            with transaction() as conn:
                markdown, _summary = build_attribution_markdown(conn)
            export_attribution_path.parent.mkdir(parents=True, exist_ok=True)
            export_attribution_path.write_text(markdown, encoding="utf-8")

        logger.info(
            "Wikipedia works sync run_id=%d succeeded: targeted=%d fetched=%d "
            "processed=%d skipped_compliance=%d credits_extracted=%d "
            "editions(+%d) chars(+%d) actors(+%d) credits(+%d) unmatched_speaker=%d prov(+%d)",
            run_id,
            works_targeted,
            pages_fetched,
            load_res.works_processed,
            load_res.works_skipped_compliance,
            credits_extracted,
            load_res.editions_inserted,
            load_res.characters_inserted,
            load_res.original_actors_inserted,
            load_res.credits_inserted,
            load_res.credits_unmatched_speaker,
            load_res.provenance_inserted,
        )
        return WikipediaWorksSyncSummary(
            run_id=run_id,
            status="succeeded",
            works_targeted=works_targeted,
            pages_fetched=pages_fetched,
            credits_extracted=credits_extracted,
            load=load_res,
        )

    except Exception as exc:
        logger.exception("Wikipedia works sync run_id=%d failed: %s", run_id, exc)
        if not dry_run and run_id > 0:
            with transaction() as conn:
                finish_etl_run(
                    conn,
                    run_id,
                    status="failed",
                    rows_extracted=credits_extracted,
                    error_message=str(exc),
                )
        raise


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync dubbing credits from Wikipedia work pages (CC BY-SA 4.0) with anti-data-laundering checks."
    )
    parser.add_argument("--from-db", action="store_true", help="Target works in public.media_sources with wikidata_qid.")
    parser.add_argument("--qid", nargs="+", default=(), help="Specific Wikidata work QIDs.")
    parser.add_argument("--lang", default="it", help="Wikipedia language edition (default: it).")
    parser.add_argument("--limit", type=int, default=None, help="Maximum number of DB works to query.")
    parser.add_argument("--dry-run", action="store_true", help="Extract and transform without writing to PostgreSQL.")
    parser.add_argument("--export-attribution", type=Path, default=None, help="Regenerate ATTRIBUTION.md.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = _build_arg_parser().parse_args(argv)
    summary = run_wikipedia_works_sync(
        from_db=args.from_db,
        qids=args.qid,
        wiki_lang=args.lang,
        limit=args.limit,
        dry_run=args.dry_run,
        export_attribution_path=args.export_attribution,
    )
    print(
        f"STATUS={summary.status} run_id={summary.run_id} "
        f"targeted={summary.works_targeted} fetched={summary.pages_fetched} "
        f"processed={summary.load.works_processed} skipped={summary.load.works_skipped_compliance} "
        f"extracted={summary.credits_extracted} credits_ins={summary.load.credits_inserted} "
        f"chars_ins={summary.load.characters_inserted} actors_ins={summary.load.original_actors_inserted} "
        f"ed_ins={summary.load.editions_inserted} "
        f"unmatched={summary.load.credits_unmatched_speaker} prov_ins={summary.load.provenance_inserted}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
