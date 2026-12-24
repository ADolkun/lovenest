---
paths:
  - "frontend/src/components/**"
  - "frontend/src/pages/**"
---

# Frontend UI

- **Shared primitives first.** Buttons, dialogs, tables, selects and tooltips come from `src/components/ui/` (Radix-backed); compose classes with `cn`, never template strings.
- **Links that look like buttons** are `<Button asChild><Link to="...">` with `Link` from `react-router-dom` (`src/components/balance-details.tsx`).
- **Icon-only controls need an accessible name.** `lovenest/button-has-name` (`frontend/eslint-rules/button-has-name.js`) refuses a `Button` or `button` that holds only elements and no `aria-label`, `title` or possible text; a `title` passes, `aria-label` reads better.
- **Classes must produce CSS.** `frontend/eslint.lovenest.js` refuses unknown and conflicting Tailwind classes in `className` and `cn`/`cva` calls. It and the button rule cover upstream files too: at a sync, fix a hit in new upstream code, or list it with the reason (the class in `eslint.lovenest.js`; for a button, `eslint-disable-next-line lovenest/button-has-name -- <reason>` in a comment).
- **A label under `hidden sm:inline` names nothing on a phone.** Give the button an `aria-label`, or use `sr-only sm:not-sr-only`.
- **Selectable buttons set `aria-pressed`** (`src/components/transactions-view-switcher.tsx`, `src/components/positions-tab.tsx`).
- **Touch targets** that would otherwise be small use `min-h-11` (44px) (`src/components/owned-coin-timeline.tsx`).
- **Feedback uses `toast` from `sonner`.** The single `<Toaster />` is mounted in `src/App.tsx`.
- **Tooltips** need the `TooltipProvider` that `src/App.tsx` mounts; a component test that renders one must wrap it itself (`src/components/transaction-drill-down.test.tsx`).
- **Money is formatted with `formatCurrency`** (`src/lib/format.ts`), which keeps each currency's own precision. Do not hand-roll `toFixed(2)` for currency.
- **Masking.** Balances and amounts on the dashboard, accounts, assets, budgets and goals pages go through `mask` from `usePrivacyMode` (`src/hooks/use-privacy-mode.ts`), so privacy mode hides them.
- **Responsive JS** uses `useIsMobile` (`src/hooks/use-mobile.ts`, 768px); layout differences belong in Tailwind breakpoints.
