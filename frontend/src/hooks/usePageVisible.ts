import { useEffect, useState } from 'react'

/**
 * Is the page on screen? False while its tab or window is hidden: a poll
 * or a clock that only feeds what the operator sees pauses then.
 */
export function usePageVisible(): boolean {
  const [visible, setVisible] = useState(() => typeof document === 'undefined' || document.visibilityState !== 'hidden')
  useEffect(() => {
    const on = () => setVisible(document.visibilityState !== 'hidden')
    document.addEventListener('visibilitychange', on)
    return () => document.removeEventListener('visibilitychange', on)
  }, [])
  return visible
}
