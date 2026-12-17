import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import { NoteBody } from './blocks'
import { BARE_ENV, NoteEnvProvider, type Marks, type NoteComment } from './env'
import { parseNote } from './model'

afterEach(cleanup)

const NOTE = parseNote({
  id: 'nt_aaaa1111', project: 'harbor-app', kind: 'review', task: '', chat: 'cc-harbor01', created: '2026-12-01T10:00:00',
  updated: '2026-12-01T11:00:00', versions: 3,
  body: '# Pier lamps\n\n## Ask\n\n```choice 1. Lamp colour?\n1. Green\n2. Red\n```\n',
})

function draw(marks: Marks) {
  return render(<NoteEnvProvider value={{ ...BARE_ENV, marks }}><NoteBody note={NOTE} /></NoteEnvProvider>)
}

describe('answers to an earlier version of a note', () => {
  it('shows each with the question as it read then and the option picked', () => {
    draw({
      ticks: {}, answers: {}, copied: {}, earlier: [
        { note_id: 'nt_aaaa1111', item: 'nt_aaaa1111:q:0000aaaa', kind: 'answer', version: 2, section: 'Ask', at: '2026-12-01T10:30:00',
          question: 'Keep the fog horn?', options: ['Yes', 'No, by hand'], value: 1, answer: { number: 2, option: 'No, by hand' } },
        { note_id: 'nt_aaaa1111', item: 'nt_aaaa1111:k:0000bbbb', kind: 'tick', version: 1, section: 'Steps', at: '2026-12-01T10:20:00',
          text: 'Check the batteries', value: true },
        { note_id: 'nt_bbbb2222', item: 'nt_bbbb2222:k:0000cccc', kind: 'tick', version: 1, section: '', at: '2026-12-01T10:20:00',
          text: 'Another note', value: true },
      ],
    })
    const box = document.querySelector('[data-block="earlier"]') as HTMLElement
    expect(within(box).getByText('Keep the fog horn?')).toBeInTheDocument()
    expect(within(box).getByText('No, by hand')).toBeInTheDocument()
    expect(within(box).getByText('answer to v2')).toBeInTheDocument()
    expect(within(box).getByText('ticked: Check the batteries')).toBeInTheDocument()
    expect(within(box).queryByText(/Another note/)).toBeNull()
    // The current question stays open: the earlier answer is not put on it.
    expect(screen.getByText('your answer is needed')).toBeInTheDocument()
  })

  it('draws nothing when no answer was left behind', () => {
    draw({ ticks: {}, answers: {}, copied: {} })
    expect(document.querySelector('[data-block="earlier"]')).toBeNull()
  })
})


describe('a comment that stands on an earlier version', () => {
  const question = NOTE.sections.flatMap((x) => x.blocks).find((b) => b.type === 'choice')!
  const said = (more: Partial<NoteComment>): NoteComment => ({
    id: 'nc_1', note_id: 'nt_aaaa1111', item: question.type === 'choice' ? question.id : '', text: 'only in summer',
    at: '2026-12-01T10:30:00', version: 1, section: 'Ask', label: 'Lamp colour?', ...more,
  })
  const drawWith = (comments: NoteComment[]) => render(
    <NoteEnvProvider value={{ ...BARE_ENV, marks: { ticks: {}, answers: {}, copied: {} },
      comments: { forNote: () => comments, canPost: () => false, post: async () => undefined } }}>
      <NoteBody note={NOTE} />
    </NoteEnvProvider>)

  it('is drawn among the comments from earlier versions, not under the question that has its id and section now', () => {
    drawWith([said({ earlier_version: 1 })])
    // Nothing under the question (with no comment there and no way to write, it draws no button).
    expect(screen.queryByRole('button', { name: 'Comment on: 1. Lamp colour?' })?.textContent ?? '').not.toMatch(/comment/)
    const note = screen.getByRole('button', { name: 'Comment on the note' })
    expect(note).toHaveTextContent('1 comment')
    fireEvent.click(note)
    expect(screen.getByText('Comments from earlier versions')).toBeInTheDocument()
    expect(screen.getByText('only in summer')).toBeInTheDocument()
  })

  it('without the mark it stays under its question, as before', () => {
    drawWith([said({})])
    expect(screen.getByRole('button', { name: 'Comment on: 1. Lamp colour?' })).toHaveTextContent('1 comment')
  })
})
