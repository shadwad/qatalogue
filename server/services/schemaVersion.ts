/** The serve.db layout this server reads (performance_summary_meta.schema_version, written by
 * pipeline/scripts/build_performance_summary.py: SCHEMA_VERSION); raise both together. A file with another version is
 * refused (server/services/db.ts). In a module of its own so that tests can build a database of this version without
 * loading db.ts, which reads DB_PATH when it loads. */
export const SCHEMA_VERSION = 3;
