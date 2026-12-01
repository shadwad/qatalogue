import React from 'react';
import { useQuery } from '@tanstack/react-query';
import { useExplorerContext } from '../../context/ExplorerContext';
import { CORRECTION_HREF } from '../../config/correctionLink';
import { ISSUES_URL, SOURCE_URL } from '../../config/siteConfig';
import { LOADING } from '../../lib/messages';
import { CONTROL_FOCUS } from '../ui/Controls';
import { LoadFailure } from '../ui/LoadFailure';
import { Shimmer } from '../ui/Shimmer';
import type { CorpusTopic, VenueConfig } from '../../types';
import { ExternalLink, INFO_LINK, INFO_SECTION_TITLE, INFO_TEXT, InfoModal } from './InfoModal';

interface MethodologyModalProps {
  onClose: () => void;
}

/** The corpus as the last build served it (public/config/corpus.json, written from pipeline/config/scope.json). */
interface CorpusItem { name: string; openalex_id: string }
export interface Corpus { venues: VenueConfig[]; corpus_topics: CorpusTopic[] }

const COUNT_WORDS = ['no', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine'];
/** Words below ten, numerals from ten: "eight topics", "42 venues". */
const countOf = (n: number) => COUNT_WORDS[n] ?? n.toLocaleString();

/** Partition venues into dedicated QIST vs. broad-scope, and OpenAlex topics into any-topic vs. primary-topic match. */
export function partitionCorpusScope(corpus: Corpus): {
  dedicatedVenues: VenueConfig[];
  broadVenues: VenueConfig[];
  coreTopics: CorpusTopic[];
  adjacentTopics: CorpusTopic[];
} {
  const dedicatedVenues = corpus.venues.filter(v => v.requires_topic_filter === false);
  const broadVenues = corpus.venues.filter(v => v.requires_topic_filter !== false);
  const coreTopics = corpus.corpus_topics.filter(t => t.match !== 'primary');
  const adjacentTopics = corpus.corpus_topics.filter(t => t.match === 'primary');
  return { dedicatedVenues, broadVenues, coreTopics, adjacentTopics };
}

const CorpusList: React.FC<{ items: CorpusItem[]; label: string }> = ({ items, label }) => (
  <div>
    <h4 className="m-0 mb-2 font-sans text-xs font-medium text-on-surface-variant">
      {label}
    </h4>
    <ul className="m-0 flex list-none flex-wrap gap-1.5 rounded-xl border border-outline-variant bg-surface-variant p-3">
      {items.map(item => (
        <li key={item.openalex_id}>
          <a
            href={`https://openalex.org/${item.openalex_id}`}
            target="_blank"
            rel="noopener noreferrer"
            className={`${CONTROL_FOCUS} inline-block rounded-md border border-outline-variant bg-surface px-2.5 py-1 text-xs leading-snug text-on-surface-variant transition-colors hover:border-primary/40 hover:text-primary`}
          >
            {item.name}
          </a>
        </li>
      ))}
    </ul>
  </div>
);

export const MethodologyModal: React.FC<MethodologyModalProps> = ({ onClose }) => {
  const { yearMin, yearMax, yearsReady } = useExplorerContext();
  const { data: corpus, isError: corpusFailed, isFetching, refetch } = useQuery<Corpus>({
    queryKey: ['corpus'],
    queryFn: async ({ signal }) => {
      const res = await fetch('/config/corpus.json', { signal });
      if (!res.ok) throw new Error('Corpus request failed');
      return res.json();
    },
    staleTime: Infinity,
  });

  const scopeParts = corpus ? partitionCorpusScope(corpus) : null;
  const hasFeedback = Boolean(CORRECTION_HREF || ISSUES_URL);
  const sourceTitle = SOURCE_URL && hasFeedback ? 'Source & Corrections' : SOURCE_URL ? 'Source' : 'Corrections';

  return (
    <InfoModal title="Methodology" onClose={onClose}>
      <section>
        <h3 className={INFO_SECTION_TITLE}>Scope</h3>
        <p className={`${INFO_TEXT} mb-4`}>
          Primary research articles in Quantum Information Science and Technology
          {yearsReady && <> from {yearMin} through {yearMax}</>}, sourced from{' '}
          <ExternalLink href="https://openalex.org">OpenAlex</ExternalLink>.
        </p>
        {corpus && scopeParts ? (
          <div className="flex flex-col gap-4">
            {scopeParts.dedicatedVenues.length > 0 && (
              <CorpusList
                items={scopeParts.dedicatedVenues}
                label={`Dedicated QIST venues (${countOf(scopeParts.dedicatedVenues.length)} — all research articles included)`}
              />
            )}
            {scopeParts.broadVenues.length > 0 && (
              <CorpusList
                items={scopeParts.broadVenues}
                label={`Broad-scope venues (${countOf(scopeParts.broadVenues.length)} — uniform OpenAlex recall & paper-level QIST relevance gate)`}
              />
            )}
            {scopeParts.broadVenues.length > 0 && scopeParts.adjacentTopics.length > 0 ? (
              <>
                {scopeParts.coreTopics.length > 0 && (
                  <CorpusList
                    items={scopeParts.coreTopics}
                    label={`Core QIST OpenAlex topics matched on any work topic (${countOf(scopeParts.coreTopics.length)})`}
                  />
                )}
                <CorpusList
                  items={scopeParts.adjacentTopics}
                  label={`Adjacent quantum OpenAlex topics matched on primary work topic (${countOf(scopeParts.adjacentTopics.length)})`}
                />
              </>
            ) : corpus.corpus_topics.length > 0 && (
              <CorpusList
                items={corpus.corpus_topics}
                label={`Broad-scope venues filtered to ${countOf(corpus.corpus_topics.length)} OpenAlex topics`}
              />
            )}
          </div>
        ) : corpusFailed ? (
          <LoadFailure what="The list of venues and topics" size="inline" onRetry={() => void refetch()} retrying={isFetching} />
        ) : (
          <Shimmer as="div" className="w-fit font-mono text-xs uppercase tracking-wider">{LOADING.list}</Shimmer>
        )}
      </section>

      <section>
        <h3 className={INFO_SECTION_TITLE}>Processing</h3>
        <ul className="m-0 flex list-disc flex-col gap-2.5 pl-5 marker:text-outline">
          <li className={INFO_TEXT}>
            <strong className="font-semibold text-on-surface">Filtering &amp; deduplication:</strong> Excludes non-research items (reviews, news, errata, retractions) using OpenAlex,{' '}
            <ExternalLink href="https://www.crossref.org">Crossref</ExternalLink>, and publisher metadata, merges duplicates by DOI and{' '}
            <ExternalLink href="https://arxiv.org">arXiv</ExternalLink> ID, and applies a calibrated paper-level QIST relevance gate uniformly to broad-scope venues (dedicated QIST venues are included unconditionally).
          </li>
          <li className={INFO_TEXT}>
            <strong className="font-semibold text-on-surface">Classification &amp; search:</strong> Assigns topics and hardware platforms from abstracts, arXiv, Crossref, and{' '}
            <ExternalLink href="https://inspirehep.net">INSPIRE-HEP</ExternalLink>, and indexes papers for keyword and semantic search with{' '}
            <ExternalLink href="https://huggingface.co/Xenova/bge-small-en-v1.5">bge-small-en-v1.5</ExternalLink> embeddings.
          </li>
          <li className={INFO_TEXT}>
            <strong className="font-semibold text-on-surface">Entity resolution:</strong> Disambiguates authors using{' '}
            <ExternalLink href="https://orcid.org">ORCID</ExternalLink>, names, affiliations, and coauthors, and normalizes institutions against{' '}
            <ExternalLink href="https://ror.org">ROR</ExternalLink>.
          </li>
        </ul>
        <p className="m-0 mt-4 border-l-2 border-outline bg-surface-variant px-4 py-3 text-sm leading-relaxed text-on-surface-variant">
          Source metadata is incomplete and automated matching makes errors; individual records and counts may be inaccurate.
        </p>
      </section>

      {(SOURCE_URL || hasFeedback) && (
        <section>
          <h3 className={INFO_SECTION_TITLE}>{sourceTitle}</h3>
          {SOURCE_URL && (
            <p className={`${INFO_TEXT}${hasFeedback ? ' mb-2' : ''}`}>
              Source code is available on <ExternalLink href={SOURCE_URL}>GitHub</ExternalLink>.
            </p>
          )}
          {hasFeedback && (
            <p className={INFO_TEXT}>
              {CORRECTION_HREF && <>To fix or remove a record (for example after a name change), <a href={CORRECTION_HREF} className={INFO_LINK}>email a correction</a>.</>}
              {CORRECTION_HREF && ISSUES_URL && ' '}
              {ISSUES_URL && <>For a bug or suggestion, <ExternalLink href={ISSUES_URL}>open an issue</ExternalLink>.</>}
            </p>
          )}
        </section>
      )}
    </InfoModal>
  );
};

export default MethodologyModal;
