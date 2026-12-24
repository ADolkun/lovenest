// lovenest's own lint rules, kept out of eslint.config.js so upstream syncs touch
// two lines of it. They cover the whole tree: fix a hit in newly synced upstream
// code, or allow it here with the reason.
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import betterTailwind from 'eslint-plugin-better-tailwindcss'
import buttonHasName from './eslint-rules/button-has-name.js'

// ESLint's cache notices a changed local rule only through the plugin's version.
const ruleHash = createHash('sha1')
  .update(readFileSync(new URL('./eslint-rules/button-has-name.js', import.meta.url)))
  .digest('hex')

export default [
  {
    files: ['**/*.{ts,tsx}'],
    plugins: {
      lovenest: { meta: { name: 'lovenest', version: ruleHash }, rules: { 'button-has-name': buttonHasName } },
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
