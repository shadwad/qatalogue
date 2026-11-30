#!/usr/bin/env python3
"""
Builds the served facts from staging, after the merge step: the papers in scope, and one row per person and paper and
per person, institution and paper, with their shares (pipeline/core/credit.py has the rules). Starts serve.db.tmp afresh;
the later build steps add to it, check_build.py checks it, finalize_build.py puts it live.
"""
import gc
import os
import re
from collections import defaultdict

import polars as pl
from rapidfuzz import fuzz

from pipeline.clients import orcid_client, ror_client
from pipeline.core import credit, suppressions
from pipeline.core.disambiguation import (
    fold_german_digraphs, given_names, has_latin_letters, is_initials, name_tokens, orcid_names_compatible,
    transliterate_to_ascii,
)
from pipeline.core.logger import setup_pipeline_logger
from pipeline.core.placeholders import is_placeholder_name
from pipeline.core.publish import DEFAULT_SUMMARIES, PUBLIC_DIR
from pipeline.core.scope import load_scope
from pipeline.core.text import (
    clean_title, expand_german_umlauts, extract_latin_name, format_display_name, has_non_latin_script,
)
from pipeline.db.connection import STAGING_DB_PATH, init_db, open_build, open_readonly, serve_tmp_path
from pipeline.stages.affiliations import alias_targets, load_institution_aliases

logger = setup_pipeline_logger("build_facts", "build_facts.log")

SCHEMA = """
    CREATE TABLE paper_facts (
      paper_id TEXT PRIMARY KEY, title TEXT, year INTEGER, venue_id TEXT, venue_name TEXT,
      total_authors INTEGER, doi TEXT, publication_date TEXT
    );
    CREATE TABLE author_paper_facts (
      author_id TEXT NOT NULL, paper_id TEXT NOT NULL, canonical_author_count INTEGER NOT NULL,
      fractional_share REAL NOT NULL, total_authors INTEGER,
      PRIMARY KEY (author_id, paper_id)
    ) WITHOUT ROWID;
    CREATE TABLE author_institution_paper_facts (
      author_id TEXT NOT NULL, institution_id TEXT NOT NULL, paper_id TEXT NOT NULL, year INTEGER, venue_id TEXT,
      location_code TEXT, canonical_author_count INTEGER NOT NULL, fractional_share REAL NOT NULL,
      adjusted_fractional_share REAL NOT NULL,
      PRIMARY KEY (author_id, institution_id, paper_id)
    ) WITHOUT ROWID;
    CREATE TABLE paper_topics (
      paper_id TEXT NOT NULL, topic_id TEXT NOT NULL,
      PRIMARY KEY (paper_id, topic_id)
    ) WITHOUT ROWID;
"""

INDEXES = """
    CREATE INDEX idx_paper_facts_year ON paper_facts(year);
    CREATE INDEX idx_paper_facts_venue_year ON paper_facts(venue_id, year);
    CREATE INDEX idx_author_paper_paper ON author_paper_facts(paper_id);
    CREATE INDEX idx_author_inst_year ON author_institution_paper_facts(year);
    CREATE INDEX idx_author_inst_inst_year_author ON author_institution_paper_facts(institution_id, year, author_id);
    CREATE INDEX idx_author_inst_paper ON author_institution_paper_facts(paper_id);
    CREATE INDEX idx_author_inst_location ON author_institution_paper_facts(location_code);
    CREATE INDEX idx_author_inst_venue ON author_institution_paper_facts(venue_id);
    CREATE INDEX idx_paper_topics_topic ON paper_topics(topic_id, paper_id);
    CREATE INDEX idx_authors_placeholder ON authors(author_id) WHERE is_placeholder = 1;
"""


def served_papers_filter(conn, scope) -> str:
    """The WHERE clause that keeps a staging paper: inside the scope (pipeline/config/scope.json; staging can hold more
    after the scope narrows) and research (classify_articles.py: reviews, perspectives, news, editorials, comments and
    errata stay in staging only, so they are never listed, ranked, searched, mapped or counted)."""
    # A paper OpenAlex holds twice is served once (pipeline/stages/duplicates.py).
    in_scope = (f"paper_id IN (SELECT paper_id FROM papers WHERE {scope.papers_sql()}) "
                "AND paper_id NOT IN (SELECT paper_id FROM duplicate_papers)")
    n_duplicates = conn.execute("SELECT COUNT(*) FROM duplicate_papers").fetchone()[0]
    if n_duplicates:
        logger.info(f"Leaving out {n_duplicates} duplicate copies of papers (duplicate_papers)")
    n_outside = conn.execute(f"SELECT COUNT(*) FROM papers WHERE NOT ({scope.papers_sql()})").fetchone()[0]
    if n_outside:
        logger.info(f"Leaving out {n_outside} papers outside the scope")
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'paper_classes'").fetchone():
        raise RuntimeError("staging.paper_classes is missing: run classify_articles.py (make classify, make dedupe) first")
    n_excluded = conn.execute("SELECT COUNT(*) FROM paper_classes WHERE is_research = 0").fetchone()[0]
    logger.info(f"Leaving out {n_excluded} non-research papers (paper_classes)")
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'paper_scope'").fetchone():
        raise RuntimeError("staging.paper_scope is missing: run pipeline/scripts/assign_topics.py (make topics) first")
    n_out_of_scope = conn.execute("SELECT COUNT(*) FROM paper_scope WHERE in_scope = 0").fetchone()[0]
    logger.info(f"Leaving out {n_out_of_scope} out-of-scope broad-scope papers (paper_scope)")
    return (
        f" WHERE {in_scope}"
        " AND paper_id NOT IN (SELECT paper_id FROM paper_classes WHERE is_research = 0)"
        " AND paper_id NOT IN (SELECT paper_id FROM paper_scope WHERE in_scope = 0)"
    )


def load_staging(conn, served: str) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame, pl.DataFrame]:
    """authorships, authors (author_id, canonical_author_id), papers and institutions of the served papers. A kept
    paper's DOI and date include what its set-aside copies add (papers_effective)."""
    text = pl.Utf8
    authorships = pl.read_database(
        # A row OpenAlex left without an institution takes those recovered from its printed affiliation (affiliations.py);
        # secondary recoveries on multi-affiliation rows join in too, while quarantined oversized-affiliation rows keep the
        # author on the paper without crediting the anomalous institutions.
        """SELECT paper_id, author_id, openalex_institution_id, corrected_institution_id FROM (
             SELECT DISTINCT a.paper_id, a.author_id,
                    COALESCE(CASE WHEN an.paper_id IS NOT NULL THEN NULL ELSE a.openalex_institution_id END, r.inst_id)
                      AS openalex_institution_id,
                    CASE WHEN an.paper_id IS NOT NULL THEN NULL ELSE a.corrected_institution_id END
                      AS corrected_institution_id
             FROM authorships a
             LEFT JOIN anomalous_affiliations an
               ON an.paper_id = a.paper_id AND an.author_id = a.author_id
             LEFT JOIN recovered_affiliations r
               ON (a.openalex_institution_id IS NULL OR an.paper_id IS NOT NULL)
              AND r.paper_id = a.paper_id AND r.author_id = a.author_id
             UNION
             SELECT r.paper_id, r.author_id, r.inst_id AS openalex_institution_id,
                    NULL AS corrected_institution_id
             FROM recovered_affiliations r
             WHERE EXISTS (
               SELECT 1 FROM authorships a2
               WHERE a2.paper_id = r.paper_id AND a2.author_id = r.author_id
                 AND a2.openalex_institution_id IS NOT NULL
             )
               AND NOT EXISTS (
               SELECT 1 FROM anomalous_affiliations an2
               WHERE an2.paper_id = r.paper_id AND an2.author_id = r.author_id
             )
           )"""
        + served + " ORDER BY paper_id, author_id, openalex_institution_id",
        conn, schema_overrides={"paper_id": text, "author_id": text, "openalex_institution_id": text,
                                "corrected_institution_id": text})
    authors = pl.read_database("SELECT author_id, name, canonical_author_id FROM authors ORDER BY author_id", conn,
                               schema_overrides={"author_id": text, "name": text, "canonical_author_id": text})
    # Placeholder authors ("Anonymous", …) are distinct unknown people: undo any merge that grouped them (or merged a
    # real author into one), so each keeps its own id and paper author counts stay correct.
    placeholder_ids = [a for a, name in authors.select(["author_id", "name"]).iter_rows() if is_placeholder_name(name)]
    authors = authors.with_columns(canonical_author_id=pl.when(
        pl.col("author_id").is_in(placeholder_ids) | pl.col("canonical_author_id").is_in(placeholder_ids)
    ).then(pl.col("author_id")).otherwise(pl.col("canonical_author_id"))).select(["author_id", "canonical_author_id"])
    logger.info(f"Placeholder authors kept separate: {len(placeholder_ids)}")
    papers = pl.read_database(
        "SELECT paper_id, title, year, venue_id, venue_name, total_authors, doi, publication_date FROM papers_effective" + served
        + " ORDER BY paper_id",
        conn, schema_overrides={"paper_id": text, "title": text, "venue_id": text, "doi": text,
                                "publication_date": text},
    ).with_columns(pl.col("title").map_elements(clean_title, return_dtype=text))
    institutions = pl.read_database("SELECT inst_id, canonical_inst_id, location_code FROM institutions ORDER BY inst_id",
                                    conn, schema_overrides={"inst_id": text, "canonical_inst_id": text,
                                                            "location_code": text})
    return authorships, authors, papers, institutions


def write_facts(serve_conn, papers, author_paper, author_institution) -> None:
    serve_conn.executescript(SCHEMA)
    serve_conn.executemany("INSERT INTO paper_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?)", papers.iter_rows())
    serve_conn.executemany("INSERT INTO author_paper_facts VALUES (?, ?, ?, ?, ?)", author_paper.iter_rows())
    serve_conn.executemany("INSERT INTO author_institution_paper_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           author_institution.iter_rows())


# An author's ORCID Latin name, unless the merge cleared that ORCID as belonging to someone else (cleared_orcids).
_UNCLEARED_LATIN_NAME = ("CASE WHEN author_id IN (SELECT author_id FROM staging.cleared_orcids) "
                         "THEN NULL ELSE orcid_latin_name END")


def _is_usable_author_candidate(raw: str | None) -> bool:
    """Reject empty, placeholder, email/numeric, or overly long strings as display-name upgrade candidates."""
    if not raw or not isinstance(raw, str):
        return False
    s = raw.strip()
    if not s or len(s) > 80 or "@" in s or any(ch.isdigit() for ch in s):
        return False
    if is_placeholder_name(s):
        return False
    tokens = name_tokens(s)
    return len(tokens) <= 6


def _pick_best_display_name(current: str, candidates: list[str]) -> str:
    """Prefer a pure Latin display name over mixed/non-Latin (Cyrillic/CJK), and a full given name over initials."""
    current_fmt = format_display_name(current)
    pure_latin_current = has_latin_letters(current_fmt) and not has_non_latin_script(current_fmt)
    pool: list[str] = [current_fmt] if current_fmt else []
    for raw in candidates:
        if not _is_usable_author_candidate(raw):
            continue
        formatted = format_display_name(raw)
        if not formatted or is_placeholder_name(formatted):
            continue
        # When upgrading an initials-only Latin name, require surname/initial compatibility so stray raw names cannot overwrite it.
        if pure_latin_current and not orcid_names_compatible(current_fmt, formatted):
            continue
        pool.append(formatted)
    if not pool:
        return current_fmt
    return min(pool, key=lambda n: (
        not has_latin_letters(n),
        has_non_latin_script(n),
        is_initials(given_names(n)) if name_tokens(n) else True,
        -len(n),
        n,
    ))


def _upgrade_canonical_display_names(serve_conn) -> int:
    """Upgrade non-Latin, mixed-script, or initial-only canonical author names when merged children,
    orcid_latin_name, or raw_author_name offer a fuller Latin form, and normalize display-name formatting."""
    all_authors = serve_conn.execute(
        "SELECT author_id, name FROM main.authors WHERE is_placeholder = 0 AND name IS NOT NULL"
    ).fetchall()
    needs_upgrade = {
        aid: name
        for aid, name in all_authors
        if (
            not has_latin_letters(name)
            or has_non_latin_script(name)
            or (name_tokens(name) and is_initials(given_names(name)))
        )
    }

    candidates: dict[str, list[str]] = defaultdict(list)
    if needs_upgrade:
        for aid, name in needs_upgrade.items():
            latin_part = extract_latin_name(name)
            if latin_part:
                candidates[aid].append(latin_part)

        # 1. Names (and non-cleared ORCID Latin names) of merged non-placeholder rows in staging.authors
        for canon_id, child_name, orcid_latin in serve_conn.execute(f"""
            SELECT COALESCE(canonical_author_id, author_id) AS canon, name, {_UNCLEARED_LATIN_NAME}
            FROM staging.authors
            WHERE (name IS NOT NULL AND is_placeholder_name(name) = 0)
               OR ({_UNCLEARED_LATIN_NAME} IS NOT NULL AND TRIM({_UNCLEARED_LATIN_NAME}) <> '')
        """):
            if canon_id in needs_upgrade:
                if child_name and not is_placeholder_name(child_name):
                    candidates[canon_id].append(child_name)
                    latin_part = extract_latin_name(child_name)
                    if latin_part:
                        candidates[canon_id].append(latin_part)
                if orcid_latin and not is_placeholder_name(orcid_latin):
                    candidates[canon_id].append(orcid_latin)

        # 2. Printed authorships.raw_author_name across served papers for this canonical author
        for canon_id, raw_name in serve_conn.execute("""
            SELECT COALESCE(au.canonical_author_id, a.author_id) AS canon, a.raw_author_name
            FROM staging.authorships a
            JOIN staging.authors au ON au.author_id = a.author_id
            WHERE a.raw_author_name IS NOT NULL AND a.raw_author_name <> ''
              AND a.paper_id IN (SELECT paper_id FROM main.paper_facts)
        """):
            if canon_id in needs_upgrade:
                candidates[canon_id].append(raw_name)
                latin_part = extract_latin_name(raw_name)
                if latin_part:
                    candidates[canon_id].append(latin_part)

    updates: list[tuple[str, str]] = []
    for aid, current in all_authors:
        if aid in needs_upgrade:
            best = _pick_best_display_name(current, candidates.get(aid, []))
        else:
            best = format_display_name(current)
        if best and best != current:
            updates.append((best, aid))
    if updates:
        serve_conn.executemany("UPDATE main.authors SET name = ? WHERE author_id = ?", updates)
    return len(updates)


def _add_alias_variants(bucket: set[str], raw: str | None, *, base_lower: str) -> None:
    """Add cleaned lowercase, ASCII-transliterated, and German umlaut-digraph variants of `raw` to `bucket`."""
    if not raw or not isinstance(raw, str) or "@" in raw:
        return
    cleaned = re.sub(r"\s+", " ", raw).strip()
    if not cleaned:
        return
    low = cleaned.lower()
    if low and low != base_lower:
        bucket.add(low)
    ascii_form = re.sub(r"\s+", " ", transliterate_to_ascii(cleaned)).strip()
    if ascii_form and ascii_form != base_lower:
        bucket.add(ascii_form)
    if any(ch in cleaned for ch in "äöüÄÖÜ"):
        umlaut_form = re.sub(r"\s+", " ", transliterate_to_ascii(expand_german_umlauts(cleaned))).strip()
        if umlaut_form and umlaut_form != base_lower:
            bucket.add(umlaut_form)


_GENERATIONAL_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv"})
_FAMILY_SPELLING_RATIO = 85  # rapidfuzz ratio at which two family-name tokens count as spellings of one name


def _family_tokens(name: str | None) -> list[str]:
    """Lowercase ASCII tokens of `name`, German digraphs folded; hyphens and apostrophes split compounds."""
    return [fold_german_digraphs(t) for t in re.findall(r"[a-z]+", transliterate_to_ascii(name))]


def _shares_displayed_family(candidate: str | None, display_name: str | None) -> bool:
    """True when `candidate` may be indexed as a search alias of the author shown as `display_name`.

    Aliases make one person findable under spelling, transliteration and ordering variants of the displayed name. A name
    without the displayed family name (a former or other surname, from an ORCID `other-names` entry or a merged record)
    is left out, so search never links a person's different names to each other. It is judged once per source name,
    before any variants are made: a native-script form cannot slip in when its ASCII form is rejected. The family name
    may sit anywhere in the candidate (swapped order, "Family, Given", compounds like "Weber-Mueller") and may differ
    by a spelling variant.
    """
    shown = _family_tokens(display_name)
    while len(shown) > 1 and shown[-1] in _GENERATIONAL_SUFFIXES:
        shown.pop()
    if len(shown) < 2 or len(shown[-1]) < 2:
        return True  # single-token or initial-only display name: no family name to compare against
    cand = _family_tokens(candidate)
    if not cand:
        return True  # nothing Latin to compare (e.g. CJK characters), so no different family name can be shown
    family = shown[-1]
    fuzzy = len(family) >= 3
    return any(t == family or (fuzzy and len(t) >= 3 and fuzz.ratio(t, family) >= _FAMILY_SPELLING_RATIO) for t in cand)


def _populate_author_search_aliases(serve_conn) -> int:
    """Populate main.authors.search_aliases with ASCII/umlaut transliterations of the displayed name plus the merged
    child names, ORCID Latin names and cached CC0 ORCID ``other-names`` that keep the displayed family name
    (excluding cleared conflicting ORCIDs); names with a different family name are never added."""
    served_authors: dict[str, tuple[str, str | None]] = {
        aid: (name, orcid)
        for aid, name, orcid in serve_conn.execute(
            "SELECT author_id, name, orcid FROM main.authors WHERE is_placeholder = 0 AND name IS NOT NULL"
        )
    }
    if not served_authors:
        return 0

    cached_persons = orcid_client.load_cached_orcid_payloads()["persons"]
    buckets: dict[str, set[str]] = defaultdict(set)
    other_family = 0  # source names left out because they lack the displayed family name
    for aid, (name, orcid) in served_authors.items():
        base_lower = name.strip().lower()
        _add_alias_variants(buckets[aid], name, base_lower=base_lower)
        if orcid and cached_persons:
            oid = orcid_client.normalize_orcid(orcid)
            if oid and oid in cached_persons:
                for other_name in orcid_client.extract_other_names(cached_persons[oid]):
                    if not _is_usable_author_candidate(other_name):
                        continue
                    if _shares_displayed_family(other_name, name):
                        _add_alias_variants(buckets[aid], other_name, base_lower=base_lower)
                    else:
                        other_family += 1

    for canon_id, child_name, orcid_latin in serve_conn.execute(f"""
        SELECT COALESCE(canonical_author_id, author_id) AS canon, name, {_UNCLEARED_LATIN_NAME}
        FROM staging.authors
        WHERE COALESCE(canonical_author_id, author_id) IN (
            SELECT author_id FROM main.authors WHERE is_placeholder = 0
        )
    """):
        served_entry = served_authors.get(canon_id)
        if not served_entry:
            continue
        display_name = served_entry[0]
        base_lower = display_name.strip().lower()
        for source_name in (child_name, orcid_latin):
            if not source_name or is_placeholder_name(source_name):
                continue
            if _shares_displayed_family(source_name, display_name):
                _add_alias_variants(buckets[canon_id], source_name, base_lower=base_lower)
            else:
                other_family += 1

    updates = [
        (" | ".join(sorted(aliases)), aid)
        for aid, aliases in sorted(buckets.items())
        if aliases
    ]
    if updates:
        serve_conn.executemany("UPDATE main.authors SET search_aliases = ? WHERE author_id = ?", updates)
    if other_family:
        logger.info(f"Left out {other_family:,} alias source name(s) lacking the displayed family name")
    return len(updates)


def _populate_institution_search_aliases(serve_conn) -> int:
    """Populate main.institutions.search_aliases from local ROR profiles, institution_aliases.json,
    merged child names, and ASCII/umlaut transliterations (offline, zero HTTP)."""
    served_insts = {
        iid: (display_name or "", ror_client.bare_ror_id(ror))
        for iid, display_name, ror in serve_conn.execute(
            "SELECT inst_id, display_name, ror FROM main.institutions"
        )
    }
    if not served_insts:
        return 0

    child_names: dict[str, list[str]] = defaultdict(list)
    inst_rors: dict[str, set[str]] = defaultdict(set)
    member_ids: dict[str, set[str]] = defaultdict(set)
    for canon_id, (_, bare_ror) in served_insts.items():
        member_ids[canon_id].add(canon_id)
        if bare_ror:
            inst_rors[canon_id].add(bare_ror)

    for canon_id, child_id, child_name, child_ror in serve_conn.execute("""
        SELECT COALESCE(canonical_inst_id, inst_id) AS canon, inst_id, display_name, ror
        FROM staging.institutions
        WHERE COALESCE(canonical_inst_id, inst_id) IN (SELECT inst_id FROM main.institutions)
    """):
        if canon_id not in served_insts:
            continue
        member_ids[canon_id].add(child_id)
        if child_name:
            child_names[canon_id].append(child_name)
        bare = ror_client.bare_ror_id(child_ror)
        if bare:
            inst_rors[canon_id].add(bare)

    all_rors = sorted({rid for rset in inst_rors.values() for rid in rset})
    ror_profiles = ror_client.load_local_ror_profiles(all_rors) if all_rors else {}

    curated_by_inst: dict[str, set[str]] = defaultdict(set)
    curated_by_ror: dict[str, set[str]] = defaultdict(set)
    for alias_key, entry in load_institution_aliases().items():
        for target in alias_targets(entry):
            tid = target.get("inst_id")
            if isinstance(tid, str) and tid:
                curated_by_inst[tid].add(alias_key)
            tror = ror_client.bare_ror_id(target.get("ror"))
            if tror:
                curated_by_ror[tror].add(alias_key)

    updates: list[tuple[str, str]] = []
    for canon_id in sorted(served_insts):
        display_name, _ = served_insts[canon_id]
        base_lower = display_name.strip().lower()
        bucket: set[str] = set()
        _add_alias_variants(bucket, display_name, base_lower=base_lower)
        for cname in child_names.get(canon_id, ()):
            _add_alias_variants(bucket, cname, base_lower=base_lower)
        for rid in sorted(inst_rors.get(canon_id, ())):
            profile = ror_profiles.get(rid)
            if profile:
                for ror_name, _is_acr in ror_client.extract_ror_names(profile):
                    _add_alias_variants(bucket, ror_name, base_lower=base_lower)
            for key in sorted(curated_by_ror.get(rid, ())):
                _add_alias_variants(bucket, key, base_lower=base_lower)
        for mid in sorted(member_ids.get(canon_id, ())):
            for key in sorted(curated_by_inst.get(mid, ())):
                _add_alias_variants(bucket, key, base_lower=base_lower)
        if bucket:
            updates.append((" | ".join(sorted(bucket)), canon_id))

    if updates:
        serve_conn.executemany("UPDATE main.institutions SET search_aliases = ? WHERE inst_id = ?", updates)
    return len(updates)


def copy_reference_tables(serve_conn) -> None:
    """Authors, institutions, topics, platforms and venues of the served papers, from staging."""
    serve_conn.execute("ATTACH DATABASE ? AS staging", (os.path.abspath(STAGING_DB_PATH),))
    serve_conn.create_function("is_placeholder_name", 1, lambda n: 1 if is_placeholder_name(n) else 0, deterministic=True)
    cleared_cte = "SELECT author_id FROM staging.cleared_orcids"
    # Served canonical authors only (excludes orphan staging authors with 0 served papers), stored WITHOUT ROWID
    # (eliminating the redundant unique index B-tree) and coalescing unique non-null child ORCIDs.
    serve_conn.execute("""
      CREATE TABLE main.authors (
        author_id TEXT PRIMARY KEY,
        name TEXT,
        orcid TEXT,
        is_placeholder INTEGER NOT NULL DEFAULT 0,
        latest_affiliation TEXT,
        latest_location_code TEXT,
        search_aliases TEXT
      ) WITHOUT ROWID
    """)
    serve_conn.execute(f"""
      WITH cleared AS (
        {cleared_cte}
      ),
      child_orcids AS (
        SELECT canonical_author_id AS canon_id,
               CASE WHEN COUNT(DISTINCT NULLIF(TRIM(orcid), '')) = 1
                    THEN MIN(NULLIF(TRIM(orcid), '')) END AS child_orcid
        FROM staging.authors
        WHERE canonical_author_id IS NOT NULL
          AND is_placeholder_name(name) = 0
          AND NULLIF(TRIM(orcid), '') IS NOT NULL
          AND author_id NOT IN (SELECT author_id FROM cleared)
        GROUP BY canonical_author_id
      )
      INSERT INTO main.authors (
        author_id, name, orcid, is_placeholder, latest_affiliation, latest_location_code, search_aliases
      )
      SELECT a.author_id, a.name,
             CASE WHEN a.author_id IN (SELECT author_id FROM cleared) THEN
                    CASE WHEN is_placeholder_name(a.name) = 1 THEN NULL ELSE co.child_orcid END
                  WHEN is_placeholder_name(a.name) = 1 THEN NULLIF(TRIM(a.orcid), '')
                  ELSE COALESCE(NULLIF(TRIM(a.orcid), ''), co.child_orcid) END AS orcid,
             is_placeholder_name(a.name) AS is_placeholder,
             NULL AS latest_affiliation, NULL AS latest_location_code, NULL AS search_aliases
      FROM staging.authors a
      LEFT JOIN staging.authors c ON c.author_id = a.canonical_author_id
      LEFT JOIN child_orcids co ON co.canon_id = a.author_id
      WHERE (a.canonical_author_id IS NULL OR a.canonical_author_id = a.author_id
             OR is_placeholder_name(a.name) = 1 OR is_placeholder_name(c.name) = 1)
        AND a.author_id IN (SELECT DISTINCT author_id FROM main.author_paper_facts)
      ORDER BY a.author_id
    """)
    upgraded_names = _upgrade_canonical_display_names(serve_conn)
    if upgraded_names:
        logger.info(f"Upgraded/normalized {upgraded_names:,} canonical author display name(s)")
    author_aliases = _populate_author_search_aliases(serve_conn)
    if author_aliases:
        logger.info(f"Populated search_aliases for {author_aliases:,} served author(s)")

    # Served canonical institutions only (excludes orphan staging institutions with 0 served papers), WITHOUT ROWID
    # and normalized uppercase location_code matching author_institution_paper_facts.location_code.
    serve_conn.execute("""
      CREATE TABLE main.institutions (
        inst_id TEXT PRIMARY KEY,
        display_name TEXT,
        ror TEXT,
        location_code TEXT,
        openalex_id TEXT,
        search_aliases TEXT
      ) WITHOUT ROWID
    """)
    serve_conn.execute("""
      INSERT INTO main.institutions (inst_id, display_name, ror, location_code, openalex_id, search_aliases)
      SELECT inst_id, display_name, ror, NULLIF(UPPER(TRIM(location_code)), ''), openalex_id, NULL
      FROM staging.institutions
      WHERE (canonical_inst_id IS NULL OR canonical_inst_id = inst_id)
        AND inst_id IN (SELECT DISTINCT institution_id FROM main.author_institution_paper_facts)
      ORDER BY inst_id
    """)
    inst_aliases = _populate_institution_search_aliases(serve_conn)
    if inst_aliases:
        logger.info(f"Populated search_aliases for {inst_aliases:,} served institution(s)")

    # Topics come from data/taxonomy.json through the assignment step (assign_topics.py -> staging.paper_subtopics):
    # one row per topic and one per "topic/subtopic", so filtering on either level uses the same table.
    if not serve_conn.execute(
            "SELECT 1 FROM staging.sqlite_master WHERE type = 'table' AND name = 'paper_subtopics'").fetchone():
        raise RuntimeError("staging.paper_subtopics is missing: run pipeline/scripts/assign_topics.py (make topics) first")
    served = "paper_id IN (SELECT paper_id FROM main.paper_facts)"
    serve_conn.execute(f"""
      INSERT OR IGNORE INTO paper_topics (paper_id, topic_id)
      SELECT paper_id, topic_id FROM staging.paper_subtopics WHERE {served}
      UNION
      SELECT paper_id, topic_id || '/' || subtopic_id FROM staging.paper_subtopics WHERE {served}
      ORDER BY 1, 2
    """)
    serve_conn.executescript(f"""
      CREATE TABLE main.paper_platforms (
        paper_id TEXT NOT NULL, platform_id TEXT NOT NULL, evidence TEXT,
        PRIMARY KEY (paper_id, platform_id)
      ) WITHOUT ROWID;
      INSERT OR IGNORE INTO main.paper_platforms (paper_id, platform_id, evidence)
        SELECT paper_id, platform_id, evidence
        FROM staging.paper_platforms WHERE {served} ORDER BY 1, 2;
      CREATE INDEX main.idx_paper_platforms_platform ON paper_platforms(platform_id, paper_id);
    """)


def set_shown_affiliations(serve_conn) -> int:
    """authors.latest_affiliation and latest_location_code, by credit.shown_affiliations_sql. Returns how many were set."""
    rows = serve_conn.execute(credit.shown_affiliations_sql(per_year=False, use_pub_date=True)).fetchall()
    serve_conn.executemany("UPDATE authors SET latest_affiliation = ?, latest_location_code = ? WHERE author_id = ?",
                           [(name, location, author) for author, _year, _inst, name, location in rows])
    return len(rows)


def main() -> None:
    init_db()  # staging's tables and columns, including recovered_affiliations and anomalous_affiliations
    scope = load_scope()
    with open_readonly(STAGING_DB_PATH) as conn:
        served = served_papers_filter(conn, scope)
        logger.info("Loading staging...")
        authorships, authors, papers, institutions = load_staging(conn, served)

    logger.info("Computing facts...")
    a_c = credit.canonical_authorships(authorships, authors)
    author_paper = credit.author_paper_facts(a_c, papers)
    author_institution = credit.author_institution_paper_facts(a_c, papers, institutions)
    credit_stats = credit.credit_conservation_stats(author_paper, author_institution)
    logger.info(
        "Credit conservation: max_paper_err=%.2e max_author_inst_err=%.2e unaffiliated_credit_share=%.2f%%",
        credit_stats["max_paper_credit_error"],
        credit_stats["max_author_institution_credit_error"],
        100.0 * credit_stats["unaffiliated_credit_share"],
    )
    if (
        credit_stats["max_paper_credit_error"] > 1e-6
        or credit_stats["max_author_institution_credit_error"] > 1e-6
    ):
        raise RuntimeError(f"Credit conservation invariant violated: {credit_stats}")
    del authorships, authors, a_c

    # Every build starts from an empty serve.db.tmp and clears every staged file, so nothing is left over from a build
    # that stopped before finalize.
    tmp_db = serve_tmp_path()
    staged = [os.path.join(PUBLIC_DIR, name + ".tmp") for name in DEFAULT_SUMMARIES]
    staged += [os.path.join(PUBLIC_DIR, "config", name + ".tmp")
               for name in ("location_mapping.json", "taxonomy.json", "venues.json", "corpus.json")]
    for leftover in (tmp_db, tmp_db + "-wal", tmp_db + "-shm", *staged):
        if os.path.exists(leftover):
            os.remove(leftover)
    with open_build(must_exist=False) as serve_conn:
        serve_conn.execute("PRAGMA page_size = 8192")
        logger.info("Writing facts...")
        write_facts(serve_conn, papers, author_paper, author_institution)
        counts = (papers.height, author_paper.height, author_institution.height)
        del papers, author_paper, author_institution
        gc.collect()  # free polars memory before SQLite sorts the indexes

        logger.info("Copying authors, institutions, topics and venues...")
        copy_reference_tables(serve_conn)
        logger.info(f"Shown affiliations set for {set_shown_affiliations(serve_conn):,} researchers")
        # After the affiliations, which would fill them in again. Their credit stays in every total; they are not listed.
        logger.info(f"Researchers not listed at their request (data/suppressions.json): {suppressions.apply_to_served_authors(serve_conn):,}")
        logger.info("Creating indexes...")
        serve_conn.executescript(INDEXES)
    logger.info("Canonical facts built: papers=%d author_papers=%d author_institution_papers=%d" % counts)


if __name__ == "__main__":
    main()
