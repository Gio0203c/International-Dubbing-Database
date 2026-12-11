# Architecture and Schema Decisions

This document explains how International Dubbing Database (IDDb) is structured and records the key design decisions behind the initial `staging` and `public.speakers` schema.

## Repository and Data Separation

IDDb follows the MusicBrainz model of separating the database engine from live data. This Git repository contains only versioned SQL migrations, schema documentation, standalone SPARQL queries, Python ETL code, and unit tests with small sample fixtures. Live data stays inside PostgreSQL. Future public APIs or downloadable snapshots are distributed outside Git history.

Every change to the PostgreSQL schema must be defined in a numbered migration file under `sql/migrations/`. Tables and constraints are never created manually without a matching migration script, so anyone can clone the repository and rebuild an identical empty database from scratch.

## Licensing and Data Governance

IDDb separates software licensing from database licensing: repository code, SQL migrations, SPARQL queries, and tests are distributed under **Apache 2.0**, while the unified public database and future dataset exports are licensed under **CC BY-SA 4.0**. Only open-license or primary-verified sources compatible with **CC BY-SA 4.0** (such as Wikidata `CC0`, official Wikipedia APIs/dumps `CC BY-SA 4.0`, Wikimedia Commons per-file open assets, TVmaze textual metadata `CC BY-SA`, MusicBrainz Core Data `CC0`, and primary-verified end credits) may enter `public.*`. External IDs for proprietary services (`IMDb`, `TMDB`, `AniList`, `MyAnimeList`, `AniDB`, `BTVA`) are harvested solely from `CC0` Wikidata under a strict **Bridge-IDs-Only** rule for deduplication and outbound links.

## Two-Schema Database Model

IDDb uses two schemas inside the same PostgreSQL database: `staging` and `public`.

The `staging` schema acts as a landing zone for raw upstream payloads. `staging.wikidata_raw` stores unmodified WDQS JSONB payloads alongside `fetched_at` and a content hash, while `staging.wikipedia_raw` archives multi-language Wikipedia page revisions (`wiki_lang`, `page_id`, `revision_id`, `wikitext`, `content_hash`, and anti-data-laundering compliance flags) with no rigid domain constraints. Keeping raw data in staging preserves reproducible parsing, avoids extra upstream calls, and shields `public` from noisy or flagged entries.

The `public` schema holds normalized, strictly typed domain tables and the `etl_runs` audit table (`speakers` and its satellite tables in ADR-001 through ADR-006, works, studios, dubbing editions, characters, and credits in ADR-007 through ADR-008, and provenance/audit governance in ADR-009). When a new upstream property proves stable and useful across sources, it is promoted into `public` through a deliberate, versioned SQL migration.

## ADR-001: Surrogate Primary Key and Prefixed Public ID

### Context

A speaker table needs a primary key that is unique, non-null, and immutable because future tables such as casts and external-ID links will reference it with foreign keys. Natural keys fail this requirement: `display_name` is neither unique nor permanent, and external IDs such as `wikidata_qid` tie the database to a single provider. A voice actor sourced from official closing credits, studio press releases, or Wikipedia may not yet have a Wikidata item, and Wikidata items are periodically merged or redirected.

### Decision

`public.speakers` uses a dual-key pattern combining an internal integer primary key (like MusicBrainz) with a readable entity-prefixed public identifier (like IMDb):

- `id` is `BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY`. All internal foreign keys and joins reference `id`.
- `public_id` is a stored generated column (`TEXT UNIQUE NOT NULL`) derived from `id` with the prefix `sp` and zero-padded to at least 7 digits (`sp0000001` through `sp9999999`). Above `9999999`, it expands naturally to 8 or more digits (`sp10000000`, ...) using a conditional expression rather than bare `lpad`, which would otherwise truncate values.
- External identifiers (`wikidata_qid`, `imdb_nconst`, `tmdb_person_id`) are stored as `UNIQUE NULLABLE` bridge columns.

Future entity tables will follow the same convention with distinct two-letter prefixes (for example `md` for media works, `ed` for dubbing editions, `ch` for characters, and `st` for studios).

### Consequences

Internal joins stay compact and fast on 64-bit integers. Upstream redirects on Wikidata require updating a single nullable column on one row without cascading changes to foreign keys. Speakers without a Wikidata item can still be inserted cleanly from other legal sources. External consumers, URLs, and exports get a stable, unambiguous identifier whose prefix immediately signals the entity type.

## ADR-002: Global-First `public.speakers` Columns and Nullability

### Context

Empirical profiling of the Wikidata Italian voice actor slice (`wdt:P106/wdt:P279* wd:Q2405480`, 996 entities) showed that almost every biographical attribute can be absent or multi-valued upstream: birth date (`P569`) is present on 96.6% of entries, IMDb ID (`P345`) on 80.1%, TMDB person ID (`P4985`) on 45.4%, death date (`P570`) on 31.9%, birth name (`P1477`) on 5.9%, and native language (`P103`) on 3.7%. Spoken languages (`P1412`, 97.2%) and citizenship (`P27`) frequently contain multiple values per person, and over 30 distinct external ID properties appear across a small sample of speakers.

Splitting personal names into Western first-name and last-name columns also breaks international coverage for mononyms, stage names, compound surnames, and Eastern name orders.

### Decision

Only `display_name`, `sort_name`, primary/public keys, and technical audit fields are `NOT NULL`. All other biographical attributes and bridge IDs are `NULLABLE`.

Name representation follows MusicBrainz: `display_name` holds the public credited name (for example `Domitilla D'Amico`) and `sort_name` holds the alphabetical sorting form (for example `D'Amico, Domitilla`, falling back to `display_name` when no inverted form is known or applicable). This allows fast indexed sorting by surname without forcing a Western first/last split.

Birth and death dates are stored as separate `SMALLINT` components (`birth_year`, `birth_month`, `birth_day` and `death_year`, `death_month`, `death_day`) rather than SQL `DATE` values to handle partial precision cleanly without inventing placeholder dates (see ADR-004). Multi-valued attributes such as spoken languages (`P1412`) and the long tail of external IDs (AniList, Anime News Network, MusicBrainz, and others) remain preserved in `staging.wikidata_raw` and will be modeled in dedicated normalized bridge tables (`speaker_languages`, `speaker_external_ids`) in future migrations rather than widening `public.speakers`.

### Column Specification

| Column | Type and Constraints | Purpose |
| :--- | :--- | :--- |
| `id` | `BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY` | Internal immutable surrogate key |
| `public_id` | `TEXT GENERATED ALWAYS AS (...) STORED UNIQUE NOT NULL` | Public identifier (`sp0000001`, 7+ digits, regex `^sp[0-9]{7,}$`) |
| `display_name` | `TEXT NOT NULL CHECK (btrim(display_name) <> '')` | Credited public name |
| `sort_name` | `TEXT NOT NULL CHECK (btrim(sort_name) <> '')` | Alphabetical sort key (MusicBrainz style) |
| `legal_name` | `TEXT NULL CHECK (legal_name IS NULL OR btrim(legal_name) <> '')` | Legal or birth name when different from `display_name` |
| `birth_year` | `SMALLINT NULL CHECK (birth_year BETWEEN 1850 AND 2100)` | Year of birth |
| `birth_month` | `SMALLINT NULL CHECK (birth_month BETWEEN 1 AND 12)` | Month of birth (only when upstream precision includes month) |
| `birth_day` | `SMALLINT NULL CHECK (birth_day BETWEEN 1 AND 31)` | Day of birth (requires `birth_month`; calendar-validated) |
| `death_year` | `SMALLINT NULL CHECK (death_year BETWEEN 1850 AND 2100)` + `>= birth_year` (full chronological check across year/month/day in ADR-004) | Year of death |
| `death_month` | `SMALLINT NULL CHECK (death_month BETWEEN 1 AND 12)` | Month of death (only when upstream precision includes month) |
| `death_day` | `SMALLINT NULL CHECK (death_day BETWEEN 1 AND 31)` | Day of death (requires `death_month`; calendar-validated) |
| `gender` | `TEXT NULL CHECK (gender IN ('female', 'male', 'non_binary', 'other'))` | Controlled vocabulary using `TEXT` + `CHECK` for easy evolution |
| `native_lang` | `TEXT NULL CHECK (native_lang ~ '^[a-z]{2}$')` | ISO 639-1 native language code (`P103`) |
| `country_code` | `TEXT NULL CHECK (country_code ~ '^[A-Z]{2}$')` | Primary ISO 3166-1 alpha-2 country code |
| `wikidata_qid` | `TEXT UNIQUE NULL CHECK (wikidata_qid ~ '^Q[1-9][0-9]*$')` | Wikidata bridge identifier |
| `imdb_nconst` | `TEXT UNIQUE NULL CHECK (imdb_nconst ~ '^nm[0-9]+$')` | IMDb person bridge identifier (ID only, never IMDb dumps) |
| `tmdb_person_id` | `INTEGER UNIQUE NULL CHECK (tmdb_person_id > 0)` | TMDB person bridge identifier (ID only, never TMDB API payloads) |
| `primary_source` | `TEXT NOT NULL DEFAULT 'wikidata' CHECK (btrim(primary_source) <> '')` | Source that originated or owns the record |
| `is_verified` | `BOOLEAN NOT NULL DEFAULT FALSE` | Protects manually verified rows from automated overwrites |
| `last_seen_at` | `TIMESTAMPTZ NULL` | Last timestamp when an automated ETL run confirmed the record |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | Row creation timestamp |
| `updated_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | Last timestamp when a column value actually changed |

The entity-relationship diagram for the initial tables is in [speakers_er.puml](diagrams/speakers_er.puml).

## ADR-003: Idempotent Sync, Source Precedence, and Safety Guards

### Context

IDDb will sync periodically from Wikidata and later ingest additional open-license or primary sources compatible with CC BY-SA 4.0 (such as Wikipedia via the MediaWiki API or official dumps, TVmaze textual metadata, MusicBrainz Core Data CC0, and primary-verified closing credits), while restricting proprietary catalogs (TMDB, IMDb, AniList, MyAnimeList, AniDB, BTVA) strictly to CC0 Wikidata bridge identifiers. Automated pipelines must avoid duplicate records, unnecessary writes, accidental deletion of valid entries during upstream outages, and overwriting manual corrections.

### Decision

Loading into `public.speakers` runs inside a transaction using idempotent UPSERT logic guarded by `IS DISTINCT FROM` comparisons so `updated_at` changes only when at least one attribute changes. Running the pipeline twice on unchanged data produces zero row modifications on the second run.

To protect curated data, rows with `is_verified = TRUE` only receive missing values through `COALESCE` during automated syncs; existing verified fields are never overwritten. When future sources are integrated, the loader resolves existing speakers by cascading across bridge identifiers (`wikidata_qid`, then `imdb_nconst`, then `tmdb_person_id`) before inserting a new row, avoiding `UNIQUE` constraint collisions across sources.

Automated syncs never delete rows from `public.speakers` if an entry disappears upstream. Instead, confirmed rows update `last_seen_at`, making upstream drift or Wikidata redirects easy to detect and review safely. Before writing to `public`, the sync runner applies a volume circuit breaker: if the extracted count drops abnormally compared to the previous successful run (for example below 70%), the write is aborted and logged. Every execution records its status and row counts in `public.etl_runs`.

## ADR-004: MusicBrainz-Style Partial Birth and Death Dates

### Context

Biographical dates for voice actors frequently have incomplete precision across public sources. A performer may have a year only, a year and month, a full date, or a month and day without a birth year (very common among Japanese seiyū and performers who keep their age private). Standard SQL `DATE` columns cannot represent partial dates without inventing placeholder values such as `YYYY-01-01` or a dummy year. In addition, Wikidata direct claims (`wdt:P569`, `wdt:P570`) serialize year-only and month-only dates as `YYYY-01-01T00:00:00Z`, which creates false January 1st birthdays if parsed naively.

### Decision

`public.speakers` stores `birth_year`, `birth_month`, and `birth_day` (and symmetrically `death_year`, `death_month`, and `death_day`) as separate `SMALLINT NULL` columns, following MusicBrainz. Database `CHECK` constraints enforce valid ranges, prevent a day without a month, validate calendar month lengths including Gregorian leap years, and enforce chronological order between birth and death even within the same year. A partial index `idx_speakers_birthday` on `(birth_month, birth_day)` supports fast day-and-month lookups.

The Wikidata ETL will query `wikibase:timePrecision` (`11` for day, `10` for month, `9` for year) alongside the timestamp before populating month or day columns.

### Consequences

All four partial-date shapes (year only, year and month, month and day without year, and full date) are stored cleanly with zero placeholder values. Birthday lookups remain fast even when birth years are unknown, and false January 1st dates are prevented at extraction time.

## ADR-005: Self-Referencing Family Relationships Table

### Context

Dubbing frequently runs across multi-generational families, and Wikidata already documents kinship properties between voice actors (`P22` father, `P25` mother, `P40` child, `P3373` sibling, `P26` spouse, `P451` unmarried partner, and `P1038` relative). Adding fixed relationship columns directly to `public.speakers` (such as `father_id` or `spouse_id`) breaks down as soon as a person has multiple siblings, multiple marriages, or broader family links.

### Decision

Family links live in a dedicated self-referencing link table `public.speaker_relationships` (mirroring MusicBrainz's `l_artist_artist` and `link` pattern), where both `speaker_id` and `related_speaker_id` reference `public.speakers(id)` with `ON DELETE CASCADE`.

The `relationship_type` vocabulary distinguishes directed parenthood (`parent_of`, where `speaker_id` is the parent of `related_speaker_id`) from symmetric relations (`sibling`, `spouse`, `partner`, `relative`). A `CHECK` constraint forbids self-links (`speaker_id <> related_speaker_id`), for symmetric relations requires canonical ordering (`speaker_id < related_speaker_id`), and `UNIQUE (speaker_id, related_speaker_id, relationship_type)` prevents reverse or duplicate edges.

Following MusicBrainz, each edge also carries optional lifecycle columns (`is_ended BOOLEAN NULL`, `start_year SMALLINT NULL`, and `end_year SMALLINT NULL`). This allows representing ended relationships such as former spouses or partners (`is_ended = TRUE`) even when divorce or end dates are unknown (`end_year = NULL`), while still storing `P580`/`P582` years when available and enforcing `end_year IS NULL OR is_ended IS TRUE`.

Like `public.speakers`, rows track `source`, `is_verified`, `last_seen_at`, `created_at`, and `updated_at` so automated syncs protect manually curated entries and avoid silent deletions.

### Consequences

`public.speakers` stays clean and normalized while supporting arbitrarily complex family graphs. Because relationships only reference existing rows in `public.speakers` via immutable surrogate IDs, links survive upstream Wikidata redirects, only connect public voice actors already in the database, and are directly queryable with PostgreSQL `WITH RECURSIVE` family tree queries.

## ADR-006: Normalized Speaker Satellite Tables (`speaker_aliases`, `speaker_languages`, `speaker_external_ids`)

### Context

Voice actor profiles accumulate three inherently multi-valued or long-tail attributes that do not fit inside single scalar columns on `public.speakers`:

1. Alternative names, closing-credit variants, former legal or maiden names, and cross-script transliterations (for example Japanese kanji and romaji variants).
2. Multiple native, working, or spoken languages beyond the single scalar `native_lang` hint.
3. Dozens of regional or domain-specific external identifiers (such as AniList, MyAnimeList, Anime News Network, Behind The Voice Actors, MusicBrainz, and Wikipedia sitelinks).

Storing arrays or delimited strings in `public.speakers` breaks First Normal Form and complicates indexed lookups, while adding dedicated columns for every external catalog requires schema migrations whenever a new source is integrated.

### Decision

Multi-valued speaker metadata is stored in three normalized `1:N` satellite tables in `sql/migrations/007_create_speaker_satellites.sql`, each referencing `public.speakers(id)` with `ON DELETE CASCADE` and carrying the standard curation and audit metadata (`source`, `is_verified`, `last_seen_at`, `created_at`, `updated_at`):

- `public.speaker_aliases` records `alias_name`, optional `sort_name`, controlled `alias_type` (`stage_name`, `legal_name`, `maiden_name`, `credit_variant`, `transliteration`, `other`), optional BCP-47 `locale` (`^[a-z]{2}(-[A-Z][a-z]{3})?(-[A-Z]{2})?$`), and `is_primary`. Functional unique indexes enforce case-insensitive, whitespace-trimmed, NULL-safe uniqueness `(speaker_id, lower(btrim(alias_name)), COALESCE(locale, ''))` and at most one primary alias per `(speaker_id, COALESCE(locale, ''))`.
- `public.speaker_languages` records two-letter ISO 639-1 `lang_code` values paired with `role` (`native`, `working`, `spoken`), enforcing `UNIQUE (speaker_id, lang_code, role)`.
- `public.speaker_external_ids` stores `(provider, external_id)` pairs with a lowercase slug check on `provider` (`^[a-z][a-z0-9_]{1,49}$`), `UNIQUE (provider, external_id)` so one external catalog ID cannot map to two different speakers, and `CHECK (provider NOT IN ('wikidata', 'imdb', 'tmdb'))` to preserve a Single Source of Truth with the core bridge columns on `public.speakers`.

### Consequences

`public.speakers` remains compact and schema-stable as new providers and international scripts are added. Alias search stays fast via `lower(alias_name)`, primary bridge matching (`wikidata_qid`, `imdb_nconst`, `tmdb_person_id`) has no conflicting duplicate representation, and future ETL connectors can populate all three satellite tables idempotently without database schema changes.

## ADR-007: Core Dubbing and Media Domain Model

### Context

Modeling dubbing casts globally requires separating an original work from its localized audio versions, tracking both animation and live-action dubs, supporting multiple historical re-dubs or regional language variants (such as European vs. Latin American Spanish), capturing non-acting localization crew roles (dubbing directors, dialogue adapters, assistant directors, sound engineers, musical directors, and theme-song performers), and handling episodic voice recasts.

Upstream media catalogs also use incompatible identifier namespaces: for example, TMDB assigns independent integer IDs to movies and TV series, so a movie and a series can share the same numeric `tmdb_id`.

### Decision

`sql/migrations/008_create_core_dubbing_model.sql` introduces five normalized domain tables in `public`, linked cleanly to `public.speakers`:

- `public.media_sources` (`md` prefixed `public_id`) stores original works across `media_type` values (`movie`, `tv_series`, `miniseries`, `ova`, `short`, `documentary`, `video_game`, `audiobook`, `web_series`, `special`, `other`), orthogonal to `is_animated BOOLEAN NULL`, with an optional self-referencing `parent_media_id` for sequels, specials, or spin-offs. Upstream bridges include `wikidata_qid`, `imdb_tconst` (`^tt[0-9]+$`), `anilist_media_id`, and the composite pair `(tmdb_media_type, tmdb_id)` enforced as a paired `CHECK` and `UNIQUE (tmdb_media_type, tmdb_id)`.
- `public.studios` (`st` prefixed `public_id`) models dubbing studios and localization houses with optional country, city, founding/closure years, `wikidata_qid`, and `website_url`.
- `public.dubbing_editions` (`ed` prefixed `public_id`) models each audio version of a work by `lang_code` (ISO 639-1), optional `region_code` (ISO 3166-1 alpha-2), `edition_type` (`dub`, `redub`, `original`, `voice_over`), optional `edition_label`, `release_year`, `localized_title`, and optional `studio_id`. A NULL-safe functional unique index (`uq_dubbing_editions_natural`) on `(media_source_id, lang_code, COALESCE(region_code, ''), edition_type, COALESCE(release_year, 0), COALESCE(lower(btrim(edition_label)), ''))` allows multiple re-dubs and regional variants while preventing exact duplicates.
- `public.characters` (`ch` prefixed `public_id`) models voiced characters with an optional `media_source_id` (`ON DELETE SET NULL`) so recurring franchise characters can exist independently of a single film, alongside optional `gender`, `wikidata_qid`, and `anilist_character_id`.
- `public.dubbing_credits` links a `dubbing_edition_id` (`ON DELETE CASCADE`), `speaker_id` (`ON DELETE CASCADE`), and optional `character_id` (`ON DELETE SET NULL`), covering voice and crew `role_type` values (`voice`, `singing`, `theme_song`, `narrator`, `dubbing_director`, `dialogue_adapter`, `assistant_director`, `sound_engineer`, `musical_director`, `additional_voices`, `other`), optional `credited_as` for on-screen pseudonyms, optional `episode_range` for mid-series voice changes, optional live-action performer references (`original_actor_name`, `original_actor_qid`), plus optional `is_main_cast` and `notes`. The functional unique index `uq_dubbing_credits_natural` enforces uniqueness on `(dubbing_edition_id, speaker_id, role_type, COALESCE(character_id, -1), COALESCE(lower(btrim(original_actor_name)), ''), COALESCE(lower(btrim(episode_range)), ''))`.

The entity-relationship diagram for these tables is in [dubbing_er.puml](diagrams/dubbing_er.puml).

### Consequences

Re-dubs, regional localizations, original voice casts, non-acting crew credits, episodic voice changes, and live-action character-actor-speaker triples (`character | original_actor | dubbing_speaker`) are all queryable in normalized SQL without duplicating works or characters. Indexes on `dubbing_credits (speaker_id, role_type)` and `(role_type, speaker_id)` support fast filtering by localization role (such as listing all dubbing directors or dialogue adapters).

## ADR-008: Studio Lifecycle, Former Names, and Corporate Lineage

### Context

Dubbing studios frequently rename over time (for instance, a single company rebranding from `Gruppo Trenta` to `Pumais` and later `Pumaisdue`) or cease independent operation through corporate mergers and acquisitions (for instance, `CDC` and `Sefit` merging into `CDC Sefit Group`, or multi-step acquisitions such as `SDI Media` -> `Iyuno-SDI` -> `Iyuno`). Older dubbing editions still credit the historical studio name used at release time, and users searching a legacy name need to understand both its current operational status and its modern successor.

### Decision

`sql/migrations/009_add_studio_history_and_aliases.sql` models studio rebrands, lifecycle state, and corporate lineage cleanly across two mechanisms:

- **Same studio, historical rebrands:** `public.studio_aliases` stores `alias_name`, controlled `alias_type` (`former_name`, `legal_name`, `abbreviation`, `other`), and optional `start_year`/`end_year` bounds, with a NULL-safe functional unique index `uq_studio_aliases_studio_name_start` on `(studio_id, lower(btrim(alias_name)), COALESCE(start_year, 0))`. `public.dubbing_editions` adds an optional `studio_credited_as` column so an edition can retain the historical screen credit alongside `studio_id`.
- **Distinct entities merging or closing:** `public.studios` adds `status TEXT NULL` (`CHECK (status IS NULL OR status IN ('active', 'closed', 'merged'))`) paired with `chk_studios_closed_year_implies_inactive` (`closed_year IS NULL OR (status IS NOT NULL AND status IN ('closed', 'merged'))`), allowing inactive studios to be flagged even when `closed_year` is unknown. `public.studio_relationships` models directed corporate transitions (`merged_into`, `succeeded_by`, `acquired_by`, `subsidiary_of`) with optional `event_year`, non-self check, and `UNIQUE (studio_id, related_studio_id, relationship_type)`.

### Consequences

Historical edition credits stay intact under either historical aliases or predecessor entities without losing attribution. Searching any former or merged studio immediately resolves its status (`active`, `closed`, `merged`), legacy time span, and current corporate successor via single-hop joins or recursive lineage traversal (`WITH RECURSIVE`), reflected in [dubbing_er.puml](diagrams/dubbing_er.puml).

## ADR-009: Provenance, Open Licensing Metadata, and Append-Only Audit Trail

### Context

As IDDb expands beyond `CC0` Wikidata into `CC BY-SA 4.0` sources (such as Wikipedia via official Wikimedia APIs/dumps and TVmaze textual metadata), `CC0` MusicBrainz Core Data, and clean-room verified primary sources (official end credits and studio announcements), maintaining a single unified `CC BY-SA 4.0` database requires verifiable per-record provenance, SPDX license allowlisting without `NC`/`ND` restrictions, automated `ATTRIBUTION.md` generation, pseudonymous contributor tracking free of PII, and an immutable change history.

### Decision

`sql/migrations/010_create_provenance_and_audit_trail.sql` adds three dedicated governance tables in `public` without widening the 12 core domain tables or adding portrait image storage at this stage:

- `public.contributors` (`ct` prefixed `public_id`, unique case-insensitive `display_handle`) identifies human contributors pseudonymously inside public dumps and records explicit `CC BY-SA 4.0` contribution consent (`accepted_cc_by_sa_4_0`).
- `public.provenance_records` tracks polymorphic provenance (`entity_table`, `entity_id`, optional column-level `field_name`) alongside `source_type` (`wikidata`, `itwiki`, `wikipedia`, `wikimedia_commons`, `tvmaze`, `musicbrainz_core`, `end_credits`, `official_studio_post`, `studio_press_release`, `community_primary_verified`), optional ISO 639-1 `source_lang`, strict SPDX `source_license` allowlist (`CC0-1.0`, `PDM-1.0`, `CC-BY-*`, `CC-BY-SA-*`, rejecting `NC`/`ND`), `source_url`, `source_revision_id`, `attribution_text`, and primary-source verification fields (`distribution_edition` rejecting camcording labels, `credit_timecode`, `episode_or_cut`). Conditional `CHECK` constraints enforce URL requirements on external sources, `source_revision_id` on Wikipedia entries, `attribution_text` on all non-CC0 licenses, and `distribution_edition` + `contributor_id` on primary-verified credits.
- `public.audit_log` records append-only `INSERT`, `UPDATE`, `DELETE`, and `VERIFY` JSONB object diffs linked to optional `provenance_id`, `contributor_id`, and `etl_run_id`, guarded by the `trg_audit_log_append_only` trigger rejecting any `UPDATE` or `DELETE`.

Portrait/image asset tables (`entity_images`) are intentionally deferred until needed. The governance ER diagram is in [provenance_er.puml](diagrams/provenance_er.puml).

### Consequences

Any exported `CC BY-SA 4.0` dataset can compile a complete `ATTRIBUTION.md` directly from `public.provenance_records` and fail fast if required attributions or revision links are missing. Primary credits remain auditable without exposing contributor personal data or persisting photographic media, while `public.audit_log` preserves an immutable verification trail across automated ETL runs and human edits.

## ADR-010: Multi-Language Wikipedia Ingestion, Anti-Data-Laundering Guards, and Attribution Export

### Context

Wikidata does not capture every voice actor documented on encyclopedia editions such as Italian Wikipedia (`Categoria:Doppiatori italiani` via `Categoria:Doppiatori italiani per secolo` across 20th- and 21st-century subcategories), because many profiles lack `P106 = Q11481802` or occasionally have no Wikidata item yet. At the same time, extracting content from Wikipedia requires full `CC BY-SA 4.0` attribution (`page_id`, `revision_id`, permalink) under Section 4 database-rights rules and strict anti-data-laundering safeguards so unverified or copyviol-flagged pages copied from proprietary catalogs never contaminate `public` tables.

### Decision

`sql/migrations/011_create_staging_wikipedia.sql` introduces `staging.wikipedia_raw` alongside a language-agnostic Python connector (`etl/wikipedia/`) and compliance-gated attribution exporter (`etl/export_attribution.py`):

- **Polite multi-language extraction:** `etl/wikipedia/extract.py` queries MediaWiki Action API (`maxlag=5`, batched 50 titles per request, `User-Agent` policy compliant, honoring `Retry-After` and exponential backoff) starting with `--lang it` defaults and naturally extensible to `--lang en`, `--lang ja`, or explicit category overrides. Every fetched revision is deduplicated by `(wiki_lang, page_id, revision_id)` in `staging.wikipedia_raw`.
- **Anti-data-laundering and conservative promotion:** `etl/wikipedia/transform.py` scans wikitext for copyviol templates (`Controlcopy`, `ViolazioneCopyright`, `Copyvio`), unsourced notices (`F`, `NN`, `Senza fonti`, `Unreferenced`), and third-party catalog references (`antoniogenna.net`). Pages flagged with `copyviol_template` are blocked from `public`, unsourced/flagged pages suppress biographical `NULL` backfills, and `== Doppiaggio ==` / cast lists remain strictly inside `staging.wikipedia_raw` without touching `public.dubbing_credits` until primary verification exists.
- **Speaker matching, null-safe backfill, and `CC BY-SA 4.0` provenance:** `etl/wikipedia/load.py` resolves speakers via `wikidata_qid` or normalized `{wiki_lang}wiki` links in `public.speaker_external_ids`, fills only `NULL` safe biographical attributes when `is_verified = FALSE` and `allow_bio_backfill = TRUE`, inserts confirmed new person articles (even without a Wikidata QID yet), records the wiki sitelink cleanly, and inserts immutable `CC-BY-SA-4.0` provenance rows citing exact `oldid` URLs in `public.provenance_records`.
- **Attribution exporter:** `etl/export_attribution.py` builds `ATTRIBUTION.md` directly from `public.provenance_records` and fails fast (`ComplianceExportError`) if any record lacks valid attribution, references unaccepted contributors, or uses restricted `NC`/`ND` licenses.

### Consequences

IDDb captures voice actors present on Wikipedia before they receive `P106` or a `QID` on Wikidata, generates candidates for upstream Wikidata curation without blind bot creation, guarantees zero redundant writes on consecutive ETL runs, and enforces automated `CC BY-SA 4.0` compliance prior to publishing any dataset dump.

## ADR-011: Expanded Dubbing Crew Roles, Multi-Studio Editions, and Broadened Crew Discovery

### Context

Real localized dubbing end-credit cards regularly separate fine-grained technical roles (for instance, recording/booth engineers vs mixing engineers, literal translators vs dialogue adapters, song lyricists, chorus singers, casting directors, production managers, audio/sync editors, creative supervisors, and subtitlers) and frequently credit multiple distinct companies on the same edition (a dubbing cooperative, a separate recording facility, an external mixing studio such as Technicolor or Deluxe, and a supervising distributor). In addition, Wikidata and Italian Wikipedia list dubbing directors, dialogue adapters, field-of-work `Q187657` professionals, and historical `Kingdom of Italy` (`Q172579`) artists who do not always carry `P106 = Q2405480` + `P27 = Q38`.

### Decision

`sql/migrations/012_expand_dubbing_crew_and_edition_studios.sql` and the updated Wikidata/Wikipedia extractors extend the model without breaking backward compatibility:

- **Expanded `public.dubbing_credits.role_type` vocabulary (21 values):** Retains all 11 original values (`voice`, `singing`, `theme_song`, `narrator`, `dubbing_director`, `dialogue_adapter`, `assistant_director`, `sound_engineer`, `musical_director`, `additional_voices`, `other`) and adds 10 specialized roles (`recording_engineer`, `mixing_engineer`, `translator`, `lyricist`, `chorus`, `casting_director`, `production_manager`, `audio_editor`, `creative_supervisor`, `subtitler`).
- **Multi-studio edition roles (`public.dubbing_edition_studios`):** Adds an `N:M` bridge table between `public.dubbing_editions` and `public.studios` with controlled `role_type` (`dubbing_studio`, `recording_studio`, `mixing_studio`, `production_supervisor`, `other`), optional `credited_as` and `notes`, `UNIQUE (dubbing_edition_id, studio_id, role_type)`, and `ON DELETE CASCADE`, while keeping `public.dubbing_editions.studio_id` for fast single-join primary studio lookups. `public.provenance_records` and `public.audit_log` `CHECK` constraints are updated to allow `'dubbing_edition_studios'`.
- **Broadened dubbing crew ingestion:** `etl/wikidata/queries/italian_voice_actors.sparql` (plus the companion relationship and satellite queries) includes `Q1298794` (*dub director*), `Q1208493` (*voice director*), `Q3026032` (*dialogue writer*), `P101`/`P106 = Q187657` (*dubbing*), and `P27 = Q172579` (*Kingdom of Italy*). `etl/wikipedia/extract.py` adds `Categoria:Direttori del doppiaggio italiani` and `Categoria:Dialoghisti italiani` to the default `--lang it` categories.

### Consequences

IDDb models full localized end-credit cards cleanly in 3NF without wide nullable studio columns, captures Italian dubbing directors and dialogue adapters alongside voice actors, and maintains full provenance tracking across all 13 core domain tables (19 database tables total: 17 in `public` and 2 in `staging`), reflected in [dubbing_er.puml](diagrams/dubbing_er.puml) and [provenance_er.puml](diagrams/provenance_er.puml).

## ADR-012: Macro-Regions, Character Aliases, Original Actors, Structured Episodes, and Expanded Localization Vocabularies

### Context

Scaling IDDb from Italian dubbing metadata to global multi-language workflows exposes five structural gaps in the 13-table domain model:

1. **Supra-national regional dubs and production channels:** Major localization tracks target macro-regions rather than single countries—most notably Latin American Spanish (`419`), which cannot be represented as an ISO 3166-1 alpha-2 country code—while release channel (`theatrical`, `streaming`, `tv_broadcast`, `video_game`) and production method (`human`, `ai_assisted`, `ai_synthetic`) distinguish separate tracks and emerging AI workflows.
2. **Localized character names:** Characters frequently carry distinct localized names, short forms, credit variants, or cross-script transliterations across dubbing markets (`public.characters` holds only a single `name`).
3. **Normalized original cast and episode entities:** `public.dubbing_credits` previously tracked live-action original performers and episodic scope only as free-text `original_actor_name` / `original_actor_qid` and `episode_range` strings, preventing cross-work actor queries, original-cast billing lookups, and per-episode localized title tracking.
4. **International crew and vendor vocabularies:** Eastern European *lector* (single-narrator voice-over) traditions, lip-sync adapters, vocal/dialect coaches, QC engineers, audio-description teams, localization vendors, commissioning clients, music studios, and casting agencies all appear on international end-credit cards.
5. **Licensing hygiene on new entities:** Adding `original_actors` and `media_episodes` creates heightened risk of accidentally ingesting proprietary IMDb/TMDb biographies, plots, or episode summaries unless Bridge-IDs-Only boundaries are enforced at the schema and governance layers.

### Decision

`sql/migrations/013_expand_international_dubbing_entities.sql` extends `public.dubbing_editions`, `public.dubbing_credits`, and `public.dubbing_edition_studios`, and introduces five normalized domain tables in `public`:

- **Macro-regions, channels, and dubbing methods on `public.dubbing_editions`:** Replaces `chk_dubbing_editions_region_iso3166_2` with `chk_dubbing_editions_region_code_format` (`^([A-Z]{2}|[0-9]{3})$`) to accept both ISO 3166-1 alpha-2 codes and UN M.49 3-digit macro-regions (such as `419` for Latin America and the Caribbean). Adds optional `distribution_channel` (`theatrical`, `tv_broadcast`, `home_video`, `streaming`, `video_game`, `airline`, `festival`, `other`) and `dubbing_method` (`human`, `ai_assisted`, `ai_synthetic`, defaulting to `'human'` with partial index `idx_dubbing_editions_method` when `<> 'human'`).
- **Localized character names (`public.character_aliases`):** `1:N` satellite of `public.characters` (`ON DELETE CASCADE`) storing `alias_name`, `alias_type` (`localized_name`, `short_name`, `full_name`, `credit_variant`, `transliteration`, `other`), optional BCP-47/UN M.49 `locale`, and `is_primary`, enforced by NULL-safe functional unique indexes `uq_character_aliases_char_name_locale` on `(character_id, lower(btrim(alias_name)), COALESCE(locale, ''))` and `uq_character_aliases_primary_per_locale` (`WHERE is_primary IS TRUE`).
- **Original on-screen performers (`public.original_actors` and `public.media_original_cast`):** `public.original_actors` (`ac` prefixed `public_id`) stores minimal identity and Bridge-IDs-Only fields (`display_name`, `sort_name`, `country_code`, `wikidata_qid`, `imdb_nconst`, `tmdb_person_id`, and an optional 1:1 `UNIQUE` `speaker_id` for performers who also work as voice actors). `public.media_original_cast` links `media_source_id`, `original_actor_id`, and optional `character_id` with `credited_as`, `billing_section`, `episode_range`, and `credit_order`, deduplicated by `uq_media_original_cast_natural`. Under IDDb Bridge-IDs-Only governance, `original_actors` and `media_original_cast` store no proprietary biographies or portraits and must never be populated from IMDb dumps, TMDb API payloads, or third-party scrapers.
- **Structured episodes and localized titles (`public.media_episodes` and `public.media_episode_titles`):** `public.media_episodes` (`ep` prefixed `public_id`) models individual episodes or specials (`season_number`, `episode_number`, `episode_code`, `original_title`, `air_year`, `wikidata_qid`, `imdb_tconst`), deduplicated by `uq_media_episodes_natural` on `(media_source_id, COALESCE(season_number, -1), episode_number)`. `public.media_episode_titles` stores `localized_title` keyed by `lang_code` (ISO 639-1) and optional `region_code` (ISO 3166-1 alpha-2 or UN M.49), enforced by `uq_media_episode_titles_locale`. Both tables follow Bridge-IDs-Only governance and may only be populated from primary `end_credits`, Wikidata `CC0`, Wikipedia `CC BY-SA 4.0`, or TVmaze text.
- **Expanded credit & studio vocabularies and structured credit links:** `public.dubbing_credits.role_type` expands from 21 to 28 values by adding `lector`, `lip_sync_adapter`, `vocal_coach`, `dialect_coach`, `quality_control`, `audio_describer`, and `audio_description_writer`. `public.dubbing_credits` adds nullable `original_actor_id` (`FK` to `public.original_actors`), `episode_id` (`FK` to `public.media_episodes`), `is_credited`, and `credit_order`, updating `uq_dubbing_credits_natural` to include `COALESCE(original_actor_id, -1)` and `COALESCE(episode_id, -1)` alongside the legacy `original_actor_name` and `episode_range` keys. `public.dubbing_edition_studios.role_type` expands from 5 to 9 values by adding `localization_vendor`, `commissioning_client`, `music_studio`, and `casting_agency`.
- **Governance allowlist updates:** `public.provenance_records` and `public.audit_log` `entity_table` `CHECK` constraints are updated to cover all 18 core domain tables (`character_aliases`, `original_actors`, `media_original_cast`, `media_episodes`, and `media_episode_titles` added alongside `contributors` and `provenance_records` in `audit_log`).

### Consequences

IDDb models macro-regional editions such as `es-419`, AI-assisted/synthetic track disclosures, localized character names, structured live-action original casts, per-episode localization credits and titles, and Eastern European *lector* and accessibility credits without breaking backward compatibility on existing free-text `original_actor_name` and `episode_range` columns. Bridge-IDs-Only rules remain intact for `original_actors` and `media_episodes`, and provenance/audit coverage spans all 18 core domain tables (24 database tables total: 22 in `public` and 2 in `staging`), reflected in [dubbing_er.puml](diagrams/dubbing_er.puml) and [provenance_er.puml](diagrams/provenance_er.puml).

## ADR-013: Multi-Country Batched Wikidata Sync and Editorial Curation Rules

### Context

Scaling the Wikidata ETL beyond Italy to major global voice-acting markets—such as France (`FR`), Spain (`ES`), Germany (`DE`), the United Kingdom (`GB`), the United States (`US`), Japan (`JP`), Mexico (`MX`), Brazil (`BR`), and South Korea (`KR`)—exposes three operational and editorial challenges:

1. **WDQS query timeouts on large countries:** Monolithic `GROUP_CONCAT` SPARQL queries joining 7 voice-acting occupations with large citizenship sets (`Q17` Japan ~8,800 seiyū, `Q30` United States ~6,100 voice actors, `Q183` Germany ~3,000) hit Blazegraph's 60-second `HTTP 504` ceiling when the optimizer starts from `P27`/`P31` rather than `P106`.
2. **Circuit-breaker isolation and non-Latin scripts:** Running different countries under a single `etl_runs.source = 'wikidata'` would cause smaller markets (e.g. `ES` or `MX`) to trip the volume-drop circuit breaker against larger markets (`JP` or `US`). Meanwhile, Japanese and Korean speakers require consistent Latin `display_name` / `sort_name` keys for international browsing while keeping native kanji/hangul searchable.

### Decision

`etl/wikidata/markets.py`, `etl/run_international_wikidata_sync.py`, and `--country` flags on the existing Wikidata sync runners implement a two-stage batched architecture:

- **Market registry (`MARKETS`) and isolated baselines:** Registers 10 initial ISO 3166-1 alpha-2 markets (`IT`, `FR`, `ES`, `DE`, `GB`, `US`, `JP`, `MX`, `BR`, `KR`) with validated citizenship QIDs (including historical successor states where needed), ordered label/alias language fallbacks, and localized Wikipedia sitelink editions. `source_name_for_market()` maps `IT` to the legacy `wikidata*` source names (100% backward compatible) and every other market to `wikidata_<cc>` / `wikidata_<target>_<cc>`, giving each country an independent circuit-breaker baseline in `public.etl_runs`.
- **Stage-1 QID discovery + Stage-2 polite chunked hydration:** `fetch_country_speaker_qids()` discovers all unique speaker QIDs once per market using Blazegraph's `hint:Query hint:optimizer "None"` starting from `wdt:P106 ?occ` -> `wdt:P27 ?country` -> `wdt:P31 wd:Q5` (resolving even Japan's ~8,850 seiyū in ~4 seconds). `fetch_hydrated_bindings()` then hydrates speakers, relationships, aliases, languages, and external IDs in deterministic chunks (`DEFAULT_CHUNK_SIZE = 250`, `DEFAULT_INTER_CHUNK_DELAY = 0.5` s) via `VALUES ?person { ... }` with strict `QID_RE` validation.
- **Non-Latin native aliases & localized Wikipedia sitelinks:** For non-Latin markets (`JP`, `KR`), `display_name` prefers `en`/`mul` with native fallback while `build_aliases_hydration_query()` captures the native `rdfs:label` (`ja`/`ko`) into `public.speaker_aliases`. `etl/wikidata/satellites.py` generalizes sitelink normalization via `WIKI_PROVIDER_RE` (`^[a-z]{2,3}wiki$`) so `frwiki`, `eswiki`, `dewiki`, `jawiki`, `ptwiki`, `kowiki`, etc. store clean decoded titles under Bridge-IDs-Only governance.

### Consequences

IDDb scales cleanly from a single-country Italian catalog to tens of thousands of international voice actors across Latin and non-Latin markets without WDQS timeouts, preserves Italy's existing test and audit baselines, and remains strictly Wikidata `CC0` / Bridge-IDs-Only compliant.

## ADR-014: Text-Only TVmaze CC BY-SA 4.0 Connector for Episodic Metadata and Original Cast

### Context

Migration `013` introduced normalized `public.media_episodes`, `public.original_actors`, and `public.media_original_cast` tables, while Wikidata covers only a small fraction of episodic cast and episode lists. Proprietary TV APIs (`TMDb`, `IMDb`) cannot be redistributed under `CC BY-SA 4.0`.

### Decision

`etl/tvmaze/` (`extract.py`, `transform.py`, `load.py`) and `etl/run_tvmaze_sync.py` add a polite, text-only TVmaze connector:

- **Strict text-only hygiene:** `strip_forbidden_fields()` recursively drops `image`, `summary`, `schedule`, `rating`, `weight`, `_links`, and `dvdCountry` immediately on HTTP 200 and before transform, ensuring zero images or copyrighted descriptions ever enter PostgreSQL or disk.
- **Polite rate limiting & non-clobbering upsert:** Enforces a minimum 0.5 s delay between live API calls (default 0.6 s, below TVmaze's 20 req / 10 s limit) with `Retry-After` / exponential backoff on `429`/`5xx`. Matches existing `public.media_sources` via `imdb_tconst` (preserving Wikidata `original_title` and `primary_source` and filling only `NULL` fields) while populating `media_episodes`, `characters`, `original_actors`, and `media_original_cast` idempotently and respecting `is_verified = TRUE`.
- **Mandatory CC BY-SA 4.0 provenance:** Every created or enriched row records a deduplicated `public.provenance_records` entry (`source_type = 'tvmaze'`, `source_license = 'CC-BY-SA-4.0'`, canonical `source_url`, `attribution_text`), enforced by `etl/export_attribution.py`.

### Consequences

IDDb populates real episodic structures and original on-screen casts cleanly under `CC BY-SA 4.0` without touching proprietary APIs or non-free media assets.

## ADR-015: MusicBrainz Core Data (`CC0-1.0`) Speaker Enrichment Connector

### Context

IDDb already stores over 7,000 MusicBrainz artist UUIDs (`P434`) in `public.speaker_external_ids`, while many international speakers still lack structured `sort_name`, partial birth/death dates, or localized aliases. MusicBrainz publishes Core Data under `CC0-1.0`, whereas its Supplementary Data (`tags`, `ratings`, `genres`, `annotations`) carries a `CC BY-NC-SA` license incompatible with IDDb's open commercial-safe governance.

### Decision

`etl/musicbrainz/` (`extract.py`, `transform.py`, `load.py`) and `etl/run_musicbrainz_sync.py` add a conservative `CC0-1.0` Core-Data-only enrichment connector:

- **Core-Data-only hygiene:** Requests only `?inc=aliases&fmt=json` and recursively strips `FORBIDDEN_SUPPLEMENTARY_KEYS` (`annotation`, `tags`, `ratings`, `genres`, `collections`) on HTTP 200 and before transform. Enforces MusicBrainz's 1 req/s policy (`MIN_INTER_REQUEST_DELAY = 1.0` s, default `1.1` s) with `HTTP 503`/`429` exponential backoff.
- **Non-clobbering enrichment:** Matches existing speakers strictly via `public.speaker_external_ids` (`provider = 'musicbrainz'`), skips non-`Person` artist entities, protects `is_verified = TRUE` rows, backfills only `NULL` fields (and `sort_name` only when it currently equals `display_name`), and appends new distinct aliases (`source = 'musicbrainz_core'`).
- **Provenance & license gate:** Every updated speaker or inserted alias records a deduplicated `public.provenance_records` row (`source_type = 'musicbrainz_core'`, `source_license = 'CC0-1.0'`, canonical `https://musicbrainz.org/artist/<mbid>` URL), enforced by `etl/export_attribution.py`.

### Consequences

IDDb leverages MusicBrainz Core `CC0-1.0` metadata to improve international `sort_name` coverage, life-span dates, and aliases with zero risk of `CC BY-NC-SA` Supplementary Data contamination.

## ADR-016: Full 3NF Normalization of Editions and Credits, Primary Studio Flag, and Diamond Integrity Triggers

### Context

Following migrations `008` through `013`, three structural compromises remained in the core dubbing schema prior to large-scale credit ingestion:

1. **Inter-table redundancy on edition studios:** `public.dubbing_editions` retained legacy `studio_id` (`008`) and `studio_credited_as` (`009`) columns alongside the normalized `N:M` bridge `public.dubbing_edition_studios` (`012`), creating a split-brain update risk where the two tables could diverge.
2. **Transitional 3NF violation on `public.dubbing_credits`:** Legacy free-text `original_actor_name` and `original_actor_qid` columns (`008`) coexisted with the normalized `original_actor_id` foreign key (`013`), introducing a transitive functional dependency (`id -> original_actor_id -> display_name, wikidata_qid`).
3. **Unchecked foreign-key diamond on episode-scoped credits:** `public.dubbing_credits` references both `public.dubbing_editions` and `public.media_episodes`, each carrying a `media_source_id`, without a database-level guard preventing a credit from linking an edition of Work A to an episode of Work B.

### Decision

`sql/migrations/014_normalize_editions_and_credits.sql` resolves all three issues cleanly before large-scale population:

- **Single source of truth for edition studios:** Adds `is_primary BOOLEAN NOT NULL DEFAULT FALSE` and the partial unique index `uq_dubbing_edition_studios_primary` (`ON public.dubbing_edition_studios (dubbing_edition_id) WHERE is_primary IS TRUE`) to guarantee at most one primary studio per edition. Backfills any existing `dubbing_editions.(studio_id, studio_credited_as)` rows into `dubbing_edition_studios`, drops `studio_id`, `studio_credited_as`, `fk_dubbing_editions_studio`, `chk_dubbing_editions_studio_credited_as_not_blank`, and `idx_dubbing_editions_studio` from `public.dubbing_editions`, and exposes the read-only convenience view `public.v_dubbing_editions_primary_studio` for zero-redundancy single-query lookups.
- **Full 3NF on `public.dubbing_credits`:** Backfills any legacy `original_actor_name`/`original_actor_qid` values into `public.original_actors`, drops both legacy columns (plus `idx_dubbing_credits_original_actor_qid` and their `CHECK` constraints), and rebuilds `uq_dubbing_credits_natural` around `COALESCE(original_actor_id, -1)`. `etl/wikipedia/works.py` is updated to resolve/insert `public.original_actors` with `CC-BY-SA-4.0` provenance and link `original_actor_id`, while `etl/wikidata/dubbing.py` drops the legacy column filters.
- **Trigger-enforced diamond integrity without breaking 3NF:** Instead of duplicating `media_source_id` into `public.dubbing_credits` for a composite foreign key (which would re-introduce a transitive 3NF violation), three `BEFORE` triggers (`trg_dubbing_credits_episode_media_match`, `trg_dubbing_editions_media_source_credit_guard`, and `trg_media_episodes_media_source_credit_guard`) enforce `media_episodes.media_source_id = dubbing_editions.media_source_id` across all `INSERT` and `UPDATE` paths, raising `ERRCODE '23514'` (`check_violation`) on mismatch.

### Consequences

All 22 tables in `public` satisfy 3NF (with `audit_log.changed_data` `JSONB` remaining an intentional polymorphic diff choice), edition-to-studio relationships have a single canonical home with zero split-brain risk, and episode-scoped dubbing credits are structurally guaranteed to belong to the same media work as their dubbing edition, reflected in [dubbing_er.puml](diagrams/dubbing_er.puml).
