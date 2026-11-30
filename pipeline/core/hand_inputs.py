"""
The hand-made inputs a build reads, in one place: what makes each well-formed, and which of their entries match nothing in
staging. preflight.py checks the form before a build starts; check_build.py lists the unmatched entries after it.

  data/taxonomy.json              curated topics, subtopics and platforms (rules.keywords are regular expressions)
  data/topics/answer_key.json     labelled papers that train and test the topic assignment and scope gate
  data/article_overrides.json     article kinds decided by hand (classify_articles.py)
  data/scope_overrides.json       QIST scope inclusion decided by hand (assign_topics.py)
  data/institution_aliases.json   curated affiliation strings -> institutions (pipeline/stages/affiliations.py)
  data/merges.json                author and institution merges decided by hand (merge_entities.py)
  data/suppressions.json          people not listed at their request (pipeline/core/suppressions.py)
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from pipeline.core import suppressions
from pipeline.core.paper_ids import PaperIds

ROOT = Path(__file__).resolve().parents[2]
TAXONOMY = ROOT / "data" / "taxonomy.json"
ANSWER_KEY = ROOT / "data" / "topics" / "answer_key.json"
OVERRIDES = ROOT / "data" / "article_overrides.json"
SCOPE_OVERRIDES = ROOT / "data" / "scope_overrides.json"
MERGES = ROOT / "data" / "merges.json"

# The kinds classify_articles.py sorts papers into; an override must name one of them.
ARTICLE_KINDS = ("research", "review", "perspective", "tutorial", "news", "editorial", "comment", "erratum", "other")


def aliases_path() -> Path:
    """INSTITUTION_ALIASES_PATH in the environment points a trial build or a test at another file."""
    return Path(os.environ.get("INSTITUTION_ALIASES_PATH") or ROOT / "data" / "institution_aliases.json")


def _read_json(path: Path, problems: list[str]):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        problems.append(f"{path}: cannot be read ({error})")
    except json.JSONDecodeError as error:
        problems.append(f"{path}: not valid JSON ({error.msg}, line {error.lineno})")
    return None


def _taxonomy_problems(problems: list[str]) -> None:
    tax = _read_json(TAXONOMY, problems)
    if tax is None:
        return
    if not isinstance(tax.get("topics"), list) or not tax["topics"]:
        problems.append(f"{TAXONOMY.name}: needs a non-empty \"topics\" list")
        return
    for topic in tax["topics"]:
        for sub in topic.get("subtopics") or []:
            where = f"{TAXONOMY.name}: {topic.get('id')}/{sub.get('id')}"
            try:
                re.compile((sub.get("rules") or {})["keywords"], re.I)
            except KeyError:
                problems.append(f"{where} has no rules.keywords")
            except re.error as error:
                problems.append(f"{where}: rules.keywords is not a valid regular expression ({error})")
    for platform in tax.get("platforms") or []:
        if not isinstance(platform.get("rules"), dict):
            problems.append(f"{TAXONOMY.name}: platform {platform.get('id')} has no rules")


def problems() -> list[str]:
    """What is wrong with the form of the hand-made inputs (an empty list when nothing is)."""
    found: list[str] = []
    _taxonomy_problems(found)

    key = _read_json(ANSWER_KEY, found) if ANSWER_KEY.exists() else None
    if key is not None:
        if not (isinstance(key.get("papers"), list)
                and all(isinstance(p, dict) and p.get("paper_id") for p in key["papers"])):
            found.append(f"{ANSWER_KEY.name}: needs a \"papers\" list of entries with a paper_id")
        else:
            for p in key["papers"]:
                if "in_scope" in p and p["in_scope"] is not None and not isinstance(p["in_scope"], bool):
                    found.append(f"{ANSWER_KEY.name}: {p['paper_id']} has non-boolean in_scope {p['in_scope']!r}")

    overrides = _read_json(OVERRIDES, found) if OVERRIDES.exists() else None
    if overrides is not None:
        for pid, entry in (overrides.get("papers") or {}).items():
            if not isinstance(entry, dict) or entry.get("kind") not in ARTICLE_KINDS:
                found.append(f"{OVERRIDES.name}: {pid} has unknown kind "
                             f"{entry.get('kind') if isinstance(entry, dict) else entry!r} (use one of {ARTICLE_KINDS})")

    scope_overrides = _read_json(SCOPE_OVERRIDES, found) if SCOPE_OVERRIDES.exists() else None
    if scope_overrides is not None:
        if not isinstance(scope_overrides.get("papers"), dict):
            found.append(f"{SCOPE_OVERRIDES.name}: needs a \"papers\" mapping of paper_id -> entry")
        else:
            for pid, entry in scope_overrides["papers"].items():
                if not isinstance(entry, dict) or not isinstance(entry.get("in_scope"), bool):
                    found.append(
                        f"{SCOPE_OVERRIDES.name}: {pid} must map to an object with boolean \"in_scope\", got {entry!r}"
                    )

    aliases = aliases_path()
    raw = _read_json(aliases, found) if aliases.exists() else None
    if raw is not None:
        entries = raw.get("aliases") if isinstance(raw, dict) and isinstance(raw.get("aliases"), dict) else raw
        if not isinstance(entries, dict):
            found.append(f"{aliases.name}: must be an object of alias -> entry")

    merges = _read_json(MERGES, found) if MERGES.exists() else None
    if merges is not None:
        for kind in ("authors", "institutions"):
            pairs = merges.get(kind) or {}
            if not isinstance(pairs, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in pairs.items()):
                found.append(f"{MERGES.name}: \"{kind}\" must map ids to ids")

    try:
        suppressions.load()
    except ValueError as error:
        found.append(str(error))
    return found


def unmatched(staging) -> list[str]:
    """Notes on the hand-made entries that match nothing in staging (a read connection to staging.db)."""
    notes: list[str] = []
    ids = PaperIds(staging)
    if ANSWER_KEY.exists():
        papers = json.loads(ANSWER_KEY.read_text(encoding="utf-8"))["papers"]
        lost = [p["paper_id"] for p in papers if not ids.resolve(p["paper_id"], p.get("doi"))]
        moved = sum(1 for p in papers if ids.resolve(p["paper_id"], p.get("doi")) not in (None, p["paper_id"]))
        if lost or moved:
            notes.append(f"Topic answer key: {len(lost)} of {len(papers)} papers match nothing in staging"
                         + (f" ({', '.join(lost[:5])})" if lost else "") + f"; {moved} found by DOI under a new id")
    if OVERRIDES.exists():
        entries = json.loads(OVERRIDES.read_text(encoding="utf-8")).get("papers", {})
        lost = [pid for pid, o in entries.items() if not ids.resolve(pid, o.get("doi"))]
        if lost:
            notes.append(f"Article overrides: {len(lost)} of {len(entries)} match nothing in staging: {', '.join(lost[:5])}")
    if SCOPE_OVERRIDES.exists():
        entries = json.loads(SCOPE_OVERRIDES.read_text(encoding="utf-8")).get("papers", {})
        lost = [pid for pid, o in entries.items() if not ids.resolve(pid, o.get("doi"))]
        if lost:
            notes.append(f"Scope overrides: {len(lost)} of {len(entries)} match nothing in staging: {', '.join(lost[:5])}")
    if MERGES.exists():
        merges = json.loads(MERGES.read_text(encoding="utf-8"))
        authors = {r[0] for r in staging.execute("SELECT author_id FROM authors")}
        insts = {r[0] for r in staging.execute("SELECT inst_id FROM institutions")}
        lost = [a for pair in merges.get("authors", {}).items() for a in pair if a not in authors]
        lost += [i for pair in merges.get("institutions", {}).items() for i in pair if i not in insts]
        if lost:
            notes.append(f"data/merges.json: {len(lost)} id(s) match nothing in staging: {', '.join(lost[:5])}")
    return notes
