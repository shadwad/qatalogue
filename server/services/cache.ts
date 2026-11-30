import express from 'express';
import { createHash } from 'crypto';
import { gunzip, gunzipSync, gzip, gzipSync } from 'zlib';
import { promisify } from 'util';
import { LRUCache } from 'lru-cache';
import { databaseGeneratedAt, databaseGeneration, onDatabaseChange } from './db';

const gzipAsync = promisify(gzip);
const gunzipAsync = promisify(gunzip);

export interface CachedResponse {
  body: Buffer;
  compressed: boolean;
  etag: string;
}

const COMPRESS_MIN_BYTES = 1024;
const entriesCache = new LRUCache<string, CachedResponse>({
  max: 500,
  maxSize: 64 * 1024 * 1024,
  sizeCalculation: v => v.body.byteLength + 128,
  ttl: 30 * 60 * 1000,
});
const detailCache = new LRUCache<string, CachedResponse>({
  max: 5000,
  maxSize: 32 * 1024 * 1024,
  sizeCalculation: v => v.body.byteLength + 128,
  ttl: 15 * 60 * 1000,
});
onDatabaseChange(() => { entriesCache.clear(); detailCache.clear(); });

/** Deterministic SHA-1 cache key from a route prefix and canonicalized parsed filter values. */
export function canonicalCacheKey(prefix: string, parts: unknown): string {
  return `${prefix}:${createHash('sha1').update(JSON.stringify(parts)).digest('hex')}`;
}

export function buildWeakEtag(payload: Buffer): string {
  const hash = createHash('sha1').update(payload).digest('hex').slice(0, 16);
  return `W/"gen-${databaseGeneration()}-${hash}"`;
}

export function matchesIfNoneMatch(req: express.Request, etag: string): boolean {
  const header = req.headers?.['if-none-match'];
  if (!header || typeof header !== 'string') return false;
  const norm = (tag: string) => tag.trim().replace(/^W\//i, '');
  const target = norm(etag);
  return header.split(',').some(part => {
    const trimmed = part.trim();
    return trimmed === '*' || norm(trimmed) === target;
  });
}

export function acceptsGzip(req: express.Request): boolean {
  // Unit tests may pass a minimal mock request without headers; preserve gzip default there.
  if (req.headers === undefined) return true;
  return /\bgzip\b/i.test(String(req.headers['accept-encoding'] ?? ''));
}

export function encodeJsonResponse(payload: unknown, alwaysCompress = false): CachedResponse {
  const raw = Buffer.from(JSON.stringify(payload));
  const etag = buildWeakEtag(raw);
  if (alwaysCompress || raw.length >= COMPRESS_MIN_BYTES) {
    return { body: gzipSync(raw), compressed: true, etag };
  }
  return { body: raw, compressed: false, etag };
}

export async function encodeJsonResponseAsync(payload: unknown, alwaysCompress = false): Promise<CachedResponse> {
  const raw = Buffer.from(JSON.stringify(payload));
  const etag = buildWeakEtag(raw);
  if (alwaysCompress || raw.length >= COMPRESS_MIN_BYTES) {
    return { body: await gzipAsync(raw), compressed: true, etag };
  }
  return { body: raw, compressed: false, etag };
}

export function sendEncodedJson(
  req: express.Request,
  res: express.Response,
  encoded: CachedResponse,
  cacheControl?: string,
): express.Response {
  if (cacheControl) res.set('Cache-Control', cacheControl);
  if (encoded.etag) {
    res.set('ETag', encoded.etag);
    if (matchesIfNoneMatch(req, encoded.etag)) {
      if (encoded.compressed) res.set('Vary', 'Accept-Encoding');
      return res.status(304).end();
    }
  }
  if (encoded.compressed) {
    res.set('Vary', 'Accept-Encoding');
    if (acceptsGzip(req)) {
      return res.set('Content-Encoding', 'gzip').type('application/json').send(encoded.body);
    }
    return res.type('application/json').send(gunzipSync(encoded.body));
  }
  return res.type('application/json').send(encoded.body);
}

export async function sendEncodedJsonAsync(
  req: express.Request,
  res: express.Response,
  encoded: CachedResponse,
  cacheControl?: string,
): Promise<express.Response> {
  if (cacheControl) res.set('Cache-Control', cacheControl);
  if (encoded.etag) {
    res.set('ETag', encoded.etag);
    if (matchesIfNoneMatch(req, encoded.etag)) {
      if (encoded.compressed) res.set('Vary', 'Accept-Encoding');
      return res.status(304).end();
    }
  }
  if (encoded.compressed) {
    res.set('Vary', 'Accept-Encoding');
    if (acceptsGzip(req)) {
      return res.set('Content-Encoding', 'gzip').type('application/json').send(encoded.body);
    }
    return res.type('application/json').send(await gunzipAsync(encoded.body));
  }
  return res.type('application/json').send(encoded.body);
}

/** Answers from the entries cache if `key` is in it; true when it did. Lets a route skip its queries. */
export const sendEntriesFromCache = (req: express.Request, res: express.Response, key = req.originalUrl): boolean => {
  const cached = entriesCache.get(key);
  if (!cached) return false;
  sendEncodedJson(req, res, cached, 'no-cache');
  return true;
};

export const sendEntriesFromCacheAsync = async (req: express.Request, res: express.Response, key = req.originalUrl): Promise<boolean> => {
  const cached = entriesCache.get(key);
  if (!cached) return false;
  await sendEncodedJsonAsync(req, res, cached, 'no-cache');
  return true;
};

export const sendCachedEntries = (req: express.Request, res: express.Response, entries: unknown[], key = req.originalUrl) => {
  const cached = entriesCache.get(key);
  if (cached) return sendEncodedJson(req, res, cached, 'no-cache');
  const encoded = encodeJsonResponse({
    entries,
    metadata: { generated_at: databaseGeneratedAt().toISOString() },
  }, true);
  entriesCache.set(key, encoded);
  return sendEncodedJson(req, res, encoded, 'no-cache');
};

export const sendCachedEntriesAsync = async (req: express.Request, res: express.Response, entries: unknown[], key = req.originalUrl) => {
  const cached = entriesCache.get(key);
  if (cached) return sendEncodedJsonAsync(req, res, cached, 'no-cache');
  const encoded = await encodeJsonResponseAsync({
    entries,
    metadata: { generated_at: databaseGeneratedAt().toISOString() },
  }, true);
  entriesCache.set(key, encoded);
  return sendEncodedJsonAsync(req, res, encoded, 'no-cache');
};

/** Answers from the detail cache if `key` is in it; true when it did. */
export const sendDetailFromCache = (req: express.Request, res: express.Response, key = req.originalUrl): boolean => {
  const cached = detailCache.get(key);
  if (!cached) return false;
  sendEncodedJson(req, res, cached, 'no-cache');
  return true;
};

export const sendDetailFromCacheAsync = async (req: express.Request, res: express.Response, key = req.originalUrl): Promise<boolean> => {
  const cached = detailCache.get(key);
  if (!cached) return false;
  await sendEncodedJsonAsync(req, res, cached, 'no-cache');
  return true;
};

export const sendCachedDetail = (req: express.Request, res: express.Response, payload: object, key = req.originalUrl) => {
  const cached = detailCache.get(key);
  if (cached) return sendEncodedJson(req, res, cached, 'no-cache');
  const encoded = encodeJsonResponse(payload);
  detailCache.set(key, encoded);
  return sendEncodedJson(req, res, encoded, 'no-cache');
};

export const sendCachedDetailAsync = async (req: express.Request, res: express.Response, payload: object, key = req.originalUrl) => {
  const cached = detailCache.get(key);
  if (cached) return sendEncodedJsonAsync(req, res, cached, 'no-cache');
  const encoded = await encodeJsonResponseAsync(payload);
  detailCache.set(key, encoded);
  return sendEncodedJsonAsync(req, res, encoded, 'no-cache');
};
