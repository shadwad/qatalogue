import express from 'express';
import { sendCachedEntriesAsync, sendEntriesFromCacheAsync } from '../services/cache';
import { researcherList } from '../services/entryLists';
import { canonicalListFilterKey, readListFilters } from '../services/listFilters';
import { sendError } from '../services/utils';

/** GET /api/entries/researchers: the researcher list under the sidebar's filters. The queries are in services/entryLists.ts. */
const router = express.Router();

router.get('/', async (req, res) => {
  try {
    const f = await readListFilters(req.query as Record<string, unknown>);
    const key = canonicalListFilterKey('entries:researchers', f);
    if (await sendEntriesFromCacheAsync(req, res, key)) return;
    await sendCachedEntriesAsync(req, res, researcherList(f), key);
  } catch (error) {
    sendError(res, error);
  }
});

export default router;
