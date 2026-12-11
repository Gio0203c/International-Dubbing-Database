-- 014_normalize_editions_and_credits.sql
-- Schema normalization and cross-table integrity hardening (ADR-016):
--   1. Consolidate edition-to-studio links solely in public.dubbing_edition_studios:
--      add is_primary + partial unique index uq_dubbing_edition_studios_primary,
--      backfill any legacy dubbing_editions.(studio_id, studio_credited_as) rows,
--      drop studio_id and studio_credited_as from public.dubbing_editions, and
--      expose public.v_dubbing_editions_primary_studio for zero-redundancy lookups.
--   2. Eliminate the transitional 3NF violation on public.dubbing_credits:
--      backfill any legacy original_actor_name/original_actor_qid values into
--      public.original_actors, drop original_actor_name and original_actor_qid,
--      and rebuild uq_dubbing_credits_natural around original_actor_id.
--   3. Enforce cross-table diamond integrity between dubbing_credits.dubbing_edition_id
--      and dubbing_credits.episode_id via triggers so an episode credit can never
--      reference an episode from a different media_source_id than its dubbing_edition.

-- ============================================================================
-- 1. public.dubbing_edition_studios: is_primary + backfill + edition cleanup
-- ============================================================================

ALTER TABLE public.dubbing_edition_studios
    ADD COLUMN IF NOT EXISTS is_primary BOOLEAN NOT NULL DEFAULT FALSE;

CREATE UNIQUE INDEX IF NOT EXISTS uq_dubbing_edition_studios_primary
    ON public.dubbing_edition_studios (dubbing_edition_id)
    WHERE is_primary IS TRUE;

DO $$
DECLARE
    has_studio_id BOOLEAN;
    has_studio_credited_as BOOLEAN;
BEGIN
    SELECT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'dubbing_editions'
          AND column_name = 'studio_id'
    ) INTO has_studio_id;

    SELECT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'dubbing_editions'
          AND column_name = 'studio_credited_as'
    ) INTO has_studio_credited_as;

    IF has_studio_id THEN
        IF has_studio_credited_as THEN
            INSERT INTO public.dubbing_edition_studios (
                dubbing_edition_id,
                studio_id,
                role_type,
                credited_as,
                is_primary,
                source,
                is_verified,
                last_seen_at
            )
            SELECT
                de.id,
                de.studio_id,
                'dubbing_studio',
                de.studio_credited_as,
                NOT EXISTS (
                    SELECT 1
                    FROM public.dubbing_edition_studios existing
                    WHERE existing.dubbing_edition_id = de.id
                      AND existing.is_primary IS TRUE
                ),
                de.primary_source,
                de.is_verified,
                de.last_seen_at
            FROM public.dubbing_editions de
            WHERE de.studio_id IS NOT NULL
            ON CONFLICT (dubbing_edition_id, studio_id, role_type) DO UPDATE
            SET
                credited_as = COALESCE(
                    public.dubbing_edition_studios.credited_as,
                    EXCLUDED.credited_as
                ),
                is_primary = CASE
                    WHEN public.dubbing_edition_studios.is_primary THEN TRUE
                    WHEN NOT EXISTS (
                        SELECT 1
                        FROM public.dubbing_edition_studios other
                        WHERE other.dubbing_edition_id = public.dubbing_edition_studios.dubbing_edition_id
                          AND other.is_primary IS TRUE
                    ) THEN EXCLUDED.is_primary
                    ELSE FALSE
                END,
                updated_at = NOW();
        ELSE
            INSERT INTO public.dubbing_edition_studios (
                dubbing_edition_id,
                studio_id,
                role_type,
                is_primary,
                source,
                is_verified,
                last_seen_at
            )
            SELECT
                de.id,
                de.studio_id,
                'dubbing_studio',
                NOT EXISTS (
                    SELECT 1
                    FROM public.dubbing_edition_studios existing
                    WHERE existing.dubbing_edition_id = de.id
                      AND existing.is_primary IS TRUE
                ),
                de.primary_source,
                de.is_verified,
                de.last_seen_at
            FROM public.dubbing_editions de
            WHERE de.studio_id IS NOT NULL
            ON CONFLICT (dubbing_edition_id, studio_id, role_type) DO UPDATE
            SET
                is_primary = CASE
                    WHEN public.dubbing_edition_studios.is_primary THEN TRUE
                    WHEN NOT EXISTS (
                        SELECT 1
                        FROM public.dubbing_edition_studios other
                        WHERE other.dubbing_edition_id = public.dubbing_edition_studios.dubbing_edition_id
                          AND other.is_primary IS TRUE
                    ) THEN EXCLUDED.is_primary
                    ELSE FALSE
                END,
                updated_at = NOW();
        END IF;

        INSERT INTO public.provenance_records (
            entity_table,
            entity_id,
            field_name,
            source_type,
            source_lang,
            source_license,
            source_url,
            source_revision_id,
            attribution_text,
            distribution_edition,
            credit_timecode,
            episode_or_cut,
            contributor_id,
            etl_run_id,
            captured_at
        )
        SELECT
            'dubbing_edition_studios',
            des.id,
            NULL,
            pr.source_type,
            pr.source_lang,
            pr.source_license,
            pr.source_url,
            pr.source_revision_id,
            pr.attribution_text,
            pr.distribution_edition,
            pr.credit_timecode,
            pr.episode_or_cut,
            pr.contributor_id,
            pr.etl_run_id,
            pr.captured_at
        FROM public.dubbing_editions de
        JOIN public.dubbing_edition_studios des
          ON des.dubbing_edition_id = de.id
         AND des.studio_id = de.studio_id
         AND des.role_type = 'dubbing_studio'
        JOIN public.provenance_records pr
          ON pr.entity_table = 'dubbing_editions'
         AND pr.entity_id = de.id
        WHERE de.studio_id IS NOT NULL
        ON CONFLICT DO NOTHING;

        DROP INDEX IF EXISTS public.idx_dubbing_editions_studio;

        ALTER TABLE public.dubbing_editions
            DROP CONSTRAINT IF EXISTS fk_dubbing_editions_studio,
            DROP CONSTRAINT IF EXISTS chk_dubbing_editions_studio_credited_as_not_blank,
            DROP COLUMN IF EXISTS studio_credited_as,
            DROP COLUMN IF EXISTS studio_id;
    ELSIF has_studio_credited_as THEN
        ALTER TABLE public.dubbing_editions
            DROP CONSTRAINT IF EXISTS chk_dubbing_editions_studio_credited_as_not_blank,
            DROP COLUMN IF EXISTS studio_credited_as;
    END IF;
END;
$$;

CREATE OR REPLACE VIEW public.v_dubbing_editions_primary_studio AS
SELECT
    de.id,
    de.public_id,
    de.media_source_id,
    de.lang_code,
    de.region_code,
    de.edition_type,
    de.edition_label,
    de.release_year,
    de.localized_title,
    de.distribution_channel,
    de.dubbing_method,
    des.studio_id AS primary_studio_id,
    s.public_id AS primary_studio_public_id,
    s.name AS primary_studio_name,
    des.role_type AS primary_studio_role_type,
    des.credited_as AS primary_studio_credited_as,
    de.primary_source,
    de.is_verified,
    de.last_seen_at,
    de.created_at,
    de.updated_at
FROM public.dubbing_editions de
LEFT JOIN public.dubbing_edition_studios des
    ON des.dubbing_edition_id = de.id
   AND des.is_primary IS TRUE
LEFT JOIN public.studios s
    ON s.id = des.studio_id;

COMMENT ON VIEW public.v_dubbing_editions_primary_studio IS
    'Convenience projection joining each dubbing_edition with its single optional primary studio from dubbing_edition_studios (zero data duplication).';


-- ============================================================================
-- 2. public.dubbing_credits: backfill legacy original_actor_* and enforce 3NF
-- ============================================================================

DO $$
DECLARE
    has_oa_name BOOLEAN;
    has_oa_qid BOOLEAN;
    rec RECORD;
    v_actor_id BIGINT;
    v_name TEXT;
    v_qid_taken BOOLEAN;
BEGIN
    SELECT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'dubbing_credits'
          AND column_name = 'original_actor_name'
    ) INTO has_oa_name;

    SELECT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'dubbing_credits'
          AND column_name = 'original_actor_qid'
    ) INTO has_oa_qid;

    IF has_oa_name AND has_oa_qid THEN
        FOR rec IN
            SELECT id, original_actor_name, original_actor_qid, source
            FROM public.dubbing_credits
            WHERE original_actor_id IS NULL
              AND (original_actor_qid IS NOT NULL OR original_actor_name IS NOT NULL)
            ORDER BY id
        LOOP
            v_actor_id := NULL;

            IF rec.original_actor_qid IS NULL
               AND (
                   rec.original_actor_name IS NULL
                   OR lower(btrim(rec.original_actor_name)) IN (
                       '', '?', '-', '–', '—', 'n/a', 'n/d', 'nd', 'sconosciuto', 'unknown', 'nessuno'
                   )
               ) THEN
                CONTINUE;
            END IF;

            IF rec.original_actor_qid IS NOT NULL THEN
                SELECT id INTO v_actor_id
                FROM public.original_actors
                WHERE wikidata_qid = rec.original_actor_qid;
            END IF;

            IF v_actor_id IS NULL AND rec.original_actor_name IS NOT NULL THEN
                SELECT id INTO v_actor_id
                FROM public.original_actors
                WHERE lower(btrim(display_name)) = lower(btrim(rec.original_actor_name))
                ORDER BY id
                LIMIT 1;

                IF v_actor_id IS NOT NULL AND rec.original_actor_qid IS NOT NULL THEN
                    SELECT EXISTS (
                        SELECT 1
                        FROM public.original_actors
                        WHERE wikidata_qid = rec.original_actor_qid
                    ) INTO v_qid_taken;

                    IF NOT v_qid_taken THEN
                        UPDATE public.original_actors
                        SET wikidata_qid = rec.original_actor_qid,
                            updated_at = NOW()
                        WHERE id = v_actor_id
                          AND wikidata_qid IS NULL
                          AND is_verified IS FALSE;
                    END IF;
                END IF;
            END IF;

            IF v_actor_id IS NULL THEN
                v_name := COALESCE(NULLIF(btrim(rec.original_actor_name), ''), rec.original_actor_qid);
                INSERT INTO public.original_actors (
                    display_name,
                    sort_name,
                    wikidata_qid,
                    primary_source
                )
                VALUES (
                    v_name,
                    v_name,
                    rec.original_actor_qid,
                    rec.source
                )
                RETURNING id INTO v_actor_id;
            END IF;

            UPDATE public.dubbing_credits
            SET original_actor_id = v_actor_id,
                updated_at = NOW()
            WHERE id = rec.id;

            INSERT INTO public.provenance_records (
                entity_table,
                entity_id,
                field_name,
                source_type,
                source_lang,
                source_license,
                source_url,
                source_revision_id,
                attribution_text,
                distribution_edition,
                credit_timecode,
                episode_or_cut,
                contributor_id,
                etl_run_id,
                captured_at
            )
            SELECT
                'original_actors',
                v_actor_id,
                NULL,
                pr.source_type,
                pr.source_lang,
                pr.source_license,
                pr.source_url,
                pr.source_revision_id,
                pr.attribution_text,
                pr.distribution_edition,
                pr.credit_timecode,
                pr.episode_or_cut,
                pr.contributor_id,
                pr.etl_run_id,
                pr.captured_at
            FROM public.provenance_records pr
            WHERE pr.entity_table = 'dubbing_credits'
              AND pr.entity_id = rec.id
            ON CONFLICT DO NOTHING;
        END LOOP;
    END IF;

    IF has_oa_name OR has_oa_qid THEN
        DROP INDEX IF EXISTS public.uq_dubbing_credits_natural;
        DROP INDEX IF EXISTS public.idx_dubbing_credits_original_actor_qid;

        ALTER TABLE public.dubbing_credits
            DROP CONSTRAINT IF EXISTS chk_dubbing_credits_original_actor_name_not_blank,
            DROP CONSTRAINT IF EXISTS chk_dubbing_credits_original_actor_qid_format,
            DROP COLUMN IF EXISTS original_actor_name,
            DROP COLUMN IF EXISTS original_actor_qid;
    END IF;
END;
$$;

CREATE UNIQUE INDEX IF NOT EXISTS uq_dubbing_credits_natural
    ON public.dubbing_credits (
        dubbing_edition_id,
        speaker_id,
        role_type,
        COALESCE(character_id, -1),
        COALESCE(original_actor_id, -1),
        COALESCE(episode_id, -1),
        COALESCE(lower(btrim(episode_range)), '')
    );


-- ============================================================================
-- 3. Cross-table diamond integrity triggers (dubbing_credits <-> media_episodes)
-- ============================================================================

CREATE OR REPLACE FUNCTION public.validate_dubbing_credit_episode_media()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    v_edition_media_id BIGINT;
    v_episode_media_id BIGINT;
BEGIN
    IF NEW.episode_id IS NULL THEN
        RETURN NEW;
    END IF;

    SELECT media_source_id
    INTO v_edition_media_id
    FROM public.dubbing_editions
    WHERE id = NEW.dubbing_edition_id;

    SELECT media_source_id
    INTO v_episode_media_id
    FROM public.media_episodes
    WHERE id = NEW.episode_id;

    IF v_edition_media_id IS NOT NULL
       AND v_episode_media_id IS NOT NULL
       AND v_edition_media_id <> v_episode_media_id THEN
        RAISE EXCEPTION
            USING ERRCODE = '23514',
                  CONSTRAINT = 'trg_dubbing_credits_episode_media_match',
                  MESSAGE = format(
                      'dubbing_credits episode_id=%s belongs to media_source_id=%s, which does not match dubbing_edition_id=%s media_source_id=%s',
                      NEW.episode_id,
                      v_episode_media_id,
                      NEW.dubbing_edition_id,
                      v_edition_media_id
                  );
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_dubbing_credits_episode_media_match ON public.dubbing_credits;
CREATE TRIGGER trg_dubbing_credits_episode_media_match
    BEFORE INSERT OR UPDATE OF dubbing_edition_id, episode_id
    ON public.dubbing_credits
    FOR EACH ROW
    EXECUTE FUNCTION public.validate_dubbing_credit_episode_media();


CREATE OR REPLACE FUNCTION public.guard_dubbing_edition_media_source_change()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.media_source_id IS DISTINCT FROM OLD.media_source_id THEN
        IF EXISTS (
            SELECT 1
            FROM public.dubbing_credits dc
            JOIN public.media_episodes me ON me.id = dc.episode_id
            WHERE dc.dubbing_edition_id = NEW.id
              AND me.media_source_id <> NEW.media_source_id
        ) THEN
            RAISE EXCEPTION
                USING ERRCODE = '23514',
                      CONSTRAINT = 'trg_dubbing_editions_media_source_credit_guard',
                      MESSAGE = format(
                          'Cannot change dubbing_editions.id=%s media_source_id to %s while episode-scoped dubbing_credits reference episodes of another media_source',
                          NEW.id,
                          NEW.media_source_id
                      );
        END IF;
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_dubbing_editions_media_source_credit_guard ON public.dubbing_editions;
CREATE TRIGGER trg_dubbing_editions_media_source_credit_guard
    BEFORE UPDATE OF media_source_id
    ON public.dubbing_editions
    FOR EACH ROW
    EXECUTE FUNCTION public.guard_dubbing_edition_media_source_change();


CREATE OR REPLACE FUNCTION public.guard_media_episode_media_source_change()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.media_source_id IS DISTINCT FROM OLD.media_source_id THEN
        IF EXISTS (
            SELECT 1
            FROM public.dubbing_credits dc
            JOIN public.dubbing_editions de ON de.id = dc.dubbing_edition_id
            WHERE dc.episode_id = NEW.id
              AND de.media_source_id <> NEW.media_source_id
        ) THEN
            RAISE EXCEPTION
                USING ERRCODE = '23514',
                      CONSTRAINT = 'trg_media_episodes_media_source_credit_guard',
                      MESSAGE = format(
                          'Cannot change media_episodes.id=%s media_source_id to %s while dubbing_credits link it to editions of another media_source',
                          NEW.id,
                          NEW.media_source_id
                      );
        END IF;
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_media_episodes_media_source_credit_guard ON public.media_episodes;
CREATE TRIGGER trg_media_episodes_media_source_credit_guard
    BEFORE UPDATE OF media_source_id
    ON public.media_episodes
    FOR EACH ROW
    EXECUTE FUNCTION public.guard_media_episode_media_source_change();
