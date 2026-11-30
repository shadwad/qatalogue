#!/usr/bin/env python3
"""
Fetch the corpus from OpenAlex, one venue-year at a time.

pipeline/config/scope.json names the years and venues (see pipeline/core/scope.py). Each (venue, year) is a shard, recorded in
staging's fetch_shards table with the topic filter it was fetched with, OpenAlex's count, and the papers stored. A run fetches
only the shards the scope needs and staging doesn't have yet, or whose topic filter has changed, so widening the years or
adding a venue fetches just the new part. --refresh fetches every shard in scope again.

Only raw OpenAlex data is written here, and a shard is written in one transaction, so a stopped run resumes cleanly:
  - papers, authors and institutions are inserted or updated column by column, never replaced; institutions' OpenAlex
    location code and ROR go to openalex_location_code and openalex_ror, which only the import writes, and to the
    working columns the merge restores from them and then completes (pipeline/stages/reset.py);
  - a paper's authorships are rewritten as a whole, so fetching again never duplicates rows;
  - papers OpenAlex no longer returns for a refetched shard are removed with their authorships.
Author lists that OpenAlex cuts off at 100 in list queries are fetched again from the single-work endpoint.

Usage
  python pipeline/scripts/import.py [--refresh] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
from collections import defaultdict
from datetime import datetime, timezone

from pipeline.clients.openalex_client import OpenAlexClient
from pipeline.core.disambiguation import is_initials, name_tokens
from pipeline.core.identifiers import normalize_pmcid, normalize_pmid, short_id as oa_id
from pipeline.core.logger import setup_pipeline_logger
from pipeline.core.placeholders import is_placeholder_name
from pipeline.core.scope import Scope, Venue, load_scope, parse_topic_filter
from pipeline.db.connection import analyze_and_optimize, init_cache_db, init_db, open_staging
from pipeline.enrichment.common import save_openalex

logger = setup_pipeline_logger("import", "import.log")

# Single-pass field selection: captures text/type/retraction/reference/biblio/grant metadata alongside authorships so
# enrich_papers.py does not need to re-fetch all works from OpenAlex a second time.
FIELDS = (
    "id,title,publication_year,publication_date,doi,biblio,awards,topics,authorships,is_authors_truncated,"
    "type,type_crossref,is_retracted,abstract_inverted_index,keywords,concepts,locations,ids,referenced_works"
)
_ENRICHMENT_KEYS = (
    "abstract_inverted_index", "type", "keywords", "concepts", "locations", "is_retracted", "referenced_works", "awards"
)
_ORPHAN_PAPER_TABLES = (
    "paper_embeddings",
    "paper_embeddings_coalesced",
    "paper_coalesced",
    "paper_publisher_types",
    "paper_classes",
    "paper_scope",
    "paper_subtopics",
    "paper_platforms",
    "recovered_affiliations",
    "anomalous_affiliations",
)


def _merge_authorship_dicts(primary: dict, extra: dict) -> dict:
    """Merge affiliations/institutions/ORCID/raw_author_name from a duplicate same-paper authorship entry."""
    merged = dict(primary)
    p_author = dict(primary.get("author") or {})
    e_author = extra.get("author") or {}
    if not p_author.get("orcid") and e_author.get("orcid"):
        p_author["orcid"] = e_author["orcid"]
    if (not p_author.get("display_name") or is_placeholder_name(p_author.get("display_name"))) and e_author.get("display_name"):
        p_author["display_name"] = e_author["display_name"]
    merged["author"] = p_author
    if not (merged.get("raw_author_name") or "").strip() and (extra.get("raw_author_name") or "").strip():
        merged["raw_author_name"] = extra["raw_author_name"]

    raw_strings = list(primary.get("raw_affiliation_strings") or [])
    for s in extra.get("raw_affiliation_strings") or []:
        if s and s not in raw_strings:
            raw_strings.append(s)
    merged["raw_affiliation_strings"] = raw_strings

    insts = list(primary.get("institutions") or [])
    seen_insts = {oa_id(i.get("id")) for i in insts if isinstance(i, dict) and oa_id(i.get("id"))}
    for inst in extra.get("institutions") or []:
        if not isinstance(inst, dict):
            continue
        iid = oa_id(inst.get("id"))
        if not iid or iid not in seen_insts:
            if iid:
                seen_insts.add(iid)
            insts.append(inst)
    merged["institutions"] = insts

    affs = list(primary.get("affiliations") or [])
    for a in extra.get("affiliations") or []:
        if a and a not in affs:
            affs.append(a)
    merged["affiliations"] = affs

    codes = list(primary.get("countries") or [])
    for c in extra.get("countries") or []:
        if isinstance(c, str) and c.strip() and c not in codes:
            codes.append(c)
    merged["countries"] = codes
    return merged


def _authorship_priority(entry: tuple[str, dict]) -> tuple:
    aid, authorship = entry
    author = authorship.get("author") or {}
    orcid = oa_id(author.get("orcid")) or None
    is_synth = aid.startswith("NO_ID_")
    n_insts = len(authorship.get("institutions") or [])
    return (not bool(orcid), is_synth, -n_insts, aid)


def _same_paper_pair_compatible(a: dict, b: dict, aid_a: str, aid_b: str) -> bool:
    """True when two same-paper exact-name entries are safe to collapse (guards distinct same-name coauthors)."""
    if aid_a.startswith("NO_ID_") or aid_b.startswith("NO_ID_"):
        return True
    orcid_a = oa_id((a.get("author") or {}).get("orcid")) or None
    orcid_b = oa_id((b.get("author") or {}).get("orcid")) or None
    if orcid_a and orcid_b:
        return orcid_a == orcid_b
    insts_a = {oa_id(i.get("id")) for i in (a.get("institutions") or []) if isinstance(i, dict) and oa_id(i.get("id"))}
    insts_b = {oa_id(i.get("id")) for i in (b.get("institutions") or []) if isinstance(i, dict) and oa_id(i.get("id"))}
    if not insts_a or not insts_b:
        return True
    if insts_a & insts_b:
        return True
    raw_a = {s.strip().lower() for s in (a.get("raw_affiliation_strings") or []) if isinstance(s, str) and s.strip()}
    raw_b = {s.strip().lower() for s in (b.get("raw_affiliation_strings") or []) if isinstance(s, str) and s.strip()}
    return bool(raw_a & raw_b)


def deduplicate_work_authorships(work_id: str, authorships: list[dict]) -> list[tuple[str, dict]]:
    """Collapse repeated author entries OpenAlex sometimes emits on the same paper.

    1. Same ``author_id`` listed more than once -> merged into one authorship entry.
    2. Distinct ``author_id``s with an identical normalized full non-placeholder name (not initials-only),
       no conflicting ORCIDs, and compatible/missing affiliations (so genuine same-name coauthors at
       different institutions stay distinct) -> merged into the ORCID/real-ID entry.
    """
    by_id: dict[str, dict] = {}
    order: list[str] = []
    for idx, authorship in enumerate(authorships):
        author = authorship.get("author") or {}
        aid = oa_id(author.get("id")) or f"NO_ID_{work_id}_{idx}"
        if aid in by_id:
            by_id[aid] = _merge_authorship_dicts(by_id[aid], authorship)
        else:
            by_id[aid] = authorship
            order.append(aid)

    # Secondary pass: collapse same-paper exact full-name duplicates without conflicting ORCIDs or institutions.
    by_fullname: dict[tuple[str, ...], list[str]] = defaultdict(list)
    for aid in order:
        authorship = by_id[aid]
        author = authorship.get("author") or {}
        name = (author.get("display_name") or authorship.get("raw_author_name") or "").strip()
        if not name or is_placeholder_name(name):
            continue
        toks = name_tokens(name)
        if len(toks) >= 2 and not is_initials(toks[:-1]):
            by_fullname[tuple(toks)].append(aid)

    dropped: set[str] = set()
    for aids in by_fullname.values():
        if len(aids) < 2:
            continue
        ranked = sorted(((aid, by_id[aid]) for aid in aids), key=_authorship_priority)
        clusters: list[tuple[str, dict]] = []
        for aid, entry in ranked:
            placed = False
            for idx_c, (keep_id, keep_entry) in enumerate(clusters):
                if _same_paper_pair_compatible(keep_entry, entry, keep_id, aid):
                    clusters[idx_c] = (keep_id, _merge_authorship_dicts(keep_entry, entry))
                    dropped.add(aid)
                    placed = True
                    break
            if not placed:
                clusters.append((aid, entry))
        for keep_id, merged in clusters:
            by_id[keep_id] = merged

    return [(aid, by_id[aid]) for aid in order if aid not in dropped]


def _upsert_author(conn, author_id: str, name: str | None, orcid: str | None) -> None:
    """Insert or non-destructively update an author row in one statement (never overwrite ORCID or downgrade real names)."""
    clean_name = (name or "").strip() or None
    clean_orcid = (orcid or "").strip() or None
    if not clean_name or is_placeholder_name(clean_name):
        conn.execute(
            """INSERT INTO authors (author_id, name, orcid) VALUES (?, ?, ?)
               ON CONFLICT(author_id) DO UPDATE SET
                 name = COALESCE(NULLIF(TRIM(authors.name), ''), excluded.name),
                 orcid = COALESCE(excluded.orcid, authors.orcid)""",
            (author_id, clean_name, clean_orcid),
        )
    else:
        conn.execute(
            """INSERT INTO authors (author_id, name, orcid) VALUES (?, ?, ?)
               ON CONFLICT(author_id) DO UPDATE SET
                 name = excluded.name,
                 orcid = COALESCE(excluded.orcid, authors.orcid)""",
            (author_id, clean_name, clean_orcid),
        )


def shard_url(venue: Venue, year: int, topic_filter: str = "", *, filter_field: str = "topics.id") -> str:
    parts = [f"primary_location.source.id:{venue.openalex_id}", f"publication_year:{year}", "type:article|conference-paper"]
    if topic_filter:
        parts.append(f"{filter_field}:{topic_filter}")
    query = urllib.parse.quote(",".join(parts), safe=":,")
    return f"https://api.openalex.org/works?filter={query}&select={FIELDS}&per-page=200"


def shard_urls(venue: Venue, year: int, topic_filter: str) -> list[str]:
    """One URL for unfiltered or single-mode shards; two URLs (topics.id + primary_topic.id) for two-precision shards."""
    clauses = parse_topic_filter(topic_filter)
    if not clauses:
        return [shard_url(venue, year, "")]
    return [shard_url(venue, year, ids, filter_field=field) for field, ids in clauses]


def shards_to_fetch(conn, scope: Scope, refresh: bool) -> list[tuple[Venue, int, str]]:
    have = {(v, y): f for v, y, f in conn.execute("SELECT venue_id, year, topic_filter FROM fetch_shards")}
    wanted = []
    for venue in scope.venues:
        topic_filter = scope.topic_filter(venue)
        for year in scope.years:
            if refresh or have.get((venue.openalex_id, year)) != topic_filter:
                wanted.append((venue, year, topic_filter))
    return wanted


def affiliation_rows(authorship: dict) -> tuple[list[str], dict[str, list[str]]]:
    """Every affiliation string printed for the author, and for each institution the strings OpenAlex matched to it."""
    strings = [s for s in authorship.get("raw_affiliation_strings") or [] if s]
    by_institution = defaultdict(list)
    for a in authorship.get("affiliations") or []:
        for iid in a.get("institution_ids") or []:
            if a.get("raw_affiliation_string"):
                by_institution[oa_id(iid)].append(a["raw_affiliation_string"])
    return strings, by_institution


def write_shard(conn, venue: Venue, year: int, topic_filter: str, works: list[dict], expected: int) -> None:
    """Stores one shard's papers and records the shard, all in one transaction."""
    ids = [oa_id(w.get("id")) for w in works]
    with conn:
        old = {r[0] for r in conn.execute("SELECT paper_id FROM papers WHERE venue_id = ? AND year = ?",
                                          (venue.openalex_id, year))}
        gone = list(old - set(ids))
        if gone:
            # Tables later steps create (classification, topics, article types) exist once those steps have run.
            existing_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for start in range(0, len(gone), 500):
                chunk = gone[start:start + 500]
                marks = ",".join("?" * len(chunk))
                conn.execute(f"DELETE FROM authorships WHERE paper_id IN ({marks})", chunk)
                conn.execute(f"DELETE FROM paper_text WHERE paper_id IN ({marks})", chunk)
                for tbl in _ORPHAN_PAPER_TABLES:
                    if tbl in existing_tables:
                        conn.execute(f"DELETE FROM {tbl} WHERE paper_id IN ({marks})", chunk)
                if "duplicate_papers" in existing_tables:
                    conn.execute(
                        f"DELETE FROM duplicate_papers WHERE paper_id IN ({marks}) OR canonical_paper_id IN ({marks})",
                        [*chunk, *chunk],
                    )
                conn.execute(f"DELETE FROM papers WHERE paper_id IN ({marks})", chunk)
            logger.info(f"       Removed {len(gone)} paper(s) OpenAlex no longer returns for this shard")

        for work, work_id in zip(works, ids):
            deduped_authorships = deduplicate_work_authorships(work_id, work.get("authorships") or [])
            total_authors = len(deduped_authorships)
            doi = work.get("doi")
            pub_date = (work.get("publication_date") or "").strip() or None
            biblio = work.get("biblio") or {}
            first_page = str(biblio.get("first_page") or "").strip() or None
            last_page = str(biblio.get("last_page") or "").strip() or None
            work_ids = work.get("ids") or {}
            pmid = normalize_pmid(work_ids.get("pmid"))
            pmcid = normalize_pmcid(work_ids.get("pmcid"))
            conn.execute("""
                INSERT INTO papers (
                    paper_id, title, year, venue_id, venue_name, total_authors, paper_score, topics, doi,
                    publication_date, first_page, last_page, pmid, pmcid
                )
                VALUES (?, ?, ?, ?, ?, ?, 1.0, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(paper_id) DO UPDATE SET
                  title = excluded.title, year = excluded.year, venue_id = excluded.venue_id, venue_name = excluded.venue_name,
                  total_authors = excluded.total_authors, topics = excluded.topics,
                  doi = COALESCE(excluded.doi, papers.doi),
                  publication_date = COALESCE(excluded.publication_date, papers.publication_date),
                  first_page = COALESCE(excluded.first_page, papers.first_page),
                  last_page = COALESCE(excluded.last_page, papers.last_page),
                  pmid = COALESCE(excluded.pmid, papers.pmid),
                  pmcid = COALESCE(excluded.pmcid, papers.pmcid)
            """, (work_id, work.get("title") or "Untitled Publication", work.get("publication_year"), venue.openalex_id,
                  venue.name, total_authors,
                  ",".join(oa_id(t.get("id")) for t in work.get("topics") or [] if t.get("id")),
                  doi.split("doi.org/")[-1] if doi else None,
                  pub_date, first_page, last_page, pmid, pmcid))
            if any(k in work for k in _ENRICHMENT_KEYS):
                save_openalex(conn, work_id, work)

            # Preserve Crossref/INSPIRE backfilled clean affiliations/RORs across --refresh;
            # if any previously backfilled authorship disappears or loses affiliations, clear fetch timestamps.
            prior_backfill: dict[str, tuple[str | None, str | None, str | None, str | None]] = {}
            had_prior_auths = False
            for p_aid, p_clean, p_rors, p_raw_aff, p_raw_name in conn.execute(
                """SELECT openalex_author_id, MAX(clean_affiliation_strings), MAX(clean_affiliation_rors),
                          MAX(raw_affiliation_strings), MAX(raw_author_name)
                   FROM authorships WHERE paper_id = ? GROUP BY openalex_author_id""",
                (work_id,),
            ):
                had_prior_auths = True
                if p_aid and (p_clean or p_rors or p_raw_aff or p_raw_name):
                    prior_backfill[p_aid] = (p_clean, p_rors, p_raw_aff, p_raw_name)

            conn.execute("DELETE FROM authorships WHERE paper_id = ?", (work_id,))
            seen = set()
            inserted_aids: set[str] = set()
            for author_order, (author_id, authorship) in enumerate(deduped_authorships):
                inserted_aids.add(author_id)
                author = authorship.get("author") or {}
                orcid = oa_id(author.get("orcid")) or None
                prev_clean, prev_rors, prev_raw_aff, prev_raw_name = prior_backfill.get(
                    author_id, (None, None, None, None)
                )
                raw_author_name = (authorship.get("raw_author_name") or "").strip() or prev_raw_name
                _upsert_author(conn, author_id, author.get("display_name"), orcid)

                strings, by_institution = affiliation_rows(authorship)
                strings_json = json.dumps(strings, ensure_ascii=False) if strings else prev_raw_aff
                location_codes = sorted({
                    c.strip().upper()
                    for c in (authorship.get("countries") or [])
                    if isinstance(c, str) and c.strip()
                })
                location_codes_json = json.dumps(location_codes) if location_codes else None
                institutions = authorship.get("institutions") or []
                if not institutions:
                    if (author_id, None) not in seen:
                        seen.add((author_id, None))
                        fallback_single = strings[0] if len(strings) == 1 else None
                        if fallback_single is None and prev_raw_aff:
                            try:
                                parsed_prev = json.loads(prev_raw_aff)
                                if isinstance(parsed_prev, list) and len(parsed_prev) == 1:
                                    fallback_single = parsed_prev[0]
                            except (TypeError, ValueError):
                                pass
                        conn.execute("""
                            INSERT INTO authorships (paper_id, author_id, openalex_author_id, raw_affiliation_string,
                                                     openalex_institution_id, raw_affiliation_strings, raw_author_name,
                                                     clean_affiliation_strings, author_order, openalex_location_codes,
                                                     clean_affiliation_rors)
                            VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
                        """, (work_id, author_id, author_id, fallback_single,
                              strings_json, raw_author_name, prev_clean, author_order, location_codes_json, prev_rors))
                    continue
                for inst_idx, inst in enumerate(institutions):
                    inst_id = oa_id(inst.get("id")) or f"NO_INST_{work_id}_{author_id}_{inst_idx}"
                    if (author_id, inst_id) in seen:
                        continue
                    seen.add((author_id, inst_id))
                    ror, location = oa_id(inst.get("ror")) or None, inst.get("country_code")
                    # OpenAlex's ROR id and location go to the openalex_* columns, which only the import writes, and to
                    # the working columns the merge starts from (pipeline/stages/reset.py).
                    conn.execute("""
                        INSERT INTO institutions (inst_id, ror, openalex_id, display_name, location_code,
                                                  openalex_ror, openalex_location_code)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(inst_id) DO UPDATE SET
                          display_name = COALESCE(NULLIF(TRIM(excluded.display_name), ''), institutions.display_name),
                          openalex_id = excluded.openalex_id,
                          openalex_ror = COALESCE(NULLIF(TRIM(excluded.openalex_ror), ''), institutions.openalex_ror),
                          openalex_location_code = COALESCE(NULLIF(TRIM(excluded.openalex_location_code), ''),
                                                            institutions.openalex_location_code),
                          ror = COALESCE(NULLIF(TRIM(excluded.ror), ''), institutions.ror),
                          location_code = COALESCE(NULLIF(TRIM(excluded.location_code), ''), institutions.location_code)
                    """, (inst_id, ror, inst_id, inst.get("display_name"), location, ror, location))
                    matched = by_institution.get(inst_id) or (strings if len(strings) == 1 else [])
                    conn.execute("""
                        INSERT INTO authorships (paper_id, author_id, openalex_author_id, raw_affiliation_string,
                                                 openalex_institution_id, raw_affiliation_strings, raw_author_name,
                                                 clean_affiliation_strings, author_order, openalex_location_codes,
                                                 clean_affiliation_rors)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (work_id, author_id, author_id, max(matched, key=len) if matched else None,
                          inst_id, strings_json, raw_author_name, prev_clean, author_order, location_codes_json, prev_rors))

            if had_prior_auths and (set(prior_backfill) - inserted_aids):
                conn.execute(
                    "UPDATE paper_text SET crossref_fetched_at = NULL, inspire_fetched_at = NULL WHERE paper_id = ?",
                    (work_id,),
                )

        conn.execute("""
            INSERT INTO fetch_shards (venue_id, year, topic_filter, expected, papers, fetched_at) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(venue_id, year) DO UPDATE SET topic_filter = excluded.topic_filter, expected = excluded.expected,
              papers = excluded.papers, fetched_at = excluded.fetched_at
        """, (venue.openalex_id, year, topic_filter, expected, len(works),
              datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))


def fetch_shard(client: OpenAlexClient, venue: Venue, year: int, topic_filter: str) -> tuple[list[dict], int]:
    urls = shard_urls(venue, year, topic_filter)
    if len(urls) == 1:
        works, expected = client.fetch_all(urls[0])
    else:
        works, seen, shortfall = [], set(), 0
        for url in urls:
            sub_works, sub_expected = client.fetch_all(url)
            shortfall += max(0, sub_expected - len(sub_works))
            for w in sub_works:
                wid = oa_id(w.get("id"))
                if wid and wid not in seen:
                    seen.add(wid)
                    works.append(w)
        expected = len(works) + shortfall
    truncated = [i for i, w in enumerate(works) if w.get("is_authors_truncated")]
    for i in truncated:
        full = client.fetch_work(oa_id(works[i].get("id")))
        if full is None or full.get("is_authors_truncated"):
            raise RuntimeError(f"could not fetch the full author list of {oa_id(works[i].get('id'))}")
        works[i] = full
    if truncated:
        logger.info(f"       Fetched the full author list of {len(truncated)} paper(s)")
    return works, expected


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--refresh", action="store_true", help="fetch every shard in scope again")
    ap.add_argument("--dry-run", action="store_true", help="list the shards a run would fetch, without fetching")
    args = ap.parse_args()

    scope = load_scope()
    init_db()
    init_cache_db()
    with open_staging() as conn:
        todo = shards_to_fetch(conn, scope, args.refresh)
        total = len(scope.venues) * len(scope.years)
        logger.info(f"Scope: {len(scope.venues)} venues, {scope.start_year}–{scope.end_year}: {total} shards, "
                    f"{len(todo)} to fetch")
        if args.dry_run:
            for venue, year, topic_filter in todo:
                tf_note = f" (topic filter: {topic_filter})" if topic_filter else ""
                logger.info(f"  {venue.name} {year}{tf_note}")
            return 0

        client = OpenAlexClient()
        failed, stored = [], 0
        for n, (venue, year, topic_filter) in enumerate(todo, 1):
            logger.info(f"[{n}/{len(todo)}] {venue.name} {year}")
            try:
                works, expected = fetch_shard(client, venue, year, topic_filter)
                write_shard(conn, venue, year, topic_filter, works, expected)
            except Exception as e:  # one bad shard shouldn't stop the others; it stays unfetched for the next run
                logger.error(f"       Failed: {e}")
                failed.append(f"{venue.name} {year}")
                continue
            stored += len(works)
            note = "" if len(works) == expected else f" (OpenAlex counted {expected})"
            logger.info(f"       {len(works)} papers{note}")

        analyze_and_optimize(conn)

    logger.info(f"Fetched {len(todo) - len(failed)} of {len(todo)} shards, {stored} papers.")
    if failed:
        logger.error(f"{len(failed)} shard(s) failed and will be fetched on the next run: {', '.join(failed)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
