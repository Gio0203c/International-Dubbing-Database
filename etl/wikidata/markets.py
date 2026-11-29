"""Market registry and two-stage batched SPARQL builders for international Wikidata syncs.

Separating QID discovery (using Blazegraph's optimizer hint starting from the
narrow voice-acting occupation set) from chunked VALUES hydration avoids WDQS
HTTP 504 timeouts across large markets such as Japan and the United States
while reusing the existing Python transforms and idempotent PostgreSQL loaders.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from etl.wikidata.extract import fetch_sparql_bindings
from etl.wikidata.transform import ISO_LANG_RE, QID_RE, parse_qid

logger = logging.getLogger(__name__)

DEFAULT_CHUNK_SIZE = 250
DEFAULT_INTER_CHUNK_DELAY = 0.5

VOICE_OCCUPATION_QIDS: tuple[str, ...] = (
    "Q2405480",  # voice actor
    "Q11481802",  # dub actor
    "Q622807",  # seiyu
    "Q1298794",  # dubbing director
    "Q1208493",  # voice director
    "Q3026032",  # dialogue writer
    "Q187657",  # dubbing (occasionally used directly in P106)
)
DUBBING_FIELD_QID = "Q187657"

EXTERNAL_ID_PROPERTIES: tuple[tuple[str, str], ...] = (
    ("P5099", "mondo_doppiatori"),
    ("P4084", "myanimelist"),
    ("P11227", "anilist"),
    ("P9995", "mymovies"),
    ("P214", "viaf"),
    ("P1982", "ann"),
    ("P5007", "btva"),
    ("P5848", "animeclick"),
    ("P213", "isni"),
    ("P1266", "allocine"),
    ("P434", "musicbrainz"),
)

_LABEL_VAR_RE = re.compile(r"^[a-z]{2,3}$")


@dataclass(frozen=True)
class MarketConfig:
    """Configuration describing one country-scoped Wikidata voice-acting market."""

    code: str
    name: str
    country_qids: tuple[str, ...]
    label_langs: tuple[str, ...]
    alias_langs: tuple[str, ...]
    wiki_langs: tuple[str, ...]
    native_label_lang: str | None = None

    def __post_init__(self) -> None:
        if not re.match(r"^[A-Z]{2}$", self.code):
            raise ValueError(f"Invalid ISO 3166-1 alpha-2 market code: {self.code!r}")
        if not self.country_qids:
            raise ValueError(f"Market {self.code} must define at least one country QID.")
        for qid in self.country_qids:
            if not QID_RE.match(qid):
                raise ValueError(f"Invalid Wikidata country QID {qid!r} in market {self.code}")
        for lang in (*self.label_langs, *self.alias_langs):
            if not _LABEL_VAR_RE.match(lang):
                raise ValueError(f"Invalid label/alias language tag {lang!r} in market {self.code}")
        for lang in self.wiki_langs:
            if not ISO_LANG_RE.match(lang):
                raise ValueError(f"Invalid Wikipedia language code {lang!r} in market {self.code}")
        if self.native_label_lang is not None and not ISO_LANG_RE.match(self.native_label_lang):
            raise ValueError(
                f"Invalid native_label_lang {self.native_label_lang!r} in market {self.code}"
            )


MARKETS: dict[str, MarketConfig] = {
    "IT": MarketConfig(
        code="IT",
        name="Italy",
        country_qids=("Q38", "Q172579"),
        label_langs=("it", "mul", "en"),
        alias_langs=("it", "en", "mul"),
        wiki_langs=("it", "en"),
    ),
    "FR": MarketConfig(
        code="FR",
        name="France",
        country_qids=("Q142",),
        label_langs=("fr", "mul", "en"),
        alias_langs=("fr", "en", "mul"),
        wiki_langs=("fr", "en"),
    ),
    "ES": MarketConfig(
        code="ES",
        name="Spain",
        country_qids=("Q29",),
        label_langs=("es", "mul", "en"),
        alias_langs=("es", "en", "mul"),
        wiki_langs=("es", "en"),
    ),
    "DE": MarketConfig(
        code="DE",
        name="Germany",
        country_qids=("Q183", "Q43287", "Q41304", "Q16957"),
        label_langs=("de", "mul", "en"),
        alias_langs=("de", "en", "mul"),
        wiki_langs=("de", "en"),
    ),
    "GB": MarketConfig(
        code="GB",
        name="United Kingdom",
        country_qids=("Q145", "Q174193"),
        label_langs=("en", "mul"),
        alias_langs=("en", "mul"),
        wiki_langs=("en",),
    ),
    "US": MarketConfig(
        code="US",
        name="United States",
        country_qids=("Q30",),
        label_langs=("en", "mul"),
        alias_langs=("en", "mul"),
        wiki_langs=("en",),
    ),
    "JP": MarketConfig(
        code="JP",
        name="Japan",
        country_qids=("Q17",),
        label_langs=("en", "mul", "ja"),
        alias_langs=("ja", "en", "mul"),
        wiki_langs=("ja", "en"),
        native_label_lang="ja",
    ),
    "MX": MarketConfig(
        code="MX",
        name="Mexico",
        country_qids=("Q96",),
        label_langs=("es", "mul", "en"),
        alias_langs=("es", "en", "mul"),
        wiki_langs=("es", "en"),
    ),
    "BR": MarketConfig(
        code="BR",
        name="Brazil",
        country_qids=("Q155",),
        label_langs=("pt", "mul", "en"),
        alias_langs=("pt", "en", "mul"),
        wiki_langs=("pt", "en"),
    ),
    "KR": MarketConfig(
        code="KR",
        name="South Korea",
        country_qids=("Q884",),
        label_langs=("en", "mul", "ko"),
        alias_langs=("ko", "en", "mul"),
        wiki_langs=("ko", "en"),
        native_label_lang="ko",
    ),
}


def get_market(code: str) -> MarketConfig:
    """Resolve an ISO 3166-1 alpha-2 country code into a registered MarketConfig."""
    normalized = code.strip().upper()
    if normalized not in MARKETS:
        supported = ", ".join(sorted(MARKETS))
        raise ValueError(
            f"Unsupported market country code {code!r}. Supported codes: {supported}."
        )
    return MARKETS[normalized]


def source_name_for_market(base_source: str, country: str | None) -> str:
    """Return an isolated etl_runs.source name per market, preserving Italy's legacy name."""
    if country is None:
        return base_source
    market = get_market(country)
    if market.code == "IT":
        return base_source
    return f"{base_source}_{market.code.lower()}"


def _validate_qids(qids: Sequence[str]) -> list[str]:
    validated: list[str] = []
    for raw in qids:
        qid = raw.strip()
        if not QID_RE.match(qid):
            raise ValueError(f"Invalid Wikidata QID for SPARQL VALUES clause: {raw!r}")
        validated.append(qid)
    if not validated:
        raise ValueError("SPARQL VALUES clause requires at least one valid QID.")
    return validated


def chunk_qids(qids: Sequence[str], chunk_size: int = DEFAULT_CHUNK_SIZE) -> list[list[str]]:
    """Split a sequence of validated QIDs into deterministic chunks."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be a positive integer.")
    unique_sorted = sorted({q.strip() for q in qids if QID_RE.match(q.strip())})
    return [
        unique_sorted[idx : idx + chunk_size]
        for idx in range(0, len(unique_sorted), chunk_size)
    ]


def build_country_qids_query(market: MarketConfig) -> str:
    """Build a fast QID-only discovery SPARQL query for one market."""
    occ_values = " ".join(f"wd:{q}" for q in VOICE_OCCUPATION_QIDS)
    country_values = " ".join(f"wd:{q}" for q in market.country_qids)
    return f"""
PREFIX hint: <http://www.bigdata.com/queryHints#>
PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>

SELECT DISTINCT ?person WHERE {{
  hint:Query hint:optimizer "None" .
  {{
    VALUES ?occ {{ {occ_values} }}
    ?person wdt:P106 ?occ .
    VALUES ?country {{ {country_values} }}
    ?person wdt:P27 ?country .
    ?person wdt:P31 wd:Q5 .
  }}
  UNION
  {{
    ?person wdt:P101 wd:{DUBBING_FIELD_QID} .
    VALUES ?country {{ {country_values} }}
    ?person wdt:P27 ?country .
    ?person wdt:P31 wd:Q5 .
  }}
}}
ORDER BY ?person
""".strip()


def build_speakers_hydration_query(qids: Sequence[str], market: MarketConfig) -> str:
    """Build a batched core-speaker hydration SPARQL query for a chunk of QIDs."""
    validated = _validate_qids(qids)
    person_values = " ".join(f"wd:{q}" for q in validated)

    label_vars: list[str] = []
    label_optionals: list[str] = []
    for lang in market.label_langs:
        var_name = f"?label_{lang}"
        label_vars.append(f"SAMPLE({var_name})")
        label_optionals.append(
            f'  OPTIONAL {{ ?person rdfs:label {var_name} . FILTER(LANG({var_name}) = "{lang}") }}'
        )
    coalesce_expr = (
        f"COALESCE({', '.join(label_vars)})"
        if len(label_vars) > 1
        else label_vars[0]
    )
    family_langs = ", ".join(f'"{lang}"' for lang in market.label_langs)

    return f"""
PREFIX p: <http://www.wikidata.org/prop/>
PREFIX psv: <http://www.wikidata.org/prop/statement/value/>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>
PREFIX wikibase: <http://wikiba.se/ontology#>

SELECT
  ?person
  ({coalesce_expr} AS ?displayName)
  (GROUP_CONCAT(DISTINCT STR(?familyName); SEPARATOR="|") AS ?familyNames)
  (GROUP_CONCAT(DISTINCT STR(?legalName); SEPARATOR="|") AS ?legalNames)
  (GROUP_CONCAT(DISTINCT STR(?birthDate); SEPARATOR="|") AS ?birthDates)
  (GROUP_CONCAT(DISTINCT STR(?deathDate); SEPARATOR="|") AS ?deathDates)
  (GROUP_CONCAT(DISTINCT STR(?gender); SEPARATOR="|") AS ?genderUris)
  (GROUP_CONCAT(DISTINCT STR(?nativeLangCode); SEPARATOR="|") AS ?nativeLangCodes)
  (GROUP_CONCAT(DISTINCT STR(?countryCode); SEPARATOR="|") AS ?countryCodes)
  (GROUP_CONCAT(DISTINCT STR(?imdbId); SEPARATOR="|") AS ?imdbIds)
  (GROUP_CONCAT(DISTINCT STR(?tmdbId); SEPARATOR="|") AS ?tmdbIds)
WHERE {{
  VALUES ?person {{ {person_values} }}

{chr(10).join(label_optionals)}

  OPTIONAL {{
    ?person wdt:P734 ?familyNameItem .
    ?familyNameItem rdfs:label ?familyName .
    FILTER(LANG(?familyName) IN ({family_langs}))
  }}

  OPTIONAL {{ ?person wdt:P1477 ?legalName . }}

  OPTIONAL {{
    ?person p:P569 ?birthStmt .
    ?birthStmt a wikibase:BestRank ;
               psv:P569 ?birthVal .
    ?birthVal wikibase:timeValue ?birthTime ;
              wikibase:timePrecision ?birthPrecision .
    BIND(CONCAT(STR(?birthTime), "@", STR(?birthPrecision)) AS ?birthDate)
  }}

  OPTIONAL {{
    ?person p:P570 ?deathStmt .
    ?deathStmt a wikibase:BestRank ;
               psv:P570 ?deathVal .
    ?deathVal wikibase:timeValue ?deathTime ;
              wikibase:timePrecision ?deathPrecision .
    BIND(CONCAT(STR(?deathTime), "@", STR(?deathPrecision)) AS ?deathDate)
  }}

  OPTIONAL {{ ?person wdt:P21 ?gender . }}

  OPTIONAL {{
    ?person wdt:P103 ?nativeLangItem .
    ?nativeLangItem wdt:P218 ?nativeLangCode .
  }}

  OPTIONAL {{
    ?person wdt:P27 ?countryItem .
    ?countryItem wdt:P297 ?countryCode .
  }}

  OPTIONAL {{ ?person wdt:P345 ?imdbId . }}
  OPTIONAL {{ ?person wdt:P4985 ?tmdbId . }}
}}
GROUP BY ?person
ORDER BY ?person
""".strip()


def build_relationships_hydration_query(qids: Sequence[str]) -> str:
    """Build a batched kinship-relationships SPARQL query for a chunk of QIDs."""
    validated = _validate_qids(qids)
    person_values = " ".join(f"wd:{q}" for q in validated)
    return f"""
PREFIX p: <http://www.wikidata.org/prop/>
PREFIX pq: <http://www.wikidata.org/prop/qualifier/>
PREFIX ps: <http://www.wikidata.org/prop/statement/>
PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wikibase: <http://wikiba.se/ontology#>

SELECT DISTINCT
  ?person
  ?prop
  ?related
  ?startDate
  ?endDate
  ?endCause
WHERE {{
  VALUES ?person {{ {person_values} }}
  {{
    ?person p:P22 ?stmt .
    ?stmt ps:P22 ?related .
    BIND("P22" AS ?prop)
  }}
  UNION
  {{
    ?person p:P25 ?stmt .
    ?stmt ps:P25 ?related .
    BIND("P25" AS ?prop)
  }}
  UNION
  {{
    ?person p:P40 ?stmt .
    ?stmt ps:P40 ?related .
    BIND("P40" AS ?prop)
  }}
  UNION
  {{
    ?person p:P3373 ?stmt .
    ?stmt ps:P3373 ?related .
    BIND("P3373" AS ?prop)
  }}
  UNION
  {{
    ?person p:P26 ?stmt .
    ?stmt ps:P26 ?related .
    BIND("P26" AS ?prop)
  }}
  UNION
  {{
    ?person p:P451 ?stmt .
    ?stmt ps:P451 ?related .
    BIND("P451" AS ?prop)
  }}
  UNION
  {{
    ?person p:P1038 ?stmt .
    ?stmt ps:P1038 ?related .
    BIND("P1038" AS ?prop)
  }}

  FILTER NOT EXISTS {{ ?stmt wikibase:rank wikibase:DeprecatedRank }}
  FILTER(!isBlank(?related))

  OPTIONAL {{ ?stmt pq:P580 ?startDate . }}
  OPTIONAL {{ ?stmt pq:P582 ?endDate . }}
  OPTIONAL {{ ?stmt pq:P1534 ?endCause . }}
}}
ORDER BY ?person ?prop ?related
""".strip()


def build_aliases_hydration_query(qids: Sequence[str], market: MarketConfig) -> str:
    """Build a batched aliases SPARQL query, including native script labels when distinct."""
    validated = _validate_qids(qids)
    person_values = " ".join(f"wd:{q}" for q in validated)
    alias_langs = ", ".join(f'"{lang}"' for lang in market.alias_langs)

    native_union = ""
    if market.native_label_lang is not None:
        native_union = f"""
  UNION
  {{
    ?person rdfs:label ?aliasName .
    FILTER(LANG(?aliasName) = "{market.native_label_lang}")
    BIND("other" AS ?aliasType)
  }}"""

    return f"""
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>

SELECT DISTINCT
  ?person
  ?aliasType
  ?aliasName
WHERE {{
  VALUES ?person {{ {person_values} }}
  {{
    ?person wdt:P742 ?aliasName .
    BIND("stage_name" AS ?aliasType)
  }}
  UNION
  {{
    ?person skos:altLabel ?aliasName .
    FILTER(LANG(?aliasName) IN ({alias_langs}))
    BIND("other" AS ?aliasType)
  }}{native_union}
  FILTER(!isBlank(?aliasName))
}}
ORDER BY ?person ?aliasType ?aliasName
""".strip()


def build_languages_hydration_query(qids: Sequence[str]) -> str:
    """Build a batched languages (P103/P1412) SPARQL query for a chunk of QIDs."""
    validated = _validate_qids(qids)
    person_values = " ".join(f"wd:{q}" for q in validated)
    return f"""
PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>

SELECT DISTINCT
  ?person
  ?role
  ?langCode
WHERE {{
  VALUES ?person {{ {person_values} }}
  {{
    ?person wdt:P103 ?langItem .
    ?langItem wdt:P218 ?langCode .
    BIND("native" AS ?role)
  }}
  UNION
  {{
    ?person wdt:P1412 ?langItem .
    ?langItem wdt:P218 ?langCode .
    BIND("spoken" AS ?role)
  }}
}}
ORDER BY ?person ?role ?langCode
""".strip()


def build_external_ids_hydration_query(qids: Sequence[str], market: MarketConfig) -> str:
    """Build a batched external-IDs and Wikipedia sitelinks SPARQL query."""
    validated = _validate_qids(qids)
    person_values = " ".join(f"wd:{q}" for q in validated)

    branches: list[str] = [
        f'  {{ ?person wdt:{prop} ?externalId . BIND("{provider}" AS ?provider) }}'
        for prop, provider in EXTERNAL_ID_PROPERTIES
    ]
    for lang in market.wiki_langs:
        branches.append(
            f"""  {{
    ?article schema:about ?person ;
             schema:isPartOf <https://{lang}.wikipedia.org/> .
    BIND(STR(?article) AS ?externalId)
    BIND("{lang}wiki" AS ?provider)
  }}"""
        )
    union_body = "\n  UNION\n".join(branches)

    return f"""
PREFIX schema: <http://schema.org/>
PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>

SELECT DISTINCT
  ?person
  ?provider
  ?externalId
WHERE {{
  VALUES ?person {{ {person_values} }}
{union_body}
  FILTER(!isBlank(?externalId))
}}
ORDER BY ?person ?provider ?externalId
""".strip()


def fetch_country_speaker_qids(
    market: MarketConfig,
    *,
    fetch_fn: Callable[[str], list[dict[str, Any]]] = fetch_sparql_bindings,
) -> list[str]:
    """Run Stage-1 QID discovery for a market and return sorted unique QIDs."""
    query = build_country_qids_query(market)
    logger.info("Discovering Wikidata speaker QIDs for market %s (%s).", market.code, market.name)
    raw_rows = fetch_fn(query)
    qids = sorted(
        {
            qid
            for row in raw_rows
            if (qid := parse_qid(str(row.get("person", {}).get("value", "")))) is not None
        }
    )
    logger.info("Discovered %d unique speaker QIDs for market %s.", len(qids), market.code)
    return qids


def fetch_hydrated_bindings(
    qids: Sequence[str],
    query_builder: Callable[[Sequence[str]], str],
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    inter_chunk_delay: float = DEFAULT_INTER_CHUNK_DELAY,
    fetch_fn: Callable[[str], list[dict[str, Any]]] = fetch_sparql_bindings,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[dict[str, Any]]:
    """Hydrate QIDs in polite fixed-size VALUES chunks and combine bindings."""
    chunks = chunk_qids(qids, chunk_size=chunk_size)
    if not chunks:
        return []

    combined: list[dict[str, Any]] = []
    total_chunks = len(chunks)
    for idx, chunk in enumerate(chunks, start=1):
        query = query_builder(chunk)
        batch = fetch_fn(query)
        combined.extend(batch)
        logger.debug(
            "Hydrated chunk %d/%d (%d QIDs -> %d bindings).",
            idx,
            total_chunks,
            len(chunk),
            len(batch),
        )
        if idx < total_chunks and inter_chunk_delay > 0:
            sleep_fn(inter_chunk_delay)

    return combined
