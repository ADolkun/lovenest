import { expect, it } from 'vitest'

// For the `node` project: each project loads the guard itself.
// No import of the guard here: that would install it, and hide a config that stopped loading it.
it('runs with the network guard that vitest.config.ts installs', () => {
  expect(Reflect.get(globalThis, 'networkGuardInstalled')).toBe(true)
})
