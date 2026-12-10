// The sport API accepts decimal quantities up to one million. Empty optional fields stay unset.
export function sportNumber(raw: FormDataEntryValue | null) {
  const text = String(raw ?? '').trim().replace(',', '.')
  if (!text) return null
  if (!/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(text)) return NaN
  const value = Number(text)
  return value >= 0 && value <= 1_000_000 ? value : NaN
}

export function validSets(raw: string, holds: boolean) {
  return raw.split(',').every(set => {
    const value = set.trim()
    if (!holds) return /^\d{1,6}$/.test(value) && Number(value) > 0
    const match = /^(\d{1,5}):([0-5]\d)$/.exec(value)
    return match !== null && (Number(match[1]) > 0 || Number(match[2]) > 0)
  })
}
