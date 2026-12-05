import { afterEach, beforeEach, expect, vi, test } from 'vitest'
import * as fs from 'node:fs'
import * as path from 'node:path'
import { tmpdir } from 'node:os'
import { CollaborationRuntime } from '../collaboration'
import { durableJson } from '../collaboration-store'
import { contentHash } from '../content-identity'
import { git, hash, resolved } from '../filesystem'

vi.mock('node:fs', async () => ({ ...await vi.importActual<typeof import('node:fs')>('node:fs') }))

let root: string, runtime: CollaborationRuntime, repositories: any[], input: any
const head = (repo: any) => git(repo.local_path, 'rev-parse', 'HEAD')
const index = (repo: any) => fs.readFileSync(path.join(repo.local_path, '.git/index'))
beforeEach(() => {
  root = fs.mkdtempSync(path.join(tmpdir(), 'tf-mapped-'))
  repositories = ['api', 'web'].map((slug, i) => {
    const directory = path.join(root, 'user-repositories', slug); fs.mkdirSync(directory, { recursive: true })
    git(directory, 'init', '-b', i ? 'master' : 'main')
    git(directory, 'config', 'user.name', 'Test'); git(directory, 'config', 'user.email', 'test@example.com')
    git(directory, 'config', 'core.autocrlf', 'false'); git(directory, 'config', 'core.longpaths', 'true')
    git(directory, 'remote', 'add', 'origin', `https://example.invalid/${slug}.git`)
    fs.writeFileSync(path.join(directory, 'shared.txt'), slug + ':base\n')
    git(directory, 'add', '.'); git(directory, 'commit', '-m', 'base')
    return { task_repository_id: slug, repository_id: slug, repo_url: `https://example.invalid/${slug}.git`, repo_slug: slug,
      rel_path: slug, branch_name: i ? 'master' : 'main', base_commit_sha: git(directory, 'rev-parse', 'HEAD'), local_path: resolved(directory) }
  })
  runtime = new CollaborationRuntime(path.join(root, 'private'), () => [path.join(root, 'user-repositories')])
  input = { directory_mode: 'MAPPED', task_id: 'task', binding_id: 'binding', repositories,
    workspace_revision: 1, session_generation: 1, session_revision: 1, repository_set_digest: 'dual' }
}, 60_000)
afterEach(async () => { await runtime.close(); fs.rmSync(root, { recursive: true, force: true }) })

test('captures only on enable and reuses the immutable commit cut across tasks', async () => {
  const indexes = repositories.map(index), heads = repositories.map(head)
  expect((await runtime.executeAsync('inspect_mappings', input)).ready).toBe(true)
  expect(fs.existsSync(path.join(root, 'private/commit-checkouts'))).toBe(false)
  expect((await runtime.executeAsync('stage_mappings', input)).ready).toBe(true)
  expect(fs.existsSync(path.join(root, 'private/bindings/task.json'))).toBe(false)
  const prepared = await runtime.executeAsync('prepare', input)
  expect(prepared.state).toBe('PREPARED')
  runtime.execute('release', {task_id: 'task', binding_id: 'binding'})
  const second = await runtime.executeAsync('prepare', {...input, task_id: 'other', binding_id: 'other-binding'})
  expect(second.initial_capture.scans.every((scan: any) => scan.kind === 'git-commit' && !scan.full_inventory && scan.files_read === 0)).toBe(true)
  expect(repositories.map(head)).toEqual(heads)
  repositories.forEach((repo, i) => expect(index(repo)).toEqual(indexes[i]))
  expect(second.baseline.repositories.map((repo: any) => repo.files[0].sha256)).toEqual([hash('api:base\n'), hash('web:base\n')])
}, 60_000)

test('refuses assume-unchanged edits without a raw first-connect path', async () => {
  const repo = repositories[0], file = path.join(repo.local_path, 'shared.txt')
  git(repo.local_path, 'update-index', '--assume-unchanged', 'shared.txt')
  const originalIndex = index(repo), before = fs.statSync(file)
  fs.writeFileSync(file, 'api:edit\n'); fs.utimesSync(file, before.atime, before.mtime)
  await expect(runtime.executeAsync('prepare', input)).rejects.toThrow('COLLABORATION_COMMIT_CHECKOUT_REQUIRED')
  expect(fs.existsSync(path.join(root, 'private/bindings/task.json'))).toBe(false)
  expect(index(repo)).toEqual(originalIndex)
}, 60_000)

test('retains commit blobs independently of the mapped Git object directory', async () => {
  const repo = repositories[0]
  const prepared = await runtime.executeAsync('prepare', input)
  const digest = prepared.baseline.repositories[0].files[0].sha256
  fs.renameSync(path.join(repo.local_path, '.git/objects'), path.join(repo.local_path, '.git/parked-objects'))
  fs.mkdirSync(path.join(repo.local_path, '.git/objects'))
  expect(runtime.objects.get(digest).toString()).toBe('api:base\n')
}, 60_000)

test('canceling a staged checkout leaves the repositories untouched and creates no binding', async () => {
  const source = fs.readFileSync(path.join(repositories[0].local_path, 'shared.txt'))
  expect((await runtime.executeAsync('stage_mappings', input)).ready).toBe(true)
  await runtime.executeAsync('cancel_checkout', {task_id: 'task'})
  expect(fs.existsSync(path.join(root, 'private/bindings/task.json'))).toBe(false)
  expect(fs.readFileSync(path.join(repositories[0].local_path, 'shared.txt'))).toEqual(source)
}, 60_000)

test('rejects a restored-mtime edit during the checkout fence before committing a binding', async () => {
  const repo = repositories[0], file = path.join(repo.local_path, 'shared.txt'), before = fs.statSync(file)
  const originalIndex = index(repo), flush = runtime.index.flush.bind(runtime.index)
  const hook = vi.spyOn(runtime.index, 'flush').mockImplementationOnce(async task => {
    fs.writeFileSync(file, 'api:edit\n'); fs.utimesSync(file, before.atime, before.mtime)
    await flush(task)
  })
  try { await expect(runtime.executeAsync('prepare', input)).rejects.toThrow('SNAPSHOT_FILE_CHANGED_DURING_CAPTURE') }
  finally { hook.mockRestore() }
  expect(fs.existsSync(path.join(root, 'private/bindings/task.json'))).toBe(false)
  expect(index(repo)).toEqual(originalIndex)
}, 60_000)

test('occupancy checks observe atomic binding replacements from another process', async () => {
  await runtime.executeAsync('prepare', input)
  runtime.execute('suspend', {task_id: 'task', binding_id: 'binding'})
  const file = path.join(root, 'private/bindings/task.json'), saved = JSON.parse(fs.readFileSync(file, 'utf8'))
  durableJson(file, {...saved, released: false, suspended: false})
  const other = {...input, task_id: 'other', binding_id: 'other-binding'}
  await expect(runtime.executeAsync('prepare', other)).rejects.toThrow('COLLABORATION_DIRECTORY_IN_USE')
  durableJson(file, saved)
  expect((await runtime.executeAsync('prepare', other)).state).toBe('PREPARED')
}, 60_000)
test('a released dual-repository task can move to new clean clones and retain the old files and snapshots', async () => {
  const first = await runtime.executeAsync('prepare', input)
  runtime.execute('release', { task_id: 'task', binding_id: 'binding' })
  const oldRoots = repositories.map(repo => repo.local_path)
  const remapped = repositories.map(repo => {
    const target = path.join(root, 'user-repositories', repo.repo_slug + '-second')
    git(root, 'clone', '--no-hardlinks', '--config', 'core.autocrlf=false', repo.local_path, target)
    git(target, 'remote', 'set-url', 'origin', repo.repo_url)
    return { ...repo, local_path: resolved(target) }
  })
  fs.writeFileSync(path.join(oldRoots[0], 'shared.txt'), 'retained old human change\n')
  const next = await runtime.executeAsync('prepare', { ...input, binding_id: 'binding2', previous_binding_id: 'binding', repositories: remapped })
  expect(next.repositories.map((repo: any) => repo.local_worktree_path)).toEqual(remapped.map(repo => repo.local_path))
  expect(next.baseline.repositories.map((repo: any) => repo.files)).toEqual(first.baseline.repositories.map((repo: any) => repo.files))
  expect(fs.readFileSync(path.join(oldRoots[0], 'shared.txt'), 'utf8')).toBe('retained old human change\n')
  const archived = fs.readdirSync(path.join(root, 'private', 'previous-bindings'))
  expect(archived).toHaveLength(1)
  runtime.close()
  runtime = new CollaborationRuntime(path.join(root, 'private'), () => [path.join(root, 'user-repositories')])
  const reopened = await runtime.executeAsync('status', { task_id: 'task' })
  expect(reopened.local_changes).toHaveLength(0)
  expect(reopened.repositories.map((repo: any) => repo.local_worktree_path)).toEqual(remapped.map(repo => repo.local_path))
}, 120_000)

test('checks every repository and refuses HEAD mismatch and dirty files before any binding or checkout', async () => {
  const [api, web] = repositories, originalHeads = repositories.map(head), originalIndexes = repositories.map(index)
  fs.writeFileSync(path.join(api.local_path, 'shared.txt'), 'local edit')
  input.repositories[1] = { ...web, base_commit_sha: 'f'.repeat(40) }
  const inspected = await runtime.executeAsync('inspect_mappings', input)
  expect(inspected.ready).toBe(false)
  expect(inspected.checks[0].errors).toContain('WORKTREE_DIRTY')
  expect(inspected.checks[1].errors).toContain('HEAD_MISMATCH')
  await expect(runtime.executeAsync('prepare', input)).rejects.toThrow('COLLABORATION_MAPPING_CHECK_FAILED')
  expect(fs.existsSync(path.join(root, 'private/bindings/task.json'))).toBe(false)
  expect(repositories.map(head)).toEqual(originalHeads)
  repositories.forEach((repo, i) => expect(index(repo)).toEqual(originalIndexes[i]))
  expect(fs.readFileSync(path.join(api.local_path, 'shared.txt'), 'utf8')).toBe('local edit')
}, 60_000)

test('reconnect reuses both Git indexes and only reads paths changed while disconnected', async () => {
  const originalIndexes = repositories.map(index)
  const initial = await runtime.executeAsync('prepare', input)
  runtime.execute('suspend', { task_id: 'task', binding_id: 'binding' })
  const resumed = await runtime.executeAsync('prepare', input)
  expect(resumed.scan_metrics.every((scan: any) => scan.kind === 'cached' && scan.files_read === 0)).toBe(true)
  runtime.execute('suspend', { task_id: 'task', binding_id: 'binding' })
  fs.writeFileSync(path.join(repositories[0].local_path, 'shared.txt'), 'offline human edit\n')
  fs.writeFileSync(path.join(repositories[0].local_path, 'new.txt'), 'offline addition\n')
  fs.unlinkSync(path.join(repositories[1].local_path, 'shared.txt'))
  const changed = await runtime.executeAsync('prepare', input)
  expect(changed.baseline).toEqual(initial.baseline)
  expect(changed.local_changes).toHaveLength(3)
  expect(changed.scan_metrics.every((scan: any) => scan.full_inventory === false)).toBe(true)
  expect(changed.scan_metrics.reduce((sum: number, scan: any) => sum + scan.files_read, 0)).toBe(2)
  expect(changed.manifest.repositories[0].files.find((file: any) => file.path === 'shared.txt').sha256).toBe(hash('offline human edit\n'))
  expect(changed.manifest.repositories[1].files).toEqual([])
  repositories.forEach((repo, i) => expect(index(repo)).toEqual(originalIndexes[i]))
  // Windows may report parent directory changes after the resumed cut. A lost
  // watcher barrier must also fall back to Git's delta rather than an inventory.
  for (const record of (runtime.index as any).indexes.values()) {
    fs.mkdirSync(path.join(record.root, 'empty-directory'))
    record.changedPaths.add('empty-directory'); record.changedPaths.add('.git')
    record.dirty = true; record.gap = true
  }
  const checked = await runtime.executeAsync('status', { task_id: 'task' })
  expect(checked.scan_metrics.every((scan: any) => scan.kind === 'cached' && scan.files_read === 0)).toBe(true)
  expect(checked.local_changes).toHaveLength(3)
  runtime.execute('suspend', { task_id: 'task', binding_id: 'binding' })
  git(repositories[0].local_path, 'checkout', '-b', 'another-branch')
  await expect(runtime.executeAsync('prepare', input)).rejects.toThrow('COLLABORATION_REPOSITORY_IDENTITY_CHANGED')
}, 120_000)

test('rejects staged changes, untracked files and overlapping repository mappings', async () => {
  const api = repositories[0]
  git(api.local_path, 'config', 'status.showUntrackedFiles', 'no')
  fs.writeFileSync(path.join(api.local_path, 'new.txt'), 'untracked')
  expect((await runtime.executeAsync('inspect_mappings', input)).checks[0].errors).toContain('WORKTREE_DIRTY')
  git(api.local_path, 'add', 'new.txt')
  expect((await runtime.executeAsync('inspect_mappings', input)).checks[0].errors).toContain('WORKTREE_DIRTY')
  fs.rmSync(path.join(api.local_path, 'new.txt')); git(api.local_path, 'reset', '--', 'new.txt')
  const duplicate = { ...api, task_repository_id: 'other', rel_path: 'other' }
  expect((await runtime.executeAsync('inspect_mappings', { ...input, repositories: [api, duplicate] })).checks[1].errors).toContain('COLLABORATION_REPOSITORY_OVERLAP')
}, 60_000)

test('reserves mapped directories per task and releases them without cleaning user changes', async () => {
  await runtime.executeAsync('prepare', input)
  const another = { ...input, task_id: 'another', binding_id: 'another-binding' }
  await expect(runtime.executeAsync('prepare', another)).rejects.toThrow('COLLABORATION_DIRECTORY_IN_USE')
  fs.writeFileSync(path.join(repositories[0].local_path, 'shared.txt'), 'keep local edit')
  expect(runtime.execute('release', { task_id: 'task', binding_id: 'binding' }).managed_roots).toEqual([])
  await expect(runtime.executeAsync('prepare', another)).rejects.toThrow('COLLABORATION_MAPPING_CHECK_FAILED')
  expect(fs.readFileSync(path.join(repositories[0].local_path, 'shared.txt'), 'utf8')).toBe('keep local edit')
  fs.writeFileSync(path.join(repositories[0].local_path, 'shared.txt'), 'api:base\n')
  // A new desktop process has no previous binding ID in renderer memory.
  expect((await runtime.executeAsync('prepare', { ...input, binding_id: 're-enabled' })).directory_mode).toBe('MAPPED')
  runtime.execute('release', { task_id: 'task', binding_id: 're-enabled' })
  expect((await runtime.executeAsync('prepare', another)).directory_mode).toBe('MAPPED')
}, 120_000)

test('uses the mapped directories for dual delivery and selected recovery without changing HEAD, branch or user index', async () => {
  const originalHeads = repositories.map(head), originalIndexes = repositories.map(index)
  const prepared = await runtime.executeAsync('prepare', input)
  expect(prepared.directory_mode).toBe('MAPPED')
  expect(prepared.repositories.map((repo: any) => repo.local_worktree_path)).toEqual(repositories.map(repo => repo.local_path))
  repositories.forEach(repo => expect(git(repo.local_path, 'worktree', 'list', '--porcelain').match(/^worktree /gm)?.length).toBe(1))
  const initial = { ...prepared.manifest, source: 'INITIAL', snapshot_id: 'base' }
  await runtime.executeAsync('reconcile', { task_id: 'task', operation_id: 'initial', target: initial })
  const target = structuredClone(initial); target.snapshot_id = 'output'; target.workspace_revision = 2; target.source = 'AGENT_OUTPUT'
  target.session_turn_id = 'turn-1'; target.turn_index = 1
  for (const repo of target.repositories) {
    const raw = Buffer.from(repo.repo_slug + ':cloud\n')
    runtime.execute('cache_objects', { objects: [{ sha256: hash(raw), content: raw.toString('base64') }] })
    repo.files[0] = { ...repo.files[0], sha256: hash(raw), content_sha256: contentHash(raw), size: raw.length }
  }
  for (const repo of repositories) fs.writeFileSync(path.join(repo.local_path, 'shared.txt'), repo.repo_slug + ':human\n')
  let status = await runtime.executeAsync('reconcile', { task_id: 'task', operation_id: 'final', target })
  expect(status.conflicts).toHaveLength(2)
  expect(runtime.execute('suspend', { task_id: 'task', binding_id: 'binding' }).managed_roots).toEqual([])
  expect(() => runtime.execute('capture', { task_id: 'task' })).toThrow('binding released')
  const retained = runtime.execute('binding', { task_id: 'task' })
  expect(retained.conflicts).toEqual(status.conflicts)
  expect(retained.baseline).toEqual(initial)
  status = await runtime.executeAsync('prepare', input)
  expect(status.conflicts).toHaveLength(2)
  const first = status.conflicts.find((row: any) => row.task_repository_id === 'api')
  status = runtime.execute('restore', { task_id: 'task', operation_id: 'restore-api', conflict_set_id: status.conflict_set_id, selected: [first] })
  expect(status.conflicts).toHaveLength(1)
  expect(fs.readFileSync(path.join(repositories[0].local_path, 'shared.txt'), 'utf8')).toBe('api:cloud\n')
  expect(fs.readFileSync(path.join(repositories[1].local_path, 'shared.txt'), 'utf8')).toBe('web:human\n')
  const backups = runtime.execute('backups', { task_id: 'task' }).backups
  expect(backups).toHaveLength(1)
  expect(fs.readFileSync(backups[0].backup_path, 'utf8')).toBe('api:human\n')
  expect(backups[0].backup_path).toContain('.git')
  expect(backups[0].context).toMatchObject({ task_id: 'task', snapshot_id: 'output', workspace_revision: 2, session_turn_id: 'turn-1', turn_index: 1, kind: 'restore', repo_slug: 'api', branch_name: 'main' })
  expect(Number.isFinite(Date.parse(backups[0].created_at))).toBe(true)
  expect(repositories.map(head)).toEqual(originalHeads)
  repositories.forEach((repo, i) => expect(index(repo)).toEqual(originalIndexes[i]))
  const resumed = await runtime.executeAsync('prepare', input)
  expect(resumed.conflicts).toHaveLength(1) // Dirty files are allowed after this binding's initial gate.
  fs.writeFileSync(path.join(repositories[0].local_path, 'independent.txt'), 'independent')
  const next = await runtime.executeAsync('status', { task_id: 'task' })
  expect(next.local_changes.some((row: any) => row.path === 'independent.txt')).toBe(true)
  runtime.execute('restore', { task_id: 'task', operation_id: 'restore-web', conflict_set_id: next.conflict_set_id, selected: next.conflicts })
  const second = structuredClone(target); second.snapshot_id = 'output-2'; second.workspace_revision = 3; second.session_turn_id = 'turn-2'; second.turn_index = 2
  const raw = Buffer.from('api:second round\n')
  runtime.execute('cache_objects', { objects: [{ sha256: hash(raw), content: raw.toString('base64') }] })
  second.repositories[0].files[0] = { ...second.repositories[0].files[0], sha256: hash(raw), content_sha256: contentHash(raw), size: raw.length }
  await runtime.executeAsync('reconcile', { task_id: 'task', operation_id: 'receive-second', target: second })
  runtime.close()
  runtime = new CollaborationRuntime(path.join(root, 'private'), () => [path.join(root, 'user-repositories')])
  const history = runtime.execute('backups', { task_id: 'task' }).backups
  expect(history).toHaveLength(3)
  expect(history.find((row: any) => row.operation_id === 'restore-api')).toEqual(backups[0])
  expect(history.find((row: any) => row.operation_id === 'restore-web').context).toMatchObject({ snapshot_id: 'output', turn_index: 1, repo_slug: 'web' })
  expect(history.find((row: any) => row.operation_id === 'receive-second').context).toMatchObject({ snapshot_id: 'output-2', turn_index: 2, kind: 'receive' })
  // Older receipts cannot inherit the new round from the current binding.
  const receiptPath = path.join(root, 'private', 'operations', 'restore-api', hash('api:shared.txt') + '.json')
  const legacy = JSON.parse(fs.readFileSync(receiptPath, 'utf8')); delete legacy.context; delete legacy.created_at
  fs.writeFileSync(receiptPath, JSON.stringify(legacy))
  expect(runtime.execute('backups', { task_id: 'task' }).backups.find((row: any) => row.operation_id === 'restore-api').context).toBeUndefined()
}, 120_000)

test('initialization resets both mapped clones without backups and fences old captures after restart', async () => {
  const first = await runtime.executeAsync('prepare', input)
  const stamps = repositories.map(repo => fs.statSync(path.join(repo.local_path, 'shared.txt'), { bigint: true }).mtimeNs)
  const gitDirs = repositories.map(repo => fs.statSync(path.join(repo.local_path, '.git'), { bigint: true }).ino)
  for (const repo of repositories) {
    fs.appendFileSync(path.join(repo.local_path, '.git/info/exclude'), '\noutput/\n')
    fs.mkdirSync(path.join(repo.local_path, 'output')); fs.writeFileSync(path.join(repo.local_path, 'output/build.bin'), 'discard')
    fs.writeFileSync(path.join(repo.local_path, 'generated.txt'), 'discard')
  }
  runtime.execute('capture', { task_id: 'task', operation_id: 'old-input', include_objects: false })
  const command = { task_id: 'task', operation_id: 'initialization', binding_id: 'new-binding', previous_binding_id: 'binding',
    session_generation: 2, session_revision: 2, repositories: repositories.map(repo => ({ task_repository_id: repo.task_repository_id, target: repo.base_commit_sha, url: repo.repo_url })) }
  // A real Git lock interrupts the second reset after the first has completed.
  fs.writeFileSync(path.join(repositories[1].local_path, '.git/index.lock'), 'fault')
  expect(() => runtime.execute('initialize', command)).toThrow()
  expect(fs.existsSync(path.join(repositories[0].local_path, 'generated.txt'))).toBe(false)
  expect(fs.existsSync(path.join(repositories[1].local_path, 'generated.txt'))).toBe(true)
  expect(() => runtime.execute('capture', { task_id: 'task' })).toThrow('COLLABORATION_INITIALIZATION_PENDING')
  fs.unlinkSync(path.join(repositories[1].local_path, '.git/index.lock'))
  runtime.close(); runtime = new CollaborationRuntime(path.join(root, 'private'), () => [path.join(root, 'user-repositories')])
  const receipt = runtime.execute('initialize', command)
  expect(receipt.repositories).toHaveLength(2)
  expect(receipt.repositories.every((repo: any) => repo.clean)).toBe(true)
  for (const [i, repo] of repositories.entries()) {
    expect(git(repo.local_path, 'status', '--porcelain', '--ignored')).toBe('')
    expect(fs.statSync(path.join(repo.local_path, 'shared.txt'), { bigint: true }).mtimeNs).toBe(stamps[i])
    expect(fs.statSync(path.join(repo.local_path, '.git'), { bigint: true }).ino).toBe(gitDirs[i])
    expect(fs.existsSync(path.join(repo.local_path, '.git/.workspace-sync'))).toBe(false)
  }
  expect(fs.existsSync(path.join(root, 'private/previous-bindings'))).toBe(false)
  expect(() => runtime.execute('capture', { task_id: 'task', operation_id: 'old-input', include_objects: false })).toThrow('COLLABORATION_CAPTURE_IDENTITY_CHANGED')
  expect(() => runtime.execute('reconcile', { task_id: 'task', target: first.baseline, operation_id: 'old-delivery' })).toThrow('COLLABORATION_SESSION_CHANGED')
  fs.writeFileSync(path.join(repositories[0].local_path, 'new-session.txt'), 'retain on replay')
  expect(runtime.execute('initialize', command)).toEqual(receipt)
  expect(fs.readFileSync(path.join(repositories[0].local_path, 'new-session.txt'), 'utf8')).toBe('retain on replay')
}, 120_000)
