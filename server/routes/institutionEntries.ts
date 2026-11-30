import express from 'express';
import { sendCachedEntriesAsync, sendEntriesFromCacheAsync } from '../services/cache';
import { institutionList } from '../services/entryLists';
import { canonicalListFilterKey, readListFilters } from '../services/listFilters';
import { sendError } from '../services/utils';

/** GET /api/entries/institutions: the institution list under the sidebar's filters. The queries are in services/entryLists.ts. */
const router = express.Router();

router.get('/', async (req, res) => {
  try {
    const f = await readListFilters(req.query as Record<string, unknown>);
    const key = canonicalListFilterKey('entries:institutions', f);
    if (await sendEntriesFromCacheAsync(req, res, key)) return;
    await sendCachedEntriesAsync(req, res, institutionList(f), key);
  } catch (error) {
    sendError(res, error);
  }
});

export default router;
