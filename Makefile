.PHONY: help lint test archive all preflight offline-data ror-dump retraction-watch arxiv-dump import enrich embed classify dedupe topics merge database canonical locations performance search geo default compact check finalize build start dev clean setup topics-discover measure-merges cache-prune

# The steps depend on each other's output in the order listed; never run them side by side (make -j).
.NOTPARALLEL:

PYTHON ?= ./.venv/bin/python3
RUN_PY = PYTHONPATH=. $(PYTHON)
SCRIPTS = pipeline/scripts

# Parts of `make all` you can leave out with NAME=0, e.g. `make all ARXIV_DUMP=0 REVERSE_ARXIV=0`.
# The offline reference data in data/reference.db (each refreshed only when out of date):
#   ROR_DUMP          ROR v2 dump: institution name matching, locations and coordinates (else the ROR API, slower)
#   RETRACTION_WATCH  Crossref Retraction Watch: retracted papers left out of the served set
#   ARXIV_DUMP        arXiv OAI index (quant-ph, cond-mat, physics): arXiv checks without the API's rate limit
# Enrichment sources (enrich_papers.py):
#   OPENAIRE          OpenAIRE Graph: publisher DOIs and arXiv ids for repository copies
#   ORCID_INITIALS    ORCID names for authors OpenAlex lists with initials only
#   REVERSE_ARXIV     arXiv records found by DOI and title for papers with no arXiv link (each paper checked once)
ROR_DUMP ?= 1
RETRACTION_WATCH ?= 1
ARXIV_DUMP ?= 1
OPENAIRE ?= 1
ORCID_INITIALS ?= 1
REVERSE_ARXIV ?= 1
off = $(filter 0,$(strip $(1)))
OFFLINE_DATA = $(if $(call off,$(ROR_DUMP)),,ror-dump) $(if $(call off,$(RETRACTION_WATCH)),,retraction-watch) \
               $(if $(call off,$(ARXIV_DUMP)),,arxiv-dump)
ENRICH_ARGS = $(if $(call off,$(OPENAIRE)),--no-openaire) $(if $(call off,$(ORCID_INITIALS)),--no-expand-initials) \
              $(if $(call off,$(REVERSE_ARXIV)),--no-reverse-arxiv)

.DEFAULT_GOAL := help
help:
	@echo "make setup                 create .venv, install dependencies, create .env"
	@echo "make all                   check inputs, refresh reference data, fetch, build, check, and publish data/serve.db"
	@echo "                           (leave parts out with ROR_DUMP=0 RETRACTION_WATCH=0 ARXIV_DUMP=0 OPENAIRE=0"
	@echo "                           ORCID_INITIALS=0 REVERSE_ARXIV=0)"
	@echo "make test                  run both test suites"
	@echo "make lint                  run typecheck and pyflakes"
	@echo "make dev                   start development server"
	@echo "make build                 build production bundle (dist/)"
	@echo "make start                 start production server"
	@echo "make clean                 remove dist/"
	@echo "make archive               archive built data (ARGS=--dry-run, ARGS=--keep-cache)"
	@echo "make offline-data          refresh the ROR dump, Retraction Watch and the arXiv OAI index in data/reference.db"
	@echo "                           (ror-dump, retraction-watch, arxiv-dump one at a time; ARGS=--force or --full)"
	@echo "make cache-prune           prune superseded ROR cache rows, expired misses, and VACUUM api_cache.db"
	@echo "make measure-merges        benchmark author disambiguation against masked ORCIDs"
	@echo "make topics-discover       re-cluster papers into data/topics/discovery.json (taxonomy curation)"
	@echo "Pipeline steps: preflight offline-data import enrich embed classify dedupe topics merge database check finalize"
	@echo "Database steps: canonical locations performance search geo default compact"

archive:
	$(RUN_PY) $(SCRIPTS)/archive_data.py $(ARGS)

lint:
	npm run typecheck
	$(RUN_PY) -m pyflakes pipeline tests/pipeline

test:
	npm test
	$(RUN_PY) -m unittest discover -s tests/pipeline

all: preflight offline-data import enrich embed classify dedupe topics merge database check finalize

database: canonical locations performance search geo default compact

preflight:
	@echo "Checking inputs and environment..."
	$(RUN_PY) $(SCRIPTS)/preflight.py

offline-data: $(OFFLINE_DATA)

# Download and index the CC0 ROR v2 dump into data/reference.db, unless that version is indexed (ARGS=--force).
ror-dump:
	$(RUN_PY) -m pipeline.clients.ror_client --download $(ARGS)

# Download and index the Crossref Retraction Watch CSV into data/reference.db once the indexed copy is a week old.
retraction-watch:
	$(RUN_PY) -m pipeline.clients.retraction_watch_client --download $(ARGS)

# Harvest the CC0 arXiv OAI-PMH index into data/reference.db: what changed since the last harvest (ARGS=--full for all).
arxiv-dump:
	$(RUN_PY) -m pipeline.clients.arxiv_oai_client --download $(ARGS)

import:
	@echo "Fetching OpenAlex data..."
	$(RUN_PY) $(SCRIPTS)/import.py $(ARGS)

enrich:
	@echo "Enriching papers..."
	$(RUN_PY) $(SCRIPTS)/enrich_papers.py $(ENRICH_ARGS)

embed:
	@echo "Embedding papers..."
	PYTHON=$(PYTHON) node $(SCRIPTS)/embed_papers.mjs

# Each copy of a paper on its own metadata; `make dedupe` uses it to choose the copy to keep.
classify:
	@echo "Classifying article types..."
	$(RUN_PY) $(SCRIPTS)/classify_articles.py --raw

# Sets copies aside, then classifies and embeds the kept papers again with what their copies add.
dedupe:
	@echo "Deduplicating staged papers..."
	$(RUN_PY) $(SCRIPTS)/deduplicate_papers.py
	$(RUN_PY) $(SCRIPTS)/classify_articles.py
	PYTHON=$(PYTHON) node $(SCRIPTS)/embed_papers.mjs

topics:
	@echo "Assigning topics and platforms..."
	$(RUN_PY) $(SCRIPTS)/assign_topics.py

merge:
	@echo "Merging authors and institutions..."
	$(RUN_PY) $(SCRIPTS)/merge_entities.py

canonical:
	@echo "Building canonical facts..."
	$(RUN_PY) $(SCRIPTS)/build_canonical_facts.py

locations:
	@echo "Building location mapping..."
	npm run locations -- --staged

performance:
	@echo "Computing performance summaries..."
	$(RUN_PY) $(SCRIPTS)/build_performance_summary.py

search:
	@echo "Building search tables..."
	$(RUN_PY) $(SCRIPTS)/build_search_index.py

geo:
	@echo "Attaching institution coordinates..."
	$(RUN_PY) $(SCRIPTS)/build_geo.py

default:
	@echo "Generating default summaries..."
	$(RUN_PY) $(SCRIPTS)/build_default_summary.py $(ARGS)

compact:
	@echo "Compacting the build database..."
	$(RUN_PY) $(SCRIPTS)/compact_build.py

check:
	@echo "Checking staged build..."
	$(RUN_PY) $(SCRIPTS)/check_build.py $(CHECK_ARGS)

finalize:
	@echo "Finalizing build..."
	$(RUN_PY) $(SCRIPTS)/finalize_build.py

# Re-cluster papers (~8 min) into data/topics/discovery.json, for curating data/taxonomy.json (not part of `all`).
topics-discover:
	@echo "Clustering papers..."
	$(RUN_PY) $(SCRIPTS)/discover_topics.py

# Score author merging against masked ORCIDs (not part of `all`).
measure-merges:
	$(RUN_PY) $(SCRIPTS)/measure_merges.py $(ARGS)

# Prune superseded ROR API cache entries and expired negative misses, then VACUUM api_cache.db (not part of `all`).
cache-prune:
	$(RUN_PY) -m pipeline.clients.cache_store --prune $(ARGS)

build:
	npm run build

start:
	npm start

clean:
	npm run clean

setup:
	@echo "Running setup..."
	./scripts/setup.sh

dev:
	@echo "Starting development server..."
	npm run dev
