/**
 * Programs (backend/programs.py): participants that are not chats, the test
 * hub first. Their ids start with `prog-`; the pages label them «program»
 * and link them to no agent page, since a program has none.
 */
export const PROGRAM_PREFIX = 'prog-'

export function isProgram(id: string | null | undefined): boolean {
  return String(id ?? '').startsWith(PROGRAM_PREFIX)
}
