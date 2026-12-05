/**
 * Whole UTF-8 characters for xterm (tk_d48702cb).
 *
 * A PTY read, and so a WebSocket frame, can end inside a character. xterm.js
 * 5.3 keeps the partial bytes for its next write but drops a three-byte
 * character whose second byte is 0x80 (— … • “ ”) when the cut falls after
 * that byte. The page therefore holds back an incomplete sequence at the end
 * of a frame and puts it in front of the next one.
 *
 * A frame that ends on a character boundary, with nothing held back, is
 * passed on as the same array: whole frames reach xterm byte for byte as
 * before. Bytes that are not valid UTF-8, and an ending that can no longer
 * become a character (E0 80, ED A0, F0 80, F4 90 …), are passed on as they are.
 */
export class Utf8Tail {
  private held: Uint8Array | null = null

  /** The bytes to write now: what was held, then this frame up to its last whole character. */
  take(frame: Uint8Array): Uint8Array {
    const data = this.held ? join(this.held, frame) : frame
    this.held = null
    const cut = incompleteTail(data)
    if (cut === data.length) return data
    this.held = data.slice(cut)
    return data.subarray(0, cut)
  }
}

/** Where an incomplete multibyte sequence at the end of `b` starts (b.length if none). */
export function incompleteTail(b: Uint8Array): number {
  const n = b.length
  // A sequence is at most 4 bytes: its lead is within the last 3.
  for (let i = n - 1; i >= 0 && i >= n - 3; i--) {
    const x = b[i]
    if ((x & 0xc0) === 0x80) continue          // a continuation byte: look further back
    // The length its lead byte announces; ASCII and bytes that lead nothing count as 1.
    const need = x >= 0xf5 ? 1 : x >= 0xf0 ? 4 : x >= 0xe0 ? 3 : x >= 0xc2 ? 2 : 1
    if (n - i >= need) return n
    // Held only if it can still become a character: the second byte's range
    // depends on the lead (no overlongs, no surrogates, nothing past U+10FFFF).
    // An ending that is already invalid goes on at once.
    if (n - i >= 2 && !secondFits(x, b[i + 1])) return n
    return i
  }
  return n
}

function secondFits(lead: number, second: number): boolean {
  const [lo, hi] = lead === 0xe0 ? [0xa0, 0xbf] : lead === 0xed ? [0x80, 0x9f]
    : lead === 0xf0 ? [0x90, 0xbf] : lead === 0xf4 ? [0x80, 0x8f] : [0x80, 0xbf]
  return second >= lo && second <= hi
}

function join(a: Uint8Array, b: Uint8Array): Uint8Array {
  const out = new Uint8Array(a.length + b.length)
  out.set(a)
  out.set(b, a.length)
  return out
}
