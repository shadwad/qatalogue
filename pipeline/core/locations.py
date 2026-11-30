"""The generated location mapping (public/config/location_mapping.json): the name and world region of each location code the
build serves, generated from CLDR metadata via `make locations`."""
import json
import os

from pipeline.core.publish import PUBLIC_DIR


def mapping_path() -> str:
    """LOCATION_MAPPING_PATH points a test at another file; PUBLIC_DIR points a trial build at another folder, as it does
    for scripts/build-locations.ts and the server."""
    return os.environ.get('LOCATION_MAPPING_PATH') or os.path.join(PUBLIC_DIR, 'config', 'location_mapping.json')


def load_location_mapping(prefer_staged: bool = False) -> dict:
    path = mapping_path()
    if prefer_staged and os.path.exists(path + ".tmp"):
        path = path + ".tmp"
    try:
        with open(path, encoding='utf-8') as handle:
            return json.load(handle)
    except (OSError, ValueError) as error:
        raise RuntimeError(f"{path} is missing or unreadable ({error}). Run `make locations` first (it runs after "
                           "`make canonical` in `make database`).") from error
