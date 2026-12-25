import { useState } from 'react'
import { useSearchParams } from 'react-router-dom'

import { readAssetView, type AssetGrouping } from '@/lib/asset-view'

const GROUPING_KEY = 'securo.assetsView'
// State of the evidence timeline, which belongs to one wallet and activity.
const TIMELINE_PARAMS = ['event', 'event_source', 'timeline_offset', 'timeline_revision']

function rememberedGrouping(): AssetGrouping {
  try {
    return localStorage.getItem(GROUPING_KEY) === 'assets' ? 'assets' : 'wallets'
  } catch {
    return 'wallets'
  }
}

/** The assets page's place in the URL (Lovenest ADR 0001): a shared link opens where the sender was. */
export function useAssetUrl() {
  const [params, setParams] = useSearchParams()
  const link = readAssetView(params)
  const [remembered, setRemembered] = useState(rememberedGrouping)

  function show(changes: Record<string, string | null>) {
    const next = new URLSearchParams(params)
    if ('wallet' in changes && !('holding' in changes)) next.delete('holding')
    if ('wallet' in changes || 'activity' in changes) {
      for (const key of TIMELINE_PARAMS) next.delete(key)
      const leavesTimeline = link.activity !== 'timeline' || (changes.activity ?? 'timeline') !== 'timeline'
      if (!('asset_id' in changes) && leavesTimeline) next.delete('asset_id')
    }
    // Spell out what an old link meant before its old names are replaced.
    if (link.view) next.set('view', link.view)
    if (link.activity !== 'trades') next.set('activity', link.activity)
    for (const [key, value] of Object.entries(changes)) {
      if (value === null) next.delete(key)
      else next.set(key, value)
    }
    setParams(next)
  }

  function rememberGrouping(view: AssetGrouping) {
    setRemembered(view)
    try {
      localStorage.setItem(GROUPING_KEY, view)
    } catch {
      // Storage unavailable: the grouping just isn't remembered.
    }
  }

  return {
    activity: link.activity,
    grouping: link.view ?? remembered,
    walletId: params.get('wallet'),
    holdingId: params.get('holding'),
    show,
    rememberGrouping,
  }
}
