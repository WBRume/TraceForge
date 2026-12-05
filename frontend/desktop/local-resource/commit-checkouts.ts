import * as fs from 'node:fs'
import * as path from 'node:path'
import { capturePart, shadowGit, type Part } from './git-snapshots'
import { fail, hash, readJson } from './filesystem'
import type { CleanCommitInventory } from './collaboration-clean'
import { durableJson, type LocalRepository, type SyncFile, type SyncObjects } from './collaboration-store'

const REF = 'refs/workspace/collaboration/checkout'
const PARTITION = hash('.').slice(0, 24)

/** One immutable object location and inventory per repository checkout tree. */
export function commitCheckout(repo: LocalRepository, clean: CleanCommitInventory, objects: SyncObjects) {
  const key = hash(JSON.stringify([2, repo.repo_url, repo.git_base_tree]))
  const parent = path.join(objects.state, 'commit-checkouts')
  const directory = path.join(parent, key)
  const gitDir = path.join(directory, 'shadow', PARTITION)
  const bytes = [...clean.stats.values()].reduce((sum, file) => sum + file.size, 0)
  fs.mkdirSync(parent, {recursive: true})
  const started = performance.now()
  if (!fs.existsSync(directory)) buildCheckout(repo, clean, bytes, parent, directory)
  const tree = fs.readFileSync(path.join(gitDir, REF), 'utf8').trim()
  if (!/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(tree) || fs.existsSync(path.join(gitDir, 'objects/info/alternates'))) {
    fail('SNAPSHOT_INDEX_INVALID')
  }
  const seed: Part = {relative: '.', git_dir: gitDir, tree, ref: REF}
  const retained = performance.now()
  const inventory = path.join(directory, 'files.json')
  const hit = fs.existsSync(inventory)
  let files: SyncFile[], newBlobs = 0, newBytes = 0
  if (hit) {
    files = readJson(inventory)
    if (files.length !== clean.names.length || files.some((file, i) => file.path !== clean.names[i]
      || file.size !== clean.stats.get(file.path)?.size || file.mode !== clean.modes.get(file.path))) fail('COLLABORATION_CHECKOUT_BASE_MISMATCH')
  } else {
    const registered = objects.git.registerTree(clean.names.map(name => ({path: name, mode: clean.modes.get(name)!,
      oid: clean.oids.get(name)!, size: clean.stats.get(name)!.size, git_dir: gitDir})), true)
    files = registered.files as SyncFile[]
    newBlobs = registered.new_blobs
    newBytes = registered.new_blob_bytes
    durableJson(inventory, files)
  }
  return {seed, files, bytes, newBlobs, newBytes, hit, retainMs: retained - started, identitiesMs: performance.now() - retained}
}

function buildCheckout(repo: LocalRepository, clean: CleanCommitInventory, bytes: number, parent: string, directory: string) {
  const pending = fs.mkdtempSync(path.toNamespacedPath(path.join(parent, '.checkout-')))
  try {
    const seed = capturePart(repo.local_worktree_path, pending, '.', repo.local_worktree_path, clean.names, REF, {
      rejectLinks: true,
      commit: {index: repo.git_index_path!, objects: repo.git_objects_path!, oidLength: repo.base_commit_sha.length,
        tree: clean.tracked.length === clean.names.length ? repo.git_base_tree : undefined, names: clean.tracked, bytes},
    })
    const shards = fs.readdirSync(path.join(seed.git_dir, 'objects')).filter(name => /^[a-f0-9]{2}$/.test(name))
    if (shards.length) shadowGit(seed.git_dir, ['repack', '-a', '-d', '--window=0'])
    try { fs.renameSync(pending, directory) }
    catch (error) { if (!fs.existsSync(directory)) throw error }
  } finally { fs.rmSync(pending, {recursive: true, force: true}) }
}
