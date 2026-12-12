-- Refresh Han bodies and entity names, including kanji in mixed Japanese text.
-- Existing triggers replace BM25 postings in this transaction. Older runners
-- must fail before recording the version if they cannot run the analyzer.
SET LOCAL row_security = off;
LOCK TABLE search_units, entity_names IN SHARE ROW EXCLUSIVE MODE;
__OAM_REFRESH_SCRIPT_TERMS__
