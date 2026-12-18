import { expect, test } from '@playwright/test'

/**
 * Settings layout geometry in headless Chromium:
 * - At 1280px and 900px, every setting row uses a two-column grid where the
 *   text/description stays strictly to the left of the fixed-width control
 *   column (zero bounding-box intersection between any control and row text).
 * - On narrow viewports (< 768px), the control stacks cleanly beneath the
 *   description with zero overlap.
 */

interface RowCheck {
  key: string
  overlaps: string[]
  stacked: boolean
  sideBySide: boolean
  controlOverflowsCard: boolean
}

for (const lang of ['en', 'ru'] as const) {
  test(`settings rows never overlap controls and text at 1280, 900, and narrow widths (${lang})`, async ({ page }) => {
    await page.addInitScript((chosen) => {
      window.localStorage.setItem('sp-lang', chosen)
    }, lang)
    // Keep the language choice local to this test so the shared E2E backend prefs never change.
    await page.route((url) => url.pathname === '/api/prefs', async (route) => {
      if (route.request().method() === 'GET') {
        await route.fulfill({ json: { prefs: { 'sp-lang': lang } } })
        return
      }
      await route.fulfill({ json: { ok: true } })
    })

    await page.setViewportSize({ width: 1280, height: 900 })
    await page.goto('/settings')
    await expect(page.getByRole('heading', { level: 1, name: lang === 'ru' ? 'Настройки' : 'Settings' })).toBeVisible()
    await expect(page.locator('[data-setting-row]').first()).toBeVisible()

    for (const width of [1280, 900, 640] as const) {
      await page.setViewportSize({ width, height: 900 })
      await page.waitForTimeout(50)

      const report = await page.evaluate(() => {
        const intersect = (a: DOMRect, b: DOMRect) => {
          const x = Math.max(0, Math.min(a.right, b.right) - Math.max(a.left, b.left))
          const y = Math.max(0, Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top))
          return x * y
        }

        const rows: RowCheck[] = []
        for (const row of Array.from(document.querySelectorAll<HTMLElement>('[data-setting-row]'))) {
          const key = row.dataset.settingRow ?? '(unknown)'
          const textEl = row.querySelector<HTMLElement>('[data-setting-text]')
          const ctrlEl = row.querySelector<HTMLElement>('[data-setting-control]')
          if (!textEl || !ctrlEl) continue
          const card = row.closest('section')
          const cardRect = card?.getBoundingClientRect()
          const textRect = textEl.getBoundingClientRect()
          const ctrlRect = ctrlEl.getBoundingClientRect()

          const controls = Array.from(ctrlEl.querySelectorAll<HTMLElement>('input, select, button, label, [role="radiogroup"]'))
          const targets = controls.length > 0 ? controls : [ctrlEl]
          const textParts = Array.from(textEl.querySelectorAll<HTMLElement>('h2, p, span, code, button'))
          const textTargets = textParts.length > 0 ? textParts : [textEl]

          const overlaps: string[] = []
          for (const c of targets) {
            const cr = c.getBoundingClientRect()
            if (cr.width === 0 || cr.height === 0) continue
            if (intersect(cr, textRect) > 0.5) {
              overlaps.push(`${c.tagName.toLowerCase()} overlaps text box`)
            }
            for (const t of textTargets) {
              const tr = t.getBoundingClientRect()
              if (tr.width === 0 || tr.height === 0) continue
              if (intersect(cr, tr) > 0.5) {
                overlaps.push(`${c.tagName.toLowerCase()} overlaps ${t.tagName.toLowerCase()}`)
              }
            }
          }

          const controlOverflowsCard = Boolean(
            cardRect && (ctrlRect.right > cardRect.right + 1 || ctrlRect.left < cardRect.left - 1),
          )
          rows.push({
            key,
            overlaps,
            sideBySide: ctrlRect.left >= textRect.right - 1,
            stacked: ctrlRect.top >= textRect.bottom - 1,
            controlOverflowsCard,
          })
        }

        const envOverlaps: string[] = []
        for (const row of Array.from(document.querySelectorAll<HTMLElement>('[data-env-row]'))) {
          const key = row.dataset.envRow ?? ''
          const parts = Array.from(row.children) as HTMLElement[]
          for (let i = 0; i < parts.length; i++) {
            for (let j = i + 1; j < parts.length; j++) {
              const a = parts[i].getBoundingClientRect()
              const b = parts[j].getBoundingClientRect()
              if (a.width > 0 && b.width > 0 && intersect(a, b) > 0.5) {
                envOverlaps.push(`${key}: col ${i} overlaps col ${j}`)
              }
            }
          }
        }

        const horizontalOverflow = document.documentElement.scrollWidth - document.documentElement.clientWidth
        return { rows, envOverlaps, horizontalOverflow }
      })

      expect(report.rows.length).toBeGreaterThan(10)
      expect(report.horizontalOverflow, `horizontal overflow at ${width}px (${lang})`).toBeLessThanOrEqual(1)
      expect(report.envOverlaps, `environment row overlaps at ${width}px (${lang})`).toEqual([])

      for (const r of report.rows) {
        expect(r.overlaps, `overlap in ${r.key} at ${width}px (${lang})`).toEqual([])
        expect(r.controlOverflowsCard, `control overflow in ${r.key} at ${width}px (${lang})`).toBe(false)
        if (width >= 900) {
          expect(r.sideBySide, `expected two columns for ${r.key} at ${width}px (${lang})`).toBe(true)
        } else {
          expect(r.stacked, `expected stacked control below text for ${r.key} at ${width}px (${lang})`).toBe(true)
        }
      }
    }
  })
}
