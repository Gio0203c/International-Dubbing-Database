"""Unit and PostgreSQL integration tests for MusicBrainz Core (CC0-1.0) ETL."""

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
from etl.musicbrainz.extract import strip_supplementary_fields
from etl.musicbrainz.transform import transform_musicbrainz_artist
from etl.run_musicbrainz_sync import run_musicbrainz_sync
from etl.run_wikidata_sync import CircuitBreakerError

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

    tmp_dir = Path(tempfile.mkdtemp(prefix="iddb_pg_mb_test_"))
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


def _sample_mb_artist() -> dict[str, Any]:
    return {
        "id": "450d2e04-324b-4e66-b72a-5cf12f2119b6",
        "name": "Jacopo Sarno",
        "sort-name": "Sarno, Jacopo",
        "type": "Person",
        "gender": "Male",
        "country": "IT",
        "life-span": {"begin": "1989-09-01", "end": None, "ended": False},
        # Supplementary Data (CC BY-NC-SA) that MUST be stripped immediately:
        "annotation": "Non-commercial annotation that must never be stored.",
        "tags": [{"name": "pop", "count": 5}],
        "rating": {"value": 4.5, "votes-count": 10},
        "genres": [{"name": "pop"}],
        "aliases": [
            {"name": "Jacopo Sarno", "type": "Artist name", "locale": "it"},
            {"name": "J. Sarno", "type": "Search hint", "locale": "en_US"},
            {"name": "Jacopo Maria Sarno", "type": "Legal name", "locale": "it"},
        ],
    }


def test_strip_supplementary_and_transform_core_artist() -> None:
    """Verify CC BY-NC-SA supplementary keys are stripped and Core Data normalizes cleanly."""
    raw = _sample_mb_artist()
    cleaned = strip_supplementary_fields(raw)
    for forbidden in ("annotation", "tags", "rating", "genres"):
        assert forbidden not in cleaned

    rec = transform_musicbrainz_artist(raw)
    assert rec is not None
    assert rec.mbid == "450d2e04-324b-4e66-b72a-5cf12f2119b6"
    assert rec.sort_name == "Sarno, Jacopo"
    assert rec.legal_name == "Jacopo Maria Sarno"
    assert rec.gender == "male"
    assert rec.country_code == "IT"
    assert (rec.birth_year, rec.birth_month, rec.birth_day) == (1989, 9, 1)
    assert any(a.alias_name == "J. Sarno" and a.locale == "en-US" for a in rec.aliases)

    # Groups / bands must be skipped
    group_payload = {**_sample_mb_artist(), "type": "Group"}
    assert transform_musicbrainz_artist(group_payload) is None


def test_musicbrainz_enrichment_idempotency_verified_protection_and_provenance(
    pg_env: None,
) -> None:
    """Verify NULL-only backfill, verified protection, strict idempotency, and CC0 provenance."""
    mbid = "450d2e04-324b-4e66-b72a-5cf12f2119b6"
    with transaction() as conn:
        sp_id = conn.execute(
            """
            INSERT INTO public.speakers (
                display_name, sort_name, wikidata_qid, primary_source
            )
            VALUES ('Jacopo Sarno', 'Jacopo Sarno', 'Q1677940', 'wikidata')
            RETURNING id
            """
        ).fetchone()["id"]
        conn.execute(
            """
            INSERT INTO public.speaker_external_ids (speaker_id, provider, external_id)
            VALUES (%s, 'musicbrainz', %s)
            """,
            (sp_id, mbid),
        )

    payload = _sample_mb_artist()

    # Pass 1: backfills sort_name, legal_name, gender, country_code, birth date + 2 distinct aliases
    res1 = run_musicbrainz_sync(payloads_override=[payload])
    assert res1.status == "succeeded"
    assert res1.load.speakers_matched == 1
    assert res1.load.speakers_updated == 1
    assert res1.load.aliases_inserted == 2
    assert res1.load.provenance_inserted == 3

    with transaction() as conn:
        row = conn.execute(
            """
            SELECT sort_name, legal_name, gender, country_code,
                   birth_year, birth_month, birth_day
            FROM public.speakers WHERE id = %s
            """,
            (sp_id,),
        ).fetchone()
    assert row == {
        "sort_name": "Sarno, Jacopo",
        "legal_name": "Jacopo Maria Sarno",
        "gender": "male",
        "country_code": "IT",
        "birth_year": 1989,
        "birth_month": 9,
        "birth_day": 1,
    }

    # Pass 2: strictly idempotent (0 updates, 0 new aliases, 0 duplicate provenance)
    res2 = run_musicbrainz_sync(payloads_override=[payload])
    assert res2.load.speakers_updated == 0
    assert res2.load.aliases_inserted == 0
    assert res2.load.provenance_inserted == 0

    # Verified rows are never overwritten
    with transaction() as conn:
        conn.execute(
            "UPDATE public.speakers SET sort_name = 'Custom, Jacopo', is_verified = TRUE WHERE id = %s",
            (sp_id,),
        )
    res3 = run_musicbrainz_sync(payloads_override=[payload])
    assert res3.load.speakers_updated == 0
    with transaction() as conn:
        sort_after = conn.execute(
            "SELECT sort_name FROM public.speakers WHERE id = %s", (sp_id,)
        ).fetchone()["sort_name"]
        markdown, stats = build_attribution_markdown(conn)
    assert sort_after == "Custom, Jacopo"
    assert "musicbrainz_core" in markdown
    assert "CC0-1.0" in markdown
    assert stats["total_provenance_records"] == 3

    with pytest.raises(CircuitBreakerError):
        run_musicbrainz_sync(payloads_override=[])
