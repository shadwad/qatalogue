#!/usr/bin/env python3
"""The first screen of each list (institutions, researchers) as compressed files the site loads before asking the API.
A researcher shows the same affiliation as everywhere else on the site (authors.latest_affiliation, the rule in
pipeline/core/credit.py); scores that tie are ordered by id, so two builds give the same file."""
import argparse
import datetime
import gzip
import io
import json
import os
import sys
from pipeline.core.locations import load_location_mapping
import pipeline.core.publish as publish
from pipeline.core.publish import DEFAULT_INSTITUTIONS, DEFAULT_RESEARCHERS
from pipeline.core.logger import setup_pipeline_logger
import pipeline.db.connection as db_conn
from pipeline.db.connection import open_build, open_readonly, serve_tmp_path

logger = setup_pipeline_logger("build_default", "build_default.log")
DEFAULT_METRIC_MODE = "total_count"


def write_asset(name: str, rows: list[dict], *, db_path: str, live: bool = False) -> None:
    """Written as <name>.tmp; finalize_build.py moves it into place with serve.db, or --live replaces <name> directly."""
    os.makedirs(publish.PUBLIC_DIR, exist_ok=True)
    path = os.path.join(publish.PUBLIC_DIR, name + ".tmp")
    ts_ms = os.stat(db_path).st_mtime_ns // 1_000_000
    db_mtime = datetime.datetime.fromtimestamp(ts_ms / 1000, tz=datetime.timezone.utc)
    generated_at = db_mtime.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    with gzip.GzipFile(path, mode="wb", mtime=0) as gz:
        with io.TextIOWrapper(gz, encoding="utf-8") as handle:
            json.dump({
                "entries": rows,
                "metadata": {"generated_at": generated_at, "metric_mode": DEFAULT_METRIC_MODE},
            }, handle, separators=(",", ":"))
    if live:
        os.replace(path, os.path.join(publish.PUBLIC_DIR, name))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Build pre-computed default summary files.")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Read finalized SERVE_DB_PATH and atomically replace live default summary files.",
    )
    args = parser.parse_args([] if argv is None else argv)

    # stops the build, naming the fix, if `make locations` has not run
    location_mapping = load_location_mapping(prefer_staged=not args.live)
    if args.live:
        db_path = db_conn.SERVE_DB_PATH
        if not os.path.exists(db_path):
            raise FileNotFoundError(f"{db_path} does not exist: run `make all` or `make finalize` first")
        ctx = open_readonly(db_path)
    else:
        db_path = serve_tmp_path()
        ctx = open_build()
    with ctx as conn:
        institutions = conn.execute("""
          SELECT s.entity_id AS institution_id, MAX(i.display_name) AS institution_name,
                 MAX(i.location_code) AS location_code,
                 MAX(i.ror) AS ror, MAX(i.openalex_id) AS openalex_id,
                 SUM(s.paper_count) AS total_fractional_score,
                 SUM(s.named_paper_count) AS named_total_fractional_score,
                 SUM(s.paper_count) AS paper_count,
                 (SELECT COUNT(DISTINCT c.author_id) FROM performance_summary_contributors c
                  WHERE c.entity_type = 'institution' AND c.entity_id = s.entity_id) AS core_faculty_count
          FROM performance_summary s
          LEFT JOIN institutions i ON i.inst_id = s.entity_id
          WHERE s.entity_type = 'institution'
          GROUP BY s.entity_id
          HAVING MAX(i.display_name) IS NOT NULL AND TRIM(MAX(i.display_name)) <> ''
          ORDER BY ROUND(SUM(s.paper_count), 9) DESC, s.entity_id
        """).fetchall()
        researchers = conn.execute("""
          SELECT s.entity_id AS author_id, MAX(a.name) AS author_name,
                 MAX(a.orcid) AS orcid, MAX(a.author_id) AS openalex_id,
                 SUM(s.paper_count) AS total_fractional_score,
                 SUM(s.paper_count) AS paper_count,
                 MAX(s.year) AS max_year,
                 MAX(a.latest_affiliation) AS latest_affiliation,
                 MAX(a.latest_location_code) AS location_code
          FROM performance_summary s
          LEFT JOIN authors a ON a.author_id = s.entity_id
          WHERE s.entity_type = 'researcher'
          GROUP BY s.entity_id
          HAVING MAX(a.name) IS NOT NULL AND TRIM(MAX(a.name)) <> ''
          ORDER BY ROUND(SUM(s.paper_count), 9) DESC, s.entity_id
        """).fetchall()
    institution_rows = []
    for row in institutions:
        item = dict(zip(
            ("institution_id", "institution_name", "location_code",
             "ror", "openalex_id",
             "total_fractional_score", "named_total_fractional_score", "paper_count", "core_faculty_count"),
            row,
        ))
        fac = item["core_faculty_count"] or 0
        item["average_score"] = (item["named_total_fractional_score"] / fac) if fac > 0 else 0.0
        institution_rows.append(item)
    researcher_rows = [
        dict(zip(
            ("author_id", "author_name", "orcid", "openalex_id", "total_fractional_score",
             "paper_count", "max_year", "latest_affiliation", "location_code"),
            row,
        ))
        for row in researchers
    ]
    for row in researcher_rows:
        row["type"] = "researcher"  # as in /api/entries/researchers
    for row in institution_rows + researcher_rows:
        code = str(row.get("location_code") or "").strip().upper()
        details = location_mapping.get(code, {})
        row["location"] = details.get("name") or (code or "Unknown")
        row["region"] = details.get("region") or "Global"
    write_asset(DEFAULT_INSTITUTIONS, institution_rows, db_path=db_path, live=args.live)
    write_asset(DEFAULT_RESEARCHERS, researcher_rows, db_path=db_path, live=args.live)
    logger.info(
        f"Default summary assets built: institutions={len(institution_rows)} "
        f"researchers={len(researcher_rows)}"
    )


if __name__ == "__main__":
    main(sys.argv[1:])
