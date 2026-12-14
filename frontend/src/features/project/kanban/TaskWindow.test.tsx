import { useState } from 'react'
import { describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'

// The editor reads its task into state once, like the real one.
vi.mock('./TaskEditor', () => ({
  TaskAddModal: function EditorMock({ existingTask }: { existingTask?: { id: string; title: string } | null }) {
    const [title] = useState(existingTask?.title ?? '')
    return <div>{`editing ${existingTask?.id ?? 'new'}: ${title}`}</div>
  },
}))

// An existing task opens in the three-tab task window; it is keyed by the task the same way.
vi.mock('../../handover/TaskWindow', () => ({
  default: function TaskWindowMock({ existingTask, origin }: { existingTask: { id: string; title: string }; origin: string }) {
    const [title] = useState(existingTask.title)
    return <div>{`window ${existingTask.id}: ${title} (${origin})`}</div>
  },
}))

import { TaskAddModal } from './TaskWindow'

const props = { projectCode: 'alpha', initialStatus: 'todo', onClose: () => {}, onSaved: () => {} }

describe('TaskAddModal', () => {
  it('reads the new task when an open window is handed another one', async () => {
    const { rerender } = render(<TaskAddModal {...props} existingTask={{ id: 'tk_a', title: 'A' } as never} />)
    expect(await screen.findByText('window tk_a: A (board)')).toBeInTheDocument()
    rerender(<TaskAddModal {...props} existingTask={{ id: 'tk_b', title: 'B' } as never} />)
    expect(await screen.findByText('window tk_b: B (board)')).toBeInTheDocument()
  })

  it('keeps the editor\'s own window for a new task', async () => {
    render(<TaskAddModal {...props} />)
    expect(await screen.findByText(/^editing new:/)).toBeInTheDocument()
  })
})
