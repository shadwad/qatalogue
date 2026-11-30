"""Author disambiguation: continuous Fellegi-Sunter LLR scoring and constrained correlation clustering."""
from __future__ import annotations

import heapq
import logging
import math
from collections import Counter, defaultdict
from dataclasses import replace

import networkx as nx
import numpy as np

from pipeline.clients import orcid_client
from pipeline.core.audit import _audit
from pipeline.core.author import AuthorRecord, MergeCandidate
from pipeline.core.disambiguation import (
    fold_german_digraphs,
    given_names,
    has_latin_letters,
    is_initials,
    name_tokens,
    names_match,
    names_match_with_inversion,
    orcid_names_compatible,
    surname_components,
)
from pipeline.core.placeholders import is_consortium_name, is_placeholder_name
from pipeline.core.scoring_config import (
    BIB_REF_MAX_DF,
    CENTERED_CLUSTER_CENTROID_MIN_SIM,
    CENTERED_CLUSTER_MULTI_CENTROID_MIN_SIM,
    CLUSTER_CENTROID_MIN_SIM,
    CLUSTER_MULTI_CENTROID_MIN_SIM,
    COMMON_FULLNAME_MIN_DF,
    COMMON_SURNAME_MIN_DF,
    CORRELATION_MISSING_EDGE_PENALTY,
    DEFAULT_LLR_BIAS,
    DEFAULT_LLR_WEIGHTS,
    EDGE_RETENTION_MIN_WEIGHT,
    EMAIL_MAX_DF,
    GRANT_MAX_DF,
    LLR_FIT_L2,
    LLR_MIN_NEG_PAIRS,
    LLR_MIN_POS_PAIRS,
    MEGA_SURNAME_MIN_DF,
    MERGE_THRESHOLD,
    PAIR_FEATURES,
    RARE_RAW_AFFIL_MAX_DF,
    RAW_AFFIL_MAX_DF,
    W_ORCID_MATCH,
    W_ORCID_WORKS_VERIFIED,
)
from pipeline.db.connection import open_staging
from pipeline.topics.classifier import Scaler, fit_logistic

logger = logging.getLogger(__name__)


def _build_author_records(
    *,
    use_canonical: bool = True,
    mask_orcids: set[str] | None = None,
    ignore_corrected_insts: bool = False,
    geometry: dict | None = None,
) -> list[AuthorRecord]:
    from pipeline.db.author_repo import build_author_records
    return build_author_records(
        use_canonical=use_canonical,
        mask_orcids=mask_orcids,
        ignore_corrected_insts=ignore_corrected_insts,
        geometry=geometry,
    )


def _pick_preferred_name(candidates: list[tuple[str, int]]) -> str | None:
    """Choose the fullest Latin non-placeholder name from ``(name, paper_count)`` candidates."""
    valid = [(n.strip(), cnt) for n, cnt in candidates if n and n.strip() and not is_placeholder_name(n)]
    if not valid:
        return None
    return min(valid, key=lambda item: (
        not has_latin_letters(item[0]),
        is_initials(given_names(item[0])) if name_tokens(item[0]) else True,
        -item[1],
        -len(item[0]),
        item[0],
    ))[0]


def _cached_orcid_person_names(orcid: str) -> list[str]:
    """Read all non-placeholder names from a cached ORCID Public API `/record` or `/person` entry (zero HTTP)."""
    person = orcid_client.get_cached_person(orcid)
    if not person:
        return []
    parsed = orcid_client.extract_person_names(person)
    out: list[str] = []
    for key in ("latin_name", "full_name", "credit_name"):
        val = parsed.get(key)
        if isinstance(val, str) and val.strip() and not is_placeholder_name(val) and val.strip() not in out:
            out.append(val.strip())
    for val in parsed.get("other_names") or ():
        if isinstance(val, str) and val.strip() and not is_placeholder_name(val) and val.strip() not in out:
            out.append(val.strip())
    return out


def _cached_orcid_person_name(orcid: str) -> str | None:
    """Read the preferred non-placeholder name from a cached ORCID Public API `/record` or `/person` entry (zero HTTP)."""
    names = _cached_orcid_person_names(orcid)
    return names[0] if names else None


def _cached_orcid_work_dois(orcid: str) -> set[str]:
    """Read normalized work DOIs from a cached ORCID Public API `/record` or `/works` entry in api_cache.db (zero HTTP)."""
    works = orcid_client.get_cached_works(orcid)
    return orcid_client.extract_work_dois(works) if works else set()


def purge_swapped_orcids() -> int:
    """Identify corrupted OpenAlex coauthor-ORCID swaps and record mismatched authors in ``staging.cleared_orcids``.

    When a single ORCID appears on >=2 non-placeholder staging authors with incompatible names:
      1. If ORCID ``/person`` is cached in ``api_cache.db``, clear the ORCID on every author whose name
         is incompatible with the verified ORCID owner's name(s).
      2. Otherwise, cluster records into mutually compatible name groups and clear minority groups only
         when a single owner group holds a decisive >=3x paper-count majority (>=3 papers).

    Runs before ``rescue_anonymous_orcid_authors()`` and Pass 1. Cleared rows are reset by ``reset.py``.
    """
    with open_staging() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS cleared_orcids (
                author_id TEXT PRIMARY KEY,
                orcid TEXT NOT NULL,
                reason TEXT
            )
        """)
        conn.execute("DELETE FROM cleared_orcids")

        pcounts = dict(conn.execute("""
            SELECT author_id, COUNT(DISTINCT paper_id)
            FROM authorships
            WHERE paper_id NOT IN (SELECT paper_id FROM duplicate_papers)
            GROUP BY author_id
        """).fetchall())

        by_orcid: dict[str, list[tuple[str, str, int]]] = defaultdict(list)
        for aid, name, oid in conn.execute(
            "SELECT author_id, name, orcid FROM authors WHERE orcid IS NOT NULL AND orcid <> ''"
        ):
            if not name or is_placeholder_name(name):
                continue
            clean = orcid_client.normalize_orcid(oid) or oid.strip()
            by_orcid[clean].append((aid, name, int(pcounts.get(aid, 0))))

        to_clear: list[tuple[str, str, str]] = []
        cleared_aids: set[str] = set()

        def _schedule_clear(aid: str, oid: str, name: str, reason: str) -> None:
            if aid in cleared_aids:
                return
            cleared_aids.add(aid)
            to_clear.append((aid, oid, reason))
            _audit({
                "action": "clear-conflicting-orcid",
                "author_id": aid,
                "name": name,
                "orcid": oid,
                "reason": reason,
            })

        for oid, items in sorted(by_orcid.items()):
            if len(items) < 2:
                continue
            has_conflict = any(
                not orcid_names_compatible(items[i][1], items[j][1])
                for i in range(len(items))
                for j in range(i + 1, len(items))
            )
            if not has_conflict:
                continue

            person_names = _cached_orcid_person_names(oid)
            if person_names:
                compatible = [it for it in items if any(orcid_names_compatible(it[1], pn) for pn in person_names)]
                incompatible = [it for it in items if it not in compatible]
                if incompatible:
                    owner_label = person_names[0]
                    for aid, name, _cnt in incompatible:
                        _schedule_clear(aid, oid, name, f"orcid_person_mismatch (owner: {owner_label})")
                continue

            # Offline fallback when /person is not cached: cluster into compatible name groups.
            ordered = sorted(items, key=lambda x: (-x[2], x[0].startswith("NO_ID_"), -len(x[1]), x[0]))
            clusters: list[list[tuple[str, str, int]]] = []
            for it in ordered:
                placed = False
                for cl in clusters:
                    if orcid_names_compatible(cl[0][1], it[1]):
                        cl.append(it)
                        placed = True
                        break
                if not placed:
                    clusters.append([it])
            if len(clusters) < 2:
                continue

            ranked = sorted(
                ((sum(x[2] for x in cl), cl) for cl in clusters),
                key=lambda pair: (-pair[0], pair[1][0][0].startswith("NO_ID_"), pair[1][0][0]),
            )
            top_papers, top_cl = ranked[0]
            second_papers = ranked[1][0]
            if top_papers >= 3 and top_papers >= 3 * max(second_papers, 1):
                owner_name = top_cl[0][1]
                owner_toks = name_tokens(owner_name)
                owner_fam = owner_toks[-1] if owner_toks else ""
                for other_papers, other_cl in ranked[1:]:
                    for aid, name, _cnt in other_cl:
                        if orcid_names_compatible(owner_name, name):
                            continue
                        other_toks = name_tokens(name)
                        other_fam = other_toks[-1] if other_toks else ""
                        if owner_fam and other_fam and owner_fam == other_fam:
                            if not (top_papers >= 10 and top_papers >= 5 * max(other_papers, 1)):
                                continue
                        _schedule_clear(
                            aid, oid, name,
                            f"orcid_majority_mismatch ({owner_name}: {top_papers} vs {other_papers} papers)",
                        )

        # Pass B: Same-paper duplicate-ORCID collisions.
        by_paper_orcid: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
        for pid, aid, name, oid in conn.execute("""
            SELECT DISTINCT a.paper_id, a.author_id, au.name, au.orcid
            FROM authorships a
            JOIN authors au ON au.author_id = a.author_id
            WHERE au.orcid IS NOT NULL AND au.orcid <> ''
              AND a.paper_id NOT IN (SELECT paper_id FROM duplicate_papers)
        """):
            if not name or is_placeholder_name(name):
                continue
            clean = orcid_client.normalize_orcid(oid) or oid.strip()
            by_paper_orcid[(pid, clean)][aid] = name

        for (_pid, oid), members_map in sorted(by_paper_orcid.items()):
            remaining = [
                (aid, name, int(pcounts.get(aid, 0)))
                for aid, name in sorted(members_map.items())
                if aid not in cleared_aids
            ]
            if len(remaining) < 2:
                continue
            has_incompat = any(
                not orcid_names_compatible(remaining[i][1], remaining[j][1])
                for i in range(len(remaining))
                for j in range(i + 1, len(remaining))
            )
            if not has_incompat:
                continue

            person_names = _cached_orcid_person_names(oid)
            if person_names:
                owner_label = person_names[0]
                for aid, name, _cnt in remaining:
                    if not any(orcid_names_compatible(name, pn) for pn in person_names):
                        _schedule_clear(
                            aid, oid, name, f"same_paper_orcid_person_mismatch (owner: {owner_label})"
                        )
                continue

            ordered = sorted(remaining, key=lambda x: (-x[2], x[0].startswith("NO_ID_"), -len(x[1]), x[0]))
            sp_clusters: list[list[tuple[str, str, int]]] = []
            for it in ordered:
                placed = False
                for cl in sp_clusters:
                    if orcid_names_compatible(cl[0][1], it[1]):
                        cl.append(it)
                        placed = True
                        break
                if not placed:
                    sp_clusters.append([it])
            if len(sp_clusters) < 2:
                continue

            sp_ranked = sorted(
                (
                    (sum(x[2] for x in cl), all(x[0].startswith("NO_ID_") for x in cl), cl)
                    for cl in sp_clusters
                ),
                key=lambda item: (-item[0], item[1], item[2][0][0]),
            )
            top_papers, top_all_noid, top_cl = sp_ranked[0]
            sec_papers, _sec_all_noid, _sec_cl = sp_ranked[1]
            owner_name = top_cl[0][1]

            if top_papers > sec_papers:
                for other_papers, _all_noid, other_cl in sp_ranked[1:]:
                    for aid, name, _cnt in other_cl:
                        if orcid_names_compatible(owner_name, name):
                            continue
                        _schedule_clear(
                            aid, oid, name,
                            f"same_paper_orcid_collision ({owner_name}: {top_papers} vs {other_papers} papers)",
                        )
            elif not top_all_noid:
                for _other_papers, other_all_noid, other_cl in sp_ranked[1:]:
                    if not other_all_noid:
                        continue
                    for aid, name, _cnt in other_cl:
                        if orcid_names_compatible(owner_name, name):
                            continue
                        _schedule_clear(
                            aid, oid, name,
                            f"same_paper_orcid_collision ({owner_name} vs synthetic NO_ID)",
                        )

        if to_clear:
            conn.executemany(
                "INSERT OR REPLACE INTO cleared_orcids (author_id, orcid, reason) VALUES (?, ?, ?)",
                to_clear,
            )
            logger.info(f"  ✓  Cleared {len(to_clear):,} conflicting ORCID assignment(s)")
    return len(to_clear)


def rescue_anonymous_orcid_authors() -> int:
    """Resolve 'Anonymous' (non-consortium placeholder) staging authors carrying a real ORCID."""
    rescued = 0
    with open_staging() as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        cleared_aids = (
            {r[0] for r in conn.execute("SELECT author_id FROM cleared_orcids")}
            if "cleared_orcids" in tables else set()
        )
        auth_cols = {r[1] for r in conn.execute("PRAGMA table_info(authorships)")}
        has_raw_col = "raw_author_name" in auth_cols

        all_authors = conn.execute(
            "SELECT author_id, name, orcid FROM authors WHERE orcid IS NOT NULL AND orcid <> ''"
        ).fetchall()
        paper_counts = dict(conn.execute(
            "SELECT author_id, COUNT(DISTINCT paper_id) FROM authorships GROUP BY author_id"
        ).fetchall())

        anons: list[tuple[str, str]] = []
        peers_by_orcid: dict[str, list[tuple[str, int]]] = defaultdict(list)
        for aid, name, oid in all_authors:
            if aid in cleared_aids:
                continue
            if is_placeholder_name(name):
                if not is_consortium_name(name):
                    anons.append((aid, oid))
            else:
                peers_by_orcid[oid].append((name, paper_counts.get(aid, 0)))

        if not anons:
            return 0

        raw_by_aid: dict[str, list[tuple[str, int]]] = defaultdict(list)
        if has_raw_col:
            anon_ids = {aid for aid, _ in anons}
            for aid, rname in conn.execute(
                "SELECT author_id, raw_author_name FROM authorships WHERE raw_author_name IS NOT NULL AND raw_author_name <> ''"
            ):
                if aid in anon_ids:
                    raw_by_aid[aid].append((rname, 1))

        updates: list[tuple[str, str, str, str]] = []
        for aid, oid in anons:
            resolved = _pick_preferred_name(raw_by_aid.get(aid, []))
            source = "raw_author_name"
            if not resolved:
                peers = peers_by_orcid.get(oid, [])
                if peers:
                    best_peer = _pick_preferred_name(peers)
                    if best_peer and all(orcid_names_compatible(best_peer, p_name) for p_name, _ in peers):
                        resolved = best_peer
                        source = "orcid_peer"
            if not resolved:
                resolved = _cached_orcid_person_name(oid)
                source = "orcid_cache"
            if resolved:
                updates.append((resolved, aid, oid, source))

        if updates:
            conn.executemany("UPDATE authors SET name = ? WHERE author_id = ?", [(n, aid) for n, aid, _, _ in updates])
            for resolved, aid, oid, source in updates:
                _audit({"action": "rescue-anonymous-orcid", "author_id": aid, "orcid": oid, "name": resolved, "source": source})
            rescued = len(updates)
            logger.info(f"  ✓  Rescued {rescued:,} 'Anonymous' author(s) with ORCIDs")
    return rescued


def _compute_corpus_stats(authors: list[AuthorRecord]) -> dict:
    """Compute corpus document frequencies and embedding pairwise cosine baseline for scale-invariant features."""
    inst_df: Counter = Counter()
    coauthor_df: Counter = Counter()
    raw_affil_df: Counter = Counter()
    ref_df: Counter = Counter()
    email_df: Counter = Counter()
    grant_df: Counter = Counter()
    surname_df: Counter = Counter()
    fullname_df: Counter = Counter()
    emb_vecs: list[np.ndarray] = []

    for a in authors:
        for i in a.inst_ids:
            inst_df[i] += 1
        for c in a.coauthors:
            coauthor_df[c] += 1
        for r in a.raw_affils:
            raw_affil_df[r] += 1
        for w in a.referenced_works:
            ref_df[w] += 1
        for em in a.emails:
            email_df[em] += 1
        for g in a.grants:
            grant_df[g] += 1
        if a.name_parts:
            surname_df[a.name_parts[-1]] += 1
            given = a.name_parts[:-1]
            if given and not is_initials(given):
                fullname_df[(given[0], a.name_parts[-1])] += 1
        if a.embedding is not None:
            emb_vecs.append(np.asarray(a.embedding, dtype=np.float32))

    # Measure empirical background cosine mean & std so embedding features adapt to both
    # All-but-the-Top centered isotropic vectors (mean ~0) and raw cones (mean ~0.82).
    emb_mean: float | None = None
    emb_std: float | None = None
    emb_centered = False
    if len(emb_vecs) >= 30:
        dim0 = emb_vecs[0].shape[0]
        compat = [v for v in emb_vecs if v.shape == (dim0,)]
        if len(compat) >= 30:
            rng = np.random.default_rng(7)
            sel = rng.choice(len(compat), size=min(len(compat), 400), replace=False) if len(compat) > 400 else np.arange(len(compat))
            M = np.vstack([compat[int(i)] for i in sel])
            norms = np.linalg.norm(M, axis=1, keepdims=True)
            M = np.divide(M, np.maximum(norms, 1e-12))
            S = M @ M.T
            tri = S[np.triu_indices(len(sel), k=1)]
            emb_mean = float(tri.mean())
            emb_std = max(float(tri.std()), 0.05)
            emb_centered = emb_mean < 0.35

    return {
        "n_authors": len(authors),
        "inst_df": inst_df,
        "coauthor_df": coauthor_df,
        "raw_affil_df": raw_affil_df,
        "ref_df": ref_df,
        "email_df": email_df,
        "grant_df": grant_df,
        "surname_df": surname_df,
        "fullname_df": fullname_df,
        "emb_mean": emb_mean,
        "emb_std": emb_std,
        "emb_centered": emb_centered,
    }


def _norm_idf(df: int, n_authors: int) -> float:
    """Scale-invariant normalized self-information in (0, 1]: 1.0 for unique (df=1), smoothly decreasing with df."""
    n_eff = max(int(n_authors), 1000)
    num = math.log2(1.0 + n_eff / max(int(df) + 1, 2))
    den = math.log2(1.0 + n_eff / 2.0)
    return min(1.0, max(0.0, num / den))


def _adamic_adar_score(items: set[str], df_map: dict, n_authors: int, *, max_df: int | None = None) -> float:
    """Diminishing-returns log-compressed normalized Adamic-Adar overlap score."""
    if not items:
        return 0.0
    total = 0.0
    for it in items:
        df = int(df_map.get(it, 1)) if df_map is not None else 1
        if max_df is not None and df > max_df:
            continue
        total += _norm_idf(df, n_authors)
    return math.log2(1.0 + total) if total > 0.0 else 0.0


def _pair_embedding_similarity(a1: AuthorRecord, a2: AuthorRecord) -> float | None:
    """Compute top-k / max-pairwise paper cosine blended with centroid cosine for multi-topic robustness."""
    if a1.paper_embeddings and a2.paper_embeddings:
        m1 = np.vstack([np.asarray(v, dtype=np.float32) for v in a1.paper_embeddings])
        m2 = np.vstack([np.asarray(v, dtype=np.float32) for v in a2.paper_embeddings])
        if m1.shape[1] == m2.shape[1]:
            S = m1 @ m2.T
            max_sim = float(S.max())
            cen_sim = float(np.dot(a1.embedding, a2.embedding)) if (
                a1.embedding is not None and a2.embedding is not None
            ) else float(S.mean())
            return 0.4 * cen_sim + 0.6 * max_sim
    if a1.embedding is not None and a2.embedding is not None:
        v1 = np.asarray(a1.embedding, dtype=np.float32)
        v2 = np.asarray(a2.embedding, dtype=np.float32)
        if v1.shape == v2.shape:
            n1 = float(np.linalg.norm(v1))
            n2 = float(np.linalg.norm(v2))
            if n1 > 1e-12 and n2 > 1e-12:
                return float(np.dot(v1, v2) / (n1 * n2))
    return None


def _pair_direction(a1: AuthorRecord, a2: AuthorRecord) -> tuple[str, str]:
    key1 = (a1.id.startswith("NO_ID_"), len(a1.id), a1.id)
    key2 = (a2.id.startswith("NO_ID_"), len(a2.id), a2.id)
    return (a1.id, a2.id) if key1 <= key2 else (a2.id, a1.id)


def extract_pair_features(
    a1: AuthorRecord,
    a2: AuthorRecord,
    *,
    stats: dict | None = None,
    ignore_orcid: bool = False,
) -> tuple[dict[str, float], list[str], dict] | None:
    """Extract continuous information-theoretic Fellegi-Sunter features and audit reasons for a candidate pair.

    Returns ``(feature_dict, reasons, meta)`` or ``None`` if the pair is structurally ineligible
    (consortium, placeholder, distinct ORCIDs when ``ignore_orcid=False``, or incompatible names).
    """
    if is_consortium_name(a1.name) or is_consortium_name(a2.name):
        return None
    if not ignore_orcid and a1.orcid and a2.orcid:
        if a1.orcid == a2.orcid:
            if (a1.is_rescued_anonymous or a2.is_rescued_anonymous
                    or orcid_names_compatible(a1.name, a2.name)):
                return ({f: 0.0 for f in PAIR_FEATURES}, ["orcid_match"], {"orcid_match": True})
            return None
        return None
    if is_placeholder_name(a1.name) or is_placeholder_name(a2.name):
        return None
    if not a1.name_parts or not a2.name_parts:
        return None

    n_authors = int(stats.get("n_authors", 0)) if stats else 0
    use_corpus_cal = n_authors >= 50
    reasons: list[str] = []

    # Build-time-only personal email overlap (zero raw email PII ever enters reasons or logs).
    has_shared_email = False
    if a1.emails and a2.emails and not (a1.paper_ids & a2.paper_ids):
        shared_em = a1.emails & a2.emails
        if shared_em and orcid_names_compatible(a1.name, a2.name):
            if use_corpus_cal:
                em_df = stats.get("email_df") or {}
                if any(em_df.get(e, 1) <= EMAIL_MAX_DF for e in shared_em):
                    has_shared_email = True
            else:
                has_shared_email = True

    g1, g2 = a1.name_parts[:-1], a2.name_parts[:-1]
    first_is_init = (not g1 or not g2 or len(g1[0]) == 1 or len(g2[0]) == 1)

    name_exact_full = 0.0
    name_compat_initial = 0.0
    name_inversion = 0.0
    if names_match(a1.name_parts, a2.name_parts):
        reasons.append("name_match")
        exact_full = (
            not first_is_init
            and a1.name_parts[-1] == a2.name_parts[-1]
            and (g1 == g2 or "".join(g1) == "".join(g2))
            and len(g1[0]) >= 2
            and len(g2[0]) >= 2
        )
        if exact_full:
            name_exact_full = 1.0
        else:
            name_compat_initial = 1.0
        if has_shared_email:
            reasons.append("shared_email")
    elif names_match_with_inversion(a1.name_parts, a2.name_parts):
        name_inversion = 1.0
        reasons.append("name_inversion")
        if has_shared_email:
            reasons.append("shared_email")
    elif has_shared_email:
        reasons.append("shared_email")
    else:
        return None

    # 1. Institution Adamic-Adar & ORCID /employments ROR corroboration.
    shared_insts = (a1.inst_ids & a2.inst_ids) if (a1.inst_ids and a2.inst_ids) else set()
    inst_df_map = stats["inst_df"] if (use_corpus_cal and stats) else {}
    aa_insts = _adamic_adar_score(shared_insts, inst_df_map, n_authors) if shared_insts else 0.0
    best_inst_df: int | None = None
    if shared_insts:
        if use_corpus_cal:
            best_inst_df = min(inst_df_map.get(i, 1) for i in shared_insts)
        reasons.append("shared_inst")

    orcid_emp = 0.0
    if not shared_insts and (
        (a1.employment_rors and a2.inst_rors and (a1.employment_rors & a2.inst_rors))
        or (a2.employment_rors and a1.inst_rors and (a2.employment_rors & a1.inst_rors))
    ):
        orcid_emp = 1.0
        reasons.append("orcid_employment")

    # 2. Coauthor Adamic-Adar (continuous hub downweighting).
    shared_coauths = (a1.coauthors & a2.coauthors) if (a1.coauthors and a2.coauthors) else set()
    coauth_df_map = stats["coauthor_df"] if (use_corpus_cal and stats) else {}
    aa_coauthors = _adamic_adar_score(shared_coauths, coauth_df_map, n_authors) if shared_coauths else 0.0
    if shared_coauths:
        reasons.append("shared_coauthors")

    # 3. Raw affiliation string Adamic-Adar.
    rare_raw_affil = False
    aa_raw_affils = 0.0
    if a1.raw_affils and a2.raw_affils:
        shared_raw = a1.raw_affils & a2.raw_affils
        if shared_raw:
            raw_df_map = stats["raw_affil_df"] if (use_corpus_cal and stats) else {}
            aa_raw_affils = _adamic_adar_score(
                shared_raw, raw_df_map, n_authors, max_df=(RAW_AFFIL_MAX_DF if use_corpus_cal else None)
            )
            if aa_raw_affils > 0.0:
                reasons.append("shared_raw_affil")
                min_raw_df = min(raw_df_map.get(r, 1) for r in shared_raw) if use_corpus_cal else 1
                rare_raw_affil = min_raw_df <= RARE_RAW_AFFIL_MAX_DF

    # 4. Self-citation & bibliographic coupling Adamic-Adar.
    self_cited = bool(
        (a1.referenced_works and a2.paper_ids and (a1.referenced_works & a2.paper_ids))
        or (a2.referenced_works and a1.paper_ids and (a2.referenced_works & a1.paper_ids))
    )
    aa_refs = 0.0
    if self_cited:
        reasons.append("self_citation")
    elif a1.referenced_works and a2.referenced_works:
        shared_refs = a1.referenced_works & a2.referenced_works
        if shared_refs:
            ref_df_map = stats["ref_df"] if (use_corpus_cal and stats) else {}
            rare_refs = (
                {r for r in shared_refs if ref_df_map.get(r, 1) <= BIB_REF_MAX_DF}
                if use_corpus_cal else shared_refs
            )
            very_rare = (
                [r for r in rare_refs if ref_df_map.get(r, 1) <= 10]
                if use_corpus_cal else list(rare_refs)
            )
            if len(rare_refs) >= 3 or len(very_rare) >= 2:
                aa_refs = _adamic_adar_score(rare_refs, ref_df_map, n_authors)
                if aa_refs > 0.0:
                    reasons.append("bib_coupling")

    # 5. Rare grant IDF overlap.
    grant_idf = 0.0
    has_rare_grant = False
    if a1.grants and a2.grants:
        shared_grants = a1.grants & a2.grants
        if shared_grants:
            grant_df_map = (stats.get("grant_df") or {}) if (use_corpus_cal and stats) else {}
            grant_idf = _adamic_adar_score(
                shared_grants, grant_df_map, n_authors, max_df=(GRANT_MAX_DF if use_corpus_cal else None)
            )
            if grant_idf > 0.0:
                has_rare_grant = True
                reasons.append("shared_grant")

    # 6. Scale-invariant centered / standardized top-k paper embedding similarity.
    has_rich_topical = False
    emb_sim = _pair_embedding_similarity(a1, a2)
    emb_signal = 0.0
    if emb_sim is not None:
        has_rich_topical = True
        if stats and stats.get("emb_mean") is not None and stats.get("emb_std") is not None:
            z = (emb_sim - float(stats["emb_mean"])) / float(stats["emb_std"])
            # Positive above +1 sigma, negative below -0.5 sigma (when no coauthor/self-citation/email).
            emb_signal = max(-1.0, min(1.5, (z - 0.8) / 2.5))
            if z >= 2.8:
                reasons.append("very_high_embedding_sim")
            elif z >= 1.8:
                reasons.append("high_embedding_sim")
            elif z >= 0.9:
                reasons.append("med_embedding_sim")
            elif z < -0.5 and not shared_coauths and not self_cited and not has_shared_email:
                reasons.append("low_embedding_sim")
            elif z < 0.8 and (shared_coauths or self_cited or has_shared_email):
                emb_signal = max(0.0, emb_signal)
        else:
            # Small-fixture / uncalibrated fallback: raw unit cosine in [-1, 1].
            emb_signal = max(-1.0, min(1.4, (emb_sim - 0.65) / 0.25))
            if emb_sim >= 0.92:
                reasons.append("very_high_embedding_sim")
            elif emb_sim >= 0.87:
                reasons.append("high_embedding_sim")
            elif emb_sim >= 0.82:
                reasons.append("med_embedding_sim")
            elif emb_sim < 0.72:
                if not shared_coauths and not self_cited and not has_shared_email:
                    reasons.append("low_embedding_sim")
                else:
                    emb_signal = 0.0

    # 7. Fine-grained subtopic Jaccard (fallback to coarse concepts only when subtopics & embeddings absent).
    subtopic_jaccard = 0.0
    concept_overlap = 0.0
    if a1.subtopics and a2.subtopics:
        has_rich_topical = True
        shared_sub = a1.subtopics & a2.subtopics
        if shared_sub:
            subtopic_jaccard = len(shared_sub) / float(len(a1.subtopics | a2.subtopics))
            reasons.append("shared_subtopics")
    elif not has_rich_topical and a1.concepts and a2.concepts:
        if a1.concepts & a2.concepts:
            concept_overlap = 1.0
            reasons.append("shared_concepts")

    # 8. Temporal active-year continuity.
    year_continuity = 0.0
    if (a1.year_min is not None and a1.year_max is not None
            and a2.year_min is not None and a2.year_max is not None):
        gap = max(0, max(a1.year_min, a2.year_min) - min(a1.year_max, a2.year_max))
        year_continuity = math.exp(-gap / 3.0)

    # 9. Continuous surname & full-name self-information (neutral 0.0 on small <50 fixtures).
    surname_idf = 0.0
    fullname_idf = 0.0
    common_initial_risk = 0.0
    s_df = 0
    f_df = 0
    if use_corpus_cal and stats:
        s_df = max(stats["surname_df"].get(a1.name_parts[-1], 0), stats["surname_df"].get(a2.name_parts[-1], 0))
        surname_idf = _norm_idf(s_df, n_authors) - 0.55
        if not first_is_init:
            f_df = max(
                stats["fullname_df"].get((g1[0], a1.name_parts[-1]), 0),
                stats["fullname_df"].get((g2[0], a2.name_parts[-1]), 0),
            )
            fullname_idf = _norm_idf(f_df, n_authors) - 0.65
        elif s_df >= COMMON_SURNAME_MIN_DF and not shared_coauths and not self_cited and not has_shared_email:
            common_initial_risk = 1.0
            reasons.append("common_surname_initial")

    feats = {
        "name_exact_full": name_exact_full,
        "name_compat_initial": name_compat_initial,
        "name_inversion": name_inversion,
        "surname_idf": surname_idf,
        "fullname_idf": fullname_idf,
        "common_initial_risk": common_initial_risk,
        "aa_coauthors": aa_coauthors,
        "aa_insts": aa_insts,
        "aa_raw_affils": aa_raw_affils,
        "self_citation": 1.0 if self_cited else 0.0,
        "aa_refs": aa_refs,
        "grant_idf": grant_idf,
        "shared_email": 1.0 if has_shared_email else 0.0,
        "orcid_employment": orcid_emp,
        "emb_signal": emb_signal,
        "subtopic_jaccard": subtopic_jaccard,
        "concept_overlap": concept_overlap,
        "year_continuity": year_continuity,
    }
    meta = {
        "orcid_match": False,
        "use_corpus_cal": use_corpus_cal,
        "s_df": s_df,
        "f_df": f_df,
        "exact_full": bool(name_exact_full > 0.5),
        "best_inst_df": best_inst_df,
        "n_shared_insts": len(shared_insts),
        "has_coauthors": bool(shared_coauths),
        "self_cited": self_cited,
        "has_shared_email": has_shared_email,
        "has_rare_grant": has_rare_grant,
        "rare_raw_affil": rare_raw_affil,
        "emb_sim": emb_sim,
        "emb_signal": emb_signal,
    }
    return feats, reasons, meta


def _evaluate_llr(feats: dict[str, float], model: dict | None = None) -> float:
    """Evaluate signed Fellegi-Sunter log-likelihood ratio ``llr`` (0.0 = merge threshold)."""
    if model and model.get("mode") == "fitted":
        x = np.array([feats[f] for f in model["features"]], dtype=np.float64)
        mu = np.asarray(model["mu"], dtype=np.float64)
        sd = np.asarray(model["sd"], dtype=np.float64)
        w = np.asarray(model["w"], dtype=np.float64)
        logit = float(model["bias"]) + float(np.dot((x - mu) / sd, w))
        return logit - float(model["tau_llr"])
    bias = float(model["bias"]) if (model and "bias" in model) else DEFAULT_LLR_BIAS
    weights = model["weights"] if (model and "weights" in model) else DEFAULT_LLR_WEIGHTS
    return bias + sum(float(weights.get(f, 0.0)) * float(feats[f]) for f in PAIR_FEATURES)


def _score_pair(
    a1: AuthorRecord,
    a2: AuthorRecord,
    *,
    stats: dict | None = None,
    model: dict | None = None,
) -> MergeCandidate | None:
    extracted = extract_pair_features(a1, a2, stats=stats, ignore_orcid=False)
    if extracted is None:
        return None
    feats, reasons, meta = extracted
    keep, merge = _pair_direction(a1, a2)
    if meta.get("orcid_match"):
        return MergeCandidate(keep, merge, W_ORCID_MATCH, reasons)

    llr = _evaluate_llr(feats, model=model)
    score = MERGE_THRESHOLD + llr

    # Common-name relational tie guard on full corpora: mega-surnames / high-DF full names / common inversions
    # require concrete relational corroboration rather than mega-institution + embedding alone.
    if meta["use_corpus_cal"] and score >= MERGE_THRESHOLD:
        s_df = meta["s_df"]
        f_df = meta["f_df"]
        needs_relational = (
            s_df >= MEGA_SURNAME_MIN_DF
            or (s_df >= COMMON_SURNAME_MIN_DF and f_df >= COMMON_FULLNAME_MIN_DF)
            or ("name_inversion" in reasons and s_df >= COMMON_SURNAME_MIN_DF)
        )
        if needs_relational:
            strong_inst_topical = bool(
                meta["exact_full"]
                and meta["emb_sim"] is not None
                and "shared_subtopics" in reasons
                and (
                    (meta["n_shared_insts"] >= 2 and meta["emb_signal"] >= 0.4)
                    or (meta["best_inst_df"] is not None and meta["best_inst_df"] <= 150 and meta["emb_signal"] >= 0.8)
                )
            )
            has_relational = bool(
                meta["has_coauthors"]
                or meta["self_cited"]
                or meta["has_shared_email"]
                or (meta["has_rare_grant"] and (meta["emb_sim"] is None or meta["emb_signal"] >= 0.0))
                or "bib_coupling" in reasons
                or (meta["rare_raw_affil"] and (meta["emb_sim"] is None or meta["emb_signal"] >= 0.4))
                or strong_inst_topical
            )
            if not has_relational:
                score = min(score, MERGE_THRESHOLD - 0.15)
                reasons.append("capped_common_name_no_relational")

    return MergeCandidate(keep, merge, round(score, 4), reasons)


def _iter_candidate_pairs(authors: list[AuthorRecord]) -> list[tuple[AuthorRecord, AuthorRecord]]:
    """Multi-key blocking (surname, umlaut fold, first-token inversion, compound surname, email, ORCID)."""
    surname_blocks: dict[str, list[AuthorRecord]] = defaultdict(list)
    aux_blocks: dict[str, list[AuthorRecord]] = defaultdict(list)

    for a in authors:
        if a.orcid and not is_consortium_name(a.name):
            aux_blocks[f"orcid:{a.orcid}"].append(a)
        if not is_placeholder_name(a.name):
            for em in a.emails:
                aux_blocks[f"email:{em}"].append(a)
        if not a.name_parts or is_placeholder_name(a.name):
            continue
        fam = a.name_parts[-1]
        surname_blocks[fam].append(a)
        folded = fold_german_digraphs(fam)
        if folded != fam and len(fam) >= 4:
            surname_blocks[folded].append(a)
        if len(a.name_parts) >= 2 and len(a.name_parts[0]) >= 2 and a.name_parts[0] != fam:
            aux_blocks[f"inv:{a.name_parts[0]}"].append(a)
            aux_blocks[f"inv:{fam}"].append(a)
        if len(a.name_parts) >= 3 and len(a.name_parts[-2]) >= 3:
            aux_blocks[f"comp:{a.name_parts[-2]}"].append(a)
        for comp in surname_components(a.name):
            aux_blocks[f"comp:{comp}"].append(a)
            if comp != fam:
                surname_blocks[comp].append(a)

    for fam, recs in list(surname_blocks.items()):
        if f"comp:{fam}" in aux_blocks and len(recs) <= 120:
            aux_blocks[f"comp:{fam}"].extend(recs)

    seen_pairs: set[tuple[str, str]] = set()
    pairs: list[tuple[AuthorRecord, AuthorRecord]] = []

    def _emit(a1: AuthorRecord, a2: AuthorRecord) -> None:
        if a1.id == a2.id:
            return
        key = (a1.id, a2.id) if a1.id < a2.id else (a2.id, a1.id)
        if key in seen_pairs:
            return
        seen_pairs.add(key)
        pairs.append((a1, a2))

    def _eval_block(block: list[AuthorRecord], *, split_by_initial: bool = False) -> None:
        if len(block) < 2:
            return
        recs = list({a.id: a for a in block}.values())
        if len(recs) < 2:
            return
        if split_by_initial and len(recs) > 40:
            by_init: dict[str, list[AuthorRecord]] = defaultdict(list)
            bare: list[AuthorRecord] = []
            for a in recs:
                if len(a.name_parts) >= 2:
                    by_init[a.name_parts[0][0]].append(a)
                else:
                    bare.append(a)
            sub_groups = [grp + bare for grp in by_init.values() if len(grp) + len(bare) >= 2]
            if len(bare) >= 2:
                sub_groups.append(bare)
        else:
            sub_groups = [recs]
        for grp in sub_groups:
            n = len(grp)
            for i in range(n):
                a1 = grp[i]
                for j in range(i + 1, n):
                    _emit(a1, grp[j])

    for block in surname_blocks.values():
        _eval_block(block, split_by_initial=True)

    for key, block in aux_blocks.items():
        if key.startswith("inv:"):
            tok = key[4:]
            as_first = [a for a in block if len(a.name_parts) >= 2 and a.name_parts[0] == tok]
            as_last = [a for a in block if a.name_parts and a.name_parts[-1] == tok]
            if not as_first or not as_last:
                continue
            last_by_init: dict[str, list[AuthorRecord]] = defaultdict(list)
            for b in as_last:
                if len(b.name_parts) >= 2:
                    last_by_init[b.name_parts[0][0]].append(b)
            for a1 in as_first:
                other_init = a1.name_parts[-1][0]
                for a2 in last_by_init.get(other_init, ()):
                    _emit(a1, a2)
        else:
            _eval_block(block, split_by_initial=key.startswith("fold:") or key.startswith("comp:"))

    return pairs


def fit_fellegi_sunter_model(
    authors: list[AuthorRecord],
    *,
    l2: float = LLR_FIT_L2,
    min_pos: int = LLR_MIN_POS_PAIRS,
    min_neg: int = LLR_MIN_NEG_PAIRS,
    seed: int = 7,
) -> dict | None:
    """Fit a calibrated L2-regularized Fellegi-Sunter LLR model from clean same-ORCID positives and
    distinct-ORCID / same-paper same-block negatives.

    Returns ``None`` when insufficient labelled pairs exist (callers then use the analytical prior).
    """
    stats = _compute_corpus_stats(authors)
    cached_works = orcid_client.load_cached_orcid_payloads()["works"]
    works_id_cache: dict[str, set[str]] = {}

    def _works_ids(oid: str) -> set[str]:
        norm = orcid_client.normalize_orcid(oid) or oid
        if norm not in works_id_cache:
            w = cached_works.get(norm)
            if w:
                ids = orcid_client.extract_work_identifiers(w)
                works_id_cache[norm] = ids["dois"] | {f"arxiv:{ax}" for ax in ids["arxiv_ids"]}
            else:
                works_id_cache[norm] = set()
        return works_id_cache[norm]

    X_rows: list[list[float]] = []
    y_rows: list[float] = []
    for a1, a2 in _iter_candidate_pairs(authors):
        same_paper = bool(a1.paper_ids & a2.paper_ids)
        label: float | None = None
        if a1.orcid and a2.orcid:
            if a1.orcid == a2.orcid:
                if not same_paper and (a1.is_rescued_anonymous or a2.is_rescued_anonymous
                                       or orcid_names_compatible(a1.name, a2.name)):
                    label = 1.0
            else:
                # Exclude suspected dual-ORCID same-person pairs confirmed by overlapping /works.
                if not (_works_ids(a1.orcid) & _works_ids(a2.orcid)):
                    label = 0.0
        elif same_paper:
            label = 0.0
        if label is None:
            continue
        extracted = extract_pair_features(a1, a2, stats=stats, ignore_orcid=True)
        if extracted is None:
            continue
        feats, _, _ = extracted
        X_rows.append([feats[f] for f in PAIR_FEATURES])
        y_rows.append(label)

    y_arr = np.asarray(y_rows, dtype=np.float64)
    n_pos = int((y_arr == 1.0).sum())
    n_neg = int((y_arr == 0.0).sum())
    if n_pos < min_pos or n_neg < min_neg:
        return None

    X_arr = np.asarray(X_rows, dtype=np.float64)
    # 5-fold stratified OOF logits to select a precision-favoring (F_0.5) LLR threshold without overfitting.
    rng = np.random.default_rng(seed)
    pos_idx = rng.permutation(np.where(y_arr == 1.0)[0])
    neg_idx = rng.permutation(np.where(y_arr == 0.0)[0])
    folds = np.zeros(len(y_arr), dtype=np.int64)
    for k in range(5):
        folds[pos_idx[k::5]] = k
        folds[neg_idx[k::5]] = k

    oof_logits = np.zeros(len(y_arr), dtype=np.float64)
    for k in range(5):
        tr, te = folds != k, folds == k
        if not tr.any() or not te.any():
            continue
        sc_k = Scaler().fit(X_arr[tr])
        w_k = fit_logistic(sc_k(X_arr[tr]), y_arr[tr], l2=l2)
        oof_logits[te] = float(w_k[0]) + sc_k(X_arr[te]) @ w_k[1:]

    best_f05 = -1.0
    best_tau = 0.0
    for tau in np.arange(-2.0, 4.01, 0.1):
        pred = oof_logits >= tau
        tp = int((pred & (y_arr == 1.0)).sum())
        fp = int((pred & (y_arr == 0.0)).sum())
        fn = int((~pred & (y_arr == 1.0)).sum())
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 0.0
        f05 = (1.25 * prec * rec / (0.25 * prec + rec)) if (0.25 * prec + rec) else 0.0
        if f05 > best_f05 + 1e-12:
            best_f05 = f05
            best_tau = float(tau)

    scaler = Scaler().fit(X_arr)
    w_full = fit_logistic(scaler(X_arr), y_arr, l2=l2)
    return {
        "mode": "fitted",
        "features": list(PAIR_FEATURES),
        "bias": float(w_full[0]),
        "w": w_full[1:].tolist(),
        "mu": scaler.mu.tolist(),
        "sd": scaler.sd.tolist(),
        "tau_llr": best_tau,
        "n_pos": n_pos,
        "n_neg": n_neg,
        "oof_f05": round(best_f05, 4),
    }


def collect_pairwise_evidence(
    authors: list[AuthorRecord],
    *,
    model: dict | None = None,
    include_orcid_works: bool = True,
    exclude_orcid_works_ids: set[str] | None = None,
) -> nx.Graph:
    """Multi-key blocking producing a signed-LLR pairwise evidence graph."""
    stats = _compute_corpus_stats(authors)
    G = nx.Graph(emb_centered=bool(stats.get("emb_centered", False)))
    for a in authors:
        G.add_node(a.id, name=a.name)

    for a1, a2 in _iter_candidate_pairs(authors):
        cand = _score_pair(a1, a2, stats=stats, model=model)
        if cand is None:
            continue
        is_contradiction = "low_embedding_sim" in cand.reasons
        if cand.score >= EDGE_RETENTION_MIN_WEIGHT or is_contradiction:
            G.add_edge(
                a1.id,
                a2.id,
                weight=cand.score,
                llr=round(cand.score - MERGE_THRESHOLD, 4),
                reasons=cand.reasons,
            )

    if include_orcid_works:
        _add_orcid_works_verified_edges(G, authors, exclude_ids=exclude_orcid_works_ids)
    return G


def _add_orcid_works_verified_edges(
    G: nx.Graph,
    authors: list[AuthorRecord],
    *,
    exclude_ids: set[str] | None = None,
) -> int:
    """Add high-confidence ``orcid_works_verified`` edges when a cached ORCID ``/record`` or ``/works``
    lists an ORCID-less staging author's paper DOI or verified arXiv ID and names are compatible (zero HTTP)."""
    cached_works = orcid_client.load_cached_orcid_payloads()["works"]
    if not cached_works:
        return 0

    excluded = exclude_ids or set()
    owners_by_orcid: dict[str, list[AuthorRecord]] = defaultdict(list)
    orcidless_by_doi: dict[str, list[AuthorRecord]] = defaultdict(list)
    orcidless_by_arxiv: dict[str, list[AuthorRecord]] = defaultdict(list)
    records: dict[str, AuthorRecord] = {a.id: a for a in authors}

    for a in authors:
        if is_placeholder_name(a.name) or is_consortium_name(a.name):
            continue
        if a.orcid:
            oid = orcid_client.normalize_orcid(a.orcid)
            if oid and oid in cached_works:
                owners_by_orcid[oid].append(a)
        elif a.id not in excluded:
            for d in a.paper_dois:
                orcidless_by_doi[d].append(a)
            for ax in a.paper_arxiv_ids:
                orcidless_by_arxiv[ax].append(a)

    if not owners_by_orcid or (not orcidless_by_doi and not orcidless_by_arxiv):
        return 0

    added = 0
    for oid, owners in owners_by_orcid.items():
        ids = orcid_client.extract_work_identifiers(cached_works[oid])
        if not ids["dois"] and not ids["arxiv_ids"]:
            continue
        ranked_owners = sorted(owners, key=lambda o: _canonical_key(o.id, records))
        owner = ranked_owners[0]

        matched_cands: set[str] = set()
        for key_set, index in ((ids["dois"], orcidless_by_doi), (ids["arxiv_ids"], orcidless_by_arxiv)):
            for work_id in key_set:
                cands = index.get(work_id)
                if not cands:
                    continue
                compat = [
                    c for c in cands
                    if not (c.paper_ids & owner.paper_ids)
                    and orcid_names_compatible(owner.name, c.name)
                ]
                uniq_compat = {c.id: c for c in compat}
                if len(uniq_compat) == 1:
                    matched_cands.add(next(iter(uniq_compat)))

        for cid in sorted(matched_cands):
            if owner.id == cid:
                continue
            if G.has_edge(owner.id, cid):
                existing = G[owner.id][cid]
                new_w = max(float(existing.get("weight", 0.0)), W_ORCID_WORKS_VERIFIED)
                existing["weight"] = new_w
                existing["llr"] = round(new_w - MERGE_THRESHOLD, 4)
                reasons = list(existing.get("reasons") or [])
                if "orcid_works_verified" not in reasons:
                    reasons.append("orcid_works_verified")
                    existing["reasons"] = reasons
            else:
                G.add_edge(
                    owner.id,
                    cid,
                    weight=W_ORCID_WORKS_VERIFIED,
                    llr=round(W_ORCID_WORKS_VERIFIED - MERGE_THRESHOLD, 4),
                    reasons=["orcid_works_verified"],
                )
            added += 1
    return added


# ══════════════════════════════════════════════════════════════════════════════
# STAGE 3 — CONSTRAINED AVERAGE-LINKAGE CORRELATION CLUSTERING
# ══════════════════════════════════════════════════════════════════════════════

def _full_name_records_compatible(
    t1: tuple[str, ...],
    t2: tuple[str, ...],
    *,
    allow_surname_change: bool = False,
) -> bool:
    """Check whether two full-name token tuples `[given..., family]` can belong to one person."""
    if names_match_with_inversion(list(t1), list(t2)):
        return True
    if allow_surname_change and orcid_names_compatible(" ".join(t1), " ".join(t2)):
        return True
    return False


def _canonical_key(aid: str, records: dict[str, AuthorRecord]) -> tuple:
    rec = records.get(aid)
    is_synthetic = aid.startswith("NO_ID_")
    has_latin = has_latin_letters(rec.name) if rec else False
    is_init = is_initials(given_names(rec.name)) if rec and name_tokens(rec.name) else True
    has_orcid = bool(rec and rec.orcid)
    n_papers = len(rec.paper_ids) if rec else 0
    return (is_synthetic, not has_latin, is_init, not has_orcid, -n_papers, len(aid), aid)


def _cluster_centroid_sim(A: dict, B: dict) -> float | None:
    if A['vec_sum'] is None or B['vec_sum'] is None:
        return None
    na = float(np.linalg.norm(A['vec_sum']))
    nb = float(np.linalg.norm(B['vec_sum']))
    if na <= 0.0 or nb <= 0.0:
        return None
    return float(np.dot(A['vec_sum'], B['vec_sum']) / (na * nb))


def apply_scored_merges(
    G: nx.Graph,
    authors: list[AuthorRecord],
    *,
    audit: bool = True,
    locked_clusters: list[set[str]] | None = None,
) -> tuple[dict[str, str], dict[str, int]]:
    """
    Constrained average-linkage correlation clustering over signed log-odds edges ``s(u, v) = w_uv - MERGE_THRESHOLD``.

    Agglomeratively merges the globally highest-average-linkage feasible pair of clusters ``(A, B)``
    with positive correlation gain while strictly enforcing hard cannot-link constraints (same paper,
    distinct ORCIDs without verification, incompatible full names, initials-only bridging, inversion
    chains, and paper-weighted centroid divergence). Order-invariant and deterministic.
    """
    records = {a.id: a for a in authors}
    coauthor_df: Counter = Counter()
    surname_df: Counter = Counter()
    for a in authors:
        for c in a.coauthors:
            coauthor_df[c] += 1
        if a.name_parts:
            surname_df[a.name_parts[-1]] += 1
    use_hub_filter = len(authors) >= 50
    emb_centered = bool(G.graph.get("emb_centered", False))
    cached_works_map = orcid_client.load_cached_orcid_payloads()["works"]
    orcid_works_cache: dict[str, set[str]] = {}

    def _works_for(oid: str) -> set[str]:
        norm_oid = orcid_client.normalize_orcid(oid) or oid
        if norm_oid not in orcid_works_cache:
            w = cached_works_map.get(norm_oid)
            if w is not None:
                ids = orcid_client.extract_work_identifiers(w)
                orcid_works_cache[norm_oid] = ids["dois"] | {f"arxiv:{ax}" for ax in ids["arxiv_ids"]}
            else:
                orcid_works_cache[norm_oid] = set()
        return orcid_works_cache[norm_oid]

    # Build initial cluster objects (paper-weighted embedding sums) for all nodes touching >= MERGE_THRESHOLD edges.
    groups: dict[str, dict] = {}
    node_to_cid: dict[str, str] = {}
    version: dict[str, int] = {}

    def _init_node(x: str) -> str:
        if x in node_to_cid:
            return node_to_cid[x]
        a = records.get(x)
        toks = list(a.name_parts) if a and a.name_parts else (name_tokens(a.name) if a else [])
        given = toks[:-1]
        has_full = bool(given and not is_initials(given))
        emb = a.embedding if a is not None else None
        emb_weight = max(int(a.paper_count_emb) if a is not None else 0, 1)
        vec_sum = (np.asarray(emb, dtype=np.float64) * float(emb_weight)) if emb is not None else None
        groups[x] = {
            'members': [x],
            'min_id': x,
            'orcids': {a.orcid} if a and a.orcid else set(),
            'papers': set(a.paper_ids) if a else set(),
            'full_tokens': {tuple(toks)} if has_full else set(),
            'full_member_ids': {x} if has_full else set(),
            'coauthors': set(a.coauthors) if a else set(),
            'vec_sum': vec_sum,
            'vec_weight': emb_weight if emb is not None else 0,
        }
        node_to_cid[x] = x
        version[x] = 0
        return x

    def _merge_clusters_raw(c1: str, c2: str) -> str:
        A, B = groups[c1], groups[c2]
        if len(A['members']) < len(B['members']) or (len(A['members']) == len(B['members']) and A['min_id'] > B['min_id']):
            c1, c2, A, B = c2, c1, B, A
        A['members'].extend(B['members'])
        if B['min_id'] < A['min_id']:
            A['min_id'] = B['min_id']
        A['orcids'] |= B['orcids']
        A['papers'] |= B['papers']
        A['full_tokens'] |= B['full_tokens']
        A['full_member_ids'] |= B['full_member_ids']
        A['coauthors'] |= B['coauthors']
        if B['vec_sum'] is not None:
            if A['vec_sum'] is None:
                A['vec_sum'] = B['vec_sum'].copy()
            else:
                A['vec_sum'] = A['vec_sum'] + B['vec_sum']
            A['vec_weight'] += B['vec_weight']
        for m in B['members']:
            node_to_cid[m] = c1
        del groups[c2]
        version[c1] = version.get(c1, 0) + 1
        version[c2] = version.get(c2, 0) + 1
        return c1

    # Seed any monotonic Pass-1 locked clusters before agglomerative Pass-2 refinement.
    if locked_clusters:
        for cl in locked_clusters:
            sorted_m = sorted(cl)
            if len(sorted_m) < 2:
                continue
            root = _init_node(sorted_m[0])
            for m in sorted_m[1:]:
                cid_m = _init_node(m)
                if cid_m != root:
                    root = _merge_clusters_raw(root, cid_m)

    # Index positive candidate edges (>= MERGE_THRESHOLD) for active cluster neighbor discovery.
    cluster_neighbors: dict[str, set[str]] = defaultdict(set)
    for u, v, d in G.edges(data=True):
        if float(d.get('weight', 0.0)) >= MERGE_THRESHOLD:
            cu = _init_node(u)
            cv = _init_node(v)
            if cu != cv:
                cluster_neighbors[cu].add(cv)
                cluster_neighbors[cv].add(cu)

    def _pair_linkage_summary(c1: str, c2: str) -> tuple[float, float, int, int, frozenset[str], bool, bool, tuple[str, str]]:
        """Compute exact cross-cluster signed correlation gain, average linkage, counts, and strongest edge."""
        A, B = groups[c1], groups[c2]
        sum_signed = 0.0
        n_obs = 0
        n_pos = 0
        n_neg = 0
        all_reasons: set[str] = set()
        best_w = -1e9
        best_pair = ("", "")
        has_orcid = False
        has_strong_rel = False

        for u in A['members']:
            adj_u = G._adj.get(u)
            if not adj_u:
                continue
            for v in B['members']:
                data = adj_u.get(v)
                if data is None:
                    continue
                w = float(data.get('weight', 0.0))
                s = w - MERGE_THRESHOLD
                sum_signed += s
                n_obs += 1
                if w >= MERGE_THRESHOLD:
                    n_pos += 1
                else:
                    n_neg += 1
                rs = data.get('reasons') or ()
                if rs:
                    all_reasons.update(rs)
                    if 'orcid_match' in rs or 'orcid_works_verified' in rs:
                        has_orcid = True
                    if ('shared_coauthors' in rs or 'self_citation' in rs
                            or 'shared_email' in rs or 'orcid_works_verified' in rs):
                        has_strong_rel = True
                pair_uv = (u, v) if u < v else (v, u)
                if w > best_w or (w == best_w and pair_uv < best_pair):
                    best_w = w
                    best_pair = pair_uv

        n_total = len(A['members']) * len(B['members'])
        n_missing = n_total - n_obs
        if has_orcid:
            corr_gain = sum_signed
        elif len(A['members']) >= 2 and len(B['members']) >= 2:
            corr_gain = sum_signed - CORRELATION_MISSING_EDGE_PENALTY * n_missing
        else:
            corr_gain = sum_signed
        avg_linkage = corr_gain / float(max(n_total, 1))
        return corr_gain, avg_linkage, n_pos, n_neg, frozenset(all_reasons), has_orcid, has_strong_rel, best_pair

    def _can_merge(c1: str, c2: str, summary: tuple) -> str | None:
        """Return refusal reason string if (c1, c2) violates any hard constraint or correlation criterion, else None."""
        A, B = groups[c1], groups[c2]
        corr_gain, _avg, n_pos, n_neg, reasons, is_orcid_edge, has_strong_rel, (bu, bv) = summary
        if n_pos == 0:
            return "no positive edge"

        # Constraint 1: Distinct ORCIDs override.
        if A['orcids'] and B['orcids'] and A['orcids'] != B['orcids']:
            combined_orcids = A['orcids'] | B['orcids']
            same_full_name = {''.join(t) for t in A['full_tokens']} & {''.join(t) for t in B['full_tokens']}
            allowed_dual = False
            if same_full_name and len(combined_orcids) <= 2:
                o_list = sorted(combined_orcids)
                if len(o_list) == 2 and (_works_for(o_list[0]) & _works_for(o_list[1])):
                    allowed_dual = True
                elif {'shared_inst', 'shared_coauthors'} <= reasons:
                    shared_c = A['coauthors'] & B['coauthors']
                    non_hub_c = (
                        [c for c in shared_c if coauthor_df.get(c, 1) <= 200]
                        if use_hub_filter else list(shared_c)
                    )
                    u_fam = records[bu].name_parts[-1] if bu in records and records[bu].name_parts else ""
                    v_fam = records[bv].name_parts[-1] if bv in records and records[bv].name_parts else ""
                    is_mega_fam = use_hub_filter and max(surname_df.get(u_fam, 0), surname_df.get(v_fam, 0)) >= MEGA_SURNAME_MIN_DF
                    if is_mega_fam:
                        if len(non_hub_c) >= 3 and 'shared_raw_affil' in reasons:
                            allowed_dual = True
                    elif len(non_hub_c) >= 2:
                        allowed_dual = True
            if not allowed_dual:
                return 'different ORCIDs'

        # Constraint 2: Same paper cannot-link.
        if A['papers'] & B['papers']:
            return 'both on one paper'

        # Constraint 3: Full-name compatibility cannot-link.
        same_single_orcid = bool(A['orcids'] and A['orcids'] == B['orcids'] and len(A['orcids']) == 1)
        allow_surname_change = (
            same_single_orcid
            or 'shared_email' in reasons
            or 'orcid_works_verified' in reasons
        )
        if any(
            not _full_name_records_compatible(t1, t2, allow_surname_change=allow_surname_change)
            for t1 in A['full_tokens'] for t2 in B['full_tokens']
        ):
            return 'different full names'

        # Constraint 4: Initials-only bridge cannot link two full-name clusters without a direct full-name edge.
        if not is_orcid_edge and A['full_member_ids'] and B['full_member_ids']:
            has_direct_full_edge = any(
                G.has_edge(fa, fb) and float(G[fa][fb].get('weight', 0.0)) >= MERGE_THRESHOLD
                for fa in A['full_member_ids'] for fb in B['full_member_ids']
            )
            if not has_direct_full_edge:
                return 'initials bridge'

        # Constraint 5: Name-inversion chaining guard on multi-member clusters.
        if (not is_orcid_edge and not has_strong_rel and 'name_inversion' in reasons
                and (len(A['members']) >= 2 or len(B['members']) >= 2)):
            return 'inversion chain'

        # Constraint 6: Paper-weighted cluster centroid compatibility.
        both_multi = len(A['members']) >= 2 and len(B['members']) >= 2
        if not is_orcid_edge and not has_strong_rel and (len(A['members']) >= 2 or len(B['members']) >= 2):
            csim = _cluster_centroid_sim(A, B)
            if csim is not None:
                if emb_centered:
                    min_sim = CENTERED_CLUSTER_MULTI_CENTROID_MIN_SIM if both_multi else CENTERED_CLUSTER_CENTROID_MIN_SIM
                else:
                    min_sim = CLUSTER_MULTI_CENTROID_MIN_SIM if both_multi else CLUSTER_CENTROID_MIN_SIM
                if csim < min_sim:
                    return 'low cluster centroid sim'

        # Constraint 7: Signed Correlation Clustering linkage gain.
        if not is_orcid_edge and not (A['orcids'] and A['orcids'] == B['orcids']):
            if both_multi:
                cross_support = sum(
                    1 for ma in A['members'] for mb in B['members']
                    if G.has_edge(ma, mb) and float(G[ma][mb].get('weight', 0.0)) >= 1.5
                )
                shared_c_all = A['coauthors'] & B['coauthors']
                non_hub_c_all = (
                    [c for c in shared_c_all if coauthor_df.get(c, 1) <= 200]
                    if use_hub_filter else list(shared_c_all)
                )
                if cross_support < 2 and len(non_hub_c_all) < 2 and 'self_citation' not in reasons:
                    return 'single-edge cluster bridge'
                if corr_gain < 0.0 and len(non_hub_c_all) < 2 and 'self_citation' not in reasons:
                    return 'negative correlation linkage'
            elif n_neg > 0 and corr_gain < 0.0 and not has_strong_rel:
                return 'negative correlation linkage'

        return None

    # Initialize deterministic max-heap over all candidate cluster pairs (c1 < c2).
    heap: list[tuple[float, str, str, int, int]] = []
    seen_init: set[tuple[str, str]] = set()
    for c1, nbrs in cluster_neighbors.items():
        for c2 in nbrs:
            a, b = (c1, c2) if groups[c1]['min_id'] < groups[c2]['min_id'] else (c2, c1)
            if (a, b) in seen_init:
                continue
            seen_init.add((a, b))
            summary = _pair_linkage_summary(a, b)
            # Rank by (-avg_linkage, min_id_a, min_id_b) so agglomerative selection is 100% order-independent.
            heapq.heappush(heap, (-summary[1], groups[a]['min_id'], groups[b]['min_id'], version[a], version[b]))

    min_id_to_cid: dict[str, str] = {g['min_id']: cid for cid, g in groups.items()}
    refused: Counter = Counter()
    refused_pairs: set[tuple[str, str, int, int]] = set()

    while heap:
        _neg_avg, ma, mb, va, vb = heapq.heappop(heap)
        ca = min_id_to_cid.get(ma)
        cb = min_id_to_cid.get(mb)
        if ca is None or cb is None or ca == cb:
            continue
        if version.get(ca) != va or version.get(cb) != vb:
            continue

        summary = _pair_linkage_summary(ca, cb)
        why = _can_merge(ca, cb, summary)
        if why is not None:
            rkey = (ca, cb, va, vb) if ca < cb else (cb, ca, vb, va)
            if rkey not in refused_pairs:
                refused_pairs.add(rkey)
                if why != "no positive edge":
                    refused[why] += 1
            continue

        # Merge ca and cb, update neighbor sets and push updated average-linkage scores onto heap.
        old_nbrs_a = cluster_neighbors.pop(ca, set())
        old_nbrs_b = cluster_neighbors.pop(cb, set())
        del min_id_to_cid[ma]
        del min_id_to_cid[mb]
        new_cid = _merge_clusters_raw(ca, cb)
        new_min = groups[new_cid]['min_id']
        min_id_to_cid[new_min] = new_cid

        merged_nbrs = (old_nbrs_a | old_nbrs_b) - {ca, cb}
        active_nbrs: set[str] = set()
        for nb in merged_nbrs:
            if nb not in groups:
                continue
            cluster_neighbors[nb].discard(ca)
            cluster_neighbors[nb].discard(cb)
            cluster_neighbors[nb].add(new_cid)
            active_nbrs.add(nb)
        cluster_neighbors[new_cid] = active_nbrs

        for nb in sorted(active_nbrs, key=lambda x: groups[x]['min_id']):
            nb_min = groups[nb]['min_id']
            a_cid, b_cid = (new_cid, nb) if new_min < nb_min else (nb, new_cid)
            a_min, b_min = groups[a_cid]['min_id'], groups[b_cid]['min_id']
            s_upd = _pair_linkage_summary(a_cid, b_cid)
            if s_upd[2] > 0:
                heapq.heappush(heap, (-s_upd[1], a_min, b_min, version[a_cid], version[b_cid]))

    merged_into: dict[str, str] = {}
    for group in groups.values():
        if len(group['members']) < 2:
            continue
        canonical = min(group['members'], key=lambda x: _canonical_key(x, records))
        for node in sorted(group['members']):
            if node != canonical:
                merged_into[node] = canonical
                if audit:
                    _audit({"action": "merge", "id_keep": canonical, "id_merge": node, "reasons": ["scored_cluster"]})
    return merged_into, refused


def _refresh_records_from_pass1(authors: list[AuthorRecord], merges: dict[str, str]) -> tuple[list[AuthorRecord], list[set[str]]]:
    """Remap coauthors through Pass-1 canonical IDs and return locked Pass-1 clusters so Pass 2 is strictly monotonic."""
    if not merges:
        return authors, []

    clusters_by_root: dict[str, set[str]] = defaultdict(set)
    for src, dst in merges.items():
        clusters_by_root[dst].add(src)
        clusters_by_root[dst].add(dst)

    refreshed: list[AuthorRecord] = []
    for a in authors:
        self_canon = merges.get(a.id, a.id)
        new_coauth = {merges.get(c, c) for c in a.coauthors}
        new_coauth.discard(a.id)
        new_coauth.discard(self_canon)
        clone = replace(a, coauthors=new_coauth)
        clone.name_parts = list(a.name_parts)
        refreshed.append(clone)
    return refreshed, list(clusters_by_root.values())


def run_two_pass_merges(
    authors: list[AuthorRecord],
    *,
    extra_evidence_fn=None,
    audit: bool = True,
    model: dict | None = None,
    include_orcid_works: bool = True,
    exclude_orcid_works_ids: set[str] | None = None,
) -> tuple[dict[str, str], dict[str, int], nx.Graph]:
    """Two-pass monotonic iterative clustering: Pass 1 finds high-confidence clusters, refreshes coauthor IDs
    while locking Pass-1 clusters against regression, and Pass 2 joins newly unlocked matches."""
    G1 = collect_pairwise_evidence(
        authors,
        model=model,
        include_orcid_works=include_orcid_works,
        exclude_orcid_works_ids=exclude_orcid_works_ids,
    )
    if extra_evidence_fn is not None:
        extra_evidence_fn(G1, authors)
    merges1, refused1 = apply_scored_merges(G1, authors, audit=False)
    if not merges1:
        if audit:
            return apply_scored_merges(G1, authors, audit=True) + (G1,)
        return merges1, refused1, G1

    refreshed, locked = _refresh_records_from_pass1(authors, merges1)
    G2 = collect_pairwise_evidence(
        refreshed,
        model=model,
        include_orcid_works=include_orcid_works,
        exclude_orcid_works_ids=exclude_orcid_works_ids,
    )
    if extra_evidence_fn is not None:
        extra_evidence_fn(G2, refreshed)
    merges2, refused2 = apply_scored_merges(G2, refreshed, audit=audit, locked_clusters=locked)
    return merges2, refused2, G2
