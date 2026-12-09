import { test, expect, WINDOWS, expectLine, fullSize, lines, ready, typeLine } from './fixtures'

/**
 * The cards of the title row and the Escape key. With the keyboard in the
 * terminal, a card opened by a click, by hover or by the keyboard closes on
 * Escape and the terminal never gets the key: in an agent's chat an Escape
 * stops the agent. `cat -v` in the shell writes every byte it gets, an
 * Escape as «^[».
 */
test('Escape closes a title-row card and no Escape byte reaches the terminal', async ({ win }) => {
  test.skip(WINDOWS, 'cat -v is a POSIX tool')
  const { app, page } = win
  await fullSize(app, page)
  await ready(page)
  await typeLine(page, 'cat -v')
  const input = page.getByRole('textbox', { name: 'Terminal input' })
  const cards: Array<[string, () => Promise<void>]> = [
    ['Clock', () => page.getByRole('button', { name: /^Clock · / }).hover()],
  ]
  if (await page.locator('[data-time-square]').count()) cards.push(['Time by project', () => page.locator('[data-time-square] button').first().hover()])
  // The card is named for the square, «Title-row timer»; the square's own label is its value.
  if (await page.locator('[data-timer-modes-switch]').count()) cards.push(['Title-row timer', () => page.locator('[data-timer-modes-switch]').click()])
  for (const [name, open] of cards) {
    await input.focus()
    await open()
    const card = page.getByRole('group', { name })
    await expect(card).toBeVisible()
    await page.keyboard.press('Escape')
    await expect(card).toBeHidden()
    await page.mouse.move(600, 400)
  }
  await input.focus()
  await page.keyboard.type('after-escape')
  await page.keyboard.press('Enter')
  await expectLine(page, 'after-escape')
  expect((await lines(page)).filter((l) => l.includes('^[')), 'no Escape byte in the terminal').toEqual([])
  await page.keyboard.press('Control+C')
})

/**
 * A click on the clock opens its panel, the calendar over the terminal:
 * Escape closes it, gives the keyboard back to the clock, and the terminal
 * never gets the key.
 */
test('Escape closes the clock panel and no Escape byte reaches the terminal', async ({ win }) => {
  test.skip(WINDOWS, 'cat -v is a POSIX tool')
  const { app, page } = win
  await fullSize(app, page)
  await ready(page)
  await typeLine(page, 'cat -v')
  const input = page.getByRole('textbox', { name: 'Terminal input' })
  const clock = page.getByRole('button', { name: /^Clock · / })
  await input.focus()
  await clock.click()
  const panel = page.getByRole('dialog', { name: 'Calendar and time zones' })
  await expect(panel).toBeVisible()
  // The harness keeps no extra zone: the zones section says where to add one, with no slider.
  await expect(panel.getByRole('region', { name: 'Time zones' })).toBeVisible()
  await expect(panel.getByRole('button', { name: 'Next month' })).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(panel).toBeHidden()
  await expect(clock).toBeFocused()
  // A second open, closed by the clock's own click this time.
  await clock.click()
  await expect(panel).toBeVisible()
  await clock.click()
  await expect(panel).toBeHidden()
  await input.focus()
  await page.keyboard.type('after-panel')
  await page.keyboard.press('Enter')
  await expectLine(page, 'after-panel')
  expect((await lines(page)).filter((l) => l.includes('^[')), 'no Escape byte in the terminal').toEqual([])
  await page.keyboard.press('Control+C')
})
