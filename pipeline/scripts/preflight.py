#!/usr/bin/env python3
"""
Check what a build needs before `make all` starts fetching, so a mistake stops it in seconds instead of hours later:

  - the scope (pipeline/config/scope.json, or SCOPE_PATH) and the embedding model (pipeline/config/embedding.json);
  - the hand-made inputs (pipeline/core/hand_inputs.py): taxonomy, topic answer key, article overrides, institution
    aliases, merges and suppressions;
  - a real contact address in POLITE_POOL_EMAIL (.env), which every API request carries;
  - SQLite 3.45.0+ in this Python (the name search's trigram tokenizer with remove_diacritics) and Node (.nvmrc).

With a staging database from an earlier build, it also lists the hand-made entries that match nothing in it (`make check`
lists them again at the end). Exits 1 when anything is wrong, naming every problem it found.
"""
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

from pipeline.core import embedding, hand_inputs
from pipeline.core.api_config import get_setting, is_placeholder_email
from pipeline.core.logger import setup_pipeline_logger
from pipeline.core.scope import SCOPE_PATH, load_scope
from pipeline.db.connection import STAGING_DB_PATH, open_readonly

logger = setup_pipeline_logger("preflight", "preflight.log")
ROOT = Path(__file__).resolve().parents[2]
MIN_SQLITE = (3, 45, 0)


def environment_problems() -> list[str]:
    found = []
    if is_placeholder_email(get_setting("POLITE_POOL_EMAIL")):
        found.append("POLITE_POOL_EMAIL in .env is not a real contact address; the APIs use it to reach you before "
                     "blocking a client")
    if sqlite3.sqlite_version_info < MIN_SQLITE:
        found.append(f"SQLite {sqlite3.sqlite_version} in {sys.executable}; the build needs "
                     f"{'.'.join(map(str, MIN_SQLITE))}+ (make setup checks this)")
    wanted = int((ROOT / ".nvmrc").read_text(encoding="utf-8").strip().split(".")[0] or 0)
    try:
        version = subprocess.run(["node", "--version"], capture_output=True, text=True, check=True).stdout.strip()
        major = int(re.match(r"v?(\d+)", version).group(1))
        if major < wanted:
            found.append(f"Node {version}; the build needs Node {wanted}+ (see .nvmrc)")
    except (OSError, subprocess.CalledProcessError, AttributeError, ValueError):
        found.append(f"node was not found; the build needs Node {wanted}+ (see .nvmrc)")
    return found


def config_problems() -> list[str]:
    found = []
    try:
        load_scope()
    except (OSError, ValueError) as error:
        found.append(f"{SCOPE_PATH}: {error}")
    try:
        embedding.load_config()
    except (OSError, ValueError) as error:
        found.append(str(error))
    return found


def main() -> int:
    problems = config_problems() + hand_inputs.problems() + environment_problems()
    if os.path.exists(STAGING_DB_PATH):
        try:
            with open_readonly(STAGING_DB_PATH) as staging:
                for note in hand_inputs.unmatched(staging):
                    logger.info(note)
        except sqlite3.Error as error:  # an unfinished or older staging file: the build's own steps will say more
            logger.info(f"Could not read {STAGING_DB_PATH} for unmatched hand-made entries ({error})")
    for problem in problems:
        logger.error(f"FAIL: {problem}")
    if problems:
        logger.error(f"{len(problems)} problem(s) found; fix them before `make all`")
        return 1
    logger.info("Ready to build.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
