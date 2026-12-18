import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { CopyButton } from './CopyButton'

describe('CopyButton', () => {
  let writeText: ReturnType<typeof vi.fn>
  beforeEach(() => {
    writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
  })

  it('copies, says Copied, and keeps the click from the row it sits in', async () => {
    const onRow = vi.fn()
    render(<div onClick={onRow}><CopyButton text="the path" title="Copy path" label="Copy path" /></div>)
    fireEvent.click(screen.getByRole('button', { name: 'Copy path' }))
    await waitFor(() => expect(screen.getByText('Copied')).toBeInTheDocument())
    expect(writeText).toHaveBeenCalledWith('the path')
    expect(onRow).not.toHaveBeenCalled()
  })

  it('takes the text from a function at the click, and an accessible name of its own', async () => {
    const text = vi.fn(() => 'made late')
    render(<CopyButton text={text} title="tooltip" ariaLabel="Copy: the command" />)
    expect(text).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Copy: the command' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('made late'))
  })

  it('moves nothing on the button when the caller says it another way', async () => {
    const onCopied = vi.fn()
    render(<CopyButton text="x" title="Copy" label="Copy" tick={false} onCopied={onCopied} />)
    fireEvent.click(screen.getByRole('button', { name: 'Copy' }))
    await waitFor(() => expect(onCopied).toHaveBeenCalled())
    expect(screen.queryByText('Copied')).not.toBeInTheDocument()
  })

  it('does not show Copied for a new text when an earlier clipboard write settles late', async () => {
    let finishFirst!: () => void
    writeText.mockImplementationOnce(() => new Promise<void>((resolve) => { finishFirst = resolve }))
    const onCopied = vi.fn()
    const { rerender } = render(
      <CopyButton text="C:\\demo\\folder-a" title="Copy path" label="Copy path" onCopied={onCopied} />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Copy path' }))
    rerender(<CopyButton text="C:\\demo\\folder-b" title="Copy path" label="Copy path" onCopied={onCopied} />)
    finishFirst()
    await Promise.resolve()
    await Promise.resolve()
    expect(screen.getByRole('button', { name: 'Copy path' })).toHaveTextContent('Copy path')
    expect(screen.queryByText('Copied')).not.toBeInTheDocument()
    expect(onCopied).not.toHaveBeenCalled()
  })

  it('does not show Copied for a refreshed function text when an earlier clipboard write settles late', async () => {
    let finishFirst!: () => void
    writeText.mockImplementationOnce(() => new Promise<void>((resolve) => { finishFirst = resolve }))
    const onCopied = vi.fn()
    let report = 'report version 1'
    const { rerender } = render(
      <CopyButton text={() => report} title="Copy report" label="copy for AI" onCopied={onCopied} />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Copy report' }))
    expect(writeText).toHaveBeenCalledWith('report version 1')

    report = 'report version 2'
    rerender(<CopyButton text={() => report} title="Copy report" label="copy for AI" onCopied={onCopied} />)
    finishFirst()
    await Promise.resolve()
    await Promise.resolve()

    expect(screen.getByRole('button', { name: 'Copy report' })).toHaveTextContent('copy for AI')
    expect(screen.queryByText('Copied')).not.toBeInTheDocument()
    expect(onCopied).not.toHaveBeenCalled()
  })

  it('clears an already-shown Copied tick when a function text refreshes to new content', async () => {
    let report = 'report version 1'
    const { rerender } = render(
      <CopyButton text={() => report} title="Copy report" label="copy for AI" />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Copy report' }))
    await waitFor(() => expect(screen.getByText('Copied')).toBeInTheDocument())

    report = 'report version 2'
    rerender(<CopyButton text={() => report} title="Copy report" label="copy for AI" />)
    await waitFor(() => expect(screen.getByText('copy for AI')).toBeInTheDocument())
    expect(screen.queryByText('Copied')).not.toBeInTheDocument()
  })

  it('serializes overlapping clipboard writes so B always lands last when Copied shows for B', async () => {
    let clipboard = ''
    const pending: Array<{ text: string; resolve: () => void }> = []
    writeText.mockImplementation((text: string) => new Promise<void>((resolve) => {
      pending.push({
        text,
        resolve: () => {
          clipboard = text
          resolve()
        },
      })
    }))

    let report = 'report A'
    const { rerender } = render(
      <CopyButton text={() => report} title="Copy report" label="copy for AI" />,
    )

    // Start copy A, update content to B, and immediately click copy B while A is still pending.
    fireEvent.click(screen.getByRole('button', { name: 'Copy report' }))
    expect(pending.map((p) => p.text)).toEqual(['report A'])

    report = 'report B'
    rerender(<CopyButton text={() => report} title="Copy report" label="copy for AI" />)
    fireEvent.click(screen.getByRole('button', { name: 'Copy report' }))

    // B must wait behind A instead of racing ahead and being overwritten by A later.
    expect(pending.map((p) => p.text)).toEqual(['report A'])

    pending.shift()!.resolve()
    await waitFor(() => expect(pending.map((p) => p.text)).toEqual(['report B']))
    expect(clipboard).toBe('report A')
    expect(screen.queryByText('Copied')).not.toBeInTheDocument()

    pending.shift()!.resolve()
    await waitFor(() => expect(screen.getByText('Copied')).toBeInTheDocument())
    expect(clipboard).toBe('report B')
  })
})
