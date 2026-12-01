import express from 'express';
import { getDb } from '../services/db';
import { excludePlaceholders } from '../services/placeholders';
import { sendCachedDetailAsync, sendDetailFromCacheAsync } from '../services/cache';
import {
  factMetricExpression, locationDetails, queryId, round9, sendError, UNAFFILIATED_INST_ID,
} from '../services/utils';
import { addPaging, canonicalListFilterKey, readListFilters } from '../services/listFilters';
import { addFactFilters, authorInstLocationPredicate } from '../services/paperFilters';

interface AuthorInstitutionRow {
  institution_id: string;
  institution_name: string;
  ror: string | null;
  openalex_id: string | null;
  location_code: string | null;
  latest_year: number | null;
  fractional_score: number;
  paper_count: number;
}

const router = express.Router();
const db = getDb();

router.get('/', async (req, res) => {
  try {
    const authorId = queryId(req.query.author_id, 'author_id', true)!;
    const f = await readListFilters(req.query as Record<string, unknown>);
    const cacheKey = canonicalListFilterKey('detail:institutions', f, { authorId });
    if (await sendDetailFromCacheAsync(req, res, cacheKey)) return;

    const metricExpr = factMetricExpression(f.metricMode, 'a2i', true);
    const includeUnaffiliated = f.locations.length === 0 || f.locations.includes('');
    let affiliatedSql = `
      SELECT
        a2i.institution_id as institution_id,
        MAX(i.display_name) as institution_name,
        MAX(i.ror) as ror,
        MAX(i.openalex_id) as openalex_id,
        MAX(COALESCE(i.location_code, a2i.location_code)) as location_code,
        MAX(a2i.year) as latest_year,
        ${metricExpr} as fractional_score,
        COUNT(DISTINCT a2i.paper_id) as paper_count
      FROM author_institution_paper_facts a2i
      JOIN institutions i ON i.inst_id = a2i.institution_id
      WHERE a2i.author_id = ?${excludePlaceholders('a2i.author_id')}
    `;
    const params: unknown[] = [authorId];
    affiliatedSql = addFactFilters(affiliatedSql, params, f, 'a2i', authorInstLocationPredicate('a2i', f.locations));
    affiliatedSql += `
      GROUP BY a2i.institution_id
      HAVING MAX(i.display_name) IS NOT NULL
    `;

    let combinedSql = affiliatedSql;
    if (includeUnaffiliated) {
      let unaffiliatedSql = `
        SELECT
          ? as institution_id,
          'Unaffiliated' as institution_name,
          NULL as ror,
          NULL as openalex_id,
          NULL as location_code,
          MAX(p.year) as latest_year,
          ${factMetricExpression(f.metricMode, 'apf', false)} as fractional_score,
          COUNT(DISTINCT apf.paper_id) as paper_count
        FROM author_paper_facts apf
        JOIN paper_facts p ON p.paper_id = apf.paper_id
        WHERE apf.author_id = ?${excludePlaceholders('apf.author_id')}
          AND NOT EXISTS (
            SELECT 1 FROM author_institution_paper_facts a2i
            WHERE a2i.paper_id = apf.paper_id AND a2i.author_id = apf.author_id
          )
      `;
      params.push(UNAFFILIATED_INST_ID, authorId);
      unaffiliatedSql = addFactFilters(unaffiliatedSql, params, { ...f, locations: [] }, 'p', () => '1=1');
      unaffiliatedSql += ` GROUP BY apf.author_id`;
      combinedSql = `${affiliatedSql} UNION ALL ${unaffiliatedSql}`;
    }

    // Default chronological order when metricMode='none'; otherwise sort by the active attribution metric.
    const orderBy = f.metricMode === 'none'
      ? 'latest_year DESC, institution_name COLLATE NOCASE ASC, institution_id'
      : `${round9('fractional_score')} DESC, latest_year DESC, institution_id`;
    let query = `
      SELECT * FROM (${combinedSql})
      ORDER BY ${orderBy}
    `;
    query = addPaging(query, params, f);

    const rows = db.prepare(query).all(...params) as AuthorInstitutionRow[];
    await sendCachedDetailAsync(req, res, {
      institutions: rows.map(row => ({
        ...row,
        ...locationDetails(row.location_code),
      })),
    }, cacheKey);
  } catch (error) {
    sendError(res, error);
  }
});

export default router;
