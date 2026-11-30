"""
Pure attribution and shown-affiliation rules used by build_canonical_facts.py and
build_performance_summary.py (verified in tests/pipeline/test_credit.py).

  Fractional         1 / number of canonical authors on the paper.
  Adjusted           fractional share split equally across each author's canonical institutions on the paper.
  Shown affiliation  an author's primary institution in their latest active year (ordered by paper count,
                     total credit, then lowest id) and modal location code (alphabetical on ties).

Outputs are sorted deterministically so identical staging inputs produce identical tables.
"""
from __future__ import annotations

import polars as pl

AUTHOR_PAPER_COLUMNS = ["author_id", "paper_id", "canonical_author_count", "fractional_share", "total_authors"]
AUTHOR_INSTITUTION_COLUMNS = ["author_id", "institution_id", "paper_id", "year", "venue_id", "location_code",
                              "canonical_author_count", "fractional_share", "adjusted_fractional_share"]


def _assert_positive(df: pl.DataFrame, column: str) -> None:
    """Raise ValueError if `column` contains NULL or non-positive counts."""
    if df.is_empty():
        return
    bad = df.filter(pl.col(column).is_null() | (pl.col(column) <= 0)).height
    if bad:
        raise ValueError(f"{column} must be strictly positive (> 0); found {bad} invalid row(s)")


def one_over(column: str) -> pl.Expr:
    """1 / column as float64; callers validate strictly positive counts via _assert_positive."""
    return 1.0 / pl.col(column).cast(pl.Float64)


def canonical_authorships(authorships: pl.DataFrame, authors: pl.DataFrame) -> pl.DataFrame:
    """Each authorship with canonical_author_id, the person its author record belongs to (itself when unmerged).
    authors: author_id, canonical_author_id (placeholders already their own, see build_canonical_facts.load_staging)."""
    return authorships.join(authors, on="author_id", how="left").with_columns(
        canonical_author_id=pl.col("canonical_author_id").fill_null(pl.col("author_id")))


def author_counts(a_c: pl.DataFrame) -> pl.DataFrame:
    """paper_id, canonical_author_count: the distinct people on each paper."""
    counts = a_c.group_by("paper_id").agg(canonical_author_count=pl.col("canonical_author_id").n_unique())
    _assert_positive(counts, "canonical_author_count")
    return counts


def author_paper_facts(a_c: pl.DataFrame, papers: pl.DataFrame) -> pl.DataFrame:
    """One row per person and paper, with their Fractional share. Papers with no affiliation count too."""
    grouped = (a_c.join(author_counts(a_c), on="paper_id", how="left")
               .join(papers.select(["paper_id", "total_authors"]), on="paper_id", how="left")
               .group_by(["canonical_author_id", "paper_id"]).agg(
                   canonical_author_count=pl.col("canonical_author_count").first(),
                   total_authors=pl.col("total_authors").first()))
    _assert_positive(grouped, "canonical_author_count")
    return (grouped.with_columns(fractional_share=one_over("canonical_author_count"))
            .rename({"canonical_author_id": "author_id"})
            .select(AUTHOR_PAPER_COLUMNS)
            .sort(["author_id", "paper_id"]))


def author_institution_paper_facts(a_c: pl.DataFrame, papers: pl.DataFrame, institutions: pl.DataFrame) -> pl.DataFrame:
    """One row per person, institution and paper, with the Fractional and Adjusted shares.

    The institution is the corrected one if merge_entities.py moved the row, else OpenAlex's (or a recovered one), then its
    canonical institution after merges. location_code is inherited from the canonical institution (normalized to uppercase
    or NULL) so author_institution_paper_facts.location_code always matches institutions.location_code.
    institutions: inst_id, canonical_inst_id, location_code."""
    inst_map = institutions.select(["inst_id", "canonical_inst_id"]).unique(
        subset=["inst_id"], keep="first", maintain_order=True
    )
    canon_locs = (
        institutions.select([
            "inst_id",
            pl.col("location_code").cast(pl.Utf8).str.strip_chars().str.to_uppercase().replace("", None).alias("location_code"),
        ])
        .unique(subset=["inst_id"], keep="first", maintain_order=True)
    )
    rows = (a_c.with_columns(base_inst_id=pl.col("corrected_institution_id").fill_null(pl.col("openalex_institution_id")))
            .join(inst_map, left_on="base_inst_id", right_on="inst_id", how="left")
            .with_columns(institution_id=pl.col("canonical_inst_id").fill_null(pl.col("base_inst_id")))
            .filter(pl.col("institution_id").is_not_null())
            .join(canon_locs, left_on="institution_id", right_on="inst_id", how="left")
            .join(papers.select(["paper_id", "year", "venue_id"]), on="paper_id", how="left")
            .join(author_counts(a_c), on="paper_id", how="left"))
    institution_counts = rows.group_by(["canonical_author_id", "paper_id"]).agg(
        institution_count=pl.col("institution_id").n_unique())
    _assert_positive(institution_counts, "institution_count")
    grouped = (rows.group_by(["canonical_author_id", "institution_id", "paper_id"]).agg(
                year=pl.col("year").first(),
                venue_id=pl.col("venue_id").first(),
                location_code=pl.col("location_code").drop_nulls().sort().first(),
                canonical_author_count=pl.col("canonical_author_count").first())
            .join(institution_counts, on=["canonical_author_id", "paper_id"], how="left"))
    _assert_positive(grouped, "canonical_author_count")
    _assert_positive(grouped, "institution_count")
    return (grouped.with_columns(fractional_share=one_over("canonical_author_count"))
            .with_columns(adjusted_fractional_share=pl.col("fractional_share") / pl.col("institution_count").cast(pl.Float64))
            .rename({"canonical_author_id": "author_id"})
            .select(AUTHOR_INSTITUTION_COLUMNS)
            .sort(["author_id", "institution_id", "paper_id"]))


def credit_conservation_stats(
    author_paper: pl.DataFrame,
    author_institution: pl.DataFrame,
) -> dict[str, float]:
    """Measure exact paper-level and author-institution credit conservation plus unaffiliated credit share."""
    max_paper_err = 0.0
    total_paper_credit = 0.0
    if not author_paper.is_empty():
        total_paper_credit = float(author_paper["fractional_share"].sum())
        paper_errs = author_paper.group_by("paper_id").agg(
            err=(pl.col("fractional_share").sum() - 1.0).abs()
        )
        max_paper_err = float(paper_errs["err"].max() or 0.0)

    max_author_inst_err = 0.0
    total_affiliated_credit = 0.0
    if not author_institution.is_empty():
        total_affiliated_credit = float(author_institution["adjusted_fractional_share"].sum())
        ai_errs = author_institution.group_by(["author_id", "paper_id"]).agg(
            err=(pl.col("adjusted_fractional_share").sum() - pl.col("fractional_share").first()).abs()
        )
        max_author_inst_err = float(ai_errs["err"].max() or 0.0)

    unaffiliated_share = (
        max(0.0, min(1.0, 1.0 - total_affiliated_credit / total_paper_credit))
        if total_paper_credit > 0.0
        else 0.0
    )
    return {
        "max_paper_credit_error": max_paper_err,
        "max_author_institution_credit_error": max_author_inst_err,
        "total_paper_credit": total_paper_credit,
        "total_affiliated_credit": total_affiliated_credit,
        "unaffiliated_credit_share": unaffiliated_share,
    }


def shown_affiliations_sql(per_year: bool, *, use_pub_date: bool = False) -> str:
    """SQL over the build's author_institution_paper_facts and institutions: author_id, year, institution_id,
    display_name, location_code of each researcher's shown affiliation (the rule above), in their latest year or, with
    per_year, in every year. Credit is compared at 9 decimals, so two equal halves of a paper tie as they should.
    When ``use_pub_date=True``, same-year paper+credit ties break by latest ``paper_facts.publication_date``."""
    latest = "" if per_year else """
          JOIN (SELECT author_id, MAX(year) AS year FROM per_inst GROUP BY author_id) l
            ON l.author_id = p.author_id AND l.year = p.year"""
    pf_join = " LEFT JOIN paper_facts pf ON pf.paper_id = a.paper_id" if use_pub_date else ""
    date_col = ", COALESCE(pf.publication_date, '') AS publication_date" if use_pub_date else ""
    date_agg = ", MAX(publication_date) AS latest_date" if use_pub_date else ""
    date_order = "p.latest_date DESC, " if use_pub_date else ""
    return f"""
        WITH rows AS (
          SELECT a.author_id, COALESCE(a.year, 0) AS year, a.institution_id, a.paper_id, a.adjusted_fractional_share,
                 NULLIF(a.location_code, '') AS location_code{date_col}
          FROM author_institution_paper_facts a JOIN institutions i ON i.inst_id = a.institution_id{pf_join}
        ), per_inst AS (
          SELECT author_id, year, institution_id, COUNT(DISTINCT paper_id) AS papers,
                 ROUND(SUM(adjusted_fractional_share), 9) AS credit{date_agg}
          FROM rows GROUP BY author_id, year, institution_id
        ), ranked AS (
          SELECT p.author_id, p.year, p.institution_id,
                 ROW_NUMBER() OVER (PARTITION BY p.author_id, p.year
                                    ORDER BY p.papers DESC, p.credit DESC, {date_order}p.institution_id) AS rn
          FROM per_inst p{latest}
        ), locations AS (
          SELECT author_id, year, institution_id, location_code,
                 ROW_NUMBER() OVER (PARTITION BY author_id, year, institution_id
                                    ORDER BY COUNT(*) DESC, location_code) AS rn
          FROM rows WHERE location_code IS NOT NULL
          GROUP BY author_id, year, institution_id, location_code
        )
        SELECT r.author_id, r.year, r.institution_id, i.display_name, COALESCE(c.location_code, i.location_code)
        FROM ranked r
        JOIN institutions i ON i.inst_id = r.institution_id
        LEFT JOIN locations c ON c.author_id = r.author_id AND c.year = r.year AND c.institution_id = r.institution_id
                             AND c.rn = 1
        WHERE r.rn = 1
        ORDER BY r.author_id, r.year"""


# The performance_summary_dimensions rows, one spec per (entity, dimension): (dimension_type, the column holding the
# value). Institutions sum the Adjusted share; researchers count each paper once, so their Adjusted is their Fractional.
DIMENSION_COLUMNS = [
    "entity_type", "dimension_type", "dimension_value", "year", "entity_id",
    "fractional_count", "adjusted_fractional_count", "paper_count",
    "named_fractional_count", "named_adjusted_fractional_count", "named_paper_count",
]


def institution_dimension(facts: pl.DataFrame, dimension_type: str, value: str) -> pl.DataFrame:
    """Per institution, year and value of a dimension (facts already restricted to rows with a value)."""
    _assert_positive(facts, "canonical_author_count")
    has_named = "is_named" in facts.columns
    named_aggs = (
        {
            "named_fractional_count": one_over("canonical_author_count").filter(pl.col("is_named")).sum().fill_null(0.0),
            "named_adjusted_fractional_count": pl.col("adjusted_fractional_share").filter(pl.col("is_named")).sum().fill_null(0.0),
            "named_paper_count": pl.col("paper_id").filter(pl.col("is_named")).n_unique(),
        }
        if has_named
        else {
            "named_fractional_count": one_over("canonical_author_count").sum(),
            "named_adjusted_fractional_count": pl.col("adjusted_fractional_share").sum(),
            "named_paper_count": pl.col("paper_id").n_unique(),
        }
    )
    return (facts.group_by(["institution_id", "year", value]).agg(
                fractional_count=one_over("canonical_author_count").sum(),
                adjusted_fractional_count=pl.col("adjusted_fractional_share").sum(),
                paper_count=pl.col("paper_id").n_unique(),
                **named_aggs)
            .select(pl.lit("institution").alias("entity_type"), pl.lit(dimension_type).alias("dimension_type"),
                    pl.col(value).alias("dimension_value"), "year", pl.col("institution_id").alias("entity_id"),
                    *DIMENSION_COLUMNS[5:]))


def researcher_dimension(facts: pl.DataFrame, dimension_type: str, value: str) -> pl.DataFrame:
    """Per researcher, year and value of a dimension (facts: one row per researcher, paper and value)."""
    return (facts.group_by(["author_id", "year", value]).agg(
                fractional_count=pl.col("fractional_share").sum(),
                adjusted_fractional_count=pl.col("fractional_share").sum(),
                paper_count=pl.col("paper_id").n_unique())
            .with_columns(
                named_fractional_count=pl.col("fractional_count"),
                named_adjusted_fractional_count=pl.col("adjusted_fractional_count"),
                named_paper_count=pl.col("paper_count"))
            .select(pl.lit("researcher").alias("entity_type"), pl.lit(dimension_type).alias("dimension_type"),
                    pl.col(value).alias("dimension_value"), "year", pl.col("author_id").alias("entity_id"),
                    *DIMENSION_COLUMNS[5:]))
