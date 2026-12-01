"""Unit and PostgreSQL integration tests for Wikidata multilingual episode titles ETL."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from etl.db import transaction
from etl.export_attribution import build_attribution_markdown
from etl.run_wikidata_episode_titles_sync import run_wikidata_episode_titles_sync
from etl.wikidata.episodes import (
    build_resolve_series_qids_query,
    build_series_episodes_query,
    fill_missing_series_qids,
    load_series_episode_titles,
    normalize_title_for_match,
    parse_lang_tag,
    transform_series_episode_bindings,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = REPO_ROOT / "sql" / "migrations"


def _find_pg_bin() -> Path | None:
    for candidate in (
        Path("/usr/lib/postgresql/17/bin"),
        Path("/usr/lib/postgresql/16/bin"),
        Path("/usr/lib/postgresql/15/bin"),
    ):
        if (candidate / "initdb").exists():
            return candidate
    initdb = shutil.which("initdb")
    return Path(initdb).parent if initdb else None


@pytest.fixture
def pg_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Spin up an isolated ephemeral PostgreSQL instance with all migrations."""
    pg_bin = _find_pg_bin()
    if pg_bin is None:
        pytest.skip("PostgreSQL server binaries (initdb/pg_ctl) not available")

    tmp_dir = Path(tempfile.mkdtemp(prefix="iddb_pg_ep_titles_test_"))
    pg_data = tmp_dir / "data"
    pg_sock = tmp_dir / "sock"
    pg_log = tmp_dir / "pg.log"
    pg_sock.mkdir()

    subprocess.run(
        [
            str(pg_bin / "initdb"),
            "-D",
            str(pg_data),
            "--auth=trust",
            "--encoding=UTF8",
            "--locale=C.UTF-8",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            str(pg_bin / "pg_ctl"),
            "-D",
            str(pg_data),
            "-l",
            str(pg_log),
            "-o",
            f"-k {pg_sock} -c listen_addresses=''",
            "start",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("PGHOST", str(pg_sock))
        monkeypatch.delenv("PGPORT", raising=False)
        monkeypatch.setenv("PGDATABASE", "iddb_test")
        monkeypatch.setenv("PGUSER", os.getenv("USER", "postgres"))
        monkeypatch.delenv("PGPASSWORD", raising=False)

        subprocess.run(
            [str(pg_bin / "createdb"), "-h", str(pg_sock), "iddb_test"],
            check=True,
        )
        for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
            subprocess.run(
                [
                    "psql",
                    "-h",
                    str(pg_sock),
                    "-d",
                    "iddb_test",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-q",
                    "-f",
                    str(sql_file),
                ],
                check=True,
            )
        yield
    finally:
        subprocess.run(
            [str(pg_bin / "pg_ctl"), "-D", str(pg_data), "-m", "immediate", "stop"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _wd_cell(value: str, lang: str | None = None) -> dict[str, Any]:
    cell: dict[str, Any] = {"type": "literal", "value": value}
    if lang is not None:
        cell["xml:lang"] = lang
    return cell


def _wd_uri(qid: str) -> dict[str, Any]:
    return {"type": "uri", "value": f"http://www.wikidata.org/entity/{qid}"}


def test_sparql_builders_and_tag_validation() -> None:
    q_resolve = build_resolve_series_qids_query(["tt0108778", "tt0944947"])
    assert '"tt0108778"' in q_resolve
    assert '"tt0944947"' in q_resolve
    assert "FILTER NOT EXISTS { ?series wdt:P31 wd:Q21191270 }" in q_resolve

    with pytest.raises(ValueError):
        build_resolve_series_qids_query(["invalid"])
    with pytest.raises(ValueError):
        build_resolve_series_qids_query([])

    q_series = build_series_episodes_query("Q15659308", ("it", "en"))
    assert "wd:Q15659308" in q_series
    assert '"it", "en"' in q_series

    with pytest.raises(ValueError):
        build_series_episodes_query("not-a-qid")
    with pytest.raises(ValueError):
        build_series_episodes_query("Q15659308", ("italian",))

    assert parse_lang_tag("it") == ("it", None)
    assert parse_lang_tag("pt-br") == ("pt", "BR")
    assert parse_lang_tag("es-419") == ("es", "419")
    assert parse_lang_tag("und-x-other") is None
    assert normalize_title_for_match("Pilot: Part 1!") == "pilot part 1"


def test_transform_series_episode_bindings() -> None:
    bindings = [
        {
            "episode": _wd_uri("Q1001"),
            "imdb": _wd_cell("tt2937000"),
            "pubDate": _wd_cell("2013-12-02T00:00:00Z"),
            "seasonNum": _wd_cell("1"),
            "epInSeason": _wd_cell("1"),
            "overallNum": _wd_cell("1"),
            "labelVal": _wd_cell("Pilot", lang="en"),
        },
        {
            "episode": _wd_uri("Q1001"),
            "labelVal": _wd_cell("Pilota", lang="it"),
        },
        {
            "episode": _wd_uri("Q1001"),
            "labelVal": _wd_cell("Piloto", lang="pt-br"),
        },
        {
            "episode": _wd_uri("Q1001"),
            "labelVal": _wd_cell("Q1001", lang="fr"),
        },
        {
            "episode": _wd_uri("Q1002"),
            "seasonNum": _wd_cell("1"),
            "epInSeason": _wd_cell("2"),
            "labelVal": _wd_cell("   ", lang="it"),
        },
    ]

    records = transform_series_episode_bindings(
        "Q15659308", bindings, allowed_langs=("it", "en", "pt", "fr")
    )
    assert len(records) == 1
    rec = records[0]
    assert rec.episode_qid == "Q1001"
    assert rec.season_number == 1
    assert rec.episode_number == 1
    assert rec.overall_episode_number == 1
    assert rec.air_year == 2013
    assert rec.imdb_tconst == "tt2937000"
    assert [(t.lang_code, t.region_code, t.localized_title) for t in rec.titles] == [
        ("en", None, "Pilot"),
        ("it", None, "Pilota"),
        ("pt", "BR", "Piloto"),
    ]


def test_episode_titles_sync_matching_protection_and_idempotency(pg_env: None) -> None:
    with transaction() as conn:
        # Series 1: standard S01E01 + S01E02 (one verified title, one end_credits title, one ambiguous title pair)
        ms1 = conn.execute(
            """
            INSERT INTO public.media_sources (
                original_title, media_type, release_year, original_lang, wikidata_qid, imdb_tconst, primary_source
            )
            VALUES ('Test Show', 'tv_series', 2013, 'en', 'Q15659308', 'tt2861424', 'wikidata')
            RETURNING id
            """
        ).fetchone()
        assert ms1 is not None
        ms1_id = int(ms1["id"])

        ep1 = conn.execute(
            """
            INSERT INTO public.media_episodes (
                media_source_id, season_number, episode_number, episode_code, original_title, air_year, primary_source
            )
            VALUES (%s, 1, 1, 'S01E01', 'Pilot', 2013, 'tvmaze')
            RETURNING id
            """,
            (ms1_id,),
        ).fetchone()
        ep2 = conn.execute(
            """
            INSERT INTO public.media_episodes (
                media_source_id, season_number, episode_number, episode_code, original_title, air_year, primary_source
            )
            VALUES (%s, 1, 2, 'S01E02', 'Lawnmower Dog', 2013, 'tvmaze')
            RETURNING id
            """,
            (ms1_id,),
        ).fetchone()
        ep3 = conn.execute(
            """
            INSERT INTO public.media_episodes (
                media_source_id, season_number, episode_number, episode_code, original_title, air_year, primary_source
            )
            VALUES (%s, 2, 1, 'S02E01', 'Same Title', 2015, 'tvmaze')
            RETURNING id
            """,
            (ms1_id,),
        ).fetchone()
        ep4 = conn.execute(
            """
            INSERT INTO public.media_episodes (
                media_source_id, season_number, episode_number, episode_code, original_title, air_year, primary_source
            )
            VALUES (%s, 2, 2, 'S02E02', 'Same Title', 2015, 'tvmaze')
            RETURNING id
            """,
            (ms1_id,),
        ).fetchone()
        assert ep1 and ep2 and ep3 and ep4
        ep1_id = int(ep1["id"])
        ep2_id = int(ep2["id"])

        # Pre-seed an end_credits Italian title on ep1 and an unverified French title to test update.
        conn.execute(
            """
            INSERT INTO public.media_episode_titles (episode_id, lang_code, localized_title, source, is_verified)
            VALUES (%s, 'it', 'Pilota (Cartelli)', 'end_credits', FALSE),
                   (%s, 'fr', 'Vieux Titre', 'wikidata', FALSE),
                   (%s, 'it', 'Il cane tosaerba verificato', 'wikidata', TRUE)
            """,
            (ep1_id, ep1_id, ep2_id),
        )

        # Series 2: missing wikidata_qid + anime year-based season (S1999E01)
        ms2 = conn.execute(
            """
            INSERT INTO public.media_sources (
                original_title, media_type, release_year, original_lang, imdb_tconst, primary_source
            )
            VALUES ('Anime Test', 'tv_series', 1999, 'ja', 'tt0388629', 'tvmaze')
            RETURNING id
            """
        ).fetchone()
        assert ms2 is not None
        ms2_id = int(ms2["id"])
        anime_ep1 = conn.execute(
            """
            INSERT INTO public.media_episodes (
                media_source_id, season_number, episode_number, episode_code, original_title, air_year, primary_source
            )
            VALUES (%s, 1999, 1, 'S1999E01', 'I am Luffy', 1999, 'tvmaze')
            RETURNING id
            """,
            (ms2_id,),
        ).fetchone()
        anime_ep2 = conn.execute(
            """
            INSERT INTO public.media_episodes (
                media_source_id, season_number, episode_number, episode_code, original_title, air_year, primary_source
            )
            VALUES (%s, 1999, 2, 'S1999E02', 'Unique Title Match', 1999, 'tvmaze')
            RETURNING id
            """,
            (ms2_id,),
        ).fetchone()
        assert anime_ep1 and anime_ep2

    bindings_override = {
        "Q15659308": [
            # Matches ep1 by (1, 1); enriches Q1001 + tt2937000; skips end_credits 'it', updates 'fr', inserts 'en'
            {
                "episode": _wd_uri("Q1001"),
                "imdb": _wd_cell("tt2937000"),
                "pubDate": _wd_cell("2013-12-02T00:00:00Z"),
                "seasonNum": _wd_cell("1"),
                "epInSeason": _wd_cell("1"),
                "labelVal": _wd_cell("Pilota Wikidata", lang="it"),
            },
            {
                "episode": _wd_uri("Q1001"),
                "labelVal": _wd_cell("Nouveau Titre", lang="fr"),
            },
            {
                "episode": _wd_uri("Q1001"),
                "labelVal": _wd_cell("Pilot", lang="en"),
            },
            # Matches ep2 by (1, 2); skips verified 'it', inserts 'de'
            {
                "episode": _wd_uri("Q1002"),
                "seasonNum": _wd_cell("1"),
                "epInSeason": _wd_cell("2"),
                "labelVal": _wd_cell("Lawnmower Dog Wikidata", lang="it"),
            },
            {
                "episode": _wd_uri("Q1002"),
                "labelVal": _wd_cell("Rasenmäher-Hund", lang="de"),
            },
            # Ambiguous title without season/ep/overall -> must NOT match ep3 or ep4
            {
                "episode": _wd_uri("Q1003"),
                "pubDate": _wd_cell("2015-07-26T00:00:00Z"),
                "labelVal": _wd_cell("Same Title", lang="en"),
            },
        ],
        "Q710324": [
            # Matches anime_ep1 via overallNum=1 + air_year=1999
            {
                "episode": _wd_uri("Q2001"),
                "pubDate": _wd_cell("1999-10-20T00:00:00Z"),
                "overallNum": _wd_cell("1"),
                "labelVal": _wd_cell("Sono Rufy!", lang="it"),
            },
            # Matches anime_ep2 via unique normalized title fallback
            {
                "episode": _wd_uri("Q2002"),
                "pubDate": _wd_cell("1999-11-17T00:00:00Z"),
                "labelVal": _wd_cell("Unique Title Match!", lang="en"),
            },
            {
                "episode": _wd_uri("Q2002"),
                "labelVal": _wd_cell("Titolo Unico", lang="it"),
            },
        ],
    }

    first = run_wikidata_episode_titles_sync(
        from_db=True,
        langs=("it", "en", "fr", "de"),
        bindings_override=bindings_override,
        series_qid_overrides={"tt0388629": "Q710324"},
    )
    assert first.status == "succeeded"
    assert first.load.series_processed == 2
    assert first.load.media_qids_filled == 1
    assert first.load.episodes_matched == 4
    assert first.load.episodes_enriched == 4
    assert first.load.titles_inserted == 5
    assert first.load.titles_updated == 1
    assert first.load.titles_skipped_verified == 2
    assert first.load.unmatched_episodes == 1

    # Second run must be completely idempotent.
    second = run_wikidata_episode_titles_sync(
        from_db=True,
        langs=("it", "en", "fr", "de"),
        bindings_override=bindings_override,
    )
    assert second.load.media_qids_filled == 0
    assert second.load.episodes_matched == 4
    assert second.load.episodes_enriched == 0
    assert second.load.titles_inserted == 0
    assert second.load.titles_updated == 0
    assert second.load.titles_skipped_verified == 2
    assert second.load.provenance_inserted == 0

    with transaction() as conn:
        ep1_it = conn.execute(
            "SELECT localized_title, source FROM public.media_episode_titles WHERE episode_id = %s AND lang_code = 'it'",
            (ep1_id,),
        ).fetchone()
        assert ep1_it == {"localized_title": "Pilota (Cartelli)", "source": "end_credits"}

        ep1_fr = conn.execute(
            "SELECT localized_title FROM public.media_episode_titles WHERE episode_id = %s AND lang_code = 'fr'",
            (ep1_id,),
        ).fetchone()
        assert ep1_fr == {"localized_title": "Nouveau Titre"}

        ep2_it = conn.execute(
            "SELECT localized_title FROM public.media_episode_titles WHERE episode_id = %s AND lang_code = 'it'",
            (ep2_id,),
        ).fetchone()
        assert ep2_it == {"localized_title": "Il cane tosaerba verificato"}

        # Duplicate QID collision check on fill_missing_series_qids
        filled_dup, _ = fill_missing_series_qids(conn, {"tt0388629": "Q15659308"})
        assert filled_dup == 0

        # Compliance check passes with new media_episode_titles provenance
        markdown, summary = build_attribution_markdown(conn)
        assert "wikidata" in markdown
        assert summary["total_provenance_records"] > 0

        # Duplicate QID collision check on load_series_episode_titles
        dup_records = transform_series_episode_bindings(
            "Q15659308",
            [
                {
                    "episode": _wd_uri("Q1001"),
                    "seasonNum": _wd_cell("2"),
                    "epInSeason": _wd_cell("1"),
                    "labelVal": _wd_cell("Collision Test", lang="it"),
                }
            ],
        )
        res_dup = load_series_episode_titles(conn, ms1_id, dup_records)
        assert res_dup.episodes_matched == 1
