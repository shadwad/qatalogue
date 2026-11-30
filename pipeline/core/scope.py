"""
The corpus the pipeline fetches and serves: the publication years, the venues, and the OpenAlex topics that select candidate
papers in broad-scope venues. pipeline/config/scope.json is the one place to change any of them.

Venues fall into exactly two kinds:
  - Dedicated QIST venues (requires_topic_filter=false): every research article is fetched and kept unconditionally.
  - Broad-scope venues (requires_topic_filter=true): every broad-scope venue shares the exact same two-precision OpenAlex
    topic filter (match='any' -> topics.id; match='primary' -> primary_topic.id), followed by the audited paper-level QIST
    relevance gate in assign_topics.py before serve.db.

Each (venue, year) is a shard: the unit the import fetches and records. Widening the years or adding a venue adds shards, so
only those are fetched. Narrowing the scope removes nothing from staging; the build serves only papers inside it.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# SCOPE_PATH in the environment points a run at another scope file, as STAGING_DB_PATH does for the database.
SCOPE_PATH = Path(os.environ.get('SCOPE_PATH') or Path(__file__).resolve().parents[1] / 'config' / 'scope.json')

_VENUE_ID = re.compile(r'^S\d+$')
_TOPIC_ID = re.compile(r'^T\d+$')
_DOI_PREFIX = re.compile(r'^10\.\d{4,9}$')
VALID_TOPIC_MATCHES = ('any', 'primary')


@dataclass(frozen=True)
class CorpusTopic:
    openalex_id: str
    name: str
    # 'any' matches any of OpenAlex's 3 work topics (topics.id); 'primary' matches only primary_topic.id.
    match: str = 'any'


@dataclass(frozen=True)
class Venue:
    openalex_id: str
    name: str
    # True for broad-scope venues that publish beyond QIST; False for dedicated QIST journals.
    requires_topic_filter: bool
    # Expected publisher DOI registrant prefix (e.g. "10.1103" for APS), used to prefer canonical records over repository copies.
    doi_prefix: str | None = None


def parse_topic_filter(topic_filter: str) -> list[tuple[str, str]]:
    """Decode a canonical fetch_shards.topic_filter fingerprint into OpenAlex (filter_field, pipe_ids) clauses."""
    raw = (topic_filter or '').strip()
    if not raw:
        return []
    if ':' not in raw:
        return [('topics.id', raw)]
    clauses: list[tuple[str, str]] = []
    for part in raw.split(';'):
        part = part.strip()
        if not part:
            continue
        mode, _, ids = part.partition(':')
        ids = ids.strip()
        if not ids:
            continue
        if mode == 'any':
            clauses.append(('topics.id', ids))
        elif mode == 'primary':
            clauses.append(('primary_topic.id', ids))
        else:
            raise ValueError(f'unknown topic filter mode {mode!r} in {topic_filter!r}')
    return clauses


@dataclass(frozen=True)
class Scope:
    start_year: int
    end_year: int
    venues: tuple[Venue, ...]
    corpus_topics: tuple[CorpusTopic, ...]

    @property
    def years(self) -> range:
        return range(self.start_year, self.end_year + 1)

    @property
    def doi_prefixes(self) -> dict[str, str]:
        """Mapping of venue OpenAlex id -> expected publisher DOI prefix (for venues that configure one)."""
        return {v.openalex_id: v.doi_prefix for v in self.venues if v.doi_prefix}

    @property
    def core_topic_ids(self) -> tuple[str, ...]:
        """Sorted OpenAlex topic IDs configured with match='any' (core QIST topics)."""
        return tuple(sorted(t.openalex_id for t in self.corpus_topics if t.match == 'any'))

    @property
    def primary_topic_ids(self) -> tuple[str, ...]:
        """Sorted OpenAlex topic IDs configured with match='primary' (adjacent quantum-physics topics)."""
        return tuple(sorted(t.openalex_id for t in self.corpus_topics if t.match == 'primary'))

    @property
    def all_topic_ids(self) -> tuple[str, ...]:
        """Sorted OpenAlex IDs of all corpus topics."""
        return tuple(sorted(t.openalex_id for t in self.corpus_topics))

    @property
    def dedicated_venue_ids(self) -> frozenset[str]:
        """OpenAlex source IDs of dedicated QIST venues (requires_topic_filter=False)."""
        return frozenset(v.openalex_id for v in self.venues if not v.requires_topic_filter)

    def venue_doi_prefix(self, venue_id: str) -> str | None:
        return self.doi_prefixes.get(venue_id)

    def topic_filter_queries(self, venue: Venue) -> list[tuple[str, str]]:
        """OpenAlex (filter_field, pipe_ids) clauses for a venue; [] when the venue takes every paper."""
        if not venue.requires_topic_filter:
            return []
        queries: list[tuple[str, str]] = []
        if self.core_topic_ids:
            queries.append(('topics.id', '|'.join(self.core_topic_ids)))
        if self.primary_topic_ids:
            queries.append(('primary_topic.id', '|'.join(self.primary_topic_ids)))
        return queries

    def topic_filter(self, venue: Venue) -> str:
        """Canonical fingerprint of the OpenAlex topic filter a venue is fetched with; '' for dedicated QIST venues."""
        if not venue.requires_topic_filter:
            return ''
        core = self.core_topic_ids
        prim = self.primary_topic_ids
        if core and not prim:
            return '|'.join(core)
        parts: list[str] = []
        if core:
            parts.append(f"any:{'|'.join(core)}")
        if prim:
            parts.append(f"primary:{'|'.join(prim)}")
        return ';'.join(parts)

    def papers_sql(self, alias: str = '') -> str:
        """SQL condition that keeps a staging paper only if it is inside the scope. Ids are validated, so inlining is safe."""
        p = f'{alias}.' if alias else ''
        ids = ', '.join(f"'{v.openalex_id}'" for v in self.venues)
        return f'{p}venue_id IN ({ids}) AND {p}year BETWEEN {self.start_year} AND {self.end_year}'


def load_scope(path: Path | None = None) -> Scope:
    """Reads and checks the scope file; raises ValueError naming the first problem."""
    path = Path(path) if path is not None else SCOPE_PATH
    raw = json.loads(path.read_text(encoding='utf-8'))
    years = raw.get('years') or {}
    start, end = years.get('start'), years.get('end')
    if (not isinstance(start, int) or isinstance(start, bool)
            or not isinstance(end, int) or isinstance(end, bool) or start > end):
        raise ValueError(f'{path}: years must be whole numbers with start <= end, got {years!r}')

    topics: list[CorpusTopic] = []
    for t in raw.get('corpus_topics') or []:
        tid = str(t.get('openalex_id', '')).split('/')[-1]
        if not _TOPIC_ID.match(tid) or not t.get('name'):
            raise ValueError(f'{path}: corpus topic needs an OpenAlex id like T10020 and a name, got {t!r}')
        raw_match = t.get('match', 'any')
        if not isinstance(raw_match, str) or raw_match not in VALID_TOPIC_MATCHES:
            raise ValueError(
                f'{path}: corpus topic {tid} has invalid match {raw_match!r} (expected one of {VALID_TOPIC_MATCHES})'
            )
        topics.append(CorpusTopic(tid, t['name'], raw_match))
    if len({t.openalex_id for t in topics}) != len(topics):
        raise ValueError(f'{path}: a corpus topic is listed twice')

    venues: list[Venue] = []
    for v in raw.get('venues') or []:
        vid = str(v.get('openalex_id', '')).split('/')[-1]
        if not _VENUE_ID.match(vid) or not v.get('name'):
            raise ValueError(f'{path}: venue needs an OpenAlex source id like S24807848 and a name, got {v!r}')
        if 'topic_filter_ids' in v and v.get('topic_filter_ids') is not None:
            raise ValueError(
                f'{path}: venue {vid} sets removed field topic_filter_ids; '
                'all broad-scope venues share the same corpus_topics filter'
            )
        requires_filter = bool(v.get('requires_topic_filter'))
        raw_prefix = v.get('doi_prefix')
        doi_prefix: str | None = None
        if raw_prefix is not None and str(raw_prefix).strip() != '':
            doi_prefix = str(raw_prefix).strip().lower().rstrip('/')
            if not _DOI_PREFIX.match(doi_prefix):
                raise ValueError(f'{path}: venue {vid} has invalid doi_prefix {raw_prefix!r} (expected e.g. "10.1103")')
        venues.append(Venue(vid, v['name'], requires_filter, doi_prefix))
    if not venues:
        raise ValueError(f'{path}: no venues')
    if len({v.openalex_id for v in venues}) != len(venues):
        raise ValueError(f'{path}: a venue is listed twice')
    if any(v.requires_topic_filter for v in venues) and not topics:
        raise ValueError(f'{path}: venues need a topic filter but there are no corpus topics')

    return Scope(start, end, tuple(venues), tuple(topics))


def venues_catalog(scope: Scope) -> list[dict]:
    """The venue list the site reads (public/config/venues.json), written when a build is published."""
    return [
        {'name': v.name, 'openalex_id': v.openalex_id, 'requires_topic_filter': v.requires_topic_filter}
        for v in scope.venues
    ]


def corpus_catalog(scope: Scope) -> dict:
    """What the site says about the corpus (public/config/corpus.json): the years, venues and corpus topics."""
    return {
        'years': {'start': scope.start_year, 'end': scope.end_year},
        'venues': venues_catalog(scope),
        'corpus_topics': [
            {'name': t.name, 'openalex_id': t.openalex_id, 'match': t.match}
            for t in scope.corpus_topics
        ],
    }
