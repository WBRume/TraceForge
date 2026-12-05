import * as fs from 'node:fs'
import * as path from 'node:path'
import { gitAsync, hash } from './filesystem'
import { isPrivateWorkspacePart, syncPath, type LocalRepository, type SyncFile } from './collaboration-store'
import { readCheckoutMetadata } from './checkout-metadata'

/** Match the wire digest's Unicode code point ordering. */
export function checkoutFilesDigest(files: SyncFile[]) {
  const rows = files.map(file => ({
    file, key: Buffer.from(file.path),
  })).sort((left, right) => Buffer.compare(left.key, right.key))
  return hash(JSON.stringify(rows.map(({file}) => [file.path, file.sha256, file.content_sha256, file.size, file.mode])))
}

/** Plan reuse of the checked-out Git index after mapping and watcher checks. */
export async function cleanCommitInventory(repo: LocalRepository): Promise<CleanCommitInventory | undefined> {
  const started = performance.now()
  const root = repo.local_worktree_path
  const [configData, indexData] = await Promise.all([
    gitAsync(root, ['config', '--get-regexp', '^core\\.(autocrlf|eol|ignorestat|sparsecheckout|trustctime)$'], {}, undefined, true),
    gitAsync(root, ['ls-files', '--stage', '-v', '-z']),
  ])
  const commandsMs = performance.now() - started
  const rawConfig = configData.toString()
  // Git returns system, global, repository and worktree settings in order.
  const config = new Map(rawConfig.trimEnd().split(/\r?\n/).map(row => row.toLowerCase().split(/\s+/, 2) as [string, string]))
  const enabled = (name: string) => config.has(name) && ['', 'true', 'yes', 'on', '1'].includes(config.get(name) ?? '')
  if (['core.autocrlf', 'core.ignorestat', 'core.sparsecheckout'].some(enabled) || config.get('core.autocrlf') === 'input'
    || ['false', 'no', 'off', '0'].includes(config.get('core.trustctime') ?? '') || config.get('core.eol') === 'crlf') return
  const modes = new Map<string, string>(), names: string[] = []
  const oids = new Map<string, string>(), tracked: string[] = []
  const rows = indexData.toString().split('\0').filter(Boolean)
  const parents = new Set<string>(), folded = new Set<string>()
  for (const row of rows) {
    const item = /^H (100644|100755) ([a-f0-9]{40}|[a-f0-9]{64}) 0\t([\s\S]+)$/.exec(row)
    if (!item) return
    const [, mode, oid, name] = item
    tracked.push(name)
    if (name.split('/').some(isPrivateWorkspacePart)) continue
    syncPath(name)
    const key = name.toLowerCase()
    if (folded.has(key)) return
    folded.add(key)
    const full = path.join(root, name)
    for (let parent = path.dirname(full); parent !== root && !parents.has(parent); parent = path.dirname(parent)) {
      if (!fs.lstatSync(parent).isDirectory()) return
      parents.add(parent)
    }
    modes.set(name, mode); oids.set(name, oid); names.push(name)
  }
  const attributes = gitAsync(root, ['check-attr', '-z', '--stdin', 'filter', 'ident', 'working-tree-encoding', 'text', 'eol'], {},
    Buffer.from(names.join('\0') + (names.length ? '\0' : '')))
  const enumerated = performance.now()
  const [stats, rawAttributes] = await Promise.all([readCheckoutMetadata(root, names), attributes])
  const attrs = rawAttributes.toString().split('\0')
  for (let offset = 2; offset < attrs.length; offset += 3) if (!['unspecified', 'unset'].includes(attrs[offset])) return
  return { names, modes, stats, oids, tracked,
    timings: { git_ms: commandsMs, paths_ms: enumerated - started - commandsMs, proof_ms: performance.now() - enumerated } }
}

export interface CleanCommitInventory {
  names: string[]
  modes: Map<string, string>
  stats: Map<string, {size: number}>
  oids: ReadonlyMap<string, string>
  tracked: string[]
  timings: Record<string, number>
}

