from __future__ import annotations

import json
import logging
import re
from collections import defaultdict

import numpy as np

from pipeline.clients import orcid_client
from pipeline.clients.ror_client import bare_ror_id
from pipeline.core import embedding
from pipeline.core.author import AuthorRecord
from pipeline.core.disambiguation import has_latin_letters, is_initials, name_parts, orcid_names_compatible
from pipeline.core.identifiers import clean_arxiv_id, normalize_doi
from pipeline.core.placeholders import is_consortium_name, is_placeholder_name
from pipeline.db.connection import open_staging
from pipeline.stages.affiliations import normalized as norm_affil

logger = logging.getLogger(__name__)

# Cap paper author list size when building coauthor edges so giant mega-collaborations
# (e.g. 40+ author consortium papers) don't create spurious coauthor ties.
MAX_COAUTHOR_PAPER_SIZE = 40
MAX_PAPER_EMBEDDINGS_PER_AUTHOR = 16

_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})\b")
_ROLE_EMAIL_LOCAL_PREFIXES = frozenset({
    "info", "admin", "administrator", "contact", "office", "support", "help", "helpdesk",
    "editorial", "editor", "editors", "quantum", "physics", "lab", "team", "group",
    "press", "media", "communications", "comms", "webmaster", "postmaster", "noreply",
    "no-reply", "secretary", "secretariat", "director", "chair", "dean", "head",
    "research", "science", "academic", "admissions", "careers", "jobs", "hr", "legal",
    "privacy", "security", "sales", "marketing", "hello", "enquiries", "inquiries",
    "feedback", "service", "services", "general", "mail", "email", "correspondence",
})


def _extract_personal_emails(text: str | None) -> set[str]:
    """Extract lowercased personal email addresses from an affiliation string (excluding shared/role mailboxes)."""
    if not text or "@" not in text:
        return set()
    found = {m.lower() for m in _EMAIL_RE.findall(text)}
    # Skip multi-email strings (often shared corresponding-author blocks on multi-author papers).
    if len(found) != 1:
        return set()
    addr = next(iter(found))
    local = addr.split("@", 1)[0]
    base_local = re.sub(r"\d+$", "", local)
    if local in _ROLE_EMAIL_LOCAL_PREFIXES or base_local in _ROLE_EMAIL_LOCAL_PREFIXES:
        return set()
    return {addr}


def _normalize_grant_key(funder: str | None, award_id: str | None) -> str | None:
    """Normalize a grant ``(funder, award_id)`` pair into a compact deduplicated key, dropping placeholder or uninformative award IDs."""
    if not award_id or not isinstance(award_id, str):
        return None
    norm_aw = re.sub(r"[^A-Z0-9]+", "", award_id.strip().upper())
    if len(norm_aw) < 5 or not any(ch.isdigit() for ch in norm_aw) or len(set(norm_aw)) <= 1:
        return None
    if norm_aw in {"12345", "123456", "00000", "99999"}:
        return None
    if len(norm_aw) <= 6 and norm_aw.isdigit():
        fslug = re.sub(r"[^A-Z0-9]+", "", (funder or "").strip().upper())[:24]
        return f"{fslug}:{norm_aw}" if fslug else None
    return norm_aw


def _pick_best_raw_name(candidates: list[str]) -> str | None:
    valid = [c.strip() for c in candidates if c and c.strip() and not is_placeholder_name(c)]
    if not valid:
        return None
    return min(valid, key=lambda n: (
        not has_latin_letters(n),
        is_initials(name_parts(n)[:-1]) if name_parts(n) else True,
        -len(n),
        n,
    ))


def build_author_records(
    *,
    use_canonical: bool = True,
    mask_orcids: set[str] | None = None,
    ignore_corrected_insts: bool = False,
    geometry: dict | None = None,
) -> list[AuthorRecord]:
    """Build enriched AuthorRecord objects from staging.

    Pass ``use_canonical=False``, ``mask_orcids=...``, and ``ignore_corrected_insts=True``
    for leak-free offline benchmarks such as ``measure_merges.py`` so masked authors receive
    neither ORCID-derived names/employments nor post-merge gravity institution corrections.
    """
    logger.info("    [Load] Loading base author records...")
    author_expr = "COALESCE(au.canonical_author_id, a.author_id)" if use_canonical else "a.author_id"
    masked = set(mask_orcids) if mask_orcids else set()
    rows: dict[str, AuthorRecord] = {}
    with open_staging() as conn:
        c = conn.cursor()
        # Tables later steps create (paper_subtopics: make topics) exist once those steps have run.
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        cleared_aids = {r[0] for r in c.execute("SELECT author_id FROM cleared_orcids")}

        c.execute("SELECT author_id, name, orcid, orcid_latin_name FROM authors")
        for aid, name, orcid, orcid_latin in c:
            eff_orcid = None if (aid in cleared_aids or aid in masked) else orcid
            rec = AuthorRecord(id=aid, name=name or "", orcid=eff_orcid)
            if (eff_orcid and orcid_latin and isinstance(orcid_latin, str)
                    and has_latin_letters(orcid_latin) and not is_placeholder_name(orcid_latin)):
                latin_parts = name_parts(orcid_latin)
                if latin_parts:
                    if not has_latin_letters(rec.name):
                        rec.name_parts = latin_parts
                        rec.raw_name = orcid_latin.strip()
                    elif (rec.name_parts and is_initials(rec.name_parts[:-1])
                          and not is_initials(latin_parts[:-1])
                          and orcid_names_compatible(rec.name, orcid_latin)):
                        rec.name_parts = latin_parts
                        rec.raw_name = orcid_latin.strip()
            rows[aid] = rec

        # Backfill printed raw_author_name when display_name is 'Anonymous' or non-Latin.
        raw_names_by_auth: dict[str, list[str]] = defaultdict(list)
        c.execute(f"""
            SELECT {author_expr}, a.raw_author_name
            FROM authorships a
            JOIN authors au ON a.author_id = au.author_id
            WHERE a.raw_author_name IS NOT NULL AND a.raw_author_name <> ''
              AND a.paper_id NOT IN (SELECT paper_id FROM duplicate_papers)
        """)
        for aid, rname in c:
            if aid in rows:
                raw_names_by_auth[aid].append(rname)
        for aid, cands in raw_names_by_auth.items():
            rec = rows[aid]
            best = _pick_best_raw_name(cands)
            if not best:
                continue
            rec.raw_name = best
            if is_placeholder_name(rec.name) and not is_consortium_name(rec.name):
                rec.name = best
                rec.name_parts = name_parts(best)
                rec.is_rescued_anonymous = True
            elif not has_latin_letters(rec.name) and has_latin_letters(best):
                # Prefer printed Latin name for tokenization when display_name is CJK/Cyrillic.
                rec.name_parts = name_parts(best)

        logger.info("    [Enrich] Enriching concepts, years, and papers...")
        paper_dois_map: dict[str, set[str]] = defaultdict(set)
        paper_arxiv_map: dict[str, set[str]] = defaultdict(set)
        c.execute(f"""
            SELECT {author_expr}, p.paper_id, p.topics, p.doi, p.year
            FROM authorships a
            JOIN authors au ON a.author_id = au.author_id
            JOIN papers_effective p ON a.paper_id = p.paper_id
            WHERE a.paper_id NOT IN (SELECT paper_id FROM duplicate_papers)
        """)
        for aid, pid, topics, raw_doi, year in c:
            if aid in rows:
                rec = rows[aid]
                rec.paper_ids.add(pid)
                if year is not None:
                    yr = int(year)
                    rec.year_min = yr if rec.year_min is None else min(rec.year_min, yr)
                    rec.year_max = yr if rec.year_max is None else max(rec.year_max, yr)
                if topics:
                    for t in topics.split(","):
                        if t.strip():
                            rec.concepts.add(t.strip())
                ndoi = normalize_doi(raw_doi)
                if ndoi:
                    paper_dois_map[pid].add(ndoi)
                    ax = clean_arxiv_id(ndoi)
                    if ax:
                        paper_arxiv_map[pid].add(ax)

        for pid, cdoi, ax_id in c.execute(
            "SELECT paper_id, canonical_doi, arxiv_id FROM paper_text_effective "
            "WHERE canonical_doi IS NOT NULL OR arxiv_id IS NOT NULL"
        ):
            nd = normalize_doi(cdoi)
            if nd:
                paper_dois_map[pid].add(nd)
            ax = clean_arxiv_id(ax_id)
            if ax:
                paper_arxiv_map[pid].add(ax)

        if paper_dois_map or paper_arxiv_map:
            for rec in rows.values():
                for pid in rec.paper_ids:
                    if pid in paper_dois_map:
                        rec.paper_dois.update(paper_dois_map[pid])
                    if pid in paper_arxiv_map:
                        rec.paper_arxiv_ids.update(paper_arxiv_map[pid])

        # Fine-grained 57-subtopic assignments (far stronger topical signal than 8 coarse corpus topics).
        if "paper_subtopics" in tables:
            paper_subs: dict[str, list[str]] = defaultdict(list)
            for pid, tid, sid in c.execute("SELECT paper_id, topic_id, subtopic_id FROM paper_subtopics"):
                paper_subs[pid].append(f"{tid}/{sid}")
            if paper_subs:
                for rec in rows.values():
                    for pid in rec.paper_ids:
                        if pid in paper_subs:
                            rec.subtopics.update(paper_subs[pid])

        # Paper embeddings: apply shared All-but-the-Top centering on full corpora (>=50 papers)
        # and retain paper-weighted centroids plus per-paper vectors for multi-topic similarity.
        raw_pids: list[str] = []
        raw_vecs: list[np.ndarray] = []
        for pid, blob in c.execute("SELECT paper_id, vec FROM paper_embeddings_effective ORDER BY paper_id"):
            if blob:
                raw_pids.append(pid)
                raw_vecs.append(np.frombuffer(blob, dtype="<f4").copy())
        if raw_vecs:
            dim0 = raw_vecs[0].shape[0]
            if all(v.shape[0] == dim0 for v in raw_vecs):
                E_mat = np.vstack(raw_vecs).astype(np.float32, copy=False)
                geom = geometry
                if geom is None and len(E_mat) >= 50:
                    loaded_g = embedding.load_geometry()
                    if loaded_g and loaded_g.get("dim") == dim0:
                        geom = loaded_g
                    else:
                        geom = embedding.fit_geometry(E_mat, d0=embedding.DEFAULT_D0)
                E_use = (
                    embedding.transform_embeddings(E_mat, geom, normalize=True)
                    if geom is not None else embedding.l2_normalize(E_mat)
                )
                paper_embs = {pid: E_use[idx] for idx, pid in enumerate(raw_pids)}
            else:
                paper_embs = {pid: embedding.l2_normalize(v) for pid, v in zip(raw_pids, raw_vecs)}

            for rec in rows.values():
                vecs = [paper_embs[pid] for pid in sorted(rec.paper_ids) if pid in paper_embs]
                if not vecs:
                    continue
                rec.paper_count_emb = len(vecs)
                if len(vecs) > MAX_PAPER_EMBEDDINGS_PER_AUTHOR:
                    step = len(vecs) / float(MAX_PAPER_EMBEDDINGS_PER_AUTHOR)
                    rec.paper_embeddings = [vecs[int(k * step)] for k in range(MAX_PAPER_EMBEDDINGS_PER_AUTHOR)]
                else:
                    rec.paper_embeddings = vecs
                mean_vec = vecs[0] if len(vecs) == 1 else np.mean(vecs, axis=0)
                norm = float(np.linalg.norm(mean_vec))
                if norm > 0.0:
                    rec.embedding = (mean_vec / norm).astype(np.float32, copy=False)

        # Bibliographic coupling: OpenAlex referenced_works per paper (zero extra API calls).
        paper_refs: dict[str, list[str]] = {}
        for pid, raw_refs in c.execute(
            "SELECT paper_id, referenced_works FROM paper_text_effective WHERE referenced_works IS NOT NULL AND referenced_works <> ''"
        ):
            try:
                parsed = json.loads(raw_refs)
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(parsed, list) and parsed:
                cleaned = [
                    r.rsplit("/", 1)[-1]
                    for r in parsed
                    if isinstance(r, str) and r.strip()
                ]
                if cleaned:
                    paper_refs[pid] = cleaned
        if paper_refs:
            for rec in rows.values():
                for pid in rec.paper_ids:
                    if pid in paper_refs:
                        rec.referenced_works.update(paper_refs[pid])

        # Grant award overlap: normalized rare award_id keys from OpenAlex/Crossref grants (zero extra HTTP).
        paper_grants: dict[str, set[str]] = {}
        for pid, raw_grants in c.execute(
            "SELECT paper_id, grants FROM paper_text_effective WHERE grants IS NOT NULL AND grants <> ''"
        ):
            try:
                parsed = json.loads(raw_grants)
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(parsed, list):
                continue
            gset: set[str] = set()
            for item in parsed:
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    gk = _normalize_grant_key(
                        str(item[0]) if item[0] is not None else None,
                        str(item[1]) if item[1] is not None else None,
                    )
                    if gk:
                        gset.add(gk)
                elif isinstance(item, str):
                    gk = _normalize_grant_key(None, item)
                    if gk:
                        gset.add(gk)
            if gset:
                paper_grants[pid] = gset
        if paper_grants:
            for rec in rows.values():
                for pid in rec.paper_ids:
                    if pid in paper_grants:
                        rec.grants.update(paper_grants[pid])

        logger.info("    [Enrich] Enriching affiliations...")
        # Preload institution -> (canonical_inst_id, bare_ror) so ROR always resolves to canonical institution's ROR.
        inst_canon: dict[str, str] = {}
        inst_ror: dict[str, str | None] = {}
        for iid, cid, raw_ror in c.execute("SELECT inst_id, canonical_inst_id, ror FROM institutions"):
            inst_canon[iid] = cid or iid
            inst_ror[iid] = bare_ror_id(raw_ror)

        def _canonical_ror(eff_inst: str | None, fallback_ror: str | None) -> str | None:
            if eff_inst:
                canon = inst_canon.get(eff_inst, eff_inst)
                if inst_ror.get(canon):
                    return inst_ror[canon]
                if inst_ror.get(eff_inst):
                    return inst_ror[eff_inst]
            return bare_ror_id(fallback_ror)

        anomaly_sql = (
            " AND NOT EXISTS (SELECT 1 FROM anomalous_affiliations an "
            "WHERE an.paper_id = a.paper_id AND an.author_id = a.author_id)"
        )
        paper_email_authors: dict[tuple[str, str], set[str]] = defaultdict(set)
        if ignore_corrected_insts:
            affil_query = f"""
                SELECT a.paper_id,
                       {author_expr},
                       COALESCE(i.canonical_inst_id, a.openalex_institution_id,
                                ir.canonical_inst_id, r.inst_id) AS eff_inst,
                       COALESCE(i.ror, ir.ror) AS eff_ror,
                       a.raw_affiliation_string,
                       a.raw_affiliation_strings
                FROM authorships a
                JOIN authors au ON a.author_id = au.author_id
                LEFT JOIN recovered_affiliations r
                  ON a.openalex_institution_id IS NULL
                 AND r.paper_id = a.paper_id AND r.author_id = a.author_id
                LEFT JOIN institutions i ON a.openalex_institution_id = i.inst_id
                LEFT JOIN institutions ir ON r.inst_id = ir.inst_id
                WHERE a.paper_id NOT IN (SELECT paper_id FROM duplicate_papers){anomaly_sql}
                UNION
                SELECT r.paper_id,
                       {author_expr.replace('a.author_id', 'r.author_id')},
                       COALESCE(ir.canonical_inst_id, r.inst_id) AS eff_inst,
                       ir.ror AS eff_ror,
                       r.raw_string,
                       NULL
                FROM recovered_affiliations r
                JOIN authors au ON r.author_id = au.author_id
                LEFT JOIN institutions ir ON r.inst_id = ir.inst_id
                WHERE r.paper_id NOT IN (SELECT paper_id FROM duplicate_papers)
            """
        else:
            affil_query = f"""
                SELECT a.paper_id,
                       {author_expr},
                       COALESCE(ic.canonical_inst_id, a.corrected_institution_id,
                                i.canonical_inst_id, a.openalex_institution_id,
                                ir.canonical_inst_id, r.inst_id) AS eff_inst,
                       COALESCE(ic.ror, i.ror, ir.ror) AS eff_ror,
                       a.raw_affiliation_string,
                       a.raw_affiliation_strings
                FROM authorships a
                JOIN authors au ON a.author_id = au.author_id
                LEFT JOIN recovered_affiliations r
                  ON a.openalex_institution_id IS NULL AND a.corrected_institution_id IS NULL
                 AND r.paper_id = a.paper_id AND r.author_id = a.author_id
                LEFT JOIN institutions i ON a.openalex_institution_id = i.inst_id
                LEFT JOIN institutions ic ON a.corrected_institution_id = ic.inst_id
                LEFT JOIN institutions ir ON r.inst_id = ir.inst_id
                WHERE a.paper_id NOT IN (SELECT paper_id FROM duplicate_papers){anomaly_sql}
                UNION
                SELECT r.paper_id,
                       {author_expr.replace('a.author_id', 'r.author_id')},
                       COALESCE(ir.canonical_inst_id, r.inst_id) AS eff_inst,
                       ir.ror AS eff_ror,
                       r.raw_string,
                       NULL
                FROM recovered_affiliations r
                JOIN authors au ON r.author_id = au.author_id
                LEFT JOIN institutions ir ON r.inst_id = ir.inst_id
                WHERE r.paper_id NOT IN (SELECT paper_id FROM duplicate_papers)
            """
        c.execute(affil_query)
        for pid, aid, eff_inst, eff_ror, raw_str, raw_json in c:
            rec = rows.get(aid)
            if rec is None:
                continue
            if eff_inst:
                rec.inst_ids.add(eff_inst)
            bare_r = _canonical_ror(eff_inst, eff_ror)
            if bare_r:
                rec.inst_rors.add(bare_r)
            if raw_str:
                ns = norm_affil(raw_str)
                if len(ns) >= 12:
                    rec.raw_affils.add(ns)
                for em in _extract_personal_emails(raw_str):
                    paper_email_authors[(pid, em)].add(aid)
            if raw_json:
                try:
                    parsed = json.loads(raw_json)
                    if isinstance(parsed, list):
                        for s in parsed:
                            if isinstance(s, str):
                                # Always index all secondary affiliation strings into raw_affils.
                                ns = norm_affil(s)
                                if len(ns) >= 12:
                                    rec.raw_affils.add(ns)
                                for em in _extract_personal_emails(s):
                                    paper_email_authors[(pid, em)].add(aid)
                except (TypeError, json.JSONDecodeError):
                    pass

        # Attach ephemeral build-time-only emails only when unambiguously tied to 1 author on that paper.
        for (_pid, em), aids in paper_email_authors.items():
            if len(aids) == 1:
                only_aid = next(iter(aids))
                if only_aid in rows:
                    rows[only_aid].emails.add(em)

        # Cached ORCID /employments RORs (single batch read; corroboration only — never creates credit).
        cached_records = orcid_client.load_cached_orcid_payloads()["records"]
        if cached_records:
            for rec in rows.values():
                if not rec.orcid:
                    continue
                oid = orcid_client.normalize_orcid(rec.orcid)
                if oid and oid in cached_records:
                    emp_rors = orcid_client.extract_employment_rors(cached_records[oid])
                    if emp_rors:
                        rec.employment_rors.update(emp_rors)

        logger.info("    [Enrich] Enriching coauthors...")
        paper_to_authors: dict[str, list[str]] = defaultdict(list)
        c.execute(f"""SELECT DISTINCT a.paper_id, {author_expr} AS aid FROM authorships a
                     JOIN authors au ON a.author_id = au.author_id
                     WHERE a.paper_id NOT IN (SELECT paper_id FROM duplicate_papers)
                     ORDER BY a.paper_id, aid""")
        for pid, aid in c:
            paper_to_authors[pid].append(aid)

        for pid, authors_list in paper_to_authors.items():
            if 1 < len(authors_list) <= MAX_COAUTHOR_PAPER_SIZE:
                for aid in authors_list:
                    if aid in rows:
                        rows[aid].coauthors.update(a for a in authors_list if a != aid)

    return list(rows.values())
