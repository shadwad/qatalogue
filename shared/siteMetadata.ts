/** Builders for robots.txt, sitemap.xml, llms.txt, and schema.org JSON-LD. */

export interface CorpusVenueInfo {
  name: string;
  requires_topic_filter?: boolean;
}

export interface SiteMetadataInput {
  siteUrl?: string;
  version: string;
  yearStart?: number;
  yearEnd?: number;
  venues: readonly CorpusVenueInfo[];
  hasSocialPreview?: boolean;
  repositoryUrl?: string;
  creatorName?: string;
  creatorUrl?: string;
  creatorSameAs?: string;
}

const DEFAULT_CREATOR_NAME = 'Shadnan Azwad Khan';
const DEFAULT_CREATOR_URL = 'https://shadwad.github.io';
const DEFAULT_CREATOR_SAME_AS = 'https://orcid.org/0000-0003-2769-6856';
const DEFAULT_REPOSITORY_URL = 'https://github.com/shadwad/qatalogue';

/** Trim whitespace and trailing slashes from a configured site URL. */
export function normalizeSiteUrl(raw: string): string {
  return (raw || '').trim().replace(/\/+$/, '');
}

/** Format an inclusive year range string (e.g. "2017–2026" or "2024"), or "" when unset. */
export function formatYearRange(yearStart?: number, yearEnd?: number): string {
  if (
    typeof yearStart !== 'number'
    || typeof yearEnd !== 'number'
    || !Number.isInteger(yearStart)
    || !Number.isInteger(yearEnd)
    || yearStart > yearEnd
  ) {
    return '';
  }
  return yearStart === yearEnd ? String(yearStart) : `${yearStart}–${yearEnd}`;
}

function xmlEscape(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&apos;');
}

function validYears(yearStart?: number, yearEnd?: number): yearStart is number {
  return (
    typeof yearStart === 'number'
    && typeof yearEnd === 'number'
    && Number.isInteger(yearStart)
    && Number.isInteger(yearEnd)
    && yearStart <= yearEnd
  );
}

/** Build robots.txt allowing SPA rendering assets while blocking heavy API/detail endpoints. */
export function buildRobotsTxt(siteUrl: string): string {
  const url = normalizeSiteUrl(siteUrl);
  const lines = [
    'User-agent: *',
    'Allow: /',
    'Disallow: /api/search/',
    'Disallow: /api/network',
    'Disallow: /api/stats/',
    'Disallow: /api/papers',
    'Disallow: /api/faculty',
    'Disallow: /api/institutions',
  ];
  if (url) {
    lines.push('', `Sitemap: ${url}/sitemap.xml`);
  }
  return `${lines.join('\n')}\n`;
}

/** Build a single-URL sitemap.xml for the canonical root when `siteUrl` is configured. */
export function buildSitemapXml(siteUrl: string): string | null {
  const url = normalizeSiteUrl(siteUrl);
  if (!url) return null;
  return [
    '<?xml version="1.0" encoding="UTF-8"?>',
    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    '  <url>',
    `    <loc>${xmlEscape(`${url}/`)}</loc>`,
    '  </url>',
    '</urlset>',
    '',
  ].join('\n');
}

/** Build a concise plain-Markdown llms.txt summary synchronized with corpus scope and version. */
export function buildLlmsTxt(input: SiteMetadataInput): string {
  const url = normalizeSiteUrl(input.siteUrl ?? '');
  const repoUrl = normalizeSiteUrl(input.repositoryUrl ?? '') || DEFAULT_REPOSITORY_URL;
  const creatorName = (input.creatorName ?? '').trim() || DEFAULT_CREATOR_NAME;
  const creatorUrl = (input.creatorUrl ?? '').trim() || DEFAULT_CREATOR_URL;
  const yearRange = formatYearRange(input.yearStart, input.yearEnd);

  const dedicated = input.venues.filter(v => v.requires_topic_filter === false).map(v => v.name);
  const broad = input.venues.filter(v => v.requires_topic_filter !== false).map(v => v.name);

  const lines: string[] = [
    '# Qatalogue',
    '',
    '> An open bibliometric explorer for Quantum Information Science and Technology (QIST).',
    '',
  ];
  if (url) {
    lines.push(`- Website: ${url}/`);
  }
  lines.push(`- Source repository: ${repoUrl}`);
  lines.push(`- Version: ${input.version}`);
  lines.push(
    '',
    '## Overview',
    '',
    'Qatalogue indexes primary QIST research publications to support transparent discovery across institutions, researchers, collaboration networks, statistical trends, and papers.',
    '',
    '- **Lists:** Universities, research institutes, and researchers compared and filtered by topic, subtopic, hardware platform, venue, year, region, and location, with expandable publication evidence.',
    '- **Attribution models:** Total, Fractional, Adjusted Fractional, and None (alphabetical).',
    '- **Collaboration networks:** Force-directed and world-map co-authorship and institutional graphs with PNG export.',
    '- **Statistical charts:** Cross-tabulations, time trends, histograms, scatter plots, and heat grids with evidence tables and CSV/PNG export.',
    '- **Paper search:** Hybrid SQLite FTS5 lexical matching and `Xenova/bge-small-en-v1.5` semantic similarity search.',
    '',
    '## What Qatalogue Is (and Isn\'t)',
    '',
    'Qatalogue is not a static league table or quality ranking of quantum universities. Rather than publishing a single opaque score, it offers an open, inspectable alternative to conventional quantum rankings: users can compare universities, research institutes, and researchers by primary research output across the indexed QIST venues, filter by subfield, hardware platform (superconducting circuits, trapped ions, neutral atoms, photonics, semiconductor spins & dots, color centers, and topological qubits), region, and year range, choose an attribution model (Total, Fractional, Adjusted Fractional, or None for alphabetical browsing), and inspect every underlying publication.',
    '',
    '- **Common uses:** Comparing university and institute output in specific QIST subfields, finding active research groups and prospective PhD/postdoc advisors by hardware platform or topic, exploring collaboration networks, and tracking publication trends.',
    '- **Scope caveat:** Counts reflect indexed primary research articles in the selected venues—not a measure of scientific quality, impact, or prestige.',
    '',
    '## Corpus Scope',
    '',
  );

  if (yearRange) {
    lines.push(`- **Publication years:** ${yearRange}`);
  }
  lines.push(`- **Venues:** ${input.venues.length} journals and conference proceedings`);
  if (dedicated.length > 0) {
    lines.push(`- **Dedicated QIST venues (${dedicated.length}, all research articles included):** ${dedicated.join(', ')}`);
  }
  if (broad.length > 0) {
    lines.push(`- **Broad-scope venues (${broad.length}, filtered via uniform OpenAlex QIST recall and a calibrated paper-level QIST relevance gate):** ${broad.join(', ')}`);
  }

  lines.push(
    '',
    '## Data Sources & Methodology',
    '',
    '- **Primary sources:** OpenAlex, ROR, arXiv, Crossref (including Retraction Watch), ORCID, INSPIRE-HEP, DataCite, and open-access CC-BY/CC0 APS records.',
    '- **Build pipeline:** Excludes non-research items (reviews, news, errata, retractions), deduplicates records by DOI, verified arXiv ID, and metadata similarity, applies the broad-scope QIST relevance gate, assigns curated topics and hardware platforms, and disambiguates authors and institutions.',
    '- **Abstract handling:** Abstracts are indexed strictly at build time for topic assignment and contentless full-text search; abstracts are never redistributed.',
    '',
    '## License & Citation',
    '',
    `- **Creator:** ${creatorName} (${creatorUrl})`,
    '- **Code license:** MIT License',
    '- **Derived data & site content license:** CC BY 4.0 (source records retain their own upstream terms)',
    `- **Citation:** See \`CITATION.cff\` in ${repoUrl}`,
    '',
  );

  return lines.join('\n');
}

/** Build schema.org WebApplication and Dataset JSON-LD graph. */
export function buildJsonLd(input: SiteMetadataInput): Record<string, unknown> {
  const url = normalizeSiteUrl(input.siteUrl ?? '');
  const repoUrl = normalizeSiteUrl(input.repositoryUrl ?? '') || DEFAULT_REPOSITORY_URL;
  const creatorName = (input.creatorName ?? '').trim() || DEFAULT_CREATOR_NAME;
  const creatorUrl = (input.creatorUrl ?? '').trim() || DEFAULT_CREATOR_URL;
  const creatorSameAs = (input.creatorSameAs ?? '').trim()
    || (creatorName === DEFAULT_CREATOR_NAME && !input.creatorUrl?.trim() ? DEFAULT_CREATOR_SAME_AS : '');
  const yearRange = formatYearRange(input.yearStart, input.yearEnd);

  const creator: Record<string, unknown> = {
    '@type': 'Person',
    name: creatorName,
  };
  if (creatorUrl) {
    creator.url = creatorUrl;
  }
  if (creatorSameAs) {
    creator.sameAs = creatorSameAs;
  }

  const venuePart = input.venues.length > 0 ? ` across ${input.venues.length} venues` : '';
  const yearPart = yearRange ? ` (${yearRange})` : '';

  const webApp: Record<string, unknown> = {
    '@type': 'WebApplication',
    name: 'Qatalogue',
    description: `Beyond static quantum rankings: an open bibliometric explorer for comparing universities, research institutes, and researchers in Quantum Information Science and Technology${venuePart}${yearPart}.`,
    applicationCategory: 'ReferenceApplication',
    operatingSystem: 'Web',
    isAccessibleForFree: true,
    softwareVersion: input.version,
    license: 'https://opensource.org/license/mit',
    codeRepository: repoUrl,
    creator,
    featureList: [
      'Transparent, filterable publication counts across universities, research institutes, and researchers (an open alternative to static quantum rankings, including an unranked alphabetical mode)',
      'Four attribution models: Total, Fractional, Adjusted Fractional, and None',
      'Interactive force-directed and world-map collaboration networks',
      'Statistical charts with evidence tables and CSV/PNG export',
      'Hybrid lexical and semantic QIST paper search',
    ],
  };

  if (url) {
    webApp.url = `${url}/`;
    if (input.hasSocialPreview) {
      webApp.image = `${url}/social-preview.png`;
    }
  }

  const dataset: Record<string, unknown> = {
    '@type': 'Dataset',
    name: 'Qatalogue QIST Bibliometric Dataset',
    description: `Curated bibliometric summaries, topic classifications, collaboration graphs, and search indexes for Quantum Information Science and Technology${venuePart}${yearPart}.`,
    isAccessibleForFree: true,
    license: 'https://creativecommons.org/licenses/by/4.0/',
    creator,
    keywords: [
      'Quantum Information Science and Technology',
      'QIST',
      'Quantum Computing',
      'Quantum Universities',
      'Quantum Research Institutions',
      'Bibliometrics',
      'Scientometrics',
      'OpenAlex',
    ],
    sameAs: repoUrl,
  };

  if (validYears(input.yearStart, input.yearEnd)) {
    dataset.temporalCoverage = `${input.yearStart}/${input.yearEnd}`;
  }
  if (url) {
    dataset.url = `${url}/`;
  }

  return {
    '@context': 'https://schema.org',
    '@graph': [webApp, dataset],
  };
}

/** Serialize a JSON-LD object safely for inline HTML script tags. */
export function serializeJsonLd(doc: Record<string, unknown>): string {
  return JSON.stringify(doc).replace(/</g, '\\u003c');
}
