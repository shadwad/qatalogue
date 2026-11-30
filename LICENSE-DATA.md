# Data and content license

The **code** in this repository is under the MIT License (see `LICENSE`).

The **data Qatalogue builds and the site's own content** (Qatalogue's own work) are under the
[Creative Commons Attribution 4.0 International license (CC BY 4.0)](https://creativecommons.org/licenses/by/4.0/)
([legal code](https://creativecommons.org/licenses/by/4.0/legalcode)). That covers:

- built pipeline artifacts when generated or distributed (`data/serve.db`, `public/default-*.json.gz`, generated `public/config/*.json`, and generated reports/models in `data/topics/`);
- the institution and researcher lists, scores, networks and charts the site shows, including exported images and tables;
- repository-tracked reference data (`data/taxonomy.json`, `data/institution_aliases.json`, `data/topics/answer_key.json`) and the methodology text.

Records taken from the sources below, such as paper titles, identifiers and names, stay under the sources' own terms.

You may share and adapt them for any purpose, commercial included, as long as you give credit, link to the license and say
whether you made changes. A suggested credit:

> Qatalogue, an open bibliometric explorer for quantum information science and technology, by Shadnan Azwad Khan.
> Data from OpenAlex, ROR, arXiv, Crossref, ORCID, INSPIRE-HEP, DataCite, and CC-BY APS articles. Licensed under CC BY 4.0.

## Logo and favicon

The Qatalogue logo and favicon (`public/qatalogue.svg`, `public/favicon.ico`) are copyright © 2026 Shadnan Azwad Khan,
all rights reserved, and are not covered by the MIT or CC BY 4.0 licenses.

## Sources

| Source | Scope | Terms |
|---|---|---|
| [OpenAlex](https://openalex.org) | works, authors, institutions, topics, and references | [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) |
| [ROR](https://ror.org) | institution identifiers, aliases, locations, and successor relationships (bulk dump & API) | [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) |
| [arXiv](https://arxiv.org) | verified preprint identifiers, abstracts, and subject categories (API & optional OAI-PMH index) | [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) metadata ([API terms](https://info.arxiv.org/help/api/tou.html)) |
| [Crossref](https://www.crossref.org) | factual bibliographic metadata (affiliations, author names, ORCIDs, grants, update notices) and build-time-only abstracts | [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) factual metadata (abstracts under publisher terms, build-time only) |
| [Retraction Watch](https://www.crossref.org/blog/news-crossref-and-retraction-watch/) | retraction records, from the bulk CSV and the Crossref API | released openly through Crossref; Crossref asks that Retraction Watch be cited |
| [ORCID](https://orcid.org) | public researcher names, identifiers, and works metadata for disambiguation and profile resolution | [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) in ORCID's [Public Data File](https://info.orcid.org/public-data-file-use-policy); fetched through the Public API under its [non-commercial terms](https://info.orcid.org/public-client-terms-of-service/) |
| [INSPIRE-HEP](https://inspirehep.net) | arXiv links, affiliations, author identifiers, and build-time-only abstracts for physics venues | [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) |
| [DataCite](https://datacite.org) | canonical publisher DOIs and preprint links for repository DOIs | [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) |
| [APS Harvest](https://harvest.aps.org/docs/harvest-api) | author names, ORCIDs, and affiliations for open-access articles (e.g. *PRX*, *PRX Quantum*, *Physical Review Research*) whose own record declares a CC BY or CC0 license, checked record by record | the article's own open license ([CC BY](https://creativecommons.org/licenses/by/4.0/) or CC0 as declared; credit APS and the authors) |

Article-type and persistent-identifier metadata from [Springer Nature](https://dev.springernature.com/),
[APS](https://harvest.aps.org/docs/harvest-api) (non-OA article types),
[Europe PMC](https://europepmc.org/RestfulWebService),
[PubMed E-utilities](https://www.ncbi.nlm.nih.gov/books/NBK25501/) (NLM bibliographic metadata; US Public Domain; see NCBI's [disclaimer and copyright notice](https://www.ncbi.nlm.nih.gov/home/about/policies/)), and optional
[OpenAIRE Graph](https://graph.openaire.eu/) ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) / CC0) is used
strictly during build-time filtering and identifier resolution (under the providers' terms) and is never redistributed in
the served database.
Running the pipeline means accepting each provider's own API terms. They apply to whoever runs it and are separate
from the licenses above. Some limit use, for example to non-commercial use (the ORCID Public API); check the current
terms of Springer Nature, APS Harvest, and every other provider you enable.
The standalone maintenance script `pipeline/scripts/suggest_aliases.py --wikidata` (not part of `make all`) can
optionally query [Wikidata](https://www.wikidata.org) SPARQL ([CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/)).

Abstracts are not redistributed; the served database holds only a contentless full-text index and embedding vectors.
Upstream records remain under their respective terms, and attribution does not imply endorsement.

Paper search uses [`Xenova/bge-small-en-v1.5`](https://huggingface.co/Xenova/bge-small-en-v1.5) (MIT License), downloaded on demand during `make embed` and live semantic search rather than distributed in the repository.
Bundled fonts (Inter, Outfit, Roboto Mono, Special Gothic Expanded One) are under the SIL Open Font License 1.1 (see [`public/LICENSE-FONTS.txt`](public/LICENSE-FONTS.txt) for copyright notices and full license text).
Bundled reference datasets use Unicode CLDR location metadata (`cldr-core` / `cldr-localenames-full`, Unicode-3.0) and Natural Earth map geometry (`world-atlas`, ISC / Public Domain); their notices are in [`public/LICENSE-DATASETS.txt`](public/LICENSE-DATASETS.txt).
