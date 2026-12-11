"""Anti-data-laundering Wikipedia work dubbing credits parser and loader (CC BY-SA 4.0)."""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import unquote

import psycopg

from etl.wikidata.transform import clean_text, parse_qid
from etl.wikipedia.extract import RawWikipediaPage
from etl.wikipedia.transform import (
    detect_compliance_flags,
    has_copyviol_or_unsourced,
)

LOGGER = logging.getLogger(__name__)

WIKIPEDIA_ATTRIBUTION_TEMPLATE = (
    "Wikipedia contributors ({lang}.wikipedia.org), licensed under CC BY-SA 4.0."
)

PROPRIETARY_CATALOG_RE = re.compile(
    r"(?:antoniogenna(?:\.net)?|antonio\s+genna|il\s*mondo\s*dei\s*doppiatori|"
    r"behind\s*the\s*voice\s*actors|imdb\.com|themoviedb\.org|myanimelist\.net|"
    r"anidb\.net|anilist\.co|animeclick\.it)",
    re.IGNORECASE,
)

DUBBING_CATALOG_PAGE_RE = re.compile(
    r"(?:\{\{\s*Il\s+mondo\s+dei\s+doppiatori\b|antoniogenna\.net)",
    re.IGNORECASE,
)

NAMED_REF_DEF_RE = re.compile(
    r"<ref\b[^>]*\bname\s*=\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s/>]+))[^>]*>(.*?)</ref>",
    re.IGNORECASE | re.DOTALL,
)
NAMED_REF_USE_RE = re.compile(
    r"<ref\b[^>]*\bname\s*=\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s/>]+))[^>]*/>",
    re.IGNORECASE,
)

WORK_DUBBING_HEADING_RE = re.compile(
    r"^(={2,4})\s*(Doppiaggio|Doppiatori|Personaggi\s+e\s+doppiatori|"
    r"Doppiaggio\s+italiano|Cast\s+vocale|Voci\s+italiane)\s*\1\s*$",
    re.IGNORECASE | re.MULTILINE,
)

ANY_HEADING_RE = re.compile(r"^(={2,6})\s*[^=\n]+?\s*\1\s*$", re.MULTILINE)
REF_BLOCK_RE = re.compile(r"<ref\b[^>]*>.*?</ref>|<ref\b[^>]*/>", re.IGNORECASE | re.DOTALL)
COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
HTML_TAG_RE = re.compile(r"<[^>]+>")
WIKILINK_RE = re.compile(r"\[\[([^|\]]+)(?:\|([^\]]+))?\]\]")
PLACEHOLDER_ACTOR_NAMES = frozenset(
    {"?", "-", "–", "—", "n/a", "n/d", "nd", "sconosciuto", "unknown", "nessuno"}
)


def _clean_actor_name(value: str | None) -> str | None:
    cleaned = clean_text(value) if value else None
    if not cleaned or cleaned.lower() in PLACEHOLDER_ACTOR_NAMES:
        return None
    return cleaned

CREW_DIRECTOR_RE = re.compile(
    r"(?:direzione\s+del\s+doppiaggio|direttore\s+del\s+doppiaggio)\s*[:\-–]\s*(.+)",
    re.IGNORECASE,
)
CREW_ADAPTER_RE = re.compile(
    r"(?:dialoghi\s+italiani|adattamento\s+dialoghi|adattamento)\s*[:\-–]\s*(.+)",
    re.IGNORECASE,
)
BULLET_DOPPIATO_RE = re.compile(
    r"^(.+?)\s*(?:\([^)]*(?:interpretat[oa]|voce\s+originale)\s+da\s+([^)]+)\))?"
    r"\s*,?\s*doppiat[oa]\s+da\s+(.+)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ExtractedWorkCredit:
    """Normalized dubbing credit extracted from a Wikipedia work article."""

    character_name: str | None
    speaker_wiki_target: str | None
    speaker_label: str
    role_type: str = "voice"
    original_actor_name: str | None = None


@dataclass(frozen=True)
class WikipediaWorkCreditsBundle:
    """Extracted dubbing credits and compliance metadata for one Wikipedia work page."""

    wiki_lang: str
    page_id: int
    revision_id: int
    page_title: str
    page_url: str
    wikidata_qid: str | None
    credits: tuple[ExtractedWorkCredit, ...]
    skipped_reason: str | None = None


@dataclass
class WikipediaWorksLoadResult:
    """Row-level counters accumulated across Wikipedia work credits loads."""

    works_processed: int = 0
    works_skipped_compliance: int = 0
    editions_inserted: int = 0
    characters_inserted: int = 0
    original_actors_inserted: int = 0
    credits_inserted: int = 0
    credits_unmatched_speaker: int = 0
    provenance_inserted: int = 0

    def add(self, other: WikipediaWorksLoadResult) -> None:
        """Accumulate counters from another result in place."""
        self.works_processed += other.works_processed
        self.works_skipped_compliance += other.works_skipped_compliance
        self.editions_inserted += other.editions_inserted
        self.characters_inserted += other.characters_inserted
        self.original_actors_inserted += other.original_actors_inserted
        self.credits_inserted += other.credits_inserted
        self.credits_unmatched_speaker += other.credits_unmatched_speaker
        self.provenance_inserted += other.provenance_inserted


def build_work_sitelinks_query(work_qids: Sequence[str], wiki_lang: str = "it") -> str:
    """Build a WDQS query resolving work QIDs to Wikipedia article titles."""
    lang = wiki_lang.strip().lower()
    if not re.fullmatch(r"[a-z]{2}", lang):
        raise ValueError(f"Invalid wiki_lang: {wiki_lang!r}")
    valid_qids: list[str] = []
    for raw in work_qids:
        qid = parse_qid(raw)
        if not qid:
            raise ValueError(f"Invalid Wikidata QID: {raw!r}")
        if qid not in valid_qids:
            valid_qids.append(qid)
    if not valid_qids:
        raise ValueError("At least one valid Wikidata QID is required.")

    values = " ".join(f"wd:{q}" for q in valid_qids)
    return (
        "SELECT ?work ?title WHERE {\n"
        f"  VALUES ?work {{ {values} }}\n"
        "  ?article schema:about ?work ;\n"
        f"           schema:isPartOf <https://{lang}.wikipedia.org/> ;\n"
        "           schema:name ?title .\n"
        "}\n"
    )


def _strip_markup(raw: str) -> str:
    text = COMMENT_RE.sub("", raw)
    text = REF_BLOCK_RE.sub("", text)
    text = HTML_TAG_RE.sub(" ", text)
    text = WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), text)
    text = text.replace("'''", "").replace("''", "")
    return clean_text(text) or ""


def _extract_first_wikilink(raw: str) -> tuple[str | None, str]:
    cleaned_raw = COMMENT_RE.sub("", raw)
    cleaned_raw = REF_BLOCK_RE.sub("", cleaned_raw)
    match = WIKILINK_RE.search(cleaned_raw)
    if match:
        target = clean_text(match.group(1))
        label = clean_text(match.group(2) or match.group(1)) or ""
        return target, label
    return None, _strip_markup(cleaned_raw)


def _extract_all_wikilinks(raw: str) -> list[tuple[str | None, str]]:
    cleaned_raw = COMMENT_RE.sub("", raw)
    cleaned_raw = REF_BLOCK_RE.sub("", cleaned_raw)
    links: list[tuple[str | None, str]] = []
    for match in WIKILINK_RE.finditer(cleaned_raw):
        target = clean_text(match.group(1))
        label = clean_text(match.group(2) or match.group(1))
        if label:
            links.append((target, label))
    if links:
        return links
    plain = _strip_markup(cleaned_raw)
    if not plain:
        return []
    return [(None, part.strip()) for part in re.split(r"[,;]", plain) if part.strip()]


def _extract_dubbing_sections(wikitext: str) -> list[str]:
    sections: list[str] = []
    for match in WORK_DUBBING_HEADING_RE.finditer(wikitext):
        level = len(match.group(1))
        start = match.end()
        end = len(wikitext)
        for next_h in ANY_HEADING_RE.finditer(wikitext, start):
            if len(next_h.group(1)) <= level:
                end = next_h.start()
                break
        sections.append(wikitext[start:end])
    return sections


def _parse_wikitable(table_text: str) -> list[ExtractedWorkCredit]:
    credits: list[ExtractedWorkCredit] = []
    rows: list[list[str]] = []
    current_row: list[str] = []
    headers: list[str] = []

    for raw_line in table_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("{|") or line.startswith("|+"):
            continue
        if line.startswith("|}"):
            if current_row:
                rows.append(current_row)
            break
        if line.startswith("|-"):
            if current_row:
                rows.append(current_row)
                current_row = []
            continue
        if line.startswith("!") and not rows and not current_row:
            parts = [p.strip() for p in line[1:].split("!!")]
            for p in parts:
                if "|" in p and not p.startswith("[["):
                    p = p.split("|", 1)[1]
                headers.append(_strip_markup(p).lower())
            continue
        if line.startswith("|"):
            content = line[1:]
            cells = content.split("||")
            for cell in cells:
                c = cell.strip()
                if "|" in c and not c.startswith("[["):
                    prefix, rest = c.split("|", 1)
                    if "=" in prefix and "[[" not in prefix:
                        c = rest.strip()
                current_row.append(c)

    if not rows:
        return credits

    char_idx = 0
    actor_idx: int | None = None
    speaker_idx = 1 if len(rows[0]) == 2 else 2

    if headers:
        for idx, h in enumerate(headers):
            if any(k in h for k in ("personagg", "ruol")):
                char_idx = idx
            elif any(k in h for k in ("doppiator", "voce italian", "italiano")):
                speaker_idx = idx
            elif any(k in h for k in ("attor", "interpret", "originale")):
                actor_idx = idx

    for row in rows:
        if len(row) <= max(char_idx, speaker_idx):
            continue
        char_name = _strip_markup(row[char_idx])
        if not char_name:
            continue
        actor_name = _clean_actor_name(
            _strip_markup(row[actor_idx])
            if actor_idx is not None and actor_idx < len(row)
            else None
        )
        target, label = _extract_first_wikilink(row[speaker_idx])
        if not label:
            continue
        credits.append(
            ExtractedWorkCredit(
                character_name=char_name,
                speaker_wiki_target=target,
                speaker_label=label,
                role_type="voice",
                original_actor_name=actor_name or None,
            )
        )
    return credits


def _parse_section_credits(section_text: str) -> list[ExtractedWorkCredit]:
    credits: list[ExtractedWorkCredit] = []

    # 1. Extract wikitables
    remaining_lines: list[str] = []
    in_table = False
    table_buf: list[str] = []
    for line in section_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("{|"):
            in_table = True
            table_buf = [line]
            continue
        if in_table:
            table_buf.append(line)
            if stripped.startswith("|}"):
                in_table = False
                credits.extend(_parse_wikitable("\n".join(table_buf)))
                table_buf = []
            continue
        remaining_lines.append(line)

    # 2. Extract bullet lines and crew lines
    for line in remaining_lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("*"):
            body = stripped.lstrip("*").strip()
            dir_m = CREW_DIRECTOR_RE.match(_strip_markup(body))
            if dir_m:
                raw_tail = body.split(":", 1)[1] if ":" in body else body
                for target, label in _extract_all_wikilinks(raw_tail):
                    credits.append(
                        ExtractedWorkCredit(
                            character_name=None,
                            speaker_wiki_target=target,
                            speaker_label=label,
                            role_type="dubbing_director",
                        )
                    )
                continue

            adp_m = CREW_ADAPTER_RE.match(_strip_markup(body))
            if adp_m:
                raw_tail = body.split(":", 1)[1] if ":" in body else body
                for target, label in _extract_all_wikilinks(raw_tail):
                    credits.append(
                        ExtractedWorkCredit(
                            character_name=None,
                            speaker_wiki_target=target,
                            speaker_label=label,
                            role_type="dialogue_adapter",
                        )
                    )
                continue

            dopp_m = BULLET_DOPPIATO_RE.match(body)
            if dopp_m:
                char_name = _strip_markup(dopp_m.group(1))
                actor_name = _clean_actor_name(_strip_markup(dopp_m.group(2)) if dopp_m.group(2) else None)
                target, label = _extract_first_wikilink(dopp_m.group(3))
                if char_name and label:
                    credits.append(
                        ExtractedWorkCredit(
                            character_name=char_name,
                            speaker_wiki_target=target,
                            speaker_label=label,
                            role_type="voice",
                            original_actor_name=actor_name or None,
                        )
                    )
                continue

            if ":" in body:
                left_raw, right_raw = body.split(":", 1)
                char_name = _strip_markup(left_raw)
                target, label = _extract_first_wikilink(right_raw)
                if char_name and label:
                    credits.append(
                        ExtractedWorkCredit(
                            character_name=char_name,
                            speaker_wiki_target=target,
                            speaker_label=label,
                            role_type="voice",
                        )
                    )
                continue

    return credits


def extract_work_dubbing_credits(page: RawWikipediaPage) -> WikipediaWorkCreditsBundle:
    """Extract dubbing credits from a Wikipedia work page with anti-data-laundering checks."""
    flags = detect_compliance_flags(page.wikitext, page.wiki_lang)
    if has_copyviol_or_unsourced(flags):
        return WikipediaWorkCreditsBundle(
            wiki_lang=page.wiki_lang,
            page_id=page.page_id,
            revision_id=page.revision_id,
            page_title=page.page_title,
            page_url=page.page_url,
            wikidata_qid=page.wikidata_qid,
            credits=(),
            skipped_reason="copyviol_or_unsourced",
        )

    sections = _extract_dubbing_sections(page.wikitext)
    if not sections:
        return WikipediaWorkCreditsBundle(
            wiki_lang=page.wiki_lang,
            page_id=page.page_id,
            revision_id=page.revision_id,
            page_title=page.page_title,
            page_url=page.page_url,
            wikidata_qid=page.wikidata_qid,
            credits=(),
        )

    named_ref_defs: dict[str, str] = {}
    for m in NAMED_REF_DEF_RE.finditer(page.wikitext):
        ref_name = (m.group(1) or m.group(2) or m.group(3) or "").strip().lower()
        if ref_name:
            named_ref_defs[ref_name] = m.group(4)

    page_has_dubbing_catalog_link = bool(DUBBING_CATALOG_PAGE_RE.search(page.wikitext))

    for sec in sections:
        if PROPRIETARY_CATALOG_RE.search(sec):
            return WikipediaWorkCreditsBundle(
                wiki_lang=page.wiki_lang,
                page_id=page.page_id,
                revision_id=page.revision_id,
                page_title=page.page_title,
                page_url=page.page_url,
                wikidata_qid=page.wikidata_qid,
                credits=(),
                skipped_reason="proprietary_catalog_ref_in_section",
            )
        for ref_use in NAMED_REF_USE_RE.finditer(sec):
            ref_name = (ref_use.group(1) or ref_use.group(2) or ref_use.group(3) or "").strip().lower()
            ref_body = named_ref_defs.get(ref_name, "")
            if ref_body and PROPRIETARY_CATALOG_RE.search(ref_body):
                return WikipediaWorkCreditsBundle(
                    wiki_lang=page.wiki_lang,
                    page_id=page.page_id,
                    revision_id=page.revision_id,
                    page_title=page.page_title,
                    page_url=page.page_url,
                    wikidata_qid=page.wikidata_qid,
                    credits=(),
                    skipped_reason="proprietary_catalog_ref_in_section",
                )
        if page_has_dubbing_catalog_link and not REF_BLOCK_RE.search(sec):
            return WikipediaWorkCreditsBundle(
                wiki_lang=page.wiki_lang,
                page_id=page.page_id,
                revision_id=page.revision_id,
                page_title=page.page_title,
                page_url=page.page_url,
                wikidata_qid=page.wikidata_qid,
                credits=(),
                skipped_reason="proprietary_catalog_page_without_section_ref",
            )

    deduped: list[ExtractedWorkCredit] = []
    seen: set[tuple[str | None, str, str]] = set()
    for sec in sections:
        for cr in _parse_section_credits(sec):
            key = (
                cr.character_name.lower() if cr.character_name else None,
                cr.speaker_label.lower(),
                cr.role_type,
            )
            if key not in seen:
                seen.add(key)
                deduped.append(cr)

    return WikipediaWorkCreditsBundle(
        wiki_lang=page.wiki_lang,
        page_id=page.page_id,
        revision_id=page.revision_id,
        page_title=page.page_title,
        page_url=page.page_url,
        wikidata_qid=page.wikidata_qid,
        credits=tuple(deduped),
    )


def _normalize_wiki_title_key(raw: str) -> str:
    cleaned = unquote(raw).strip().replace(" ", "_")
    return cleaned.lower()


def _record_wiki_provenance(
    cur: psycopg.Cursor[dict[str, Any]],
    *,
    entity_table: str,
    entity_id: int,
    source_type: str,
    source_lang: str,
    source_url: str,
    revision_id: int,
    run_id: int | None,
) -> int:
    attribution_text = WIKIPEDIA_ATTRIBUTION_TEMPLATE.format(lang=source_lang)
    row = cur.execute(
        """
        INSERT INTO public.provenance_records (
            entity_table,
            entity_id,
            source_type,
            source_lang,
            source_license,
            source_url,
            source_revision_id,
            attribution_text,
            etl_run_id
        )
        VALUES (%s, %s, %s, %s, 'CC-BY-SA-4.0', %s, %s, %s, %s)
        ON CONFLICT (
            entity_table,
            entity_id,
            COALESCE(field_name, ''),
            source_type,
            COALESCE(source_url, ''),
            COALESCE(source_revision_id, ''),
            COALESCE(distribution_edition, ''),
            COALESCE(credit_timecode, '')
        ) DO NOTHING
        RETURNING id
        """,
        (
            entity_table,
            entity_id,
            source_type,
            source_lang,
            source_url,
            str(revision_id),
            attribution_text,
            run_id,
        ),
    ).fetchone()
    return 1 if row is not None else 0


def load_wikipedia_work_credits(
    conn: psycopg.Connection[dict[str, Any]],
    bundles: Sequence[WikipediaWorkCreditsBundle],
    *,
    run_id: int | None = None,
) -> WikipediaWorksLoadResult:
    """Idempotently load extracted Wikipedia work dubbing credits using closed-world speaker matching."""
    result = WikipediaWorksLoadResult()
    run_ts = datetime.now(timezone.utc)

    with conn.cursor() as cur:
        # Build unambiguous closed-world speaker indexes.
        display_buckets: dict[str, set[int]] = defaultdict(set)
        for row in cur.execute("SELECT id, display_name FROM public.speakers").fetchall():
            key = str(row["display_name"]).strip().lower()
            if key:
                display_buckets[key].add(int(row["id"]))
        speaker_by_display = {
            k: next(iter(ids)) for k, ids in display_buckets.items() if len(ids) == 1
        }

        alias_buckets: dict[str, set[int]] = defaultdict(set)
        for row in cur.execute("SELECT speaker_id, alias_name FROM public.speaker_aliases").fetchall():
            key = str(row["alias_name"]).strip().lower()
            if key:
                alias_buckets[key].add(int(row["speaker_id"]))
        speaker_by_alias = {
            k: next(iter(ids)) for k, ids in alias_buckets.items() if len(ids) == 1
        }

        wiki_langs = sorted({b.wiki_lang for b in bundles}) or ["it"]
        providers = [f"{lang}wiki" for lang in wiki_langs]
        speaker_by_wiki: dict[tuple[str, str], int] = {}
        for row in cur.execute(
            """
            SELECT speaker_id, provider, external_id
            FROM public.speaker_external_ids
            WHERE provider = ANY(%s)
            """,
            (providers,),
        ).fetchall():
            speaker_by_wiki[(str(row["provider"]), _normalize_wiki_title_key(str(row["external_id"])))] = int(
                row["speaker_id"]
            )

        media_by_qid = {
            str(row["wikidata_qid"]): int(row["id"])
            for row in cur.execute(
                "SELECT id, wikidata_qid FROM public.media_sources WHERE wikidata_qid IS NOT NULL"
            ).fetchall()
        }

        actor_buckets: dict[str, set[int]] = defaultdict(set)
        for row in cur.execute("SELECT id, display_name FROM public.original_actors").fetchall():
            key = str(row["display_name"]).strip().lower()
            if key:
                actor_buckets[key].add(int(row["id"]))
        original_actor_by_name: dict[str, int] = {
            k: next(iter(ids)) for k, ids in actor_buckets.items() if len(ids) == 1
        }
        ambiguous_actor_names: set[str] = {
            k for k, ids in actor_buckets.items() if len(ids) > 1
        }

        for bundle in bundles:
            if bundle.skipped_reason is not None:
                result.works_skipped_compliance += 1
                continue
            if not bundle.credits or not bundle.wikidata_qid:
                continue
            media_source_id = media_by_qid.get(bundle.wikidata_qid)
            if media_source_id is None:
                continue

            result.works_processed += 1
            source_type = "itwiki" if bundle.wiki_lang == "it" else "wikipedia"
            rev_sep = "&" if "?" in bundle.page_url else "?"
            rev_url = f"{bundle.page_url}{rev_sep}oldid={bundle.revision_id}"
            provider = f"{bundle.wiki_lang}wiki"

            # Find or create dubbing_edition for (media_source_id, lang_code).
            ed_row = cur.execute(
                """
                SELECT id
                FROM public.dubbing_editions
                WHERE media_source_id = %s
                  AND lang_code = %s
                ORDER BY CASE WHEN edition_type = 'dub' THEN 0 ELSE 1 END, id
                LIMIT 1
                """,
                (media_source_id, bundle.wiki_lang),
            ).fetchone()
            if ed_row is not None:
                edition_id = int(ed_row["id"])
            else:
                inserted_ed = cur.execute(
                    """
                    INSERT INTO public.dubbing_editions (
                        media_source_id, lang_code, edition_type, primary_source, last_seen_at
                    )
                    VALUES (%s, %s, 'dub', %s, %s)
                    RETURNING id
                    """,
                    (media_source_id, bundle.wiki_lang, source_type, run_ts),
                ).fetchone()
                assert inserted_ed is not None
                edition_id = int(inserted_ed["id"])
                result.editions_inserted += 1
                result.provenance_inserted += _record_wiki_provenance(
                    cur,
                    entity_table="dubbing_editions",
                    entity_id=edition_id,
                    source_type=source_type,
                    source_lang=bundle.wiki_lang,
                    source_url=rev_url,
                    revision_id=bundle.revision_id,
                    run_id=run_id,
                )

            # Preload characters for this media_source_id.
            chars_by_name: dict[str, int] = {}
            for crow in cur.execute(
                "SELECT id, name FROM public.characters WHERE media_source_id = %s",
                (media_source_id,),
            ).fetchall():
                chars_by_name[str(crow["name"]).strip().lower()] = int(crow["id"])

            for cr in bundle.credits:
                speaker_id: int | None = None
                if cr.speaker_wiki_target:
                    speaker_id = speaker_by_wiki.get(
                        (provider, _normalize_wiki_title_key(cr.speaker_wiki_target))
                    )
                if speaker_id is None:
                    speaker_id = speaker_by_display.get(cr.speaker_label.strip().lower())
                if speaker_id is None:
                    speaker_id = speaker_by_alias.get(cr.speaker_label.strip().lower())

                if speaker_id is None:
                    result.credits_unmatched_speaker += 1
                    continue

                character_id: int | None = None
                if cr.character_name and cr.role_type == "voice":
                    ckey = cr.character_name.strip().lower()
                    character_id = chars_by_name.get(ckey)
                    if character_id is None:
                        c_row = cur.execute(
                            """
                            INSERT INTO public.characters (
                                name, media_source_id, primary_source, last_seen_at
                            )
                            VALUES (%s, %s, %s, %s)
                            RETURNING id
                            """,
                            (cr.character_name, media_source_id, source_type, run_ts),
                        ).fetchone()
                        assert c_row is not None
                        character_id = int(c_row["id"])
                        chars_by_name[ckey] = character_id
                        result.characters_inserted += 1
                        result.provenance_inserted += _record_wiki_provenance(
                            cur,
                            entity_table="characters",
                            entity_id=character_id,
                            source_type=source_type,
                            source_lang=bundle.wiki_lang,
                            source_url=rev_url,
                            revision_id=bundle.revision_id,
                            run_id=run_id,
                        )

                original_actor_id: int | None = None
                if cr.original_actor_name and cr.role_type == "voice":
                    akey = cr.original_actor_name.strip().lower()
                    if akey and akey not in ambiguous_actor_names:
                        original_actor_id = original_actor_by_name.get(akey)
                        if original_actor_id is None:
                            oa_row = cur.execute(
                                """
                                INSERT INTO public.original_actors (
                                    display_name, sort_name, primary_source, last_seen_at
                                )
                                VALUES (%s, %s, %s, %s)
                                RETURNING id
                                """,
                                (
                                    cr.original_actor_name,
                                    cr.original_actor_name,
                                    source_type,
                                    run_ts,
                                ),
                            ).fetchone()
                            assert oa_row is not None
                            original_actor_id = int(oa_row["id"])
                            original_actor_by_name[akey] = original_actor_id
                            result.original_actors_inserted += 1
                            result.provenance_inserted += _record_wiki_provenance(
                                cur,
                                entity_table="original_actors",
                                entity_id=original_actor_id,
                                source_type=source_type,
                                source_lang=bundle.wiki_lang,
                                source_url=rev_url,
                                revision_id=bundle.revision_id,
                                run_id=run_id,
                            )

                existing_credit = cur.execute(
                    """
                    SELECT id
                    FROM public.dubbing_credits
                    WHERE dubbing_edition_id = %s
                      AND speaker_id = %s
                      AND role_type = %s
                      AND COALESCE(character_id, -1) = COALESCE(%s, -1)
                      AND COALESCE(original_actor_id, -1) = COALESCE(%s, -1)
                      AND COALESCE(episode_id, -1) = -1
                      AND COALESCE(lower(btrim(episode_range)), '') = ''
                    """,
                    (edition_id, speaker_id, cr.role_type, character_id, original_actor_id),
                ).fetchone()

                if existing_credit is None:
                    ins_cr = cur.execute(
                        """
                        INSERT INTO public.dubbing_credits (
                            dubbing_edition_id,
                            speaker_id,
                            character_id,
                            original_actor_id,
                            role_type,
                            source,
                            last_seen_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        RETURNING id
                        """,
                        (
                            edition_id,
                            speaker_id,
                            character_id,
                            original_actor_id,
                            cr.role_type,
                            source_type,
                            run_ts,
                        ),
                    ).fetchone()
                    assert ins_cr is not None
                    credit_id = int(ins_cr["id"])
                    result.credits_inserted += 1
                    result.provenance_inserted += _record_wiki_provenance(
                        cur,
                        entity_table="dubbing_credits",
                        entity_id=credit_id,
                        source_type=source_type,
                        source_lang=bundle.wiki_lang,
                        source_url=rev_url,
                        revision_id=bundle.revision_id,
                        run_id=run_id,
                    )

    return result
