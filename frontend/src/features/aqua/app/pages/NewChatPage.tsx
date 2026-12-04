/**
 * The «New chat» tab (tk_9eaeace2): a page in the terminal window with a
 * choice of what to start. The "+" menu's «New chat…» opens it.
 *
 * The choices are a list (`startOptions`), so more ways to start join it as
 * rows: today one row per agent this computer has (Claude Code, Codex,
 * OpenCode), each starting exactly as the menu's rows did before. Keys 1–9
 * pick a row.
 */

import type { KeyboardEvent, ReactNode } from 'react'
import { Bot } from 'lucide-react'

import { AGENT_NAME, type AgentCmd } from '../tabs/Plus'
import { t } from '../../../../i18n/scope/aqua'

export interface StartOption { id: string; icon: ReactNode; label: string; description: string; run: () => void }

const ABOUT: Record<AgentCmd, () => string> = {
  claude: () => t('Anthropic’s coding agent: reads the project, edits files, runs commands'),
  codex: () => t('OpenAI’s coding agent for the terminal'),
  opencode: () => t('An open-source coding agent that works with many model providers'),
}

/** The ways to start a chat, in order. Pure: tested on its own. */
export function startOptions(agents: AgentCmd[], start: (a: AgentCmd) => void): StartOption[] {
  return agents.map((a) => ({ id: `agent:${a}`, icon: <Bot size={16} />, label: AGENT_NAME[a], description: ABOUT[a](), run: () => start(a) }))
}

export function NewChatPage({ where, options }: { where: string; options: StartOption[] }) {
  const onKey = (e: KeyboardEvent) => {
    const n = Number(e.key)
    if (!Number.isInteger(n) || n < 1 || n > options.length || e.altKey || e.ctrlKey || e.metaKey) return
    e.preventDefault()
    options[n - 1]!.run()
  }
  return (
    <section className="h-full overflow-auto aq-scroll" aria-label={t('New chat')} data-page="new" onKeyDown={onKey}
      style={{ background: 'var(--aq-panel)', color: 'var(--aq-ink)' }}>
      <div className="mx-auto max-w-[560px] px-16 py-24 flex flex-col gap-12">
        <header className="flex flex-col gap-4">
          <h2 className="m-0 text-14 font-medium">{t('New chat')}</h2>
          <p className="m-0 text-12 aq-ink3">{t('What to start in {where}', { where })}</p>
        </header>
        <div className="flex flex-col gap-2">
          {options.map((o, i) => (
            <button key={o.id} type="button" data-start={o.id} autoFocus={i === 0}
              className="aq-row px-10 py-8 text-12 items-start rounded-[6px]" style={{ border: '1px solid var(--aq-line)' }} onClick={o.run}>
              <span className="mt-[1px] shrink-0 aq-ink3">{o.icon}</span>
              <span className="flex flex-col min-w-0 flex-1">
                <span className="text-13" style={{ color: 'var(--aq-ink)' }}>{o.label}</span>
                <span className="text-11 aq-ink3 leading-[1.35]">{o.description}</span>
              </span>
              <kbd className="aq-kbd shrink-0">{i + 1}</kbd>
            </button>
          ))}
          {!options.length && <p className="m-0 text-12 aq-ink3">{t('No agent is installed on this computer.')}</p>}
        </div>
      </div>
    </section>
  )
}
