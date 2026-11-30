#!/usr/bin/env python3
"""Set aside the extra copies of papers OpenAlex holds twice (staging.duplicate_papers) and record what those copies add
to the kept one (staging.paper_coalesced); see pipeline/stages/duplicates.py.

Runs after classify_articles.py has judged each copy on its own metadata (the kept copy is preferably a research one) and
after embed_papers.mjs (near-duplicates are found by their vectors). `make dedupe` then classifies and embeds the kept
papers again with their copies' values, so topics, the merge and the build all see one paper with everything its copies
hold. merge_entities.py reads these tables and never changes them.
"""
from pipeline.core.logger import setup_pipeline_logger
from pipeline.db.connection import init_db
from pipeline.stages.duplicates import find_duplicate_papers

logger = setup_pipeline_logger("deduplicate_papers", "deduplicate_papers.log")


def main() -> None:
    init_db()
    n = find_duplicate_papers()
    logger.info(f"staging.duplicate_papers updated: {n:,} duplicate paper(s) set aside")


if __name__ == "__main__":
    main()
