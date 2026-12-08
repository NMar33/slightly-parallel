import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { PromptTag } from '../agents/chatMessage'
import { factWords } from './runs'
import { RatingPills, RunChips } from './taskstyle'

it('formats the facts of a run', () => {
  const facts = {
    turns_after: 7, follow_ups: 7, minutes: 56, reply_words: 244,
    produced: { scans: 2 }, task_moved: [{ task_id: 'tk_1', from: 'doing', to: 'review' }],
    session_turns: 11,
  }
  expect(factWords(facts)).toEqual([
    '7 follow-ups', '11 turns', '56 min of agent work', '244-word reply', '2 scans',
  ])
})

afterEach(() => vi.unstubAllGlobals())

it('shows the outcome and score and saves a change against the selected version', async () => {
  const writes: Array<[string, unknown]> = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
    writes.push([url, JSON.parse(String(init.body))])
    return Response.json({})
  }))
  const rating = { task_success: 'better', regression: '', intervention: '', score: 7, note: '', rated_at: '' }
  const scales = { task_success: ['below', 'better'], regression: ['none'], intervention: ['none'], score: [1, 10] as [number, number] }
  render(<QueryClientProvider client={new QueryClient()}>
    <RunChips rating={rating} />
    <RatingPills promptId="pm_example" version={{ n: 2, rating }} scales={scales} tags="" onTags={() => {}} />
  </QueryClientProvider>)
  expect(screen.getByText('7/10')).toBeInTheDocument()
  const outcome = within(screen.getByRole('radiogroup', { name: 'Outcome' }))
  fireEvent.click(outcome.getByRole('radio', { name: 'done', checked: true }))
  await waitFor(() => expect(writes).toEqual([['/api/prompt-library/pm_example/versions/2/rating', { task_success: null }]]))
  const score = within(screen.getByRole('radiogroup', { name: 'Score' }))
  fireEvent.click(score.getByRole('radio', { name: '8' }))
  await waitFor(() => expect(writes[1]).toEqual(['/api/prompt-library/pm_example/versions/2/rating', { score: 8 }]))
})

it('keeps the chat prompt tag to outcome and score when the version has a full rating', () => {
  const rating = { task_success: 'better', score: 0, regression: 'serious', intervention: 'lot' }
  render(<PromptTag mark={{ promptId: 'pm_example', title: 'Example', version: 1, exact: true, rating }} />)
  expect(screen.getByText('done')).toBeInTheDocument()
  expect(screen.getByText('0/10')).toBeInTheDocument()
  expect(screen.queryAllByText(/serious|lot/)).toHaveLength(0)
})
