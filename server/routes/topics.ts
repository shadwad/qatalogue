import express from 'express';
import { LRUCache } from 'lru-cache';
import {
  canonicalCacheKey,
  encodeJsonResponseAsync,
  sendEncodedJsonAsync,
  type CachedResponse,
} from '../services/cache';
import { computeFacetCounts } from '../services/bitsetIndex';
import { onDatabaseChange } from '../services/db';
import { readPaperFilters } from '../services/paperFilters';
import { sendError } from '../services/utils';

/**
 * GET /api/topics/counts?start_year&end_year&topic&venue&platform&location&paper_query&locationCounts
 *   { topics: { [topicOrSubtopicId]: papers }, platforms: { [platformId]: papers }, venues: { [venueName]: papers }, total }
 * With `locationCounts`, also { locations: { [locationName]: papers }, regions: { [region]: papers } }.
 * Powered by the in-memory Uint32Array bitset index (bitsetIndex.ts) for sub-millisecond leave-one-out facet counts.
 */
const router = express.Router();
const cache = new LRUCache<string, CachedResponse>({
  max: 300,
  maxSize: 32 * 1024 * 1024,
  sizeCalculation: v => v.body.byteLength + 128,
  ttl: 15 * 60 * 1000,
});
onDatabaseChange(() => { cache.clear(); });

router.get('/counts', async (req, res) => {
  try {
    const filters = await readPaperFilters(req.query as Record<string, unknown>);
    const includeLocationCounts = req.query.locationCounts === '1' || req.query.locationCounts === 'true';
    const key = canonicalCacheKey('topics:counts', {
      startYear: filters.startYear ?? null,
      endYear: filters.endYear ?? null,
      topics: [...filters.topics].sort(),
      platforms: [...filters.platforms].sort(),
      venues: [...filters.venues].sort(),
      locations: [...filters.locations].sort(),
      paperSet: filters.paperSet,
      includeLocationCounts,
    });
    const cached = cache.get(key);
    if (cached) return await sendEncodedJsonAsync(req, res, cached, 'no-cache');

    const body = computeFacetCounts(filters, includeLocationCounts);
    const encoded = await encodeJsonResponseAsync(body);
    cache.set(key, encoded);
    return await sendEncodedJsonAsync(req, res, encoded, 'no-cache');
  } catch (error) {
    sendError(res, error);
  }
});

export default router;
