# Qatalogue

Bibliometric explorer for Quantum Information Science and Technology (QIST) ([qatalogue.org](https://qatalogue.org)). Reads OpenAlex, ROR, arXiv, Crossref (including Retraction Watch), ORCID, INSPIRE-HEP, DataCite, and CC-BY APS open-access metadata according to `pipeline/config/scope.json` (with build-time article-type and identifier resolution from Springer Nature, APS, Europe PMC, PubMed, and optional OpenAIRE Graph) and writes the served SQLite database (`data/serve.db`).

![Qatalogue institution collaboration network transitioning between force-directed graph and world map views](docs/network-demo.gif)

## Features

- **Lists:** Institutions and researchers sorted by name, affiliation/location, or score, with expandable faculty and paper rows linking to ORCID, OpenAlex, and DOIs.
- **Attribution models:** *Total*, *Fractional*, *Adjusted Fractional*, and *None*, with individual, institutional, and average thresholds.
- **Network:** Force-directed and world-map co-authorship/institutional graphs with PNG export.
- **Charts:** Cross-tabulations, time trends, histograms, scatter plots, and heat grids with evidence tables and PNG/CSV export.
- **Paper search:** Title, abstract, keyword, and curated-topic search using `Xenova/bge-small-en-v1.5` embeddings and SQLite FTS5.
- **Filters & URLs:** Topics, subtopics, hardware platforms, venues, years, regions, and locations, encoded as short query links.

## Tech Stack

- **Frontend:** React 19, TypeScript, Tailwind CSS v4, Vite, D3, Graphology
- **Server:** Express, `better-sqlite3`, `@huggingface/transformers`
- **Pipeline:** Python 3.12 (`.python-version`), Node 22 (`.nvmrc`), Polars, NetworkX, SQLite

## Getting Started

The repository contains no built data or API keys. Set `POLITE_POOL_EMAIL` in `.env` to a real contact address, which the pipeline sends in the User-Agent to the APIs it queries (and optional free keys for OpenAlex, Springer Nature Meta API v2, and NCBI/PubMed):

```bash
make setup            # creates .venv from pipeline/requirements.lock, installs npm packages, copies .env.example
# edit .env: set POLITE_POOL_EMAIL (plus optional OPENALEX_API_KEY, SPRINGER_NATURE_API_KEY, NCBI_API_KEY)
make all              # check inputs, refresh reference data, fetch, enrich, embed, classify, merge, check, and publish data/serve.db
npm run dev           # development server on http://localhost:3000
```

`make all` runs, in order: `preflight` (inputs and environment), `offline-data` (the ROR dump, Retraction Watch and the arXiv OAI index in `data/reference.db`, each refreshed only when out of date), `import`, `enrich`, `embed`, `classify`, `dedupe`, `topics`, `merge`, `database` (`canonical locations performance search geo default compact`), `check` and `finalize`. Leave parts out with `NAME=0`:

| Variable | Leaves out |
|---|---|
| `ROR_DUMP=0` | the ROR dump: institution names are matched through the ROR API instead, which is slower and finds fewer place names |
| `RETRACTION_WATCH=0` | Retraction Watch: retracted papers it lists stay in the served set |
| `ARXIV_DUMP=0` | the arXiv OAI index (the first harvest takes about 45 minutes): arXiv links are checked through the API at its rate limit |
| `OPENAIRE=0` | OpenAIRE Graph lookups for repository copies |
| `ORCID_INITIALS=0` | ORCID names for authors OpenAlex lists with initials only |
| `REVERSE_ARXIV=0` | the arXiv lookup by DOI and title for papers with no arXiv link (each paper is checked once; on the default scope the first build asks the arXiv API about 1,500 times, about 75 minutes) |

### Scope

| File | Coverage | Notes |
|---|---|---|
| [`pipeline/config/scope.json`](pipeline/config/scope.json) *(default)* | 42 venues, `2017–2026` | ~60,000 papers; OpenAlex key recommended (the first build takes several hours across reference data, API enrichment and CPU embedding, longer with Springer Nature; resumable, and later builds only fetch what changed) |
| [`pipeline/config/scope.example.json`](pipeline/config/scope.example.json) | 2 venues (`PRX Quantum`, `Quantum`), `2024–2025` | ~1,200 papers; builds in minutes with `ARXIV_DUMP=0` |
| `pipeline/config/scope.local.json` | Copy of either file | Custom years, venues (`S…`), and corpus topics (`T…`) |

Run another scope with `SCOPE_PATH`:

```bash
SCOPE_PATH=pipeline/config/scope.example.json make all ARXIV_DUMP=0
```

`make all` fetches only missing `(venue, year)` shards and rebuilds decisions into `data/`. Run `make archive` first when replacing an existing build (it leaves `data/reference.db` in place). Counts vary across runs because OpenAlex records change upstream.

Only the import, deduplication and the served build read the scope: enrichment, embedding, classification, topics and the merge use every paper in `staging.db`. To try a narrower scope against a full staging database without its other papers shaping topics and merges, give the trial its own databases and published files, e.g. `STAGING_DB_PATH=data/staging.trial.db SERVE_DB_PATH=data/serve.trial.db PUBLIC_DIR=data/public.trial SCOPE_PATH=... make all` (the API cache and reference data are shared).

## Commands

Run `make` alone to list targets.

| Command | Purpose |
|---|---|
| `make setup` | Create `.venv`, install dependencies, create `.env` |
| `make all` | Run full data pipeline, check staged DB, and swap live (see above for the steps and opt-outs) |
| `make preflight` | Check the scope, hand-made inputs, `POLITE_POOL_EMAIL`, SQLite and Node before a build |
| `make offline-data` | Refresh the CC0 ROR v2 dump, Retraction Watch and the CC0 arXiv OAI-PMH index in `data/reference.db` (`make ror-dump`, `make retraction-watch`, `make arxiv-dump` one at a time; `ARGS=--force` downloads the ROR dump or Retraction Watch again, `ARGS=--full` harvests arXiv in full) |
| `make cache-prune` | Remove superseded ROR API rows & expired misses and `VACUUM` `data/api_cache.db` |
| `make check` | Validate staged build (`CHECK_ARGS=--allow-shrink` when narrowing scope) |
| `make measure-merges` | Benchmark author disambiguation (leak-free B³ and CEAF) against masked ORCIDs |
| `make dev` | Start development server with Vite HMR |
| `make build` / `make start` | Build `dist/` (`dist/client/`, `dist/server.cjs`, `dist/searchWorker.cjs`) and run production server |
| `make clean` | Remove `dist/` |
| `make test` | Run TypeScript (`npm test`) and Python (`tests/pipeline`) suites |
| `make lint` | Run `tsc --noEmit` and `pyflakes pipeline tests/pipeline` |
| `make archive` | Move built DBs, `public/default-*.json.gz`, and `logs/` to `../<project>-archive/<timestamp>/` (`ARGS="--dry-run \| --keep-cache \| --yes"`) |

## Containers

Use rootless Podman (or `--user "$(id -u):$(id -g)"` with Docker on Linux); drop `:z` on non-SELinux hosts.

```bash
cp .env.example .env
podman build --target pipeline -t qatalogue-pipeline .

# Small scope: add -e SCOPE_PATH=pipeline/config/scope.example.json
podman run --rm -it -v "$PWD":/app:z -v qatalogue-node-modules:/app/node_modules -v qatalogue-venv:/app/.venv qatalogue-pipeline make all

# Development server at http://localhost:3000
podman run --rm -it -p 3000:3000 -p 24678:24678 -v "$PWD":/app:z -v qatalogue-node-modules:/app/node_modules -v qatalogue-venv:/app/.venv qatalogue-pipeline make dev
```

After changes to `package-lock.json` or `pipeline/requirements.lock`, remove the dependency volumes (`podman volume rm qatalogue-node-modules qatalogue-venv`).

### Production & Compose

The default [`Dockerfile`](Dockerfile) target runs Node 22 as non-root with `data/` and `public/` mounted read-only:

```bash
podman build -t qatalogue .   # pass --build-arg SITE_URL=https://... if needed
podman run -d --name qatalogue -p 3000:3000 \
  -v "$PWD/data":/app/data:ro,z \
  -v "$PWD/public":/app/public:ro,z \
  qatalogue
```

With [`compose.yml`](compose.yml):

```bash
podman compose run --rm pipeline make all
podman compose up -d web
```

## Methodology

- **Scope & ingestion:** [`pipeline/config/scope.json`](pipeline/config/scope.json) (dedicated QIST venues unfiltered; broad-scope venues share a uniform two-precision OpenAlex recall query via `match: "any"` / `"primary"`), [`pipeline/scripts/import.py`](pipeline/scripts/import.py), [`pipeline/scripts/audit_scope_counts.py`](pipeline/scripts/audit_scope_counts.py), [`pipeline/scripts/enrich_papers.py`](pipeline/scripts/enrich_papers.py), [`pipeline/enrichment/`](pipeline/enrichment/)
- **Deduplication:** [`pipeline/stages/duplicates.py`](pipeline/stages/duplicates.py) (copies set aside in `duplicate_papers`, what they add to the kept paper in `paper_coalesced`, read through the `*_effective` views)
- **Article-type filtering:** [`pipeline/enrichment/article_types.py`](pipeline/enrichment/article_types.py), [`pipeline/scripts/classify_articles.py`](pipeline/scripts/classify_articles.py)
- **QIST scope gate, topics & platforms:** [`data/taxonomy.json`](data/taxonomy.json), [`pipeline/scripts/assign_topics.py`](pipeline/scripts/assign_topics.py) (writes `paper_scope`, `paper_subtopics`, `paper_platforms`, and `data/topics/scope_report.md`; optional manual overrides in `data/scope_overrides.json`), [`pipeline/scripts/sample_scope_audit.py`](pipeline/scripts/sample_scope_audit.py), [`pipeline/topics/classifier.py`](pipeline/topics/classifier.py)
- **Author & institution merging:** [`pipeline/scripts/merge_entities.py`](pipeline/scripts/merge_entities.py), `pipeline/stages/`, [`data/institution_aliases.json`](data/institution_aliases.json), [`pipeline/scripts/suggest_aliases.py`](pipeline/scripts/suggest_aliases.py)
- **Credit attribution & summaries:** [`pipeline/core/credit.py`](pipeline/core/credit.py), [`pipeline/scripts/build_canonical_facts.py`](pipeline/scripts/build_canonical_facts.py), [`pipeline/scripts/build_performance_summary.py`](pipeline/scripts/build_performance_summary.py)
- **Locations, coordinates & search index:** [`shared/locationNames.ts`](shared/locationNames.ts), [`pipeline/scripts/build_geo.py`](pipeline/scripts/build_geo.py), [`pipeline/scripts/embed_papers.mjs`](pipeline/scripts/embed_papers.mjs), [`pipeline/scripts/build_search_index.py`](pipeline/scripts/build_search_index.py)

## Contributing

Run `make test`, `make lint`, and `npm run link-codes -- --check`.

## License

- **Code:** [MIT License](LICENSE)
- **Data & generated site content:** [CC BY 4.0](LICENSE-DATA.md) (lists, scores, networks, charts, taxonomy, methodology text). Source records keep their own terms: OpenAlex, ROR, arXiv, Crossref factual metadata, INSPIRE-HEP, and DataCite are CC0; ORCID public data is CC0 in its Public Data File (the pipeline fetches it under the Public API's non-commercial terms); open-access APS metadata carries each article's own open license
- **Provider API terms:** running the pipeline means accepting each provider's own terms, and some are non-commercial (see [LICENSE-DATA.md](LICENSE-DATA.md))
- **Bundled fonts:** [SIL Open Font License 1.1](public/LICENSE-FONTS.txt) (Inter, Outfit, Roboto Mono, Special Gothic Expanded One)
- **Bundled datasets:** Unicode CLDR and Natural Earth (via `world-atlas`); notices in [`public/LICENSE-DATASETS.txt`](public/LICENSE-DATASETS.txt)
- **Copyleft dependencies:** optional topic discovery (`make topics-discover`) uses the GPL-licensed `igraph` and `leidenalg`, which `pipeline/requirements.lock` installs, so the Docker `pipeline` target contains GPL software; check its terms before publishing that image. The `runtime` image includes LGPL-licensed `libvips` (through `sharp`, a dependency of `@huggingface/transformers`)
- **Logo & favicon:** `public/qatalogue.svg` and `public/favicon.ico` are all rights reserved.

## Author & Contact

Built by [Shadnan Azwad Khan](https://orcid.org/0000-0003-2769-6856). For general inquiries, private data corrections, or profile suppression requests (for example after a name change), email [contact@qatalogue.org](mailto:contact@qatalogue.org).
