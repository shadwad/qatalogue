import argparse
import json
import logging
import re
import sqlite3
import tempfile
import unicodedata
import urllib.error
import urllib.parse
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from pipeline.clients import cache_store
from pipeline.clients.http_retry import RetriesExhausted, doubling, request
from pipeline.core.api_config import get_email
from pipeline.db import connection as db_conn

logger = logging.getLogger(__name__)

ZENODO_ROR_LATEST_URL = "https://zenodo.org/api/records/?communities=ror-data&sort=mostrecent&size=1"
_EXTRA_ASCII = str.maketrans({
    "ø": "o", "Ø": "o",
    "ł": "l", "Ł": "l",
    "ß": "ss", "ẞ": "ss",
    "đ": "d", "Đ": "d",
    "ð": "d", "Ð": "d",
    "æ": "ae", "Æ": "ae",
    "œ": "oe", "Œ": "oe",
    "þ": "th", "Þ": "th",
    "ı": "i",
})
_KEPT_ROR_KEYS = (
    "id", "status", "names", "locations", "relationships", "types", "domains", "links",
    # v1 fallback keys (retained when present in legacy records)
    "name", "aliases", "labels", "acronyms", "country", "addresses",
)

# Consumer webmail, hosting, encyclopedia, and repository domains excluded from ROR domain matching.
GENERIC_EMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "yahoo.co.jp", "yahoo.fr",
    "yahoo.de", "yahoo.co.in", "ymail.com", "rocketmail.com",
    "outlook.com", "hotmail.com", "hotmail.co.uk", "hotmail.fr", "live.com", "msn.com",
    "icloud.com", "me.com", "mac.com",
    "proton.me", "protonmail.com", "pm.me", "tutanota.com", "tuta.io", "fastmail.com",
    "aol.com", "gmx.com", "gmx.de", "gmx.net", "web.de", "mail.com", "zoho.com",
    "qq.com", "163.com", "126.com", "sina.com", "sohu.com", "aliyun.com", "foxmail.com",
    "yeah.net", "139.com", "189.cn",
    "yandex.ru", "yandex.com", "mail.ru", "bk.ru", "inbox.ru", "list.ru", "rambler.ru",
    "naver.com", "daum.net", "hanmail.net",
    "orange.fr", "free.fr", "laposte.net", "wanadoo.fr", "sfr.fr",
    "libero.it", "virgilio.it", "tiscali.it", "alice.it",
    "t-online.de", "freenet.de", "posteo.de",
    "seznam.cz", "wp.pl", "o2.pl", "interia.pl",
    "comcast.net", "verizon.net", "att.net", "sbcglobal.net", "bellsouth.net", "earthlink.net",
    "wikipedia.org", "wikimedia.org", "wikidata.org", "github.com", "github.io",
    "gitlab.com", "linkedin.com", "facebook.com", "twitter.com", "x.com", "youtube.com",
    "blogspot.com", "wordpress.com", "wixsite.com", "squarespace.com", "google.com",
    "orcid.org", "arxiv.org", "zenodo.org", "doi.org", "researchgate.net",
})

# Two-label public suffixes (e.g. ac.uk, edu.cn, co.jp) that must never be indexed/matched alone.
_SHARED_SECOND_LABELS = frozenset({
    "ac", "edu", "gov", "gouv", "gob", "co", "com", "org", "net", "go", "or", "ne", "res", "ernet", "nic", "uni",
})
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?)+$")


def bare_ror_id(raw: str | None) -> str | None:
    """Normalises a ROR identifier or URL to its bare id (or None if empty)."""
    if not raw:
        return None
    cleaned = re.sub(r'^https?://ror\.org/', '', raw.strip()).strip('/')
    return cleaned or None


def normalize_ror_name(text: str | None) -> str:
    """Lowercase ASCII tokens for indexing/looking up ROR organization names."""
    folded = unicodedata.normalize("NFKD", (text or "").translate(_EXTRA_ASCII))
    ascii_text = folded.encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", ascii_text))


def extract_ror_location(record: dict | None) -> str | None:
    """Reads the ISO-2 location code from a ROR v2 or v1 organisation record."""
    if not record:
        return None
    for loc in record.get('locations') or []:
        code = (loc.get('geonames_details') or {}).get('country_code')
        if code:
            return code
    return (record.get('country') or {}).get('country_code') or None


def extract_ror_coords(record: dict | None) -> tuple[float, float, str | None] | None:
    """Reads (lat, lng, city) from a ROR v2 or v1 organisation record."""
    if not record:
        return None
    for loc in record.get('locations') or []:
        g = loc.get('geonames_details') or {}
        if g.get('lat') is not None and g.get('lng') is not None:
            return float(g['lat']), float(g['lng']), g.get('name')
    for addr in record.get('addresses') or []:
        if addr.get('lat') is not None and addr.get('lng') is not None:
            city = addr.get('city') or (addr.get('geonames_city') or {}).get('city')
            return float(addr['lat']), float(addr['lng']), city
    return None


def extract_ror_display_name(record: dict | None) -> str | None:
    """Reads the primary display name from a ROR v2 or v1 organisation record."""
    if not record:
        return None
    names = record.get("names") or []
    for entry in names:
        if "ror_display" in (entry.get("types") or []) and entry.get("value"):
            return str(entry["value"]).strip()
    for entry in names:
        if "acronym" not in (entry.get("types") or []) and entry.get("value"):
            return str(entry["value"]).strip()
    raw = record.get("name")
    return str(raw).strip() if raw else None


def extract_ror_names(record: dict | None) -> list[tuple[str, bool]]:
    """Return ``(name_value, is_acronym)`` pairs from a ROR v2 or v1 organisation record."""
    if not record:
        return []
    out: list[tuple[str, bool]] = []
    for entry in record.get("names") or []:
        val = (entry.get("value") or "").strip()
        if val:
            is_acr = "acronym" in (entry.get("types") or [])
            out.append((val, is_acr))
    if record.get("name"):
        out.append((str(record["name"]).strip(), False))
    for alias in record.get("aliases") or []:
        if isinstance(alias, str) and alias.strip():
            out.append((alias.strip(), False))
    for label in record.get("labels") or []:
        val = (label.get("label") if isinstance(label, dict) else label) or ""
        if isinstance(val, str) and val.strip():
            out.append((val.strip(), False))
    for acr in record.get("acronyms") or []:
        if isinstance(acr, str) and acr.strip():
            out.append((acr.strip(), True))
    return out


def _is_bare_public_suffix(domain: str) -> bool:
    labels = domain.split(".")
    if len(labels) < 2:
        return True
    if len(labels) == 2 and len(labels[1]) == 2 and labels[0] in _SHARED_SECOND_LABELS:
        return True
    return False


def _is_generic_domain(domain: str) -> bool:
    if domain in GENERIC_EMAIL_DOMAINS:
        return True
    parts = domain.split(".")
    for i in range(1, len(parts) - 1):
        if ".".join(parts[i:]) in GENERIC_EMAIL_DOMAINS:
            return True
    return False


def normalize_domain(raw: str | None) -> str | None:
    """Extract a clean lowercase domain from an email address, URL, or bare hostname.

    Returns None for invalid hostnames, bare public suffixes (e.g. ``ac.uk``), and generic
    webmail/hosting domains (e.g. ``gmail.com``, ``qq.com``, ``wikipedia.org``).
    """
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip().lower()
    if not text:
        return None
    if "@" in text and "://" not in text:
        text = text.rsplit("@", 1)[-1]
    if "://" in text:
        host = (urllib.parse.urlparse(text).hostname or "").strip().lower()
    else:
        host = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        if ":" in host:
            host = host.split(":", 1)[0]
    host = host.strip(" .")
    host = re.sub(r"^www\d*\.", "", host)
    if not host or not _DOMAIN_RE.match(host):
        return None
    if _is_bare_public_suffix(host) or _is_generic_domain(host):
        return None
    return host


def extract_ror_domains(record: dict | None) -> list[str]:
    """Extract unique normalized institutional domains from a ROR v2 (``domains`` + website ``links``) or v1 record."""
    if not record:
        return []
    seen: set[str] = set()
    out: list[str] = []

    def _add(raw_val: str | None) -> None:
        dom = normalize_domain(raw_val)
        if dom and dom not in seen:
            seen.add(dom)
            out.append(dom)

    for dom in record.get("domains") or []:
        if isinstance(dom, str):
            _add(dom)
    for link in record.get("links") or []:
        if isinstance(link, dict):
            ltype = (link.get("type") or "").strip().lower()
            if ltype and ltype != "website":
                continue
            _add(link.get("value"))
        elif isinstance(link, str):
            _add(link)
    return out


def _trim_ror_record(record: dict) -> dict:
    """Keep the subset of ROR fields Qatalogue uses so the indexed dump stays compact."""
    return {k: record[k] for k in _KEPT_ROR_KEYS if k in record}


def init_ror_cache(conn=None, *, force: bool = False):
    """Create the ROR dump tables in reference.db, on `conn` (a reference.db connection) or the pooled one."""
    if conn is None:
        with db_conn.open_reference() as ref:
            init_ror_cache(ref, force=force)
        return
    if force:
        db_conn.invalidate_cache_schema(conn, "ror_tables")
    db_conn.ensure_ror_tables(conn)


def load_ror_dump_records(records: Iterable[dict], *, source: str = "file", version: str | None = None) -> int:
    """Index ROR organization dicts into reference.db (``ror_organizations``, ``ror_names``, ``ror_domains``).

    Atomically replaces any prior dump so outdated ROR records never linger. Returns the number
    of organizations indexed.
    """
    org_rows: list[tuple] = []
    name_rows: set[tuple[str, str, int]] = set()
    domain_rows: set[tuple[str, str]] = set()
    for rec in records:
        if not isinstance(rec, dict):
            continue
        rid = bare_ror_id(rec.get("id"))
        if not rid:
            continue
        trimmed = _trim_ror_record(rec)
        coords = extract_ror_coords(trimmed)
        lat, lng, city = coords if coords else (None, None, None)
        org_rows.append((
            rid,
            trimmed.get("status"),
            extract_ror_location(trimmed),
            lat,
            lng,
            city,
            extract_ror_display_name(trimmed),
            json.dumps(trimmed, ensure_ascii=False, separators=(",", ":")),
        ))
        for val, is_acr in extract_ror_names(trimmed):
            norm = normalize_ror_name(val)
            if norm:
                name_rows.add((norm, rid, int(is_acr)))
        for dom in extract_ror_domains(trimmed):
            domain_rows.add((dom, rid))

    loaded_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    meta = {
        "source": source,
        "version": version or "",
        "count": str(len(org_rows)),
        "loaded_at": loaded_at,
    }
    with db_conn.open_reference() as conn:
        # The dump tables are rebuilt, not emptied, so they always have the current layout.
        for table in ("ror_organizations", "ror_names", "ror_domains", "ror_dump_meta"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        init_ror_cache(conn, force=True)
        conn.executemany(
            "INSERT OR REPLACE INTO ror_organizations "
            "(ror_id, status, location_code, lat, lng, city, display_name, record) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            org_rows,
        )
        conn.executemany(
            "INSERT OR IGNORE INTO ror_names (norm_name, ror_id, is_acronym) VALUES (?, ?, ?)",
            name_rows,
        )
        conn.executemany(
            "INSERT OR IGNORE INTO ror_domains (domain, ror_id) VALUES (?, ?)",
            domain_rows,
        )
        conn.executemany("INSERT OR REPLACE INTO ror_dump_meta (key, value) VALUES (?, ?)", meta.items())
    logger.info(
        f"Indexed {len(org_rows):,} ROR organizations ({len(name_rows):,} names, {len(domain_rows):,} domains) from {source}"
    )
    return len(org_rows)


def _select_dump_json_member(zf: zipfile.ZipFile) -> str:
    """Pick the ROR v2 JSON file inside a Zenodo ROR dump archive (or the largest JSON member)."""
    json_infos = [i for i in zf.infolist() if not i.is_dir() and i.filename.lower().endswith(".json")]
    if not json_infos:
        raise ValueError("ZIP archive contains no .json files")
    v2 = [i for i in json_infos if "schema_v2" in i.filename.lower()]
    pool = v2 or json_infos
    return max(pool, key=lambda i: i.file_size).filename


def import_ror_dump_file(path: str | Path, *, version: str | None = None) -> int:
    """Load a local ROR JSON or Zenodo ZIP dump into ``reference.db``."""
    dump_path = Path(path)
    if not dump_path.exists():
        raise FileNotFoundError(f"ROR dump file not found: {dump_path}")
    if dump_path.suffix.lower() == ".zip":
        with zipfile.ZipFile(dump_path) as zf:
            member = _select_dump_json_member(zf)
            with zf.open(member) as handle:
                records = json.load(handle)
        source = f"{dump_path.name}:{member}"
    else:
        records = json.loads(dump_path.read_text(encoding="utf-8"))
        source = dump_path.name
    if not isinstance(records, list):
        raise ValueError(f"Expected a JSON array of ROR records in {source}")
    return load_ror_dump_records(records, source=source, version=version or dump_path.stem)


def latest_ror_release(headers: dict) -> tuple[str, str, str]:
    """(version, download URL, file name) of the newest CC0 ROR v2 data release on Zenodo."""
    listing = request(
        ZENODO_ROR_LATEST_URL,
        headers=headers,
        timeout=60,
        attempts=4,
        backoff=doubling(start=2),
        parse=lambda body: json.loads(body.decode("utf-8")),
    )
    hits = ((listing or {}).get("hits") or {}).get("hits") or []
    if not hits:
        raise RuntimeError("Zenodo returned no ROR data releases")
    latest = hits[0]
    meta = latest.get("metadata") or {}
    version = str(meta.get("version") or latest.get("doi") or latest.get("id") or "latest")
    files = latest.get("files") or []
    zip_files = [f for f in files if str(f.get("key") or "").lower().endswith(".zip")]
    if not zip_files:
        raise RuntimeError(f"Zenodo ROR release {version} has no .zip archive")
    chosen = max(zip_files, key=lambda f: f.get("size") or 0)
    download_url = (chosen.get("links") or {}).get("self")
    if not download_url:
        raise RuntimeError(f"Zenodo ROR release {version} missing download URL")
    return version, download_url, str(chosen.get("key") or "ror-data.zip")


def download_latest_ror_dump(*, force: bool = False) -> tuple[int, str, bool]:
    """Download the newest CC0 ROR v2 release from Zenodo and index it into ``reference.db``, unless the indexed dump is
    already that version (``force`` downloads it anyway). Returns (organizations indexed, version, whether it downloaded).
    A new dump makes the ROR API answers cached for its organizations redundant, so those are dropped."""
    headers = {"User-Agent": f"Qatalogue (mailto:{get_email()})"}
    current = ror_dump_info()
    try:
        version, download_url, file_name = latest_ror_release(headers)
    except (urllib.error.HTTPError, RetriesExhausted, RuntimeError, ValueError) as error:
        if not has_ror_dump():
            raise
        logger.warning(f"Could not check Zenodo for a newer ROR dump ({error}); keeping {current.get('version') or 'the indexed one'}")
        return int(current.get("count") or 0), current.get("version") or "", False
    if not force and current.get("version") == version and has_ror_dump():
        logger.info(f"ROR dump {version} is current ({int(current.get('count') or 0):,} organizations); nothing to download")
        return int(current.get("count") or 0), version, False

    logger.info(f"Downloading ROR dump {version} ({file_name}) from Zenodo...")
    with tempfile.TemporaryDirectory(prefix="qatalogue-ror-dump-") as tmpdir:
        zip_name = Path(file_name).name or "ror-data.zip"
        zip_path = Path(tmpdir) / zip_name
        payload = request(
            download_url,
            headers=headers,
            timeout=300,
            attempts=4,
            backoff=doubling(start=2),
            read=lambda resp: resp.read(),
        )
        zip_path.write_bytes(payload)
        count = import_ror_dump_file(zip_path, version=version)
    dropped = cache_store.drop_superseded_ror_profiles()
    if dropped:
        logger.info(f"Dropped {dropped:,} cached ROR API profile(s) the new dump holds")
    return count, version, True


def has_ror_dump() -> bool:
    """Return True when ``ror_organizations`` in ``reference.db`` holds indexed ROR dump records."""
    try:
        with db_conn.open_reference() as conn:
            if "ror_organizations" not in db_conn.reference_tables(conn):
                return False
            return conn.execute("SELECT 1 FROM ror_organizations LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError:
        return False


def ror_dump_info() -> dict[str, str]:
    """Return metadata for the currently indexed ROR bulk dump (empty dict if none loaded)."""
    try:
        with db_conn.open_reference() as conn:
            if "ror_dump_meta" not in db_conn.reference_tables(conn):
                return {}
            return dict(conn.execute("SELECT key, value FROM ror_dump_meta").fetchall())
    except sqlite3.OperationalError:
        return {}


def load_local_ror_profiles(ror_ids: Iterable[str] | None = None) -> dict[str, dict]:
    """Load ROR profiles stored locally: the bulk dump (``reference.db``) and cached API answers (``api_cache.db``).

    When ``ror_ids`` is provided, only those bare ROR ids are fetched; otherwise every locally stored
    profile is returned. Dump records take precedence over older per-URL API cache entries.
    """
    wanted = sorted({rid for raw in ror_ids if (rid := bare_ror_id(raw))}) if ror_ids is not None else None
    profiles: dict[str, dict] = {}
    try:
        with db_conn.open_cache() as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "ror_api_cache" in tables:
                if wanted is None:
                    rows = conn.execute(
                        "SELECT url, response FROM ror_api_cache "
                        "WHERE (url LIKE 'https://api.ror.org/organizations/%' "
                        "   OR url LIKE 'https://api.ror.org/v2/organizations/%') "
                        "  AND url NOT LIKE '%?%'"
                    ).fetchall()
                elif wanted:
                    rows = []
                    for i in range(0, len(wanted), 250):
                        chunk = wanted[i:i + 250]
                        urls = [f"https://api.ror.org/organizations/{rid}" for rid in chunk] + [
                            f"https://api.ror.org/v2/organizations/{rid}" for rid in chunk
                        ]
                        marks = ",".join("?" * len(urls))
                        rows.extend(conn.execute(
                            f"SELECT url, response FROM ror_api_cache WHERE url IN ({marks})", urls
                        ).fetchall())
                else:
                    rows = []
                # Load v1 entries first so v2 entries take precedence over legacy v1 cache rows.
                rows.sort(key=lambda pair: ("/v2/" in (pair[0] or ""), pair[0] or ""))
                for url, response in rows:
                    try:
                        rid = bare_ror_id(url.rsplit("/", 1)[-1])
                        if rid and response:
                            profiles[rid] = json.loads(response)
                    except (TypeError, json.JSONDecodeError):
                        continue
    except sqlite3.OperationalError:
        pass
    try:
        with db_conn.open_reference() as conn:
            if "ror_organizations" in db_conn.reference_tables(conn):
                if wanted is None:
                    rows = conn.execute("SELECT ror_id, record FROM ror_organizations").fetchall()
                elif wanted:
                    rows = []
                    for i in range(0, len(wanted), 500):
                        chunk = wanted[i:i + 500]
                        marks = ",".join("?" * len(chunk))
                        rows.extend(conn.execute(
                            f"SELECT ror_id, record FROM ror_organizations WHERE ror_id IN ({marks})", chunk
                        ).fetchall())
                else:
                    rows = []
                for rid, record in rows:
                    try:
                        profiles[rid] = json.loads(record)
                    except (TypeError, json.JSONDecodeError):
                        continue
    except sqlite3.OperationalError:
        return profiles
    return profiles


def lookup_ror_by_name(name: str, *, include_acronyms: bool = False) -> list[dict]:
    """Look up ROR organizations by exact normalized name in the local bulk dump (returns [] if unavailable)."""
    norm = normalize_ror_name(name)
    if not norm:
        return []
    try:
        with db_conn.open_reference() as conn:
            if include_acronyms:
                rows = conn.execute(
                    """SELECT DISTINCT o.record FROM ror_names n
                       JOIN ror_organizations o ON o.ror_id = n.ror_id
                       WHERE n.norm_name = ? ORDER BY o.ror_id""",
                    (norm,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT DISTINCT o.record FROM ror_names n
                       JOIN ror_organizations o ON o.ror_id = n.ror_id
                       WHERE n.norm_name = ? AND n.is_acronym = 0 ORDER BY o.ror_id""",
                    (norm,),
                ).fetchall()
    except sqlite3.OperationalError:
        return []
    out: list[dict] = []
    for (record,) in rows:
        try:
            out.append(json.loads(record))
        except (TypeError, json.JSONDecodeError):
            continue
    return out


def lookup_ror_by_domain(domain_or_email: str) -> list[dict]:
    """Look up ROR organizations by institutional domain (or email address) in ``ror_domains``.

    Checks the exact normalized domain first, then walks up parent subdomains (e.g.
    ``alice@phys.ethz.ch`` -> ``phys.ethz.ch`` -> ``ethz.ch``) while skipping generic webmail
    providers and bare public suffixes (e.g. ``ac.uk``). Returns ``[]`` if unavailable.
    """
    dom = normalize_domain(domain_or_email)
    if not dom:
        return []
    candidates: list[str] = []
    labels = dom.split(".")
    for i in range(len(labels) - 1):
        cand = ".".join(labels[i:])
        if _is_bare_public_suffix(cand) or _is_generic_domain(cand):
            break
        candidates.append(cand)
    if not candidates:
        return []
    rows: list[tuple[str]] = []
    try:
        with db_conn.open_reference() as conn:
            for cand in candidates:
                rows = conn.execute(
                    """SELECT DISTINCT o.record FROM ror_domains d
                       JOIN ror_organizations o ON o.ror_id = d.ror_id
                       WHERE d.domain = ? ORDER BY o.ror_id""",
                    (cand,),
                ).fetchall()
                if rows:
                    break
    except sqlite3.OperationalError:
        return []
    out: list[dict] = []
    for (record,) in rows:
        try:
            out.append(json.loads(record))
        except (TypeError, json.JSONDecodeError):
            continue
    return out


def fetch_ror_api(url):
    """ROR's answer for `url`, cached. None when ROR has no such record or rejects the request (404 and other 4xx,
    logged, not cached). Rate limits, server errors and dropped connections are retried (http_retry.request); once the
    retries run out it raises RetriesExhausted, so an outage stops the run instead of reading as "no match"."""
    hit, cached = cache_store.get_cached(url, table="ror_api_cache")
    if hit:
        return cached
    try:
        data = request(url, headers={'User-Agent': f'Qatalogue (mailto:{get_email()})'}, attempts=5, pause=0.16,
                       backoff=doubling(start=2), parse=lambda body: json.loads(body.decode()))
    except urllib.error.HTTPError as e:
        logger.error(f"ROR API HTTP Error for {url}: {e}")
        return None
    cache_store.set_cached(url, data, table="ror_api_cache")
    return data


def get_ror_profile(ror_id):
    clean_id = bare_ror_id(ror_id)
    if not clean_id:
        return None
    try:
        with db_conn.open_reference() as conn:
            init_ror_cache(conn)
            row = conn.execute(
                "SELECT record FROM ror_organizations WHERE ror_id = ?", (clean_id,)
            ).fetchone()
            if row:
                return json.loads(row[0])
    except (sqlite3.OperationalError, json.JSONDecodeError):
        pass
    v2_url = f"https://api.ror.org/v2/organizations/{clean_id}"
    hit_v2, cached_v2 = cache_store.get_cached(v2_url, table="ror_api_cache")
    if hit_v2:
        return cached_v2
    v1_url = f"https://api.ror.org/organizations/{clean_id}"
    hit_v1, cached_v1 = cache_store.get_cached(v1_url, table="ror_api_cache")
    if hit_v1 and cached_v1 is not None:
        return cached_v1
    return fetch_ror_api(v2_url)


def match_affiliation(affil_string):
    if not affil_string:
        return None
    encoded = urllib.parse.quote(affil_string)
    url = f"https://api.ror.org/v2/organizations?affiliation={encoded}"
    return fetch_ror_api(url)


def main() -> int:
    ap = argparse.ArgumentParser(description="Manage the offline CC0 ROR v2 bulk dump in reference.db.")
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--download", action="store_true",
                       help="Download and index the newest ROR v2 release from Zenodo, unless it is already indexed")
    group.add_argument("--file", type=Path, help="Import a local ROR JSON or Zenodo ZIP dump")
    group.add_argument("--status", action="store_true", help="Show the currently indexed ROR dump status")
    ap.add_argument("--force", action="store_true", help="With --download: download even when the version is indexed")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.status:
        info = ror_dump_info()
        if not info:
            print("No ROR bulk dump indexed in reference.db.")
        else:
            print(json.dumps(info, indent=2, sort_keys=True))
        return 0
    if args.file:
        count = import_ror_dump_file(args.file)
        print(f"Indexed {count:,} ROR organizations from {args.file}")
        return 0
    count, version, downloaded = download_latest_ror_dump(force=args.force)
    if downloaded:
        print(f"Indexed {count:,} ROR organizations (version {version})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
