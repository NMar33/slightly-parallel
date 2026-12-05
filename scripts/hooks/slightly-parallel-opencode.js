/**
 * OpenCode adapter — automatic verbatim chat capture for Slightly Parallel.
 *
 * Installed by the Setup page into a project's `.opencode/plugin/` folder
 * (values below are baked in at install time). Two sources, both verbatim,
 * both shelled to Slightly Parallel's capture core:
 *
 * - `chat.message` — the user's prompt, at the moment it is sent. This is
 *   a named hook: OpenCode awaits it, and it carries the message parts.
 * - An idle notification, or disposal of a headless run: the plugin asks the server for the
 *   session's messages and takes the last assistant message's text. Bus
 *   events carry message metadata only (`message.updated` has no parts),
 *   so the reply is fetched, not read off the event.
 *
 * At the end of a turn it also hands over the times in the session's
 * messages and in its child sessions (the helpers a task tool starts), so
 * Slightly Parallel can tell the agent's working time from its wait on you,
 * and each message's tokens (Usage).
 *
 * When OpenCode starts (`config`), the standup and map helpers become
 * subagents, sp-standup and sp-map, on the models Settings give.
 *
 * What the capture core answers when a message opens (a command's notice,
 * the id a tagged message was kept under) is added to the message as a
 * synthetic part: the agent reads it, the person's own text stays as typed.
 *
 * A turn whose reply cannot be found closes as a visible gap rather than
 * staying open to swallow the next one. The model never logs anything.
 *
 * Defensive by design: event shapes vary between versions, so every access
 * is optional and every failure is swallowed — capture must never break
 * the session it observes.
 */

const SP = {
  // __SP_CONFIG__ (rewritten by Setup at install time)
  // python: the interpreter as argv words — python3 on Linux and macOS; on
  // Windows the backend's own interpreter by its full path, else `py -3`.
  python: ['python3'],
  captureCli: '/path/to/slightly-parallel/scripts/hooks/capture-cli.py',
  project: 'my-app',
  dataRoot: '/path/to/data-root',
}

const OPEN_WAIT_MS = 15000

// `opencode run` is a run another program (or a script) started, not a chat
// the operator types in: Slightly Parallel records it as a helper, and no
// command in its messages acts. The plugin runs inside that process:
// argv is [runtime, script, …the words typed]. A run when `run` is the
// first word, or when every word before it is a flag fully known here
// (from `opencode --help` 1.19.3). Any other spelling is no helper: never
// guess OpenCode's reading of words we do not know, so an operator's chat
// is never taken for a run (a rare run spelled otherwise is missed).
// The known prefix:
// - a flag in OPENCODE_NO_VALUE_FLAGS, alone;
// - a flag in OPENCODE_VALUE_FLAGS with the next word as its value: a word
//   that is no flag, or a negative number (`--port -1`);
//   `--session run` takes `run` as its value, so no run follows;
// - --name=value for a value flag, and --cors only in that form.
// Unknown flags, short flags with an attached value (`-m12`) or in a group
// (`-cm`), a folder, `--`: no helper.
const OPENCODE_NO_VALUE_FLAGS = new Set(['-h', '--help', '-v', '--version', '--print-logs', '--pure', '--no-replay'])
const OPENCODE_VALUE_FLAGS = new Set([
  '--log-level', '--port', '--hostname', '--mdns-domain', '--replay-limit',
  '-m', '--model', '-s', '--session', '--prompt', '--agent',
])
const OPENCODE_EQ_ONLY_FLAGS = new Set(['--cors'])
const NUMBER = /^-?\d+(\.\d+)?$/
const opencodeRuns = (words) => {
  for (let i = 0; i < words.length; i++) {
    const w = String(words[i])
    if (w === 'run') return true
    if (OPENCODE_NO_VALUE_FLAGS.has(w)) continue
    const eq = w.indexOf('=')
    if (w.startsWith('--') && eq > 2) {
      const name = w.slice(0, eq)
      if (OPENCODE_VALUE_FLAGS.has(name) || OPENCODE_EQ_ONLY_FLAGS.has(name)) continue
      return false
    }
    if (OPENCODE_VALUE_FLAGS.has(w)) {
      if (i + 1 >= words.length) return false
      const value = String(words[i + 1])
      if (value.startsWith('-') && !NUMBER.test(value)) return false
      i++
      continue
    }
    return false
  }
  return false
}
const HELPER = (typeof process !== 'undefined' && Array.isArray(process.argv) && opencodeRuns(process.argv.slice(2))) ? 'opencode-run' : ''

export const SlightlyParallelCapture = async ({ client, directory, $ }) => {
  const seen = new Set()
  const typed = new Map()
  const helperTurns = new Map()
  const cwd = directory || ((typeof process !== 'undefined' && process.cwd) ? process.cwd() : '')

  const textOf = (parts) =>
    (Array.isArray(parts) ? parts : [])
      .filter((p) => p && p.type === 'text' && typeof p.text === 'string' && !p.synthetic && !p.ignored)
      .map((p) => p.text)
      .join('\n')

  // The agent's name: the session id's last 8 characters. Its first ones
  // are the time (ses_eb5cc9…, ses_eb5cc1…): sessions minutes apart shared
  // them and became one agent. Lower case: the rest are letters of both
  // cases, and on macOS and Windows a folder name ignores case.
  // A child session — the one OpenCode's task tool opens for a subagent —
  // gets its prompt from the parent agent, not from the operator: OpenCode
  // fires chat.message for it as for a typed message. Such a session is a
  // helper chat ("opencode-subagent"), its parent the chat that started it:
  // recorded, and no command in it acts. Asked once per session.
  const parents = new Map()
  const parentOf = async (sessionID) => {
    const sid = String(sessionID || '')
    if (!sid) return ''
    if (parents.has(sid)) return parents.get(sid)
    let parent = ''
    try {
      const res = await client.session.get({ path: { id: sid } })
      const info = (res && (res.data || res)) || {}
      parent = String(info.parentID || info.parentId || '')
    } catch {
      /* not known: the operator's chat, as before (never drop a turn on a guess) */
    }
    parents.set(sid, parent)
    return parent
  }
  const agentOf = (sessionID) => 'oc-' + String(sessionID || 'unknown').slice(-8).toLowerCase()

  const run = async (phase, sessionID, text, extra = [], more = null) => {
    try {
      const sid = String(sessionID || 'unknown')
      const parent = HELPER ? '' : await parentOf(sid)
      const helper = HELPER ? { helper: HELPER } : (parent ? { helper: 'opencode-subagent', helper_of: agentOf(parent) } : {})
      // Everything on stdin, as one JSON: as arguments a long paste, and
      // later the times of a long session (every message's, and every
      // helper's), passed the system's limit on a command line — 32 767
      // characters on Windows — the process never started, and the message
      // or the reply was lost without a word.
      const input = JSON.stringify({ text: String(text || ''), ...(more || {}), ...helper })
      const out = await $`${SP.python} ${SP.captureCli} --phase ${phase} --project ${SP.project} --data-root ${SP.dataRoot} --agent ${agentOf(sid)} --json-stdin --tool opencode --session ${sid} --cwd ${cwd} ${extra} < ${new Response(input)}`.quiet()
      return out.text().trim()
    } catch {
      /* capture must never break the session */
    }
    return ''
  }

  // Every time in a session's messages: when each message and each tool
  // part started and ended (epoch ms). Slightly Parallel's turn times read them —
  // the agent's working time, and its helpers' (child sessions).
  const timesOf = (list) => {
    const out = []
    const add = (t) => { if (t && typeof t === 'object') for (const k of ['created', 'completed', 'start', 'end']) if (typeof t[k] === 'number') out.push(t[k]) }
    for (const m of list || []) {
      const info = (m && (m.info || m)) || {}
      add(info.time)
      for (const p of m.parts || info.parts || []) { add(p && p.time); add(p && p.state && p.state.time) }
    }
    return out
  }
  // The files the turn's tool calls changed: edit, write, patch and
  // multiedit parts, by the path they name, in this session after its last
  // user message and in its helpers (child sessions) over the same time.
  const TOUCHING = new Set(['edit', 'write', 'patch', 'multiedit'])
  const touchedOf = (list, sinceMs, out) => {
    for (const m of list || []) {
      const info = (m && (m.info || m)) || {}
      const at = info.time && typeof info.time.created === 'number' ? info.time.created : 0
      if (at && at < sinceMs) continue
      for (const p of m.parts || info.parts || []) {
        if (!p || p.type !== 'tool' || !TOUCHING.has(String(p.tool || ''))) continue
        const input = (p.state && p.state.input) || {}
        const path = String(input.filePath || input.file_path || input.path || '')
        if (path && !out.includes(path)) out.push(path)
      }
    }
    return out
  }
  // The shell calls since the last user message that may make a commit
  // (commit, merge, cherry-pick, revert, rebase, am, pull), as [start, end]
  // in epoch ms: Slightly Parallel gives a commit several chats saw to the one
  // whose call was running when it was made.
  const MAKES_COMMIT = /\bgit\b[^;&|\n]*?\s(?:commit|merge|cherry-pick|revert|rebase|am|pull)\b/
  const commitCallsOf = (list, sinceMs, out) => {
    for (const m of list || []) {
      const info = (m && (m.info || m)) || {}
      const at = info.time && typeof info.time.created === 'number' ? info.time.created : 0
      if (at && at < sinceMs) continue
      for (const p of m.parts || info.parts || []) {
        if (!p || p.type !== 'tool' || String(p.tool || '') !== 'bash') continue
        const input = (p.state && p.state.input) || {}
        const time = (p.state && p.state.time) || {}
        if (!MAKES_COMMIT.test(String(input.command || ''))) continue
        if (typeof time.start === 'number') out.push([time.start, typeof time.end === 'number' ? time.end : Date.now()])
      }
    }
    return out
  }
  // The tokens of each assistant message since the last user message, as
  // OpenCode reports them (info.tokens): Slightly Parallel's usage of the
  // turn, per message, the helpers' (child sessions) named apart.
  const num = (x) => (typeof x === 'number' && isFinite(x) && x > 0 ? Math.round(x) : 0)
  // ``variant``: the reasoning variant the reply ran with (`--variant high`,
  // the model picker's): the assistant message's, else its prompt's.
  const usageOf = (list, sinceMs, helper, out) => {
    let asked = ''
    for (const m of list || []) {
      const info = (m && (m.info || m)) || {}
      if (info.role === 'user') asked = String((info.model && info.model.variant) || info.variant || '')
      const t = info.tokens
      if (info.role !== 'assistant' || !t || typeof t !== 'object' || !info.id) continue
      const time = info.time || {}
      const at = typeof time.created === 'number' ? time.created : 0
      if (at && at < sinceMs) continue
      const cache = (t.cache && typeof t.cache === 'object') ? t.cache : {}
      out.push({
        id: String(info.id), at: typeof time.completed === 'number' ? time.completed : at,
        model: String(info.modelID || (info.model && info.model.modelID) || ''),
        input: num(t.input), output: num(t.output), reasoning: num(t.reasoning),
        cache_read: num(cache.read), cache_write: num(cache.write), helper,
        variant: String(info.variant || asked || ''),
      })
    }
    return out
  }
  const listOf = (res) => (Array.isArray(res) ? res : (res && Array.isArray(res.data) ? res.data : []))
  const sessionTimes = async (sessionID) => {
    const times = { points: [], helpers: [], touched: [], usage: [] }
    const calls = []
    try {
      const own = listOf(await client.session.messages({ path: { id: sessionID } }))
      times.points = timesOf(own)
      let since = 0
      for (const m of own) {
        const info = (m && (m.info || m)) || {}
        if (info.role === 'user' && info.time && typeof info.time.created === 'number') since = Math.max(since, info.time.created)
      }
      touchedOf(own, since, times.touched)
      commitCallsOf(own, since, calls)
      usageOf(own, since, '', times.usage)
      const children = listOf(await client.session.children({ path: { id: sessionID } }))
      for (const c of children) {
        const id = c && (c.id || (c.info && c.info.id))
        if (!id) continue
        const theirs = listOf(await client.session.messages({ path: { id } }))
        times.helpers.push(timesOf(theirs))
        touchedOf(theirs, since, times.touched)
        commitCallsOf(theirs, since, calls)
        usageOf(theirs, since, String(id), times.usage)
      }
      // Only when the session was read: an empty list says "no commit call".
      times.commit_calls = calls
    } catch {
      /* an older OpenCode without these calls: the turn keeps start and end */
    }
    return times
  }

  // The reply to the session's last prompt, as {id, text} — or null when
  // there is none after it (an answer stopped before its first message).
  // It went past the prompt and gave the previous turn's answer as this one's.
  const lastReply = async (sessionID) => {
    try {
      const res = await client.session.messages({ path: { id: sessionID } })
      const list = Array.isArray(res) ? res : (res && Array.isArray(res.data) ? res.data : [])
      for (let i = list.length - 1; i >= 0; i--) {
        const m = list[i] || {}
        const info = m.info || m
        if (info.role === 'user') break
        if (info.role !== 'assistant') continue
        return { id: String(info.id || ''), text: textOf(m.parts || info.parts).trim() }
      }
    } catch {
      /* fall through */
    }
    return null
  }

  const complete = async (sessionID) => {
    const reply = await lastReply(sessionID)
    const key = 'assistant:' + (reply && reply.id ? reply.id : '')
    if (reply && reply.id && seen.has(key)) return
    seen.add(key)
    const { touched, commit_calls, usage, ...times } = await sessionTimes(sessionID)
    await run('complete', sessionID, reply ? reply.text : '', ['--close-if-missing'],
      commit_calls ? { times, touched, commit_calls, usage } : { times, touched, usage })
  }

  const finishHelper = (sessionID) => {
    if (!helperTurns.has(sessionID)) return
    if (!helperTurns.get(sessionID)) {
      helperTurns.set(sessionID, complete(sessionID).finally(() => helperTurns.delete(sessionID)))
    }
    return helperTurns.get(sessionID)
  }

  // The standup and map helpers, as subagents on the models Settings give
  // (Settings › Agents, "in OpenCode"). OpenCode's task tool takes no model:
  // a subagent carries its own. "chat", or no setting, defines none — the
  // helper then runs as `general`, on the chat's model. Read when OpenCode starts.
  const HELPERS = {
    standup: 'Slightly Parallel: writes the daily standup, as the skill daily-standup says.',
    map: 'Slightly Parallel: maps the program, as the skill map-the-program says.',
  }
  const helperAgents = async (cfg) => {
    try {
      const fs = await import('node:fs')
      const settings = JSON.parse(fs.readFileSync(SP.dataRoot + '/settings.json', 'utf8').replace(/^\uFEFF/, ''))
      for (const job of Object.keys(HELPERS)) {
        const model = String((settings[job] && settings[job].model_opencode) || '')
        if (!model || model === 'chat' || !model.includes('/')) continue
        cfg.agent = cfg.agent || {}
        cfg.agent['sp-' + job] = { ...(cfg.agent['sp-' + job] || {}), mode: 'subagent', model, description: HELPERS[job] }
      }
    } catch {
      /* no settings yet: no helper subagents */
    }
  }

  return {
    config: async (cfg) => {
      if (cfg && typeof cfg === 'object') await helperAgents(cfg)
    },
    // A custom command (/name arguments): OpenCode writes the command's
    // template, filled in, as the message's text before chat.message fires.
    // The operator typed "/name arguments", and only that is theirs: a tag
    // in the template is no command of theirs (Claude Code's hook, too, gets
    // the typed line, not the command's body). Kept here, read once by the
    // chat.message that follows in the same session.
    'command.execute.before': async (input) => {
      try {
        const sessionID = input && input.sessionID
        const name = String((input && input.command) || '').trim()
        if (sessionID && name) typed.set(String(sessionID), ('/' + name + ' ' + String((input && input.arguments) || '')).trim())
      } catch {
        /* never throw into the host */
      }
    },
    'chat.message': async (input, output) => {
      try {
        const msg = (output && output.message) || {}
        const sessionID = (input && input.sessionID) || msg.sessionID
        const key = 'user:' + (msg.id || (input && input.messageID) || '')
        if (key !== 'user:' && seen.has(key)) return
        seen.add(key)
        const command = typed.get(String(sessionID || ''))
        typed.delete(String(sessionID || ''))
        const text = command || textOf(output && output.parts)
        if (!text.trim()) return
        if (HELPER && sessionID) helperTurns.set(sessionID, null)
        // OpenCode waits for this hook before it sends the prompt: a capture
        // that hangs (a stalled disk) must not hold the prompt. Past the wait
        // the notice is left out; the capture itself still finishes.
        const notice = await Promise.race([
          run('open', sessionID, text),
          new Promise((done) => setTimeout(() => done(''), OPEN_WAIT_MS)),
        ])
        const parts = output && output.parts
        const first = Array.isArray(parts) && parts.find((p) => p && p.type === 'text')
        if (notice && first) {
          // After the person's part: an id that sorts after its own.
          parts.push({ ...first, id: String(first.id || '') + 'sp', text: notice, synthetic: true })
        }
      } catch {
        /* never throw into the host */
      }
    },
    event: async ({ event }) => {
      try {
        const { sessionID, status } = (event && event.properties) || {}
        if (!sessionID) return
        const idle = event.type === 'session.idle'
        if (HELPER) {
          if (idle || (event.type === 'session.status' && status?.type === 'idle')) await finishHelper(sessionID)
        } else if (idle) {
          await complete(sessionID)
        }
      } catch {
        /* never throw into the host */
      }
    },
    dispose: async () => {
      if (!helperTurns.size) return
      // OpenCode awaits disposal, while the event bus starts handlers without
      // awaiting them. Drain each started or undelivered helper turn once.
      let timeout
      try {
        await Promise.race([
          Promise.allSettled(Array.from(helperTurns.keys(), finishHelper)),
          new Promise(resolve => { timeout = setTimeout(resolve, OPEN_WAIT_MS) }),
        ])
      } finally {
        clearTimeout(timeout)
      }
    },
  }
}
