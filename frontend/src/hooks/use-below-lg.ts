import { useSyncExternalStore } from 'react'

const QUERY = '(max-width: 1023px)'

function subscribe(notify: () => void) {
  const media = window.matchMedia(QUERY)
  media.addEventListener('change', notify)
  return () => media.removeEventListener('change', notify)
}

/** Narrower than Tailwind's `lg`. */
export function useBelowLg(): boolean {
  return useSyncExternalStore(subscribe, () => window.matchMedia(QUERY).matches)
}
