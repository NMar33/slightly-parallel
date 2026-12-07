// One Chromium profile per fresh server. Render marks use the page clock.
const { createRequire } = require('node:module')
const path = require('node:path')
const { chromium } = createRequire(path.resolve(__dirname, '../../frontend/package.json'))('@playwright/test')

const PAGE_TIMEOUT_MS = 120_000

async function main() {
  const [origin, expected] = process.argv.slice(2)
  const browser = await chromium.launch({headless: true})
  try {
    const context = await browser.newContext({locale: 'en-GB', viewport: {width: 1440, height: 1000}})
    const page = await context.newPage()
    await page.addInitScript(() => {
      const selectors = {
        overview: '.dash-overview',
        day_chart: '[data-testid="home-day"] svg[role="img"]',
        year_chart: 'svg[aria-label^="The last year, per day"]',
        kanban: '[aria-label^="Edit task: Synthetic task"]',
      }
      const edited = sessionStorage.getItem('bench-edited-id')
      if (edited) selectors.kanban = '[data-task-id="' + CSS.escape(edited) + '"][aria-label="Edit task: Synthetic task edited"]'
      window.renderMarks = {}
      function check() {
        for (const [name, selector] of Object.entries(selectors)) {
          if (name in window.renderMarks || !document.querySelector(selector)) continue
          window.renderMarks[name] = null
          requestAnimationFrame(() => requestAnimationFrame(() => { window.renderMarks[name] = performance.now() }))
        }
      }
      new MutationObserver(check).observe(document, {childList: true, subtree: true, attributes:true, attributeFilter:["aria-label"]})
    })
    const cases = []
    for (const phase of ['first', 'warm', 'after_edit']) {
      if (phase === 'after_edit') {
        const target = await page.locator('[data-task-id][aria-label^="Edit task: Synthetic task"]').first().getAttribute('data-task-id')
        if (!target) throw Error('missing task to edit')
        await page.evaluate(id => sessionStorage.setItem('bench-edited-id', id), target)
        const response = await page.request.post(origin + '/api/tasks/' + encodeURIComponent(target) + '/update', {
          headers: {Origin: origin}, data: {actor:'operator',title:'Synthetic task edited'},
        })
        if (!response.ok()) throw Error('scratch edit returned ' + response.status())
      }
      const times = {}
      for (const [route, marks] of [['/', ['overview','day_chart','year_chart']], ['/kanban?board=bench',['kanban']]]) {
        await page.goto(origin + route, {waitUntil:'commit', timeout: PAGE_TIMEOUT_MS})
        await page.waitForFunction(keys => keys.every(k => window.renderMarks?.[k] > 0), marks, {timeout: PAGE_TIMEOUT_MS})
        Object.assign(times, await page.evaluate(() => window.renderMarks))
      }
      const taskList = await page.evaluate(async () => {
        const start = performance.now()
        const response = await fetch('/api/tasks?project=bench&limit=3000', {cache:'no-store'})
        const body = await response.arrayBuffer()
        const ms = performance.now() - start
        if (!response.ok) throw Error('task list HTTP ' + response.status)
        const tasks = JSON.parse(new TextDecoder().decode(body)).tasks
        const id = sessionStorage.getItem('bench-edited-id')
        if (id && !tasks.some(task => task.id === id && task.title === 'Synthetic task edited')) {
          throw Error('task list still holds the previous version for ' + id)
        }
        return {ms, rows:tasks.length, bytes:body.byteLength, edited:id}
      })
      if (taskList.rows !== Number(expected)) throw Error('wrong task count ' + taskList.rows)
      cases.push({phase, milliseconds:{...times, tasks_http:taskList.ms}, rows:taskList.rows, bytes:taskList.bytes, edited:taskList.edited})
    }
    console.log(JSON.stringify(cases))
  } finally {
    await browser.close()
  }
}
main().catch(e => { console.error(e); process.exitCode = 1 })
