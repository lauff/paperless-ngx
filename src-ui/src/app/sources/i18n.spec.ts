import * as fs from 'fs'
import * as path from 'path'

// All UI strings of the fork use explicit IDs "@@sources.*" and need a German
// text in src/locale/fork/de_DE.json, compiled into messages.de_DE.xlf by
// _fork/tools/fork_i18n.py (see _fork/CLAUDE.md).

const appDir = path.resolve(__dirname)
const localeDir = path.resolve(__dirname, '../../locale/fork')

function sourceFiles(dir: string): string[] {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) return sourceFiles(full)
    if (entry.name.endsWith('.spec.ts')) return []
    return /\.(ts|html)$/.test(entry.name) ? [full] : []
  })
}

function usedIds(): Set<string> {
  const ids = new Set<string>()
  const files = [
    ...sourceFiles(appDir),
    // fork entries in upstream templates
    path.resolve(appDir, '../components/app-frame/app-frame.component.html'),
  ]
  for (const file of files) {
    const text = fs.readFileSync(file, 'utf-8')
    for (const match of text.matchAll(/@@(sources\.[A-Za-z0-9_.]+)/g)) {
      ids.add(match[1])
    }
  }
  return ids
}

describe('fork translations', () => {
  const ids = usedIds()
  const german: Record<string, string> = JSON.parse(
    fs.readFileSync(path.join(localeDir, 'de_DE.json'), 'utf-8')
  )
  const xlf = fs.readFileSync(
    path.join(localeDir, 'messages.de_DE.xlf'),
    'utf-8'
  )
  const compiled = new Set(
    [...xlf.matchAll(/<trans-unit id="([^"]+)"/g)].map((m) => m[1])
  )

  it('finds the fork strings', () => {
    expect(ids.size).toBeGreaterThan(50)
  })

  it('has a German text for every fork string', () => {
    const missing = [...ids].filter((id) => !german[id]?.trim())
    expect(missing).toEqual([])
  })

  it('has no German texts for strings that no longer exist', () => {
    const unused = Object.keys(german).filter((id) => !ids.has(id))
    expect(unused).toEqual([])
  })

  it('has compiled every German text into the xlf file', () => {
    const notCompiled = [...ids].filter((id) => !compiled.has(id))
    expect(notCompiled).toEqual([])
  })

  it('does not use custom IDs outside the sources namespace', () => {
    for (const file of sourceFiles(appDir)) {
      const text = fs.readFileSync(file, 'utf-8')
      const foreign = [...text.matchAll(/@@([A-Za-z0-9_.]+)/g)]
        .map((m) => m[1])
        .filter((id) => !id.startsWith('sources.'))
      expect({ file, foreign }).toEqual({ file, foreign: [] })
    }
  })
})
