import type { ContextFact, ContextPolicy, Member, ProjectView, Zone } from './view'

const ZONES: readonly Zone[] = ['green', 'yellow', 'red']

const size = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value) && value >= 0

export function readPolicy(value: unknown): ContextPolicy | undefined {
  const { green, red } = (value ?? {}) as Partial<ContextPolicy>
  return size(green) && size(red) && green < red ? { green, red } : undefined
}

/** Absent when the server did not send the limits: the page has none of its own. */
export const projectPolicy = (view: ProjectView) => readPolicy(view.settings.context_policy)

/** An incomplete fact counts as no fact: an unknown context must never look like a small one. */
export function contextOf(member: Member): ContextFact | undefined {
  const fact = member.overview?.context
  return fact && size(fact.tokens) && ZONES.includes(fact.zone) && readPolicy(fact) ? fact : undefined
}

/** The fullest context among these, by zone and then by size. */
export function fullest(members: Member[]): ContextFact | undefined {
  const rank = (fact: ContextFact) => ZONES.indexOf(fact.zone)
  return members.flatMap(m => contextOf(m) ?? []).sort((a, b) => rank(b) - rank(a) || b.tokens - a.tokens)[0]
}

/** Where the marks and the filling stand on the scale, in percent. The red mark never touches its end. */
export function gaugeScale({ tokens, green, red }: ContextFact) {
  const end = Math.max(red * 1.25, tokens)
  const at = (value: number) => Math.min(100, value / end * 100)
  return { filled: at(tokens), green: at(green), red: at(red) }
}
