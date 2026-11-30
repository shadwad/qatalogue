from pipeline.db.connection import open_staging

def flatten_chains_in_memory(merges: dict) -> dict:
    parent = {}
    for src, dst in merges.items():
        if src not in parent: parent[src] = src
        if dst not in parent: parent[dst] = dst
        parent[src] = dst
        
    def find(i):
        path = []
        visited = set()
        while parent.get(i, i) != i:
            if i in visited:
                break
            visited.add(i)
            path.append(i)
            i = parent.get(i, i)
        for node in path:
            parent[node] = i
        return i
        
    final_merges = {}
    for src in merges:
        dst = find(src)
        if src != dst:
            final_merges[src] = dst
    return final_merges

def _prepare_merges(existing: dict[str, str], merges: dict[str, str], flatten: bool) -> tuple[dict[str, str], list[str]]:
    if not flatten:
        return merges, []
    combined = dict(existing)
    combined.update(merges)
    targets = set(merges.values())
    cleared: list[str] = []
    # Only drop an existing redirect k -> existing[k] when keeping it creates a cycle back to k
    # (e.g. an explicit reversal A -> B when B -> A already exists). Sequential automatic merges
    # targeting an already-redirected node (Z -> X with X -> Y) stay chained and flatten to Z -> Y, X -> Y.
    for k in sorted(targets):
        if k not in existing or k in merges:
            continue
        cur = combined.get(k)
        seen = {k}
        while cur is not None and cur in combined:
            if cur in seen:
                if cur == k:
                    cleared.append(k)
                    del combined[k]
                break
            seen.add(cur)
            cur = combined.get(cur)
    final = flatten_chains_in_memory(combined)
    return final, cleared


def apply_inst_merges(merges, flatten=True):
    if not merges:
        return
    with open_staging() as conn:
        c = conn.cursor()
        existing = (dict(c.execute("SELECT inst_id, canonical_inst_id FROM institutions WHERE canonical_inst_id IS NOT NULL").fetchall())
                    if flatten else {})
        final, cleared = _prepare_merges(existing, merges, flatten)
        cleared = [k for k in cleared if k not in final]
        if cleared:
            c.executemany("UPDATE institutions SET canonical_inst_id = NULL WHERE inst_id = ?", [(k,) for k in cleared])
        c.executemany("UPDATE institutions SET canonical_inst_id = ? WHERE inst_id = ?", [(p, ch) for ch, p in final.items()])


def apply_author_merges(merges, flatten=True):
    if not merges:
        return
    from pipeline.core.placeholders import is_placeholder_name
    with open_staging() as conn:
        c = conn.cursor()
        existing = (dict(c.execute("SELECT author_id, canonical_author_id FROM authors WHERE canonical_author_id IS NOT NULL").fetchall())
                    if flatten else {})
        final, cleared = _prepare_merges(existing, merges, flatten)
        placeholders = {
            author_id for author_id, name in c.execute("SELECT author_id, name FROM authors")
            if is_placeholder_name(name)
        }
        final = {child: parent for child, parent in final.items()
                 if child not in placeholders and parent not in placeholders}
        cleared = [k for k in cleared if k not in final]
        if cleared:
            c.executemany("UPDATE authors SET canonical_author_id = NULL WHERE author_id = ?", [(k,) for k in cleared])
        c.executemany("UPDATE authors SET canonical_author_id = ? WHERE author_id = ?", [(p, ch) for ch, p in final.items()])


def apply_paper_local_merges(merges):
    if not merges:
        return
    with open_staging() as conn:
        conn.executemany("""
            UPDATE authorships
            SET corrected_institution_id = ?
            WHERE paper_id = ?
              AND (author_id = ? OR author_id IN (SELECT author_id FROM authors WHERE canonical_author_id = ?))
              AND (COALESCE(corrected_institution_id, openalex_institution_id) = ?
                   OR COALESCE(corrected_institution_id, openalex_institution_id) IN (
                       SELECT inst_id FROM institutions WHERE canonical_inst_id = ?
                   ))
        """, [(good_id, p_id, a_id, a_id, bad_inst, bad_inst) for p_id, a_id, bad_inst, good_id in merges])


def apply_author_inst_merges(merges):
    if not merges:
        return
    with open_staging() as conn:
        conn.executemany("""
            UPDATE authorships
            SET corrected_institution_id = ?
            WHERE (author_id = ? OR author_id IN (SELECT author_id FROM authors WHERE canonical_author_id = ?))
              AND (COALESCE(corrected_institution_id, openalex_institution_id) = ?
                   OR COALESCE(corrected_institution_id, openalex_institution_id) IN (
                       SELECT inst_id FROM institutions WHERE canonical_inst_id = ?
                   ))
        """, [(good_id, a_id, a_id, bad_inst, bad_inst) for a_id, bad_inst, good_id in merges])
        has_recovered = bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='recovered_affiliations'"
        ).fetchone())
        if has_recovered:
            for a_id, bad_inst, good_id in merges:
                # Drop rows where good_id is already recorded for (paper_id, author_id) before redirecting bad_inst.
                conn.execute("""
                    DELETE FROM recovered_affiliations
                    WHERE (author_id = ? OR author_id IN (SELECT author_id FROM authors WHERE canonical_author_id = ?))
                      AND (inst_id = ? OR inst_id IN (SELECT inst_id FROM institutions WHERE canonical_inst_id = ?))
                      AND EXISTS (
                          SELECT 1 FROM recovered_affiliations r2
                          WHERE r2.paper_id = recovered_affiliations.paper_id
                            AND r2.author_id = recovered_affiliations.author_id
                            AND r2.inst_id = ?
                      )
                """, (a_id, a_id, bad_inst, bad_inst, good_id))
                conn.execute("""
                    UPDATE OR IGNORE recovered_affiliations
                    SET inst_id = ?
                    WHERE (author_id = ? OR author_id IN (SELECT author_id FROM authors WHERE canonical_author_id = ?))
                      AND (inst_id = ? OR inst_id IN (SELECT inst_id FROM institutions WHERE canonical_inst_id = ?))
                """, (good_id, a_id, a_id, bad_inst, bad_inst))
