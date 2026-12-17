import type { QueryClient } from '@tanstack/react-query'

/** Compare the existing poll's revision with the snapshot an open reader received.
 *  A slower poll must not invalidate a newer snapshot. An earlier version's text never
 *  changes, but its marks do (the operator can still answer on it), so it is read again too. */
export function refreshChangedNotes(client: QueryClient, revision: string | undefined, pollStarted: number) {
  if (!revision) return
  void client.refetchQueries({
    type: 'active',
    queryKey: ['notes'],
    predicate: (q) => {
      if (q.queryKey[1] !== 'feed' && q.queryKey[1] !== 'one' && q.queryKey[1] !== 'version') return false
      const data = q.state.data as { notes_revision?: string } | undefined
      return !!data && data.notes_revision !== revision && q.state.dataUpdatedAt <= pollStarted
    },
  }, { cancelRefetch: false })
}
