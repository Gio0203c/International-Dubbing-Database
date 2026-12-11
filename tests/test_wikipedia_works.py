"""Unit and PostgreSQL integration tests for Wikipedia work dubbing credits ETL."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from etl.db import transaction
from etl.export_attribution import build_attribution_markdown
from etl.run_wikipedia_works_sync import run_wikipedia_works_sync
from etl.wikipedia.extract import RawWikipediaPage
from etl.wikipedia.works import (
    build_work_sitelinks_query,
    extract_work_dubbing_credits,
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

    tmp_dir = Path(tempfile.mkdtemp(prefix="iddb_pg_wiki_works_test_"))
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


def _page(title: str, qid: str, wikitext: str, rev_id: int = 123456) -> RawWikipediaPage:
    return RawWikipediaPage(
        wiki_lang="it",
        page_id=999,
        revision_id=rev_id,
        page_title=title,
        page_url=f"https://it.wikipedia.org/wiki/{title.replace(' ', '_')}",
        wikidata_qid=qid,
        wikitext=wikitext,
        content_hash="abc",
    )


def test_parse_work_dubbing_sections_and_anti_laundering() -> None:
    q = build_work_sitelinks_query(["Q15659308"], "it")
    assert "wd:Q15659308" in q
    assert "https://it.wikipedia.org/" in q

    wikitext = """
== Trama ==
Storia del film.

== Doppiaggio ==
{| class="wikitable"
! Personaggio !! Attore !! Doppiatore
|-
| Neo || [[Keanu Reeves]] || [[Luca Ward]]<ref>Titoli di coda</ref>
|-
| Morpheus || [[Laurence Fishburne]] || [[Massimo Corvo]]
|}

* Trinity (interpretata da Carrie-Anne Moss), doppiata da [[Pinella Dragani]]
* Direzione del doppiaggio: [[Francesco Vairano]]
* Dialoghi italiani: [[Ruggero Busetti]]

== Collegamenti esterni ==
* https://www.imdb.com/title/tt0133093/
"""
    bundle = extract_work_dubbing_credits(_page("Matrix", "Q83495", wikitext))
    assert bundle.skipped_reason is None
    assert len(bundle.credits) == 5
    assert bundle.credits[0].character_name == "Neo"
    assert bundle.credits[0].original_actor_name == "Keanu Reeves"
    assert bundle.credits[0].speaker_label == "Luca Ward"
    assert bundle.credits[2].character_name == "Trinity"
    assert bundle.credits[2].speaker_label == "Pinella Dragani"
    assert bundle.credits[3].role_type == "dubbing_director"
    assert bundle.credits[4].role_type == "dialogue_adapter"

    # Unsourced template must hard-skip
    unsourced = extract_work_dubbing_credits(
        _page("Matrix", "Q83495", "{{F|cinema}}\n== Doppiaggio ==\n* Neo: [[Luca Ward]]")
    )
    assert unsourced.skipped_reason == "copyviol_or_unsourced"
    assert unsourced.credits == ()

    # Proprietary catalog link INSIDE dubbing section must hard-skip
    laundered = extract_work_dubbing_credits(
        _page(
            "Matrix",
            "Q83495",
            "== Doppiaggio ==\nFonte: https://www.antoniogenna.net/doppiaggio/film/matrix.htm\n* Neo: [[Luca Ward]]",
        )
    )
    assert laundered.skipped_reason == "proprietary_catalog_ref_in_section"
    assert laundered.credits == ()

    # Named ref defined outside dubbing section pointing to Il mondo dei doppiatori must hard-skip
    named_ref_laundered = extract_work_dubbing_credits(
        _page(
            "Matrix",
            "Q83495",
            '== Doppiaggio ==\n* Neo: [[Luca Ward]]<ref name="genna" />\n'
            '== Note ==\n<ref name="genna">Scheda su {{Il mondo dei doppiatori|film/matrix}}</ref>',
        )
    )
    assert named_ref_laundered.skipped_reason == "proprietary_catalog_ref_in_section"
    assert named_ref_laundered.credits == ()

    # Page with {{Il mondo dei doppiatori}} external link and no inline ref in dubbing section must hard-skip
    implicit_genna = extract_work_dubbing_credits(
        _page(
            "Matrix",
            "Q83495",
            "== Doppiaggio ==\n* Neo: [[Luca Ward]]\n== Collegamenti esterni ==\n* {{Il mondo dei doppiatori|film/matrix}}",
        )
    )
    assert implicit_genna.skipped_reason == "proprietary_catalog_page_without_section_ref"
    assert implicit_genna.credits == ()


def test_wikipedia_works_sync_closed_world_and_idempotency(pg_env: None) -> None:
    with transaction() as conn:
        ms = conn.execute(
            """
            INSERT INTO public.media_sources (original_title, media_type, release_year, wikidata_qid, primary_source)
            VALUES ('The Matrix', 'movie', 1999, 'Q83495', 'wikidata')
            RETURNING id
            """
        ).fetchone()
        assert ms is not None
        ms_id = int(ms["id"])

        sp1 = conn.execute(
            """
            INSERT INTO public.speakers (display_name, sort_name, wikidata_qid, primary_source)
            VALUES ('Luca Ward', 'Ward, Luca', 'Q3838315', 'wikidata')
            RETURNING id
            """
        ).fetchone()
        sp2 = conn.execute(
            """
            INSERT INTO public.speakers (display_name, sort_name, wikidata_qid, primary_source)
            VALUES ('Francesco Vairano', 'Vairano, Francesco', 'Q3750780', 'wikidata')
            RETURNING id
            """
        ).fetchone()
        # Ambiguous homonym speaker: must NOT match by display_name
        conn.execute(
            """
            INSERT INTO public.speakers (display_name, sort_name, primary_source)
            VALUES ('Mario Rossi', 'Rossi, Mario', 'wikidata'),
                   ('Mario Rossi', 'Rossi, Mario', 'wikidata')
            """
        )
        assert sp1 and sp2

        conn.execute(
            """
            INSERT INTO public.characters (name, media_source_id, primary_source)
            VALUES ('Neo', %s, 'wikidata')
            """,
            (ms_id,),
        )

    pages = [
        _page(
            "Matrix",
            "Q83495",
            """
== Doppiaggio ==
* Neo (interpretato da Keanu Reeves), doppiato da [[Luca Ward]]
* Morpheus: [[Doppiatore Non Esistente]]
* Cypher: [[Mario Rossi]]
* Direzione del doppiaggio: [[Francesco Vairano]]
""",
            rev_id=777888,
        )
    ]

    first = run_wikipedia_works_sync(pages_override=pages)
    assert first.status == "succeeded"
    assert first.load.works_processed == 1
    assert first.load.editions_inserted == 1
    assert first.load.characters_inserted == 0
    assert first.load.original_actors_inserted == 1
    assert first.load.credits_inserted == 2
    assert first.load.credits_unmatched_speaker == 2

    # Second run must be completely idempotent.
    second = run_wikipedia_works_sync(pages_override=pages)
    assert second.load.editions_inserted == 0
    assert second.load.characters_inserted == 0
    assert second.load.original_actors_inserted == 0
    assert second.load.credits_inserted == 0
    assert second.load.provenance_inserted == 0

    with transaction() as conn:
        linked_actor = conn.execute(
            """
            SELECT oa.display_name, s.display_name AS speaker_name
            FROM public.dubbing_credits dc
            JOIN public.original_actors oa ON oa.id = dc.original_actor_id
            JOIN public.speakers s ON s.id = dc.speaker_id
            WHERE dc.role_type = 'voice'
            """
        ).fetchone()
        assert linked_actor == {"display_name": "Keanu Reeves", "speaker_name": "Luca Ward"}

        staged_count = conn.execute(
            "SELECT COUNT(*) AS n FROM staging.wikipedia_raw WHERE page_id = 999 AND revision_id = 777888"
        ).fetchone()["n"]
        assert staged_count == 1

        markdown, summary = build_attribution_markdown(conn)
        assert "itwiki" in markdown
        assert summary["total_provenance_records"] > 0
