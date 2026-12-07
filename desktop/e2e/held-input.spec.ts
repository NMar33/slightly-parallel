import { test, expect, expectLine, lines } from './fixtures'

/**
 * Keys typed before the terminal's view is attached are held and reach the
 * shell in order once it attaches (tk_6eb39d88). Before, they were dropped:
 * the first characters typed into a tab that had just opened were lost.
 *
 * The window attaches in a few hundred milliseconds, sooner than a test can
 * be sure to type. So the test stands between the page and the server: it
 * holds back what the server sends (its «terminal-ready» and the shell's
 * first output) until the line is typed, and counts what the page sent.
 */
test('a line typed before the view is attached reaches the shell whole, in order', async ({ win }) => {
  const { page } = win
  const TEXT = 'echo sp-held-0123456789'
  let release!: () => void
  const released = new Promise<void>((resolve) => { release = resolve })
  const sent: string[] = []
  let sockets = 0
  await page.routeWebSocket(/\/ws\/terminal\//, (socket) => {
    sockets += 1
    const server = socket.connectToServer()
    // To the page: only after the test lets go.
    server.onMessage((message) => { void released.then(() => socket.send(message)) })
    socket.onMessage((message) => {
      if (typeof message === 'string' && message.includes('"type":"input"')) {
        const frame = JSON.parse(message) as { data: string; typed: boolean }
        if (frame.typed) sent.push(frame.data)
      }
      server.send(message)
    })
  })
  await page.reload()

  // Typed the moment the terminal's input exists: its view is not attached.
  await page.getByRole('textbox', { name: 'Terminal input' }).focus()
  await page.keyboard.type(TEXT)
  await page.keyboard.press('Enter')
  expect(sockets, 'the terminal\'s socket goes through the test').toBe(1)
  expect(sent, 'nothing is sent before the view is attached').toEqual([])
  expect((await lines(page)).join('')).not.toContain('sp-held')
  await expect(page.getByText(/Input is stopped/)).toHaveCount(0)

  release()
  await expectLine(page, 'sp-held-0123456789')
  // Every character, once, in the order typed; the Enter last.
  expect(sent.join('')).toBe(`${TEXT}\r`)
  await expect(page.getByText(/Input is stopped/)).toHaveCount(0)
})
