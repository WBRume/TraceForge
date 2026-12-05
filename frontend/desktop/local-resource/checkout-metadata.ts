import { execFile } from 'node:child_process'
import * as fs from 'node:fs'
import * as path from 'node:path'
import { fileURLToPath } from 'node:url'
import { fail } from './filesystem'

type MetadataReader = (root: string, names: string[]) => Promise<Map<string, {size: number}>>

const readPosixMetadata: MetadataReader = async (root, names) => {
  const sizes = new Map<string, {size: number}>()
  for (let start = 0; start < names.length; start += 512) {
    const group = names.slice(start, start + 512)
    const rows = await Promise.all(group.map(name => fs.promises.lstat(path.join(root, name))))
    for (const [index, info] of rows.entries()) {
      if (!info.isFile()) fail('COLLABORATION_SYMLINK_UNSUPPORTED')
      sizes.set(group[index], info)
    }
  }
  return sizes
}

function windowsHelperPath() {
  const moduleDirectory = path.dirname(fileURLToPath(import.meta.url))
  const file = 'checkout-metadata.exe'
  switch (path.basename(moduleDirectory)) {
    case 'local-resource': return path.resolve(moduleDirectory, '../../dist-desktop-host', file)
    case 'chunks': return path.resolve(moduleDirectory, '..', file)
    default: return path.join(moduleDirectory, file)
  }
}

const readWindowsMetadata: MetadataReader = async (root, names) => {
  const groups = new Map<string, string[]>()
  for (const name of names) {
    const directory = path.posix.dirname(name), leaf = path.posix.basename(name)
    const existing = groups.get(directory)
    if (existing) existing.push(leaf)
    else groups.set(directory, [leaf])
  }
  const input = [...groups].map(([directory, files]) => directory + '\n' + files.join('\t') + '\n').join('')
  const output = await new Promise<string>((resolve, reject) => {
    const helper = execFile(windowsHelperPath(), [path.toNamespacedPath(root)], {
      windowsHide: true, encoding: 'utf8', timeout: 30_000, maxBuffer: 128 * 1024 * 1024,
    }, (error, stdout, stderr) => error ? reject(new Error(stderr.trim() || error.message)) : resolve(stdout))
    helper.stdin?.on('error', error => { if ((error as NodeJS.ErrnoException).code !== 'EPIPE') reject(error) })
    helper.stdin?.end(input, 'utf8')
  })
  const sizes = new Map<string, {size: number}>()
  const expected = new Set(names)
  for (const group of output.replaceAll('\r\n', '\n').split('\n\n').filter(Boolean)) {
    const [directory, ...rows] = group.split('\n')
    for (const row of rows) {
      const [leaf, value] = row.split('\t')
      const name = directory === '.' ? leaf : directory + '/' + leaf
      const size = Number(value)
      if (!expected.delete(name) || !Number.isSafeInteger(size) || size < 0) fail('INVALID_CHECKOUT_METADATA')
      sizes.set(name, {size})
    }
  }
  if (expected.size) fail('SNAPSHOT_FILE_CHANGED_DURING_CAPTURE')
  return sizes
}

export const readCheckoutMetadata = process.platform === 'win32' ? readWindowsMetadata : readPosixMetadata
