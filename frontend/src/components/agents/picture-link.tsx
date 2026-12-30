import { createContext, useContext, type ReactNode } from 'react'

import { ChatLink } from '@/components/agents/app-link'

const InsideLink = createContext(false)

export function MessageLink({ href, children }: { href?: string; children?: ReactNode }) {
  return (
    <InsideLink.Provider value={true}>
      <ChatLink href={href}>{children}</ChatLink>
    </InsideLink.Provider>
  )
}

/** A picture as a link to it. Inside another link only its words, or they would take that link's click. */
export function PictureLink({ src, alt }: { src?: string; alt?: string }) {
  const insideLink = useContext(InsideLink)
  const words = alt || src
  return insideLink || !src ? words : <ChatLink href={src}>{words}</ChatLink>
}
