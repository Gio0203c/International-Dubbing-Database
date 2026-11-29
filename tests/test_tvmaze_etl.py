"""Unit and PostgreSQL integration tests for the TVmaze CC BY-SA 4.0 ETL."""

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
from etl.run_tvmaze_sync import run_tvmaze_sync
from etl.run_wikidata_sync import CircuitBreakerError
from etl.tvmaze.extract import strip_forbidden_fields
from etl.tvmaze.transform import transform_tvmaze_show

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

    tmp_dir = Path(tempfile.mkdtemp(prefix="iddb_pg_tvmaze_test_"))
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


def _sample_show_payload() -> dict[str, Any]:
    return {
        "id": 550,
        "url": "https://www.tvmaze.com/shows/550/desperate-housewives",
        "name": "Desperate Housewives",
        "type": "Scripted",
        "language": "English",
        "genres": ["Drama", "Comedy"],
        "premiered": "2004-10-03",
        "ended": "2012-05-13",
        "externals": {"imdb": "tt0410975", "thetvdb": 73800},
        "network": {
            "id": 3,
            "name": "ABC",
            "country": {"name": "United States", "code": "US"},
        },
        "image": {"medium": "https://static.tvmaze.com/uploads/images/medium_portrait/1.jpg"},
        "summary": "<p>Copyrighted plot summary that must never be stored.</p>",
        "_embedded": {
            "episodes": [
                {
                    "id": 50921,
                    "url": "https://www.tvmaze.com/episodes/50921/desperate-housewives-1x01-pilot",
                    "name": "Pilot",
                    "season": 1,
                    "number": 1,
                    "airdate": "2004-10-03",
                    "image": {"medium": "https://static.tvmaze.com/ep1.jpg"},
                    "summary": "<p>Episode summary must be stripped.</p>",
                },
                {
                    "id": 50922,
                    "url": "https://www.tvmaze.com/episodes/50922/desperate-housewives-1x02-ah-but-underneath",
                    "name": "Ah, But Underneath",
                    "season": 1,
                    "number": 2,
                    "airdate": "2004-10-10",
                },
                {
                    "id": 999999,
                    "url": "https://www.tvmaze.com/episodes/999999/special",
                    "name": "Special Without Number",
                    "season": 1,
                    "number": None,
                    "type": "significant_special",
                },
            ],
            "cast": [
                {
                    "person": {
                        "id": 27027,
                        "url": "https://www.tvmaze.com/people/27027/teri-hatcher",
                        "name": "Teri Hatcher",
                        "country": {"code": "US"},
                        "image": {"medium": "https://static.tvmaze.com/person.jpg"},
                    },
                    "character": {
                        "id": 85838,
                        "url": "https://www.tvmaze.com/characters/85838/desperate-housewives-susan-mayer",
                        "name": "Susan Mayer",
                        "image": {"medium": "https://static.tvmaze.com/char.jpg"},
                    },
                    "self": False,
                    "voice": False,
                },
                {
                    "person": {
                        "id": 27028,
                        "url": "https://www.tvmaze.com/people/27028/marcia-cross",
                        "name": "Marcia Cross",
                        "country": {"code": "US"},
                    },
                    "character": {
                        "id": 85839,
                        "url": "https://www.tvmaze.com/characters/85839/desperate-housewives-bree-van-de-kamp",
                        "name": "Bree Van de Kamp",
                    },
                    "self": False,
                    "voice": False,
                },
            ],
        },
    }


def test_strip_forbidden_fields_and_transform_bundle() -> None:
    """Verify images/summaries are stripped and episodes/cast normalize cleanly."""
    raw = _sample_show_payload()
    cleaned = strip_forbidden_fields(raw)
    assert "image" not in cleaned
    assert "summary" not in cleaned
    assert "image" not in cleaned["_embedded"]["episodes"][0]
    assert "summary" not in cleaned["_embedded"]["episodes"][0]
    assert "image" not in cleaned["_embedded"]["cast"][0]["person"]
    assert "image" not in cleaned["_embedded"]["cast"][0]["character"]

    bundle = transform_tvmaze_show(raw)
    assert bundle is not None
    assert bundle.show.original_title == "Desperate Housewives"
    assert bundle.show.media_type == "tv_series"
    assert bundle.show.is_animated is False
    assert bundle.show.release_year == 2004
    assert bundle.show.end_year == 2012
    assert bundle.show.original_lang == "en"
    assert bundle.show.country_code == "US"
    assert bundle.show.imdb_tconst == "tt0410975"
    assert len(bundle.episodes) == 2
    assert bundle.discarded_episodes == 1
    assert bundle.episodes[0].episode_code == "S01E01"
    assert len(bundle.cast) == 2
    assert bundle.cast[0].actor_name == "Teri Hatcher"
    assert bundle.cast[0].character_name == "Susan Mayer"
    assert bundle.cast[1].credit_order == 2


def test_tvmaze_sync_enrichment_idempotency_verified_protection_and_attribution(
    pg_env: None,
) -> None:
    """Verify DB enrichment, verified protection, strict idempotency, and CC BY-SA 4.0 attribution."""
    # Pre-seed an existing Wikidata media_source (missing end_year & original_lang)
    with transaction() as conn:
        existing_media_id = conn.execute(
            """
            INSERT INTO public.media_sources (
                original_title, media_type, release_year, imdb_tconst, primary_source
            )
            VALUES ('Desperate Housewives', 'tv_series', 2004, 'tt0410975', 'wikidata')
            RETURNING id
            """
        ).fetchone()["id"]

    payload = _sample_show_payload()
    second_show = {
        "id": 169,
        "url": "https://www.tvmaze.com/shows/169/breaking-bad",
        "name": "Breaking Bad",
        "type": "Scripted",
        "language": "English",
        "premiered": "2008-01-20",
        "ended": "2013-09-29",
        "externals": {"imdb": "tt0903747"},
        "network": {"country": {"code": "US"}},
        "_embedded": {
            "episodes": [
                {
                    "id": 12192,
                    "url": "https://www.tvmaze.com/episodes/12192/breaking-bad-1x01-pilot",
                    "name": "Pilot",
                    "season": 1,
                    "number": 1,
                    "airdate": "2008-01-20",
                }
            ],
            "cast": [
                {
                    "person": {
                        "id": 14461,
                        "url": "https://www.tvmaze.com/people/14461/bryan-cranston",
                        "name": "Bryan Cranston",
                        "country": {"code": "US"},
                    },
                    "character": {
                        "id": 45658,
                        "url": "https://www.tvmaze.com/characters/45658/breaking-bad-walter-white",
                        "name": "Walter White",
                    },
                    "self": False,
                    "voice": False,
                }
            ],
        },
    }

    # Pass 1: enrich existing show + insert brand-new show
    res1 = run_tvmaze_sync(payloads_override=[payload, second_show])
    assert res1.status == "succeeded"
    assert res1.shows_matched == 2
    assert res1.load.media_inserted == 1
    assert res1.load.media_updated == 1
    assert res1.load.episodes_inserted == 3
    assert res1.load.characters_inserted == 3
    assert res1.load.actors_inserted == 3
    assert res1.load.cast_inserted == 3
    assert res1.load.provenance_inserted == 14

    # Verify Wikidata primary_source was preserved while NULLs were backfilled
    with transaction() as conn:
        enriched = conn.execute(
            """
            SELECT primary_source, end_year, original_lang, country_code
            FROM public.media_sources
            WHERE id = %s
            """,
            (existing_media_id,),
        ).fetchone()
    assert enriched == {
        "primary_source": "wikidata",
        "end_year": 2012,
        "original_lang": "en",
        "country_code": "US",
    }

    # Pass 2: strict idempotency (0 inserted, 0 updated, 0 duplicate provenance)
    res2 = run_tvmaze_sync(payloads_override=[payload, second_show])
    assert res2.load.total_inserted == 0
    assert res2.load.total_updated == 0
    assert res2.load.provenance_inserted == 0

    # Verify is_verified protection on media_episodes
    with transaction() as conn:
        conn.execute(
            """
            UPDATE public.media_episodes
            SET original_title = 'Curated Pilot Title', is_verified = TRUE
            WHERE media_source_id = %s AND season_number = 1 AND episode_number = 1
            """,
            (existing_media_id,),
        )
    res3 = run_tvmaze_sync(payloads_override=[payload])
    assert res3.load.episodes_updated == 0
    with transaction() as conn:
        ep_title = conn.execute(
            """
            SELECT original_title FROM public.media_episodes
            WHERE media_source_id = %s AND season_number = 1 AND episode_number = 1
            """,
            (existing_media_id,),
        ).fetchone()["original_title"]
        markdown, stats = build_attribution_markdown(conn)
    assert ep_title == "Curated Pilot Title"
    assert "tvmaze" in markdown
    assert "CC-BY-SA-4.0" in markdown
    assert stats["total_provenance_records"] == 14

    # Verify circuit breaker aborts on zero matched shows
    with pytest.raises(CircuitBreakerError):
        run_tvmaze_sync(payloads_override=[])
