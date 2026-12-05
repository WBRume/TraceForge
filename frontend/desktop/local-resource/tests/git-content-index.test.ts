import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { expect, it } from 'vitest'
import { GitContentIndex } from '../git-content-index'

it('migrates existing fingerprints and adds task locations without replacing them', () => {
  const root = mkdtempSync(join(tmpdir(), 'tolfane-fingerprints-'))
  try {
    const sha = 'a'.repeat(64), oid = 'b'.repeat(40), content = 'c'.repeat(64)
    const initial = { oid, size: 100, content, git_dir: join(root, 'first') }
    writeFileSync(join(root, 'git-content.json'), JSON.stringify({ objects: { [sha]: initial } }))
    const before = new GitContentIndex(root)
    expect(before.identity(oid)).toMatchObject({ sha256: sha, size: 100, content })
    before.register([{ ...initial, git_dir: join(root, 'second'), sha256: sha }])
    const restarted = new GitContentIndex(root)
    expect(restarted.locations(sha).map(entry => entry.git_dir)).toEqual([join(root, 'second'), join(root, 'first')])
    expect(() => restarted.register([{ ...initial, sha256: 'f'.repeat(64) }])).toThrow('CORRUPT_LOCAL_CONTENT_OBJECT')
    expect(restarted.identity(oid)?.sha256).toBe(sha)
    restarted.registerTree(join(root, 'commit'), [oid], [], true)
    const committed = new GitContentIndex(root).locations(sha)
    expect(committed.map(entry => entry.git_dir)).toEqual([join(root, 'commit'), join(root, 'second'), join(root, 'first')])
  } finally {
    rmSync(root, { recursive: true, force: true })
  }
})
