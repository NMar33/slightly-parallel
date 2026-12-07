/// <reference types="vitest/config" />
import { defineConfig, type Plugin } from 'vite'
import serverDefaults from '../backend/backend/server_defaults.json'
import react from '@vitejs/plugin-react'
import tailwind from '@tailwindcss/vite'
import path from 'node:path'
import { createRequire } from 'node:module'
import { junitFile, runFolder } from './tests/e2e/testRun'
// Vite bundles this config as ESM. Load the shared Node CLI guard with the native CJS loader.
const { guard } = createRequire(import.meta.url)('../scripts/test-hub-guard.cjs') as typeof import('../scripts/test-hub-guard.cjs')
const VITEST = process.argv[1]?.includes('vitest') ?? false
if (VITEST) guard('vitest')
else if (process.argv[2] === 'build') guard('build')

/**
 * Vite config — Slightly Parallel frontend.
 *
 * - React 18 + TS
 * - Tailwind v4 via official plugin (no PostCSS shim)
 * - Dev server on :5173, proxies /api and /ws → FastAPI on :8123
 * - Path alias @ → src/
 * - No sourcemaps in prod (smaller bundle)
 */
// The backend the dev server proxies to: SP_API, else the port the
// launcher was given (sp.py passes SP_PORT / PORT), else 8123.
const API = process.env.SP_API
  ?? `http://${serverDefaults.host}:${serverDefaults.portEnvironment.map((key) => process.env[key]).find((value) => value !== undefined) ?? serverDefaults.port}`

// Electron's document policy allows same-origin scripts, including dev modules.
// Keep the React plugin's bootstrap code and serve it as a module instead of inline.
function externalReactRefresh(): Plugin {
  const modulePath = (base: string) => `${base}@sp-react-refresh`
  const preamble = (base: string) => react.preambleCode.replace('__BASE__', base)
  return {
    name: 'sp:external-react-refresh',
    apply: 'serve',
    configureServer(server) {
      const { base } = server.config
      server.middlewares.use((request, response, next) => {
        if (request.url !== modulePath(base)) return next()
        response.setHeader('Content-Type', 'text/javascript')
        response.end(preamble(base))
      })
    },
    transformIndexHtml: {
      order: 'post',
      handler(html, { server }) {
        if (!server) return html
        const { base } = server.config
        return html.replace(`<script type="module">${preamble(base)}</script>`,
          `<script type="module" src="${modulePath(base)}"></script>`)
      },
    },
  }
}

export default defineConfig({
  plugins: [react(), externalReactRefresh(), tailwind()],
  // Vite's and vitest's cache in this checkout, not node_modules/.vite: a
  // worktree's node_modules is a link to the main checkout's, and two
  // worktrees' dev servers or vitest runs wrote one cache.
  cacheDir: path.resolve(__dirname, '.vite'),
  resolve: {
    alias: {
      '@': path.resolve(__dirname, 'src'),
    },
  },
  server: {
    port: Number(process.env.VITE_PORT) || 5173,
    host: '127.0.0.1',
    strictPort: true,
    // Never drawn inside another site's frame (clickjacking); the backend
    // sends the same two headers with the built page (server.PAGE_HEADERS).
    headers: { 'X-Frame-Options': 'SAMEORIGIN', 'Content-Security-Policy': "frame-ancestors 'self'" },
    proxy: {
      '/api': {
        target: API,
        changeOrigin: false,
        secure: false,
      },
      // The embedded terminal's WebSocket (Project → Terminals tab).
      '/ws': {
        target: API.replace(/^http/, 'ws'),
        ws: true,
      },
    },
  },
  build: {
    outDir: 'dist',
    sourcemap: false,
    target: 'es2022',
    // Bundle budget target from architecture §7: <300 KB gz total JS.
    chunkSizeWarningLimit: 300,
    rollupOptions: {
      output: {
        // The libraries every page needs, in chunks of their own: they change
        // far less often than the app, so a release leaves them cached.
        manualChunks(id) {
          if (!id.includes('node_modules')) return undefined
          if (/node_modules\/(react|react-dom|scheduler)\//.test(id)) return 'react'
          if (/node_modules\/(react-router|react-router-dom|@remix-run)\//.test(id)) return 'router'
          if (id.includes('node_modules/@tanstack/')) return 'query'
          if (/node_modules\/(sonner|lucide-react)\//.test(id)) return 'ui'
          return undefined
        },
      },
    },
  },
  test: {
    minWorkers: 1,
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./src/test/setup.ts'],
    // Vitest owns unit/component tests under src/ only. Playwright owns
    // tests/e2e/ (run via `npm run e2e`) — never collect those specs here.
    include: ['src/**/*.test.{ts,tsx}'],
    exclude: ['node_modules/**', 'dist/**', 'tests/e2e/**'],
    // What vitest prints by default (with GitHub's annotations there), and a
    // result per test: vitest.xml in test-results/<run id>/, or SP_JUNIT_DIR.
    reporters: VITEST ? [
      'default',
      ...(process.env.GITHUB_ACTIONS === 'true' ? ['github-actions' as const] : []),
      ['junit', { outputFile: junitFile('vitest', runFolder(path.resolve(__dirname, 'test-results'))) }],
    ] : undefined,
  },
})
