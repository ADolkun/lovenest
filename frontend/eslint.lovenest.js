// lovenest's own lint rules, kept out of eslint.config.js so upstream syncs touch
// two lines of it. They cover the whole tree: fix a hit in newly synced upstream
// code, or allow it here with the reason.
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import js from '@eslint/js'
import { defineConfig } from 'eslint/config'
import betterTailwind from 'eslint-plugin-better-tailwindcss'
import tseslint from 'typescript-eslint'
import buttonHasName from './eslint-rules/button-has-name.js'

// ESLint's cache keys on the config, not on what a rule reads: hash the rule's
// source and the stylesheet the Tailwind rules read, or a change to either passes.
function hash(path) {
  return createHash('sha1')
    .update(readFileSync(new URL(path, import.meta.url)))
    .digest('hex')
}

export default [
  // eslint.config.js reads .ts and .tsx only, and a new script may be either of these.
  ...defineConfig({ files: ['**/*.{mts,cts}'], extends: [js.configs.recommended, tseslint.configs.recommended] }),
  {
    files: ['**/*.{ts,tsx}'],
    plugins: {
      lovenest: { meta: { name: 'lovenest', version: hash('./eslint-rules/button-has-name.js') }, rules: { 'button-has-name': buttonHasName } },
    },
    rules: { 'lovenest/button-has-name': 'error' },
  },
  {
    files: ['**/*.{ts,tsx}'],
    // Tests pass made-up class names to the helpers they test.
    ignores: ['**/*.test.{ts,tsx}'],
    plugins: { 'better-tailwindcss': betterTailwind },
    settings: {
      'better-tailwindcss': { entryPoint: 'src/index.css' },
      'lovenest/stylesheet-hash': hash('./src/index.css'),
    },
    rules: {
      'better-tailwindcss/no-conflicting-classes': 'error',
      'better-tailwindcss/no-unknown-classes': [
        'error',
        {
          ignore: [
            // Written by hand in src/index.css.
            '^securo-.+',
            '^rtl-.+',
            // Upstream markers with no CSS: sonner's documented toaster hook, and
            // a label on the Sankey, whose amounts are masked in JavaScript.
            '^toaster$',
            '^privacy-sensitive$',
          ],
        },
      ],
    },
  },
]
