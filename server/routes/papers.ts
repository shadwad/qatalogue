import express from 'express';
import { getDb } from '../services/db';
import { excludePlaceholders } from '../services/placeholders';
import { sendCachedDetailAsync, sendDetailFromCacheAsync } from '../services/cache';
import { InputError, queryId, round9, sendError, UNAFFILIATED_INST_ID } from '../services/utils';
import { addPaging, canonicalListFilterKey, readListFilters } from '../services/listFilters';
import { addFactFilters, authorInstLocationPredicate } from '../services/paperFilters';

interface PaperRow {
  paper_id: string;
  title: string | null;
  year: number | null;
  venue_id: string | null;
  venue_name: string | null;
  topics?: string | null;
  publication_date?: string | null;
  total_authors: number | null;
  doi: string | null;
  score_share: number;
  canonical_author_count: number;
}

const router = express.Router();
const db = getDb();

router.get('/', async (req, res) => {
  try {
    const instId = queryId(req.query.inst_id, 'inst_id');
    const authorId = queryId(req.query.author_id, 'author_id');
    if (!instId && !authorId) throw new InputError('inst_id or author_id required');
    const rawScope = req.query.location_scope;
    let locationScope: 'researcher' | 'paper' = 'researcher';
    if (rawScope !== undefined) {
      if (rawScope !== 'researcher' && rawScope !== 'paper') {
        throw new InputError('location_scope must be researcher or paper');
      }
      locationScope = rawScope;
    }
    const f = await readListFilters(req.query as Record<string, unknown>);
    const cacheKey = canonicalListFilterKey('detail:papers', f, {
      instId: instId ?? null,
      authorId: authorId ?? null,
      locationScope,
    });
    if (await sendDetailFromCacheAsync(req, res, cacheKey)) return;

    // A researcher's own papers: one row per paper, including papers with no affiliation, matching their totals.
    if (authorId && !instId) {
      const researcherParams: unknown[] = [authorId];
      let researcherQuery = `
        SELECT p.*, apf.fractional_share AS score_share, apf.canonical_author_count AS canonical_author_count
        FROM paper_facts p
        JOIN author_paper_facts apf ON apf.paper_id = p.paper_id
        JOIN authors auth ON auth.author_id = apf.author_id
        WHERE apf.author_id = ?${excludePlaceholders('apf.author_id')}
      `;
      // Default location_scope='researcher' matches /api/entries/researchers (authors.latest_location_code) so row counts
      // agree with the expanded list; location_scope='paper' filters by per-paper affiliation location.
      researcherQuery = addFactFilters(researcherQuery, researcherParams, f, 'p', placeholders => {
        const hasUnknown = f.locations.includes('');
        if (locationScope === 'researcher') {
          return hasUnknown
            ? `(UPPER(COALESCE(auth.latest_location_code, '')) IN (${placeholders}) OR auth.latest_location_code IS NULL)`
            : `UPPER(COALESCE(auth.latest_location_code, '')) IN (${placeholders})`;
        }
        const locClause = hasUnknown
          ? `(a2i.location_code IN (${placeholders}) OR a2i.location_code IS NULL)`
          : `a2i.location_code IN (${placeholders})`;
        return `EXISTS (SELECT 1 FROM author_institution_paper_facts a2i
          WHERE a2i.paper_id = p.paper_id AND a2i.author_id = apf.author_id AND ${locClause})`;
      });
      researcherQuery += f.metricMode === 'total_count' || f.metricMode === 'none'
        ? ' ORDER BY p.year DESC, p.paper_id'
        : ` ORDER BY p.year DESC, ${round9('apf.fractional_share')} DESC, p.paper_id`;
      researcherQuery = addPaging(researcherQuery, researcherParams, f);
      const researcherPapers = db.prepare(researcherQuery).all(...researcherParams) as PaperRow[];
      return await sendCachedDetailAsync(req, res, { papers: researcherPapers }, cacheKey);
    }

    if (instId === UNAFFILIATED_INST_ID) {
      if (!authorId || (f.locations.length > 0 && !f.locations.includes(''))) {
        return await sendCachedDetailAsync(req, res, { papers: [] }, cacheKey);
      }
      const unaffParams: unknown[] = [authorId];
      let unaffQuery = `
        SELECT p.*, apf.fractional_share AS score_share, apf.canonical_author_count AS canonical_author_count
        FROM paper_facts p
        JOIN author_paper_facts apf ON apf.paper_id = p.paper_id
        WHERE apf.author_id = ?${excludePlaceholders('apf.author_id')}
          AND NOT EXISTS (
            SELECT 1 FROM author_institution_paper_facts a2i
            WHERE a2i.paper_id = p.paper_id AND a2i.author_id = apf.author_id
          )
      `;
      unaffQuery = addFactFilters(unaffQuery, unaffParams, { ...f, locations: [] }, 'p', () => '1=1');
      unaffQuery += f.metricMode === 'total_count' || f.metricMode === 'none'
        ? ' ORDER BY p.year DESC, p.paper_id'
        : ` ORDER BY p.year DESC, ${round9('apf.fractional_share')} DESC, p.paper_id`;
      unaffQuery = addPaging(unaffQuery, unaffParams, f);
      const unaffPapers = db.prepare(unaffQuery).all(...unaffParams) as PaperRow[];
      return await sendCachedDetailAsync(req, res, { papers: unaffPapers }, cacheKey);
    }

    const scoreExpr = f.metricMode === 'frac_count'
      ? 'SUM(a2i.fractional_share)'
      : 'SUM(a2i.adjusted_fractional_share)';
    let query = `
      SELECT p.*, ${scoreExpr} AS score_share,
        MAX(a2i.canonical_author_count) AS canonical_author_count
      FROM paper_facts p
      JOIN author_institution_paper_facts a2i ON a2i.paper_id = p.paper_id
      LEFT JOIN institutions i ON i.inst_id = a2i.institution_id
      WHERE a2i.institution_id = ?
    `;
    const params: unknown[] = [instId];

    if (authorId) {
      query += ` AND a2i.author_id = ?${excludePlaceholders('a2i.author_id')}`;
      params.push(authorId);
    }
    query = addFactFilters(query, params, f, 'a2i', authorInstLocationPredicate('a2i', f.locations));

    const orderBy = f.metricMode === 'total_count' || f.metricMode === 'none'
      ? 'p.year DESC, p.paper_id'
      : `p.year DESC, ${round9(scoreExpr)} DESC, p.paper_id`;
    query += ` GROUP BY p.paper_id ORDER BY ${orderBy}`;
    query = addPaging(query, params, f);

    const papers = db.prepare(query).all(...params) as PaperRow[];
    await sendCachedDetailAsync(req, res, { papers }, cacheKey);
  } catch (error) {
    sendError(res, error);
  }
});

export default router;
