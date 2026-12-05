import { useLayoutEffect } from 'react'
import { mix, readable, windowVars, type Scheme } from '../terminal/schemes'
import './dashboardStyle.css'

export function DashboardStyle({ scheme }: { scheme: Scheme }) {
  useLayoutEffect(() => {
    const body = document.body
    body.dataset.dashboardStyle = 'aqua'
    const variables = windowVars(scheme)
    variables['--status-info'] = scheme.ansi[4]!
    // Small status labels appear both on bare panels and on tinted badges.
    for (const token of ['status-red','status-green','status-amber','status-info','brand']) {
      const colour = variables['--'+token]!
      const surface = variables['--bg-surface']!
      variables['--'+token+'-ink'] = readable(colour, [surface, variables['--bg-base']!, mix(colour,surface,0.14)])
    }
    const previous = new Map<string,string>()
    for (const [name,value] of Object.entries(variables)) {
      const prop = name === 'colorScheme' ? 'color-scheme' : name
      previous.set(prop,body.style.getPropertyValue(prop))
      body.style.setProperty(prop,value)
    }
    return () => {
      delete body.dataset.dashboardStyle
      for (const [key,value] of previous) body.style.setProperty(key,value)
    }
  }, [scheme])
  return null
}
