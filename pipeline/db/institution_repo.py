from pipeline.db.connection import open_staging


def get_paper_local_institutions():
    with open_staging() as conn:
        c = conn.cursor()
        has_anomalies = bool(c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='anomalous_affiliations'"
        ).fetchone())
        a2_anom = (
            " AND NOT EXISTS (SELECT 1 FROM anomalous_affiliations an2 "
            "WHERE an2.paper_id = a2.paper_id AND an2.author_id = a2.author_id)"
            if has_anomalies else ""
        )
        a_anom = (
            " AND NOT EXISTS (SELECT 1 FROM anomalous_affiliations an "
            "WHERE an.paper_id = a.paper_id AND an.author_id = a.author_id)"
            if has_anomalies else ""
        )
        c.execute(f"""
            SELECT
                a.paper_id, 
                COALESCE(auth.canonical_author_id, a.author_id) as author_id, 
                auth.orcid,
                COALESCE(inst.canonical_inst_id, a.corrected_institution_id, a.openalex_institution_id) AS eff_inst,
                COALESCE(cinst.display_name, inst.display_name),
                COALESCE(cinst.ror, inst.ror)
            FROM authorships a
            JOIN authors auth ON a.author_id = auth.author_id
            JOIN institutions inst ON inst.inst_id = COALESCE(a.corrected_institution_id, a.openalex_institution_id)
            LEFT JOIN institutions cinst ON cinst.inst_id = COALESCE(inst.canonical_inst_id, inst.inst_id)
            WHERE a.paper_id IN (
                SELECT paper_id FROM authorships a2
                LEFT JOIN institutions inst2 ON inst2.inst_id = COALESCE(a2.corrected_institution_id, a2.openalex_institution_id)
                WHERE a2.openalex_institution_id IS NOT NULL AND a2.corrected_institution_id IS NULL
                  AND a2.paper_id NOT IN (SELECT paper_id FROM duplicate_papers){a2_anom}
                GROUP BY paper_id
                HAVING COUNT(DISTINCT COALESCE(inst2.canonical_inst_id, a2.corrected_institution_id, a2.openalex_institution_id)) > 1
            )
              AND a.paper_id NOT IN (SELECT paper_id FROM duplicate_papers){a_anom}
        """)
        return c.fetchall()


def get_all_institutions():
    with open_staging() as conn:
        c = conn.cursor()
        c.execute("""
            SELECT inst_id, ror, openalex_id, display_name, location_code
            FROM institutions
            WHERE canonical_inst_id IS NULL OR canonical_inst_id = inst_id
            ORDER BY inst_id
        """)
        return c.fetchall()


def get_author_inst_histories():
    with open_staging() as conn:
        c = conn.cursor()
        has_anomalies = bool(c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='anomalous_affiliations'"
        ).fetchone())
        anom_sql = (
            " AND NOT EXISTS (SELECT 1 FROM anomalous_affiliations an "
            "WHERE an.paper_id = a.paper_id AND an.author_id = a.author_id)"
            if has_anomalies else ""
        )
        c.execute(f"""
            SELECT
                COALESCE(au.canonical_author_id, eff.author_id),
                COALESCE(i.canonical_inst_id, eff.inst_id),
                MIN(i.display_name),
                MAX(i.location_code),
                COUNT(DISTINCT eff.paper_id) as paper_count,
                MAX(i.ror)
            FROM (
                SELECT a.paper_id, a.author_id,
                       COALESCE(a.corrected_institution_id, a.openalex_institution_id, r.inst_id) AS inst_id
                FROM authorships a
                LEFT JOIN recovered_affiliations r
                  ON a.openalex_institution_id IS NULL AND a.corrected_institution_id IS NULL
                 AND r.paper_id = a.paper_id AND r.author_id = a.author_id
                WHERE a.paper_id NOT IN (SELECT paper_id FROM duplicate_papers){anom_sql}
                UNION
                SELECT r.paper_id, r.author_id, r.inst_id
                FROM recovered_affiliations r
                WHERE r.paper_id NOT IN (SELECT paper_id FROM duplicate_papers)
            ) eff
            JOIN authors au ON au.author_id = eff.author_id
            JOIN institutions i ON i.inst_id = eff.inst_id
            WHERE eff.inst_id IS NOT NULL
            GROUP BY COALESCE(au.canonical_author_id, eff.author_id), COALESCE(i.canonical_inst_id, eff.inst_id)
        """)
        return c.fetchall()
