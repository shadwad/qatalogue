import '../helpers/locationsFixture';
import assert from 'node:assert/strict';
import test from 'node:test';
import codeMappings from 'cldr-core/supplemental/codeMappings.json';
import containment from 'cldr-core/supplemental/territoryContainment.json';
import cldrNames from 'cldr-localenames-full/main/en/territories.json';
import { normalizeLocationFilter, readLocationList } from '../../server/services/utils';
import { allLocations, describeLocations, regionOf } from '../../shared/locationNames';

const mapping = allLocations();

test('a location name with a comma, if the mapping ever has one, is one filter value, not two', () => {
  for (const [code, { name }] of Object.entries(mapping).filter(([, c]) => c.name.includes(','))) {
    assert.deepEqual(readLocationList(name), [name]);
    assert.deepEqual(readLocationList([name, 'Germany']), [name, 'Germany']);
    assert.equal(normalizeLocationFilter(name), code);
  }
});

test('every location name in the mapping reads back as its own code', () => {
  for (const [code, { name }] of Object.entries(mapping)) {
    assert.deepEqual(readLocationList(name), [name], name);
    assert.equal(normalizeLocationFilter(name), code, name);
  }
});

test('comma-separated lists of codes and plain names still work', () => {
  assert.deepEqual(readLocationList('US,DE'), ['US', 'DE']);
  assert.deepEqual(readLocationList('Germany, Japan'), ['Germany', 'Japan']);
  assert.deepEqual(readLocationList(undefined), []);
});

test('no two locations share a name', () => {
  const names = Object.values(mapping).map(c => c.name.toUpperCase());
  assert.equal(new Set(names).size, names.length);
});

test('names are unmodified CLDR short location names and agree with runtime ICU', () => {
  const labels = cldrNames.main.en.localeDisplayNames.territories as Record<string, string>;
  for (const [code, { name }] of Object.entries(mapping)) {
    assert.equal(name, labels[`${code}-alt-short`] ?? labels[code], code);
  }
  const display = new Intl.DisplayNames(['en'], { type: 'region', style: 'short' });
  // The pinned CLDR packages and Node's own ICU can be different releases; this only reports a real divergence.
  const different = Object.entries(mapping).filter(([code, { name }]) => display.of(code) !== name).map(([code, { name }]) => `${code}: ${name} vs ${display.of(code)}`);
  assert.ok(different.length <= 5, `${different.length} names differ from this Node's ICU: ${different.join('; ')}`);
});

const NUMERIC = codeMappings.supplemental.codeMappings as Record<string, { _numeric?: string }>;

test('locations are the leaf regions under World that CLDR gives a numeric code', () => {
  const groups = containment.supplemental.territoryContainment as Record<string, { _contains?: string[] }>;
  const parents = new Map<string, string[]>();
  for (const [group, { _contains = [] }] of Object.entries(groups)) {
    if (group.endsWith('-status-deprecated')) continue;
    for (const child of _contains) parents.set(child, [...(parents.get(child) ?? []), group]);
  }
  const underWorld = (code: string) => {
    const seen = new Set<string>();
    const queue = [code];
    while (queue.length) {
      for (const parent of parents.get(queue.pop()!) ?? []) if (!seen.has(parent)) { seen.add(parent); queue.push(parent); }
    }
    return seen.has('001');
  };
  const labels = cldrNames.main.en.localeDisplayNames.territories as Record<string, string>;
  const reasons = new Set<string>();
  for (const code of Object.keys(labels).filter(k => /^[A-Z]{2}$/.test(k))) {
    const numeric = Boolean(NUMERIC[code]?._numeric), grouping = code in groups, world = underWorld(code);
    assert.equal(code in mapping, numeric && !grouping && world, code);
    if (!(code in mapping)) assert.throws(() => describeLocations([code]), code);
    if (!numeric) reasons.add('numeric');
    if (grouping) reasons.add('grouping');
    if (!world) reasons.add('world');
  }
  assert.deepEqual([...reasons].sort(), ['grouping', 'numeric', 'world']); // each rule leaves something out
});

test('regions are the UN M49 continents CLDR places a location under, or none', () => {
  const labels = cldrNames.main.en.localeDisplayNames.territories as Record<string, string>;
  const continents = new Set(['002', '003', '005', '009', '142', '150'].map(group => labels[group]));
  for (const [code, { region }] of Object.entries(mapping)) {
    assert.ok(region === '' || continents.has(region), `${code}: ${region}`);
    assert.equal(regionOf(code), region, code);
  }
});
