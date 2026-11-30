import { locationMappingPath } from '../helpers/locationsFixture';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test, { after } from 'node:test';
import { fileURLToPath } from 'node:url';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), 'qatalogue-search-'));
const serveDbPath = path.join(tempDir, 'serve.db');

// Build a real served database through build_canonical_facts + build_performance_summary
// containing diacritic researchers and ROR-aliased institutions.
const buildScript = `
import os, shutil, sys
sys.path.insert(0, os.path.join(${JSON.stringify(repoRoot)}, "tests", "pipeline"))
import _env
_env.init()
from pipeline.clients import ror_client
from pipeline.db.connection import SERVE_TMP_PATH, get_staging_connection
import test_credit

test_credit.stage()
with get_staging_connection() as conn:
    conn.executemany(
        "INSERT INTO authors (author_id, name, orcid) VALUES (?, ?, ?)",
        [
            ("A_KUHNE", "Lukas Kühne", None),
            ("A_PLO", "Jan Płoński", None),
            ("A_MUL", "Max Müller", None),
            ("A_VOGEL", "Vogel, Jörg", None),
            ("A_SAT00", "Satoshi", None),
            *((f"A_SAT{i:02d}", f"Satoshi Alpha Beta Member{i:02d}", None) for i in range(1, 12)),
        ],
    )
    conn.executemany(
        "INSERT INTO institutions (inst_id, display_name, ror, location_code) VALUES (?, ?, ?, ?)",
        [
            ("I_MIT", "Massachusetts Institute of Technology", "042nb2s44", "US"),
            ("I_NIST", "National Institute of Standards and Technology", "05xpvk416", "US"),
            ("I_CALTECH", "California Institute of Technology", "05dxps055", "US"),
            ("I_DELFT", "Delft University of Technology", "02e2c7k09", "NL"),
            ("I_CUB", "University of Colorado Boulder", "02ttsq026", "US"),
        ],
    )
    conn.executemany(
        "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) VALUES (?, ?, ?, ?)",
        [
            ("P1", "A_KUHNE", "A_KUHNE", "I_MIT"),
            ("P1", "A_PLO", "A_PLO", "I_NIST"),
            ("P1", "A_MUL", "A_MUL", "I_CALTECH"),
            ("P1", "A_VOGEL", "A_VOGEL", "I_DELFT"),
            ("P2", "A_KUHNE", "A_KUHNE", "I_CUB"),
            ("P1", "A_SAT00", "A_SAT00", "I_MIT"),
            ("P2", "A_SAT00", "A_SAT00", "I_MIT"),
            *((f"P2", f"A_SAT{i:02d}", f"A_SAT{i:02d}", "I_CUB") for i in range(1, 12)),
        ],
    )
    conn.commit()

ror_client.load_ror_dump_records([
    {"id": "https://ror.org/042nb2s44", "status": "active",
     "names": [{"value": "Massachusetts Institute of Technology", "types": ["ror_display"]},
               {"value": "MIT", "types": ["acronym"]}]},
    {"id": "https://ror.org/05xpvk416", "status": "active",
     "names": [{"value": "National Institute of Standards and Technology", "types": ["ror_display"]},
               {"value": "NIST", "types": ["acronym"]}]},
    {"id": "https://ror.org/05dxps055", "status": "active",
     "names": [{"value": "California Institute of Technology", "types": ["ror_display"]},
               {"value": "Caltech", "types": ["alias"]}]},
    {"id": "https://ror.org/02e2c7k09", "status": "active",
     "names": [{"value": "Delft University of Technology", "types": ["ror_display"]},
               {"value": "TU Delft", "types": ["alias"]}]},
    {"id": "https://ror.org/02ttsq026", "status": "active",
     "names": [{"value": "University of Colorado Boulder", "types": ["ror_display"]},
               {"value": "CU-Boulder", "types": ["alias"]}]},
], source="test")

test_credit.build().close()
shutil.copy(SERVE_TMP_PATH, sys.argv[1])
`;

const venvPython = path.join(repoRoot, '.venv', 'bin', 'python3');
const python = process.env.PYTHON || (fs.existsSync(venvPython) ? venvPython : 'python3');
execFileSync(python, ['-c', buildScript, serveDbPath], {
  cwd: repoRoot,
  env: { ...process.env, PYTHONPATH: repoRoot, LOCATION_MAPPING_PATH: locationMappingPath },
  stdio: 'pipe',
});

process.env.DB_PATH = serveDbPath;
after(async () => {
  const { closeDb } = await import('../../server/services/db');
  closeDb();
  fs.rmSync(tempDir, { recursive: true, force: true });
});

test('diacritic and umlaut-digraph researcher search matches across summary and facts paths', async () => {
  const lists = await import('../../server/services/entryLists');
  const { readListFilters } = await import('../../server/services/listFilters');

  const cases: Array<[string, string]> = [
    ['Kuhne', 'A_KUHNE'],
    ['Kuehne', 'A_KUHNE'],
    ['Kühne', 'A_KUHNE'],
    ['Plonski', 'A_PLO'],
    ['Płoński', 'A_PLO'],
    ['Ploński', 'A_PLO'],
    ['Muller', 'A_MUL'],
    ['Mueller', 'A_MUL'],
    ['Müller', 'A_MUL'],
    ['Jö', 'A_VOGEL'],
    ['Jorg Vogel', 'A_VOGEL'],
  ];

  for (const [search, expectedId] of cases) {
    const f = await readListFilters({ search });
    const summaryIds = lists.researcherPaths.summary(f).map(r => r.author_id);
    const factsIds = lists.researcherPaths.facts(f).map(r => r.author_id);
    assert.ok(summaryIds.includes(expectedId), `summary path missed ${expectedId} for ${JSON.stringify(search)}`);
    assert.ok(factsIds.includes(expectedId), `facts path missed ${expectedId} for ${JSON.stringify(search)}`);
  }
});

test('institution acronym and short-prefix alias search matches across summary and facts paths', async () => {
  const lists = await import('../../server/services/entryLists');
  const { readListFilters } = await import('../../server/services/listFilters');

  const cases: Array<[string, string]> = [
    ['MIT', 'I_MIT'],
    ['NIST', 'I_NIST'],
    ['Caltech', 'I_CALTECH'],
    ['TU Delft', 'I_DELFT'],
    ['CU Boulder', 'I_CUB'],
  ];

  for (const [search, expectedId] of cases) {
    const f = await readListFilters({ search });
    const summaryIds = lists.institutionPaths.summary(f).map(r => r.institution_id);
    const factsIds = lists.institutionPaths.facts(f).map(r => r.institution_id);
    assert.ok(summaryIds.includes(expectedId), `summary path missed ${expectedId} for ${JSON.stringify(search)}`);
    assert.ok(factsIds.includes(expectedId), `facts path missed ${expectedId} for ${JSON.stringify(search)}`);
  }
});

test('FTS5 researcher search returns all >=10 matches without truncation, ranks top match first, and handles malformed queries safely', async () => {
  const lists = await import('../../server/services/entryLists');
  const { readListFilters } = await import('../../server/services/listFilters');

  const broad = await readListFilters({ search: 'Satoshi', metric_mode: 'frac_count' });
  const summaryRows = lists.researcherPaths.summary(broad);
  const factsRows = lists.researcherPaths.facts(broad);
  assert.equal(summaryRows.length, 12);
  assert.equal(factsRows.length, 12);
  assert.equal(summaryRows[0]?.author_id, 'A_SAT00');
  assert.equal(factsRows[0]?.author_id, 'A_SAT00');

  for (const badSearch of ['"""', '""""', '*((AND OR NOT))"', '"unclosed NEAR/']) {
    const badFilter = await readListFilters({ search: badSearch });
    assert.deepEqual(lists.researcherPaths.summary(badFilter), []);
    assert.deepEqual(lists.researcherPaths.facts(badFilter), []);
    assert.deepEqual(lists.institutionPaths.summary(badFilter), []);
  }
});
