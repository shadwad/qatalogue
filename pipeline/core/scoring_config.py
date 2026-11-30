"""Configuration and calibrated Fellegi-Sunter LLR defaults for author entity resolution."""
from __future__ import annotations

MERGE_THRESHOLD = 2.0

# Continuous information-theoretic pairwise feature schema (shared by analytical prior and empirical LLR fit).
PAIR_FEATURES: tuple[str, ...] = (
    "name_exact_full",
    "name_compat_initial",
    "name_inversion",
    "surname_idf",
    "fullname_idf",
    "common_initial_risk",
    "aa_coauthors",
    "aa_insts",
    "aa_raw_affils",
    "self_citation",
    "aa_refs",
    "grant_idf",
    "shared_email",
    "orcid_employment",
    "emb_signal",
    "subtopic_jaccard",
    "concept_overlap",
    "year_continuity",
)

# Analytical Fellegi-Sunter log-odds prior (used when staging has too few clean ORCID pairs to fit empirically).
# Edge weight is mapped to `MERGE_THRESHOLD + llr` so `llr >= 0` corresponds directly to `weight >= MERGE_THRESHOLD`.
DEFAULT_LLR_BIAS = -1.75
DEFAULT_LLR_WEIGHTS: dict[str, float] = {
    "name_exact_full": 0.55,
    "name_compat_initial": 0.30,
    "name_inversion": 0.15,
    "surname_idf": 0.45,
    "fullname_idf": 0.30,
    "common_initial_risk": -1.00,
    "aa_coauthors": 1.65,
    "aa_insts": 1.35,
    "aa_raw_affils": 0.80,
    "self_citation": 1.30,
    "aa_refs": 0.85,
    "grant_idf": 1.15,
    "shared_email": 2.50,
    "orcid_employment": 1.25,
    "emb_signal": 0.75,
    "subtopic_jaccard": 0.45,
    "concept_overlap": 0.25,
    "year_continuity": 0.25,
}

# Corpus frequency & correlation-clustering guard parameters.
RAW_AFFIL_MAX_DF = 40
RARE_RAW_AFFIL_MAX_DF = 20
BIB_REF_MAX_DF = 40
RARE_NAME_MAX_DF = 3
COMMON_SURNAME_MIN_DF = 20
MEGA_SURNAME_MIN_DF = 50
COMMON_FULLNAME_MIN_DF = 3
EMAIL_MAX_DF = 5
GRANT_MAX_DF = 20

# Correlation clustering signed-linkage thresholds.
CORRELATION_MISSING_EDGE_PENALTY = 0.35
EDGE_RETENTION_MIN_WEIGHT = 1.20
CLUSTER_CENTROID_MIN_SIM = 0.78
CLUSTER_MULTI_CENTROID_MIN_SIM = 0.84
CENTERED_CLUSTER_CENTROID_MIN_SIM = 0.20
CENTERED_CLUSTER_MULTI_CENTROID_MIN_SIM = 0.32

# Deterministic high-confidence overrides.
W_ORCID_WORKS_VERIFIED = 4.0
W_ORCID_MATCH = 999.0

# Empirical Fellegi-Sunter L2 logistic fitting defaults.
LLR_FIT_L2 = 2.0
LLR_MIN_POS_PAIRS = 40
LLR_MIN_NEG_PAIRS = 40
