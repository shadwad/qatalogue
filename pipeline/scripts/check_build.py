#!/usr/bin/env python3
"""
Validate serve.db.tmp before finalize_build.py swaps it into serve.db (exits 1 on failure).

Checks fail when:
  - any venue-year in pipeline/config/scope.json is missing or has a stale topic filter in fetch_shards;
  - serve.db.tmp or any required served table is missing or empty;
  - any author listed in optional data/suppressions.json remains named or searchable in serve.db.tmp or default summaries;
  - paper_facts shrinks by > 10% compared to the live serve.db (unless --allow-shrink);
  - structural data-quality regressions appear (orphan served entities, real A... merged into NO_ID_*,
    dropped unique child ORCIDs, oversized (>15) institution lists, JST/NIST stubs, or APS Publisher's Note errata).

Also logs per-year coverage gaps, non-publisher DOI prefixes, remaining Anonymous+ORCID rows, and unmatched entries
in answer_key/overrides/merges/suppressions.

Usage
  python pipeline/scripts/check_build.py [--allow-shrink]          (make check CHECK_ARGS=--allow-shrink)
"""
from __future__ import annotations

import argparse
import base64
import gzip
import json
import math
import os
import re
import sqlite3
import statistics
import sys
from pathlib import Path

import numpy as np

from pipeline.core import hand_inputs, suppressions
from pipeline.core.logger import setup_pipeline_logger
from pipeline.core.placeholders import is_consortium_name, is_placeholder_name
from pipeline.core.publish import DEFAULT_INSTITUTIONS, DEFAULT_RESEARCHERS, DEFAULT_SUMMARIES, PUBLIC_DIR, not_compacted
from pipeline.core.scope import load_scope
from pipeline.db.connection import SERVE_DB_PATH, STAGING_DB_PATH, open_readonly, serve_tmp_path
from pipeline.stages.affiliations import MAX_AFFILIATIONS_PER_AUTHOR_PAPER

logger = setup_pipeline_logger("check", "check.log")

# Tables the site reads; each must exist and have rows.
SERVED_TABLES = [
    "paper_facts", "author_paper_facts", "author_institution_paper_facts", "authors", "institutions",
    "paper_topics", "paper_platforms",
    "performance_summary", "performance_summary_meta", "performance_summary_dimensions",
    "performance_summary_contributors", "location_dimension", "authors_fts", "institutions_fts",
    "paper_search", "paper_index", "paper_index_meta", "institution_geo",
]
SHRINK_LIMIT = 0.10
SHARE_GAP = 10.0  # percentage points from the other years' median
CREDIT_TOL = 1e-6
SUMMARY_PARITY_TOL = 1e-4
EMBEDDING_MIN_COVERAGE = 0.99
DRIFT_JS_LIMIT = 0.25   # bits (max is 1.0 bit)
DRIFT_KENDALL_MIN = 0.50
_RAW_MARKUP_RE = re.compile(
    r"&(?:apos|amp|lt|gt|quot|#[0-9]+|#x[0-9a-f]+);|\[(?:sub|sup)script\b",
    re.I,
)
_RAW_TEX_TITLE_RE = re.compile(
    r"\$\$|\\(?:mathbb|mathsf|mathscr|small|ensuremath|mathrm|mathcal|mathbf)\b"
)
_MANGLED_AUTHOR_NAME_RE = re.compile(r"^\s*\.\s*|\{[^}]*\}")


def check_shards(staging, scope, failures, notes):
    have = {(v, y): (f, e, p) for v, y, f, e, p in
            staging.execute("SELECT venue_id, year, topic_filter, expected, papers FROM fetch_shards")}
    if not have:
        notes.append("Staging has no fetch record (it was fetched before the import kept one), so venue-years "
                     "can't be checked; the next full fetch records them")
        return
    missing, stale, short = [], [], []
    for venue in scope.venues:
        for year in scope.years:
            row = have.get((venue.openalex_id, year))
            if row is None:
                missing.append(f"{venue.name} {year}")
            elif row[0] != scope.topic_filter(venue):
                stale.append(f"{venue.name} {year}")
            elif row[1] != row[2]:
                short.append(f"{venue.name} {year} ({row[2]} of {row[1]})")
    if missing:
        failures.append(f"{len(missing)} venue-year(s) in the scope not fetched: {', '.join(missing[:8])}")
    if stale:
        failures.append(f"{len(stale)} venue-year(s) fetched with an older topic filter: {', '.join(stale[:8])}")
    if short:
        notes.append(f"{len(short)} venue-year(s) stored a different number of papers than OpenAlex counted: "
                     + ", ".join(short[:8]))


def check_serve(tmp_path, failures):
    if not os.path.exists(tmp_path):
        failures.append(f"{tmp_path} does not exist: the build steps did not run")
        return None
    problem = not_compacted(tmp_path)
    if problem:
        failures.append(f"serve.db.tmp is not ready to serve ({problem}): run make compact before make check, "
                        "so the check covers the file that goes live")
    serve = sqlite3.connect(f"{Path(tmp_path).resolve().as_uri()}?mode=ro", uri=True)
    tables = {r[0] for r in serve.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}
    for t in SERVED_TABLES:
        if t not in tables:
            failures.append(f"serve.db.tmp has no {t} table")
        elif t != "paper_platforms" and serve.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] == 0:
            failures.append(f"serve.db.tmp table {t} is empty")
    return serve


def check_default_summaries(failures, public_dir=PUBLIC_DIR):
    """finalize_build.py moves these into place with the database; one missing or corrupt would leave the site's first screen
    showing the previous build's numbers."""
    for name in DEFAULT_SUMMARIES:
        staged = os.path.join(public_dir, name + ".tmp")
        if not os.path.exists(staged):
            failures.append(f"public/{name}.tmp does not exist: build_default_summary.py did not run")
            continue
        try:
            with gzip.open(staged, "rt", encoding="utf-8") as handle:
                payload = json.load(handle)
            if not isinstance(payload, dict) or not isinstance(payload.get("entries"), list):
                failures.append(f"public/{name}.tmp is malformed: missing entries list")
        except (OSError, EOFError, ValueError) as error:
            failures.append(f"public/{name}.tmp is unreadable ({error}): build_default_summary.py must succeed")


def check_shrink(serve, allow_shrink, failures, notes):
    if serve is None or not os.path.exists(SERVE_DB_PATH):
        return
    with open_readonly(SERVE_DB_PATH) as live:
        try:
            before = live.execute("SELECT COUNT(*) FROM paper_facts").fetchone()[0]
        except sqlite3.Error:
            return
        after = serve.execute("SELECT COUNT(*) FROM paper_facts").fetchone()[0]
        notes.append(f"Served papers: {before:,} now, {after:,} in this build")
        if before and after < (1 - SHRINK_LIMIT) * before:
            message = f"this build serves {after:,} papers, {100 * (1 - after / before):.0f}% fewer than the live {before:,}"
            if allow_shrink:
                notes.append(message + " (allowed with --allow-shrink)")
            else:
                failures.append(message + "; if the scope was narrowed on purpose, run with --allow-shrink")
        check_statistical_drift(live, serve, allow_shrink, failures, notes)


def year_table(staging, tmp_path):
    attached = {r[1] for r in staging.execute("PRAGMA database_list")}
    if "serve" not in attached:
        try:
            staging.execute("ATTACH DATABASE ? AS serve", (f"{Path(tmp_path).resolve().as_uri()}?mode=ro",))
        except sqlite3.OperationalError:
            staging.execute("ATTACH DATABASE ? AS serve", (os.path.abspath(tmp_path),))
    rows = {}
    for year, papers in staging.execute("SELECT year, COUNT(*) FROM serve.paper_facts GROUP BY year ORDER BY year"):
        rows[year] = {"papers": papers}

    abs_expr = "COALESCE(t.abstract_openalex, t.arxiv_abstract, t.abstract_crossref, t.abstract_fallback)"
    shares = {
        "institution": """
            SELECT p.year,
                   AVG(
                     (a.openalex_institution_id IS NOT NULL
                      AND NOT EXISTS (SELECT 1 FROM anomalous_affiliations an
                                      WHERE an.paper_id = a.paper_id AND an.author_id = a.author_id))
                     OR EXISTS (
                       SELECT 1 FROM recovered_affiliations r
                       WHERE r.paper_id = a.paper_id AND r.author_id = a.author_id
                     )
                   )
            FROM (SELECT DISTINCT paper_id, author_id, MAX(openalex_institution_id) AS openalex_institution_id
                  FROM authorships GROUP BY paper_id, author_id) a
            JOIN serve.paper_facts p ON p.paper_id = a.paper_id
            GROUP BY p.year
        """,
        "orcid": """SELECT p.year,
                           AVG(au.orcid IS NOT NULL AND TRIM(au.orcid) <> ''
                               AND au.author_id NOT IN (SELECT author_id FROM cleared_orcids))
                    FROM (SELECT DISTINCT paper_id, author_id FROM authorships) a
                    JOIN authors au ON au.author_id = a.author_id
                    JOIN serve.paper_facts p ON p.paper_id = a.paper_id
                    GROUP BY p.year""",
        # A kept paper counts with the abstract a set-aside copy gives it (paper_text_effective), as the search sees it.
        "abstract": f"""SELECT p.year, AVG({abs_expr} IS NOT NULL)
                        FROM serve.paper_facts p LEFT JOIN paper_text_effective t ON t.paper_id = p.paper_id
                        GROUP BY p.year""",
        "topic": """SELECT p.year, AVG(p.paper_id IN (SELECT paper_id FROM serve.paper_topics))
                    FROM serve.paper_facts p GROUP BY p.year""",
    }
    for name, sql in shares.items():
        for year, share in staging.execute(sql):
            if year in rows:
                rows[year][name] = 100 * (share or 0)
    return rows


def report_years(rows, notes):
    names = ["institution", "orcid", "abstract", "topic"]
    lines = ["  year   papers" + "".join(f"{h:>13}" for h in ("institution", "ORCID", "abstract", "topic"))]
    flagged = []
    for year, r in rows.items():
        marks = []
        for name in names:
            others = [o[name] for y, o in rows.items() if y != year and name in o]
            if name in r and len(others) >= 2 and abs(r[name] - statistics.median(others)) > SHARE_GAP:
                marks.append(name)
        cells = "".join(f"{r.get(n, 0):>12.1f}%" for n in names)
        lines.append(f"  {year}  {r['papers']:>7,}{cells}" + (f"   <- {', '.join(marks)}" if marks else ""))
        if marks:
            flagged.append(f"{year} ({', '.join(marks)})")
    notes.append("Per year:\n" + "\n".join(lines))
    if flagged:
        notes.append(f"Years more than {SHARE_GAP:.0f} points from the others: {'; '.join(flagged)}")


def check_duplicates(staging, notes):
    """How many duplicate copies of papers were left out; a merge step that did not run leaves them in."""
    n = staging.execute("SELECT COUNT(*) FROM duplicate_papers").fetchone()[0]
    if n:
        notes.append(f"Duplicate papers: {n} duplicate copies set aside (DOI / verified arXiv / title+authors)")
    else:
        notes.append("Duplicate papers: none set aside (merge_entities.py has not run on this staging, or the data has none)")


def check_data_quality(staging, serve, scope, failures, notes):
    """Regression guards for entity integrity, corpus hygiene, and oversized affiliation lists."""
    if serve is None:
        return
    serve_tables = {r[0] for r in serve.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required = {"paper_facts", "author_paper_facts", "author_institution_paper_facts", "authors", "institutions"}
    if not required <= serve_tables:
        return

    # 1. Orphan served authors & institutions (0 served papers)
    orphan_authors = serve.execute("""
        SELECT COUNT(*) FROM authors
        WHERE author_id NOT IN (SELECT DISTINCT author_id FROM author_paper_facts)
    """).fetchone()[0]
    if orphan_authors:
        failures.append(f"{orphan_authors:,} orphan author(s) with 0 served papers in serve.db.tmp")

    orphan_insts = serve.execute("""
        SELECT COUNT(*) FROM institutions
        WHERE inst_id NOT IN (SELECT DISTINCT institution_id FROM author_institution_paper_facts)
    """).fetchone()[0]
    if orphan_insts:
        failures.append(f"{orphan_insts:,} orphan institution(s) with 0 served papers in serve.db.tmp")

    # 2. Real OpenAlex author IDs absorbed into synthetic NO_ID_* canonical IDs
    real_into_noid = staging.execute("""
        SELECT COUNT(*) FROM authors
        WHERE author_id NOT LIKE 'NO_ID_%' AND canonical_author_id LIKE 'NO_ID_%'
    """).fetchone()[0]
    if real_into_noid:
        failures.append(f"{real_into_noid:,} real OpenAlex author(s) merged into synthetic NO_ID_* canonical ID(s)")

    # 3. Dropped unique child ORCIDs on served non-placeholder canonical authors (ignoring cleared conflicting ORCIDs)
    has_cleared = bool(staging.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'cleared_orcids'"
    ).fetchone())
    cleared_filter = " AND author_id NOT IN (SELECT author_id FROM cleared_orcids)" if has_cleared else ""
    child_orcids: dict[str, set[str]] = {}
    for canon_id, name, orcid in staging.execute(f"""
        SELECT canonical_author_id, name, orcid FROM authors
        WHERE canonical_author_id IS NOT NULL AND orcid IS NOT NULL AND TRIM(orcid) <> ''{cleared_filter}
    """):
        if not is_placeholder_name(name):
            child_orcids.setdefault(canon_id, set()).add(orcid.strip())
    unique_child_orcid = {cid for cid, oset in child_orcids.items() if len(oset) == 1}
    if unique_child_orcid:
        served_missing = {
            r[0] for r in serve.execute(
                "SELECT author_id FROM authors WHERE is_placeholder = 0 AND (orcid IS NULL OR TRIM(orcid) = '')"
            )
        }
        dropped_orcids = len(unique_child_orcid & served_missing)
        if dropped_orcids:
            failures.append(f"{dropped_orcids:,} served canonical author(s) dropped a unique child ORCID")

    # 4. Unquarantined oversized (>15) institution lists
    exploded = serve.execute("""
        SELECT COUNT(*) FROM (
            SELECT author_id, paper_id
            FROM author_institution_paper_facts
            GROUP BY author_id, paper_id
            HAVING COUNT(DISTINCT institution_id) > ?
        )
    """, (MAX_AFFILIATIONS_PER_AUTHOR_PAPER,)).fetchone()[0]
    if exploded:
        failures.append(
            f"{exploded:,} served (author, paper) row(s) exceed {MAX_AFFILIATIONS_PER_AUTHOR_PAPER} institutions "
            "(oversized affiliation list not quarantined)"
        )

    # 5. JST Japanese machine-translation stubs & NIST web-scrape stubs served
    stubs = serve.execute("""
        SELECT COUNT(*) FROM paper_facts
        WHERE title LIKE '%【JST%'
           OR ((doi IS NULL OR TRIM(doi) = '') AND title LIKE '%| NIST%')
    """).fetchone()[0]
    if stubs:
        failures.append(f"{stubs:,} JST/NIST stub record(s) leaked into served paper_facts")

    # 6. APS Publisher's Note errata (straight or curly apostrophe) served
    pub_notes = serve.execute("""
        SELECT COUNT(*) FROM paper_facts
        WHERE LOWER(TRIM(COALESCE(title, ''))) LIKE 'publisher''s note:%'
           OR LOWER(TRIM(COALESCE(title, ''))) LIKE 'publisher’s note:%'
           OR LOWER(TRIM(COALESCE(title, ''))) LIKE 'publishers note:%'
    """).fetchone()[0]
    if pub_notes:
        failures.append(f"{pub_notes:,} Publisher's Note errata leaked into served paper_facts")

    # 7. Served papers with total_authors = 0 or NULL
    zero_author_papers = serve.execute(
        "SELECT COUNT(*) FROM paper_facts WHERE total_authors IS NULL OR total_authors <= 0"
    ).fetchone()[0]
    if zero_author_papers:
        failures.append(f"{zero_author_papers:,} served paper(s) have total_authors = 0 or NULL")

    # 8. Unescaped HTML entities, [subscript/[superscript markup, raw TeX/$$ in titles, or malformed/BibTeX author names
    dirty_titles = sum(
        1 for (title,) in serve.execute("SELECT title FROM paper_facts WHERE title IS NOT NULL")
        if _RAW_MARKUP_RE.search(title)
    )
    if dirty_titles:
        failures.append(
            f"{dirty_titles:,} served paper_facts.title row(s) contain raw HTML entities or [subscript/[superscript markup"
        )
    tex_titles = sum(
        1 for (title,) in serve.execute("SELECT title FROM paper_facts WHERE title IS NOT NULL")
        if _RAW_TEX_TITLE_RE.search(title)
    )
    if tex_titles:
        failures.append(
            f"{tex_titles:,} served paper_facts.title row(s) contain raw $$...$$ or TeX formatting commands"
        )
    dirty_names = 0
    mangled_names = 0
    for (name,) in serve.execute("SELECT name FROM authors WHERE is_placeholder = 0 AND name IS NOT NULL"):
        if _RAW_MARKUP_RE.search(name):
            dirty_names += 1
        if _MANGLED_AUTHOR_NAME_RE.search(name):
            mangled_names += 1
    if dirty_names:
        failures.append(
            f"{dirty_names:,} served authors.name row(s) contain raw HTML entities or [subscript/[superscript markup"
        )
    if mangled_names:
        failures.append(
            f"{mangled_names:,} served authors.name row(s) contain malformed leading-dot initials or raw BibTeX braces"
        )

    # 8b. Canonical location_code parity between author_institution_paper_facts and institutions
    loc_mismatch = serve.execute("""
        SELECT COUNT(*)
        FROM author_institution_paper_facts a
        JOIN institutions i ON i.inst_id = a.institution_id
        WHERE COALESCE(a.location_code, '') <> COALESCE(i.location_code, '')
           OR (a.location_code IS NOT NULL AND a.location_code <> UPPER(TRIM(a.location_code)))
    """).fetchone()[0]
    if loc_mismatch:
        failures.append(
            f"{loc_mismatch:,} author_institution_paper_facts row(s) have location_code mismatched or non-uppercase vs institutions"
        )

    # 8c. Email-leak guardrail: no email address may leak into served names or search aliases. A bare '@' is not one:
    # real names such as "CNRS@CREATE Ltd" contain it.
    author_cols = {r[1] for r in serve.execute("PRAGMA table_info(authors)")}
    inst_cols = {r[1] for r in serve.execute("PRAGMA table_info(institutions)")}
    email_re = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]{2,}")

    def email_rows(table: str, id_col: str, cols: tuple[str, ...]) -> list[str]:
        found = []
        for col in cols:
            for row_id, value in serve.execute(
                f"SELECT {id_col}, {col} FROM {table} WHERE INSTR(COALESCE({col}, ''), '@') > 0"
            ):
                if email_re.search(value):
                    found.append(f"{table}.{col} ({row_id})")
        return found

    email_leaks = email_rows(
        "authors", "author_id", ("name",) + (("search_aliases",) if "search_aliases" in author_cols else ())
    )
    email_leaks += email_rows(
        "institutions", "inst_id", ("display_name",) + (("search_aliases",) if "search_aliases" in inst_cols else ())
    )
    if email_leaks:
        failures.append(
            f"{len(email_leaks):,} served author/institution value(s) contain an email address leak (e.g. {email_leaks[0]})"
        )

    # 9. Diacritic-insensitive FTS5 configuration on authors_fts and institutions_fts
    for fts_table in ("authors_fts", "institutions_fts"):
        if fts_table in serve_tables:
            ddl_row = serve.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (fts_table,)
            ).fetchone()
            ddl = (ddl_row[0] if ddl_row else "") or ""
            if "remove_diacritics 1" not in ddl.lower():
                failures.append(f"{fts_table} is missing tokenize='trigram remove_diacritics 1'")

    # Informational note: non-publisher DOI prefixes served (e.g. repository DOIs when scope configures doi_prefix)
    prefixes = scope.doi_prefixes
    if prefixes:
        off_prefix = 0
        for vid, doi in serve.execute("SELECT venue_id, doi FROM paper_facts WHERE doi IS NOT NULL AND TRIM(doi) <> ''"):
            expected = prefixes.get(vid)
            if expected and not doi.strip().lower().startswith(expected.lower() + "/"):
                off_prefix += 1
        if off_prefix:
            notes.append(f"Data quality note: {off_prefix:,} served paper(s) carry a non-publisher DOI prefix")

    # Informational note: cleared conflicting ORCIDs (staging.cleared_orcids)
    if has_cleared:
        cleared_n = staging.execute("SELECT COUNT(*) FROM cleared_orcids").fetchone()[0]
        if cleared_n:
            notes.append(f"Data quality note: {cleared_n:,} conflicting ORCID attachment(s) cleared (cleared_orcids)")

    # Informational note: Retraction Watch exclusions (staging.paper_classes)
    staging_tables = {r[0] for r in staging.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "paper_classes" in staging_tables:
        rw_excluded = staging.execute(
            "SELECT COUNT(*) FROM paper_classes WHERE is_research = 0 AND LOWER(COALESCE(reason, '')) LIKE '%retraction watch%'"
        ).fetchone()[0]
        if rw_excluded:
            notes.append(f"Data quality note: {rw_excluded:,} paper(s) excluded via Retraction Watch")

    # Informational note: canonical publisher DOIs resolved for repository copies (staging.paper_text.canonical_doi)
    canon_dois = staging.execute(
        "SELECT COUNT(*) FROM paper_text WHERE canonical_doi IS NOT NULL AND TRIM(canonical_doi) <> ''"
    ).fetchone()[0]
    if canon_dois:
        notes.append(f"Data quality note: {canon_dois:,} canonical publisher DOI(s) resolved via DataCite / OpenAIRE")

    # Informational note: latest scope year affiliation coverage among served authorships
    latest_year = max(scope.years) if scope.years else None
    if latest_year is not None:
        cov_latest = serve.execute("""
            SELECT COUNT(*),
                   SUM(EXISTS (
                     SELECT 1 FROM author_institution_paper_facts aip
                     WHERE aip.author_id = apf.author_id AND aip.paper_id = apf.paper_id
                   ))
            FROM author_paper_facts apf
            JOIN paper_facts pf ON pf.paper_id = apf.paper_id
            WHERE pf.year = ?
        """, (latest_year,)).fetchone()
        if cov_latest and cov_latest[0]:
            pct_latest = 100.0 * (cov_latest[1] or 0) / cov_latest[0]
            notes.append(
                f"Data quality note: {latest_year} served authorship affiliation coverage = {pct_latest:.1f}% "
                f"({cov_latest[1] or 0:,}/{cov_latest[0]:,})"
            )

    # Informational note: remaining 'Anonymous' (non-consortium) authors carrying a real ORCID in staging
    anon_with_orcid = sum(
        1 for name, orcid in staging.execute(
            "SELECT name, orcid FROM authors WHERE orcid IS NOT NULL AND TRIM(orcid) <> ''"
        )
        if is_placeholder_name(name) and not is_consortium_name(name)
    )
    if anon_with_orcid:
        notes.append(
            f"Data quality note: {anon_with_orcid:,} 'Anonymous' staging author(s) with ORCIDs still unresolved "
            "(run `enrich_papers.py --only orcid` or `merge_entities.py`)"
        )


def jensen_shannon_bits(p_counts: dict, q_counts: dict) -> float:
    """Jensen-Shannon divergence in bits ([0, 1]) between two non-negative count/mass dictionaries."""
    keys = set(p_counts) | set(q_counts)
    if not keys:
        return 0.0
    p_tot = sum(max(0.0, float(v)) for v in p_counts.values())
    q_tot = sum(max(0.0, float(v)) for v in q_counts.values())
    if p_tot <= 0.0 or q_tot <= 0.0:
        return 0.0 if p_tot <= 0.0 and q_tot <= 0.0 else 1.0
    js = 0.0
    for k in keys:
        p = max(0.0, float(p_counts.get(k, 0.0))) / p_tot
        q = max(0.0, float(q_counts.get(k, 0.0))) / q_tot
        m = 0.5 * (p + q)
        if p > 0.0:
            js += 0.5 * p * math.log2(p / m)
        if q > 0.0:
            js += 0.5 * q * math.log2(q / m)
    return max(0.0, min(1.0, js))


def population_stability_index(expected: dict, actual: dict, *, eps: float = 1e-6) -> float:
    """Population Stability Index (PSI) between expected (live) and actual (new) distributions."""
    keys = set(expected) | set(actual)
    if not keys:
        return 0.0
    e_tot = sum(max(0.0, float(v)) for v in expected.values())
    a_tot = sum(max(0.0, float(v)) for v in actual.values())
    if e_tot <= 0.0 or a_tot <= 0.0:
        return 0.0
    e_probs = {k: max(0.0, float(expected.get(k, 0.0))) / e_tot + eps for k in keys}
    a_probs = {k: max(0.0, float(actual.get(k, 0.0))) / a_tot + eps for k in keys}
    e_norm = sum(e_probs.values())
    a_norm = sum(a_probs.values())
    psi = 0.0
    for k in keys:
        e_k = e_probs[k] / e_norm
        a_k = a_probs[k] / a_norm
        psi += (a_k - e_k) * math.log(a_k / e_k)
    return max(0.0, psi)


def kendall_tau_b(rank_a: list[str], rank_b: list[str]) -> float | None:
    """Kendall tau-b rank correlation over the union of two ranked lists (unranked items tied at K)."""
    if len(rank_a) < 2 or len(rank_b) < 2:
        return None
    k_a, k_b = len(rank_a), len(rank_b)
    pos_a = {item: i for i, item in enumerate(rank_a)}
    pos_b = {item: i for i, item in enumerate(rank_b)}
    items = sorted(set(pos_a) | set(pos_b))
    n = len(items)
    if n < 2:
        return None
    ra = [pos_a.get(x, k_a) for x in items]
    rb = [pos_b.get(x, k_b) for x in items]
    concordant = discordant = ties_a = ties_b = 0
    for i in range(n - 1):
        ai, bi = ra[i], rb[i]
        for j in range(i + 1, n):
            da = ai - ra[j]
            db = bi - rb[j]
            if da == 0 and db == 0:
                continue
            if da == 0:
                ties_a += 1
            elif db == 0:
                ties_b += 1
            elif (da > 0) == (db > 0):
                concordant += 1
            else:
                discordant += 1
    denom = math.sqrt((concordant + discordant + ties_a) * (concordant + discordant + ties_b))
    return (concordant - discordant) / denom if denom > 0.0 else 0.0


def check_credit_conservation(serve, failures, notes) -> None:
    """Verify exact paper-level and author-institution credit conservation and log unaffiliated share."""
    if serve is None:
        return
    tables = {r[0] for r in serve.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"author_paper_facts", "author_institution_paper_facts"} <= tables:
        return

    bad_papers, max_paper_err = serve.execute("""
        SELECT COUNT(*), COALESCE(MAX(ABS(s - 1.0)), 0.0)
        FROM (
            SELECT paper_id, SUM(fractional_share) AS s
            FROM author_paper_facts
            GROUP BY paper_id
            HAVING ABS(s - 1.0) > ?
        )
    """, (CREDIT_TOL,)).fetchone()
    if bad_papers:
        failures.append(
            f"Paper credit conservation violated on {bad_papers:,} paper(s) "
            f"(max |sum(fractional_share) - 1| = {max_paper_err:.2e})"
        )

    bad_ai, max_ai_err = serve.execute("""
        SELECT COUNT(*), COALESCE(MAX(ABS(adj_sum - frac)), 0.0)
        FROM (
            SELECT author_id, paper_id, SUM(adjusted_fractional_share) AS adj_sum, MAX(fractional_share) AS frac
            FROM author_institution_paper_facts
            GROUP BY author_id, paper_id
            HAVING ABS(adj_sum - frac) > ?
        )
    """, (CREDIT_TOL,)).fetchone()
    if bad_ai:
        failures.append(
            f"Author-institution credit conservation violated on {bad_ai:,} (author, paper) pair(s) "
            f"(max |sum(adjusted) - fractional| = {max_ai_err:.2e})"
        )

    paper_total, aff_total = serve.execute("""
        SELECT COALESCE((SELECT SUM(fractional_share) FROM author_paper_facts), 0.0),
               COALESCE((SELECT SUM(adjusted_fractional_share) FROM author_institution_paper_facts), 0.0)
    """).fetchone()
    if aff_total > paper_total + SUMMARY_PARITY_TOL:
        failures.append(
            f"Affiliated credit ({aff_total:,.4f}) exceeds total paper credit ({paper_total:,.4f})"
        )
    unaff_share = max(0.0, 1.0 - aff_total / paper_total) if paper_total > 0 else 0.0
    notes.append(
        f"Credit conservation: paper_total={paper_total:,.2f}, affiliated_total={aff_total:,.2f}, "
        f"unaffiliated_credit_share={100.0 * unaff_share:.2f}%"
    )


def check_referential_integrity(serve, failures, notes) -> None:
    """Verify zero dangling foreign keys across served tables and 1-to-1 paper_index/paper_search alignment."""
    if serve is None:
        return
    tables = {r[0] for r in serve.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    fk_checks = [
        ("author_paper_facts", "authors",
         "SELECT COUNT(*) FROM author_paper_facts WHERE author_id NOT IN (SELECT author_id FROM authors)",
         "author_paper_facts.author_id -> authors"),
        ("author_paper_facts", "paper_facts",
         "SELECT COUNT(*) FROM author_paper_facts WHERE paper_id NOT IN (SELECT paper_id FROM paper_facts)",
         "author_paper_facts.paper_id -> paper_facts"),
        ("author_institution_paper_facts", "authors",
         "SELECT COUNT(*) FROM author_institution_paper_facts WHERE author_id NOT IN (SELECT author_id FROM authors)",
         "author_institution_paper_facts.author_id -> authors"),
        ("author_institution_paper_facts", "institutions",
         "SELECT COUNT(*) FROM author_institution_paper_facts WHERE institution_id NOT IN (SELECT inst_id FROM institutions)",
         "author_institution_paper_facts.institution_id -> institutions"),
        ("author_institution_paper_facts", "paper_facts",
         "SELECT COUNT(*) FROM author_institution_paper_facts WHERE paper_id NOT IN (SELECT paper_id FROM paper_facts)",
         "author_institution_paper_facts.paper_id -> paper_facts"),
        ("paper_topics", "paper_facts",
         "SELECT COUNT(*) FROM paper_topics WHERE paper_id NOT IN (SELECT paper_id FROM paper_facts)",
         "paper_topics.paper_id -> paper_facts"),
        ("paper_platforms", "paper_facts",
         "SELECT COUNT(*) FROM paper_platforms WHERE paper_id NOT IN (SELECT paper_id FROM paper_facts)",
         "paper_platforms.paper_id -> paper_facts"),
        ("institution_geo", "institutions",
         "SELECT COUNT(*) FROM institution_geo WHERE inst_id NOT IN (SELECT inst_id FROM institutions)",
         "institution_geo.inst_id -> institutions"),
        ("paper_index", "paper_facts",
         "SELECT COUNT(*) FROM paper_index WHERE paper_id NOT IN (SELECT paper_id FROM paper_facts)",
         "paper_index.paper_id -> paper_facts"),
    ]
    for child, parent, sql, label in fk_checks:
        if child in tables and parent in tables:
            dangling = serve.execute(sql).fetchone()[0]
            if dangling:
                failures.append(f"Referential integrity violation: {dangling:,} dangling row(s) in {label}")

    if {"paper_index", "paper_facts"} <= tables:
        n_papers = serve.execute("SELECT COUNT(*) FROM paper_facts").fetchone()[0]
        n_idx, min_row, max_row = serve.execute(
            "SELECT COUNT(*), COALESCE(MIN(row), 0), COALESCE(MAX(row), 0) FROM paper_index"
        ).fetchone()
        if n_idx != n_papers:
            failures.append(f"paper_index/paper_facts count mismatch: {n_idx:,} indexed vs {n_papers:,} papers")
        if n_idx > 0 and (min_row != 1 or max_row != n_idx):
            failures.append(f"paper_index row ids are not contiguous 1..{n_idx} (got min={min_row}, max={max_row})")
        if "paper_search_docsize" in tables:
            n_fts = serve.execute("SELECT COUNT(*) FROM paper_search_docsize").fetchone()[0]
            if n_fts != n_idx:
                failures.append(f"paper_search/paper_index row count mismatch: {n_fts:,} FTS rows vs {n_idx:,} index rows")


def check_summary_parity(serve, failures, notes, public_dir=PUBLIC_DIR) -> None:
    """Verify performance_summary and staged default-*.json.gz.tmp totals match canonical fact tables."""
    if serve is None:
        return
    tables = {r[0] for r in serve.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required = {"performance_summary", "author_institution_paper_facts", "author_paper_facts", "authors"}
    if not required <= tables:
        return

    ps_cols = {r[1] for r in serve.execute("PRAGMA table_info(performance_summary)")}
    has_named = "named_total_fractional_score" in ps_cols

    fact_inst_adj, fact_inst_frac = serve.execute(
        "SELECT COALESCE(SUM(adjusted_fractional_share), 0.0), COALESCE(SUM(fractional_share), 0.0) "
        "FROM author_institution_paper_facts"
    ).fetchone()
    sum_inst_adj, sum_inst_frac = serve.execute(
        "SELECT COALESCE(SUM(total_fractional_score), 0.0), COALESCE(SUM(fractional_count), 0.0) "
        "FROM performance_summary WHERE entity_type = 'institution'"
    ).fetchone()
    if abs(fact_inst_adj - sum_inst_adj) > SUMMARY_PARITY_TOL:
        failures.append(
            f"Institution performance_summary score parity mismatch: summary={sum_inst_adj:.6f} vs facts={fact_inst_adj:.6f}"
        )
    if abs(fact_inst_frac - sum_inst_frac) > SUMMARY_PARITY_TOL:
        failures.append(
            f"Institution performance_summary fractional_count mismatch: summary={sum_inst_frac:.6f} vs facts={fact_inst_frac:.6f}"
        )

    if has_named:
        fact_named_adj, fact_named_frac = serve.execute("""
            SELECT COALESCE(SUM(aip.adjusted_fractional_share), 0.0), COALESCE(SUM(aip.fractional_share), 0.0)
            FROM author_institution_paper_facts aip
            JOIN authors a ON a.author_id = aip.author_id
            WHERE a.is_placeholder = 0
        """).fetchone()
        sum_named_adj, sum_named_frac = serve.execute("""
            SELECT COALESCE(SUM(named_total_fractional_score), 0.0), COALESCE(SUM(named_fractional_count), 0.0)
            FROM performance_summary WHERE entity_type = 'institution'
        """).fetchone()
        if abs(fact_named_adj - sum_named_adj) > SUMMARY_PARITY_TOL:
            failures.append(
                f"Institution named_total_fractional_score mismatch: summary={sum_named_adj:.6f} vs facts={fact_named_adj:.6f}"
            )
        if abs(fact_named_frac - sum_named_frac) > SUMMARY_PARITY_TOL:
            failures.append(
                f"Institution named_fractional_count mismatch: summary={sum_named_frac:.6f} vs facts={fact_named_frac:.6f}"
            )

    fact_res = serve.execute("""
        SELECT COALESCE(SUM(apf.fractional_share), 0.0)
        FROM author_paper_facts apf
        JOIN authors a ON a.author_id = apf.author_id
        WHERE a.is_placeholder = 0
    """).fetchone()[0]
    sum_res = serve.execute(
        "SELECT COALESCE(SUM(total_fractional_score), 0.0) FROM performance_summary WHERE entity_type = 'researcher'"
    ).fetchone()[0]
    if abs(fact_res - sum_res) > SUMMARY_PARITY_TOL:
        failures.append(
            f"Researcher performance_summary score parity mismatch: summary={sum_res:.6f} vs facts={fact_res:.6f}"
        )

    # Check staged default JSON assets against performance_summary if present.
    inst_asset = os.path.join(public_dir, DEFAULT_INSTITUTIONS + ".tmp")
    if os.path.exists(inst_asset) and "institutions" in tables:
        try:
            with gzip.open(inst_asset, "rt", encoding="utf-8") as fh:
                payload = json.load(fh)
            entries = payload.get("entries", [])
            meta = payload.get("metadata") if isinstance(payload, dict) else None
            if not isinstance(meta, dict) or meta.get("metric_mode") != "total_count":
                actual = meta.get("metric_mode") if isinstance(meta, dict) else None
                failures.append(f"default-institutions metadata.metric_mode mismatch: {actual!r} vs 'total_count'")
            db_count, db_score = serve.execute("""
                SELECT COUNT(*), COALESCE(SUM(score), 0.0) FROM (
                    SELECT s.entity_id, SUM(s.paper_count) AS score
                    FROM performance_summary s
                    LEFT JOIN institutions i ON i.inst_id = s.entity_id
                    WHERE s.entity_type = 'institution'
                    GROUP BY s.entity_id
                    HAVING MAX(i.display_name) IS NOT NULL AND TRIM(MAX(i.display_name)) <> ''
                )
            """).fetchone()
            json_score = sum(float(e.get("total_fractional_score") or 0.0) for e in entries)
            if len(entries) != db_count or abs(json_score - db_score) > SUMMARY_PARITY_TOL:
                failures.append(
                    f"default-institutions parity mismatch: asset=({len(entries)}, {json_score:.4f}) "
                    f"vs summary=({db_count}, {db_score:.4f})"
                )
        except (OSError, EOFError, ValueError):
            pass  # already reported by check_default_summaries

    res_asset = os.path.join(public_dir, DEFAULT_RESEARCHERS + ".tmp")
    if os.path.exists(res_asset):
        try:
            with gzip.open(res_asset, "rt", encoding="utf-8") as fh:
                payload = json.load(fh)
            entries = payload.get("entries", [])
            meta = payload.get("metadata") if isinstance(payload, dict) else None
            if not isinstance(meta, dict) or meta.get("metric_mode") != "total_count":
                actual = meta.get("metric_mode") if isinstance(meta, dict) else None
                failures.append(f"default-researchers metadata.metric_mode mismatch: {actual!r} vs 'total_count'")
            db_count, db_score = serve.execute("""
                SELECT COUNT(*), COALESCE(SUM(score), 0.0) FROM (
                    SELECT s.entity_id, SUM(s.paper_count) AS score
                    FROM performance_summary s
                    LEFT JOIN authors a ON a.author_id = s.entity_id
                    WHERE s.entity_type = 'researcher'
                    GROUP BY s.entity_id
                    HAVING MAX(a.name) IS NOT NULL AND TRIM(MAX(a.name)) <> ''
                )
            """).fetchone()
            json_score = sum(float(e.get("total_fractional_score") or 0.0) for e in entries)
            if len(entries) != db_count or abs(json_score - db_score) > SUMMARY_PARITY_TOL:
                failures.append(
                    f"default-researchers parity mismatch: asset=({len(entries)}, {json_score:.4f}) "
                    f"vs summary=({db_count}, {db_score:.4f})"
                )
        except (OSError, EOFError, ValueError):
            pass


def check_embedding_health(serve, failures, notes) -> None:
    """Verify paper_index vectors have finite positive scales, exact dim, valid transform metadata, and sane norms."""
    if serve is None:
        return
    tables = {r[0] for r in serve.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"paper_index", "paper_index_meta"} <= tables:
        return

    meta = dict(serve.execute("SELECT key, value FROM paper_index_meta").fetchall())
    try:
        dim = int(meta.get("dim") or 0)
    except ValueError:
        dim = 0
    if dim <= 0:
        failures.append(f"paper_index_meta has invalid dim={meta.get('dim')!r}")
        return

    transform = meta.get("vec_transform", "none")
    if transform == "center_fwht128_v1":
        raw_mean = meta.get("vec_mean")
        if not raw_mean:
            failures.append("paper_index_meta missing vec_mean for center_fwht128_v1 transform")
        else:
            try:
                mu = np.frombuffer(base64.b64decode(raw_mean), dtype="<f4")
                if mu.shape != (dim,) or not np.all(np.isfinite(mu)):
                    failures.append(f"paper_index_meta vec_mean is corrupt (shape={mu.shape}, expected=({dim},))")
            except Exception as err:
                failures.append(f"paper_index_meta vec_mean decode failed: {err}")

    total = with_vec = bad_scale = bad_len = bad_norm = 0
    max_norm = 0.0
    for vec, scale in serve.execute("SELECT vec, vec_scale FROM paper_index"):
        total += 1
        if vec is None:
            continue
        with_vec += 1
        if scale is None or not isinstance(scale, (int, float)) or not math.isfinite(scale) or scale <= 0.0:
            bad_scale += 1
            continue
        if len(vec) != dim:
            bad_len += 1
            continue
        q = np.frombuffer(vec, dtype=np.int8)
        v_norm = float(np.linalg.norm(q.astype(np.float32)) * scale)
        if v_norm > max_norm:
            max_norm = v_norm
        if not math.isfinite(v_norm) or v_norm > 2.5:
            bad_norm += 1

    if bad_scale:
        failures.append(f"{bad_scale:,} paper_index row(s) have non-finite or non-positive vec_scale")
    if bad_len:
        failures.append(f"{bad_len:,} paper_index row(s) have vector byte length != dim ({dim})")
    if bad_norm:
        failures.append(f"{bad_norm:,} paper_index vector(s) have abnormal dequantized norm (> 2.5; max={max_norm:.3f})")

    if total > 0:
        cov = with_vec / total
        notes.append(
            f"Embedding health: {with_vec:,}/{total:,} papers ({100.0 * cov:.1f}%), "
            f"transform={transform}, max_dequant_norm={max_norm:.3f}"
        )
        if with_vec > 0 and total >= 100 and cov < EMBEDDING_MIN_COVERAGE:
            failures.append(
                f"Embedding coverage dropped to {100.0 * cov:.2f}% ({with_vec:,}/{total:,}); "
                f"expected >= {100.0 * EMBEDDING_MIN_COVERAGE:.0f}%"
            )


def check_statistical_drift(live, serve, allow_shrink, failures, notes) -> None:
    """Compare staged serve.db.tmp against live serve.db via JS divergence, PSI, and top-100 Kendall tau-b."""
    if live is None or serve is None:
        return
    live_tables = {r[0] for r in live.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    serve_tables = {r[0] for r in serve.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    common = live_tables & serve_tables
    if "paper_facts" not in common:
        return
    live_papers = live.execute("SELECT COUNT(*) FROM paper_facts").fetchone()[0]
    if live_papers == 0:
        return

    def _dist(conn, sql):
        return {str(k): float(v) for k, v in conn.execute(sql) if k is not None and v is not None}

    drift_specs = [
        ("years", "paper_facts", "SELECT year, COUNT(*) FROM paper_facts GROUP BY year"),
        ("venues", "paper_facts", "SELECT venue_id, COUNT(*) FROM paper_facts GROUP BY venue_id"),
        ("topics", "paper_topics", "SELECT topic_id, COUNT(*) FROM paper_topics WHERE topic_id NOT LIKE '%/%' GROUP BY topic_id"),
        ("locations", "author_institution_paper_facts",
         "SELECT location_code, SUM(adjusted_fractional_share) FROM author_institution_paper_facts "
         "WHERE location_code IS NOT NULL GROUP BY location_code"),
    ]
    summary_parts: list[str] = []
    for label, req_table, sql in drift_specs:
        if req_table not in common:
            continue
        p_dist = _dist(live, sql)
        q_dist = _dist(serve, sql)
        if not p_dist or not q_dist:
            continue
        js = jensen_shannon_bits(p_dist, q_dist)
        psi = population_stability_index(p_dist, q_dist)
        summary_parts.append(f"{label}: JS={js:.4f}b/PSI={psi:.4f}")
        if not allow_shrink and live_papers >= 50 and js > DRIFT_JS_LIMIT:
            failures.append(
                f"Statistical drift gate failed for {label}: JS={js:.4f} bits > {DRIFT_JS_LIMIT} "
                f"(PSI={psi:.4f}); pass --allow-shrink if deliberate"
            )

    if "performance_summary" in common:
        for entity_type in ("institution", "researcher"):
            sql = (
                "SELECT entity_id FROM performance_summary WHERE entity_type = ? "
                "GROUP BY entity_id ORDER BY SUM(total_fractional_score) DESC, entity_id LIMIT 100"
            )
            r_live = [r[0] for r in live.execute(sql, (entity_type,))]
            r_serve = [r[0] for r in serve.execute(sql, (entity_type,))]
            tau = kendall_tau_b(r_live, r_serve)
            if tau is not None:
                summary_parts.append(f"top100_{entity_type}_tau={tau:.3f}")
                if not allow_shrink and len(r_live) >= 20 and tau < DRIFT_KENDALL_MIN:
                    failures.append(
                        f"Rank stability gate failed for top-100 {entity_type}s: Kendall tau-b={tau:.3f} "
                        f"< {DRIFT_KENDALL_MIN}; pass --allow-shrink if deliberate"
                    )

    if summary_parts:
        notes.append("Build-over-build drift: " + ", ".join(summary_parts))


def check_suppressions(staging, serve, failures, notes, public_dir=PUBLIC_DIR):
    """Verify suppressed author profiles are redacted in serve.db.tmp and default researcher summaries (logs counts only)."""
    try:
        sup = suppressions.load()
    except ValueError as error:
        failures.append(str(error))
        return
    if not sup.entries:
        return
    ids, unmatched = suppressions.suppressed_ids(staging, sup)
    notes.append(f"data/suppressions.json: {len(sup.entries)} entr{'y' if len(sup.entries) == 1 else 'ies'}, "
                 f"{len(ids)} person(s) not listed" + (f"; {unmatched} entr{'y matches' if unmatched == 1 else 'ies match'} "
                                                      "nothing in staging" if unmatched else ""))
    if serve is None or not ids:
        return
    wanted = json.dumps(sorted(ids))
    author_cols = {r[1] for r in serve.execute("PRAGMA table_info(authors)")}
    alias_check = " OR search_aliases IS NOT NULL" if "search_aliases" in author_cols else ""
    visible = serve.execute(
        f"""SELECT COUNT(*) FROM authors WHERE author_id IN (SELECT value FROM json_each(?))
            AND (name IS NOT NULL OR orcid IS NOT NULL OR latest_affiliation IS NOT NULL
                 OR latest_location_code IS NOT NULL{alias_check} OR is_placeholder IS NOT 1)""",
        (wanted,),
    ).fetchone()[0]
    searchable = serve.execute("SELECT COUNT(*) FROM authors_fts WHERE author_id IN (SELECT value FROM json_each(?))",
                               (wanted,)).fetchone()[0]
    if visible:
        failures.append(f"{visible} person(s) in data/suppressions.json still have a name, ORCID or affiliation in serve.db.tmp")
    if searchable:
        failures.append(f"{searchable} person(s) in data/suppressions.json are still in the name search of serve.db.tmp")
    summary = os.path.join(public_dir, DEFAULT_RESEARCHERS + ".tmp")
    if os.path.exists(summary):
        with gzip.open(summary, "rt", encoding="utf-8") as f:
            listed = {e.get("author_id") for e in json.load(f).get("entries", [])} & ids
        if listed:
            failures.append(f"{len(listed)} person(s) in data/suppressions.json are still in the default researcher summary")


def check_paper_scope(staging, serve, scope, failures, notes) -> None:
    """Verify the paper-level QIST scope gate: dedicated venues exempt (unless overridden) and excluded rows not served."""
    staging_tables = {r[0] for r in staging.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "paper_scope" not in staging_tables:
        failures.append("staging.paper_scope is missing: run pipeline/scripts/assign_topics.py (make topics)")
        return

    dedicated_ids = scope.dedicated_venue_ids
    if dedicated_ids:
        marks = ",".join("?" * len(dedicated_ids))
        bad_dedicated = staging.execute(
            f"""SELECT COUNT(*) FROM paper_scope ps
                JOIN papers p ON p.paper_id = ps.paper_id
                WHERE ps.in_scope = 0
                  AND p.venue_id IN ({marks})
                  AND LOWER(COALESCE(ps.reason, '')) NOT LIKE 'override:%'""",
            tuple(sorted(dedicated_ids)),
        ).fetchone()[0]
        if bad_dedicated:
            failures.append(
                f"{bad_dedicated:,} paper(s) in dedicated QIST venue(s) were excluded by paper_scope without a manual override"
            )

    if serve is not None:
        serve_tables = {r[0] for r in serve.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "paper_facts" in serve_tables:
            excluded_ids = {r[0] for r in staging.execute("SELECT paper_id FROM paper_scope WHERE in_scope = 0")}
            if excluded_ids:
                served_ids = {r[0] for r in serve.execute("SELECT paper_id FROM paper_facts")}
                leaked = excluded_ids & served_ids
                if leaked:
                    failures.append(
                        f"{len(leaked):,} out-of-scope paper(s) from staging.paper_scope leaked into serve.paper_facts"
                    )

    total_in = staging.execute("SELECT COUNT(*) FROM paper_scope WHERE in_scope = 1").fetchone()[0]
    total_out = staging.execute("SELECT COUNT(*) FROM paper_scope WHERE in_scope = 0").fetchone()[0]
    venue_rows = staging.execute(
        f"""SELECT p.venue_name,
                   COUNT(*) AS total,
                   SUM(CASE WHEN ps.in_scope = 0 THEN 1 ELSE 0 END) AS excluded
            FROM paper_scope ps
            JOIN papers p ON p.paper_id = ps.paper_id
            WHERE {scope.papers_sql('p')}
            GROUP BY p.venue_name"""
    ).fetchall()
    top_exc = [
        f"{vname} {exc}/{tot} ({100.0 * exc / tot:.0f}%)"
        for vname, tot, exc in sorted(venue_rows, key=lambda r: (-r[2], r[0]))
        if exc > 0
    ][:6]
    high_drop = [
        f"{vname} ({100.0 * exc / tot:.0f}%)"
        for vname, tot, exc in venue_rows
        if tot >= 20 and (exc / tot) > 0.85
    ]
    summary = f"QIST scope gate: {total_in:,} in-scope, {total_out:,} excluded"
    if top_exc:
        summary += " (largest exclusions: " + ", ".join(top_exc) + ")"
    notes.append(summary)
    if high_drop:
        notes.append("High broad-scope exclusion (>85%): " + ", ".join(high_drop))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--allow-shrink", action="store_true", help="accept a build with far fewer papers than the live one")
    args = ap.parse_args()

    scope = load_scope()
    tmp_path = serve_tmp_path()
    failures, notes = [], []
    serve = None
    try:
        with open_readonly(STAGING_DB_PATH) as staging:
            check_shards(staging, scope, failures, notes)
            serve = check_serve(tmp_path, failures)
            check_default_summaries(failures)
            check_shrink(serve, args.allow_shrink, failures, notes)
            if serve is not None and "paper_facts" in {r[0] for r in serve.execute("SELECT name FROM sqlite_master")}:
                report_years(year_table(staging, tmp_path), notes)
            check_duplicates(staging, notes)
            check_paper_scope(staging, serve, scope, failures, notes)
            check_data_quality(staging, serve, scope, failures, notes)
            check_credit_conservation(serve, failures, notes)
            check_referential_integrity(serve, failures, notes)
            check_summary_parity(serve, failures, notes)
            check_embedding_health(serve, failures, notes)
            notes.extend(hand_inputs.unmatched(staging))
            check_suppressions(staging, serve, failures, notes)
    finally:
        if serve is not None:
            serve.close()

    for note in notes:
        logger.info(note)
    for failure in failures:
        logger.error(f"FAIL: {failure}")
    if failures:
        logger.error(f"{len(failures)} check(s) failed; serve.db is unchanged.")
        return 1
    logger.info("All checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
