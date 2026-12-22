import * as fs from 'fs'
import * as path from 'path'

// All UI strings of the fork use explicit IDs "@@sources.*" and need a German
// text in src/locale/fork/de_DE.json, compiled into messages.de_DE.xlf by
// _fork/tools/fork_i18n.py (see _fork/CLAUDE.md). Strings of changes offered to
// upstream have no explicit ID; they are listed by Angular's numeric ID.

const appDir = path.resolve(__dirname)
const localeDir = path.resolve(__dirname, '../../locale/fork')

function sourceFiles(dir: string): string[] {
  // Fixed directory inside the repo; entries come from readdir, not user input.
  return (
    fs.readdirSync(dir, { recursive: true, encoding: 'utf-8' }) as string[]
  )
    .filter((rel) => /\.(ts|html)$/.test(rel) && !rel.endsWith('.spec.ts'))
    .map((rel) => `${dir}/${rel}`)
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
    const unused = Object.keys(german).filter(
      (id) => !ids.has(id) && !/^\d+$/.test(id)
    )
    expect(unused).toEqual([])
  })

  it('still uses the strings listed by their generated ID', () => {
    const app = sourceFiles(path.resolve(appDir, '..'))
      .map((file) => fs.readFileSync(file, 'utf-8'))
      .join('\n')
    const sources = new Map(
      [
        ...xlf.matchAll(
          /<trans-unit id="(\d+)"[^>]*>\s*<source>(.*?)<\/source>/g
        ),
      ].map((m) => [m[1], m[2]])
    )
    const unused = Object.keys(german)
      .filter((id) => /^\d+$/.test(id))
      .filter((id) => !sources.has(id) || !app.includes(sources.get(id)))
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
