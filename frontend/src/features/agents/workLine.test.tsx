import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen } from '@testing-library/react'
import { expect, it } from 'vitest'

import { WorkLine } from './workLine'

it('shows a folder outside git as one line with its number of files', () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <WorkLine sessionId="s1" work={{
        commits: [], files_n: 0, add: 0, del: 0, exact: true,
        uncommitted: { files_n: 335, add: 7, del: 0, paths: [
          { path: 'drafts/', add: 6, del: 0, new: true, n: 334 },
          { path: 'drafts/mine.txt', add: 1, del: 0, new: true },
        ] },
      }} />
    </QueryClientProvider>,
  )
  fireEvent.click(screen.getByRole('button', { expanded: false }))
  expect(screen.getByText('drafts/ · 334 files')).toBeTruthy()
  expect(screen.queryByRole('button', { name: /drafts\/ ·/ })).toBeNull()
  expect(screen.getByRole('button', { name: 'drafts/mine.txt' })).toBeTruthy()
})
