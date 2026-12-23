import '@testing-library/jest-dom/vitest'

import { configure } from '@testing-library/react'

import { loadDictionaries } from '../i18n'
import { guardConsole } from './consoleGuard'

// waitFor and findBy* give up after 1 second by default. A full run on a busy
// machine takes three times longer than a quiet one, and a page's first answer
// then arrives later than that: the test failed on the wait, not on the page.
configure({ asyncUtilTimeout: 5000 })

// jsdom lacks matchMedia by default; ThemeProvider needs it.
if (typeof window !== 'undefined' && !window.matchMedia) {
  window.matchMedia = (query: string) =>
    ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    }) as MediaQueryList
}

// The Russian dictionaries load on demand in the app (main.tsx); the tests
// switch languages freely, so they have them from the start.
await loadDictionaries()

// React reports duplicate keys and missed act() calls only on the console.
guardConsole('/src/features/agentops/')
