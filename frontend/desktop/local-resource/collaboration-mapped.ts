import * as fs from 'node:fs'
import * as path from 'node:path'
import { fail, gitAsync, inside, remoteKey, resolved } from './filesystem'
import { identifier, syncPath, type LocalRepository } from './collaboration-store'

export interface MappingCheck {
  task_repository_id: string; local_path: string; expected_head: string;
  local_head?: string; local_branch?: string; clean?: boolean; changes: string[]; errors: string[];
}

/** Read the same identity and fetch URLs with three Git invocations per repo. */
async function inspectMappedRepo(localPath: string, roots: string[]) {
  const metadata = (await gitAsync(inside(localPath, roots), ['rev-parse', '--path-format=absolute', '--show-toplevel', '--git-common-dir',
    '--absolute-git-dir', '--git-path', 'index', '--git-path', 'objects', 'HEAD^{tree}', 'HEAD', '--abbrev-ref', 'HEAD'])).toString().trimEnd().split('\n')
  const repo_root = inside(metadata[0], roots), common_git_dir = inside(metadata[1], roots), git_dir = resolved(metadata[2])
  if (['MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-merge', 'rebase-apply', 'index.lock'].some(marker => fs.existsSync(path.join(git_dir, marker)))) fail('REPOSITORY_BUSY')
  return { repo_root, common_git_dir, git_dir, git_index_path: metadata[3], git_objects_path: metadata[4],
    git_base_tree: metadata[5], head_sha: metadata[6], branch: metadata[7] }
}

/** All repositories pass before binding or writing anything. Never fetch or checkout here. */
export async function inspectMappedRepositories(repositories: LocalRepository[], roots: string[], watch?: (repo: LocalRepository) => void) {
  if (!Array.isArray(repositories) || !repositories.length || repositories.length > 100) fail('COLLABORATION_REPOSITORIES_REQUIRED')
  const ids = new Set<string>(), paths: string[] = [], mounts: string[] = [], bound: LocalRepository[] = []
  const checks: MappingCheck[] = []
  for (const repo of repositories) {
    const check: MappingCheck = { task_repository_id: repo.task_repository_id, local_path: repo.local_path,
      expected_head: repo.base_commit_sha, changes: [], errors: [] }
    try {
      identifier(repo.task_repository_id); syncPath(repo.rel_path)
      if (ids.has(repo.task_repository_id) || !/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(repo.base_commit_sha)) fail('COLLABORATION_REPOSITORY_SET_MISMATCH')
      ids.add(repo.task_repository_id)
      const mount = repo.rel_path.toLowerCase()
      if (mounts.some(other => other === mount || other.startsWith(mount + '/') || mount.startsWith(other + '/'))) fail('COLLABORATION_REPOSITORY_OVERLAP')
      mounts.push(mount)
      const info = await inspectMappedRepo(repo.local_path, roots)
      const mapped: LocalRepository = { ...repo, files: [], local_path: info.repo_root, mapped_repo_root: info.repo_root,
        local_worktree_path: info.repo_root, common_git_dir: info.common_git_dir, task_branch: info.branch, directory_mode: 'MAPPED',
        git_dir: info.git_dir, git_index_path: info.git_index_path, git_objects_path: info.git_objects_path, git_base_tree: info.git_base_tree }
      watch?.(mapped)
      const [status, remotes] = await Promise.all([
        gitAsync(info.repo_root, ['-c', 'core.fsmonitor=false', 'status', '--porcelain', '--untracked-files=all', '--ignore-submodules=none'], { GIT_OPTIONAL_LOCKS: '0' }),
        gitAsync(info.repo_root, ['remote', '-v']),
      ])
      const key = remoteKey(repo.configured_git_url || repo.repo_url)
      const fetchUrls = Array.from(remotes.toString().matchAll(/^[^\t\n]+\t(.+) \(fetch\)$/gm), match => match[1])
      if (!fetchUrls.some(url => { try { return remoteKey(url) === key } catch { return false } })) fail('REPOSITORY_MISMATCH: 配置地址未匹配任何 fetch remote，请检查个人 fork / upstream')
      const changes = status.toString().trimEnd()
      check.local_path = info.repo_root; check.local_head = info.head_sha
      check.local_branch = info.branch
      check.clean = !changes
      if (changes) check.changes = changes.split('\n').slice(0, 30)
      if (info.head_sha !== repo.base_commit_sha) check.errors.push('HEAD_MISMATCH')
      if (changes) check.errors.push('WORKTREE_DIRTY')
      const overlaps = (left: string, right: string) => { const relative = path.relative(left, right); return !relative || (!relative.startsWith('..' + path.sep) && relative !== '..' && !path.isAbsolute(relative)) }
      if (paths.some(other => overlaps(other, info.repo_root) || overlaps(info.repo_root, other))) check.errors.push('COLLABORATION_REPOSITORY_OVERLAP')
      paths.push(info.repo_root)
      const gitDir = info.git_dir
      if (fs.statSync(gitDir).dev !== fs.statSync(info.repo_root).dev) check.errors.push('COLLABORATION_NESTED_VOLUME_UNSUPPORTED')
      bound.push(mapped)
    } catch (error) { check.errors.push(error instanceof Error ? error.message : String(error)) }
    checks.push(check)
  }
  return { ready: checks.every(check => !check.errors.length), checks, repositories: bound }
}
