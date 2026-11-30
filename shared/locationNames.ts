import cldrNames from 'cldr-localenames-full/main/en/territories.json';
import codeMappings from 'cldr-core/supplemental/codeMappings.json';
import containment from 'cldr-core/supplemental/territoryContainment.json';

/**
 * Location display names and UN M49 region groupings read from the pinned Unicode CLDR packages
 * (`cldr-localenames-full` and `cldr-core`). Valid location codes and continent groupings are derived
 * structurally from CLDR's containment and code-mapping tables, using CLDR's unmodified `-alt-short`
 * label when present (matching `Intl.DisplayNames(['en'], { type: 'region', style: 'short' })`).
 */
const NAMES = cldrNames.main.en.localeDisplayNames.territories as Record<string, string>;
const CODE_MAPPINGS = codeMappings.supplemental.codeMappings as Record<string, { _numeric?: string }>;
const CONTAINMENT = containment.supplemental.territoryContainment as Record<string, { _contains?: string[] }>;
const PLACE = /^[A-Z]{2}$/;
const M49_GROUP = /^\d{3}$/;

export const shortName = (code: string): string | undefined => NAMES[`${code}-alt-short`] ?? NAMES[code];

const activeParents = new Map<string, string[]>();
const m49Parents = new Map<string, string[]>();
for (const [group, { _contains = [] }] of Object.entries(CONTAINMENT)) {
  if (group.endsWith('-status-deprecated')) continue;
  const isM49 = M49_GROUP.test(group);
  for (const child of _contains) {
    const active = activeParents.get(child);
    if (active) active.push(group);
    else activeParents.set(child, [group]);
    if (isM49) {
      const m49 = m49Parents.get(child);
      if (m49) m49.push(group);
      else m49Parents.set(child, [group]);
    }
  }
}

const ancestors = (parents: Map<string, string[]>, code: string): Set<string> => {
  const seen = new Set<string>();
  const queue = [code];
  while (queue.length) {
    for (const parent of parents.get(queue.pop()!) ?? []) {
      if (!seen.has(parent)) { seen.add(parent); queue.push(parent); }
    }
  }
  return seen;
};

/**
 * Active leaf regions under World (001) that carry a numeric code in CLDR's code mappings:
 * excludes container groupings, deprecated codes, non-world placeholders, and non-ISO sub-region entries.
 */
const VALID_CODES = new Set(
  Object.keys(NAMES)
    .filter(code => PLACE.test(code) && !(code in CONTAINMENT) && Boolean(CODE_MAPPINGS[code]?._numeric) && ancestors(activeParents, code).has('001'))
    .sort(),
);

const regionCache = new Map<string, string>();
let cachedLocationCodes: string[] | null = null;

const M49_CONTINENTS = ['003', '005', '002', '142', '150', '009'] as const;

/**
 * The continent grouping used by the filters, charts and map. Walks only numeric UN M49 groups:
 * Africa 002, Asia 142, Europe 150, Oceania 009, North America 003 (with Central America and the
 * Caribbean), South America 005. '' means no continent grouping.
 */
export const regionOf = (code: string): string => {
  const cached = regionCache.get(code);
  if (cached !== undefined) return cached;
  let region = '';
  const up = ancestors(m49Parents, code);
  for (const group of M49_CONTINENTS) {
    if (up.has(group)) { region = NAMES[group]; break; }
  }
  regionCache.set(code, region);
  return region;
};

/** Every valid two-letter location code in CLDR, for short links and tests. */
export const locationCodes = (): string[] => {
  cachedLocationCodes ??= [...VALID_CODES];
  return [...cachedLocationCodes];
};

const isLocationCode = (code: string) => VALID_CODES.has(code);

/** Return `{ name, region }` for each valid code; throws if any code has no CLDR mapping. */
export function describeLocations(codes: Iterable<string>): Record<string, { name: string; region: string }> {
  const out: Record<string, { name: string; region: string }> = {};
  const unknown: string[] = [];
  for (const code of [...new Set(codes)].sort()) {
    const name = shortName(code);
    if (name === undefined || !isLocationCode(code)) unknown.push(code);
    else out[code] = { name, region: regionOf(code) };
  }
  if (unknown.length) throw new Error(`No CLDR name for location code(s): ${unknown.join(', ')}`);
  return out;
}

export const allLocations = () => describeLocations(locationCodes());
