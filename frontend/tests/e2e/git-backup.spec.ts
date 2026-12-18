import fs from 'node:fs'
import path from 'node:path'
import { expect, test } from '@playwright/test'

/**
 * Settings › Backups › Git backup in a real browser: the general switch
 * (off as shipped), and under it each project with its own answer, its
 * copy's size and age, and the sum. The demo projects' folders are not git
 * repositories, so the list is an invented one (three demo projects); the
 * copying itself is tested against real repositories in
 * backend/tests/test_gitmirror.py.
 *
 * SP_E2E_SHOT_DIR names a folder for a picture of the block.
 */

const MB = 1024 ** 2
const copies = [
  { projects: ['demo-kitchen'], mirror: '/demo/records/git-backup/kitchen-0a1b2c3d.git', exists: true, bytes: 400 * MB,
    behind_seconds: 600, branches: 39, error: '',
    kept: [{ ref: 'refs/kept/20261217-104000.1797504000/batch/gone', branch: 'batch/gone', days_left: 30, restore: '' }] },
  // Two projects on one repository: one copy, one row, two switches.
  { projects: ['demo-notes', 'demo-site'], mirror: '/demo/records/git-backup/notes-4e5f6a7b.git', exists: true, bytes: 20 * MB,
    behind_seconds: 300, branches: 6, error: '', kept: [] },
  { projects: ['demo-shop'], mirror: '/demo/records/git-backup/shop-8b9c0d1e.git', exists: true, bytes: 100 * MB,
    behind_seconds: 7200, branches: 4, error: '', kept: [] },
]

test('git backup: off for all as shipped; a project gets its own answer and gives it back', async ({ page }) => {
  const own: Record<string, boolean> = {}
  let forAll = false
  let reads = 0
  const state = () => {
    return {
      enabled: forAll, every_minutes: 15, root: '/demo/records/git-backup', root_source: 'data folder', root_error: '', kept_days: 30, stale_seconds: 3600, general: forAll,
      total_bytes: 520 * MB, missing_folders: [], former: [],
      mirrors: copies.map(({ projects, ...rest }) => {
        const members = projects.map((project) => ({ project, own: own[project] ?? null, on: own[project] ?? forAll }))
        return { ...rest, members, copied: members.some((m) => m.on) }
      }),
    }
  }
  // The list follows the general switch as the server has it after saving.
  page.context().on('request', (request) => {
    if (request.method() !== 'POST' || new URL(request.url()).pathname !== '/api/settings') return
    const values = (request.postDataJSON() as { values: Record<string, unknown> }).values
    if (typeof values['mirror.enabled'] === 'boolean') forAll = values['mirror.enabled']
  })
  await page.context().route((url) => url.pathname.startsWith('/api/mirror'), async (route) => {
    if (route.request().method() === 'GET') reads += 1
    if (route.request().method() === 'POST') {
      const project = decodeURIComponent(new URL(route.request().url()).pathname.split('/').pop()!)
      const { enabled } = route.request().postDataJSON() as { enabled: boolean | null }
      if (enabled === null) delete own[project]
      else own[project] = enabled
    }
    await route.fulfill({ json: state() })
  })
  await page.setViewportSize({ width: 1400, height: 900 })
  await page.goto('/settings#backups')

  // The setting as the server ships it: there, named "Git backup", off.
  const general = page.getByRole('checkbox', { name: 'Git backup', exact: true })
  await expect(general).toBeVisible()
  await expect(general).not.toBeChecked()
  const block = page.locator('[data-git-backup]')
  await expect(block.getByText('The switch above is off for all; a project can be turned on here.')).toBeVisible()
  const shop = block.locator('[data-project="demo-shop"]')
  await expect(shop.getByRole('switch')).toHaveAttribute('aria-checked', 'false')
  await expect(shop.locator('[data-whose]')).toHaveText('as for all')
  await expect(block.locator('[data-copy]').filter({ has: page.locator('[data-project="demo-kitchen"]') })).toContainText('400 MB')
  await expect(block.locator('[data-total]')).toHaveText('All copies together: 520 MB')
  // Before anything is on: where the copies would be kept (with default label and copy button), and the setting that chooses another folder.
  await expect(page.locator('[data-place="mirror"] [data-place-text]')).toHaveText('The copies are kept in /demo/records/git-backup (default, inside the data folder)')
  await expect(page.locator('[data-place="mirror"]').getByRole('button', { name: 'Copy path' })).toBeVisible()
  await expect(page.getByRole('textbox', { name: 'Git backup folder', exact: true })).toHaveValue('')
  // Nothing wider than the page.
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1)).toBe(true)

  await shop.getByRole('switch').click()
  await expect(shop.getByRole('switch')).toHaveAttribute('aria-checked', 'true')
  await expect(shop.locator('[data-whose]')).toHaveText('its own answer')
  await expect(block.locator('[data-copy]').filter({ has: page.locator('[data-project="demo-shop"]') }).locator('[data-late]')).toHaveText('copied 2 h ago')
  const dir = process.env.SP_E2E_SHOT_DIR
  if (dir) {
    fs.mkdirSync(dir, { recursive: true })
    await block.scrollIntoViewIfNeeded()
    await page.screenshot({ path: path.join(dir, 'git-backup-settings.png') })
  }
  await shop.getByRole('button', { name: 'Reset demo-shop to the general setting' }).click()
  await expect(shop.getByRole('switch')).toHaveAttribute('aria-checked', 'false')
  await expect(shop.locator('[data-whose]')).toHaveText('as for all')

  // Two projects on one repository: one row of the copy — its folder, size and age said once — with a switch for each.
  const notes = block.locator('[data-project="demo-notes"]')
  const site = block.locator('[data-project="demo-site"]')
  await expect(block.locator('[data-copy]')).toHaveCount(3)
  const shared = block.locator('[data-copy]').filter({ has: page.locator('[data-project="demo-site"]') })
  await expect(shared.locator('[data-project]')).toHaveCount(2)
  await expect(shared.locator('[data-size]')).toHaveCount(1)
  await expect(shared.locator('[data-age]')).toHaveCount(1)
  await expect(shared.getByText('/demo/records/git-backup/notes-4e5f6a7b.git')).toHaveCount(1)
  await site.getByRole('switch').click()
  await expect(site.locator('[data-whose]')).toHaveText('its own answer')
  await expect(notes.getByRole('switch')).toHaveAttribute('aria-checked', 'false')
  await expect(notes.locator('[data-whose]')).toHaveText('as for all')
  await site.getByRole('button', { name: 'Reset demo-site to the general setting' }).click()
  await expect(site.getByRole('switch')).toHaveAttribute('aria-checked', 'false')

  // The general switch, saved: the block follows it at once, without a reload of the page.
  // A second window of Settings is open all along.
  const second = await page.context().newPage()
  await second.goto('/settings#backups')
  const shopThere = second.locator('[data-git-backup] [data-project="demo-shop"]')
  await expect(shopThere.getByRole('switch')).toHaveAttribute('aria-checked', 'false')
  const before = reads
  await general_switch_and_save(page, true)
  try {
    await expect(block.getByText('The switch above is on for all; a project can be left out here.')).toBeVisible()
    await expect(shop.getByRole('switch')).toHaveAttribute('aria-checked', 'true')
    await expect(shop.locator('[data-whose]')).toHaveText('as for all')
    expect(reads).toBeGreaterThan(before)
    // The second window follows the save made in the first, with no reload and nothing clicked there.
    await expect(shopThere.getByRole('switch')).toHaveAttribute('aria-checked', 'true')
    await expect(second.locator('[data-git-backup]').getByText('The switch above is on for all; a project can be left out here.')).toBeVisible()
    // And a project's own answer given in the first: left out here, left out there; reset here, back there.
    await shop.getByRole('switch').click()
    await expect(shop.locator('[data-whose]')).toHaveText('its own answer')
    await expect(shopThere.getByRole('switch')).toHaveAttribute('aria-checked', 'false')
    await expect(shopThere.locator('[data-whose]')).toHaveText('its own answer')
    await shop.getByRole('button', { name: 'Reset demo-shop to the general setting' }).click()
    await expect(shopThere.getByRole('switch')).toHaveAttribute('aria-checked', 'true')
  } finally {
    await general_switch_and_save(page, false)      // as shipped, for the tests after this one
  }
  await expect(block.getByText('The switch above is off for all; a project can be turned on here.')).toBeVisible()
})

async function general_switch_and_save(page: import('@playwright/test').Page, on: boolean): Promise<void> {
  const general = page.getByRole('checkbox', { name: 'Git backup', exact: true })
  const saved = page.waitForResponse((r) => new URL(r.url()).pathname === '/api/settings' && r.request().method() === 'POST')
  if (on) {
    await general.setChecked(true)
  } else {
    // Turning Git backup off is a dangerous change and waits for confirmation before saving.
    await general.click()
    await page.getByRole('dialog', { name: 'Confirm setting change' }).getByRole('button', { name: 'Apply change', exact: true }).click()
  }
  expect((await saved).ok()).toBe(true)
  if (on) await expect(general).toBeChecked()
  else await expect(general).not.toBeChecked()
}
