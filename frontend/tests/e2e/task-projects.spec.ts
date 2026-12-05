import { randomUUID } from 'node:crypto'
import { expect, test } from '@playwright/test'

const HOME = 'pdr-framework-dev'
const OTHER = 'beta-corp'

test('the Projects row shares a task and requires an explicit replacement to remove its home', async ({ page, request }) => {
  const title = `A task shared from a single project board ${randomUUID()}`
  await request.get('/api/health', { headers: { 'Sec-Fetch-Site': 'same-origin' } })
  const created = await request.post('/api/tasks', {
    data: { project: HOME, title, status: 'todo', actor: 'operator' },
  })
  expect(created.ok(), await created.text()).toBeTruthy()
  const id = (await created.json()).metadata.id

  await page.goto(`/project/${HOME}#tasks`)
  const card = page.getByRole('button', { name: `Edit task: ${title}`, exact: true })
  const dialog = page.getByRole('dialog', { name: 'Edit task' })
  const row = dialog.getByRole('group', { name: 'Projects', exact: true })
  const save = dialog.getByRole('button', { name: 'Save', exact: true })
  await card.click()
  await expect(row).toHaveCount(1)
  await expect(row.getByTitle('Home project, where the task is stored')).toHaveText(HOME)
  await row.getByRole('button', { name: 'Add a project', exact: true }).click()
  await row.getByRole('searchbox', { name: 'Search projects', exact: true }).fill(OTHER)
  await row.getByRole('button', { name: OTHER, exact: true }).click()
  // Give the board a slow refresh so reopening exercises the cached task.
  await page.route(url => url.pathname === '/api/tasks' && url.searchParams.get('project') === HOME, async route => {
    await new Promise(resolve => setTimeout(resolve, 2000))
    await route.continue()
  }, { times: 1 })
  await save.click()
  await expect(dialog).toBeHidden()

  let task = (await (await request.get(`/api/tasks/${id}`)).json()).metadata
  expect([task.project, task.projects]).toEqual([HOME, `${HOME},${OTHER}`])

  await card.click()
  await expect(row.getByRole('button', { name: `Remove ${OTHER}`, exact: true })).toBeVisible()
  await row.getByRole('button', { name: `Remove ${HOME}`, exact: true }).click()
  await expect(row.getByTitle('Home project, where the task is stored')).toHaveText(HOME)
  await row.getByRole('searchbox', { name: 'Search projects', exact: true }).fill(OTHER)
  await row.getByRole('button', { name: OTHER, exact: true }).click()
  await expect(row.getByTitle('Home project, where the task is stored')).toHaveText(OTHER)
  await save.click()
  await expect(dialog).toBeHidden()

  task = (await (await request.get(`/api/tasks/${id}`)).json()).metadata
  expect([task.project, task.projects]).toEqual([OTHER, OTHER])
})

test('a refused home change leaves the task and its other edits untouched', async ({ page, request }) => {
  const title = `A closed task keeps its home ${randomUUID()}`
  await request.get('/api/health', { headers: { 'Sec-Fetch-Site': 'same-origin' } })
  const created = await request.post('/api/tasks', {
    data: { project: HOME, title, status: 'todo', actor: 'operator' },
  })
  expect(created.ok(), await created.text()).toBeTruthy()
  const id = (await created.json()).metadata.id

  await page.goto(`/project/${HOME}#tasks`)
  await page.getByRole('button', { name: `Edit task: ${title}`, exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Edit task' })
  const row = dialog.getByRole('group', { name: 'Projects', exact: true })
  const closed = await request.post(`/api/tasks/${id}/update`, { data: { status: 'done', actor: 'operator' } })
  expect(closed.ok(), await closed.text()).toBeTruthy()

  await dialog.getByRole('textbox', { name: 'Title', exact: true }).fill('An edit that should not land')
  await row.getByRole('button', { name: `Remove ${HOME}`, exact: true }).click()
  await row.getByRole('searchbox', { name: 'Search projects', exact: true }).fill(OTHER)
  await row.getByRole('button', { name: OTHER, exact: true }).click()
  await dialog.getByRole('button', { name: 'Save', exact: true }).click()
  await expect(row.getByRole('alert')).toContainText('a closed task is not moved')

  const task = (await (await request.get(`/api/tasks/${id}`)).json()).metadata
  expect([task.project, task.projects, task.status, task.title]).toEqual([HOME, HOME, 'done', title])
})

test('a stale home selection keeps the project added by another editor', async ({ page, request }) => {
  const title = `Project edits from two windows ${randomUUID()}`
  const shared = 'alpha-labs'
  await request.get('/api/health', { headers: { 'Sec-Fetch-Site': 'same-origin' } })
  const created = await request.post('/api/tasks', {
    data: { project: HOME, projects: `${HOME},${OTHER}`, title, status: 'todo', actor: 'operator' },
  })
  expect(created.ok(), await created.text()).toBeTruthy()
  const id = (await created.json()).metadata.id

  await page.goto(`/project/${HOME}#tasks`)
  await page.getByRole('button', { name: `Edit task: ${title}`, exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Edit task' })
  const row = dialog.getByRole('group', { name: 'Projects', exact: true })
  await row.getByRole('button', { name: `Remove ${HOME}`, exact: true }).click()
  await row.getByRole('searchbox', { name: 'Search projects', exact: true }).fill(OTHER)
  await row.getByRole('button', { name: OTHER, exact: true }).click()

  const added = await request.post(`/api/tasks/${id}/update`, {
    data: { projects: `${HOME},${OTHER},${shared}`, actor: 'operator' },
  })
  expect(added.ok(), await added.text()).toBeTruthy()
  await dialog.getByRole('button', { name: 'Save', exact: true }).click()
  await expect(row.getByRole('alert')).toContainText('projects changed while this window was open')

  const task = (await (await request.get(`/api/tasks/${id}`)).json()).metadata
  expect([task.project, task.projects]).toEqual([HOME, `${HOME},${OTHER},${shared}`])
})
