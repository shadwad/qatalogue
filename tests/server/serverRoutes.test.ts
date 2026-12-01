import '../helpers/locationsFixture';
import assert from 'node:assert/strict';
import test, { after } from 'node:test';
import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import { gunzipSync, gzipSync } from 'node:zlib';
import Database from 'better-sqlite3';
import { buildFixtureServeDb } from '../helpers/fixtureDb';

const fixture = buildFixtureServeDb('qatalogue-routes-');
const configDir = path.join(fixture.tempDir, 'pipeline', 'config');
fs.mkdirSync(configDir, { recursive: true });
fs.copyFileSync(path.join(fixture.repoRoot, 'pipeline', 'config', 'embedding.json'), path.join(configDir, 'embedding.json'));
process.env.DB_PATH = fixture.dbPath;
process.env.PROJECT_ROOT = fixture.tempDir;

const { createApp } = await import('../../server/app');
const app = await createApp({ dev: false });
const server = await new Promise<http.Server>((resolve) => {
  const srv = app.listen(0, '127.0.0.1', () => resolve(srv));
});
const { port } = server.address() as { port: number };
const baseUrl = `http://127.0.0.1:${port}`;

after(async () => {
  server.closeAllConnections?.();
  await new Promise<void>(resolve => server.close(() => resolve()));
  fixture.cleanup();
});

async function request<T = Record<string, unknown>>(urlPath: string, init?: RequestInit): Promise<{ status: number; headers: Headers; body: T }> {
  const res = await fetch(`${baseUrl}${urlPath}`, init);
  const text = await res.text();
  const body = ((res.headers.get('content-type') ?? '').includes('application/json')
    ? JSON.parse(text)
    : text) as T;
  return { status: res.status, headers: res.headers, body };
}

test('GET /api/meta and unknown /api route return valid JSON', async () => {
  const meta = await request<{ year_min: number; year_max: number; totals: { institution: number; researcher: number; paper: number } }>('/api/meta');
  assert.equal(meta.status, 200);
  assert.equal(meta.headers.get('x-robots-tag'), 'noindex, nofollow');
  assert.equal(meta.body.year_min, 2023);
  assert.equal(meta.body.year_max, 2024);
  assert.equal(meta.body.totals.institution, 3);
  assert.equal(meta.body.totals.researcher, 3);
  assert.equal(meta.body.totals.paper, 3);

  const missing = await request('/api/does-not-exist');
  assert.equal(missing.status, 404);
  assert.equal(missing.headers.get('x-robots-tag'), 'noindex, nofollow');
  assert.deepEqual(missing.body, { error: 'Not found' });

  const badSummary = await request('/default-summary/unknown.json.gz');
  assert.equal(badSummary.status, 404);
  assert.equal(badSummary.headers.get('x-robots-tag'), 'noindex, nofollow');
  assert.deepEqual(badSummary.body, { error: 'Unknown default summary view' });
});

test('GET /default-summary/:view.json.gz returns 404 when unbuilt and negotiates gzip vs plain JSON when present', async () => {
  for (const view of ['institutions', 'researchers'] as const) {
    const missing = await request(`/default-summary/${view}.json.gz`);
    assert.equal(missing.status, 404);
    assert.equal(missing.headers.get('x-robots-tag'), 'noindex, nofollow');
    assert.deepEqual(missing.body, { error: 'Default summary unavailable' });
  }

  const publicDir = path.join(fixture.tempDir, 'public');
  fs.mkdirSync(publicDir, { recursive: true });
  const fixtures = {
    institutions: { entries: [{ institution_id: 'I1', total_fractional_score: 1.25 }], metadata: { generated_at: '2026-06-15T12:00:00Z' } },
    researchers: { entries: [{ type: 'researcher', author_id: 'A', total_fractional_score: 0.83 }], metadata: { generated_at: '2026-06-15T12:00:00Z' } },
  };
  for (const [view, payload] of Object.entries(fixtures)) {
    fs.writeFileSync(path.join(publicDir, `default-${view}.json.gz`), gzipSync(JSON.stringify(payload)));
    const gzipped = await rawGet(`/default-summary/${view}.json.gz`, 'gzip');
    assert.equal(gzipped.status, 200);
    assert.equal(gzipped.headers['content-encoding'], 'gzip');
    assert.equal(gzipped.headers['cache-control'], 'no-cache');
    assert.equal(gzipped.headers['vary'], 'Accept-Encoding');
    assert.equal(gzipped.headers['x-robots-tag'], 'noindex, nofollow');
    assert.deepEqual(JSON.parse(gunzipSync(gzipped.raw).toString('utf8')), payload);

    const plain = await rawGet(`/default-summary/${view}.json.gz`, 'identity');
    assert.equal(plain.status, 200);
    assert.equal(plain.headers['content-encoding'], undefined);
    assert.equal(plain.headers['cache-control'], 'no-cache');
    assert.equal(plain.headers['vary'], 'Accept-Encoding');
    assert.equal(plain.headers['x-robots-tag'], 'noindex, nofollow');
    assert.deepEqual(JSON.parse(plain.raw.toString('utf8')), payload);
  }
});

test('entries routes handle FTS edge cases, degenerate compound filters, and bad params cleanly', async () => {
  for (const endpoint of ['/api/entries/institutions', '/api/entries/researchers']) {
    const ok = await request<{ entries: unknown[] }>(endpoint);
    assert.equal(ok.status, 200);
    assert.equal(ok.body.entries.length, 3);

    const spaces = await request<{ entries: unknown[] }>(`${endpoint}?search=%20%20%20`);
    assert.equal(spaces.status, 200);
    assert.equal(spaces.body.entries.length, 3);

    const nul = await request<{ entries: unknown[] }>(`${endpoint}?search=foo%00bar`);
    assert.equal(nul.status, 200);
    assert.deepEqual(nul.body.entries, []);

    const keyword = await request(`${endpoint}?search=NOT`);
    assert.equal(keyword.status, 200);

    const emptyCompound = await request<{ entries: unknown[] }>(`${endpoint}?topic=%2B`);
    assert.equal(emptyCompound.status, 200);
    assert.deepEqual(emptyCompound.body.entries, []);

    const dupSearch = await request(`${endpoint}?search=a&search=b`);
    assert.equal(dupSearch.status, 400);

    const blankLimit = await request(`${endpoint}?limit=`);
    assert.equal(blankLimit.status, 400);

    const blankThreshold = await request(`${endpoint}?individual_threshold=`);
    assert.equal(blankThreshold.status, 400);
  }
});

test('detail routes (/api/faculty, /api/institutions, /api/papers) validate params and preserve deterministic order', async () => {
  // Missing / duplicate IDs -> 400 JSON (never 500)
  assert.equal((await request('/api/faculty')).status, 400);
  assert.equal((await request('/api/faculty?inst_id=I1&inst_id=I2')).status, 400);
  assert.equal((await request('/api/institutions')).status, 400);
  assert.equal((await request('/api/institutions?author_id=A&author_id=B')).status, 400);
  assert.equal((await request('/api/papers')).status, 400);
  assert.equal((await request('/api/papers?inst_id=I1&inst_id=I2')).status, 400);
  assert.equal((await request('/api/papers?author_id=A&author_id=B')).status, 400);

  // Faculty for I1: Alice (A) & Bob (B), placeholder Anonymous (P) excluded
  const fac = await request<{ faculty: { author_id: string }[] }>('/api/faculty?inst_id=I1');
  assert.equal(fac.status, 200);
  assert.deepEqual(fac.body.faculty.map(r => r.author_id), ['A', 'B']);

  // Location=Unknown executes cleanly against COALESCE(location_code, '')
  const facUnknown = await request<{ faculty: unknown[] }>('/api/faculty?inst_id=I1&location=Unknown');
  assert.equal(facUnknown.status, 200);
  assert.deepEqual(facUnknown.body.faculty, []);

  // Researcher's institutions (Alice at I1 US and I4 FR; location filter narrows to FR)
  const insts = await request<{ institutions: { institution_id: string }[] }>('/api/institutions?author_id=A');
  assert.equal(insts.status, 200);
  assert.deepEqual(insts.body.institutions.map(r => r.institution_id), ['I1', 'I4']);
  const instsFr = await request<{ institutions: { institution_id: string }[] }>('/api/institutions?author_id=A&location=FR');
  assert.equal(instsFr.status, 200);
  assert.deepEqual(instsFr.body.institutions.map(r => r.institution_id), ['I4']);

  // Papers: researcher-only, institution-only, both; default total_count orders by (year DESC, paper_id), while fractional modes order by score_share DESC first
  const papersA = await request<{ papers: { paper_id: string }[] }>('/api/papers?author_id=A');
  assert.equal(papersA.status, 200);
  assert.deepEqual(papersA.body.papers.map(r => r.paper_id), ['P1', 'P2']);
  const papersAFrac = await request<{ papers: { paper_id: string }[] }>('/api/papers?author_id=A&metric_mode=frac_count');
  assert.equal(papersAFrac.status, 200);
  assert.deepEqual(papersAFrac.body.papers.map(r => r.paper_id), ['P2', 'P1']);

  const papersI1 = await request<{ papers: { paper_id: string }[] }>('/api/papers?inst_id=I1');
  assert.equal(papersI1.status, 200);
  assert.deepEqual(papersI1.body.papers.map(r => r.paper_id), ['P1', 'P2', 'P3']);

  const papersAI1 = await request<{ papers: { paper_id: string }[] }>('/api/papers?inst_id=I1&author_id=A&location=US');
  assert.equal(papersAI1.status, 200);
  assert.deepEqual(papersAI1.body.papers.map(r => r.paper_id), ['P1', 'P2']);

  const papersUnknown = await request<{ papers: unknown[] }>('/api/papers?author_id=A&location=Unknown');
  assert.equal(papersUnknown.status, 200);
  assert.deepEqual(papersUnknown.body.papers, []);
});

test('GET /api/topics/counts honors locationCounts=0/false/1 and degenerate compounds', async () => {
  type TopicCountsBody = { total: number; locations?: Record<string, number>; regions?: Record<string, number> };

  const plain = await request<TopicCountsBody>('/api/topics/counts');
  assert.equal(plain.status, 200);
  assert.equal(plain.body.total, 3);
  assert.equal('locations' in plain.body, false);

  const falseFlag = await request<TopicCountsBody>('/api/topics/counts?locationCounts=false');
  assert.equal(falseFlag.status, 200);
  assert.equal('locations' in falseFlag.body, false);

  const zeroFlag = await request<TopicCountsBody>('/api/topics/counts?locationCounts=0');
  assert.equal(zeroFlag.status, 200);
  assert.equal('locations' in zeroFlag.body, false);

  const withLocations = await request<TopicCountsBody>('/api/topics/counts?locationCounts=1');
  assert.equal(withLocations.status, 200);
  assert.ok((withLocations.body.locations?.Germany ?? 0) > 0);
  assert.ok((withLocations.body.locations?.France ?? 0) > 0);
  assert.ok(Object.keys(withLocations.body.locations ?? {}).length >= 3);
  assert.ok(Object.keys(withLocations.body.regions ?? {}).length > 0);

  const emptyCompound = await request<TopicCountsBody>('/api/topics/counts?topic=%2B');
  assert.equal(emptyCompound.status, 200);
  assert.equal(emptyCompound.body.total, 0);
});

test('POST /api/network validates JSON, handles empty institution_geo, and returns deterministic edges', async () => {
  type NetworkBody = { edges: { source: string; target: string }[]; positions?: Record<string, unknown> };
  const postRaw = <T = NetworkBody>(raw: string, contentType = 'application/json') =>
    request<T>('/api/network', { method: 'POST', headers: { 'Content-Type': contentType }, body: raw });

  const malformed = await postRaw('{not json');
  assert.equal(malformed.status, 400);
  assert.ok((malformed.headers.get('content-type') ?? '').includes('application/json'));
  assert.deepEqual(malformed.body, { error: 'Invalid JSON request body' });

  const arrayBody = await postRaw('[]');
  assert.equal(arrayBody.status, 400);

  const badIdsType = await postRaw(JSON.stringify({ view: 'institution', ids: 'I1' }));
  assert.equal(badIdsType.status, 400);

  const badIdElem = await postRaw(JSON.stringify({ view: 'institution', ids: [{}] }));
  assert.equal(badIdElem.status, 400);

  const badYear = await postRaw(JSON.stringify({ view: 'institution', ids: ['I1'], start_year: '' }));
  assert.equal(badYear.status, 400);

  const invertedYears = await postRaw(JSON.stringify({ view: 'institution', ids: ['I1'], start_year: 2024, end_year: 2023 }));
  assert.equal(invertedYears.status, 400);

  const empty = await postRaw(JSON.stringify({ view: 'institution', ids: [] }));
  assert.equal(empty.status, 200);
  assert.equal(empty.headers.get('cache-control'), 'no-cache');
  assert.deepEqual(empty.body, { edges: [] });

  const instNet = await postRaw(JSON.stringify({ view: 'institution', ids: ['I1', 'I2', 'I4'] }));
  assert.equal(instNet.status, 200);
  assert.deepEqual(instNet.body.positions, {});
  assert.equal(instNet.body.edges.length, 3);
  assert.deepEqual(instNet.body.edges.map(e => `${e.source}->${e.target}`), ['I1->I2', 'I1->I4', 'I2->I4']);

  const resNet = await postRaw(JSON.stringify({ view: 'researcher', ids: ['A', 'B', 'C'] }));
  assert.equal(resNet.status, 200);
  assert.deepEqual(resNet.body.edges.map(e => `${e.source}->${e.target}`), ['A->B', 'A->C', 'B->C']);
});

test('GET /api/stats/chart, /api/stats/evidence, and /api/search/papers validate inputs', async () => {
  const chart = await request<{ papers: number; rowTotals: Record<string, number> }>('/api/stats/chart?row=year&split=topic&reference=1&topic=t1');
  assert.equal(chart.status, 200);
  assert.equal(chart.body.papers, 2);
  assert.deepEqual(chart.body.rowTotals, { 2023: 1, 2024: 2 });

  assert.equal((await request('/api/stats/chart?row=unknown')).status, 400);
  assert.equal((await request('/api/stats/chart?row=year&bin=')).status, 400);

  const evidencePapers = await request<{ total: number }>('/api/stats/evidence?field=year&value=2024');
  assert.equal(evidencePapers.status, 200);
  assert.equal(evidencePapers.body.total, 2);

  const evidenceInsts = await request<{ total: number }>('/api/stats/evidence?view=institutions&entity=institution:I1');
  assert.equal(evidenceInsts.status, 200);
  assert.ok(evidenceInsts.body.total >= 1);

  for (const field of ['authors', 'institutions', 'locations'] as const) {
    const chart = await request<{ cells: Array<{ row: string; papers: number }> }>(`/api/stats/chart?row=${field}&bin=1`);
    assert.equal(chart.status, 200);
    assert.ok(chart.body.cells.length > 0, `expected chart cells for ${field}`);
    for (const cell of chart.body.cells) {
      const ev = await request<{ total: number }>(`/api/stats/evidence?field=${field}&value=${cell.row}&bin=1&view=papers`);
      assert.equal(ev.status, 200);
      assert.equal(ev.body.total, cell.papers, `evidence parity for ${field}=${cell.row}`);
    }
  }

  const emptyEvidencePapers = await request('/api/stats/evidence?field=year&value=1999&view=papers');
  assert.equal(emptyEvidencePapers.status, 200);
  assert.deepEqual(emptyEvidencePapers.body, { total: 0, papers: [] });

  const emptyEvidenceInsts = await request('/api/stats/evidence?field=year&value=1999&view=institutions');
  assert.equal(emptyEvidenceInsts.status, 200);
  assert.deepEqual(emptyEvidenceInsts.body, { total: 0, institutions: [] });

  assert.equal((await request('/api/stats/evidence?page=')).status, 400);
  assert.equal((await request('/api/stats/evidence?field=authors&value=%20')).status, 400);
  assert.equal((await request('/api/stats/evidence?entity=institution:I1:extra')).status, 400);
  assert.equal((await request('/api/stats/evidence?field=year')).status, 400);

  const shortSearch = await request<{ results: unknown[] }>('/api/search/papers?q=a');
  assert.equal(shortSearch.status, 200);
  assert.equal(shortSearch.headers.get('cache-control'), 'no-cache');
  assert.deepEqual(shortSearch.body.results, []);

  assert.equal((await request('/api/search/papers?q=a&limit=0')).status, 400);
  assert.equal((await request('/api/search/papers?q=a&q=b')).status, 400);
  const { _setQueryEmbedderForTests } = await import('../../server/services/paperSearch');
  _setQueryEmbedderForTests(async () => null);
  try {
    const titleHit = await request<{ results: Array<{ paper_id: string }> }>('/api/search/papers?q=One');
    assert.equal(titleHit.status, 200);
    assert.equal(titleHit.body.results.some(r => r.paper_id === 'P1'), true);

    const noHit = await request<{ results: unknown[] }>('/api/search/papers?q=quantum');
    assert.equal(noHit.status, 200);
    assert.deepEqual(noHit.body.results, []);

    const boundaryQuery = encodeURIComponent(`${'x'.repeat(299)} abc`);
    const sliced = await request<{ query: string }>(`/api/search/papers?q=${boundaryQuery}`);
    assert.equal(sliced.status, 200);
    assert.equal(sliced.body.query, 'x'.repeat(299));
  } finally {
    _setQueryEmbedderForTests(null);
  }
});

function rawGet(urlPath: string, acceptEncoding: string): Promise<{ status: number; headers: http.IncomingHttpHeaders; raw: Buffer }> {
  return new Promise((resolve, reject) => {
    const req = http.get(`${baseUrl}${urlPath}`, { headers: { 'Accept-Encoding': acceptEncoding } }, res => {
      const chunks: Buffer[] = [];
      res.on('data', (chunk: Buffer) => chunks.push(chunk));
      res.on('end', () => resolve({ status: res.statusCode ?? 0, headers: res.headers, raw: Buffer.concat(chunks) }));
    });
    req.on('error', reject);
  });
}

test('compression negotiation, cache headers, and disabled x-powered-by work across cold and warm hits', async () => {
  const plain = await rawGet('/api/entries/institutions?cache_probe=1', 'identity');
  assert.equal(plain.status, 200);
  assert.equal(plain.headers['x-powered-by'], undefined);
  assert.equal(plain.headers['content-encoding'], undefined);
  assert.equal(plain.headers['cache-control'], 'no-cache');
  assert.equal(plain.headers['vary'], 'Accept-Encoding');
  const plainJson = JSON.parse(plain.raw.toString('utf8')) as { entries: unknown[] };
  assert.equal(plainJson.entries.length, 3);

  const gzipped = await rawGet('/api/entries/institutions?cache_probe=1', 'gzip, br');
  assert.equal(gzipped.status, 200);
  assert.equal(gzipped.headers['content-encoding'], 'gzip');
  assert.equal(gzipped.headers['cache-control'], 'no-cache');
  assert.equal(gzipped.headers['vary'], 'Accept-Encoding');
  const gzippedJson = JSON.parse(gunzipSync(gzipped.raw).toString('utf8')) as { entries: unknown[] };
  assert.deepEqual(gzippedJson, plainJson);

  for (const urlPath of ['/api/topics/counts', '/api/stats/chart?row=year', '/api/faculty?inst_id=I1']) {
    const cold = await request(urlPath);
    const warm = await request(urlPath);
    assert.equal(cold.status, 200);
    assert.equal(warm.status, 200);
    assert.equal(cold.headers.get('cache-control'), 'no-cache');
    assert.equal(warm.headers.get('cache-control'), 'no-cache');
    assert.equal(cold.headers.get('x-powered-by'), null);
    assert.deepEqual(warm.body, cold.body, `warm cache hit matches cold response for ${urlPath}`);
  }
});

test('/api/meta reports generated_at matching DB mtime, placeholder authors are suppressed, and dist/client isolates server bundle', async () => {
  const { databaseGeneratedAt } = await import('../../server/services/db');
  const meta = await request<{ generated_at?: string }>('/api/meta');
  assert.equal(meta.status, 200);
  assert.equal(meta.body.generated_at, databaseGeneratedAt().toISOString());

  // Placeholder author 'P' must be excluded from researcher/institution/paper/network/evidence views.
  const pInsts = await request<{ institutions: unknown[] }>('/api/institutions?author_id=P');
  assert.equal(pInsts.status, 200);
  assert.deepEqual(pInsts.body.institutions, []);

  const pPapers = await request<{ papers: unknown[] }>('/api/papers?author_id=P');
  assert.equal(pPapers.status, 200);
  assert.deepEqual(pPapers.body.papers, []);

  const net = await request<{ edges: Array<{ source: string; target: string }> }>('/api/network', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ view: 'researcher', ids: ['A', 'B', 'C', 'P'] }),
  });
  assert.equal(net.status, 200);
  assert.ok(net.body.edges.every(e => e.source !== 'P' && e.target !== 'P'));

  const pEvidence = await request<{ total: number; papers: unknown[] }>('/api/stats/evidence?entity=researcher:P&field=year&value=2023&view=papers');
  assert.equal(pEvidence.status, 200);
  assert.equal(pEvidence.headers.get('cache-control'), 'no-cache');
  assert.deepEqual(pEvidence.body, { total: 0, papers: [] });

  const aEvidence = await request<{ total: number }>('/api/stats/evidence?entity=researcher:A&field=year&value=2024&view=papers');
  assert.equal(aEvidence.status, 200);
  assert.equal(aEvidence.body.total, 2);

  const instThresh = await request<{ entries: unknown[] }>('/api/entries/institutions?metric_mode=total_count&individual_threshold=1');
  assert.equal(instThresh.status, 200);
  assert.equal(instThresh.body.entries.length, 3);

  const yearEvidence = await request('/api/stats/evidence?field=year&value=2024&view=papers');
  assert.equal(yearEvidence.status, 200);
  assert.equal(yearEvidence.headers.get('cache-control'), 'no-cache');

  // Production static isolation: dist/server.cjs & maps live outside dist/client; missing config/assets terminate with 404.
  const distDir = path.join(fixture.tempDir, 'dist');
  const clientDir = path.join(distDir, 'client');
  const configPublicDir = path.join(fixture.tempDir, 'public', 'config');
  fs.mkdirSync(clientDir, { recursive: true });
  fs.mkdirSync(configPublicDir, { recursive: true });
  fs.writeFileSync(path.join(clientDir, 'index.html'), '<!doctype html><html><body>SPA_SHELL</body></html>');
  fs.writeFileSync(path.join(clientDir, 'robots.txt'), 'User-agent: *\nAllow: /\n');
  fs.writeFileSync(path.join(clientDir, 'sitemap.xml'), '<urlset></urlset>\n');
  fs.writeFileSync(path.join(clientDir, 'llms.txt'), '# Qatalogue\n');
  fs.writeFileSync(path.join(distDir, 'server.cjs'), '// SERVER_BUNDLE_SECRET');
  fs.writeFileSync(path.join(distDir, 'server.cjs.map'), '{"mappings":"SERVER_MAP_SECRET"}');
  fs.writeFileSync(path.join(configPublicDir, 'venues.json'), '[]');
  try {
    const venuesRes = await request('/config/venues.json');
    assert.equal(venuesRes.status, 200);
    assert.equal(venuesRes.headers.get('cache-control'), 'no-cache');
    assert.equal(venuesRes.headers.get('x-robots-tag'), 'noindex, nofollow');

    const missingConfig = await request('/config/missing.json');
    assert.equal(missingConfig.status, 404);
    assert.equal(missingConfig.headers.get('x-robots-tag'), 'noindex, nofollow');
    assert.deepEqual(missingConfig.body, { error: 'Not found' });

    for (const staticMeta of ['/robots.txt', '/sitemap.xml', '/llms.txt']) {
      const res = await request<string>(staticMeta);
      assert.equal(res.status, 200);
      assert.equal(res.headers.get('cache-control'), 'no-cache');
      assert.equal(res.headers.get('x-robots-tag'), null);
    }

    const missingAsset = await request<string>('/assets/missing.js');
    assert.equal(missingAsset.status, 404);

    // The explorer is one page. Its address, with or without a query, gets the shell; any other path is a 404.
    for (const shellPath of ['/', '/?institution=1', '/index.html']) {
      const shell = await request<string>(shellPath, { headers: { accept: 'text/html' } });
      assert.equal(shell.status, 200, shellPath);
      assert.ok(String(shell.body).includes('SPA_SHELL'), shellPath);
      assert.equal(shell.headers.get('cache-control'), 'no-cache');
    }
    const unknownPage = await request<string>('/nope/deeper?x=1', { headers: { accept: 'text/html,application/xhtml+xml' } });
    assert.equal(unknownPage.status, 404);
    assert.match(unknownPage.headers.get('content-type') ?? '', /text\/html/);
    assert.equal(unknownPage.headers.get('cache-control'), 'no-cache');
    assert.ok(String(unknownPage.body).includes('Page not found'));
    assert.ok(!String(unknownPage.body).includes('SPA_SHELL'));
    assert.ok(!String(unknownPage.body).includes('nope'), 'the page does not repeat the requested path');
    for (const probe of ['/apple-touch-icon.png', '/wp-login.php', '/.env']) {
      const other = await request<string>(probe, { headers: { accept: 'image/avif,image/webp,*/*;q=0.8' } });
      assert.equal(other.status, 404, probe);
      assert.match(other.headers.get('content-type') ?? '', /text\/plain/);
      assert.equal(other.body, 'Not found');
    }
    for (const method of ['POST', 'PUT']) {
      const res = await request<string>('/wp-login.php', { method, headers: { accept: 'text/html' } });
      assert.equal(res.status, 404, method);
      assert.match(res.headers.get('content-type') ?? '', /text\/plain/);
      assert.equal(res.headers.get('cache-control'), 'no-cache');
      assert.equal(res.body, 'Not found');
    }

    const serverBundle = await request<string>('/server.cjs');
    assert.ok(!String(serverBundle.body).includes('SERVER_BUNDLE_SECRET'));

    const serverMap = await request<string>('/server.cjs.map');
    assert.ok(!String(serverMap.body).includes('SERVER_MAP_SECRET'));
  } finally {
    fs.rmSync(distDir, { recursive: true, force: true });
    fs.rmSync(path.join(fixture.tempDir, 'public', 'config'), { recursive: true, force: true });
  }
});

test('detail routes expose unaffiliated researcher papers and sort faculty alphabetically under metric_mode=none', async () => {
  const db = new Database(fixture.dbPath);
  try {
    db.exec(`
      INSERT INTO authors (author_id, name, orcid, is_placeholder, latest_affiliation, latest_location_code, search_aliases) VALUES
        ('U_ONLY', 'Unaffiliated Only', NULL, 0, NULL, NULL, NULL),
        ('U_PARTIAL', 'Partially Affiliated', NULL, 0, 'Institute X', 'US', NULL),
        ('A_ALPHA', 'Alpha Author', NULL, 0, 'Order Inst', 'US', NULL),
        ('A_ZED', 'Zed Author', NULL, 0, 'Order Inst', 'US', NULL);
      INSERT INTO institutions (inst_id, display_name, ror, location_code, openalex_id, search_aliases) VALUES
        ('I_NONE_ORDER', 'Order Inst', NULL, 'US', 'I_NONE_ORDER', NULL);
      INSERT INTO paper_facts (paper_id, title, year, venue_id, venue_name, total_authors, doi, publication_date) VALUES
        ('PU_ONLY', 'Solo Unaffiliated Paper', 2024, 'S4210195673', 'PRX Quantum', 1, NULL, '2024-05-01'),
        ('PU_AFF', 'Affiliated Paper', 2024, 'S4210195673', 'PRX Quantum', 1, NULL, '2024-06-01'),
        ('PU_UNAFF', 'Second Unaffiliated Paper', 2023, 'S4210195673', 'PRX Quantum', 1, NULL, '2023-06-01'),
        ('P_ORD1', 'Order One', 2024, 'S4210195673', 'PRX Quantum', 1, NULL, '2024-01-01'),
        ('P_ORD2', 'Order Two', 2024, 'S4210195673', 'PRX Quantum', 1, NULL, '2024-02-01'),
        ('P_ORD3', 'Order Three', 2024, 'S4210195673', 'PRX Quantum', 1, NULL, '2024-03-01');
      INSERT INTO author_paper_facts (author_id, paper_id, canonical_author_count, fractional_share, total_authors) VALUES
        ('U_ONLY', 'PU_ONLY', 1, 1.0, 1),
        ('U_PARTIAL', 'PU_AFF', 1, 1.0, 1),
        ('U_PARTIAL', 'PU_UNAFF', 1, 1.0, 1);
      INSERT INTO author_institution_paper_facts (author_id, institution_id, paper_id, year, venue_id, location_code, canonical_author_count, fractional_share, adjusted_fractional_share) VALUES
        ('U_PARTIAL', 'I1', 'PU_AFF', 2024, 'S4210195673', 'US', 1, 1.0, 1.0),
        ('A_ZED', 'I_NONE_ORDER', 'P_ORD1', 2024, 'S4210195673', 'US', 1, 1.0, 1.0),
        ('A_ZED', 'I_NONE_ORDER', 'P_ORD2', 2024, 'S4210195673', 'US', 1, 1.0, 1.0),
        ('A_ALPHA', 'I_NONE_ORDER', 'P_ORD3', 2024, 'S4210195673', 'US', 1, 1.0, 1.0);
    `);
  } finally {
    db.close();
  }

  const uOnlyInsts = await request<{ institutions: Array<{ institution_id: string; institution_name: string; paper_count: number }> }>(
    '/api/institutions?author_id=U_ONLY',
  );
  assert.equal(uOnlyInsts.status, 200);
  assert.deepEqual(
    uOnlyInsts.body.institutions.map(i => ({ id: i.institution_id, name: i.institution_name, papers: i.paper_count })),
    [{ id: '__unaffiliated__', name: 'Unaffiliated', papers: 1 }],
  );

  const uOnlyUs = await request<{ institutions: unknown[] }>('/api/institutions?author_id=U_ONLY&location=US');
  assert.equal(uOnlyUs.status, 200);
  assert.deepEqual(uOnlyUs.body.institutions, []);

  const uOnlyUnknown = await request<{ institutions: Array<{ institution_id: string }> }>('/api/institutions?author_id=U_ONLY&location=Unknown');
  assert.equal(uOnlyUnknown.status, 200);
  assert.deepEqual(uOnlyUnknown.body.institutions.map(i => i.institution_id), ['__unaffiliated__']);

  const uOnlyPapers = await request<{ papers: Array<{ paper_id: string }> }>('/api/papers?author_id=U_ONLY&inst_id=__unaffiliated__');
  assert.equal(uOnlyPapers.status, 200);
  assert.deepEqual(uOnlyPapers.body.papers.map(p => p.paper_id), ['PU_ONLY']);

  const uPartialInsts = await request<{ institutions: Array<{ institution_id: string }> }>('/api/institutions?author_id=U_PARTIAL');
  assert.equal(uPartialInsts.status, 200);
  assert.deepEqual(uPartialInsts.body.institutions.map(i => i.institution_id), ['I1', '__unaffiliated__']);

  const uPartialUnaffPapers = await request<{ papers: Array<{ paper_id: string }> }>('/api/papers?author_id=U_PARTIAL&inst_id=__unaffiliated__');
  assert.equal(uPartialUnaffPapers.status, 200);
  assert.deepEqual(uPartialUnaffPapers.body.papers.map(p => p.paper_id), ['PU_UNAFF']);

  const unaffWithoutAuthor = await request<{ papers: unknown[] }>('/api/papers?inst_id=__unaffiliated__');
  assert.equal(unaffWithoutAuthor.status, 200);
  assert.deepEqual(unaffWithoutAuthor.body.papers, []);

  const facTotal = await request<{ faculty: Array<{ author_id: string }> }>('/api/faculty?inst_id=I_NONE_ORDER&metric_mode=total_count');
  assert.equal(facTotal.status, 200);
  assert.deepEqual(facTotal.body.faculty.map(f => f.author_id), ['A_ZED', 'A_ALPHA']);

  const facTotalThresh = await request<{ faculty: Array<{ author_id: string }> }>(
    '/api/faculty?inst_id=I_NONE_ORDER&metric_mode=total_count&individual_threshold=2',
  );
  assert.equal(facTotalThresh.status, 200);
  assert.deepEqual(facTotalThresh.body.faculty.map(f => f.author_id), ['A_ZED']);

  const facNone = await request<{ faculty: Array<{ author_id: string }> }>('/api/faculty?inst_id=I_NONE_ORDER&metric_mode=none');
  assert.equal(facNone.status, 200);
  assert.deepEqual(facNone.body.faculty.map(f => f.author_id), ['A_ALPHA', 'A_ZED']);

  const facNoneWithThresh = await request<{ faculty: Array<{ author_id: string }> }>(
    '/api/faculty?inst_id=I_NONE_ORDER&metric_mode=none&individual_threshold=2',
  );
  assert.equal(facNoneWithThresh.status, 200);
  assert.deepEqual(facNoneWithThresh.body.faculty.map(f => f.author_id), ['A_ALPHA', 'A_ZED']);
});
