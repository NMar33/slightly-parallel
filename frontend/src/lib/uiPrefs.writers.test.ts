import { dirname, resolve } from 'node:path'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { expect, it } from 'vitest'
import { isSyncable } from './uiPrefs'

// These three reads of /api/prefs install an already-saved server value.
const fromServer: Record<string, string> = {
  'i18n/index.ts': 'LANG_KEY',
  'features/aqua/app/tabs/strip.ts': 'key',
  'features/aqua/app/health/runtime.ts': 'SETTINGS_KEY',
}

it('routes writes of shared preferences through uiPrefs', () => {
  const files = Object.keys(import.meta.glob('/src/**/*.{ts,tsx}'))
  const root = resolve(dirname(fileURLToPath(import.meta.url)), '../..')
  const failures: string[] = []
  for (const file of files) {
    if (/\.(test|spec|d)\.tsx?$/.test(file) || file.endsWith('/lib/uiPrefs.ts')) continue
    const source = readFileSync(root + file, 'utf8')
    const path = file.slice('/src/'.length)
    for (const match of source.matchAll(/localStorage\s*\.\s*(?:setItem|removeItem)\s*\(\s*([^,\n)]+)/g)) {
      const expression = match[1].trim()
      if (fromServer[path] === expression) continue
      let prefix = expression.match(/^['"`]([^'"`$]+)/)?.[1]
      if (!prefix && /^\w+$/.test(expression)) {
        prefix = source.match(new RegExp('const ' + expression + ' = [\x27"]([^\x27"]+)'))?.[1]
      }
      if (path === 'features/project/kanban/release.ts' && expression === 'FOCUS_DRAFT_KEY(taskId') {
        prefix = source.match(/FOCUS_DRAFT_KEY = .*?=> `([^$`]+)/)?.[1]
      }
      if (path === 'features/aqua/app/inspectorDraftStore.ts' && expression === 'key') {
        prefix = source.match(/const PREFIX = '([^']+)'/)?.[1]
      }
      if (!prefix || isSyncable(prefix)) failures.push(path + ' — ' + expression)
    }
  }
  expect(failures).toEqual([])
})
