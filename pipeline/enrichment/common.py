"""What the enrichment sources share: the per-paper fetch loop, the writer for OpenAlex records (used by the import as
well), and the backfill of printed author names, affiliations and ORCIDs from another source's author list."""
from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Callable, Iterable

from pipeline.clients import crossref_client
from pipeline.clients.cached_json_client import FetchResult
from pipeline.core.disambiguation import name_tokens, orcid_names_compatible
from pipeline.core.identifiers import clean_arxiv_id, short_id
from pipeline.core.placeholders import is_placeholder_name
from pipeline.stages.affiliations import MAX_AFFILIATIONS_PER_AUTHOR_PAPER

logger = logging.getLogger("enrich")

COMMIT_BATCH = 50


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run_per_paper(
    conn,
    todo: list,
    fetch: Callable[[object], FetchResult],
    store: Callable[[object, object, FetchResult, Counter], None],
    *,
    progress: Callable[[int, int, Counter], str] | None = None,
    progress_every: int = 200,
    delay: float = 0.0,
    on_error: Callable[[object, object, FetchResult, Counter], None] | None = None,
) -> Counter:
    """The loop every source that asks about one paper at a time shares.

    For each item, fetch(item) returns a FetchResult. A settled answer (found or not found) goes to store(conn, item,
    result, totals), which writes it and stamps the row; a transient failure is counted under "errors" and left
    unstamped, so the next run asks again (on_error may record it). Commits every COMMIT_BATCH answers, logs
    progress(i, total, totals) every progress_every items, and waits delay seconds between requests.
    """
    totals: Counter = Counter()
    pending = 0
    for i, item in enumerate(todo, 1):
        res = fetch(item)
        if res.is_terminal:
            store(conn, item, res, totals)
        else:
            totals["errors"] += 1
            if on_error is not None:
                on_error(conn, item, res, totals)
        pending += 1
        if pending >= COMMIT_BATCH:
            conn.commit()
            pending = 0
        if progress is not None and (i % progress_every == 0 or i == len(todo)):
            logger.info(progress(i, len(todo), totals))
        if delay and i < len(todo):
            time.sleep(delay)
    if pending:
        conn.commit()
    return totals


# ── OpenAlex records ─────────────────────────────────────────────────────────────────────────────────────────────────

def rebuild_abstract(inv: dict | None) -> str | None:
    if not inv:
        return None
    words = sorted((i, w) for w, idx in inv.items() for i in idx)
    text = " ".join(w for _, w in words).strip()
    return text or None


def find_arxiv_id(work: dict) -> str | None:
    for loc in work.get("locations") or []:
        for url in (loc.get("landing_page_url"), loc.get("pdf_url")):
            if url and "arxiv.org/" in url.lower():
                aid = clean_arxiv_id(url)
                if aid:
                    return aid
    doi = work.get("doi") or ""
    if "10.48550/arxiv." in doi.lower():
        return clean_arxiv_id(doi)
    return None


def extract_openalex_grants(raw_grants: list | None) -> str | None:
    if not isinstance(raw_grants, list):
        return None
    pairs: set[tuple[str, str]] = set()
    for g in raw_grants:
        if not isinstance(g, dict):
            continue
        aw = re.sub(r"\s+", " ", str(g.get("funder_award_id") or g.get("award_id") or "")).strip()
        if not aw:
            continue
        funder = short_id(g.get("funder_id") or g.get("funder")) or re.sub(r"\s+", " ", str(g.get("funder_display_name") or "")).strip()
        pairs.add((funder, aw))
    if not pairs:
        return None
    return json.dumps([[f, a] for f, a in sorted(pairs)], ensure_ascii=False, separators=(",", ":"))


def openalex_row(work: dict) -> tuple:
    keywords = [[k.get("display_name"), round(k.get("score") or 0, 4)] for k in work.get("keywords") or []]
    concepts = [[short_id(c.get("id")), c.get("display_name"), c.get("level"), round(c.get("score") or 0, 4)]
                for c in work.get("concepts") or []]
    topics = [{
        "id": short_id(t.get("id")),
        "name": t.get("display_name"),
        "score": round(t.get("score") or 0, 4),
        "subfield": (t.get("subfield") or {}).get("display_name"),
        "field": (t.get("field") or {}).get("display_name"),
        "domain": (t.get("domain") or {}).get("display_name"),
    } for t in work.get("topics") or []]
    retracted = None if "is_retracted" not in work else int(bool(work.get("is_retracted")))
    raw_refs = work.get("referenced_works")
    refs_json = (
        json.dumps([short_id(r) for r in raw_refs if short_id(r)], separators=(",", ":"))
        if isinstance(raw_refs, list)
        else None
    )
    grants_json = extract_openalex_grants(work.get("awards") or work.get("grants"))
    return (rebuild_abstract(work.get("abstract_inverted_index")), json.dumps(keywords), json.dumps(concepts),
            json.dumps(topics), find_arxiv_id(work), work.get("type"), work.get("type_crossref"), retracted,
            refs_json, grants_json)


def save_openalex(conn, paper_id: str, work: dict | None):
    """Store what OpenAlex returned for a paper in paper_text (or that it returned nothing)."""
    if work is None:
        conn.execute("""INSERT INTO paper_text (paper_id, openalex_status, openalex_fetched_at) VALUES (?, 'missing', ?)
                        ON CONFLICT(paper_id) DO UPDATE SET openalex_status='missing', openalex_fetched_at=excluded.openalex_fetched_at""",
                     (paper_id, now()))
        return
    abstract, kw, co, tp, arxiv_id, wtype, wtype_cr, retracted, refs_json, grants_json = openalex_row(work)
    conn.execute("""INSERT INTO paper_text (paper_id, abstract_openalex, keywords, concepts, topics_detail, arxiv_id,
                                            work_type, work_type_crossref, is_retracted, referenced_works, grants,
                                            openalex_status, openalex_fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ok', ?)
                    ON CONFLICT(paper_id) DO UPDATE SET
                      abstract_openalex=excluded.abstract_openalex, keywords=excluded.keywords,
                      concepts=excluded.concepts, topics_detail=excluded.topics_detail,
                      arxiv_id=COALESCE(excluded.arxiv_id, paper_text.arxiv_id),
                      work_type=excluded.work_type,
                      work_type_crossref=excluded.work_type_crossref,
                      is_retracted=COALESCE(excluded.is_retracted, paper_text.is_retracted),
                      referenced_works=COALESCE(excluded.referenced_works, paper_text.referenced_works),
                      grants=COALESCE(excluded.grants, paper_text.grants),
                      openalex_status='ok',
                      openalex_fetched_at=excluded.openalex_fetched_at""",
                 (paper_id, abstract, kw, co, tp, arxiv_id, wtype, wtype_cr, retracted, refs_json, grants_json, now()))


# ── Author backfill ──────────────────────────────────────────────────────────────────────────────────────────────────

def _ext_author_surname(ext: dict) -> str:
    toks = name_tokens(ext.get("family") or ext.get("name"))
    return toks[-1] if toks else ""


def _ext_author_first_initial(ext: dict) -> str | None:
    toks = name_tokens(ext.get("given") or ext.get("name"))
    return toks[0][0] if toks else None


def backfill_paper_authors(conn, paper_id: str, ext_authors: Iterable[dict]) -> dict[str, int]:
    """Safely backfill missing raw_affiliation_strings, clean_affiliation_strings (for oversized >15-inst rows),
    clean_affiliation_rors (direct CC0 ROR IDs), raw_author_name, and ORCID from another source's author list.

    Matches by ORCID / unique surname first, then uses guarded positional alignment (``author_order``)
    when ``len(staging_authors) == len(ext_authors)`` and neighboring non-placeholder surnames agree.
    """
    ext_authors = list(ext_authors)
    stats = {"affils": 0, "exploded_affils": 0, "affil_rors": 0, "names": 0, "orcids": 0}
    if not ext_authors:
        return stats
    rows = conn.execute("""
        SELECT a.author_id, COALESCE(a.raw_author_name, au.name), au.name, au.orcid,
               COUNT(DISTINCT a.openalex_institution_id) as n_inst,
               MAX(a.raw_affiliation_strings IS NOT NULL) as has_raw,
               MAX(a.raw_author_name IS NOT NULL) as has_raw_name,
               MIN(a.author_order) as author_order
        FROM authorships a JOIN authors au USING (author_id)
        WHERE a.paper_id = ?
        GROUP BY a.author_id
    """, (paper_id,)).fetchall()

    # Pass 1: exact ORCID or unique surname+initial match.
    ext_index_by_obj = {id(e): idx for idx, e in enumerate(ext_authors)}
    matched_by_aid: dict[str, dict] = {}
    claimed_ext_indices: set[int] = set()
    for author_id, match_name, _disp_name, orcid, _n_inst, _has_raw, _has_raw_name, _pos in rows:
        m = crossref_client.match_author_to_authorship(match_name, orcid, ext_authors)
        if m is not None:
            matched_by_aid[author_id] = m
            idx = ext_index_by_obj.get(id(m))
            if idx is not None:
                claimed_ext_indices.add(idx)

    # Pass 2: guarded positional alignment when author_order spans 0..N-1 matching ext_authors length.
    pos_map: dict[int, tuple] = {}
    for row in rows:
        pos = row[7]
        if isinstance(pos, int) and 0 <= pos < len(ext_authors) and pos not in pos_map:
            pos_map[pos] = row
    if len(rows) == len(ext_authors) and len(pos_map) == len(ext_authors) and len(matched_by_aid) < len(rows):
        agreed_positions: set[int] = set()
        checked_positions: set[int] = set()
        for pos, row in pos_map.items():
            mname = (row[1] or "").strip()
            if not mname or is_placeholder_name(mname):
                continue
            st_toks = name_tokens(mname)
            ext_sur = _ext_author_surname(ext_authors[pos])
            if st_toks and ext_sur:
                checked_positions.add(pos)
                if st_toks[-1] == ext_sur:
                    agreed_positions.add(pos)
        min_checked = 1 if len(rows) == 2 else 2
        if len(checked_positions) >= min_checked and len(agreed_positions) / len(checked_positions) >= 0.75:
            for pos, row in pos_map.items():
                author_id, match_name = row[0], (row[1] or "").strip()
                if author_id in matched_by_aid or pos in claimed_ext_indices:
                    continue
                adj_checked = [p for p in (pos - 1, pos + 1) if p in checked_positions]
                if adj_checked and not any(p in agreed_positions for p in adj_checked):
                    continue
                if not adj_checked and len(agreed_positions) < 2:
                    continue
                cand = ext_authors[pos]
                cand_name = (cand.get("name") or "").strip()
                if not match_name or is_placeholder_name(match_name):
                    if cand_name and not is_placeholder_name(cand_name):
                        matched_by_aid[author_id] = cand
                        claimed_ext_indices.add(pos)
                else:
                    st_toks = name_tokens(match_name)
                    ext_sur = _ext_author_surname(cand)
                    if st_toks and ext_sur and st_toks[-1] == ext_sur:
                        st_init = st_toks[0][0] if len(st_toks) > 1 else None
                        ext_init = _ext_author_first_initial(cand)
                        if not (st_init and ext_init and st_init != ext_init):
                            matched_by_aid[author_id] = cand
                            claimed_ext_indices.add(pos)

    for author_id, _match_name, disp_name, orcid, n_inst, has_raw, _has_raw_name, _pos in rows:
        matched = matched_by_aid.get(author_id)
        if not matched:
            continue
        affs = matched.get("affiliations") or []
        if affs:
            strings_json = json.dumps(affs, ensure_ascii=False)
            if n_inst == 0 and not has_raw:
                conn.execute(
                    """UPDATE authorships
                       SET raw_affiliation_strings = ?,
                           raw_affiliation_string = COALESCE(raw_affiliation_string, ?)
                       WHERE paper_id = ? AND author_id = ? AND raw_affiliation_strings IS NULL""",
                    (strings_json, affs[0] if len(affs) == 1 else None, paper_id, author_id),
                )
                stats["affils"] += 1
            elif n_inst > MAX_AFFILIATIONS_PER_AUTHOR_PAPER:
                conn.execute(
                    """UPDATE authorships
                       SET clean_affiliation_strings = COALESCE(clean_affiliation_strings, ?)
                       WHERE paper_id = ? AND author_id = ?""",
                    (strings_json, paper_id, author_id),
                )
                stats["exploded_affils"] += 1
        affil_rors = matched.get("affil_rors") or []
        if affil_rors:
            cur = conn.execute(
                """UPDATE authorships
                   SET clean_affiliation_rors = COALESCE(clean_affiliation_rors, ?)
                   WHERE paper_id = ? AND author_id = ? AND clean_affiliation_rors IS NULL""",
                (json.dumps(affil_rors), paper_id, author_id),
            )
            if cur.rowcount:
                stats["affil_rors"] += 1
        ext_name = matched.get("name")
        if ext_name and not is_placeholder_name(ext_name):
            raw_rows = conn.execute(
                "SELECT rowid, raw_author_name FROM authorships WHERE paper_id = ? AND author_id = ?",
                (paper_id, author_id),
            ).fetchall()
            to_upd = [
                (ext_name, rid)
                for rid, existing_raw in raw_rows
                if not existing_raw or not str(existing_raw).strip() or is_placeholder_name(existing_raw)
            ]
            if to_upd:
                conn.executemany("UPDATE authorships SET raw_author_name = ? WHERE rowid = ?", to_upd)
                stats["names"] += 1
        ext_orcid = matched.get("orcid")
        if ext_orcid and not orcid:
            # Guard global authors.orcid backfill against name mismatch or conflated multi-person OpenAlex IDs.
            name_ok = (
                not ext_name
                or not disp_name
                or is_placeholder_name(disp_name)
                or orcid_names_compatible(disp_name, ext_name)
            )
            if name_ok and ext_name:
                other_names = [
                    r[0]
                    for r in conn.execute(
                        "SELECT DISTINCT raw_author_name FROM authorships WHERE author_id = ? AND paper_id <> ? AND raw_author_name IS NOT NULL",
                        (author_id, paper_id),
                    )
                    if r[0] and not is_placeholder_name(r[0])
                ]
                if any(not orcid_names_compatible(other, ext_name) for other in other_names):
                    name_ok = False
            if name_ok:
                cur = conn.execute(
                    "UPDATE authors SET orcid = ? WHERE author_id = ? AND (orcid IS NULL OR orcid = '')",
                    (ext_orcid, author_id),
                )
                if cur.rowcount:
                    stats["orcids"] += 1
    return stats
