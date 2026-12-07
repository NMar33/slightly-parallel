import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import type { Node } from 'typescript'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { readDraft, writeDraft } from '../features/project/kanban/notes'
import { flushPrefs, hydratePrefs, isSyncable } from './uiPrefs'

describe('drafts stay in the browser', () => {
  afterEach(() => { vi.unstubAllGlobals(); localStorage.clear() })

  it('keeps a large document version draft across reloads and deletes the truncated server copy', async () => {
    localStorage.clear()
    const key = 'sp-doc-version-draft:dc_x'
    const draft = { body: 'pasted text\n'.repeat(900), note: 'unsaved' }
    const server: Record<string, string> = { [key]: JSON.stringify(draft).slice(0, 8192) }
    const posts: (string | null)[] = []
    const fetch = vi.fn(async (url: string, init?: RequestInit) => {
      expect(url).toBe('/api/prefs')
      if (init?.method === 'POST') {
        const { values } = JSON.parse(String(init.body)) as { values: Record<string, string | null> }
        if (Object.hasOwn(values, key)) posts.push(values[key])
        for (const [name, value] of Object.entries(values)) {
          if (value === null) delete server[name]
          else server[name] = value.slice(0, 8192)
        }
      }
      return Response.json({ prefs: server })
    })
    vi.stubGlobal('fetch', fetch)

    writeDraft(key, draft)
    flushPrefs()
    const uploadsBeforeReload = posts.splice(0)
    await hydratePrefs()
    const restored = readDraft(key)
    expect(restored).not.toBeNull()
    expect(restored).toEqual(draft)
    expect(uploadsBeforeReload).toEqual([])
    expect(posts).toEqual([null])

    await hydratePrefs()
    expect(readDraft(key)).toEqual(draft)
    expect(posts).toEqual([null])
  })

  it('excludes every key prefix passed to readDraft or writeDraft in production source', async () => {
    const { default: ts } = await import('typescript')
    const root = resolve(dirname(fileURLToPath(import.meta.url)), '../..')
    const config = ts.readConfigFile(resolve(root, 'tsconfig.json'), ts.sys.readFile)
    const { fileNames, options } = ts.parseJsonConfigFileContent(config.config, ts.sys, root)
    const sources = fileNames.filter((file) => !/\.(?:test|spec|d)\.tsx?$/.test(file))
    const program = ts.createProgram(sources, { ...options, noLib: true, noResolve: true, types: [] })
    const checker = program.getTypeChecker()
    const helpers = program.getSourceFile(resolve(root, 'src/features/project/kanban/notes.ts'))
    expect(helpers).toBeDefined()

    function declarationOf(node: Node) {
      const symbol = checker.getSymbolAtLocation(node)
      if (!symbol) return undefined
      const target = symbol.flags & ts.SymbolFlags.Alias ? checker.getAliasedSymbol(symbol) : symbol
      return target.valueDeclaration
    }

    function draftHelperName(node: Node, aliases?: Set<Node>): string | undefined {
      if (ts.isParenthesizedExpression(node) || ts.isAsExpression(node)) {
        return draftHelperName(node.expression, aliases)
      }
      const declaration = declarationOf(node)
      if (!declaration) return undefined
      if (ts.isVariableDeclaration(declaration) && declaration.initializer) {
        const seen = aliases ?? new Set<Node>()
        if (seen.has(declaration)) return undefined
        seen.add(declaration)
        return draftHelperName(declaration.initializer, seen)
      }
      if (ts.isFunctionDeclaration(declaration) && declaration.getSourceFile() === helpers) {
        return declaration.name?.text
      }
    }

    function keyPrefix(node: Node): string | undefined {
      if (ts.isStringLiteralLike(node)) return node.text
      if (ts.isTemplateExpression(node)) {
        const head = node.head.text
        // A substitution could complete a partial "sp-" namespace.
        if (head !== 'sp-' && 'sp-'.startsWith(head)) return undefined
        return head
      }
      if (ts.isArrowFunction(node)) return keyPrefix(node.body)
      if (ts.isCallExpression(node)) return keyPrefix(node.expression)
      const declaration = declarationOf(node)
      if (declaration && ts.isVariableDeclaration(declaration) && declaration.initializer) {
        return keyPrefix(declaration.initializer)
      }
    }

    const prefixes = new Set<string>()
    const calls = new Set<string>()
    const unresolved: string[] = []
    function visit(node: Node) {
      if (ts.isCallExpression(node)) {
        const name = draftHelperName(node.expression)
        if (name === 'readDraft' || name === 'writeDraft') {
          calls.add(name)
          const prefix = node.arguments[0] && keyPrefix(node.arguments[0])
          if (prefix) prefixes.add(prefix)
          else {
            const source = node.getSourceFile()
            const { line } = source.getLineAndCharacterOfPosition(node.getStart())
            unresolved.push(`${source.fileName}:${line + 1} ${node.getText()}`)
          }
        }
      }
      ts.forEachChild(node, visit)
    }
    for (const path of sources) {
      const source = program.getSourceFile(path)
      if (source) visit(source)
    }
    expect([...calls].sort()).toEqual(['readDraft', 'writeDraft'])
    expect(unresolved).toEqual([])
    expect([...prefixes].filter(isSyncable)).toEqual([])
  })
})
