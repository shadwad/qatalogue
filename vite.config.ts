import tailwindcss from '@tailwindcss/vite';
import react from '@vitejs/plugin-react';
import fs from 'fs';
import path from 'path';
import { defineConfig, loadEnv, type HtmlTagDescriptor, type Plugin } from 'vite';
import {
  buildJsonLd,
  buildLlmsTxt,
  buildRobotsTxt,
  buildSitemapXml,
  formatYearRange,
  normalizeSiteUrl,
  serializeJsonLd,
  type CorpusVenueInfo,
  type SiteMetadataInput,
} from './shared/siteMetadata';

interface LoadedCorpus {
  yearStart?: number;
  yearEnd?: number;
  venues: CorpusVenueInfo[];
}

function loadCorpusInfo(scopePath?: string): LoadedCorpus {
  const candidates = scopePath
    ? [scopePath]
    : ['public/config/corpus.json', 'pipeline/config/scope.json'];
  for (const rel of candidates) {
    try {
      const parsed = JSON.parse(fs.readFileSync(path.resolve(__dirname, rel), 'utf8')) as {
        years?: { start?: unknown; end?: unknown };
        venues?: unknown;
      };
      const venues: CorpusVenueInfo[] = Array.isArray(parsed?.venues)
        ? parsed.venues
          .filter((v): v is { name: string; requires_topic_filter?: boolean } =>
            Boolean(v && typeof v === 'object' && typeof (v as { name?: unknown }).name === 'string'))
          .map(v => ({
            name: v.name,
            requires_topic_filter: typeof v.requires_topic_filter === 'boolean' ? v.requires_topic_filter : undefined,
          }))
        : [];
      const yearStart = typeof parsed?.years?.start === 'number' ? parsed.years.start : undefined;
      const yearEnd = typeof parsed?.years?.end === 'number' ? parsed.years.end : undefined;
      if (venues.length > 0 || yearStart !== undefined || yearEnd !== undefined) {
        return { yearStart, yearEnd, venues };
      }
    } catch {
      // Try the next candidate.
    }
  }
  return { venues: [] };
}

function readSiteConfig(): Record<string, unknown> {
  const file = path.resolve(__dirname, 'site.config.json');
  if (!fs.existsSync(file)) return {};
  try {
    const parsed = JSON.parse(fs.readFileSync(file, 'utf8'));
    return parsed && typeof parsed === 'object' ? (parsed as Record<string, unknown>) : {};
  } catch (error) {
    throw new Error(`site.config.json is not valid JSON (${error instanceof Error ? error.message : String(error)}).`);
  }
}

function siteMetadata(
  address: string,
  scopePath: string | undefined,
  version: string,
  siteCfg: Record<string, unknown>,
): Plugin {
  const url = normalizeSiteUrl(address);
  const rawRepo = siteCfg.repositoryUrl;
  const repositoryUrl = typeof rawRepo === 'string' && /^https?:\/\/\S+$/i.test(rawRepo.trim())
    ? rawRepo.trim()
    : undefined;

  const metadataInput = (): { input: SiteMetadataInput; corpus: LoadedCorpus; hasSocialPreview: boolean } => {
    const corpus = loadCorpusInfo(scopePath);
    const hasSocialPreview = fs.existsSync(path.resolve(__dirname, 'public', 'social-preview.png'));
    return {
      corpus,
      hasSocialPreview,
      input: {
        siteUrl: url,
        version,
        yearStart: corpus.yearStart,
        yearEnd: corpus.yearEnd,
        venues: corpus.venues,
        hasSocialPreview,
        repositoryUrl,
      },
    };
  };

  return {
    name: 'qatalogue-site-metadata',
    transformIndexHtml(html) {
      const { corpus, hasSocialPreview, input } = metadataInput();
      const count = corpus.venues.length > 0 ? String(corpus.venues.length) : 'selected';
      const yearRange = formatYearRange(corpus.yearStart, corpus.yearEnd);
      const yearRangeSuffix = yearRange ? ` (${yearRange})` : '';
      const replaced = html
        .replaceAll('__VENUE_COUNT__', count)
        .replaceAll('__YEAR_RANGE_SUFFIX__', yearRangeSuffix);

      const tags: HtmlTagDescriptor[] = [
        { tag: 'meta', attrs: { property: 'og:site_name', content: 'Qatalogue' }, injectTo: 'head' },
      ];
      if (fs.existsSync(path.resolve(__dirname, 'public', 'apple-touch-icon.png'))) {
        tags.push({ tag: 'link', attrs: { rel: 'apple-touch-icon', href: '/apple-touch-icon.png' }, injectTo: 'head' });
      }
      if (url) {
        tags.push(
          { tag: 'link', attrs: { rel: 'canonical', href: `${url}/` }, injectTo: 'head' },
          { tag: 'meta', attrs: { property: 'og:url', content: `${url}/` }, injectTo: 'head' },
        );
      }
      if (hasSocialPreview) {
        const image = `${url}/social-preview.png`;
        tags.push(
          { tag: 'meta', attrs: { property: 'og:image', content: image }, injectTo: 'head' },
          { tag: 'meta', attrs: { property: 'og:image:width', content: '1200' }, injectTo: 'head' },
          { tag: 'meta', attrs: { property: 'og:image:height', content: '630' }, injectTo: 'head' },
          { tag: 'meta', attrs: { property: 'og:image:alt', content: 'Qatalogue: an open bibliometric explorer for quantum information science and technology' }, injectTo: 'head' },
          { tag: 'meta', attrs: { name: 'twitter:card', content: 'summary_large_image' }, injectTo: 'head' },
          { tag: 'meta', attrs: { name: 'twitter:image', content: image }, injectTo: 'head' },
        );
      } else {
        tags.push({ tag: 'meta', attrs: { name: 'twitter:card', content: 'summary' }, injectTo: 'head' });
      }
      tags.push({
        tag: 'script',
        attrs: { type: 'application/ld+json' },
        children: serializeJsonLd(buildJsonLd(input)),
        injectTo: 'head',
      });
      return { html: replaced, tags };
    },
    generateBundle() {
      const { input } = metadataInput();
      this.emitFile({ type: 'asset', fileName: 'robots.txt', source: buildRobotsTxt(url) });
      this.emitFile({ type: 'asset', fileName: 'llms.txt', source: buildLlmsTxt(input) });
      const sitemap = buildSitemapXml(url);
      if (sitemap) {
        this.emitFile({ type: 'asset', fileName: 'sitemap.xml', source: sitemap });
      }
    },
  };
}

function omitGeneratedPublic(): Plugin {
  return {
    name: 'qatalogue-omit-generated-public',
    apply: 'build',
    closeBundle() {
      const outDir = path.resolve(__dirname, 'dist', 'client');
      fs.rmSync(path.join(outDir, 'config'), { recursive: true, force: true });
      if (!fs.existsSync(outDir)) return;
      for (const entry of fs.readdirSync(outDir)) {
        if (/^default-.*\.json\.gz(\.tmp)?$/.test(entry) || entry.endsWith('.tmp')) {
          fs.rmSync(path.join(outDir, entry), { force: true });
        }
      }
    },
  };
}

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, __dirname, '');
  const version = String(JSON.parse(fs.readFileSync(path.resolve(__dirname, 'package.json'), 'utf8')).version);
  const siteCfg = readSiteConfig();
  return {
    plugins: [react(), tailwindcss(), siteMetadata(env.SITE_URL ?? '', env.SCOPE_PATH || undefined, version, siteCfg), omitGeneratedPublic()],
    build: {
      outDir: 'dist/client',
      emptyOutDir: true,
      // The 50m world-atlas land topology (~545 kB raw) is lazy-loaded only for Map view.
      chunkSizeWarningLimit: 600,
    },
    define: {
      __APP_VERSION__: JSON.stringify(version),
      __SITE_CONFIG__: JSON.stringify(siteCfg),
    },
  };
});
