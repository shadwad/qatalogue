/**
 * Imported first by every test that loads server code or builds a served database through the pipeline. Location names
 * are generated from the data (`make locations`), so a fresh clone has none. This writes the name and region of every
 * location to a scratch folder, in the two places the code reads them:
 *   - location_mapping.json (LOCATION_MAPPING_PATH), which the pipeline's build steps read into serve.db;
 *   - a serve.db holding only location_dimension (DB_PATH), where the server reads location names. A test that builds its
 *     own database sets DB_PATH to it after this import, before it loads server code.
 * So tests need no build and touch no file of the project.
 */
import Database from 'better-sqlite3';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { SCHEMA_VERSION } from '../../server/services/schemaVersion';
import { allLocations } from '../../shared/locationNames';

const dir = mkdtempSync(path.join(os.tmpdir(), 'qatalogue-locations-'));
process.on('exit', () => rmSync(dir, { recursive: true, force: true }));
const locations = allLocations();

const file = path.join(dir, 'location_mapping.json');
writeFileSync(file, JSON.stringify(locations));
process.env.LOCATION_MAPPING_PATH = file;
export const locationMappingPath = file;

const serveDb = path.join(dir, 'serve.db');
const db = new Database(serveDb);
db.exec(`CREATE TABLE performance_summary_meta (schema_version INTEGER NOT NULL);
         CREATE TABLE location_dimension (location_code TEXT PRIMARY KEY, name TEXT NOT NULL, region TEXT);`);
db.prepare('INSERT INTO performance_summary_meta VALUES (?)').run(SCHEMA_VERSION);
const insert = db.prepare('INSERT INTO location_dimension VALUES (?, ?, ?)');
db.transaction(() => {
  for (const [code, { name, region }] of Object.entries(locations)) insert.run(code, name, region);
})();
db.close();
process.env.DB_PATH = serveDb;
