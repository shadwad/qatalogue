import React from 'react';
import { ExternalLink, InfoModal, INFO_SECTION_TITLE, INFO_TEXT } from './InfoModal';
import { PROJECT, suggestedCredit } from '../../config/projectCredit';

/** One data source: what it gave Qatalogue, and on what terms. */
const Source: React.FC<{ name: string; href: string; terms: React.ReactNode; children: React.ReactNode }> = ({ name, href, terms, children }) => (
  <li className={INFO_TEXT}>
    <ExternalLink href={href}>{name}</ExternalLink>: {children} ({terms})
  </li>
);

const CC0 = <ExternalLink href="https://creativecommons.org/publicdomain/zero/1.0/">CC0</ExternalLink>;
const CCBY = <ExternalLink href="https://creativecommons.org/licenses/by/4.0/">CC BY</ExternalLink>;

/**
 * What may be done with Qatalogue's code and data (LICENSE, LICENSE-DATA.md), in plain words, and where the data came
 * from. Keep the sources in step with the pipeline: a new source may bring terms of its own.
 */
export const LicenseModal: React.FC<{ onClose: () => void }> = ({ onClose }) => (
  <InfoModal title="License" onClose={onClose}>
    <section>
      <h3 className={INFO_SECTION_TITLE}>Code · MIT License</h3>
      <p className={`${INFO_TEXT} mb-2`}>
        Qatalogue's code is released under the{' '}
        <ExternalLink href="https://opensource.org/license/mit">MIT License</ExternalLink>: it may be used, copied,
        changed, and shared for any purpose, commercial included, provided the copyright and license notice remain
        intact.
      </p>
      <p className={INFO_TEXT}>
        Bundled fonts are licensed under the{' '}
        <ExternalLink href="/LICENSE-FONTS.txt">SIL Open Font License 1.1</ExternalLink>. Semantic search uses{' '}
        <ExternalLink href="https://huggingface.co/Xenova/bge-small-en-v1.5">Xenova/bge-small-en-v1.5</ExternalLink>{' '}
        (MIT License), and geographic names and land outlines use Unicode CLDR (Unicode-3.0) and Natural Earth via{' '}
        <code className="font-mono text-xs">world-atlas</code> (ISC / Public Domain; see the{' '}
        <ExternalLink href="/LICENSE-DATASETS.txt">dataset notices</ExternalLink>).
      </p>
    </section>

    <section>
      <h3 className={INFO_SECTION_TITLE}>Data and content · CC BY 4.0</h3>
      <p className={`${INFO_TEXT} mb-3`}>
        Qatalogue's own work (lists, scores, networks, charts, exported images and tables, topic taxonomy, institution
        aliases, and methodology text) is licensed under{' '}
        <ExternalLink href="https://creativecommons.org/licenses/by/4.0/">CC BY 4.0</ExternalLink>: it may be shared
        and adapted for any purpose, commercial included, as long as you credit Qatalogue, link to the license, and
        indicate whether changes were made.
      </p>
      <p className={`${INFO_TEXT} mb-2`}>Suggested credit:</p>
      <p className="m-0 border-l-2 border-outline bg-surface-variant px-4 py-3 text-sm italic leading-relaxed text-on-surface-variant">
        {suggestedCredit()}
      </p>
    </section>

    <section>
      <h3 className={INFO_SECTION_TITLE}>Logo · All rights reserved</h3>
      <p className={INFO_TEXT}>
        The Qatalogue logo and favicon are copyright © 2026 {PROJECT.creator}, all rights reserved, and are not covered
        by the MIT or CC BY 4.0 licenses.
      </p>
    </section>

    <section>
      <h3 className={INFO_SECTION_TITLE}>Sources</h3>
      <ul className="m-0 flex list-disc flex-col gap-2 pl-5 marker:text-outline">
        <Source name="OpenAlex" href="https://openalex.org" terms={CC0}>
          works, authors, institutions, topics, and references
        </Source>
        <Source name="ROR" href="https://ror.org" terms={CC0}>
          institution identifiers, aliases, locations, and successor relationships
        </Source>
        <Source name="arXiv" href="https://arxiv.org" terms={<>{CC0} metadata</>}>
          verified preprint links, abstracts, and subject categories
        </Source>
        <Source
          name="Crossref"
          href="https://www.crossref.org"
          terms={<>{CC0} factual metadata; abstracts build-time only</>}
        >
          missing affiliations, author names, ORCIDs, grants, update notices, and build-time-only abstracts
        </Source>
        <Source
          name="Retraction Watch"
          href="https://www.crossref.org/blog/news-crossref-and-retraction-watch/"
          terms="released openly through Crossref, which asks that Retraction Watch be cited"
        >
          retraction records
        </Source>
        <Source
          name="ORCID"
          href="https://orcid.org"
          terms={
            <>
              {CC0} in the{' '}
              <ExternalLink href="https://info.orcid.org/public-data-file-use-policy">Public Data File</ExternalLink>;
              fetched through the Public API under its{' '}
              <ExternalLink href="https://info.orcid.org/public-client-terms-of-service/">non-commercial terms</ExternalLink>
            </>
          }
        >
          public researcher names, identifiers, and works metadata
        </Source>
        <Source name="INSPIRE-HEP" href="https://inspirehep.net" terms={CC0}>
          arXiv links, affiliations, author identifiers, and build-time-only abstracts for physics venues
        </Source>
        <Source name="DataCite" href="https://datacite.org" terms={CC0}>
          canonical publisher DOIs and preprint links for repository DOIs
        </Source>
        <Source
          name="APS"
          href="https://harvest.aps.org/docs/harvest-api"
          terms={<>each article's own open license, {CCBY} or {CC0} as declared</>}
        >
          author names, ORCIDs, and affiliations for open-access articles whose record declares such a license
        </Source>
      </ul>

      <h4 className="m-0 mb-1.5 mt-4 font-sans text-xs font-medium text-on-surface-variant">
        Build-time filtering and resolution only
      </h4>
      <p className={INFO_TEXT}>
        Article-type and identifier metadata from{' '}
        <ExternalLink href="https://dev.springernature.com/">Springer Nature</ExternalLink>,{' '}
        <ExternalLink href="https://harvest.aps.org/docs/harvest-api">APS</ExternalLink> (non-OA article types),{' '}
        <ExternalLink href="https://europepmc.org/RestfulWebService">Europe PMC</ExternalLink>,{' '}
        <ExternalLink href="https://www.ncbi.nlm.nih.gov/books/NBK25501/">PubMed</ExternalLink> (NLM bibliographic
        metadata; US Public Domain; see NCBI's{' '}
        <ExternalLink href="https://www.ncbi.nlm.nih.gov/home/about/policies/">disclaimer and copyright notice</ExternalLink>),
        and optional{' '}
        <ExternalLink href="https://graph.openaire.eu/">OpenAIRE Graph</ExternalLink> is used strictly during
        build-time filtering and identifier resolution and is never redistributed in the served database. Running the
        pipeline means accepting each provider's own API terms; some limit use, for example to non-commercial use (the
        ORCID Public API).
      </p>
      <p className="m-0 mt-4 border-l-2 border-outline bg-surface-variant px-4 py-3 text-sm leading-relaxed text-on-surface-variant">
        Abstracts are not redistributed; the served database holds only a contentless full-text index and embedding
        vectors. Upstream records remain under their respective terms, and attribution does not imply endorsement.
      </p>
    </section>
  </InfoModal>
);

export default LicenseModal;
