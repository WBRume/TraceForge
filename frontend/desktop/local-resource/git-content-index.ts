import * as fs from 'node:fs'
import * as path from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import { fail, readJson } from './filesystem'
import type { GitRecord } from './git-content'

export type GitContentIdentity = Pick<GitRecord, 'oid' | 'size' | 'content'> & { sha256: string }
type Row = GitRecord & { sha256: string }

/** Content identity survives the task-specific locations that can supply it. */
export class GitContentIndex {
  private opened?: ReturnType<GitContentIndex['open']>
  private initialized = false
  private readonly state: string

  constructor(state: string) { this.state = state }

  private open(db: DatabaseSync) {
    db.exec('PRAGMA busy_timeout=5000; PRAGMA foreign_keys=ON;')
    if (!this.initialized) db.exec(`PRAGMA journal_mode=WAL;
      CREATE TABLE IF NOT EXISTS identities (oid TEXT PRIMARY KEY, sha256 TEXT NOT NULL, size INTEGER NOT NULL, content TEXT NOT NULL);
      CREATE INDEX IF NOT EXISTS identities_digest ON identities(sha256);
      CREATE TABLE IF NOT EXISTS locations (oid TEXT REFERENCES identities(oid), git_dir TEXT, PRIMARY KEY (oid, git_dir));
      CREATE TABLE IF NOT EXISTS commit_locations (prefix TEXT, git_dir TEXT, oids TEXT NOT NULL, PRIMARY KEY (prefix, git_dir));
      CREATE TABLE IF NOT EXISTS migrations (name TEXT PRIMARY KEY);`)
    return {
      db,
      byOid: db.prepare('SELECT oid, sha256, size, content FROM identities WHERE oid=?'),
      byOids: db.prepare('SELECT oid, sha256, size, content FROM json_each(?) JOIN identities ON oid=value'),
      byDigest: db.prepare('SELECT git_dir, oid, size, content FROM identities JOIN locations USING (oid) WHERE sha256=? ORDER BY locations.rowid DESC'),
      commitsByDigest: db.prepare(`SELECT git_dir, oid, size, content FROM identities JOIN commit_locations
        ON prefix=substr(oid, 1, 2) AND instr(oids, char(10) || oid || char(10)) > 0 WHERE sha256=?`),
      insertIdentities: db.prepare(`INSERT OR IGNORE INTO identities
        SELECT value->>0, value->>1, value->>2, value->>3 FROM json_each(?)`),
      conflictingIdentity: db.prepare(`SELECT 1 FROM json_each(?) JOIN identities ON oid=value->>0
        WHERE (sha256, size, content) IS NOT (value->>1, value->>2, value->>3) LIMIT 1`),
      insertLocations: db.prepare('INSERT OR IGNORE INTO locations SELECT value, ?2 FROM json_each(?1)'),
      insertCommitLocations: db.prepare(`INSERT OR IGNORE INTO commit_locations
        SELECT key, ?2, value FROM json_each(?1)`),
    }
  }

  use<T>(operation: () => T): T {
    if (this.opened) return operation()
    fs.mkdirSync(this.state, { recursive: true })
    const file = path.join(this.state, 'git-content.sqlite3')
    if (!fs.existsSync(file)) this.initialized = false
    const db = new DatabaseSync(file)
    try {
      this.opened = this.open(db)
      if (!this.initialized) this.migrate(this.state)
      this.initialized = true
      return operation()
    } finally {
      this.opened = undefined
      db.close()
    }
  }

  identity(oid: string): GitContentIdentity | undefined {
    return this.use(() => this.opened!.byOid.get(oid) as GitContentIdentity | undefined)
  }

  identities(oids: Iterable<string>): Map<string, GitContentIdentity> {
    return this.use(() => {
      const rows = this.opened!.byOids.all(JSON.stringify([...oids])) as unknown as GitContentIdentity[]
      return new Map(rows.map(row => [row.oid, row]))
    })
  }

  locations(digest: string): GitRecord[] {
    return this.use(() => [
      ...this.opened!.commitsByDigest.all(digest), ...this.opened!.byDigest.all(digest),
    ] as unknown as GitRecord[])
  }

  register(entries: Iterable<Row>) {
    this.use(() => this.transaction(() => this.insert(entries)))
  }

  registerTree(directory: string, oids: Iterable<string>, newIdentities: Iterable<GitContentIdentity>, immutable = false) {
    this.use(() => this.transaction(() => {
      this.insertIdentities(newIdentities)
      if (immutable) {
        const buckets: Record<string, string> = {}
        for (const oid of oids) {
          const prefix = oid.slice(0, 2)
          buckets[prefix] = (buckets[prefix] ?? '\n') + oid + '\n'
        }
        this.opened!.insertCommitLocations.run(JSON.stringify(buckets), directory)
        return
      }
      this.opened!.insertLocations.run(JSON.stringify([...oids]), directory)
    }))
  }

  private insertIdentities(entries: Iterable<GitContentIdentity>) {
    const rows = [...entries].map(({oid, sha256, size, content}) => [oid, sha256, size, content])
    if (!rows.length) return
    const payload = JSON.stringify(rows)
    this.opened!.insertIdentities.run(payload)
    if (this.opened!.conflictingIdentity.get(payload)) fail('CORRUPT_LOCAL_CONTENT_OBJECT')
  }

  private insert(entries: Iterable<Row>) {
    const rows = [...entries]
    this.insertIdentities(rows)
    const groups = new Map<string, string[]>()
    for (const {oid, git_dir} of rows) {
      const ids = groups.get(git_dir)
      if (ids) ids.push(oid)
      else groups.set(git_dir, [oid])
    }
    for (const [directory, oids] of groups) this.opened!.insertLocations.run(JSON.stringify(oids), directory)
  }

  private migrate(state: string) {
    const file = path.join(state, 'git-content.json')
    if (!fs.existsSync(file)) return
    const db = this.opened!.db
    const name = 'git-content.json', done = db.prepare('SELECT 1 FROM migrations WHERE name=?')
    if (done.get(name)) return
    this.transaction(() => {
      if (done.get(name)) return
      const saved = readJson<{ objects?: Record<string, GitRecord> }>(file)
      this.insert(Object.entries(saved.objects ?? {}).flatMap(([sha256, entry]) => entry.content ? [{ ...entry, sha256 }] : []))
      db.prepare('INSERT INTO migrations VALUES (?)').run(name)
    })
  }

  private transaction(write: () => void) {
    const db = this.opened!.db
    db.exec('BEGIN IMMEDIATE')
    try { write(); db.exec('COMMIT') }
    catch (error) { db.exec('ROLLBACK'); throw error }
  }
}
