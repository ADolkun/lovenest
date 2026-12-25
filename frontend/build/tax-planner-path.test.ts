import { describe, expect, it } from 'vitest'

import { TAX_PLANNER_PATH } from './tax-planner-path'

// Workbox matches its navigation denylist against the path plus the query.
describe('TAX_PLANNER_PATH', () => {
  it.each(['/tax', '/tax/', '/tax?year=2026', '/tax/?year=2026', '/tax/static/styles.css'])(
    'leaves %s to the server',
    (url) => {
      expect(TAX_PLANNER_PATH.test(url)).toBe(true)
    },
  )

  it.each(['/', '/taxes', '/tax-planner', '/assets/tax', '/transactions?q=/tax/'])(
    'leaves %s to the app shell',
    (url) => {
      expect(TAX_PLANNER_PATH.test(url)).toBe(false)
    },
  )
})
