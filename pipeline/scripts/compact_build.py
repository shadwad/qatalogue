#!/usr/bin/env python3
"""
Write the build's database (serve.db.tmp) out for serving, after the last build step and before `make check`
(pipeline/core/publish.py: compact_database). `make check` then checks exactly the file `make finalize` puts live, and
finalize_build.py only moves files.
"""
import os
import sys

from pipeline.core.logger import setup_pipeline_logger
from pipeline.core.publish import compact_database
from pipeline.db.connection import serve_tmp_path

logger = setup_pipeline_logger("compact", "compact.log")


def main() -> int:
    path = serve_tmp_path()
    if not os.path.exists(path):
        logger.error(f"{path} does not exist: run the build steps (make database) first")
        return 1
    before = os.path.getsize(path)
    compact_database(path)
    logger.info(f"Compacted {path}: {before / 1e6:,.0f} MB -> {os.path.getsize(path) / 1e6:,.0f} MB, statistics refreshed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
