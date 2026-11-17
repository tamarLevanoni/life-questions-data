-- Rename layout metadata on existing indexes in a single transaction.
DO $rename_layout$
DECLARE
  previous_layout CONSTANT TEXT := 'split-expansion';
BEGIN
  IF NOT EXISTS (
    SELECT 1
    FROM pg_constraint
    WHERE conrelid = 'story_search_index_versions'::regclass
      AND conname = 'story_search_index_versions_layout_check'
      AND strpos(pg_get_constraintdef(oid), quote_literal(previous_layout)) > 0
  ) THEN
    RETURN;
  END IF;

  ALTER TABLE story_search_index_versions
    DROP CONSTRAINT story_search_index_versions_layout_check;

  UPDATE story_search_index_versions
  SET layout = 'scenario-principle-expansion'
  WHERE layout = previous_layout;

  ALTER TABLE story_search_index_versions
    ADD CONSTRAINT story_search_index_versions_layout_check
    CHECK (layout IN ('split', 'combined', 'scenario-principle-expansion'));
END;
$rename_layout$;
