"""Publisher-reported article types, one row per paper and source in staging.paper_publisher_types.

  APS (10.1103/...):                          articleType from harvest.aps.org (legacy dotted DOIs and 2025 short DOIs on
                                              the CC-BY journals PRX Quantum / PRX / Physical Review Research; also
                                              backfills missing CC-BY/CC0 author affiliations and names from the payload).
  Springer Nature (10.1038/*, excl. d41586-): genre / contentType from api.springernature.com/meta/v2/json when
                                              SPRINGER_NATURE_API_KEY is set (build-time filtering only).
  Europe PMC (10.1126/*, 10.1073/*, Nature):  <pubType> for Science / Science Advances, PNAS and Nature records without a
                                              Springer Nature type (never stores abstracts).
  PubMed (10.1126/*, 10.1073/*, Nature, PMID): PublicationType and the retraction flag via NCBI E-utilities for papers no
                                              earlier source typed (never stores abstracts, authors or affiliations).

classify_articles.py takes the answer of the first source in SOURCE_ORDER that gave one. Each source asks again about the
papers it failed on (status 'error'), and --refresh asks a source again about every paper it covers without touching the
other sources' rows.
"""
import json
import logging
import re
import time
import urllib.error
import urllib.parse

from pipeline.clients import europepmc_client, pubmed_client
from pipeline.clients.cached_json_client import FetchResult
from pipeline.clients.http_retry import RetriesExhausted, doubling, request
from pipeline.core.api_config import get_email, get_setting
from pipeline.core.identifiers import normalize_doi, normalize_orcid, normalize_pmid
from pipeline.enrichment.common import backfill_paper_authors, now, run_per_paper

logger = logging.getLogger("enrich")

SOURCE_ORDER = ("nature", "aps", "europepmc", "pubmed")
SPRINGER_API_URL = "https://api.springernature.com/meta/v2/json"
APS_HARVEST_BASE = "https://harvest.aps.org/v2/journals/articles"
NATURE_BATCH = 20
NATURE_DELAY = 0.7     # stay under the 100 req/min free-tier limit
APS_DELAY = 0.25
APS_OPEN = ("10.1103/prxquantum.", "10.1103/physrevx.", "10.1103/physrevresearch.")
APS_OPEN_VENUES = ("S4210195673", "S137042341", "S4210240247")  # PRX Quantum, PRX, Physical Review Research (CC-BY 4.0)
# APS harvest API paths are case-sensitive for legacy dotted DOIs; newer 10.1103/abcd-efgh DOIs pass through verbatim.
APS_CASE = {"prxquantum": "PRXQuantum", "physrevx": "PhysRevX", "physrevlett": "PhysRevLett", "physreva": "PhysRevA",
            "physrevapplied": "PhysRevApplied", "physrevresearch": "PhysRevResearch", "physrevb": "PhysRevB",
            "physreve": "PhysRevE"}
# The DOI a paper is looked up by: the resolved publisher DOI for repository copies, else its own.
_DOI = "LOWER(COALESCE(NULLIF(TRIM(t.canonical_doi), ''), p.doi))"
_NATURE_DOIS = f"({_DOI} LIKE '10.1038/%' AND {_DOI} NOT LIKE '10.1038/d41586-%')"
_EPMC_DOIS = f"({_DOI} LIKE '10.1126/%' OR {_DOI} LIKE '10.1073/%' OR {_NATURE_DOIS})"


def _user_agent() -> str:
    return f"Qatalogue (mailto:{get_email()})"


def aps_doi(doi: str) -> str:
    prefix, rest = doi.split("/", 1)
    journal, _, tail = rest.partition(".")
    return f"{prefix}/{APS_CASE.get(journal, journal)}.{tail}" if tail else doi


def ensure_table(conn):
    """paper_publisher_types, one row per (paper, source). A table from before, with one row per paper, keeps its rows."""
    cols = conn.execute("PRAGMA table_info(paper_publisher_types)").fetchall()
    if cols and sorted(r[1] for r in cols if r[5]) == ["paper_id"]:
        conn.execute("ALTER TABLE paper_publisher_types RENAME TO paper_publisher_types_old")
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_publisher_types (
        paper_id TEXT NOT NULL,
        source TEXT NOT NULL,          -- 'nature' | 'aps' | 'europepmc' | 'pubmed'
        publisher_type TEXT,           -- e.g. 'OriginalPaper', 'ReviewPaper', 'News & Views', 'review'
        detail TEXT,                   -- secondary label (Meta API genres/contentType, APS type, EPMC pubTypes)
        status TEXT NOT NULL,          -- 'ok' | 'unavailable' | 'error'
        fetched_at TEXT NOT NULL,
        PRIMARY KEY (paper_id, source))""")
    if cols and sorted(r[1] for r in cols if r[5]) == ["paper_id"]:
        conn.execute("""INSERT OR REPLACE INTO paper_publisher_types
                        SELECT paper_id, source, publisher_type, detail, status, fetched_at FROM paper_publisher_types_old""")
        conn.execute("DROP TABLE paper_publisher_types_old")
    conn.commit()


def fetch_with_retry(url, headers, *, shown: str | None = None) -> tuple[int, str]:
    """Return (http_status, body_text), mapping exhausted retries to the last status or -1."""
    try:
        body = request(url, headers=headers, timeout=30, attempts=5, backoff=doubling(start=2),
                       read=lambda response: response.read(), shown=shown)
        return 200, body.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except RetriesExhausted as e:
        return (e.status if e.status is not None else -1), ""


def save(conn, pid, source, ptype, detail, status):
    conn.execute("""INSERT INTO paper_publisher_types (paper_id, source, publisher_type, detail, status, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(paper_id, source) DO UPDATE SET publisher_type=excluded.publisher_type,
                      detail=excluded.detail, status=excluded.status, fetched_at=excluded.fetched_at""",
                 (pid, source, ptype, detail, status, now()))


def _pending(source: str, refresh: bool) -> str:
    """SQL condition: `source` still has to ask about paper p (never asked, or failed; every paper with refresh)."""
    if refresh:
        return "1"
    return (f"NOT EXISTS (SELECT 1 FROM paper_publisher_types pt WHERE pt.paper_id = p.paper_id "
            f"AND pt.source = '{source}' AND pt.status <> 'error')")


def _untyped_before(source: str) -> str:
    """SQL condition: no source ahead of `source` in SOURCE_ORDER has typed paper p."""
    earlier = SOURCE_ORDER[:SOURCE_ORDER.index(source)]
    if not earlier:
        return "1"
    names = ", ".join(f"'{s}'" for s in earlier)
    return (f"NOT EXISTS (SELECT 1 FROM paper_publisher_types pt WHERE pt.paper_id = p.paper_id "
            f"AND pt.source IN ({names}) AND pt.status = 'ok')")


def _select(conn, source: str, covered: str, refresh: bool, limit: int | None, extra_cols: str = "") -> list[tuple]:
    """The papers `source` asks about: DOI condition `covered`, not typed by an earlier source, still pending. Papers
    without an abstract first."""
    rows = conn.execute(f"""
        SELECT p.paper_id, {_DOI}{extra_cols} FROM papers p
        LEFT JOIN paper_text t USING (paper_id)
        WHERE {covered} AND {_untyped_before(source)} AND {_pending(source, refresh)}
        ORDER BY (COALESCE(t.abstract_openalex, t.arxiv_abstract) IS NOT NULL), p.paper_id""").fetchall()
    return rows[:limit] if limit is not None else rows


def todo_for(conn, prefixes: tuple[str, ...], refresh: bool, limit: int | None, *, source: str = "nature",
             exclude_prefixes: tuple[str, ...] = ()):
    """Papers with a DOI under one of `prefixes` (and none of `exclude_prefixes`) that `source` still has to ask about."""
    covered = "(" + " OR ".join(f"{_DOI} LIKE '{p}%'" for p in prefixes) + ")"
    for p in exclude_prefixes:
        covered += f" AND {_DOI} NOT LIKE '{p}%'"
    return _select(conn, source, covered, refresh, limit)


def todo_for_aps(conn, journals_mode: str, refresh: bool, limit: int | None):
    """APS papers to query:
      - 'all':  all 10.1103/* DOIs
      - 'open': CC-BY open-access journals (PRX Quantum, PRX, including new short DOIs)
      - 'gap':  'open' plus PRL/PRA/PRApplied papers missing abstracts, matching suspect non-research
                titles, or 2025+ papers missing raw affiliations (articleType is build-time only;
                affiliation backfill remains strictly gated by CC-BY license check).
    """
    if journals_mode == "all":
        return todo_for(conn, ("10.1103/",), refresh, limit, source="aps")
    venues = ", ".join(f"'{v}'" for v in APS_OPEN_VENUES)
    open_cond = " OR ".join(f"{_DOI} LIKE '{p}%'" for p in APS_OPEN)
    gap_clause = ""
    if journals_mode == "gap":
        gap_clause = (
            " OR COALESCE(t.abstract_openalex, t.arxiv_abstract) IS NULL"
            " OR LOWER(TRIM(COALESCE(p.title, ''))) LIKE 'essay:%'"
            " OR LOWER(TRIM(COALESCE(p.title, ''))) LIKE 'comment on%'"
            " OR LOWER(TRIM(COALESCE(p.title, ''))) LIKE 'reply to%'"
            " OR LOWER(TRIM(COALESCE(p.title, ''))) LIKE 'erratum%'"
            " OR LOWER(TRIM(COALESCE(p.title, ''))) LIKE 'publisher%note:%'"
            " OR (p.year >= 2025 AND EXISTS ("
            "SELECT 1 FROM authorships a WHERE a.paper_id = p.paper_id "
            "AND a.openalex_institution_id IS NULL AND a.raw_affiliation_strings IS NULL))"
        )
    covered = f"{_DOI} LIKE '10.1103/%' AND (p.venue_id IN ({venues}) OR {open_cond}{gap_clause})"
    return _select(conn, "aps", covered, refresh, limit)


def extract_nature_type(record: dict) -> tuple[str | None, str | None]:
    """Pick the most specific article type and detail label from a Springer Nature Meta API record."""
    raw_genre = record.get("genre")
    if isinstance(raw_genre, list):
        genres = [g.strip() for g in raw_genre if isinstance(g, str) and g.strip()]
    elif isinstance(raw_genre, str) and raw_genre.strip():
        genres = [raw_genre.strip()]
    else:
        genres = []
    raw_ctype = record.get("contentType")
    ctype = raw_ctype.strip() if isinstance(raw_ctype, str) and raw_ctype.strip() else None
    specific = [g for g in genres if g.lower() != "article"]
    publisher_type = specific[-1] if specific else (genres[-1] if genres else ctype)
    detail = " ; ".join(genres) if len(genres) > 1 else ctype
    return publisher_type, detail


def _normalise_record_doi(record: dict) -> str:
    return normalize_doi(record.get("doi") or record.get("identifier"))


def extract_aps_ccby_authors(data: dict) -> list[dict]:
    """Extract author names, ORCIDs, and printed affiliations from a CC-BY APS Harvest JSON payload."""
    aff_by_id = {}
    for aff in data.get("affiliations") or []:
        if isinstance(aff, dict) and aff.get("id") and aff.get("name"):
            aff_by_id[str(aff["id"])] = str(aff["name"]).strip()
    out: list[dict] = []
    for raw in data.get("authors") or []:
        if not isinstance(raw, dict) or raw.get("type") == "Collaboration":
            continue
        name = (raw.get("name") or f"{raw.get('firstname') or ''} {raw.get('surname') or ''}").strip()
        affs = [aff_by_id[aid] for aid in (raw.get("affiliationIds") or []) if aid in aff_by_id]
        out.append({
            "name": name or None,
            "given": (raw.get("firstname") or "").strip() or None,
            "family": (raw.get("surname") or "").strip() or None,
            "orcid": normalize_orcid(raw.get("orcid") or raw.get("orcidId")),
            "affiliations": affs,
        })
    return out


_CC_PERMISSIVE_URL_RE = re.compile(
    r"creativecommons\.org/(?:licenses/by/(?:\d+(?:\.\d+)?(?:/|$)|$)|publicdomain/zero/)",
    re.I,
)
_CC_RESTRICTIVE_URL_RE = re.compile(r"creativecommons\.org/licenses/by-(?:nc|nd|sa)\b", re.I)
_CC_RESTRICTIVE_TEXT_RE = re.compile(
    r"\b(?:non[\s-]*commercial|no[\s-]*deriv(?:ative)?s?|share[\s-]*alike|by-(?:nc|nd|sa))\b",
    re.I,
)


def _is_aps_ccby(data: dict) -> bool:
    if not isinstance(data, dict):
        return False
    rights = data.get("rights")
    if not isinstance(rights, dict):
        return False
    raw_licenses = rights.get("licenses")
    if isinstance(raw_licenses, list) and len(raw_licenses) > 0:
        urls = [
            str(lic.get("url") or "").strip()
            for lic in raw_licenses
            if isinstance(lic, dict) and lic.get("url")
        ]
        if any(_CC_RESTRICTIVE_URL_RE.search(u) for u in urls):
            return False
        return any(_CC_PERMISSIVE_URL_RE.search(u) for u in urls)
    stmt = str(rights.get("rightsStatement") or "")
    return bool("creative commons attribution" in stmt.lower() and not _CC_RESTRICTIVE_TEXT_RE.search(stmt))


def _backfill_aps_ccby_metadata(conn, paper_id: str, data: dict) -> None:
    """For CC-BY Open Access APS articles, reuse affiliations/names already returned in the Harvest JSON."""
    if not _is_aps_ccby(data):
        return
    authors = extract_aps_ccby_authors(data)
    if authors:
        backfill_paper_authors(conn, paper_id, authors)


def run_nature(conn, refresh, limit, api_key=None):
    key = (api_key if api_key is not None else get_setting("SPRINGER_NATURE_API_KEY")).strip()
    if not key:
        logger.info("Springer Nature: SPRINGER_NATURE_API_KEY not set; skipping")
        return
    # Covers both modern 10.1038/s41* and pre-2018 10.1038/nature*, nphys*, ncomms*, 543* DOIs; skips d41586 news.
    todo = todo_for(conn, ("10.1038/",), refresh, limit, source="nature", exclude_prefixes=("10.1038/d41586-",))
    logger.info(f"Springer Nature: {len(todo)} records to fetch")
    headers = {"User-Agent": _user_agent(), "Accept": "application/json"}
    t0 = time.time()
    for start in range(0, len(todo), NATURE_BATCH):
        chunk = todo[start:start + NATURE_BATCH]
        base_params = {
            "q": " OR ".join(f"doi:{doi}" for _, doi in chunk),
            "p": len(chunk),
            "s": 1,
        }
        query = urllib.parse.urlencode({**base_params, "api_key": key})
        shown_url = f"{SPRINGER_API_URL}?{urllib.parse.urlencode(base_params)}"
        code, body = fetch_with_retry(f"{SPRINGER_API_URL}?{query}", headers, shown=shown_url)
        if code in (401, 403, 429):
            logger.warning(f"Springer Nature: HTTP {code}; stopping early (rerun to resume)")
            break
        if code != 200:
            with conn:
                for pid, _ in chunk:
                    save(conn, pid, "nature", None, f"http {code}", "error")
        else:
            try:
                parsed = json.loads(body)
                raw_records = parsed.get("records") if isinstance(parsed, dict) else None
                records = raw_records if isinstance(raw_records, list) else []
            except ValueError:
                with conn:
                    for pid, _ in chunk:
                        save(conn, pid, "nature", None, "bad json", "error")
            else:
                by_doi = {d: rec for rec in records if (d := _normalise_record_doi(rec))}
                with conn:
                    for pid, doi in chunk:
                        rec = by_doi.get(doi)
                        if not rec:
                            save(conn, pid, "nature", None, "not found", "unavailable")
                        else:
                            ptype, detail = extract_nature_type(rec)
                            if ptype:
                                save(conn, pid, "nature", ptype, detail, "ok")
                            else:
                                save(conn, pid, "nature", None, "no type", "unavailable")
        done = min(start + len(chunk), len(todo))
        if done % 200 == 0 or done == len(todo):
            rate = done / max(time.time() - t0, 1e-6)
            logger.info(f"  {done}/{len(todo)}  ~{(len(todo) - done) / rate / 60:.0f} min left")
        if start + NATURE_BATCH < len(todo):
            time.sleep(NATURE_DELAY)


def run_aps(conn, journals_mode: str = "gap", refresh: bool = False, limit: int | None = None):
    todo = todo_for_aps(conn, journals_mode, refresh, limit)
    logger.info(f"APS ({journals_mode}): {len(todo)} records to fetch")
    headers = {"User-Agent": _user_agent(), "Accept": "application/json"}

    def fetch(item):
        _pid, doi = item
        return FetchResult("ok", fetch_with_retry(f"{APS_HARVEST_BASE}/{urllib.parse.quote(aps_doi(doi), safe='/')}", headers))

    def store(conn, item, res, totals):
        pid, _doi = item
        code, body = res.data
        if code != 200:
            save(conn, pid, "aps", None, f"http {code}", "unavailable" if code in (401, 403, 404) else "error")
            totals["unavailable" if code in (401, 403, 404) else "failed"] += 1
            return
        try:
            parsed = json.loads(body)
        except ValueError:
            save(conn, pid, "aps", None, "bad json", "error")
            totals["failed"] += 1
            return
        raw_data = parsed.get("data") if isinstance(parsed, dict) else None
        data = raw_data if isinstance(raw_data, dict) else {}
        article_type = data.get("articleType")
        _backfill_aps_ccby_metadata(conn, pid, data)
        if article_type:
            save(conn, pid, "aps", article_type, data.get("type"), "ok")
            totals["found"] += 1
        else:
            save(conn, pid, "aps", None, data.get("type") or "missing articleType", "unavailable")
            totals["unavailable"] += 1

    totals = run_per_paper(conn, todo, fetch, store, delay=APS_DELAY, progress_every=500,
                           progress=lambda i, n, t: f"  APS: {i}/{n} (typed {t['found']}, failed {t['failed']})")
    if todo:
        logger.info(f"APS: typed {totals['found']}/{len(todo)}, {totals['unavailable']} unavailable, "
                    f"{totals['failed']} failed (asked again next run)")


def run_europepmc(conn, refresh, limit, *, client: europepmc_client.EuropePmcClient | None = None):
    """Build-time article-type lookup via Europe PMC for Science/Science Advances, PNAS, and unresolved Nature DOIs.
    Strictly build-time article-type metadata only (never stores abstracts)."""
    todo = _select(conn, "europepmc", _EPMC_DOIS, refresh, limit)
    logger.info(f"Europe PMC: {len(todo)} records to fetch")
    if not todo:
        return
    epmc = client or europepmc_client.EuropePmcClient()

    def store(conn, item, res, totals):
        pid, _doi = item
        ptype, detail = europepmc_client.extract_article_type(res.data)
        if ptype:
            save(conn, pid, "europepmc", ptype, detail, "ok")
            totals["found"] += 1
        else:
            save(conn, pid, "europepmc", None, "not found", "unavailable")

    def on_error(conn, item, res, _totals):
        save(conn, item[0], "europepmc", None, f"http {res.http_status}" if res.http_status else "error", "error")

    totals = run_per_paper(conn, todo, lambda item: epmc.fetch_by_doi_result(item[1], bypass_cache=refresh), store,
                           on_error=on_error, progress=lambda i, n, t: f"  Europe PMC: {i}/{n}")
    logger.info(f"Europe PMC: typed {totals['found']}/{len(todo)} ({totals['errors']} failed, asked again next run)")


def run_pubmed(conn, refresh, limit, *, client: pubmed_client.PubMedClient | None = None):
    """Build-time article-type & retraction-flag lookup via PubMed E-utilities (NLM bibliographic metadata; US Public Domain).

    Directly batches ``efetch`` by ``papers.pmid`` when OpenAlex already supplied a PMID (skipping ``esearch``).
    Never extracts or stores PubMed abstracts, author names, or affiliations.
    """
    covered = f"({_EPMC_DOIS} OR (p.pmid IS NOT NULL AND TRIM(p.pmid) <> ''))"
    todo = _select(conn, "pubmed", covered, refresh, limit, extra_cols=", p.pmid")
    logger.info(f"PubMed: {len(todo)} records to fetch")
    if not todo:
        return
    pm = client or pubmed_client.PubMedClient()
    pmids_to_fetch = [pmid for _, _, pmid in todo if normalize_pmid(pmid)]
    by_pmid, failed_pmids = (pm.fetch_batch_by_pmids_result(pmids_to_fetch, bypass_cache=refresh)
                             if pmids_to_fetch else ({}, set()))
    dois_without_pmid = [doi for _, doi, pmid in todo if not normalize_pmid(pmid) and doi]
    by_doi, failed_dois = (pm.fetch_batch_records_by_dois_result(dois_without_pmid, bypass_cache=refresh)
                           if dois_without_pmid else ({}, set()))
    found = errors = retracted_n = 0
    with conn:
        for pid, doi, raw_pmid in todo:
            norm_pmid = normalize_pmid(raw_pmid)
            norm_doi = normalize_doi(doi)
            if (norm_pmid and norm_pmid in failed_pmids) or (not norm_pmid and norm_doi in failed_dois):
                save(conn, pid, "pubmed", None, "fetch error", "error")
                errors += 1
                continue
            rec = by_pmid.get(norm_pmid) if norm_pmid else by_doi.get(norm_doi)
            ptype, detail = pubmed_client.extract_article_type(rec)
            flags = pubmed_client.extract_correction_flags(rec)
            if ptype:
                save(conn, pid, "pubmed", ptype, detail, "ok")
                found += 1
            elif flags["retracted"]:
                save(conn, pid, "pubmed", "Retracted Publication", "CommentsCorrections: RetractionIn", "ok")
                found += 1
            else:
                save(conn, pid, "pubmed", None, "not found", "unavailable")
            if flags["retracted"]:
                conn.execute(
                    """INSERT INTO paper_text (paper_id, is_retracted) VALUES (?, 1)
                       ON CONFLICT(paper_id) DO UPDATE SET is_retracted = 1""",
                    (pid,),
                )
                retracted_n += 1
    logger.info(
        f"PubMed: resolved {found}/{len(todo)} article types "
        f"({len(pmids_to_fetch)} direct PMID, {errors} transient error(s), {retracted_n} retractions)"
    )


def report(conn):
    for src, t, n in conn.execute("""SELECT source, COALESCE(publisher_type, '(' || status || ')'), COUNT(*)
                                     FROM paper_publisher_types GROUP BY 1, 2 ORDER BY 1, 3 DESC"""):
        logger.info(f"  {src:9} {t:32} {n}")
