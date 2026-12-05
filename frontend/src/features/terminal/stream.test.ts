// tk_d48702cb: duplicated rows in a tmux terminal. The bytes reach
// xterm.write unchanged (backend/tests/test_terminal_stream.py); xterm.js
// 5.3 itself turns a correct stream into a wrong screen in two ways.
import { afterEach, expect, it, vi } from 'vitest'
import type { Terminal } from 'xterm'
import rec from './fixtures/ink-spinner-tmux.json'
import { Utf8Tail } from './utf8Tail'
import { keepAltScreenFit } from './altScreenFit'

const made: Terminal[] = []

async function terminal(cols: number, rows: number) {
  const getContext = vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null)
  const XTerminal = await import('xterm').then((m) => m.Terminal).finally(() => getContext.mockRestore())
  const t = new XTerminal({ allowProposedApi: true, cols, rows, scrollback: 1000 })
  made.push(t)
  return t
}
const write = (t: Terminal, d: string | Uint8Array) => new Promise<void>((r) => t.write(d, r))
const screen = (t: Terminal) => {
  const b = t.buffer.active
  return Array.from({ length: t.rows }, (_, y) => b.getLine(b.viewportY + y)?.translateToString(true) ?? '<no line>')
}
const frames = () => rec.frames.map((f) => Uint8Array.from(atob(f), (c) => c.charCodeAt(0)))
const want = () => rec.plain.replace(/\n$/, '').split('\n').map((l) => l.replace(/\s+$/, ''))

afterEach(() => { for (const t of made.splice(0)) t.dispose(); vi.restoreAllMocks() })

it('replays the recorded tmux frames to the screen tmux holds', async () => {
  const t = await terminal(rec.cols, rec.rows)
  for (const f of frames()) await write(t, f)
  expect(screen(t)).toEqual(want())
})

// The terminal shrank while the normal screen was showing (before tmux's
// first frame), so the alternate screen kept room for the old height. tmux
// then scrolls it (its rows move off 0), and the view grows back: the
// alternate screen now has fewer lines than its offset plus its rows, and
// rows alias each other. The snapshot of 28 Nov showed exactly this state:
// alternate, 26 rows, length 26, baseY 3.
it('keeps the alternate screen whole when the view shrinks before tmux attaches and grows after', async () => {
  const t = await terminal(rec.cols, rec.rows)
  t.onResize(() => keepAltScreenFit(t))   // as Screen.tsx does
  t.resize(rec.cols, rec.rows - 3)
  await write(t, '\x1b[?1049h\x1b[H\x1b[2J')
  await write(t, `\x1b[${rec.rows - 3};1H\n\n\n`)   // tmux scrolls the full screen
  await write(t, '\x1b[5;1H')
  t.resize(rec.cols, rec.rows)
  const b = t.buffer.active
  expect.soft({ type: b.type, length: b.length, baseY: b.baseY }).toEqual({ type: 'alternate', length: rec.rows, baseY: 0 })
  for (const f of frames()) await write(t, f)
  expect(screen(t)).toEqual(want())
})

// A PTY read can end anywhere, also inside a character. xterm keeps the
// partial bytes for its next write, but drops a three-byte character whose
// second byte is 0x80 when the cut falls after that byte: U+2000-U+203F
// (— – ‘ ’ “ ” • …), U+3000-U+303F and the like. Claude Code prints them all
// the time. The page writes each frame through Utf8Tail (Screen.tsx).
it('keeps a character whose bytes arrive in two frames', async () => {
  const t = await terminal(20, 2)
  for (const ch of ['у', '—', '…', '•', '✻', '😀']) {
    const bytes = new TextEncoder().encode(`a${ch}b`)
    for (let cut = 1; cut < bytes.length; cut++) {
      const tail = new Utf8Tail()
      await write(t, '\x1b[H\x1b[2K')
      await write(t, tail.take(bytes.subarray(0, cut)))
      await write(t, tail.take(bytes.subarray(cut)))
      expect(`${ch} cut at ${cut}: ${t.buffer.active.getLine(0)!.translateToString(true)}`).toBe(`${ch} cut at ${cut}: a${ch}b`)
    }
  }
})

it('replays the recorded frames cut every 7 bytes to the same screen', async () => {
  // Cut through every character width somewhere: 7 is prime to 2, 3 and 4.
  const t = await terminal(rec.cols, rec.rows)
  const tail = new Utf8Tail()
  for (const f of frames()) {
    for (let i = 0; i < f.length; i += 7) {
      const piece = tail.take(f.subarray(i, i + 7))
      if (piece.length) await write(t, piece)
    }
  }
  expect(screen(t)).toEqual(want())
}, 20000)

it('passes whole frames on as they are', () => {
  const tail = new Utf8Tail()
  for (const f of frames()) expect(tail.take(f)).toBe(f)
  // Bytes that are not UTF-8 go on unchanged, not held.
  for (const odd of [[0x61, 0x80], [0x61, 0xff], [0x80, 0x80, 0x80], [0xc0], [0x61, 0xf8]]) {
    const b = Uint8Array.from(odd)
    expect(new Utf8Tail().take(b)).toBe(b)
  }
})

it('holds back exactly the unfinished character', () => {
  const enc = (s: string) => new TextEncoder().encode(s)
  for (const ch of ['у', '—', '😀']) {
    const b = enc(`x${ch}`)
    for (let cut = 2; cut < b.length; cut++) {
      const tail = new Utf8Tail()
      expect(Array.from(tail.take(b.subarray(0, cut)))).toEqual([0x78])
      expect(Array.from(tail.take(b.subarray(cut)))).toEqual(Array.from(enc(ch)))
    }
  }
})

it('passes on at once an ending that can no longer become a character', () => {
  for (const bad of [[0xe0, 0x80], [0xed, 0xa0], [0xf0, 0x80], [0xf4, 0x90], [0xf0, 0x80, 0x80], [0xf4, 0x90, 0x80]]) {
    const b = Uint8Array.from([0x61, ...bad])
    expect(Array.from(new Utf8Tail().take(b)), bad.map((x) => x.toString(16)).join(' ')).toEqual(Array.from(b))
  }
})

// Hold exactly the endings that some continuation bytes still complete to a
// character. The oracle: some second byte (when the ending has none yet),
// then 0x80 up to its lead's length, decodes strictly; once the second byte
// is in its range, 0x80 always fits the rest.
const holdMemo = new Map<string, boolean>()
function shouldHold(s: number[]): boolean {
  const key = s.join()
  let v = holdMemo.get(key)
  if (v === undefined) holdMemo.set(key, v = shouldHoldUncached(s))
  return v
}
function shouldHoldUncached(s: number[]): boolean {
  const x = s[0]
  const need = x >= 0xf5 ? 1 : x >= 0xf0 ? 4 : x >= 0xe0 ? 3 : x >= 0xc2 ? 2 : 1
  if (s.length >= need || s.slice(1).some((c) => (c & 0xc0) !== 0x80)) return false
  const seconds = s.length > 1 ? [s[1]] : Array.from({ length: 64 }, (_, i) => 0x80 + i)
  return seconds.some((second) => {
    try {
      new TextDecoder('utf-8', { fatal: true }).decode(Uint8Array.from([x, second, ...s.slice(2), ...Array<number>(need - Math.max(2, s.length)).fill(0x80)]))
      return true
    } catch { return false }
  })
}
const heldOf = (frame: number[]) => frame.slice(new Utf8Tail().take(Uint8Array.from(frame)).length)
function expectedHeld(frame: number[]): number[] {
  for (let k = Math.min(3, frame.length); k >= 1; k--) {
    const s = frame.slice(frame.length - k)
    if (shouldHold(s)) return s
  }
  return []
}

it('holds back an ending only when it can still become a character (all 1- and 2-byte frames, many 3-byte ones)', () => {
  const bad: string[] = []
  const hex = (b: number[]) => b.map((x) => x.toString(16)).join(' ') || '-'
  const check = (frame: number[]) => {
    const got = heldOf(frame), want = expectedHeld(frame)
    if (got.join() !== want.join() && bad.length < 10) bad.push(`${hex(frame)}: held ${hex(got)}, want ${hex(want)}`)
  }
  for (let a = 0; a < 256; a++) {
    check([a])
    for (let b = 0; b < 256; b++) check([a, b])
  }
  const thirds = [0x41, 0x7f, 0x80, 0x8f, 0x90, 0x9f, 0xa0, 0xbf, 0xc0, 0xc2, 0xe0, 0xed, 0xf0, 0xf4, 0xf5]
  for (let a = 0; a < 256; a++) for (let b = 0x80; b < 0xc0; b++) for (const c of thirds) check([a, b, c])
  for (let a = 0xf0; a < 0xf8; a++) for (let b = 0; b < 256; b++) for (let c = 0; c < 256; c++) check([a, b, c])
  expect(bad).toEqual([])
}, 30000)
