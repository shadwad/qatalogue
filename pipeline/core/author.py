from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pipeline.core.disambiguation import name_parts


@dataclass
class AuthorRecord:
    id:                   str
    name:                 str
    orcid:                str | None        = None
    inst_ids:             set[str]          = field(default_factory=set)
    coauthors:            set[str]          = field(default_factory=set)
    concepts:             set[str]          = field(default_factory=set)
    subtopics:            set[str]          = field(default_factory=set)
    raw_affils:           set[str]          = field(default_factory=set)
    referenced_works:     set[str]          = field(default_factory=set)
    emails:               set[str]          = field(default_factory=set)  # build-time only; never persisted or logged
    grants:               set[str]          = field(default_factory=set)
    inst_rors:            set[str]          = field(default_factory=set)
    employment_rors:      set[str]          = field(default_factory=set)  # cached ORCID /employments RORs (corroboration only)
    paper_dois:           set[str]          = field(default_factory=set)
    paper_arxiv_ids:      set[str]          = field(default_factory=set)
    embedding:            Any               = None
    paper_embeddings:     list[Any]         = field(default_factory=list)
    paper_count_emb:      int               = 0
    year_min:             int | None        = None
    year_max:             int | None        = None
    name_parts:           list[str]         = field(default_factory=list)
    paper_ids:            set[str]          = field(default_factory=set)
    raw_name:             str | None        = None
    is_rescued_anonymous: bool              = False

    def __post_init__(self):
        self.name_parts = name_parts(self.name)


@dataclass
class MergeCandidate:
    id_keep:   str        # canonical / surviving author ID
    id_merge:  str        # author ID to be redirected
    score:     float
    reasons:   list[str]  # human-readable evidence trail
