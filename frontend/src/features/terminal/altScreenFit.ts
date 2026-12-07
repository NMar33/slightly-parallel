import type { Terminal } from 'xterm'

/**
 * Workaround for xterm.js issue 6163, https://github.com/xtermjs/xterm.js/issues/6163
 * (fix: PR 6164, https://github.com/xtermjs/xterm.js/pull/6164, not released yet).
 *
 * Buffer.resize only lowers a buffer's maxLength when the buffer holds
 * lines. The alternate buffer is empty while the normal screen shows, so a
 * view that shrinks then (before tmux's first frame, say) leaves it room for
 * the old height. tmux's scrolling then moves its ybase off 0, and once the
 * view grows back its rows alias each other: duplicated rows, a lost
 * spinner line, and a TypeError on the next resize (issue 6063,
 * https://github.com/xtermjs/xterm.js/issues/6063). tk_d48702cb.
 *
 * Called after every resize: while the normal screen shows and the
 * alternate buffer is empty, its room is set to the screen's rows.
 *
 * Test: stream.test.ts › "keeps the alternate screen whole when the view
 * shrinks before tmux attaches and grows after".
 * xterm is pinned to exactly 5.3.0 in package.json for this private field
 * (JSON takes no comment there). Remove this file when an xterm release
 * carries PR 6164.
 */
type AltCore = { _core?: { buffers?: { alt?: { lines?: { length?: unknown; maxLength?: unknown } } } } }

let warned = false

export function keepAltScreenFit(t: Terminal): void {
  if (t.buffer.active.type !== 'normal') return
  const lines = (t as unknown as AltCore)._core?.buffers?.alt?.lines
  if (!lines || typeof lines.maxLength !== 'number') {
    if (!warned) {
      warned = true
      console.warn('[terminal] xterm internals changed: the alternate-screen resize workaround (xterm.js issue 6163) is off')
    }
    return
  }
  if (lines.length === 0 && lines.maxLength !== t.rows) lines.maxLength = t.rows
}
