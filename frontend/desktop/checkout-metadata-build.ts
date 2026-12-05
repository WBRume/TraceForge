import { execFileSync } from 'node:child_process'
import path from 'node:path'
import type { Plugin } from 'vite'

export function checkoutMetadataBuild(): Plugin {
  return {
    name: 'windows-checkout-metadata',
    apply: 'build',
    writeBundle({dir}) {
      if (process.platform !== 'win32' || !dir) return
      const compiler = path.join(process.env.SystemRoot || 'C:\\Windows', 'Microsoft.NET', 'Framework', 'v4.0.30319', 'csc.exe')
      execFileSync(compiler, ['/nologo', '/optimize+', '/target:exe', '/out:' + path.join(dir, 'checkout-metadata.exe'),
        path.join(import.meta.dirname, 'local-resource', 'windows-checkout-metadata.cs')], {stdio: 'inherit', windowsHide: true})
    },
  }
}
