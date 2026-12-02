import assert from 'node:assert/strict';
import test from 'node:test';
import {
  buildJsonLd,
  buildLlmsTxt,
  buildRobotsTxt,
  buildSitemapXml,
  formatYearRange,
  normalizeSiteUrl,
  serializeJsonLd,
} from '../../shared/siteMetadata';

const SAMPLE_VENUES = [
  { name: 'PRX Quantum', requires_topic_filter: false },
  { name: 'Quantum', requires_topic_filter: false },
  { name: 'Physical Review Letters', requires_topic_filter: true },
] as const;

test('normalizeSiteUrl and formatYearRange handle edge values', () => {
  assert.equal(normalizeSiteUrl(' https://qatalogue.org/// '), 'https://qatalogue.org');
  assert.equal(normalizeSiteUrl(''), '');
  assert.equal(formatYearRange(2017, 2026), '2017–2026');
  assert.equal(formatYearRange(2025, 2025), '2025');
  assert.equal(formatYearRange(2026, 2025), '');
  assert.equal(formatYearRange(undefined, 2026), '');
});

test('buildRobotsTxt blocks heavy endpoints and includes Sitemap only when siteUrl is set', () => {
  const withoutUrl = buildRobotsTxt('');
  assert.match(withoutUrl, /^User-agent: \*\nAllow: \/\n/);
  assert.match(withoutUrl, /Disallow: \/api\/search\/\n/);
  assert.match(withoutUrl, /Disallow: \/api\/network\n/);
  assert.match(withoutUrl, /Disallow: \/api\/stats\/\n/);
  assert.match(withoutUrl, /Disallow: \/api\/papers\n/);
  assert.match(withoutUrl, /Disallow: \/api\/faculty\n/);
  assert.match(withoutUrl, /Disallow: \/api\/institutions\n/);
  assert.ok(!withoutUrl.includes('Sitemap:'));

  const withUrl = buildRobotsTxt('https://qatalogue.org/');
  assert.match(withUrl, /\n\nSitemap: https:\/\/qatalogue\.org\/sitemap\.xml\n$/);
});

test('buildSitemapXml returns null when unset and valid escaped XML when set', () => {
  assert.equal(buildSitemapXml(''), null);
  const xml = buildSitemapXml('https://qatalogue.org/?a=1&b=2');
  assert.ok(xml);
  assert.match(xml, /<urlset xmlns="http:\/\/www\.sitemaps\.org\/schemas\/sitemap\/0\.9">/);
  assert.match(xml, /<loc>https:\/\/qatalogue\.org\/\?a=1&amp;b=2\/<\/loc>/);
});

test('buildLlmsTxt summarizes scope, models, sources, and licensing', () => {
  const txt = buildLlmsTxt({
    siteUrl: 'https://qatalogue.org/',
    version: '0.2.1',
    yearStart: 2017,
    yearEnd: 2026,
    venues: SAMPLE_VENUES,
  });
  assert.match(txt, /Website: https:\/\/qatalogue\.org\//);
  assert.match(txt, /Version: 0\.2\.1/);
  assert.match(txt, /Publication years:\*\* 2017–2026/);
  assert.match(txt, /Dedicated QIST venues \(2, all research articles included\):\*\* PRX Quantum, Quantum/);
  assert.match(txt, /Broad-scope venues \(1,.*?\):\*\* Physical Review Letters/);
  assert.match(txt, /Total, Fractional, Adjusted Fractional, and None/);
  assert.match(txt, /OpenAlex, ROR, arXiv, Crossref/);
  assert.match(txt, /What Qatalogue Is \(and Isn't\)/);
  assert.match(txt, /not a static league table/);
  assert.match(txt, /open, inspectable alternative to conventional quantum rankings/);
  assert.match(txt, /superconducting circuits, trapped ions, neutral atoms/);
  assert.match(txt, /Scope caveat:\*\* Counts reflect indexed primary research articles/);
  assert.match(txt, /Creator:\*\* Shadnan Azwad Khan \(https:\/\/shadwad\.github\.io\)/);
  assert.match(txt, /MIT License/);
  assert.match(txt, /CC BY 4\.0/);
});

test('buildJsonLd and serializeJsonLd emit schema.org graph safely with and without siteUrl', () => {
  const withoutUrl = buildJsonLd({
    siteUrl: '',
    version: '0.2.1',
    yearStart: 2017,
    yearEnd: 2026,
    venues: SAMPLE_VENUES,
    hasSocialPreview: true,
  });
  const graphWithout = withoutUrl['@graph'] as Array<Record<string, unknown>>;
  assert.equal(graphWithout.length, 2);
  assert.equal(graphWithout[0]['@type'], 'WebApplication');
  assert.match(String(graphWithout[0].description), /Beyond static quantum rankings/);
  assert.match(String(graphWithout[0].description), /universities, research institutes, and researchers/);
  assert.deepEqual(graphWithout[0].creator, {
    '@type': 'Person',
    name: 'Shadnan Azwad Khan',
    url: 'https://shadwad.github.io',
    sameAs: 'https://orcid.org/0000-0003-2769-6856',
  });
  assert.equal(graphWithout[0].url, undefined);
  assert.equal(graphWithout[0].image, undefined);
  assert.equal(graphWithout[1]['@type'], 'Dataset');
  assert.ok(Array.isArray(graphWithout[1].keywords));
  assert.ok((graphWithout[1].keywords as string[]).includes('Quantum Universities'));
  assert.ok((graphWithout[1].keywords as string[]).includes('Bibliometrics'));
  assert.equal(graphWithout[1].temporalCoverage, '2017/2026');
  assert.equal(graphWithout[1].url, undefined);

  const withUrl = buildJsonLd({
    siteUrl: 'https://qatalogue.org/',
    version: '0.2.1',
    yearStart: 2017,
    yearEnd: 2026,
    venues: SAMPLE_VENUES,
    hasSocialPreview: true,
    creatorName: 'Test <Author>',
  });
  const graphWith = withUrl['@graph'] as Array<Record<string, unknown>>;
  assert.equal(graphWith[0].url, 'https://qatalogue.org/');
  assert.deepEqual(graphWith[0].creator, {
    '@type': 'Person',
    name: 'Test <Author>',
    url: 'https://shadwad.github.io',
  });
  assert.equal(graphWith[0].image, 'https://qatalogue.org/social-preview.png');
  assert.equal(graphWith[1].url, 'https://qatalogue.org/');

  const serialized = serializeJsonLd(withUrl);
  assert.ok(!serialized.includes('<'));
  assert.deepEqual(JSON.parse(serialized), withUrl);
});
