"""
Deduplicate OpenAlex works representing the same paper within the configured scope.

Groups duplicate copies across four passes:
  1. Exact normalized DOI or DataCite/OpenAIRE-resolved ``canonical_doi`` match.
  2. Exact verified arXiv ID match (``paper_text.arxiv_status = 'ok'``).
  3. Identical normalized title (>=20 chars, >=3 words) with overlapping author surnames
     (catches institutional repository DOIs such as RWTH/FZJ/Zenodo/GSI/DESY, APS/IOP/Quantum
     dual DOIs, and wrong-venue ``doi IS NULL`` copies, while keeping distinct papers that happen
     to share a title by different authors separate).
  4. Near-duplicate detection within the same venue (or involving an off-prefix/missing DOI) and
     ``|year_1 - year_2| <= 1`` using high embedding cosine similarity and/or high title similarity
     plus author overlap (or single-venue same-year Anonymous stub matching at cosine >= 0.988),
     guarded against sequels/companion papers (I vs II, five vs six, noisy vs noiseless, etc.).

Keeps one canonical work per group (preferring primary research, matching the venue's configured
publisher ``doi_prefix``, having a DOI, most authors with OpenAlex IDs, most attributed authors,
most total authors, and lowest ``paper_id``) and records extra copies in ``staging.duplicate_papers``.
What the extra copies hold and the kept one lacks (a DOI, an abstract, a verified arXiv link, a retraction flag, ...)
goes to ``staging.paper_coalesced``; the raw tables are never changed, so every run decides from the same data.
Recomputed by every ``make dedupe``, which then classifies and embeds the kept papers again with those values.
"""
from __future__ import annotations

from difflib import SequenceMatcher
import html
import logging
import re
import unicodedata
from collections import defaultdict

import numpy as np

from pipeline.core.identifiers import normalize_doi as _norm_doi, normalize_pmcid, normalize_pmid
from pipeline.core.placeholders import is_placeholder_name
from pipeline.core.scope import load_scope
from pipeline.core.text import surname_key
from pipeline.db.connection import open_staging

logger = logging.getLogger("merge.duplicates")

_TAG_RE = re.compile(r"<[^>]+>")
_MIN_TITLE_CHARS = 20
_MIN_TITLE_WORDS = 3

_PASS4_EMB_HIGH = 0.988
_PASS4_EMB_TITLE_MIN = 0.975
_PASS4_AUTH_JACCARD = 0.75
_PASS4_TITLE_JACCARD = 0.85
_PASS4_TITLE_SEQ = 0.88
_PASS4_HIGH_EMB_SEQ = 0.75
_PASS4_HIGH_EMB_JACCARD = 0.65

_ROMAN_PART_TOKENS = frozenset({"i", "ii", "iii", "iv", "v", "vi"})
_NUMBER_TOKENS = frozenset({
    "0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10",
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "first", "second", "third", "fourth", "fifth",
    "1d", "2d", "3d", "4d", "single", "double", "triple", "twofold", "threefold",
})
_ASYMMETRIC_DISTINCT_TOKENS = frozenset({
    "comment", "reply", "erratum", "errata", "corrigendum", "addendum", "retraction",
    "further", "revisited", "continued", "part", "supplement", "supplementary",
})
_OPPOSING_QUALIFIERS = (
    ("noisy", "noiseless"),
    ("upper", "lower"),
    ("comment", "reply"),
    ("fermions", "bosons"),
    ("fermion", "boson"),
    ("fermionic", "bosonic"),
    ("equal", "unequal"),
    ("linear", "nonlinear"),
    ("symmetric", "asymmetric"),
    ("bright", "dark"),
    ("finite", "infinite"),
    ("active", "passive"),
    ("static", "dynamic"),
    ("discrete", "continuous"),
    ("bipartite", "tripartite"),
    ("bipartite", "multipartite"),
    ("open", "closed"),
    ("weak", "strong"),
    ("short", "long"),
    ("fast", "slow"),
    ("positive", "negative"),
    ("left", "right"),
    ("forward", "backward"),
    ("direct", "indirect"),
    ("classical", "quantum"),
)


def _norm_title(title: str | None) -> str:
    text = title or ""
    for _ in range(3):
        u = html.unescape(text)
        if u == text:
            break
        text = u
    text = _TAG_RE.sub(" ", text).replace("$", "")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", text))


def _surname(name: str | None) -> str:
    return "" if not name or is_placeholder_name(name) else surname_key(name)


def _authors_overlap(s1: set[str], s2: set[str]) -> bool:
    if not s1 or not s2:
        return False
    shared = len(s1 & s2)
    min_shared = 2 if min(len(s1), len(s2)) >= 3 else 1
    return shared >= min_shared and (shared / len(s1 | s2)) >= 0.5


def _authors_strong_overlap(s1: set[str], s2: set[str]) -> bool:
    if not s1 or not s2:
        return False
    shared = len(s1 & s2)
    min_shared = 2 if min(len(s1), len(s2)) >= 2 else 1
    return shared >= min_shared and (shared / len(s1 | s2)) >= _PASS4_AUTH_JACCARD


def _is_sequel_or_distinct(norm_t1: str, norm_t2: str) -> bool:
    """True when two similar titles differ by sequel markers, part numerals, explicit counts, or opposing qualifiers."""
    w1 = set(norm_t1.split())
    w2 = set(norm_t2.split())
    only1 = w1 - w2
    only2 = w2 - w1
    if not only1 and not only2:
        return False
    diff = only1 | only2
    if diff & _ASYMMETRIC_DISTINCT_TOKENS:
        return True
    if (only1 & _ROMAN_PART_TOKENS) and (only2 & _ROMAN_PART_TOKENS):
        return True
    if (only1 & _NUMBER_TOKENS) and (only2 & _NUMBER_TOKENS):
        return True
    for a, b in _OPPOSING_QUALIFIERS:
        if (a in only1 and b in only2) or (b in only1 and a in only2):
            return True
    return False


def _should_merge_near_duplicate(p1: dict, p2: dict, emb: float | None) -> bool:
    """Decide whether two candidate papers are near-duplicates (Pass 4)."""
    if p1["venue_id"] != p2["venue_id"] and p1["matches_pfx"] and p2["matches_pfx"]:
        return False
    if p1["year"] is not None and p2["year"] is not None and abs(p1["year"] - p2["year"]) > 1:
        return False
    t1, t2 = p1["norm_title"], p2["norm_title"]
    w1, w2 = p1["title_words"], p2["title_words"]
    if len(t1) < _MIN_TITLE_CHARS or len(t2) < _MIN_TITLE_CHARS or len(w1) < _MIN_TITLE_WORDS or len(w2) < _MIN_TITLE_WORDS:
        return False
    if _is_sequel_or_distinct(t1, t2):
        return False

    tj = len(w1 & w2) / max(len(w1 | w2), 1)
    sm = SequenceMatcher(None, t1, t2).ratio()
    s1, s2 = p1["surnames"], p2["surnames"]
    same_year = p1["year"] is not None and p1["year"] == p2["year"]

    # Incomplete OpenAlex stub records (e.g. APS 2025 short-DOI records with "Anonymous" authors)
    # share identical venue + year and near-1.0 embedding similarity with the full record.
    if (not s1 or not s2):
        return bool(
            p1["venue_id"] == p2["venue_id"]
            and same_year
            and emb is not None
            and emb >= _PASS4_EMB_HIGH
            and (sm >= _PASS4_HIGH_EMB_SEQ or tj >= _PASS4_HIGH_EMB_JACCARD)
        )

    if not _authors_strong_overlap(s1, s2):
        return False

    if emb is not None:
        if emb >= _PASS4_EMB_HIGH and (sm >= _PASS4_HIGH_EMB_SEQ or tj >= _PASS4_HIGH_EMB_JACCARD):
            return True
        if emb < _PASS4_EMB_TITLE_MIN:
            return False
        if tj >= _PASS4_TITLE_JACCARD and sm >= _PASS4_TITLE_SEQ:
            if p1["matches_pfx"] and p2["matches_pfx"] and not same_year:
                return False
            return True
        return False

    # Fallback when embeddings are unavailable (e.g., before `make embed`): require strong title match
    # and refuse merging two distinct canonical publisher DOIs from different years.
    if tj >= _PASS4_TITLE_JACCARD and sm >= _PASS4_TITLE_SEQ:
        if p1["matches_pfx"] and p2["matches_pfx"] and not same_year:
            return False
        return True
    return False


def _load_embeddings(conn, paper_ids: set[str]) -> dict[str, tuple[str, np.ndarray]]:
    """Return {paper_id: (model_id, unit_vec)} for in-scope embedded papers: each copy's vector of its own text, so
    a paper's comparison never depends on values an earlier run combined into it."""
    out: dict[str, tuple[str, np.ndarray]] = {}
    for pid, model, dim, blob in conn.execute("SELECT paper_id, model, dim, vec FROM paper_embeddings"):
        if pid not in paper_ids or not blob or not dim:
            continue
        vec = np.frombuffer(blob, dtype=np.float32, count=dim)
        norm = float(np.linalg.norm(vec))
        if norm > 0.0:
            out[pid] = (model, (vec / norm).astype(np.float32, copy=False))
    return out


def _pass4_near_duplicates(papers: dict[str, dict], embeddings: dict[str, tuple[str, np.ndarray]], find, union) -> None:
    """Union near-duplicate papers via embedding cosine and surname-indexed title similarity."""
    emb_sims: dict[tuple[str, str], float] = {}

    # Track component [min_year, max_year] so Pass 4 cannot transitively chain across |year_1 - year_2| > 1.
    comp_years: dict[str, tuple[int, int]] = {}
    for pid, info in papers.items():
        y = info.get("year")
        if y is None:
            continue
        root = find(pid)
        prev = comp_years.get(root)
        comp_years[root] = (y, y) if prev is None else (min(prev[0], y), max(prev[1], y))

    def union_bounded(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra == rb:
            return
        ya, yb = comp_years.get(ra), comp_years.get(rb)
        if ya is not None and yb is not None:
            lo, hi = min(ya[0], yb[0]), max(ya[1], yb[1])
            if hi - lo > 1:
                return
            merged_span = (lo, hi)
        else:
            merged_span = ya if ya is not None else yb
        union(ra, rb)
        new_root = find(ra)
        comp_years.pop(ra, None)
        comp_years.pop(rb, None)
        if merged_span is not None:
            comp_years[new_root] = merged_span

    # 4a. Fast blockwise cosine search for pairs with embedding cosine >= _PASS4_EMB_TITLE_MIN.
    by_model_venue: dict[tuple[str, str], list[str]] = defaultdict(list)
    by_model_all: dict[str, list[str]] = defaultdict(list)
    for pid in sorted(embeddings):
        model, _ = embeddings[pid]
        by_model_venue[(model, papers[pid]["venue_id"])].append(pid)
        by_model_all[model].append(pid)

    def _record_pair(a: str, b: str, sim: float) -> None:
        key = (a, b) if a < b else (b, a)
        prev = emb_sims.get(key)
        if prev is None or sim > prev:
            emb_sims[key] = sim

    for (model, _vid), pids in by_model_venue.items():
        if len(pids) < 2:
            continue
        E = np.vstack([embeddings[pid][1] for pid in pids])
        n = len(pids)
        for s in range(0, n, 1024):
            S = E[s:s + 1024] @ E.T
            for ii in range(S.shape[0]):
                gi = s + ii
                js = np.where(S[ii, gi + 1:] >= _PASS4_EMB_TITLE_MIN)[0] + gi + 1
                p_i = papers[pids[gi]]
                for gj in js:
                    p_j = papers[pids[int(gj)]]
                    if p_i["year"] is not None and p_j["year"] is not None and abs(p_i["year"] - p_j["year"]) > 1:
                        continue
                    _record_pair(pids[gi], pids[int(gj)], float(S[ii, int(gj)]))

    # Also check off-prefix / no-DOI embedded papers across all venues for wrong-venue repository copies.
    for model, all_pids in by_model_all.items():
        off_pids = [pid for pid in all_pids if not papers[pid]["matches_pfx"]]
        if not off_pids or len(all_pids) < 2:
            continue
        E_off = np.vstack([embeddings[pid][1] for pid in off_pids])
        E_all = np.vstack([embeddings[pid][1] for pid in all_pids])
        for s in range(0, len(off_pids), 256):
            S = E_off[s:s + 256] @ E_all.T
            for ii in range(S.shape[0]):
                pid_a = off_pids[s + ii]
                p_a = papers[pid_a]
                js = np.where(S[ii] >= _PASS4_EMB_TITLE_MIN)[0]
                for gj in js:
                    pid_b = all_pids[int(gj)]
                    if pid_a == pid_b:
                        continue
                    p_b = papers[pid_b]
                    if p_a["year"] is not None and p_b["year"] is not None and abs(p_a["year"] - p_b["year"]) > 1:
                        continue
                    _record_pair(pid_a, pid_b, float(S[ii, int(gj)]))

    for (pid_a, pid_b), sim in sorted(emb_sims.items()):
        if find(pid_a) == find(pid_b):
            continue
        if _should_merge_near_duplicate(papers[pid_a], papers[pid_b], sim):
            union_bounded(pid_a, pid_b)

    # 4b. Surname-indexed title-similarity pass (covers papers without embeddings or cross-checked pairs).
    by_venue_surname: dict[tuple[str, str], list[str]] = defaultdict(list)
    by_surname_all: dict[str, list[str]] = defaultdict(list)
    off_prefix_pids: list[str] = []
    for pid in sorted(papers):
        p = papers[pid]
        if len(p["norm_title"]) < _MIN_TITLE_CHARS or len(p["title_words"]) < _MIN_TITLE_WORDS or not p["surnames"]:
            continue
        if not p["matches_pfx"]:
            off_prefix_pids.append(pid)
        for s in p["surnames"]:
            by_venue_surname[(p["venue_id"], s)].append(pid)
            by_surname_all[s].append(pid)

    def _pair_emb(a: str, b: str) -> float | None:
        ea = embeddings.get(a)
        eb = embeddings.get(b)
        if ea and eb and ea[0] == eb[0]:
            return float(np.dot(ea[1], eb[1]))
        return None

    seen_pairs: set[tuple[str, str]] = set(emb_sims.keys())

    def _consider(pid_a: str, pid_b: str) -> None:
        if pid_a == pid_b:
            return
        key = (pid_a, pid_b) if pid_a < pid_b else (pid_b, pid_a)
        if key in seen_pairs:
            return
        seen_pairs.add(key)
        if find(pid_a) == find(pid_b):
            return
        p1, p2 = papers[pid_a], papers[pid_b]
        if p1["year"] is not None and p2["year"] is not None and abs(p1["year"] - p2["year"]) > 1:
            return
        w1, w2 = p1["title_words"], p2["title_words"]
        if abs(len(w1) - len(w2)) > 4:
            return
        if len(w1 & w2) / max(len(w1 | w2), 1) < _PASS4_TITLE_JACCARD:
            return
        if _should_merge_near_duplicate(p1, p2, _pair_emb(pid_a, pid_b)):
            union_bounded(pid_a, pid_b)

    for pids in by_venue_surname.values():
        if len(pids) < 2:
            continue
        for i in range(len(pids)):
            for j in range(i + 1, len(pids)):
                _consider(pids[i], pids[j])

    for pid_a in off_prefix_pids:
        for s in papers[pid_a]["surnames"]:
            for pid_b in by_surname_all.get(s, ()):
                _consider(pid_a, pid_b)


def find_duplicate_papers() -> int:
    """Fills staging.duplicate_papers; returns how many papers were set aside."""
    scope = load_scope()
    doi_prefixes = scope.doi_prefixes
    with open_staging() as conn:
        conn.execute("DELETE FROM duplicate_papers")
        conn.execute("DELETE FROM paper_coalesced")
        # The kept copy is preferably one classify_articles.py (run before this step, on each copy's own metadata)
        # counts as research.
        has_classes = bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'paper_classes'").fetchone())
        research = "COALESCE((SELECT is_research FROM paper_classes c WHERE c.paper_id = p.paper_id), 1)" if has_classes else "1"

        rows = conn.execute(f"""
            SELECT p.paper_id, p.title, p.year, p.venue_id, p.doi, t.canonical_doi, p.pmid, p.pmcid,
                   {research}, CASE WHEN t.arxiv_status = 'ok' THEN LOWER(t.arxiv_id) ELSE NULL END,
                   COUNT(DISTINCT CASE WHEN a.openalex_author_id IS NOT NULL AND a.openalex_author_id <> '' THEN a.author_id END),
                   COUNT(DISTINCT CASE WHEN a.openalex_institution_id IS NOT NULL THEN a.author_id END),
                   COUNT(DISTINCT a.author_id)
            FROM papers p
            LEFT JOIN authorships a ON a.paper_id = p.paper_id
            LEFT JOIN paper_text t ON t.paper_id = p.paper_id
            WHERE {scope.papers_sql('p')}
            GROUP BY p.paper_id""").fetchall()

        if not rows:
            logger.info("  ✓  Duplicate papers set aside: 0 copies of 0 papers")
            return 0

        papers: dict[str, dict] = {}
        by_doi: dict[str, list[str]] = defaultdict(list)
        by_arxiv: dict[str, list[str]] = defaultdict(list)
        by_pmid: dict[str, list[str]] = defaultdict(list)
        by_pmcid: dict[str, list[str]] = defaultdict(list)
        by_title: dict[str, list[str]] = defaultdict(list)

        for (
            pid, title, year, venue_id, raw_doi, raw_canon_doi, raw_pmid, raw_pmcid,
            is_research, arxiv_id, with_id, with_inst, total,
        ) in rows:
            doi = _norm_doi(raw_doi)
            canon_doi = _norm_doi(raw_canon_doi)
            pmid = normalize_pmid(raw_pmid) or ""
            pmcid = normalize_pmcid(raw_pmcid) or ""
            expected_pfx = doi_prefixes.get(venue_id)
            matches_pfx = bool(expected_pfx and doi.startswith(expected_pfx + "/"))
            nt = _norm_title(title)
            words = frozenset(nt.split())
            papers[pid] = {
                "paper_id": pid,
                "doi": doi,
                "canonical_doi": canon_doi,
                "year": year,
                "venue_id": venue_id,
                "is_research": int(is_research),
                "matches_pfx": matches_pfx,
                "with_id": int(with_id),
                "with_inst": int(with_inst),
                "total": int(total),
                "norm_title": nt,
                "title_words": words,
                "surnames": set(),
            }
            if doi:
                by_doi[doi].append(pid)
            if canon_doi and canon_doi != doi:
                by_doi[canon_doi].append(pid)
            if arxiv_id:
                by_arxiv[arxiv_id].append(pid)
            if pmid:
                by_pmid[pmid].append(pid)
            if pmcid:
                by_pmcid[pmcid].append(pid)
            if len(nt) >= _MIN_TITLE_CHARS and len(words) >= _MIN_TITLE_WORDS:
                by_title[nt].append(pid)

        # Load non-placeholder author surnames for all in-scope papers (used by Pass 3 and Pass 4).
        for pid, raw_name, disp_name in conn.execute(
            f"""SELECT a.paper_id, a.raw_author_name, au.name
                FROM authorships a
                JOIN papers p ON p.paper_id = a.paper_id
                LEFT JOIN authors au ON au.author_id = a.author_id
                WHERE {scope.papers_sql('p')}"""
        ):
            if pid not in papers:
                continue
            s = _surname(raw_name) or _surname(disp_name)
            if s:
                papers[pid]["surnames"].add(s)

        parent: dict[str, str] = {}

        def find(x: str) -> str:
            while parent.get(x, x) != x:
                parent[x] = parent.get(parent[x], parent[x])
                x = parent[x]
            return x

        def union(a: str, b: str) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                if ra < rb:
                    parent[rb] = ra
                else:
                    parent[ra] = rb

        # Pass 1: exact normalized DOI or DataCite/OpenAIRE-resolved canonical_doi.
        for grp in by_doi.values():
            if len(grp) > 1:
                first = grp[0]
                for other in grp[1:]:
                    union(first, other)

        # Pass 2: verified arXiv ID, PMID, and PMCID exact matches.
        for bucket in (by_arxiv, by_pmid, by_pmcid):
            for grp in bucket.values():
                if len(grp) > 1:
                    first = grp[0]
                    for other in grp[1:]:
                        union(first, other)

        # Pass 3: identical normalized title + overlapping author surnames.
        for grp in by_title.values():
            if len(grp) < 2:
                continue
            for i in range(len(grp)):
                p1 = papers[grp[i]]
                for j in range(i + 1, len(grp)):
                    p2 = papers[grp[j]]
                    if find(p1["paper_id"]) == find(p2["paper_id"]):
                        continue
                    # Two separate canonical publisher DOIs >2 years apart are unlikely to be duplicate records.
                    if (p1["matches_pfx"] and p2["matches_pfx"]
                            and p1["year"] is not None and p2["year"] is not None
                            and abs(p1["year"] - p2["year"]) > 2):
                        continue
                    if _authors_overlap(p1["surnames"], p2["surnames"]):
                        union(p1["paper_id"], p2["paper_id"])

        # Pass 4: near-duplicate detection (e.g. APS 2025 short/dotted DOI pairs with minor title edits).
        embeddings = _load_embeddings(conn, set(papers))
        _pass4_near_duplicates(papers, embeddings, find, union)

        groups: dict[str, list[dict]] = defaultdict(list)
        for pid, info in papers.items():
            groups[find(pid)].append(info)

        def rank_key(info: dict):
            return (
                -info["is_research"],
                -int(info["matches_pfx"]),
                -int(bool(info["doi"])),
                -info["with_id"],
                -info["with_inst"],
                -info["total"],
                info["paper_id"],
            )

        paper_cols = ("doi", "publication_date", "first_page", "last_page", "pmid", "pmcid")
        scalar_pt_cols = ("abstract_openalex", "abstract_crossref", "abstract_fallback", "canonical_doi",
                          "referenced_works", "grants", "reference_count")
        flag_pt_cols = ("is_retracted", "is_erratum_crossref")
        arxiv_pt_cols = ("arxiv_id", "arxiv_title", "arxiv_abstract", "arxiv_primary", "arxiv_categories",
                         "arxiv_title_match", "arxiv_status")
        all_pt = scalar_pt_cols + flag_pt_cols + arxiv_pt_cols

        def _filled(value) -> bool:
            return value is not None and str(value).strip() != ""

        def _coalesced_values(keep_id: str, dup_ids: list[str]) -> dict[str, object]:
            """What the set-aside copies hold and the kept copy lacks: the first copy's (by id) value of each empty
            paper field and text field, a retraction or erratum flag any copy has, and a verified arXiv link."""
            out: dict[str, object] = {}
            marks = ",".join("?" * len(dup_ids))
            sel = ", ".join(paper_cols)
            keep_vals = conn.execute(f"SELECT {sel} FROM papers WHERE paper_id = ?", (keep_id,)).fetchone()
            dup_rows = conn.execute(f"SELECT {sel} FROM papers WHERE paper_id IN ({marks}) ORDER BY paper_id",
                                    dup_ids).fetchall()
            for i, col in enumerate(paper_cols):
                if not _filled(keep_vals[i]):
                    donor = next((d[i] for d in dup_rows if _filled(d[i])), None)
                    if donor is not None:
                        out[col] = donor

            sel_pt = ", ".join(all_pt)
            dup_pt = conn.execute(f"SELECT {sel_pt} FROM paper_text WHERE paper_id IN ({marks}) ORDER BY paper_id",
                                  dup_ids).fetchall()
            if not dup_pt:
                return out
            keep_row = conn.execute(f"SELECT {sel_pt} FROM paper_text WHERE paper_id = ?", (keep_id,)).fetchone()
            keep = dict(zip(all_pt, keep_row)) if keep_row else dict.fromkeys(all_pt)
            for col in scalar_pt_cols:
                if not _filled(keep[col]):
                    i = all_pt.index(col)
                    donor = next((d[i] for d in dup_pt if _filled(d[i])), None)
                    if donor is not None:
                        out[col] = donor
            for col in flag_pt_cols:
                i = all_pt.index(col)
                if keep[col] != 1 and any(d[i] == 1 for d in dup_pt):
                    out[col] = 1
            if keep["arxiv_status"] != "ok":
                status_i, id_i = all_pt.index("arxiv_status"), all_pt.index("arxiv_id")
                donor = next((d for d in dup_pt if d[status_i] == "ok" and d[id_i]), None)
                if donor is None and not keep["arxiv_id"]:
                    donor = next((d for d in dup_pt if d[id_i]), None)
                if donor is not None:
                    for col in arxiv_pt_cols:
                        val = donor[all_pt.index(col)]
                        if val is not None:
                            out[col] = val
            return out

        found: list[tuple[str, str, str | None]] = []
        coalesced = 0
        for grp in groups.values():
            if len(grp) < 2:
                continue
            grp.sort(key=rank_key)
            keep = grp[0]
            ref_doi = keep["doi"] or keep["canonical_doi"] or next((g["doi"] for g in grp if g["doi"]), None)
            dup_ids = [dup["paper_id"] for dup in grp[1:]]
            values = _coalesced_values(keep["paper_id"], dup_ids)
            if values:
                cols = ", ".join(values)
                conn.execute(f"INSERT INTO paper_coalesced (paper_id, {cols}) VALUES (?{', ?' * len(values)})",
                             [keep["paper_id"], *values.values()])
                coalesced += 1
            for dup in grp[1:]:
                found.append((dup["paper_id"], keep["paper_id"], ref_doi))

        found.sort()
        conn.executemany("INSERT INTO duplicate_papers (paper_id, canonical_paper_id, doi) VALUES (?, ?, ?)", found)
    logger.info(f"  ✓  Duplicate papers set aside: {len(found):,} copies of {len({c for _, c, _ in found}):,} papers "
                f"({coalesced:,} kept paper(s) take values from their copies)")
    return len(found)
