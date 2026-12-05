import { fileURLToPath, URL } from 'node:url'
import { configDefaults, defineConfig } from 'vitest/config'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
      '@harmonyos-sans': fileURLToPath(new URL('./node_modules/harmonyos-sans-sc-webfont-splitted/dist', import.meta.url)),
      'node:sqlite': fileURLToPath(new URL('./desktop/local-resource/tests/sqlite.ts', import.meta.url)),
    },
  },
  test: {
    exclude: [...configDefaults.exclude, 'desktop/local-resource/tests/**', 'desktop/tests/ide.test.ts'],
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./src/test/setup.ts'],
    clearMocks: true,
    restoreMocks: true,
    mockReset: true,
  },
})
