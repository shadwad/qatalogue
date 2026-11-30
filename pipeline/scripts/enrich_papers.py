#!/usr/bin/env python3
"""Enrich staged papers with text, subject metadata, article types and CC0 gap-filling records, one source after another.

  openalex       abstract, keywords, concepts, topics, arXiv link, work type, retraction flag, for papers the
                 import did not store them for (and a DOI lookup for papers OpenAlex no longer finds by id).
  arxiv          abstract and categories for linked arXiv ids, verified by <arxiv:doi>, title similarity, or
                 author-surname overlap + title similarity. Reads the offline OAI index first (`make offline-data`).
                 Runs first, so the gap-fillers below skip papers arXiv already gives an abstract, and again at the
                 end for the arXiv ids they find.
  datacite       canonical publisher DOIs and arXiv ids for repository DOIs.
  openaire       the same from the OpenAIRE Graph, for gap papers DataCite did not resolve.
  crossref       CC0 affiliations, names, ORCIDs, abstracts (indexed only, never served), grants and retraction
                 notices for papers with missing affiliations, 'Anonymous' authors, oversized (>15) institution lists,
                 or no abstract.
  inspire        CC0 physics fallback for APS/Quantum/IOP/Nature/SciPost/CMP papers still missing affiliations, arXiv
                 links or abstracts.
  orcid          names for 'Anonymous' and non-Latin authors with ORCIDs, initials-only authors (opt out with
                 --no-expand-initials), and the full record of ORCIDs shared by incompatible names.
  arxiv-reverse  looks up arXiv records by DOI and title (offline index, then the arXiv API) for papers with no arXiv
                 link that lack an abstract or affiliations; each paper is checked once (opt out with --no-reverse-arxiv).
  aps, nature, europepmc, pubmed
                 publisher article types (pipeline/enrichment/article_types.py).

Resumable: each source stamps what it fetched, so a rerun asks only about new papers and failed lookups.
  --refresh            ask every selected source again about every paper it covers
  --recheck-mismatches re-verify previously rejected arXiv title mismatches with DOI/author checks
  --only SOURCE        run one source
  --no-openaire / --no-expand-initials / --no-reverse-arxiv   leave that source (or part) out
  --journals open|gap|all   APS journals to ask about (default: gap)
  --limit N            process at most N records per source (for testing)
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import time
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from collections import defaultdict

from pipeline.clients import (
    arxiv_oai_client,
    crossref_client,
    datacite_client,
    inspire_client,
    openaire_client,
    orcid_client,
)
from pipeline.clients.http_retry import RetriesExhausted, request
from pipeline.clients.openalex_client import OpenAlexClient
from pipeline.core.api_config import get_email
from pipeline.core.disambiguation import given_names, is_initials, name_tokens, orcid_names_compatible
from pipeline.core.identifiers import normalize_doi, short_id
from pipeline.core.logger import setup_pipeline_logger
from pipeline.core.placeholders import is_placeholder_name
from pipeline.core.scope import load_scope
from pipeline.core.text import surname_key, title_key
from pipeline.db.connection import init_cache_db, init_db, init_reference_db, open_staging
from pipeline.enrichment import article_types
from pipeline.enrichment.common import backfill_paper_authors, now, run_per_paper, save_openalex
from pipeline.stages.affiliations import MAX_AFFILIATIONS_PER_AUTHOR_PAPER

logger = setup_pipeline_logger("enrich", "enrich.log")

OA_SELECT = "id,doi,type,type_crossref,is_retracted,abstract_inverted_index,keywords,concepts,topics,locations,ids,referenced_works,awards"
OA_BATCH = 50
ARXIV_BATCH = 100
ARXIV_DELAY = 3.1          # arXiv API terms: no more than one request every 3 seconds
ARXIV_TITLE_MIN = 0.6      # direct title similarity threshold
ARXIV_AUTHOR_TITLE_MIN = 0.35  # lower title threshold when >=50% Dice author-surname overlap holds
ARXIV_VALID = re.compile(r"^(\d{4}\.\d{4,5}|[a-z\-]+(\.[a-z\-]+)?/\d{7})$", re.I)
NS = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
_NON_LATIN_RE = re.compile(r"[Ѐ-ӿ぀-ヿ一-鿿가-힯]")
_TITLE_STOPWORDS = frozenset({
    "a", "an", "and", "as", "at", "by", "for", "from", "in", "into",
    "of", "on", "or", "the", "to", "using", "via", "with",
})
# A paper is looked up by its resolved publisher DOI when it is a repository copy, else by its own.
_DOI = "LOWER(COALESCE(NULLIF(TRIM(t.canonical_doi), ''), p.doi))"
# No source has given the paper an abstract yet; no author row has an institution or a printed affiliation.
_NO_ABSTRACT = ("t.abstract_openalex IS NULL AND t.arxiv_abstract IS NULL AND t.abstract_crossref IS NULL "
                "AND t.abstract_fallback IS NULL")
_NO_AFFILIATION = ("EXISTS (SELECT 1 FROM authorships a WHERE a.paper_id = p.paper_id "
                   "AND a.openalex_institution_id IS NULL AND a.raw_affiliation_strings IS NULL)")


def fetch_page(oa: OpenAlexClient, url: str) -> list[dict]:
    """One request (an id-filtered batch fits on one page). The client retries rate limits, server errors, dropped
    connections and truncated responses, and raises once the retries run out."""
    return (oa.get_json(url) or {}).get("results", [])


def _openalex_doi_key(work: dict) -> str:
    return (work.get("doi") or "").lower().split("doi.org/")[-1]


def enrich_openalex(refresh: bool, limit: int | None):
    with open_staging() as conn:
        where = "" if refresh else "WHERE t.openalex_fetched_at IS NULL"
        todo = [r[0] for r in conn.execute(f"SELECT p.paper_id FROM papers p LEFT JOIN paper_text t USING (paper_id) {where}")]
        if limit is not None:
            todo = todo[:limit]
        logger.info(f"OpenAlex: {len(todo)} papers to fetch")
        oa = OpenAlexClient()
        if todo:
            t0, done, missing = time.time(), 0, []
            for b in range(0, len(todo), OA_BATCH):
                chunk = todo[b:b + OA_BATCH]
                url = f"{oa.base_url}/works?filter=openalex_id:{'|'.join(chunk)}&per-page={OA_BATCH}&select={OA_SELECT}"
                try:
                    got = {short_id(w.get("id")): w for w in fetch_page(oa, url)}
                except (urllib.error.HTTPError, RetriesExhausted, ValueError) as e:  # leave the batch unfetched; a rerun retries it
                    logger.warning(f"  batch {b} failed ({e}); rerun to retry")
                    continue
                with conn:
                    for pid in chunk:
                        if pid in got:
                            save_openalex(conn, pid, got[pid])
                        else:
                            missing.append(pid)
                done += len(chunk)
                if (b // OA_BATCH) % 50 == 0:
                    rate = done / max(time.time() - t0, 1e-6)
                    logger.info(f"  {done}/{len(todo)}  ({rate:.0f}/s, ~{(len(todo) - done) / max(rate, 1e-6) / 60:.0f} min left)")

            # Works merged into another id are not returned by the id filter; the single-work endpoint follows the redirect.
            if missing:
                logger.info(f"OpenAlex: {len(missing)} not returned in batches (likely merged ids); fetching one by one")
            recovered = 0
            for pid in missing:
                try:
                    work = oa.get_json(f"{oa.base_url}/works/{pid}?select={OA_SELECT}")
                except (urllib.error.HTTPError, RetriesExhausted, ValueError) as e:
                    logger.warning(f"  single work {pid} failed ({e}); rerun to retry")
                    continue
                with conn:
                    save_openalex(conn, pid, work)
                recovered += work is not None
            if missing:
                logger.info(f"  recovered {recovered}/{len(missing)}")

        # Some recent works get re-numbered by OpenAlex with no redirect (old id returns 404).
        # Look those up by DOI instead; runs every time so earlier misses get another chance.
        lost = conn.execute("""SELECT t.paper_id, LOWER(p.doi) FROM paper_text t JOIN papers p USING (paper_id)
                               WHERE t.openalex_status = 'missing' AND p.doi IS NOT NULL AND p.doi <> ''""").fetchall()
        if lost:
            logger.info(f"OpenAlex: looking up {len(lost)} unfound papers by DOI")
            found = 0
            for b in range(0, len(lost), OA_BATCH):
                chunk = lost[b:b + OA_BATCH]
                dois = "|".join(urllib.parse.quote(d, safe="/:") for _, d in chunk)
                url = f"{oa.base_url}/works?filter=doi:{dois}&per-page={OA_BATCH}&select={OA_SELECT}"
                try:
                    by_doi = {_openalex_doi_key(w): w for w in fetch_page(oa, url)}
                except (urllib.error.HTTPError, RetriesExhausted, ValueError) as e:
                    logger.warning(f"  DOI batch {b} failed ({e}); rerun to retry")
                    continue
                with conn:
                    for pid, doi in chunk:
                        if doi in by_doi:
                            save_openalex(conn, pid, by_doi[doi])
                            found += 1
            logger.info(f"  found {found}/{len(lost)} by DOI")


# ── arXiv ────────────────────────────────────────────────────────────────────────────────────────────────────────────

def parse_arxiv_feed(xml_bytes: bytes) -> dict:
    out = {}
    for e in ET.fromstring(xml_bytes).findall("a:entry", NS):
        eid = (e.findtext("a:id", "", NS) or "").split("/abs/")[-1]
        base = re.sub(r"v\d+$", "", eid)
        if not base:
            continue
        prim = e.find("arxiv:primary_category", NS)
        primary = prim.get("term") if prim is not None else None
        cats = [c.get("term") for c in e.findall("a:category", NS) if c.get("term")]
        if primary:
            cats = [primary] + [c for c in cats if c != primary]
        raw_doi = (e.findtext("arxiv:doi", "", NS) or "").strip()
        authors = [" ".join((a.findtext("a:name", "", NS) or "").split()) for a in e.findall("a:author", NS)]
        out[base.lower()] = {
            "id": base,
            "title": " ".join((e.findtext("a:title", "", NS) or "").split()),
            "abstract": " ".join((e.findtext("a:summary", "", NS) or "").split()),
            "primary": primary,
            "cats": cats,
            "doi": normalize_doi(raw_doi) or None,
            "authors": [a for a in authors if a],
        }
    return out


def _title_similarity(t1: str | None, t2: str | None) -> float:
    n1, n2 = title_key(t1), title_key(t2)
    if not n1 or not n2:
        return 0.0
    seq = difflib.SequenceMatcher(None, n1, n2).ratio()
    w1_all, w2_all = set(n1.split()), set(n2.split())
    w1 = w1_all - _TITLE_STOPWORDS or w1_all
    w2 = w2_all - _TITLE_STOPWORDS or w2_all
    tok = len(w1 & w2) / len(w1 | w2) if (w1 and w2) else 0.0
    return max(seq, tok)


def verify_arxiv_match(
    paper_title: str | None,
    paper_doi: str | None,
    paper_author_surnames: set[str],
    rec: dict,
) -> tuple[bool, float, str]:
    """Verify whether an arXiv feed entry matches a staged paper.

    Accepts on:
      1. exact normalized DOI match from ``<arxiv:doi>``,
      2. title similarity (max of SequenceMatcher and content-word Jaccard) >= ``ARXIV_TITLE_MIN`` (0.6), or
      3. author surname Dice overlap ``2*|A∩B|/(|A|+|B|) >= 0.5`` (and at least 2 shared surnames when
         either author list has >=3 surnames) combined with title similarity >= ``ARXIV_AUTHOR_TITLE_MIN`` (0.35).
    """
    sim = _title_similarity(paper_title, rec.get("title"))
    pdoi = normalize_doi(paper_doi)
    rdoi = normalize_doi(rec.get("doi"))
    if pdoi and rdoi and pdoi == rdoi:
        return True, sim, "doi"
    if sim >= ARXIV_TITLE_MIN:
        return True, sim, "title"
    rec_surnames = {s for a in (rec.get("authors") or []) if (s := surname_key(a))}
    if paper_author_surnames and rec_surnames and sim >= ARXIV_AUTHOR_TITLE_MIN:
        shared = len(paper_author_surnames & rec_surnames)
        dice = (2.0 * shared) / (len(paper_author_surnames) + len(rec_surnames))
        min_shared = 2 if max(len(paper_author_surnames), len(rec_surnames)) >= 3 else 1
        if shared >= min_shared and dice >= 0.5:
            return True, sim, "authors+title"
    return False, sim, "mismatch"


def _paper_surnames(conn, paper_ids: list[str]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = defaultdict(set)
    for i in range(0, len(paper_ids), 500):
        chunk = paper_ids[i:i + 500]
        marks = ",".join("?" * len(chunk))
        for pid, raw_name, disp_name in conn.execute(
            f"""SELECT a.paper_id, a.raw_author_name, au.name
                FROM authorships a JOIN authors au USING (author_id)
                WHERE a.paper_id IN ({marks})""",
            chunk,
        ):
            s = surname_key(raw_name) or surname_key(disp_name)
            if s:
                out[pid].add(s)
    return out


def _arxiv_headers() -> dict:
    return {"User-Agent": f"Qatalogue (mailto:{get_email()})"}


def _store_arxiv(conn, pid: str, rec: dict | None, sim: float | None, status: str, *, arxiv_id: str | None = None):
    keep = status == "ok"
    conn.execute("""UPDATE paper_text SET arxiv_id = COALESCE(?, arxiv_id), arxiv_title=?, arxiv_abstract=?,
                      arxiv_primary=?, arxiv_categories=?, arxiv_title_match=?, arxiv_status=?, arxiv_fetched_at=?
                    WHERE paper_id=?""",
                 (arxiv_id,
                  rec["title"] if rec else None,
                  rec["abstract"] if keep else None,
                  rec["primary"] if keep else None,
                  json.dumps(rec["cats"]) if keep else None,
                  None if sim is None else round(sim, 3), status, now(), pid))


def enrich_arxiv(refresh: bool, limit: int | None, *, recheck_mismatches: bool = False):
    with open_staging() as conn:
        if refresh:
            where = ""
        elif recheck_mismatches:
            where = "AND (t.arxiv_fetched_at IS NULL OR t.arxiv_status = 'mismatch')"
        else:
            where = "AND t.arxiv_fetched_at IS NULL"
        todo = conn.execute(f"""SELECT t.paper_id, t.arxiv_id, p.title,
                                       COALESCE(NULLIF(TRIM(t.canonical_doi), ''), p.doi)
                                FROM paper_text t JOIN papers p USING (paper_id)
                                WHERE t.arxiv_id IS NOT NULL {where}""").fetchall()
        if limit is not None:
            todo = todo[:limit]
        logger.info(f"arXiv: {len(todo)} papers to fetch")
        if not todo:
            return
        surnames_by_paper = _paper_surnames(conn, [r[0] for r in todo])
        counts = {"ok": 0, "mismatch": 0, "missing": 0, "doi": 0, "authors+title": 0, "offline": 0}
        local_map = (
            arxiv_oai_client.lookup_by_ids(r[1] for r in todo if ARXIV_VALID.match(r[1]))
            if arxiv_oai_client.has_arxiv_dump()
            else {}
        )
        remote_todo = []
        with conn:
            for pid, aid, title, doi in todo:
                rec = local_map.get(aid.lower())
                if rec is None:
                    remote_todo.append((pid, aid, title, doi))
                    continue
                ok, sim, why = verify_arxiv_match(title, doi, surnames_by_paper.get(pid, set()), rec)
                status = "ok" if ok else "mismatch"
                if why in ("doi", "authors+title"):
                    counts[why] += 1
                counts[status] += 1
                counts["offline"] += 1
                _store_arxiv(conn, pid, rec, sim, status)
        logger.info(f"arXiv: resolved {counts['offline']:,}/{len(todo):,} from the offline index; "
                    f"{len(remote_todo):,} left for the arXiv API "
                    f"(~{len(remote_todo) / ARXIV_BATCH * ARXIV_DELAY / 60:.0f} min at its rate limit)")

        t0 = time.time()
        for b in range(0, len(remote_todo), ARXIV_BATCH):
            chunk = remote_todo[b:b + ARXIV_BATCH]
            ids = sorted({r[1] for r in chunk if ARXIV_VALID.match(r[1])})
            url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode({"id_list": ",".join(ids), "max_results": len(ids)})
            feed = {}   # malformed ids are never sent (one would fail the whole batch)
            if ids:
                try:
                    feed = request(url, headers=_arxiv_headers(), timeout=90, attempts=5,
                                   backoff=lambda attempt: 5 * (attempt + 1),
                                   parse=parse_arxiv_feed, parse_errors=(ET.ParseError, ValueError))
                except (urllib.error.HTTPError, RetriesExhausted) as e:
                    logger.debug(f"  arXiv: {e}")
                    feed = None
            if feed is None:
                logger.warning(f"  batch {b} failed; rerun to retry")
                time.sleep(ARXIV_DELAY)
                continue
            with conn:
                for pid, aid, title, doi in chunk:
                    rec = feed.get(aid.lower())
                    if not rec:
                        status, sim, why = "missing", None, "missing"
                    else:
                        ok, sim, why = verify_arxiv_match(title, doi, surnames_by_paper.get(pid, set()), rec)
                        status = "ok" if ok else "mismatch"
                        if why in ("doi", "authors+title"):
                            counts[why] += 1
                    counts[status] += 1
                    _store_arxiv(conn, pid, rec, sim, status)
            done = b + len(chunk)
            if (b // ARXIV_BATCH) % 20 == 0:
                rate = done / max(time.time() - t0, 1e-6)
                logger.info(f"  {done}/{len(remote_todo)}  ~{(len(remote_todo) - done) / max(rate, 1e-6) / 60:.0f} min left")
            time.sleep(ARXIV_DELAY)
        logger.info(
            f"arXiv: verified {counts['ok']} (incl. {counts['offline']} offline, {counts['doi']} by DOI, "
            f"{counts['authors+title']} by authors+title), title mismatch {counts['mismatch']}, not found {counts['missing']}"
        )


def enrich_arxiv_reverse(refresh: bool, limit: int | None):
    """Reverse arXiv lookup by DOI/exact title (offline index first, then the arXiv API) for gap papers without an
    arXiv link. Each paper is checked once (arxiv_reverse_checked_at), found or not."""
    with open_staging() as conn:
        checked = "" if refresh else "AND t.arxiv_reverse_checked_at IS NULL"
        todo = conn.execute(f"""
            SELECT p.paper_id, p.title, COALESCE(NULLIF(TRIM(t.canonical_doi), ''), p.doi)
            FROM papers p
            JOIN paper_text t USING (paper_id)
            WHERE t.arxiv_id IS NULL {checked}
              AND p.title IS NOT NULL AND LENGTH(p.title) >= 20
              AND (
                  (t.abstract_openalex IS NULL AND t.arxiv_abstract IS NULL)
                  OR NOT EXISTS (
                      SELECT 1 FROM authorships a WHERE a.paper_id = p.paper_id AND a.openalex_institution_id IS NOT NULL
                  )
              )
            ORDER BY p.year DESC, p.paper_id
        """).fetchall()
        if limit is not None:
            todo = todo[:limit]
        logger.info(f"arXiv reverse lookup: {len(todo)} gap papers to check")
        if not todo:
            return
        surnames_by_paper = _paper_surnames(conn, [r[0] for r in todo])
        has_dump = arxiv_oai_client.has_arxiv_dump()
        found = offline_found = 0
        for i, (pid, title, doi) in enumerate(todo, 1):
            local_cands: list[dict] = []
            if has_dump:
                if doi:
                    local_cands.extend(arxiv_oai_client.lookup_by_doi(doi))
                local_cands.extend(arxiv_oai_client.lookup_by_norm_title(title))
            best = None
            for rec in local_cands:
                ok, sim, _why = verify_arxiv_match(title, doi, surnames_by_paper.get(pid, set()), rec)
                if ok and (best is None or sim > best[0]):
                    best = (sim, rec["id"], rec)
            if best is None:
                clean = title_key(title)
                if len(clean.split()) >= 4:
                    url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode({
                        "search_query": f'ti:"{clean}"',
                        "max_results": 3,
                    })
                    try:
                        feed = request(url, headers=_arxiv_headers(), timeout=60, attempts=4,
                                       backoff=lambda a: 5 * (a + 1),
                                       parse=parse_arxiv_feed, parse_errors=(ET.ParseError, ValueError))
                    except (urllib.error.HTTPError, RetriesExhausted):
                        time.sleep(ARXIV_DELAY)
                        continue  # left unchecked: the next run asks again
                    for aid, rec in feed.items():
                        ok, sim, _why = verify_arxiv_match(title, doi, surnames_by_paper.get(pid, set()), rec)
                        if ok and (best is None or sim > best[0]):
                            best = (sim, aid, rec)
                    time.sleep(ARXIV_DELAY)
            else:
                offline_found += 1
            with conn:
                if best:
                    sim, _aid, rec = best
                    _store_arxiv(conn, pid, rec, sim, "ok", arxiv_id=rec["id"])
                    found += 1
                conn.execute("UPDATE paper_text SET arxiv_reverse_checked_at = ? WHERE paper_id = ?", (now(), pid))
            if i % 50 == 0:
                logger.info(f"  reverse arXiv: {i}/{len(todo)} checked, {found} matched ({offline_found} offline)")
        logger.info(f"arXiv reverse lookup: matched {found}/{len(todo)} ({offline_found} offline)")


# ── Crossref, INSPIRE-HEP, DataCite, OpenAIRE ────────────────────────────────────────────────────────────────────────

def _add_backfill(totals, stats: dict[str, int]) -> None:
    for k, v in stats.items():
        totals[k] += v


def enrich_crossref(refresh: bool, limit: int | None, *, client: crossref_client.CrossrefClient | None = None):
    """Targeted CC0 Crossref fallback for papers with missing affiliations, 'Anonymous' authors,
    oversized (>15) institution rows, or missing abstracts (abstracts are build-time indexed only)."""
    with open_staging() as conn:
        skip = "" if refresh else "AND t.crossref_fetched_at IS NULL"
        todo = conn.execute(f"""
            SELECT p.paper_id, {_DOI}
            FROM papers p
            LEFT JOIN paper_text t USING (paper_id)
            WHERE {_DOI} IS NOT NULL AND TRIM({_DOI}) <> ''
              {skip}
              AND (
                  {_NO_AFFILIATION}
                  OR EXISTS (
                      SELECT 1 FROM authorships a JOIN authors au USING (author_id)
                      WHERE a.paper_id = p.paper_id
                        AND LOWER(TRIM(COALESCE(au.name, ''))) = 'anonymous'
                        AND (a.raw_author_name IS NULL OR LOWER(TRIM(a.raw_author_name)) IN ('', 'anonymous'))
                  )
                  OR EXISTS (
                      SELECT 1 FROM authorships a
                      WHERE a.paper_id = p.paper_id AND a.openalex_institution_id IS NOT NULL
                      GROUP BY a.author_id HAVING COUNT(DISTINCT a.openalex_institution_id) > ?
                  )
                  OR (t.abstract_openalex IS NULL AND t.arxiv_abstract IS NULL AND t.abstract_crossref IS NULL)
              )
            ORDER BY p.year DESC, p.paper_id
        """, (MAX_AFFILIATIONS_PER_AUTHOR_PAPER,)).fetchall()
        if limit is not None:
            todo = todo[:limit]
        logger.info(f"Crossref: {len(todo)} gap papers to fetch")
        if not todo:
            return
        cr = client or crossref_client.CrossrefClient()

        def store(conn, item, res, totals):
            pid, _doi = item
            msg = res.data
            if not msg:
                conn.execute("""INSERT INTO paper_text (paper_id, crossref_fetched_at) VALUES (?, ?)
                                ON CONFLICT(paper_id) DO UPDATE SET crossref_fetched_at = excluded.crossref_fetched_at""",
                             (pid, now()))
                return
            totals["found"] += 1
            abstract = crossref_client.extract_abstract(msg)
            retracted = 1 if crossref_client.extract_is_retracted(msg) else None
            is_erratum = 1 if crossref_client.extract_is_correction(msg) else None
            preprint_ax = crossref_client.extract_preprint_arxiv(msg)
            grants = crossref_client.extract_grants(msg)
            totals["abstracts"] += bool(abstract)
            totals["retracted"] += bool(retracted)
            totals["errata"] += bool(is_erratum)
            totals["preprints"] += bool(preprint_ax)
            totals["grants"] += bool(grants)
            conn.execute(
                """INSERT INTO paper_text (
                       paper_id, abstract_crossref, is_retracted, reference_count, arxiv_id, is_erratum_crossref, grants,
                       crossref_fetched_at
                   )
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(paper_id) DO UPDATE SET
                     abstract_crossref = COALESCE(excluded.abstract_crossref, paper_text.abstract_crossref),
                     is_retracted = CASE WHEN excluded.is_retracted = 1 THEN 1 ELSE paper_text.is_retracted END,
                     reference_count = COALESCE(excluded.reference_count, paper_text.reference_count),
                     arxiv_id = COALESCE(paper_text.arxiv_id, excluded.arxiv_id),
                     is_erratum_crossref = CASE WHEN excluded.is_erratum_crossref = 1 THEN 1
                                                ELSE paper_text.is_erratum_crossref END,
                     grants = COALESCE(paper_text.grants, excluded.grants),
                     crossref_fetched_at = excluded.crossref_fetched_at""",
                (pid, abstract, retracted, crossref_client.extract_reference_count(msg), preprint_ax, is_erratum,
                 json.dumps(grants, ensure_ascii=False, separators=(",", ":")) if grants else None, now()),
            )
            _add_backfill(totals, backfill_paper_authors(conn, pid, crossref_client.extract_authors(msg)))

        totals = run_per_paper(
            conn, todo, lambda item: cr.fetch_work_result(item[1], bypass_cache=refresh), store,
            progress=lambda i, n, t: (f"  Crossref: {i}/{n} (found={t['found']}, errors={t['errors']}, "
                                      f"affils={t['affils']}, oversized={t['exploded_affils']}, "
                                      f"rors={t['affil_rors']}, abstracts={t['abstracts']})"),
        )
        logger.info(
            f"Crossref: found {totals['found']}/{len(todo)} ({totals['errors']} transient error(s) left unstamped), "
            f"backfilled {totals['affils']} author affils (+{totals['exploded_affils']} oversized, "
            f"{totals['affil_rors']} direct RORs), {totals['names']} names, {totals['orcids']} ORCIDs, "
            f"{totals['abstracts']} abstracts, {totals['preprints']} arXiv preprints, {totals['grants']} grant lists, "
            f"{totals['retracted']} retracted, {totals['errata']} corrections"
        )


def enrich_inspire(refresh: bool, limit: int | None, *, client: inspire_client.InspireClient | None = None):
    """Targeted CC0 INSPIRE-HEP fallback for physics and mathematical-physics papers (APS, Quantum, IOP, Nature,
    SciPost, CMP) still missing affiliations, arXiv links, or abstracts after Crossref."""
    with open_staging() as conn:
        skip = "" if refresh else "AND t.inspire_fetched_at IS NULL"
        todo = conn.execute(f"""
            SELECT p.paper_id, {_DOI}
            FROM papers p
            LEFT JOIN paper_text t USING (paper_id)
            WHERE ({_DOI} LIKE '10.1103/%'
                   OR {_DOI} LIKE '10.22331/%'
                   OR {_DOI} LIKE '10.1088/%'
                   OR {_DOI} LIKE '10.21468/%'
                   OR {_DOI} LIKE '10.1007/s00220-%'
                   OR ({_DOI} LIKE '10.1038/%' AND {_DOI} NOT LIKE '10.1038/d41586-%'))
              {skip}
              AND (t.arxiv_id IS NULL OR ({_NO_ABSTRACT}) OR {_NO_AFFILIATION})
            ORDER BY p.year DESC, p.paper_id
        """).fetchall()
        if limit is not None:
            todo = todo[:limit]
        logger.info(f"INSPIRE-HEP: {len(todo)} physics gap papers to fetch")
        if not todo:
            return
        ic = client or inspire_client.InspireClient()

        def store(conn, item, res, totals):
            pid, _doi = item
            rec = res.data
            if not rec:
                conn.execute("""INSERT INTO paper_text (paper_id, inspire_fetched_at) VALUES (?, ?)
                                ON CONFLICT(paper_id) DO UPDATE SET inspire_fetched_at = excluded.inspire_fetched_at""",
                             (pid, now()))
                return
            totals["found"] += 1
            aid = inspire_client.extract_arxiv_id(rec)
            abstract = inspire_client.extract_abstract(rec)
            totals["arxiv"] += bool(aid)
            totals["abstracts"] += bool(abstract)
            conn.execute(
                """INSERT INTO paper_text (paper_id, arxiv_id, abstract_fallback, inspire_fetched_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(paper_id) DO UPDATE SET
                     arxiv_id = COALESCE(paper_text.arxiv_id, excluded.arxiv_id),
                     abstract_fallback = COALESCE(paper_text.abstract_fallback, excluded.abstract_fallback),
                     inspire_fetched_at = excluded.inspire_fetched_at""",
                (pid, aid, abstract, now()),
            )
            _add_backfill(totals, backfill_paper_authors(conn, pid, inspire_client.extract_authors(rec)))

        totals = run_per_paper(
            conn, todo, lambda item: ic.fetch_by_doi_result(item[1], bypass_cache=refresh), store, progress_every=100,
            progress=lambda i, n, t: (f"  INSPIRE-HEP: {i}/{n} (found={t['found']}, errors={t['errors']}, "
                                      f"arxiv={t['arxiv']}, affils={t['affils']}, abstracts={t['abstracts']})"),
        )
        logger.info(
            f"INSPIRE-HEP: found {totals['found']}/{len(todo)} ({totals['errors']} transient error(s) left unstamped), "
            f"backfilled {totals['arxiv']} arXiv ids, {totals['abstracts']} abstracts, "
            f"{totals['affils']} author affils, {totals['orcids']} ORCIDs"
        )


def _off_prefix(doi: str, expected_prefix: str | None) -> bool:
    """A repository DOI, or a DOI outside the venue's own publisher prefix."""
    return bool((expected_prefix and not doi.startswith(expected_prefix.lower() + "/"))
                or datacite_client.is_repository_doi(doi))


def enrich_datacite(refresh: bool, limit: int | None, *, client: datacite_client.DataCiteClient | None = None):
    """Targeted CC0 DataCite lookup for off-prefix / repository DOIs to resolve canonical publisher DOIs & arXiv IDs."""
    prefixes = load_scope().doi_prefixes
    with open_staging() as conn:
        skip = "" if refresh else "AND t.datacite_fetched_at IS NULL"
        rows = conn.execute(f"""
            SELECT p.paper_id, p.venue_id, LOWER(p.doi)
            FROM papers p
            LEFT JOIN paper_text t USING (paper_id)
            WHERE p.doi IS NOT NULL AND p.doi <> '' {skip}
            ORDER BY p.year DESC, p.paper_id
        """).fetchall()
        todo = [(pid, doi, prefixes.get(vid)) for pid, vid, doi in rows if _off_prefix(doi, prefixes.get(vid))]
        if limit is not None:
            todo = todo[:limit]
        logger.info(f"DataCite: {len(todo)} off-prefix repository DOI(s) to resolve")
        if not todo:
            return
        dc = client or datacite_client.DataCiteClient()

        def store(conn, item, res, totals):
            pid, doi, expected_pfx = item
            rec = res.data
            canon = datacite_client.extract_canonical_doi(rec, expected_prefix=expected_pfx, exclude_doi=doi)
            aid = datacite_client.extract_arxiv_id(rec)
            totals["found"] += rec is not None
            totals["canonical"] += canon is not None
            totals["arxiv"] += aid is not None
            conn.execute(
                """INSERT INTO paper_text (paper_id, canonical_doi, arxiv_id, datacite_fetched_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(paper_id) DO UPDATE SET
                     canonical_doi = COALESCE(excluded.canonical_doi, paper_text.canonical_doi),
                     arxiv_id = COALESCE(paper_text.arxiv_id, excluded.arxiv_id),
                     datacite_fetched_at = excluded.datacite_fetched_at""",
                (pid, canon, aid, now()),
            )

        totals = run_per_paper(conn, todo, lambda item: dc.fetch_doi_result(item[1], bypass_cache=refresh), store)
        logger.info(
            f"DataCite: found {totals['found']}/{len(todo)} ({totals['errors']} transient error(s) left unstamped), "
            f"resolved {totals['canonical']} canonical DOI(s) and {totals['arxiv']} arXiv id(s)"
        )


def enrich_openaire(refresh: bool, limit: int | None, *, client: openaire_client.OpenAireClient | None = None):
    """OpenAIRE Graph PID discovery for papers with an off-prefix DOI that DataCite did not resolve, or with neither an
    arXiv link nor an abstract."""
    prefixes = load_scope().doi_prefixes
    with open_staging() as conn:
        skip = "" if refresh else "AND t.openaire_fetched_at IS NULL"
        rows = conn.execute(f"""
            SELECT p.paper_id, p.venue_id, LOWER(p.doi), t.canonical_doi, t.arxiv_id, ({_NO_ABSTRACT}) AS no_abs
            FROM papers p
            LEFT JOIN paper_text t USING (paper_id)
            WHERE p.doi IS NOT NULL AND p.doi <> '' {skip}
              AND (t.arxiv_id IS NULL OR t.canonical_doi IS NULL)
            ORDER BY p.year DESC, p.paper_id
        """).fetchall()
        todo = []
        for pid, vid, doi, canon_doi, arxiv_id, no_abs in rows:
            exp = prefixes.get(vid)
            if (not canon_doi and _off_prefix(doi, exp)) or (not arxiv_id and no_abs):
                todo.append((pid, doi, exp))
        if limit is not None:
            todo = todo[:limit]
        logger.info(f"OpenAIRE: {len(todo)} gap paper(s) to check")
        if not todo:
            return
        oa = client or openaire_client.OpenAireClient()

        def store(conn, item, res, totals):
            pid, doi, exp = item
            rec = res.data
            canon = openaire_client.extract_canonical_doi(rec, expected_prefix=exp, exclude_doi=doi)
            aid = openaire_client.extract_arxiv_id(rec)
            totals["found"] += rec is not None
            totals["canonical"] += canon is not None
            totals["arxiv"] += aid is not None
            conn.execute(
                """INSERT INTO paper_text (paper_id, canonical_doi, arxiv_id, openaire_fetched_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(paper_id) DO UPDATE SET
                     canonical_doi = COALESCE(paper_text.canonical_doi, excluded.canonical_doi),
                     arxiv_id = COALESCE(paper_text.arxiv_id, excluded.arxiv_id),
                     openaire_fetched_at = excluded.openaire_fetched_at""",
                (pid, canon, aid, now()),
            )

        totals = run_per_paper(conn, todo, lambda item: oa.fetch_by_doi_result(item[1], bypass_cache=refresh), store)
        logger.info(
            f"OpenAIRE: found {totals['found']}/{len(todo)} ({totals['errors']} transient error(s) left unstamped), "
            f"resolved {totals['canonical']} canonical DOI(s) and {totals['arxiv']} arXiv id(s)"
        )


# ── ORCID ────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _needs_raw_name_upgrade(raw_name: str | None) -> bool:
    if not raw_name or not raw_name.strip():
        return True
    if is_placeholder_name(raw_name):
        return True
    return bool(_NON_LATIN_RE.search(raw_name))


def enrich_orcid(
    refresh: bool,
    limit: int | None,
    *,
    expand_initials: bool = False,
    client: orcid_client.OrcidClient | None = None,
):
    """Targeted CC0 ORCID Public API lookup for:
      1. Conflicting ORCIDs shared across incompatible author names (pairwise check) or duplicate on the
         same paper (caches full ``/record`` in a single request for swap purging & disambiguation),
      2. 'Anonymous' authors with ORCIDs and non-Latin (Cyrillic/CJK) profiles,
      3. With ``expand_initials``, initials-only ORCID profiles -> full Latin names in ``authors.orcid_latin_name``.
    """
    with open_staging() as conn:
        rows = conn.execute("SELECT author_id, name, orcid, orcid_latin_name FROM authors "
                            "WHERE orcid IS NOT NULL AND orcid <> ''").fetchall()

        by_orcid: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for aid, name, oid, _latin in rows:
            by_orcid[oid].append((aid, name or ""))

        conflicting_orcids: set[str] = set()
        for oid, members in by_orcid.items():
            real_names = [n for _, n in members if n.strip() and not is_placeholder_name(n)]
            if len(real_names) >= 2 and any(
                not orcid_names_compatible(real_names[i], real_names[j])
                for i in range(len(real_names))
                for j in range(i + 1, len(real_names))
            ):
                conflicting_orcids.add(oid)
        for (oid,) in conn.execute("""
            SELECT DISTINCT au.orcid
            FROM authorships a
            JOIN authors au USING (author_id)
            WHERE au.orcid IS NOT NULL AND au.orcid <> ''
            GROUP BY a.paper_id, au.orcid
            HAVING COUNT(DISTINCT a.author_id) >= 2
        """):
            conflicting_orcids.add(oid)

        todo_authors: list[tuple[str, str, str, bool]] = []
        for aid, name, oid, existing_latin in rows:
            if not refresh and existing_latin:
                continue
            trimmed = (name or "").strip()
            is_anon_or_nonlatin = trimmed.lower() in ("", "anonymous") or bool(_NON_LATIN_RE.search(trimmed))
            is_init = bool(expand_initials and trimmed and name_tokens(trimmed) and is_initials(given_names(trimmed)))
            if is_anon_or_nonlatin or is_init:
                todo_authors.append((aid, trimmed, oid, is_anon_or_nonlatin))

        conflicting_list = sorted(conflicting_orcids)
        if limit is not None:
            todo_authors = todo_authors[:limit]
            conflicting_list = conflicting_list[:limit]

        logger.info(
            f"ORCID: {len(todo_authors)} profile name(s) to query"
            + (" (incl. initials expansion)" if expand_initials else "")
            + f", {len(conflicting_list)} conflicting ORCID(s) to verify"
        )
        if not todo_authors and not conflicting_list:
            return
        oc = client or orcid_client.OrcidClient()

        # Fetch conflicting ORCIDs first using single-call /record (reused automatically by todo_authors below).
        verified_conflicts = 0
        for i, oid in enumerate(conflicting_list, 1):
            if (
                not refresh
                and orcid_client.get_cached_record(oid) is None
                and orcid_client.get_cached_person(oid) is not None
                and orcid_client.get_cached_works(oid) is not None
            ):
                verified_conflicts += 1
            else:
                rec = oc.fetch_record(oid, bypass_cache=refresh)
                if rec:
                    verified_conflicts += 1
            if i % 50 == 0 or i == len(conflicting_list):
                logger.info(f"  ORCID conflicts: {i}/{len(conflicting_list)} ({verified_conflicts} fetched)")

        resolved = 0
        for i, (aid, name, oid, is_anon_or_nonlatin) in enumerate(todo_authors, 1):
            person = oc.fetch_person(oid, bypass_cache=refresh)
            parsed = orcid_client.extract_person_names(person)
            best_name = parsed["latin_name"] or parsed["full_name"]
            if best_name and "@" not in best_name and not is_placeholder_name(best_name):
                with conn:
                    conn.execute("UPDATE authors SET orcid_latin_name = ? WHERE author_id = ?", (best_name, aid))
                    can_update_raw = (
                        is_anon_or_nonlatin
                        and oid not in conflicting_orcids
                        and not (
                            name
                            and not is_placeholder_name(name)
                            and not _NON_LATIN_RE.search(name)
                            and not orcid_names_compatible(name, best_name)
                        )
                    )
                    if can_update_raw:
                        # Overwrite missing, placeholder, or non-Latin raw_author_name instead of no-op COALESCE.
                        raw_rows = conn.execute(
                            "SELECT rowid, raw_author_name FROM authorships WHERE author_id = ?",
                            (aid,),
                        ).fetchall()
                        to_upd = [(best_name, rid) for rid, rname in raw_rows if _needs_raw_name_upgrade(rname)]
                        if to_upd:
                            conn.executemany("UPDATE authorships SET raw_author_name = ? WHERE rowid = ?", to_upd)
                resolved += 1
            if i % 100 == 0 or i == len(todo_authors):
                logger.info(f"  ORCID names: {i}/{len(todo_authors)} ({resolved} resolved)")

        logger.info(
            f"ORCID: resolved names for {resolved}/{len(todo_authors)} profiles; "
            f"cached /record for {verified_conflicts}/{len(conflicting_list)} conflicting ORCIDs"
        )


# ── Run ──────────────────────────────────────────────────────────────────────────────────────────────────────────────

def report():
    with open_staging() as conn:
        n = conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
        row = conn.execute(f"""SELECT
            SUM(t.openalex_status = 'ok'),
            SUM(t.abstract_openalex IS NOT NULL),
            SUM(NOT ({_NO_ABSTRACT})),
            SUM(t.keywords IS NOT NULL AND t.keywords <> '[]'),
            SUM(t.arxiv_id IS NOT NULL),
            SUM(t.arxiv_status = 'ok'),
            SUM(t.is_retracted = 1),
            SUM(t.canonical_doi IS NOT NULL)
          FROM papers p LEFT JOIN paper_text t USING (paper_id)""").fetchone()
        article_types.ensure_table(conn)
        article_types.report(conn)
    labels = [
        "OpenAlex fetched", "abstract (OpenAlex)", "abstract (any source)", "keywords",
        "arXiv linked", "arXiv verified", "retracted", "canonical DOI resolved",
    ]
    logger.info(f"Coverage over {n} papers:")
    for label, v in zip(labels, row):
        v = v or 0
        logger.info(f"  {label:24} {v:6}  {v / max(n, 1):6.1%}")


def _with_article_types(run):
    def go(args):
        with open_staging() as conn:
            article_types.ensure_table(conn)
            run(conn, args)
    return go


# Every source, in the order a full run takes them. arXiv runs early (instant from the offline index) so the gap-fillers
# skip papers it gives an abstract, and again after them for the arXiv ids they find; it then only asks about those.
SOURCES = (
    ("openalex", lambda a: enrich_openalex(a.refresh, a.limit)),
    ("arxiv", lambda a: enrich_arxiv(a.refresh, a.limit, recheck_mismatches=a.recheck_mismatches)),
    ("datacite", lambda a: enrich_datacite(a.refresh, a.limit)),
    ("openaire", lambda a: enrich_openaire(a.refresh, a.limit)),
    ("crossref", lambda a: enrich_crossref(a.refresh, a.limit)),
    ("inspire", lambda a: enrich_inspire(a.refresh, a.limit)),
    ("orcid", lambda a: enrich_orcid(a.refresh, a.limit, expand_initials=a.expand_initials)),
    ("arxiv", lambda a: enrich_arxiv(False, a.limit)),
    ("arxiv-reverse", lambda a: enrich_arxiv_reverse(a.refresh, a.limit)),
    ("aps", _with_article_types(lambda conn, a: article_types.run_aps(conn, a.journals, a.refresh, a.limit))),
    ("nature", _with_article_types(lambda conn, a: article_types.run_nature(conn, a.refresh, a.limit))),
    ("europepmc", _with_article_types(lambda conn, a: article_types.run_europepmc(conn, a.refresh, a.limit))),
    ("pubmed", _with_article_types(lambda conn, a: article_types.run_pubmed(conn, a.refresh, a.limit))),
)
SOURCE_NAMES = tuple(dict.fromkeys(name for name, _ in SOURCES))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--recheck-mismatches", action="store_true", help="re-verify previously rejected arXiv mismatches")
    ap.add_argument("--no-openaire", dest="openaire", action="store_false", help="leave out OpenAIRE Graph PID discovery")
    ap.add_argument("--no-expand-initials", dest="expand_initials", action="store_false",
                    help="leave out the ORCID name lookup for initials-only authors")
    ap.add_argument("--no-reverse-arxiv", dest="reverse_arxiv", action="store_false",
                    help="leave out the reverse arXiv lookup for gap papers")
    ap.add_argument("--journals", choices=["open", "gap", "all"], default="gap", help="APS journals to ask about")
    ap.add_argument("--only", choices=SOURCE_NAMES)
    ap.add_argument("--limit", type=int)
    args = ap.parse_args()
    init_db()
    init_cache_db()
    init_reference_db()
    skipped = {"openaire": not args.openaire, "arxiv-reverse": not args.reverse_arxiv}
    ran_arxiv = False
    for name, run in SOURCES:
        if args.only is not None and name != args.only:
            continue
        if args.only is None and skipped.get(name):
            logger.info(f"{name}: left out")
            continue
        if name == "arxiv" and ran_arxiv and args.only is not None:
            continue  # --only arxiv runs it once
        run(args)
        ran_arxiv = ran_arxiv or name == "arxiv"
    report()


if __name__ == "__main__":
    main()
