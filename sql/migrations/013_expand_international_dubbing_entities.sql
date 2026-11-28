-- 013_expand_international_dubbing_entities.sql
-- Expand IDDb core dubbing model for international multi-language workflows:
--   1. UN M.49 macro-region codes (e.g. '419' for Latin American Spanish),
--      distribution_channel, and dubbing_method ('human' / 'ai_assisted' / 'ai_synthetic')
--      on public.dubbing_editions.
--   2. public.character_aliases (1:N localized/short/credit-variant character names).
--   3. public.original_actors ('ac' public_id) and public.media_original_cast
--      (Bridge-IDs-Only; never populate from IMDb dumps, TMDb API, or third-party scrapers).
--   4. public.media_episodes ('ep' public_id) and public.media_episode_titles
--      (Bridge-IDs-Only; primary end_credits, Wikidata CC0, Wikipedia CC BY-SA 4.0, or TVmaze text only).
--   5. Expanded public.dubbing_credits roles (21 -> 28, adding 'lector', 'lip_sync_adapter',
--      'vocal_coach', 'dialect_coach', 'quality_control', 'audio_describer',
--      'audio_description_writer'), plus original_actor_id, episode_id, is_credited,
--      credit_order, and updated NULL-safe uq_dubbing_credits_natural.
--   6. Expanded public.dubbing_edition_studios roles (5 -> 9, adding 'localization_vendor',
--      'commissioning_client', 'music_studio', 'casting_agency').
--   7. Updated public.provenance_records and public.audit_log entity_table allowlists
--      covering all 18 core domain tables.

-- ============================================================================
-- 1. public.dubbing_editions: UN M.49 macro-regions, distribution_channel, dubbing_method
-- ============================================================================

ALTER TABLE public.dubbing_editions
    ADD COLUMN IF NOT EXISTS distribution_channel TEXT NULL,
    ADD COLUMN IF NOT EXISTS dubbing_method TEXT NOT NULL DEFAULT 'human';

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.dubbing_editions'::regclass
          AND conname = 'chk_dubbing_editions_region_iso3166_2'
    ) THEN
        ALTER TABLE public.dubbing_editions
            DROP CONSTRAINT chk_dubbing_editions_region_iso3166_2;
    END IF;

    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.dubbing_editions'::regclass
          AND conname = 'chk_dubbing_editions_region_code_format'
    ) THEN
        ALTER TABLE public.dubbing_editions
            DROP CONSTRAINT chk_dubbing_editions_region_code_format;
    END IF;

    ALTER TABLE public.dubbing_editions
        ADD CONSTRAINT chk_dubbing_editions_region_code_format CHECK (
            region_code IS NULL OR region_code ~ '^([A-Z]{2}|[0-9]{3})$'
        );

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.dubbing_editions'::regclass
          AND conname = 'chk_dubbing_editions_distribution_channel_allowed'
    ) THEN
        ALTER TABLE public.dubbing_editions
            ADD CONSTRAINT chk_dubbing_editions_distribution_channel_allowed CHECK (
                distribution_channel IS NULL
                OR distribution_channel IN (
                    'theatrical',
                    'tv_broadcast',
                    'home_video',
                    'streaming',
                    'video_game',
                    'airline',
                    'festival',
                    'other'
                )
            );
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.dubbing_editions'::regclass
          AND conname = 'chk_dubbing_editions_dubbing_method_allowed'
    ) THEN
        ALTER TABLE public.dubbing_editions
            ADD CONSTRAINT chk_dubbing_editions_dubbing_method_allowed CHECK (
                dubbing_method IN ('human', 'ai_assisted', 'ai_synthetic')
            );
    END IF;
END;
$$;

CREATE INDEX IF NOT EXISTS idx_dubbing_editions_method
    ON public.dubbing_editions (dubbing_method)
    WHERE dubbing_method <> 'human';


-- ============================================================================
-- 2. public.character_aliases
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.character_aliases (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    character_id BIGINT NOT NULL,
    alias_name TEXT NOT NULL,
    alias_type TEXT NOT NULL DEFAULT 'localized_name',
    locale TEXT NULL,
    is_primary BOOLEAN NOT NULL DEFAULT FALSE,

    source TEXT NOT NULL DEFAULT 'wikidata',
    is_verified BOOLEAN NOT NULL DEFAULT FALSE,
    last_seen_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT fk_character_aliases_character
        FOREIGN KEY (character_id) REFERENCES public.characters(id) ON DELETE CASCADE,
    CONSTRAINT chk_character_aliases_name_not_blank
        CHECK (btrim(alias_name) <> ''),
    CONSTRAINT chk_character_aliases_type_allowed
        CHECK (
            alias_type IN (
                'localized_name',
                'short_name',
                'full_name',
                'credit_variant',
                'transliteration',
                'other'
            )
        ),
    CONSTRAINT chk_character_aliases_locale_format
        CHECK (locale IS NULL OR locale ~ '^[a-z]{2}(-[A-Z][a-z]{3})?(-([A-Z]{2}|[0-9]{3}))?$'),
    CONSTRAINT chk_character_aliases_source_not_blank
        CHECK (btrim(source) <> '')
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_character_aliases_char_name_locale
    ON public.character_aliases (character_id, lower(btrim(alias_name)), COALESCE(locale, ''));

CREATE UNIQUE INDEX IF NOT EXISTS uq_character_aliases_primary_per_locale
    ON public.character_aliases (character_id, COALESCE(locale, ''))
    WHERE is_primary IS TRUE;

CREATE INDEX IF NOT EXISTS idx_character_aliases_name_lower
    ON public.character_aliases (lower(alias_name));

CREATE INDEX IF NOT EXISTS idx_character_aliases_last_seen_at
    ON public.character_aliases (last_seen_at);

COMMENT ON TABLE public.character_aliases IS
    'Localized names, short forms, credit variants, and transliterations for public.characters.';


-- ============================================================================
-- 3. public.original_actors and public.media_original_cast
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.original_actors (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    public_id TEXT GENERATED ALWAYS AS (
        CASE
            WHEN id < 10000000 THEN 'ac' || lpad(id::text, 7, '0')
            ELSE 'ac' || id::text
        END
    ) STORED NOT NULL,

    display_name TEXT NOT NULL,
    sort_name TEXT NOT NULL,
    country_code TEXT NULL,

    wikidata_qid TEXT NULL,
    imdb_nconst TEXT NULL,
    tmdb_person_id INTEGER NULL,
    speaker_id BIGINT NULL,

    primary_source TEXT NOT NULL DEFAULT 'wikidata',
    is_verified BOOLEAN NOT NULL DEFAULT FALSE,
    last_seen_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT uq_original_actors_public_id UNIQUE (public_id),
    CONSTRAINT chk_original_actors_public_id_format CHECK (public_id ~ '^ac[0-9]{7,}$'),
    CONSTRAINT chk_original_actors_display_name_not_blank CHECK (btrim(display_name) <> ''),
    CONSTRAINT chk_original_actors_sort_name_not_blank CHECK (btrim(sort_name) <> ''),
    CONSTRAINT chk_original_actors_country_iso3166_2 CHECK (
        country_code IS NULL OR country_code ~ '^[A-Z]{2}$'
    ),
    CONSTRAINT uq_original_actors_wikidata_qid UNIQUE (wikidata_qid),
    CONSTRAINT chk_original_actors_wikidata_qid_format CHECK (
        wikidata_qid IS NULL OR wikidata_qid ~ '^Q[1-9][0-9]*$'
    ),
    CONSTRAINT uq_original_actors_imdb_nconst UNIQUE (imdb_nconst),
    CONSTRAINT chk_original_actors_imdb_nconst_format CHECK (
        imdb_nconst IS NULL OR imdb_nconst ~ '^nm[0-9]+$'
    ),
    CONSTRAINT uq_original_actors_tmdb_person_id UNIQUE (tmdb_person_id),
    CONSTRAINT chk_original_actors_tmdb_person_positive CHECK (
        tmdb_person_id IS NULL OR tmdb_person_id > 0
    ),
    CONSTRAINT uq_original_actors_speaker_id UNIQUE (speaker_id),
    CONSTRAINT fk_original_actors_speaker
        FOREIGN KEY (speaker_id) REFERENCES public.speakers(id) ON DELETE SET NULL,
    CONSTRAINT chk_original_actors_primary_source_not_blank CHECK (btrim(primary_source) <> '')
);

CREATE INDEX IF NOT EXISTS idx_original_actors_display_name_lower
    ON public.original_actors (lower(display_name));

CREATE INDEX IF NOT EXISTS idx_original_actors_sort_name
    ON public.original_actors (sort_name);

CREATE INDEX IF NOT EXISTS idx_original_actors_last_seen_at
    ON public.original_actors (last_seen_at);

COMMENT ON TABLE public.original_actors IS
    'Original on-screen performers dubbed across localized editions (Bridge-IDs-Only; no proprietary bios or portraits).';


CREATE TABLE IF NOT EXISTS public.media_original_cast (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    media_source_id BIGINT NOT NULL,
    original_actor_id BIGINT NOT NULL,
    character_id BIGINT NULL,
    credited_as TEXT NULL,
    billing_section TEXT NULL,
    episode_range TEXT NULL,
    credit_order SMALLINT NULL,

    source TEXT NOT NULL DEFAULT 'end_credits',
    is_verified BOOLEAN NOT NULL DEFAULT FALSE,
    last_seen_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT fk_media_original_cast_media_source
        FOREIGN KEY (media_source_id) REFERENCES public.media_sources(id) ON DELETE CASCADE,
    CONSTRAINT fk_media_original_cast_actor
        FOREIGN KEY (original_actor_id) REFERENCES public.original_actors(id) ON DELETE CASCADE,
    CONSTRAINT fk_media_original_cast_character
        FOREIGN KEY (character_id) REFERENCES public.characters(id) ON DELETE SET NULL,
    CONSTRAINT chk_media_original_cast_credited_as_not_blank
        CHECK (credited_as IS NULL OR btrim(credited_as) <> ''),
    CONSTRAINT chk_media_original_cast_billing_not_blank
        CHECK (billing_section IS NULL OR btrim(billing_section) <> ''),
    CONSTRAINT chk_media_original_cast_episode_range_not_blank
        CHECK (episode_range IS NULL OR btrim(episode_range) <> ''),
    CONSTRAINT chk_media_original_cast_credit_order_positive
        CHECK (credit_order IS NULL OR credit_order > 0),
    CONSTRAINT chk_media_original_cast_source_not_blank
        CHECK (btrim(source) <> '')
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_media_original_cast_natural
    ON public.media_original_cast (
        media_source_id,
        original_actor_id,
        COALESCE(character_id, -1),
        COALESCE(lower(btrim(episode_range)), '')
    );

CREATE INDEX IF NOT EXISTS idx_media_original_cast_actor
    ON public.media_original_cast (original_actor_id);

CREATE INDEX IF NOT EXISTS idx_media_original_cast_character
    ON public.media_original_cast (character_id)
    WHERE character_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_media_original_cast_last_seen_at
    ON public.media_original_cast (last_seen_at);

COMMENT ON TABLE public.media_original_cast IS
    'Original on-screen cast appearances linking media_sources, original_actors, and characters from permitted sources.';


-- ============================================================================
-- 4. public.media_episodes and public.media_episode_titles
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.media_episodes (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    public_id TEXT GENERATED ALWAYS AS (
        CASE
            WHEN id < 10000000 THEN 'ep' || lpad(id::text, 7, '0')
            ELSE 'ep' || id::text
        END
    ) STORED NOT NULL,

    media_source_id BIGINT NOT NULL,
    season_number SMALLINT NULL,
    episode_number SMALLINT NOT NULL,
    episode_code TEXT NULL,
    original_title TEXT NULL,
    air_year SMALLINT NULL,

    wikidata_qid TEXT NULL,
    imdb_tconst TEXT NULL,

    primary_source TEXT NOT NULL DEFAULT 'end_credits',
    is_verified BOOLEAN NOT NULL DEFAULT FALSE,
    last_seen_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT uq_media_episodes_public_id UNIQUE (public_id),
    CONSTRAINT chk_media_episodes_public_id_format CHECK (public_id ~ '^ep[0-9]{7,}$'),
    CONSTRAINT fk_media_episodes_media_source
        FOREIGN KEY (media_source_id) REFERENCES public.media_sources(id) ON DELETE CASCADE,
    CONSTRAINT chk_media_episodes_season_non_negative
        CHECK (season_number IS NULL OR season_number >= 0),
    CONSTRAINT chk_media_episodes_number_non_negative
        CHECK (episode_number >= 0),
    CONSTRAINT chk_media_episodes_code_not_blank
        CHECK (episode_code IS NULL OR btrim(episode_code) <> ''),
    CONSTRAINT chk_media_episodes_original_title_not_blank
        CHECK (original_title IS NULL OR btrim(original_title) <> ''),
    CONSTRAINT chk_media_episodes_air_year_range
        CHECK (air_year IS NULL OR air_year BETWEEN 1880 AND 2100),
    CONSTRAINT uq_media_episodes_wikidata_qid UNIQUE (wikidata_qid),
    CONSTRAINT chk_media_episodes_wikidata_qid_format CHECK (
        wikidata_qid IS NULL OR wikidata_qid ~ '^Q[1-9][0-9]*$'
    ),
    CONSTRAINT uq_media_episodes_imdb_tconst UNIQUE (imdb_tconst),
    CONSTRAINT chk_media_episodes_imdb_tconst_format CHECK (
        imdb_tconst IS NULL OR imdb_tconst ~ '^tt[0-9]+$'
    ),
    CONSTRAINT chk_media_episodes_primary_source_not_blank
        CHECK (btrim(primary_source) <> '')
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_media_episodes_natural
    ON public.media_episodes (
        media_source_id,
        COALESCE(season_number, -1),
        episode_number
    );

CREATE INDEX IF NOT EXISTS idx_media_episodes_media_season_ep
    ON public.media_episodes (media_source_id, season_number, episode_number);

CREATE INDEX IF NOT EXISTS idx_media_episodes_last_seen_at
    ON public.media_episodes (last_seen_at);

COMMENT ON TABLE public.media_episodes IS
    'Individual episodes or specials belonging to episodic media_sources (Bridge-IDs-Only for external IDs).';


CREATE TABLE IF NOT EXISTS public.media_episode_titles (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    episode_id BIGINT NOT NULL,
    lang_code TEXT NOT NULL,
    region_code TEXT NULL,
    localized_title TEXT NOT NULL,

    source TEXT NOT NULL DEFAULT 'end_credits',
    is_verified BOOLEAN NOT NULL DEFAULT FALSE,
    last_seen_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT fk_media_episode_titles_episode
        FOREIGN KEY (episode_id) REFERENCES public.media_episodes(id) ON DELETE CASCADE,
    CONSTRAINT chk_media_episode_titles_lang_iso639_1
        CHECK (lang_code ~ '^[a-z]{2}$'),
    CONSTRAINT chk_media_episode_titles_region_code_format
        CHECK (region_code IS NULL OR region_code ~ '^([A-Z]{2}|[0-9]{3})$'),
    CONSTRAINT chk_media_episode_titles_title_not_blank
        CHECK (btrim(localized_title) <> ''),
    CONSTRAINT chk_media_episode_titles_source_not_blank
        CHECK (btrim(source) <> '')
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_media_episode_titles_locale
    ON public.media_episode_titles (episode_id, lang_code, COALESCE(region_code, ''));

CREATE INDEX IF NOT EXISTS idx_media_episode_titles_title_lower
    ON public.media_episode_titles (lower(localized_title));

CREATE INDEX IF NOT EXISTS idx_media_episode_titles_last_seen_at
    ON public.media_episode_titles (last_seen_at);

COMMENT ON TABLE public.media_episode_titles IS
    'Localized episode titles keyed by ISO 639-1 language and optional ISO 3166-1 / UN M.49 region.';


-- ============================================================================
-- 5. public.dubbing_credits: expanded roles (28), original_actor_id, episode_id,
--    is_credited, credit_order, and updated natural unique index
-- ============================================================================

ALTER TABLE public.dubbing_credits
    ADD COLUMN IF NOT EXISTS original_actor_id BIGINT NULL,
    ADD COLUMN IF NOT EXISTS episode_id BIGINT NULL,
    ADD COLUMN IF NOT EXISTS is_credited BOOLEAN NULL,
    ADD COLUMN IF NOT EXISTS credit_order SMALLINT NULL;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.dubbing_credits'::regclass
          AND conname = 'chk_dubbing_credits_role_type_allowed'
    ) THEN
        ALTER TABLE public.dubbing_credits
            DROP CONSTRAINT chk_dubbing_credits_role_type_allowed;
    END IF;

    ALTER TABLE public.dubbing_credits
        ADD CONSTRAINT chk_dubbing_credits_role_type_allowed CHECK (
            role_type IN (
                'voice',
                'singing',
                'theme_song',
                'chorus',
                'narrator',
                'lector',
                'dubbing_director',
                'assistant_director',
                'dialogue_adapter',
                'lip_sync_adapter',
                'translator',
                'lyricist',
                'sound_engineer',
                'recording_engineer',
                'mixing_engineer',
                'audio_editor',
                'musical_director',
                'vocal_coach',
                'dialect_coach',
                'casting_director',
                'production_manager',
                'creative_supervisor',
                'quality_control',
                'subtitler',
                'audio_describer',
                'audio_description_writer',
                'additional_voices',
                'other'
            )
        );

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.dubbing_credits'::regclass
          AND conname = 'fk_dubbing_credits_original_actor'
    ) THEN
        ALTER TABLE public.dubbing_credits
            ADD CONSTRAINT fk_dubbing_credits_original_actor
            FOREIGN KEY (original_actor_id) REFERENCES public.original_actors(id) ON DELETE SET NULL;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.dubbing_credits'::regclass
          AND conname = 'fk_dubbing_credits_episode'
    ) THEN
        ALTER TABLE public.dubbing_credits
            ADD CONSTRAINT fk_dubbing_credits_episode
            FOREIGN KEY (episode_id) REFERENCES public.media_episodes(id) ON DELETE SET NULL;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.dubbing_credits'::regclass
          AND conname = 'chk_dubbing_credits_credit_order_positive'
    ) THEN
        ALTER TABLE public.dubbing_credits
            ADD CONSTRAINT chk_dubbing_credits_credit_order_positive
            CHECK (credit_order IS NULL OR credit_order > 0);
    END IF;
END;
$$;

DROP INDEX IF EXISTS public.uq_dubbing_credits_natural;
CREATE UNIQUE INDEX uq_dubbing_credits_natural
    ON public.dubbing_credits (
        dubbing_edition_id,
        speaker_id,
        role_type,
        COALESCE(character_id, -1),
        COALESCE(original_actor_id, -1),
        COALESCE(lower(btrim(original_actor_name)), ''),
        COALESCE(episode_id, -1),
        COALESCE(lower(btrim(episode_range)), '')
    );

CREATE INDEX IF NOT EXISTS idx_dubbing_credits_original_actor_id
    ON public.dubbing_credits (original_actor_id)
    WHERE original_actor_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_dubbing_credits_episode_id
    ON public.dubbing_credits (episode_id)
    WHERE episode_id IS NOT NULL;


-- ============================================================================
-- 6. public.dubbing_edition_studios: expanded studio roles (9)
-- ============================================================================

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.dubbing_edition_studios'::regclass
          AND conname = 'chk_dubbing_edition_studios_role_allowed'
    ) THEN
        ALTER TABLE public.dubbing_edition_studios
            DROP CONSTRAINT chk_dubbing_edition_studios_role_allowed;
    END IF;

    ALTER TABLE public.dubbing_edition_studios
        ADD CONSTRAINT chk_dubbing_edition_studios_role_allowed CHECK (
            role_type IN (
                'dubbing_studio',
                'recording_studio',
                'mixing_studio',
                'production_supervisor',
                'localization_vendor',
                'commissioning_client',
                'music_studio',
                'casting_agency',
                'other'
            )
        );
END;
$$;


-- ============================================================================
-- 7. public.provenance_records and public.audit_log: allowlist updates
-- ============================================================================

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.provenance_records'::regclass
          AND conname = 'chk_provenance_entity_table_allowed'
    ) THEN
        ALTER TABLE public.provenance_records
            DROP CONSTRAINT chk_provenance_entity_table_allowed;
    END IF;

    ALTER TABLE public.provenance_records
        ADD CONSTRAINT chk_provenance_entity_table_allowed CHECK (
            entity_table IN (
                'speakers',
                'speaker_relationships',
                'speaker_aliases',
                'speaker_languages',
                'speaker_external_ids',
                'media_sources',
                'media_episodes',
                'media_episode_titles',
                'original_actors',
                'media_original_cast',
                'studios',
                'studio_aliases',
                'studio_relationships',
                'dubbing_editions',
                'dubbing_edition_studios',
                'characters',
                'character_aliases',
                'dubbing_credits'
            )
        );

    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.audit_log'::regclass
          AND conname = 'chk_audit_log_entity_table_allowed'
    ) THEN
        ALTER TABLE public.audit_log
            DROP CONSTRAINT chk_audit_log_entity_table_allowed;
    END IF;

    ALTER TABLE public.audit_log
        ADD CONSTRAINT chk_audit_log_entity_table_allowed CHECK (
            entity_table IN (
                'speakers',
                'speaker_relationships',
                'speaker_aliases',
                'speaker_languages',
                'speaker_external_ids',
                'media_sources',
                'media_episodes',
                'media_episode_titles',
                'original_actors',
                'media_original_cast',
                'studios',
                'studio_aliases',
                'studio_relationships',
                'dubbing_editions',
                'dubbing_edition_studios',
                'characters',
                'character_aliases',
                'dubbing_credits',
                'contributors',
                'provenance_records'
            )
        );
END;
$$;
