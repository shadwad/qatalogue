#!/usr/bin/env python3
"""Classify staged papers by research type into staging.paper_classes(paper_id, kind, is_research, reason).

Only papers with is_research = 1 are exported to serve.db. Precedence:
  1. data/article_overrides.json        optional manual overrides
  2. publisher article type             staging.paper_publisher_types (the first of Springer Nature, APS, Europe PMC
                                        and PubMed that typed the paper; pipeline/enrichment/article_types.py)
  3. OpenAlex work_type                 review, editorial, erratum, etc.
  4. DOI patterns                       known non-research prefixes
  5. title / abstract patterns          strong non-research markers and short-form news teasers

Weak matches (ABS_WEAK) remain research and are listed in data/topics/article_types_report.md.

`make classify` runs it with --raw, before deduplication, judging every copy of a paper on its own metadata (which
copy `make dedupe` keeps depends on it). `make dedupe` runs it again without --raw, reading each kept paper with what
its set-aside copies add (staging.papers_effective / paper_text_effective).

  --raw            each copy's own metadata, not the values deduplication combined into the kept copy
  --report-only    print classification counts without writing paper_classes
"""
import argparse
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from pipeline.clients import retraction_watch_client
from pipeline.core.hand_inputs import ARTICLE_KINDS as KINDS, OVERRIDES
from pipeline.core.identifiers import normalize_doi
from pipeline.enrichment.article_types import SOURCE_ORDER
from pipeline.core.logger import setup_pipeline_logger
from pipeline.core.paper_ids import PaperIds
from pipeline.core.text import best_abstract, clean_abstract, clean_title, is_placeholder_abstract
from pipeline.db.connection import init_db, open_staging

logger = setup_pipeline_logger("classify_articles", "classify_articles.log")
ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "data" / "topics" / "article_types_report.md"

# ── 2. publisher types ───────────────────────────────────────────────────────────────────────────────────────
NATURE_RESEARCH = {
    "article", "originalpaper", "letter", "analysis", "brief communication", "briefcommunication",
    "resource", "registered report", "registeredreport", "technical report", "technicalreport", "methods",
}
APS_RESEARCH = {"article", "letter", "rapid", "rapid-communication", "brief-report"}
EUROPEPMC_RESEARCH = {"research-article", "journal article", "article"}
PUBMED_RESEARCH = {
    "journal article", "article", "comparative study", "evaluation study",
    "technical report", "validation study",
}


def publisher_kind(source: str, ptype: str | None) -> str | None:
    if not ptype:
        return None
    t = ptype.strip().lower()
    if ((source == "nature" and t in NATURE_RESEARCH)
            or (source == "aps" and t in APS_RESEARCH)
            or (source == "europepmc" and t in EUROPEPMC_RESEARCH)
            or (source == "pubmed" and t in PUBMED_RESEARCH)):
        return "research"
    if source == "pubmed":
        if t == "letter":
            return "comment"
        if t == "introductory journal article":
            return "editorial"
        if t in ("biography", "portrait", "interview"):
            return "perspective"
    if "tutorial" in t:
        return "tutorial"
    if "review" in t and "book" not in t:
        return "review"
    if any(w in t for w in ("perspective", "comment", "viewpoint", "essay", "opinion", "correspondence", "q&a",
                            "feature", "obituary", "measure for measure", "thesis", "turning point", "history")):
        return "comment" if t in ("comment", "reply") and source in ("aps", "pubmed") else "perspective"
    if any(w in t for w in ("news", "highlight", "briefing", "research summary", "focus")):
        return "news"
    if "editorial" in t:
        return "editorial"
    if any(w in t for w in ("matters arising", "reply")):
        return "comment"
    if any(w in t for w in ("correction", "erratum", "retract", "addendum", "publisher", "expression of concern")):
        return "erratum"
    return "other"


# ── 3. OpenAlex types ────────────────────────────────────────────────────────────────────────────────────────
OPENALEX_KIND = {"review": "review", "editorial": "editorial", "other": "news", "letter": "comment",
                 "erratum": "erratum", "retraction": "erratum", "paratext": "other", "book-review": "other",
                 "dissertation": "news", "peer-review": "other", "supplementary-materials": "other"}

# ── 4–6. patterns ────────────────────────────────────────────────────────────────────────────────────────────
NATURE_NEWS = re.compile(r"^10\.1038/d41586-")
NATURE_LEGACY_NEWS = re.compile(r"^10\.1038/nature\.\d{4}\.\d+")
NATURE_LEGACY_MAGAZINE = re.compile(r"^10\.1038/\d{3}[sS]?\d+[a-z]$")
NATURE_PORTFOLIO_PREFIXES = (
    "10.1038/s41", "10.1038/s42", "10.1038/nphys", "10.1038/nphoton",
    "10.1038/nnano", "10.1038/nmat", "10.1038/lsa",
)
APS_ERRATUM = re.compile(r"^10\.1103/[a-z]+\.\d+\.\d{2}99\d{2}$")
SCIENCE_SHORT = re.compile(r"^10\.1126/science\.\d+\.\d+\.\d+-[a-z]$")
QUANTUM_VIEWS = re.compile(r"^10\.22331/qv-")
TITLE_JST = re.compile(r"【\s*JST|京大機械翻訳", re.I)
TITLE_NIST_STUB = re.compile(r"\|\s*NIST\s*$", re.I)
TITLE_DATASET_STUB = re.compile(
    r"^\s*(?:numerical\s+data\s+from\b"
    r"|(?:replication\s+|supplementa(?:l|ry)\s+|research\s+)?data\s*sets?\s+(?:for|from|associated\s+with)\b"
    r"|replication\s+data\s+for\b)",
    re.I,
)
TITLE_COMMENT = re.compile(
    r"^\s*(comment on|reply to|response to)\b|\breply\s*:?\s*$|\bet al\.?\s+reply\b", re.I)
TITLE_ERRATUM = re.compile(
    r"^\s*(erratum|errata|publisher['’]?s note|retraction|correction\s+(?:to|for)|corrigendum|addendum to|"
    r"expression of concern|author correction|publisher correction)\b",
    re.I)
TITLE_WOS_ERRATUM = re.compile(r"\(vol\s+\d+,\s*pg\s+\d+,\s*\d{4}\)\s*$", re.I)
TITLE_EDITORIAL = re.compile(r"^\s*editorial\s*:", re.I)
TITLE_CONF_FRONTMATTER = re.compile(
    r"^\s*(?:session\s+details\s*:|front\s*matter\b|back\s*matter\b|table\s+of\s+contents\b"
    r"|message\s+from\s+the\s+(?:general|program|conference)\s+chairs?\b"
    r"|chairs?['’]?\s+(?:welcome|message)\b|welcome\s+from\s+the\s+chairs?\b"
    r"|(?:conference|symposium|workshop)\s+(?:chairs?['’]?\s+message|overview|summary)\b"
    r"|keynote(?:\s+(?:talk|address|lecture|speech))?\s*:)",
    re.I,
)
TITLE_COLLOQUIUM = re.compile(r"^\s*colloquium\s*:", re.I)
TITLE_PERSPECTIVE_PREFIX = re.compile(r"^\s*(essay|opinion|viewpoint)\s*:", re.I)
TITLE_QST_FOCUS = re.compile(r"^\s*focus on\b", re.I)
JOURNAL_STAFF_URL_RE = re.compile(
    r"(?:nature\.com/(?:nature[a-z0-9_-]*|nphys|nphoton|nnano|nmat|ncomms|npjqi|commsphys|natrelectron|natelectron|lsa)\b"
    r"|@[a-z0-9.\-]*nature\.com\b)",
    re.I,
)
TITLE_TUTORIAL = re.compile(r"\btutorial\b", re.I)
TITLE_REVIEW = re.compile(
    r"^\s*(perspective|review|roadmap|primer)\s*:|^\s*(a |an )?(perspective|review|overview) (on|of)\b"
    r"|^\s*roadmap (on|for)\b"
    r"|:\s*(a |an )?(brief |short |pedagogical |gentle |critical |topical )?(review|roadmap|primer|overview|survey|perspective)\b"
    r"(?! (from|based))"
    r"|(?:\s+-\s+|\s*[–—]\s*)(?:a |an )?(?:brief |short |pedagogical |gentle |critical |topical )?(?:review|perspective|roadmap|primer)\b"
    r"|past,? present,? and (the )?future"
    r"|\b(progress|status|challenges|advances) and (prospects|perspectives|outlook|opportunities|challenges|future directions)\b"
    r"|\brecent (progress|advances|developments) (in|and)\b", re.I)
# Require title-cased type nouns here; lowercase "in this perspective" is treated as a weak signal in ABS_WEAK.
ABS_CASED = re.compile(r"\b[Tt]his (Review|Perspective|Tutorial|Roadmap|Colloquium)\b")
ABS_ERRATUM = re.compile(
    r"^\s*(this corrects (the )?article\b|an amendment to this paper\b|a correction to this paper\b|"
    r"equation\s*\(\s*\d+\s*\)\s*should read\b)|\b(this article|this paper) has been retracted\b",
    re.I)
ABS_COMMENT = re.compile(
    r"\b[Tt]his Comment (shows|points out|argues|addresses|discusses|demonstrates|examines|corrects)\b")
ABS_STRONG = re.compile(
    r"\b(in )?this (review|tutorial|roadmap|mini-?review|review article|perspective article|colloquium)\b"
    r"(?!,? (of|on) (the|this) )"
    r"|\b(here|herein),? we (briefly )?review\b|\bwe present an? (brief |short )?tutorial\b"
    r"|\bpedagogical (overview|introduction)\b|\bthis article reviews\b", re.I)
ABS_WEAK = re.compile(
    r"(?<!from )\bthis perspective\b"
    r"|\bwe (give|provide|present|offer) (an? )?(brief |broad |comprehensive |concise |self-contained |critical |detailed |short )?"
    r"(overview|survey|perspective)\b"
    r"|\b(here|herein),? we survey\b|\bwe (review|survey)\b|\b(is|are) (briefly )?reviewed\b"
    r"|\bwe (summari[sz]e|highlight|discuss) (the )?(recent|current|latest) (progress|advances|developments|state)\b"
    r"|\b(this|our) (article|paper) (surveys|summari[sz]es|reviews)\b", re.I)
SHORT_ABSTRACT_VENUES = {"Science", "Nature", "Science Advances"}
SHORT_ABSTRACT_CHARS = 300   # Minimum non-teaser abstract length for short-form news venues


def text_kind(title: str, abstract: str) -> tuple[str | None, str]:
    if TITLE_TUTORIAL.search(title):
        return "tutorial", "title"
    m = TITLE_REVIEW.search(title)
    if m:
        w = m.group(0).lower()
        return ("perspective" if "perspective" in w or "prospect" in w or "outlook" in w else "review"), "title"
    m = ABS_CASED.search(abstract) or ABS_STRONG.search(abstract)
    if m:
        w = m.group(0).lower()
        kind = "tutorial" if "tutorial" in w else "perspective" if "perspective" in w else "review"
        return kind, "abstract"
    return None, ""


def is_journal_staff_only(author_affiliations: list[list[str]], venue: str = "") -> bool:
    """True when every author on the paper is affiliated solely with a nature.com journal-staff URL."""
    if not author_affiliations:
        return False
    venue_low = (venue or "").strip().lower()
    has_nature_url = False
    for strings in author_affiliations:
        cleaned = [s.strip() for s in strings if isinstance(s, str) and s.strip()]
        if not cleaned:
            return False
        for s in cleaned:
            if JOURNAL_STAFF_URL_RE.search(s):
                has_nature_url = True
            elif venue_low and s.lower() == venue_low:
                continue
            else:
                return False
    return has_nature_url


# Generic bibliographic research labels (e.g. PubMed/EuropePMC "Journal Article" or APS generic "article")
# must not short-circuit strong OpenAlex, DOI, title, or abstract non-research signals.
_GENERIC_PUBLISHER_RESEARCH = frozenset({
    ("pubmed", "journal article"),
    ("pubmed", "article"),
    ("europepmc", "journal article"),
    ("europepmc", "article"),
    ("aps", "article"),
})


def classify(row: dict, override: dict | None) -> tuple[str, str]:
    """→ (kind, reason)."""
    if override:
        return override["kind"], "override" + (f": {override['note']}" if override.get("note") else "")
    if row.get("is_retracted"):
        return "erratum", "retracted"
    rw_nature = (row.get("retraction_watch_nature") or "").strip().lower()
    if rw_nature == "retraction":
        return "erratum", "Retraction Watch"
    if row.get("is_erratum_crossref"):
        return "erratum", "Crossref update-to correction"
    doi = row["doi"]
    title = clean_title(row["title"])
    abstract = row["abstract"]
    authors = row.get("authors") or 0
    if TITLE_JST.search(title):
        return "other", "JST machine-translation stub"
    if not doi and TITLE_NIST_STUB.search(title):
        return "other", "NIST web-scrape stub"
    if TITLE_DATASET_STUB.search(title):
        return "other", "dataset stub"
    if row.get("accepted_manuscript_stub") and not abstract:
        return "other", "accepted-manuscript stub"
    generic_pub_reason = ""
    if row["ptype"] and row["pstatus"] == "ok":
        psource = (row["psource"] or "").strip().lower()
        ptype_low = row["ptype"].strip().lower()
        k = publisher_kind(psource, row["ptype"])
        if k:
            if k != "research":
                return k, f"publisher ({row['psource']}): {row['ptype']}"
            if (psource, ptype_low) in _GENERIC_PUBLISHER_RESEARCH:
                generic_pub_reason = f"publisher ({row['psource']}): {row['ptype']}"
            elif authors > 0 and not row.get("journal_staff_only"):
                return k, f"publisher ({row['psource']}): {row['ptype']}"
    wt = row["work_type"]
    if wt in OPENALEX_KIND:
        return OPENALEX_KIND[wt], f"OpenAlex type: {wt}"
    if row.get("journal_staff_only"):
        return "editorial", "journal-staff affiliation"
    dois = [d for d in (doi, (row.get("canonical_doi") or "").strip().lower()) if d]
    if any(NATURE_NEWS.search(d) for d in dois):
        return "news", "DOI: Nature news"
    if any(NATURE_LEGACY_NEWS.search(d) for d in dois):
        return "news", "DOI: Nature legacy news"
    if any(NATURE_LEGACY_MAGAZINE.search(d) for d in dois):
        return "news", "DOI: Nature magazine item"
    if any(APS_ERRATUM.search(d) for d in dois):
        return "erratum", "DOI: APS erratum"
    if any(SCIENCE_SHORT.search(d) for d in dois):
        return "news", "DOI: Science short item"
    if any(QUANTUM_VIEWS.search(d) for d in dois):
        return "perspective", "DOI: Quantum Views"
    if TITLE_ERRATUM.search(title):
        return "erratum", "title"
    if TITLE_WOS_ERRATUM.search(title):
        return "erratum", "title: vol/pg erratum stub"
    if TITLE_COMMENT.search(title):
        return "comment", "title"
    if TITLE_EDITORIAL.search(title):
        return "editorial", "title"
    if TITLE_CONF_FRONTMATTER.search(title):
        return "editorial", "title: conference front matter"
    if TITLE_COLLOQUIUM.search(title):
        return "review", "title"
    if TITLE_PERSPECTIVE_PREFIX.search(title):
        return "perspective", "title"
    if (row["venue"] == "Quantum Science and Technology" or any(d.startswith("10.1088/2058-9565/") for d in dois)) and TITLE_QST_FOCUS.search(title):
        return "editorial", "title: QST focus issue"
    if ABS_ERRATUM.search(abstract):
        return "erratum", "abstract"
    if ABS_COMMENT.search(abstract):
        return "comment", "abstract"
    k, where = text_kind(title, abstract)
    if k:
        return k, where
    if authors <= 0:
        return "other", "no authors"
    if row["venue"] in SHORT_ABSTRACT_VENUES and abstract and len(abstract) < SHORT_ABSTRACT_CHARS:
        return "news", f"teaser abstract ({len(abstract)} chars)"
    if any(d.startswith("10.1126/science.") for d in dois) and not abstract and authors <= 1 and not row["arxiv"]:
        return "news", "Science item without abstract, ≤1 author"
    if any(d.startswith(NATURE_PORTFOLIO_PREFIXES) for d in dois) and not abstract and authors <= 1 and not row["arxiv"]:
        return "perspective", "Nature journal item without abstract, ≤1 author"
    if (not dois and row["venue"].lower().startswith("nature") and not abstract and authors <= 1 and not row["arxiv"]):
        return "news", "Nature no-DOI item without abstract, ≤1 author"
    first_page = (row.get("first_page") or "").strip()
    last_page = (row.get("last_page") or "").strip()
    if ((row["venue"] in SHORT_ABSTRACT_VENUES or any(d.startswith(("10.1038/", "10.1126/")) for d in dois))
            and first_page and last_page and first_page == last_page
            and not abstract and authors <= 1 and not row["arxiv"]):
        return "news", "1-page item without abstract, ≤1 author"
    if ((row["venue"] in SHORT_ABSTRACT_VENUES or any(d.startswith(("10.1038/", "10.1126/")) for d in dois))
            and not abstract and authors <= 1 and not row["arxiv"] and row.get("reference_count") == 0):
        return "news", "zero-reference item without abstract, ≤1 author"
    return "research", generic_pub_reason


def _parse_aff_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [s for s in parsed if isinstance(s, str)]
    except (TypeError, ValueError):
        pass
    return []


def _load_journal_staff_papers(conn, venues_by_pid: dict[str, str]) -> set[str]:
    candidates = [
        r[0]
        for r in conn.execute(
            """SELECT DISTINCT paper_id FROM authorships
               WHERE LOWER(COALESCE(raw_affiliation_strings, '')) LIKE '%nature.com/%'
                  OR LOWER(COALESCE(raw_affiliation_strings, '')) LIKE '%@nature.com%'"""
        )
    ]
    if not candidates:
        return set()
    by_paper: dict[str, list[list[str]]] = defaultdict(list)
    for i in range(0, len(candidates), 500):
        chunk = candidates[i:i + 500]
        marks = ",".join("?" * len(chunk))
        for pid, raw_affs in conn.execute(
            f"SELECT paper_id, raw_affiliation_strings FROM authorships WHERE paper_id IN ({marks})",
            chunk,
        ):
            by_paper[pid].append(_parse_aff_list(raw_affs))
    return {
        pid
        for pid, aff_lists in by_paper.items()
        if is_journal_staff_only(aff_lists, venues_by_pid.get(pid, ""))
    }


def load_rows(conn, *, raw: bool = False) -> list[dict]:
    """Every staged paper with what the rules read. ``raw``: each copy's own metadata; otherwise with the values its
    set-aside copies add (deduplication's paper_coalesced, through the *_effective views)."""
    papers, text = ("papers", "paper_text") if raw else ("papers_effective", "paper_text_effective")
    has_pub = conn.execute("SELECT 1 FROM sqlite_master WHERE name='paper_publisher_types'").fetchone()
    precedence = " ".join(f"WHEN '{src}' THEN {i}" for i, src in enumerate(SOURCE_ORDER))
    # The publisher type of the first source (in SOURCE_ORDER) that typed the paper.
    join = (f"""LEFT JOIN (
                  SELECT paper_id, source, publisher_type, status,
                         ROW_NUMBER() OVER (PARTITION BY paper_id ORDER BY CASE source {precedence} ELSE 99 END) AS n
                  FROM paper_publisher_types WHERE status = 'ok'
                ) pt ON pt.paper_id = p.paper_id AND pt.n = 1""" if has_pub else "")
    pub = "pt.source, pt.publisher_type, pt.status" if has_pub else "NULL, NULL, NULL"
    rows = conn.execute(f"""
        SELECT p.paper_id, p.title, p.venue_name, LOWER(COALESCE(p.doi, '')), p.total_authors,
               p.first_page, p.last_page,
               t.work_type, t.abstract_openalex, t.arxiv_abstract, t.abstract_crossref, t.abstract_fallback,
               t.arxiv_id, COALESCE(t.is_retracted, 0), COALESCE(t.is_erratum_crossref, 0), t.reference_count,
               LOWER(COALESCE(t.canonical_doi, '')), {pub}
        FROM {papers} p LEFT JOIN {text} t USING (paper_id) {join}""").fetchall()

    venues_by_pid = {r[0]: (r[2] or "") for r in rows}
    staff_only_pids = _load_journal_staff_papers(conn, venues_by_pid)
    all_dois = {
        d
        for r in rows
        for raw in (r[3], r[16])
        if (d := normalize_doi(raw))
    }
    rw_map = retraction_watch_client.lookup_retractions(all_dois) if all_dois else {}

    out = []
    for (
        pid, title, venue, doi, authors, first_page, last_page, work_type, ab_oa, ab_ax, ab_cr, ab_fb,
        arxiv, is_retracted, is_erratum_cr, ref_count, canon_doi, psource, ptype, pstatus,
    ) in rows:
        abstract = best_abstract(ab_oa, ab_ax, ab_cr, ab_fb)
        raw_oa_clean = clean_abstract(ab_oa)
        accepted_stub = bool(not abstract and raw_oa_clean and is_placeholder_abstract(raw_oa_clean))
        norm_doi = normalize_doi(doi)
        norm_canon = normalize_doi(canon_doi)
        rw = rw_map.get(norm_doi) or (rw_map.get(norm_canon) if norm_canon else None)
        out.append({
            "paper_id": pid,
            "title": clean_title(title),
            "venue": venue or "",
            "doi": doi or "",
            "canonical_doi": norm_canon,
            "authors": authors,
            "first_page": first_page,
            "last_page": last_page,
            "work_type": work_type,
            "abstract": abstract,
            "accepted_manuscript_stub": accepted_stub,
            "arxiv": arxiv,
            "is_retracted": bool(is_retracted),
            "is_erratum_crossref": bool(is_erratum_cr),
            "reference_count": ref_count,
            "retraction_watch_nature": rw["nature"] if rw else None,
            "retraction_watch_reason": rw["reason"] if rw else None,
            "journal_staff_only": pid in staff_only_pids,
            "psource": psource,
            "ptype": ptype,
            "pstatus": pstatus,
        })
    return out


def load_overrides(conn) -> tuple[dict, list[str]]:
    """Overrides keyed by the paper's current staging id (found by DOI when OpenAlex has changed the id), and the
    entries that match no paper."""
    if not OVERRIDES.exists():
        return {}, []
    data = json.loads(OVERRIDES.read_text(encoding="utf-8"))
    ids = PaperIds(conn)
    out, unmatched = {}, []
    for pid, o in data.get("papers", {}).items():
        if o.get("kind") not in KINDS:
            raise ValueError(f"{OVERRIDES.name}: {pid} has unknown kind {o.get('kind')!r} (use one of {KINDS})")
        current = ids.resolve(pid, o.get("doi"))
        if current:
            out[current] = o
        else:
            unmatched.append(pid)
    return out, unmatched


def write_report(rows, results, weak_unreviewed):
    by_kind = Counter(k for k, _ in results.values())
    by_reason = defaultdict(Counter)
    for pid, (k, reason) in results.items():
        if k != "research":
            label = reason if reason.startswith("publisher") else re.sub(r"\s*\(.*?\)", "", reason.split(":")[0])
            by_reason[k][label] += 1
    n = len(rows)
    lines = [f"# Article types — {datetime.now(timezone.utc):%Y-%m-%d}", "",
             f"{n:,} papers in staging; **{by_kind['research']:,} research** "
             f"({by_kind['research'] / max(n, 1):.1%}) are served. The rest stay in staging only.", "",
             "| Kind | Papers | Evidence |", "|---|---:|---|"]
    for k in KINDS[1:]:
        if by_kind[k]:
            ev = ", ".join(f"{r} {c}" for r, c in by_reason[k].most_common(6))
            lines.append(f"| {k} | {by_kind[k]:,} | {ev} |")
    lines += ["", f"## Weak hits not yet decided ({len(weak_unreviewed)})", "",
              "Wording that is sometimes a review (\"we review…\"). Counted as research until decided in "
              "`data/article_overrides.json`.", ""]
    sorted_weak = sorted(
        weak_unreviewed,
        key=lambda r: (r.get("reference_count") is None, -(r.get("reference_count") or 0), r["venue"], r["paper_id"]),
    )
    for r in sorted_weak:
        ref_note = f" (refs: {r['reference_count']})" if r.get("reference_count") is not None else ""
        lines.append(f"- `{r['paper_id']}` {r['venue']}{ref_note}: {r['title'][:120]}")
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--raw", action="store_true", help="judge each copy on its own metadata (the pass before dedupe)")
    ap.add_argument("--report-only", action="store_true")
    args = ap.parse_args()
    init_db()
    with open_staging() as conn:
        rows = load_rows(conn, raw=args.raw)
        overrides, unknown = load_overrides(conn)
        results, weak_unreviewed, eoc_rows = {}, [], []
        for r in rows:
            results[r["paper_id"]] = classify(r, overrides.get(r["paper_id"]))
            if (r.get("retraction_watch_nature") or "").strip().lower() == "expression of concern":
                eoc_rows.append(r)
            if results[r["paper_id"]][0] == "research" and r["paper_id"] not in overrides and ABS_WEAK.search(r["abstract"]):
                weak_unreviewed.append(r)
        if unknown:
            logger.warning(f"{len(unknown)} override(s) name papers not in staging: {unknown[:5]}")
        if eoc_rows:
            sample = ", ".join(f"{r['paper_id']} ({r['doi']})" for r in eoc_rows[:5])
            logger.warning(f"Retraction Watch Expression of Concern on {len(eoc_rows)} paper(s): {sample}")

        counts = Counter(k for k, _ in results.values())
        logger.info("Article kinds: " + ", ".join(f"{k} {counts[k]}" for k in KINDS if counts[k]))
        logger.info(f"Weak review wording, undecided (counted as research): {len(weak_unreviewed)}")
        write_report(rows, results, weak_unreviewed)
        if args.report_only:
            return
        conn.execute("DROP TABLE IF EXISTS paper_classes")
        conn.execute("""
          CREATE TABLE paper_classes (
            paper_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,            -- research | review | perspective | tutorial | news | editorial | comment | erratum | other
            is_research INTEGER NOT NULL,  -- 1 = served and counted; 0 = kept in staging only
            reason TEXT)""")
        conn.executemany("INSERT INTO paper_classes VALUES (?, ?, ?, ?)",
                         [(pid, k, int(k == "research"), reason) for pid, (k, reason) in results.items()])
    logger.info(f"staging.paper_classes written; report: {REPORT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
