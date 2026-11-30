#!/usr/bin/env python3
"""Attach city-level coordinates to institutions (for the institution network's Map layout).

Source: ROR organisation records (`locations[0].geonames_details` in ROR v2, `addresses[0]` in v1),
read from the local ROR v2 bulk dump (`ror_organizations`) and per-URL cache (`ror_api_cache`),
fetching live only for any institution still uncached.
Institutions with no usable ROR location fall back to their location's centre (the intrinsic 3D
unit-sphere L1 geometric median of that location's located institutions, via Riemannian Weiszfeld on S^2)
and are marked precision='location'.

Writes table `institution_geo(inst_id, lat, lng, city, precision)` into serve.db.tmp (run before finalize_build.py).

Usage:
  PYTHONPATH=. python3 pipeline/scripts/build_geo.py              # local dump/cache + live ROR for misses
  PYTHONPATH=. python3 pipeline/scripts/build_geo.py --cache-only # no network calls
"""
import argparse
import json
import math
import os
from collections import defaultdict
from pathlib import Path

from pipeline.clients.ror_client import bare_ror_id, extract_ror_coords, load_local_ror_profiles
from pipeline.core.logger import setup_pipeline_logger
from pipeline.db.connection import open_build, serve_tmp_path
from pipeline.stages.affiliations import alias_targets

logger = setup_pipeline_logger("build_geo", "build_geo.log")
_DEFAULT_ALIASES_PATH = Path(__file__).resolve().parents[2] / "data/institution_aliases.json"


def spherical_geometric_median(
    points: list[tuple[float, float]],
    *,
    max_iter: int = 100,
    tol: float = 1e-8,
) -> tuple[float, float]:
    """Intrinsic geodesic L1 geometric median on the unit sphere S^2 via Riemannian Weiszfeld (Aftab et al. 2015).

    Antimeridian-safe (+179 / -179 -> +/-180) and resistant to far-off outliers.
    """
    if not points:
        raise ValueError("points must be non-empty")
    if len(points) == 1:
        return float(points[0][0]), float(points[0][1])

    vecs: list[tuple[float, float, float]] = []
    sx = sy = sz = 0.0
    for lat, lng in points:
        phi = math.radians(lat)
        lam = math.radians(lng)
        cp = math.cos(phi)
        x = cp * math.cos(lam)
        y = cp * math.sin(lam)
        z = math.sin(phi)
        vecs.append((x, y, z))
        sx += x
        sy += y
        sz += z

    norm = math.sqrt(sx * sx + sy * sy + sz * sz)
    if norm > 1e-12:
        mx, my, mz = sx / norm, sy / norm, sz / norm
    else:
        mx, my, mz = vecs[0]

    eps = 1e-9
    for _ in range(max_iter):
        vx = vy = vz = 0.0
        ux = uy = uz = 0.0
        w_sum = 0.0
        coincident = 0
        for x, y, z in vecs:
            dot = max(-1.0, min(1.0, mx * x + my * y + mz * z))
            theta = math.acos(dot)
            if theta <= eps:
                coincident += 1
                continue
            # Component of x orthogonal to m has length sin(theta).
            tx = x - dot * mx
            ty = y - dot * my
            tz = z - dot * mz
            tnorm = math.sqrt(tx * tx + ty * ty + tz * tz)
            if tnorm <= 1e-12:
                # Antipodal point contributes zero deterministic gradient direction.
                continue
            # Unit tangent direction toward x_i: (tx, ty, tz) / sin(theta) == Log_m(x_i) / theta.
            inv_t = 1.0 / tnorm
            dir_x, dir_y, dir_z = tx * inv_t, ty * inv_t, tz * inv_t
            ux += dir_x
            uy += dir_y
            uz += dir_z
            inv_theta = 1.0 / theta
            vx += dir_x
            vy += dir_y
            vz += dir_z
            w_sum += inv_theta

        if w_sum == 0.0:
            break

        # Vardi-Zhang / Aftab modified Weiszfeld step when m coincides with >= 1 input point.
        step_x = vx / w_sum
        step_y = vy / w_sum
        step_z = vz / w_sum
        if coincident > 0:
            r_norm = math.sqrt(ux * ux + uy * uy + uz * uz)
            if r_norm <= coincident + 1e-12:
                break
            gamma = max(0.0, 1.0 - coincident / r_norm)
            step_x *= gamma
            step_y *= gamma
            step_z *= gamma

        step_len = math.sqrt(step_x * step_x + step_y * step_y + step_z * step_z)
        if step_len < tol:
            break
        # Clamp exponential map step to <= pi/2 for guaranteed hemisphere stability.
        if step_len > math.pi / 2:
            scale = (math.pi / 2) / step_len
            step_x *= scale
            step_y *= scale
            step_z *= scale
            step_len = math.pi / 2

        c = math.cos(step_len)
        s = math.sin(step_len) / step_len
        nx = c * mx + s * step_x
        ny = c * my + s * step_y
        nz = c * mz + s * step_z
        nnorm = math.sqrt(nx * nx + ny * ny + nz * nz)
        mx, my, mz = nx / nnorm, ny / nnorm, nz / nnorm

    lat_deg = math.degrees(math.atan2(mz, math.hypot(mx, my)))
    lng_deg = math.degrees(math.atan2(my, mx))
    return lat_deg, lng_deg


def load_cached_profiles(ror_ids=None) -> dict[str, dict]:
    """Load ROR profiles from local offline bulk dump (`ror_organizations`) and `ror_api_cache`."""
    return load_local_ror_profiles(ror_ids)


def load_curated_coords(path: Path | None = None) -> dict[str, tuple[float, float, str | None]]:
    """Load optional city-level ``(lat, lng, city)`` coordinates for curated ``Q_*`` entries in ``institution_aliases.json``."""
    target = path or Path(os.environ.get("INSTITUTION_ALIASES_PATH", str(_DEFAULT_ALIASES_PATH)))
    if not target.exists():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        logger.warning(f"Ignoring unreadable institution aliases file {target}: {e}")
        return {}
    entries = raw.get("aliases") if isinstance(raw, dict) and isinstance(raw.get("aliases"), dict) else raw
    if not isinstance(entries, dict):
        return {}

    coords: dict[str, tuple[float, float, str | None]] = {}
    for k, v in entries.items():
        if (isinstance(k, str) and k.startswith("_")) or not isinstance(v, dict):
            continue
        for target in alias_targets(v):
            inst_id = target.get("inst_id")
            lat, lng = target.get("lat"), target.get("lng")
            if isinstance(inst_id, str) and inst_id and lat is not None and lng is not None:
                try:
                    city = target.get("city")
                    coords.setdefault(inst_id, (float(lat), float(lng), str(city) if city else None))
                except (TypeError, ValueError):
                    pass
    return coords


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cache-only", action="store_true", help="Do not call the ROR API for uncached institutions")
    args = parser.parse_args(argv)

    logger.info(f"Writing institution_geo into {serve_tmp_path()}")
    with open_build() as conn:
        institutions = conn.execute(
            "SELECT inst_id, ror, location_code FROM institutions WHERE inst_id IS NOT NULL"
        ).fetchall()

        needed_rors = sorted({rid for _, ror, _ in institutions if (rid := bare_ror_id(ror))})
        profiles = load_cached_profiles(needed_rors)
        logger.info(f"{len(institutions)} institutions; {len(profiles)} local ROR profiles loaded")

        missing = [rid for rid in needed_rors if rid not in profiles]
        if missing and not args.cache_only:
            from pipeline.clients.ror_client import get_ror_profile  # rate-limited + caches its responses
            logger.info(f"Fetching {len(missing)} uncached ROR profiles...")
            for i, rid in enumerate(missing, 1):
                record = get_ror_profile(rid)
                if record:
                    profiles[rid] = record
                if i % 50 == 0:
                    logger.info(f"  {i}/{len(missing)}")
        elif missing:
            logger.info(f"--cache-only: skipping {len(missing)} uncached ROR profiles (location fallback)")

        curated_coords = load_curated_coords()
        rows: dict[str, tuple[float, float, str | None, str]] = {}
        by_location: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for inst_id, ror, location in institutions:
            loc = extract_ror_coords(profiles.get(bare_ror_id(ror) or "")) or curated_coords.get(inst_id)
            if loc:
                lat, lng, city = loc
                rows[inst_id] = (lat, lng, city, "city")
                if location:
                    by_location[location.upper()].append((lat, lng))

        centres = {
            c: spherical_geometric_median(pts)
            for c, pts in by_location.items()
        }
        fallback = unplaced = 0
        for inst_id, _, location in institutions:
            if inst_id in rows:
                continue
            centre = centres.get((location or "").upper())
            if centre:
                rows[inst_id] = (centre[0], centre[1], None, "location")
                fallback += 1
            else:
                unplaced += 1

        conn.execute("DROP TABLE IF EXISTS institution_geo")
        conn.execute("""
            CREATE TABLE institution_geo (
                inst_id TEXT PRIMARY KEY,
                lat REAL NOT NULL,
                lng REAL NOT NULL,
                city TEXT,
                precision TEXT NOT NULL CHECK (precision IN ('city', 'location'))
            ) WITHOUT ROWID
        """)
        conn.executemany(
            "INSERT INTO institution_geo (inst_id, lat, lng, city, precision) VALUES (?, ?, ?, ?, ?)",
            [(k, *v) for k, v in sorted(rows.items())],
        )
    logger.info(
        f"institution_geo: {len(rows) - fallback} city-level, {fallback} location-level, {unplaced} unplaced"
    )


if __name__ == "__main__":
    main()
