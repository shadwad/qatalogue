# Changelog

All notable changes to Qatalogue are documented in this file.

## [0.2.2] - 2026-11-30

### Changed
- **Default attribution model (`Total`):** Switched the default attribution model for both institutions and researchers from `Adjusted Fractional` / `Fractional` to `Total` (`total_count`) across URL state, pre-built default summaries (`build_default_summary.py`, `check_build.py`), server defaults (`listFilters.ts`, `entryLists.ts`, `utils.ts`, `papers.ts`), and startup warmup (`server.ts`).
- **Attribution controls & focus switching:** Reordered the attribution menu, tooltips, and documentation to list *Total*, *Fractional*, *Adjusted Fractional*, and *None*; switching between Institutions and Researchers now preserves compatible models (*Total*, *Fractional*, *None*) and maps *Adjusted Fractional* to *Fractional* for researchers.
- **Formatting & default-summary safeguards:** Formatted `Total` scores in rows, papers, and network details as whole numbers, omitted the duplicate `Papers` row in `NetworkInspector` under `Total`, matched threshold slider decimal precision to each step, tagged `default-*.json.gz` with `metadata.metric_mode` so mismatched static summaries fall back cleanly to the API, and added `--live` (`make default ARGS=--live`) to rebuild default summaries directly from `data/serve.db`.
- **Dependencies & CI:** Updated `d3-polygon` (`3.0.2`), `tsx` (`4.23.15`), and GitHub Actions workflow steps (`checkout`, `setup-python`, `setup-node` v7).

### Fixed
- **Unknown paths (`server/app.ts`, `server/services/notFoundPage.ts`):** The production server answers any request to a path other than `/` and its static files with a 404 (a short HTML page for `GET`/`HEAD` browser requests, plain text otherwise, including non-`GET` methods, without repeating the requested path) instead of serving the explorer with a 200.

## [0.2.1] - 2026-11-30

### Added
- **Site metadata & discovery (`shared/siteMetadata.ts`, `vite.config.ts`):** Emits `robots.txt` and `llms.txt` on build (plus `sitemap.xml` when `SITE_URL` is set), injects `og:site_name` and `schema.org` `WebApplication` + `Dataset` JSON-LD into `index.html`, and adds a `<noscript>` overview with `data-nosnippet` on the loading fallback.
- **Response headers (`server/app.ts`):** Sends `X-Robots-Tag: noindex, nofollow` on `/api`, `/default-summary/:view.json.gz`, and `/config` responses, and `Cache-Control: no-cache` on `robots.txt`, `sitemap.xml`, and `llms.txt`.
- **Footer polish (`SiteFooter.tsx`):** Adds an external-link icon and screen-reader notice to the GitHub repository link.

### Changed
- **`.gitignore`:** Ignores deploy-overlay artifacts (`deploy/`, `public/social-preview.svg`) alongside local runtime config (`site.config*.json`, `public/*.png`).
- **Pipeline maintenance:** `make import` now forwards `$(ARGS)` to `import.py` (supporting `make import ARGS=--refresh`), and `archive_data.py` copies `public/config/location_mapping.json` alongside the other served config files.

## [0.2.0] - 2026-11-30

### Added
- **Offline reference DB (`make offline-data`):** Indexes the Zenodo ROR v2 dump, Crossref Retraction Watch CSV, and arXiv OAI-PMH records (`quant-ph`, `cond-mat`, `physics`) into `data/reference.db` (`ROR_DUMP=0`, `RETRACTION_WATCH=0`, `ARXIV_DUMP=0` opt-outs).
- **Build preflight (`make preflight`):** Validates scope, embedding config, hand-curated inputs (`hand_inputs.py`), `POLITE_POOL_EMAIL`, SQLite 3.45.0+, and Node before fetching.
- **Multi-source enrichment (`enrich_papers.py`):** Adds cached polite-pool clients with 21-day miss TTLs (`cache_store.py`) for Crossref, ORCID Public API, INSPIRE-HEP, DataCite, Europe PMC, PubMed E-utilities, OpenAIRE Graph, CC-BY/CC0 APS metadata, and one-time reverse arXiv lookups (`OPENAIRE=0`, `ORCID_INITIALS=0`, `REVERSE_ARXIV=0` opt-outs).
- **Paper-level QIST scope gate:** Adds `paper_scope`, optional `data/scope_overrides.json`, `audit_scope_counts.py`, and `sample_scope_audit.py` to separate dedicated QIST venues from calibrated broad-scope relevance filtering.
- **Curated institution aliases & search:** Expands `data/institution_aliases.json` (with `suggest_aliases.py`), populates `search_aliases`, enables `trigram remove_diacritics 1` on `authors_fts` / `institutions_fts`, and adds diacritic-folded short-term matching in `entryLists.ts`.
- **Build gates & server performance:** Adds conservation, referential-integrity, embedding-health, statistical-drift, and hygiene gates (`check_build.py`, `make compact`), `Uint32Array` bitset faceting (`bitsetIndex.ts`), worker-thread + `SharedArrayBuffer` paper search (`dist/searchWorker.cjs`), canonical LRU/ETag caching, and strict input caps.

### Changed
- **Scope & ingestion:** Expands `pipeline/config/scope.json` from 16 to 42 venues with dedicated QIST exemption (`requires_topic_filter: false`), uniform broad-scope two-precision OpenAlex recall (`match: "any" | "primary"`), per-venue `doi_prefix`, non-destructive `ON CONFLICT` upserts, `referenced_works`, and unified text cleaning (`pipeline/core/text.py`).
- **Reproducible deduplication & topic modeling:** Runs early multi-signal deduplication (`duplicates.py`) via `paper_coalesced` and `*_effective` views, All-but-the-Top embedding centering (`pipeline/core/embedding.py`), CSLS kNN topic discovery, and a calibrated two-stage topic + scope classifier (`classifier.py`).
- **Entity resolution, credit & search build:** Uses Wilson/binomial institution resolution (`ror_gravity.py`), ROR successor/shell collapsing, CLDR-derived locations (`location_dimension`), Fellegi-Sunter LLR + constrained correlation clustering (`measure_merges.py`), `schemaVersion = 3` (replacing per-table fallbacks), aligned `named_*` institutional averages, paper-conserving network weights, centered FWHT int8 paper search, and `WITHOUT ROWID` / `VACUUM`+`ANALYZE` compaction.
- **Privacy & licensing:** Excludes former/other surnames lacking the displayed family name from `search_aliases`, covers profile removals in correction templates, and updates provider/dataset/font notices (`LICENSE-DATA.md`, `public/LICENSE-DATASETS.txt`, `public/LICENSE-FONTS.txt`, `CITATION.cff`, `LicenseModal.tsx`).

### Fixed
- Fixed non-destructive OpenAlex re-imports, secondary affiliation recovery and quarantined `>15`-institution rows, ORCID non-Latin/initials/conflict handling, multi-token given-name inversion, reproducible merge resets (`openalex_ror`, `openalex_location_code`), per-source `paper_publisher_types` precedence/retries, serialized pipeline steps (`.NOTPARALLEL`), and `papers.ts` `frac_count`/`location_scope` parity.

### Upgrading from 0.1.0
- **Rebuild the database (`make all`):** Required for `schemaVersion = 3` (refuses older builds), `trigram remove_diacritics 1`, compacted layout, and the 42-venue scope.
- **SQLite 3.45.0+ required** for Python `sqlite3` (enforced by `scripts/setup.sh`, preflight, CI, and `python:3.12-slim-trixie` in `Dockerfile`).
- **Deploy `dist/searchWorker.cjs` with `dist/server.cjs`:** Production builds emit both bundles in `dist/`.
- **Targets & config:** Added `NCBI_API_KEY`, `make all` opt-outs, `preflight`, `offline-data`, `compact`, `cache-prune`, and `measure-merges` (removed `make enrich-orcid-initials` and `--reuse-dedupe`); staging databases auto-migrate to v1 (`import.py --refresh` refreshes OpenAlex institution columns).

## [0.1.0] - 2026-11-27

Initial public release.

### Added
- **Data pipeline:** OpenAlex, ROR, and arXiv ingestion with optional Springer Nature / APS article-type filtering, `bge-small-en-v1.5` CPU embeddings, multi-label topic/subtopic and hardware-platform assignment, author/institution entity merging, credit attribution, geocoding, and atomic SQLite build validation/finalization.
- **Explorer UI & API:** Express + `better-sqlite3` backend and React 19 / Tailwind CSS v4 frontend with institution and researcher lists, four attribution models, interactive force-directed and world-map collaboration networks with PNG export, custom statistical charts with CSV/PNG export and paper evidence tables, hybrid FTS5 + semantic paper search, and short shareable URLs.
- **Packaging & CI:** Reproducible Python (`pipeline/requirements.lock`) and Node (`package-lock.json`) setups, multi-stage `Dockerfile` + `compose.yml`, GitHub Actions CI, issue/PR templates, and dual MIT (code) / CC BY 4.0 (data & site content) licensing.
