"""Unit and PostgreSQL integration tests for multi-country Wikidata syncs."""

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
from etl.run_wikidata_relationships_sync import run_relationships_sync
from etl.run_wikidata_satellites_sync import run_satellites_sync
from etl.run_wikidata_sync import CircuitBreakerError, run_sync
from etl.wikidata.markets import (
    MARKETS,
    build_aliases_hydration_query,
    build_country_qids_query,
    build_external_ids_hydration_query,
    build_languages_hydration_query,
    build_relationships_hydration_query,
    build_speakers_hydration_query,
    chunk_qids,
    fetch_hydrated_bindings,
    get_market,
    source_name_for_market,
)
from etl.wikidata.satellites import transform_external_id_bindings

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

    tmp_dir = Path(tempfile.mkdtemp(prefix="iddb_pg_intl_test_"))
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


def test_market_registry_and_source_name_isolation() -> None:
    """Verify market lookup, Italy backward-compatibility, and per-country source isolation."""
    assert set(MARKETS) >= {"IT", "FR", "ES", "DE", "GB", "US", "JP", "MX", "BR", "KR"}
    assert get_market("jp").country_qids == ("Q17",)
    assert get_market("jp").native_label_lang == "ja"
    assert get_market("fr").native_label_lang is None

    assert source_name_for_market("wikidata", None) == "wikidata"
    assert source_name_for_market("wikidata", "IT") == "wikidata"
    assert source_name_for_market("wikidata", "fr") == "wikidata_fr"
    assert source_name_for_market("wikidata_aliases", "JP") == "wikidata_aliases_jp"

    with pytest.raises(ValueError, match="Unsupported market country code"):
        get_market("ZZ")


def test_sparql_builders_and_chunked_hydration() -> None:
    """Verify optimizer hints, localized sitelinks, native alias labels, QID validation, and chunking."""
    jp = get_market("JP")
    fr = get_market("FR")

    qids_query = build_country_qids_query(jp)
    assert 'hint:Query hint:optimizer "None"' in qids_query
    assert "wd:Q17" in qids_query
    assert "wd:Q622807" in qids_query

    speakers_q = build_speakers_hydration_query(["Q1075878"], jp)
    assert "VALUES ?person { wd:Q1075878 }" in speakers_q
    assert "COALESCE(SAMPLE(?label_en), SAMPLE(?label_mul), SAMPLE(?label_ja))" in speakers_q

    aliases_jp = build_aliases_hydration_query(["Q1075878"], jp)
    assert '?person rdfs:label ?aliasName .' in aliases_jp
    assert 'FILTER(LANG(?aliasName) = "ja")' in aliases_jp

    aliases_fr = build_aliases_hydration_query(["Q2977199"], fr)
    assert '?person rdfs:label ?aliasName .' not in aliases_fr

    ext_jp = build_external_ids_hydration_query(["Q1075878"], jp)
    assert "<https://ja.wikipedia.org/>" in ext_jp
    assert 'BIND("jawiki" AS ?provider)' in ext_jp

    rel_q = build_relationships_hydration_query(["Q1075878"])
    lang_q = build_languages_hydration_query(["Q1075878"])
    assert "VALUES ?person { wd:Q1075878 }" in rel_q
    assert "VALUES ?person { wd:Q1075878 }" in lang_q

    with pytest.raises(ValueError, match="Invalid Wikidata QID"):
        build_speakers_hydration_query(["Q123; DROP"], jp)

    chunks = chunk_qids(["Q30", "Q10", "Q20", "Q10", "invalid"], chunk_size=2)
    assert chunks == [["Q10", "Q20"], ["Q30"]]

    sleeps: list[float] = []
    calls: list[str] = []

    def fake_fetch(query: str) -> list[dict[str, Any]]:
        calls.append(query)
        return [{"chunk": {"type": "literal", "value": str(len(calls))}}]

    combined = fetch_hydrated_bindings(
        ["Q1", "Q2", "Q3"],
        lambda chunk: f"VALUES {{ {' '.join(chunk)} }}",
        chunk_size=2,
        inter_chunk_delay=0.25,
        fetch_fn=fake_fetch,
        sleep_fn=sleeps.append,
    )
    assert len(calls) == 2
    assert len(combined) == 2
    assert sleeps == [0.25]


def test_international_wiki_provider_normalization() -> None:
    """Verify localized Wikipedia URLs (jawiki, frwiki, dewiki, kowiki) unquote cleanly."""
    bindings = [
        {
            "person": {"type": "uri", "value": "http://www.wikidata.org/entity/Q1075878"},
            "provider": {"type": "literal", "value": "jawiki"},
            "externalId": {
                "type": "literal",
                "value": "https://ja.wikipedia.org/wiki/%E9%87%8E%E6%B2%A2%E9%9B%85%E5%AD%90",
            },
        },
        {
            "person": {"type": "uri", "value": "http://www.wikidata.org/entity/Q2977199"},
            "provider": {"type": "literal", "value": "frwiki"},
            "externalId": {
                "type": "literal",
                "value": "https://fr.wikipedia.org/wiki/Brigitte_Lecordier",
            },
        },
    ]
    res = transform_external_id_bindings(bindings)
    assert res.discarded_count == 0
    assert [(r.provider, r.external_id) for r in res.records] == [
        ("jawiki", "野沢雅子"),
        ("frwiki", "Brigitte_Lecordier"),
    ]


def test_multi_country_sync_isolation_and_idempotency(pg_env: None) -> None:
    """Verify FR and JP syncs keep isolated circuit breakers, capture kanji aliases, and are idempotent."""
    fr_bindings = [
        {
            "person": {"type": "uri", "value": "http://www.wikidata.org/entity/Q2925444"},
            "displayName": {"type": "literal", "value": "Brigitte Lecordier"},
            "familyNames": {"type": "literal", "value": "Lecordier"},
            "genderUris": {"type": "uri", "value": "http://www.wikidata.org/entity/Q6581072"},
            "nativeLangCodes": {"type": "literal", "value": "fr"},
            "countryCodes": {"type": "literal", "value": "FR"},
        }
    ]
    jp_bindings = [
        {
            "person": {"type": "uri", "value": "http://www.wikidata.org/entity/Q1075878"},
            "displayName": {"type": "literal", "value": "Masako Nozawa"},
            "familyNames": {"type": "literal", "value": "Nozawa"},
            "genderUris": {"type": "uri", "value": "http://www.wikidata.org/entity/Q6581072"},
            "nativeLangCodes": {"type": "literal", "value": "ja"},
            "countryCodes": {"type": "literal", "value": "JP"},
        },
        {
            "person": {"type": "uri", "value": "http://www.wikidata.org/entity/Q239784"},
            "displayName": {"type": "literal", "value": "Ryo Horikawa"},
            "familyNames": {"type": "literal", "value": "Horikawa"},
            "genderUris": {"type": "uri", "value": "http://www.wikidata.org/entity/Q6581097"},
            "nativeLangCodes": {"type": "literal", "value": "ja"},
            "countryCodes": {"type": "literal", "value": "JP"},
        },
        {
            "person": {"type": "uri", "value": "http://www.wikidata.org/entity/Q233834"},
            "displayName": {"type": "literal", "value": "Megumi Hayashibara"},
            "familyNames": {"type": "literal", "value": "Hayashibara"},
            "genderUris": {"type": "uri", "value": "http://www.wikidata.org/entity/Q6581072"},
            "nativeLangCodes": {"type": "literal", "value": "ja"},
            "countryCodes": {"type": "literal", "value": "JP"},
        },
    ]

    # Sync JP (3 speakers) first, then FR (1 speaker) — FR must NOT trip JP's circuit breaker!
    s_jp_1 = run_sync(country="JP", bindings_override=jp_bindings)
    s_fr_1 = run_sync(country="FR", bindings_override=fr_bindings)
    assert s_jp_1.rows_inserted == 3
    assert s_fr_1.rows_inserted == 1

    # Sync JP satellites (native kanji alias + jawiki sitelink) and empty initial FR relationships
    sat_jp = run_satellites_sync(
        targets=("aliases", "languages", "external_ids"),
        country="JP",
        allow_empty_initial=True,
        aliases_bindings_override=[
            {
                "person": {"type": "uri", "value": "http://www.wikidata.org/entity/Q1075878"},
                "aliasType": {"type": "literal", "value": "other"},
                "aliasName": {"type": "literal", "xml:lang": "ja", "value": "野沢雅子"},
            }
        ],
        languages_bindings_override=[
            {
                "person": {"type": "uri", "value": "http://www.wikidata.org/entity/Q1075878"},
                "role": {"type": "literal", "value": "native"},
                "langCode": {"type": "literal", "value": "ja"},
            }
        ],
        external_ids_bindings_override=[
            {
                "person": {"type": "uri", "value": "http://www.wikidata.org/entity/Q1075878"},
                "provider": {"type": "literal", "value": "jawiki"},
                "externalId": {
                    "type": "literal",
                    "value": "https://ja.wikipedia.org/wiki/%E9%87%8E%E6%B2%A2%E9%9B%85%E5%AD%90",
                },
            }
        ],
    )
    assert sat_jp.results["aliases"].rows_inserted == 1
    assert sat_jp.results["languages"].rows_inserted == 1
    assert sat_jp.results["external_ids"].rows_inserted == 1

    rel_fr = run_relationships_sync(
        country="FR",
        allow_empty_initial=True,
        bindings_override=[],
    )
    assert rel_fr.status == "succeeded"
    assert rel_fr.rows_inserted == 0

    # Second run of JP and FR must be strictly idempotent (0 inserted, 0 updated)
    s_jp_2 = run_sync(country="JP", bindings_override=jp_bindings)
    s_fr_2 = run_sync(country="FR", bindings_override=fr_bindings)
    assert (s_jp_2.rows_inserted, s_jp_2.rows_updated, s_jp_2.rows_unchanged) == (0, 0, 3)
    assert (s_fr_2.rows_inserted, s_fr_2.rows_updated, s_fr_2.rows_unchanged) == (0, 0, 1)

    # Dropping JP from 3 -> 1 trips ONLY JP's circuit breaker (min_allowed = int(3 * 0.70) = 2)
    with pytest.raises(CircuitBreakerError):
        run_sync(country="JP", bindings_override=jp_bindings[:1])

    with transaction() as conn:
        sources = {
            row["source"]
            for row in conn.execute("SELECT DISTINCT source FROM public.etl_runs").fetchall()
        }
        alias_row = conn.execute(
            """
            SELECT a.alias_name, a.locale
            FROM public.speaker_aliases a
            JOIN public.speakers s ON s.id = a.speaker_id
            WHERE s.wikidata_qid = 'Q1075878'
            """
        ).fetchone()
        wiki_row = conn.execute(
            """
            SELECT e.provider, e.external_id
            FROM public.speaker_external_ids e
            JOIN public.speakers s ON s.id = e.speaker_id
            WHERE s.wikidata_qid = 'Q1075878'
            """
        ).fetchone()

    assert {"wikidata_jp", "wikidata_fr", "wikidata_aliases_jp", "wikidata_relationships_fr"} <= sources
    assert alias_row == {"alias_name": "野沢雅子", "locale": "ja"}
    assert wiki_row == {"provider": "jawiki", "external_id": "野沢雅子"}
