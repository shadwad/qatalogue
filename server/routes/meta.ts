import express from 'express';
import { databaseGeneratedAt, getDb, onDatabaseChange } from '../services/db';
import { sendError, UnavailableError } from '../services/utils';

/**
 * GET /api/meta — facts about the loaded dataset that the UI should not hard-code.
 *   { year_min, year_max, generated_at }  publication-year range and build timestamp
 *   totals: { institution, researcher, paper }  how many the whole dataset has (what the unfiltered lists show)
 * Computed once per database: the serve DB is replaced wholesale by the pipeline, and the server notices and starts over.
 */
const router = express.Router();
const db = getDb();

type Meta = {
  year_min: number;
  year_max: number;
  totals: { institution: number; researcher: number; paper: number };
  generated_at: string;
};
let cached: Meta | null = null;
onDatabaseChange(() => { cached = null; });

router.get('/', (_req, res) => {
  try {
    if (!cached) {
      const row = db.prepare('SELECT MIN(year) AS year_min, MAX(year) AS year_max FROM paper_facts WHERE year IS NOT NULL')
        .get() as { year_min: number | null; year_max: number | null };
      if (row.year_min === null || row.year_max === null) throw new UnavailableError('No publication years in dataset (run: make all).');
      const count = (sql: string) => (db.prepare(sql).get() as { n: number }).n;
      const totals = {
        institution: count("SELECT COUNT(DISTINCT s.entity_id) AS n FROM performance_summary s JOIN institutions i ON i.inst_id = s.entity_id WHERE s.entity_type = 'institution' AND i.display_name IS NOT NULL AND TRIM(i.display_name) <> ''"),
        researcher: count("SELECT COUNT(DISTINCT s.entity_id) AS n FROM performance_summary s JOIN authors a ON a.author_id = s.entity_id WHERE s.entity_type = 'researcher' AND a.name IS NOT NULL AND TRIM(a.name) <> ''"),
        paper: count('SELECT COUNT(*) AS n FROM paper_facts'),
      };
      cached = {
        year_min: row.year_min,
        year_max: row.year_max,
        totals,
        generated_at: databaseGeneratedAt().toISOString(),
      };
    }
    res.set('Cache-Control', 'no-cache').json(cached);
  } catch (error) {
    sendError(res, error);
  }
});

export default router;
