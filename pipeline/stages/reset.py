"""
Reset staging's merge decisions before `merge_entities.py`, so every merge run depends only on raw OpenAlex data, the
enrichment, the hand inputs (`data/merges.json`, `data/institution_aliases.json`) and cached lookups.

Deduplication (`make dedupe`: duplicate_papers, paper_coalesced) is its own step and keeps its decisions; the merge reads
them.
"""
from pipeline.db.connection import open_staging


def reset_decisions() -> dict[str, int]:
    """Clear all merge decision tables and columns and return how many rows each step changed."""
    with open_staging() as conn:
        counts = {
            # Restore any legacy split author ids to their OpenAlex ids.
            "split authorships restored": conn.execute(
                "UPDATE authorships SET author_id = openalex_author_id WHERE author_id IS NOT openalex_author_id").rowcount,
            "split authors removed": conn.execute(
                "DELETE FROM authors WHERE instr(author_id, '_split_') > 0").rowcount,
            "author merges cleared": conn.execute(
                "UPDATE authors SET canonical_author_id = NULL WHERE canonical_author_id IS NOT NULL").rowcount,
            "authorship corrections cleared": conn.execute(
                "UPDATE authorships SET corrected_institution_id = NULL WHERE corrected_institution_id IS NOT NULL").rowcount,
            "recovered affiliations cleared": conn.execute("DELETE FROM recovered_affiliations").rowcount,
            "anomalous affiliations cleared": conn.execute("DELETE FROM anomalous_affiliations").rowcount,
            "cleared orcids cleared": conn.execute("DELETE FROM cleared_orcids").rowcount,
            # Institutions the merge added (from ROR, OpenAlex lookups or the curated aliases): no imported authorship
            # names them, and with the corrections and recoveries cleared nothing else does.
            "added institutions removed": conn.execute("""
                DELETE FROM institutions WHERE inst_id NOT IN (
                    SELECT openalex_institution_id FROM authorships WHERE openalex_institution_id IS NOT NULL)""").rowcount,
            "institution merges cleared": conn.execute(
                "UPDATE institutions SET canonical_inst_id = NULL WHERE canonical_inst_id IS NOT NULL").rowcount,
            # The ROR id and location OpenAlex gave each institution, before any lookup or reconciliation.
            "institution locations restored": conn.execute("""
                UPDATE institutions SET ror = openalex_ror, location_code = openalex_location_code
                WHERE ror IS NOT openalex_ror OR location_code IS NOT openalex_location_code""").rowcount,
        }
    return counts
