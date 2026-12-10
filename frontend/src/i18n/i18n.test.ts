import { afterEach, describe, expect, it, vi } from 'vitest'

import { LANG_KEY, locale, setLang, setLangForTests, t, tn, watchLanguage } from '.'

afterEach(() => {
  setLangForTests('en')
  localStorage.removeItem(LANG_KEY)
  vi.unstubAllGlobals()
})

describe('t and tn', () => {
  it('shows the English source, filled, in English', () => {
    expect(t('Language')).toBe('Language')
    expect(tn(1, '{n} task', '{n} tasks')).toBe('1 task')
    expect(tn(3, '{n} task', '{n} tasks')).toBe('3 tasks')
  })

  it('shows the Russian entry in Russian, and English where there is none', () => {
    setLangForTests('ru')
    expect(t('Language')).toBe('Язык')
    expect(t('A text nobody translated, {n}', { n: 2 })).toBe('A text nobody translated, 2')
    expect([1, 2, 5, 21, 22, 25, 11].map((n) => tn(n, '{n} task', '{n} tasks'))).toEqual(
      ['1 задача', '2 задачи', '5 задач', '21 задача', '22 задачи', '25 задач', '11 задач'])
  })
})

describe('watchLanguage', () => {
  it('stops asking for preferences when the watcher is removed', ({ onTestFinished }) => {
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    onTestFinished(() => visibility.mockRestore())
    const read = vi.fn<typeof fetch>().mockResolvedValue(Response.json({ prefs: {} }))
    vi.stubGlobal('fetch', read)
    const stop = watchLanguage()
    onTestFinished(stop)
    document.dispatchEvent(new Event('visibilitychange'))
    expect(read).toHaveBeenCalledTimes(1)
    const signal = read.mock.calls[0]![1]?.signal
    stop()
    expect(signal?.aborted).toBe(true)
    document.dispatchEvent(new Event('visibilitychange'))
    expect(read).toHaveBeenCalledTimes(1)
  })

  it('reloads a tab when another tab picks a different language, and only then', ({ onTestFinished }) => {
    setLangForTests('en')
    const reload = vi.fn()
    vi.stubGlobal('location', { ...window.location, reload })
    localStorage.setItem(LANG_KEY, 'en')
    const stop = watchLanguage()
    onTestFinished(stop)
    window.dispatchEvent(new StorageEvent('storage', { key: LANG_KEY, newValue: 'en' }))
    expect(reload).not.toHaveBeenCalled()
    window.dispatchEvent(new StorageEvent('storage', { key: LANG_KEY, newValue: 'ru' }))
    expect(reload).toHaveBeenCalledTimes(1)
    stop()
    window.dispatchEvent(new StorageEvent('storage', { key: LANG_KEY, newValue: 'ru' }))
    expect(reload).toHaveBeenCalledTimes(1)
  })
})

describe('locale', () => {
  it('is one English locale everywhere: day first, as the app writes its dates', () => {
    setLangForTests('en')
    expect(locale()).toBe('en-GB')
    setLangForTests('ru')
    expect(locale()).toBe('ru-RU')
  })
})

describe('setLang', () => {
  it('falls back to English for dates too, and the tab does not reload over the Russian choice', ({ onTestFinished }) => {
    setLangForTests('ru')
    const reload = vi.fn()
    vi.stubGlobal('location', { ...window.location, reload })
    localStorage.setItem(LANG_KEY, 'ru')
    setLang('en')
    expect(locale()).toBe('en-GB')
    expect(t('Language')).toBe('Language')
    onTestFinished(watchLanguage())
    window.dispatchEvent(new StorageEvent('storage', { key: LANG_KEY, newValue: 'ru' }))
    expect(reload).not.toHaveBeenCalled()
  })
})
