import * as fs from 'node:fs'
import * as path from 'node:path'
import { hash, fail, gitRaw, readJson, writeJson } from './filesystem'
import { capturePart, capturePartPaths, seedCommitPart, shadowGit, withSnapshotLock, type Part } from './git-snapshots'
import { treeEntries } from './git-content'
import type { CleanCommitInventory } from './collaboration-clean'
import { commitCheckout } from './commit-checkouts'
import { isPrivateWorkspacePart, pathsInRepository, validateRepositoryIdentity, type LocalRepository, type SyncFile, type SyncObjects, type SyncRepository } from './collaboration-store'

export interface GitScanMetrics {
  kind: 'git' | 'git-commit' | 'git-delta' | 'git-forced' | 'cached'; files_read: number; bytes_read: number; files_reused: number;
  paths_checked?: number; full_inventory?: boolean;
  cas_bytes_read: number; new_blobs: number; new_blob_bytes: number; elapsed_ms: number; forced_content_checks: number;
  timings?: Record<string, number>;
}

/** A disconnected interval is checked by Git against the retained private index. */
export function disconnectedChanges(repo: LocalRepository, snapshot: SyncRepository, part: Part) {
  const worktree = '--work-tree=' + repo.local_worktree_path
  let changed = shadowGit(part.git_dir, [worktree, 'diff-files', '--name-only', '-z']).toString().split('\0').filter(Boolean)
  if (changed.length) {
    // Imported blobs have no stat cache yet. Porcelain diff filters these false
    // positives without writing either index; check links before it reads.
    captureAllowlist(repo, changed, snapshot.files)
    changed = shadowGit(part.git_dir, ['--no-optional-locks', worktree, '-c', 'diff.autoRefreshIndex=true', 'diff', '--name-only', '-z',
      '--no-renames', '--no-ext-diff', '--no-textconv']).toString().split('\0').filter(Boolean)
  }
  const known = new Set(snapshot.files.map(file => file.path))
  const added = gitRaw(repo.local_worktree_path, ['ls-files', '--others', '--exclude-standard', '-z']).toString().split('\0').filter(name => name && !known.has(name)
    && !name.split('/').some(part => isPrivateWorkspacePart(part) || /^\.env(?:\.|$)/.test(part)))
  return new Set([...changed, ...added])
}

/** Reuse an existing task snapshot owner, including its lock, before creating one for SERVER tasks. */
function snapshotOwner(state: string, task: string, root: string) {
  const record = path.join(state, 'git-tasks', task + '.json')
  if (fs.existsSync(record)) {
    const saved = readJson(record)
    if (saved.task_root !== root) fail('SNAPSHOT_IDENTITY_CHANGED')
    return saved.object_store as string
  }
  let owner: string | undefined
  const snapshots = path.join(path.dirname(state), 'snapshots')
  if (fs.existsSync(snapshots)) for (const resource of fs.readdirSync(snapshots, { withFileTypes: true })) {
    if (!resource.isDirectory() || resource.isSymbolicLink()) continue
    const candidate = path.join(snapshots, resource.name, task + '_task'), shadows = path.join(candidate, 'shadow')
    if (!fs.existsSync(shadows)) continue
    if (fs.readdirSync(shadows).some(name => {
      const identity = path.join(shadows, name, 'owner.json')
      return fs.existsSync(identity) && readJson(identity).root === root
    })) { owner = candidate; break }
  }
  owner ??= path.join(state, 'snapshots', task + '_task')
  writeJson(record, { version: 1, task_root: root, object_store: owner })
  return owner
}

/** A Git-provided allowlist is checked for links, never used to maintain a custom stat cache. */
export function captureAllowlist(repo: LocalRepository, paths?: string[], known?: SyncFile[], inspectLeaves = true) {
  if (known) validateRepositoryIdentity(repo)
  const listed = known ? { names: paths!, modes: new Map(known.map(file => [file.path, file.mode])) } : pathsInRepository(repo, paths)
  const existing: string[] = [], checked = new Set<string>(), stats = new Map<string, fs.Stats>()
  for (const name of listed.names) {
    let directory = path.dirname(path.join(repo.local_worktree_path, name))
    while (directory !== repo.local_worktree_path && !checked.has(directory)) {
      try { if (fs.lstatSync(directory).isSymbolicLink()) fail('COLLABORATION_SYMLINK_UNSUPPORTED') }
      catch (error: any) { if (!['ENOENT', 'ENOTDIR'].includes(error.code)) throw error }
      checked.add(directory); directory = path.dirname(directory)
    }
    if (!inspectLeaves) { existing.push(name); continue }
    try {
      const stat = fs.lstatSync(path.join(repo.local_worktree_path, name))
      if (stat.isSymbolicLink()) fail('COLLABORATION_SYMLINK_UNSUPPORTED')
      if (stat.isFile()) { existing.push(name); stats.set(name, stat) }
      else if (!stat.isDirectory()) fail('COLLABORATION_UNSUPPORTED_FILE')
    } catch (error: any) { if (!['ENOENT', 'ENOTDIR'].includes(error.code)) throw error }
  }
  return { names: existing, modes: listed.modes, stats }
}

type CaptureTask = { task_id: string; task_root: string; large_manifest?: boolean }

function captureLocation(repo: LocalRepository, objects: SyncObjects, task: CaptureTask) {
  const mapped = repo.directory_mode === 'MAPPED'
  const owner = snapshotOwner(objects.state, task.task_id + (mapped ? '-mapped' : ''), task.task_root)
  const captureRoot = mapped ? repo.local_worktree_path : task.task_root
  // A released task may be mapped to another clone. Keep each directory's
  // private index and retained trees separate; never reuse an index owned by
  // the previous clone or discard its recovery data.
  const captureStore = mapped ? path.join(owner, 'mapped', hash(JSON.stringify([repo.task_repository_id, captureRoot, repo.base_commit_sha])).slice(0, 24)) : owner
  return { owner, captureRoot, captureStore, relative: mapped ? '.' : repo.rel_path,
    ref: 'refs/workspace/collaboration/current/' + hash(repo.task_repository_id) }
}

function repositorySnapshot(repo: LocalRepository, files: SyncFile[]): SyncRepository {
  const { task_repository_id, repository_id, repo_url, repo_slug, rel_path, branch_name, base_commit_sha } = repo
  return { task_repository_id, repository_id, repo_url, repo_slug, rel_path, branch_name, base_commit_sha, files }
}

function retainPart(owner: string, taskRoot: string, repositoryId: string, part: Part) {
  writeJson(path.join(owner, 'collaboration', repositoryId + '.json'), { version: 1, task_root: taskRoot, ...part,
    ref: 'refs/workspace/collaboration/trees/' + part.tree })
}

export function captureCommitForCollaboration(repo: LocalRepository, objects: SyncObjects, task: CaptureTask, clean: CleanCommitInventory) {
  const started = performance.now()
  const {owner, captureRoot, captureStore, ref} = captureLocation(repo, objects, task)
  return withSnapshotLock(owner, () => {
    const checkout = commitCheckout(repo, clean, objects)
    const total = checkout.files.length
    if (total > 100_000 || !task.large_manifest && checkout.bytes > 512 * 1024 * 1024) fail('COLLABORATION_SNAPSHOT_LIMIT')
    const part = seedCommitPart(captureRoot, captureStore, ref, checkout.seed)
    retainPart(owner, task.task_root, repo.task_repository_id, part)
    const snapshot = repositorySnapshot(repo, checkout.files)
    const metrics: GitScanMetrics = {
      kind: 'git-commit', paths_checked: total, full_inventory: !checkout.hit,
      files_read: checkout.newBlobs, bytes_read: checkout.newBytes, files_reused: total - checkout.newBlobs, cas_bytes_read: 0,
      new_blobs: checkout.newBlobs, new_blob_bytes: checkout.newBytes, forced_content_checks: 0,
      elapsed_ms: performance.now() - started, timings: {...clean.timings, retain_ms: checkout.retainMs, fingerprints_ms: checkout.identitiesMs},
    }
    return {snapshot, metrics, part}
  })
}

export function captureCollaborationGit(repo: LocalRepository, objects: SyncObjects, task: CaptureTask, verifyRaw = false,
  changedPaths?: ReadonlySet<string>, previous?: { snapshot: SyncRepository; part: Part }) {
  const started = performance.now()
  const {owner, captureRoot, captureStore, relative, ref} = captureLocation(repo, objects, task)
  const forced = verifyRaw && process.platform === 'win32'
  return withSnapshotLock(owner, () => {
    const scope = previous && changedPaths ? [...changedPaths] : undefined
    const known = new Set(previous?.snapshot.files.map(file => file.path))
    const first = captureAllowlist(repo, scope, process.platform === 'win32' && scope?.every(name => known.has(name)) ? previous?.snapshot.files : undefined)
    // One immutable cut. Edits after this tree belong to the next input.
    const affected = (name: string) => scope?.some(prefix => name === prefix || name.startsWith(prefix + '/'))
    const removed = previous?.snapshot.files.filter(file => affected(file.path)).map(file => file.path) ?? []
    const existing = new Set(first.names)
    let imported = { new_blobs: 0, new_blob_bytes: 0 }
    const part = previous ? capturePartPaths(captureRoot, previous.part, first.names, removed.filter(name => !existing.has(name)), { modes: first.modes, rejectLinks: true }, false)
      : capturePart(captureRoot, captureStore, relative, repo.local_worktree_path, first.names, ref,
      { modes: first.modes, stats: first.stats, rejectLinks: true, forceContent: forced, changedPaths,
        onBlobs: blobs => { imported = objects.git.rememberCaptured(blobs) } })
    const entries = treeEntries(part.git_dir, part.tree, scope)
    if (entries.length > 100_000 || !task.large_manifest && entries.reduce((total, entry) => total + entry.size, 0) > 512 * 1024 * 1024) fail('COLLABORATION_SNAPSHOT_LIMIT')
    shadowGit(part.git_dir, ['update-ref', '--stdin'], Buffer.from(
      `update ${part.ref} ${part.tree}\nupdate refs/workspace/collaboration/trees/${part.tree} ${part.tree}\n`))
    objects.git.preferStore(part.git_dir)
    const registered = objects.git.registerTree(entries)
    registered.new_blobs += imported.new_blobs; registered.new_blob_bytes += imported.new_blob_bytes
    const files = new Map(previous?.snapshot.files.map(file => [file.path, file]))
    for (const name of removed) files.delete(name)
    for (const file of registered.files as SyncFile[]) files.set(file.path, file)
    const folded = new Set<string>()
    for (const name of files.keys()) { const key = name.toLowerCase(); if (folded.has(key)) fail('COLLABORATION_CASE_COLLISION'); folded.add(key) }
    if (files.size > 100_000 || !task.large_manifest && [...files.values()].reduce((sum, file) => sum + file.size, 0) > 512 * 1024 * 1024) fail('COLLABORATION_SNAPSHOT_LIMIT')
    const snapshot = repositorySnapshot(repo, [...files.values()])
    const metrics: GitScanMetrics = { kind: previous ? 'git-delta' : forced ? 'git-forced' : 'git', paths_checked: first.names.length, full_inventory: !previous, files_read: registered.new_blobs, bytes_read: registered.new_blob_bytes,
      files_reused: entries.length - registered.new_blobs, cas_bytes_read: 0, new_blobs: registered.new_blobs,
      new_blob_bytes: registered.new_blob_bytes, forced_content_checks: forced ? 1 : 0, elapsed_ms: performance.now() - started }
    retainPart(owner, task.task_root, repo.task_repository_id, part)
    return { snapshot, metrics, part }
  })
}
