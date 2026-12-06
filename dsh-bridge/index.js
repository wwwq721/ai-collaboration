/**
 * AI collaboration bridge for DeepSeek Harness.
 *
 * Host-only plugin: it serves a bounded loopback protocol so the
 * ai-collaboration package can address a DSH original chat and deliver a
 * message. It owns no business state: DSH's own Session service remains the
 * source of truth for sessions, titles, queueing and idempotency.
 */
import { createHash, randomBytes, timingSafeEqual } from 'node:crypto'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

export const name = 'ai-collaboration-dsh-bridge'

const PROTOCOL = 1
const VERSION = '2026.12.6-dsh-bridge'
const MAX_BODY = 65536
const SKILL_NAME = 'ai-collaboration'
const HERE = path.dirname(fileURLToPath(import.meta.url))

/**
 * The package root is the directory holding both `scripts/send.py` and
 * `SKILL.md`. A linked install sits inside the checkout, so its parent is the
 * root; a copied install has no package around it and yields null.
 */
function packageRoot() {
  for (const base of [HERE, fs.realpathSync.native(HERE)]) {
    const root = path.dirname(base)
    if (fs.existsSync(path.join(root, 'scripts', 'send.py'))
      && fs.existsSync(path.join(root, 'SKILL.md'))) return root
  }
  return null
}

function skillContent(root) {
  let text
  try {
    text = fs.readFileSync(path.join(HERE, 'skill', 'SKILL.md'), 'utf8')
  } catch (error) {
    console.warn('[ai-collaboration-bridge] skill document unavailable:', error?.code ?? 'error')
    return null
  }
  return text.split('{{package_root}}').join(root ?? '未知，先向用户确认 send.ps1 所在目录')
}

/**
 * Register the outbound half of the collaboration as a runtime skill, so every
 * DSH Agent sees how to address and send a message without the user restating
 * it. The bridge keeps working when the skills service is absent.
 */
function registerSkill(ctx) {
  let skills
  try {
    skills = typeof ctx.get === 'function' ? ctx.get('skills') : undefined
  } catch {
    skills = undefined
  }
  if (skills === undefined || typeof skills.register !== 'function') {
    console.warn('[ai-collaboration-bridge] skills service unavailable; skill not registered')
    return
  }
  const content = skillContent(packageRoot())
  if (content === null) return
  const definition = {
    name: SKILL_NAME,
    description: '用本机协作包给另一台设备或另一个软件的原聊天发信，并判读回执。',
    whenToUse: '要联系别的电脑或别的软件里的 AI（Codex、WorkBuddy、Minis、DSH），'
      + '或收到以【A2A 来信】开头的消息需要回信时。',
    source: 'runtime',
    invocation: { modelInvocable: true, userInvocable: true },
    content,
  }
  try {
    if (typeof ctx.effect === 'function') ctx.effect(() => skills.register(definition))
    else skills.register(definition)
  } catch (error) {
    console.warn('[ai-collaboration-bridge] skill not registered:', error?.code ?? 'error')
  }
}

function expand(value, fallback) {
  if (typeof value !== 'string' || value === '') return fallback
  return value
    .replace(/^~(?=$|[\\/])/, os.homedir())
    .replace(/%([^%]+)%/g, (whole, key) => process.env[key] ?? whole)
}

function dataHome() {
  return process.env.LOCALAPPDATA || path.join(os.homedir(), '.local', 'share')
}

function defaults(config) {
  const base = path.join(dataHome(), 'ai-collaboration')
  return {
    tokenFile: expand(config?.tokenFile, path.join(base, 'dsh-bridge.token')),
    stateFile: expand(config?.stateFile, path.join(base, 'dsh-bridge.json')),
    clientTimeZone: typeof config?.clientTimeZone === 'string' && config.clientTimeZone
      ? config.clientTimeZone
      : undefined,
  }
}

function ensurePrivateDirectory(file) {
  const directory = path.dirname(file)
  fs.mkdirSync(directory, { recursive: true, mode: 0o700 })
  return directory
}

/** Read the shared token, generating one on first activation. Never logs it. */
function loadToken(file) {
  ensurePrivateDirectory(file)
  try {
    const existing = fs.readFileSync(file, 'utf8').trim()
    if (existing !== '') return existing
  } catch (error) {
    if (error?.code !== 'ENOENT') throw error
  }
  const token = randomBytes(32).toString('base64url')
  const temporary = `${file}.${process.pid}.tmp`
  fs.writeFileSync(temporary, token + '\n', { mode: 0o600 })
  fs.renameSync(temporary, file)
  return token
}

function writeState(file, value) {
  try {
    ensurePrivateDirectory(file)
    const temporary = `${file}.${process.pid}.tmp`
    fs.writeFileSync(temporary, JSON.stringify(value, null, 2) + '\n', { mode: 0o600 })
    fs.renameSync(temporary, file)
  } catch (error) {
    console.warn('[ai-collaboration-bridge] state file not written:', error?.code ?? 'error')
  }
}

function digest(value) {
  return createHash('sha256').update(String(value)).digest()
}

function tokenMatches(provided, expected) {
  if (typeof provided !== 'string' || provided === '') return false
  const left = digest(provided)
  const right = digest(expected)
  return left.length === right.length && timingSafeEqual(left, right)
}

function isLoopbackHostname(hostname) {
  const name = hostname.toLowerCase()
  if (name === 'localhost' || name === '::1' || name === '[::1]') return true
  const parts = name.split('.')
  return parts.length === 4 && parts[0] === '127'
    && parts.every(part => /^\d{1,3}$/.test(part) && Number(part) <= 255)
}

/** Defense in depth; the shared token is the authentication. */
function trustedRequest(req) {
  const host = req.headers.host
  if (typeof host !== 'string' || host === '') return false
  let hostUrl
  try {
    hostUrl = new URL(`http://${host}`)
  } catch {
    return false
  }
  if (!isLoopbackHostname(hostUrl.hostname)) return false
  if (req.headers['sec-fetch-site'] === 'cross-site') return false
  const origin = req.headers.origin
  if (typeof origin === 'string') {
    try {
      if (new URL(origin).hostname !== hostUrl.hostname) return false
    } catch {
      return false
    }
  }
  return true
}

async function readJson(req) {
  const chunks = []
  let total = 0
  for await (const chunk of req) {
    const buffer = typeof chunk === 'string' ? Buffer.from(chunk) : chunk
    total += buffer.length
    if (total > MAX_BODY) throw new Error('body-too-large')
    chunks.push(buffer)
  }
  if (total === 0) throw new Error('empty-body')
  const value = JSON.parse(Buffer.concat(chunks).toString('utf8'))
  if (typeof value !== 'object' || value === null || Array.isArray(value)) throw new Error('bad-body')
  return value
}

function writeJson(res, status, value) {
  const body = JSON.stringify(value)
  res.writeHead(status, {
    'content-type': 'application/json; charset=utf-8',
    'cache-control': 'no-store',
    'content-length': Buffer.byteLength(body),
  })
  res.end(body)
}

function fail(res, status, message, state = 'not_sent') {
  writeJson(res, status, { ok: false, state, error: message })
}

function titleOf(summary) {
  const value = summary?.projections?.values?.title
  return typeof value === 'string' && value !== '' ? value : ''
}

function chatOf(summary) {
  return {
    sessionId: summary.sessionId,
    title: titleOf(summary),
    running: summary.running === true,
    blank: summary.blank === true,
    cwd: typeof summary.cwd === 'string' ? summary.cwd : undefined,
    updatedAt: typeof summary.updatedAt === 'number' ? summary.updatedAt : undefined,
  }
}

function isOrdinaryRoot(summary) {
  return summary?.origin !== 'subagent'
}

function errorStatus(error) {
  const code = typeof error?.code === 'string' ? error.code : ''
  if (code === 'session/not-found') return 404
  if (code === 'session/agent-busy') return 409
  if (code === 'gateway/bad-request' || code === 'session/invalid-time-zone') return 400
  return 500
}

export function apply(ctx, rawConfig) {
  const config = defaults(rawConfig)
  registerSkill(ctx)
  let token
  try {
    token = loadToken(config.tokenFile)
  } catch (error) {
    console.error('[ai-collaboration-bridge] token file unavailable:', error?.code ?? 'error')
    return
  }
  const inject = ctx.inject
  if (typeof inject !== 'function') {
    console.error('[ai-collaboration-bridge] ctx.inject unavailable; bridge not mounted')
    return
  }
  inject.call(ctx, ['webServer', 'sessionController'], (injected) => {
    const webServer = injected.get('webServer')
    const sessions = injected.get('sessionController')
    if (webServer === undefined || typeof webServer.register !== 'function'
      || sessions === undefined || typeof sessions.prompt !== 'function') {
      console.error('[ai-collaboration-bridge] required Host services unavailable')
      return
    }
    const origin = (() => {
      try {
        return webServer.getOrigin()
      } catch {
        return null
      }
    })()
    if (origin !== null && config.stateFile) {
      writeState(config.stateFile, {
        protocol: PROTOCOL,
        base_url: origin,
        bridge_version: VERSION,
        written_at: new Date().toISOString(),
      })
    }

    const guard = (handler) => async (req, res) => {
      if (!trustedRequest(req)) return fail(res, 403, 'forbidden')
      if (!tokenMatches(req.headers['x-collab-token'], token)) return fail(res, 401, 'unauthorized')
      try {
        await handler(req, res)
      } catch (error) {
        const status = errorStatus(error)
        const message = status === 500 ? 'internal bridge error' : 'session request rejected'
        if (status === 500) console.warn('[ai-collaboration-bridge] request failed')
        fail(res, status, message)
      }
    }

    const health = guard(async (req, res) => {
      if (req.method !== 'GET') return fail(res, 405, 'method-not-allowed')
      writeJson(res, 200, {
        ok: true,
        protocol: PROTOCOL,
        bridge: VERSION,
        dsh: null,
        features: {
          sessions: true, state: true, prompt: true, steer: true,
          cold_resume: true, dedupe: true, create: false,
        },
      })
    })

    const listSessions = guard(async (req, res) => {
      if (req.method !== 'GET') return fail(res, 405, 'method-not-allowed')
      const url = new URL(req.url ?? '/', 'http://localhost')
      const query = (url.searchParams.get('query') ?? '').trim()
      if (query !== '' && query.length > 200) return fail(res, 400, 'invalid-query')
      const result = await sessions.list({}, AbortSignal.timeout(15000))
      const items = Array.isArray(result?.items) ? result.items : []
      const chats = items
        .filter(isOrdinaryRoot)
        .map(chatOf)
        .filter(item => query === '' || item.title.toLowerCase().includes(query.toLowerCase()))
      writeJson(res, 200, { ok: true, complete: true, chats })
    })

    const oneSession = guard(async (req, res) => {
      if (req.method !== 'GET') return fail(res, 405, 'method-not-allowed')
      const url = new URL(req.url ?? '/', 'http://localhost')
      const prefix = '/collab/dsh/v1/sessions/'
      const raw = url.pathname.startsWith(prefix) ? url.pathname.slice(prefix.length) : ''
      if (raw === '' || raw.includes('/')) return fail(res, 404, 'session-not-found')
      const sessionId = decodeURIComponent(raw)
      const listed = await sessions.list({}, AbortSignal.timeout(15000))
      const items = Array.isArray(listed?.items) ? listed.items : []
      const summary = items.find(item => item.sessionId === sessionId)
      if (summary === undefined) return fail(res, 404, 'session-not-found')
      if (!isOrdinaryRoot(summary)) return fail(res, 409, 'subagent-session')
      const state = await sessions.state({ sessionId }, AbortSignal.timeout(15000))
      writeJson(res, 200, {
        ok: true,
        sessionId,
        exists: true,
        title: titleOf(summary),
        origin: summary.origin ?? null,
        running: state?.running === true,
        queue: Array.isArray(state?.queue) ? state.queue.length : null,
      })
    })

    const postMessage = guard(async (req, res) => {
      if (req.method !== 'POST') return fail(res, 405, 'method-not-allowed')
      let body
      try {
        body = await readJson(req)
      } catch (error) {
        return fail(res, 400, error?.message === 'body-too-large' ? 'body-too-large' : 'bad-request')
      }
      const messageId = body.messageId
      const sessionId = body.sessionId
      const text = body.text
      const mode = body.mode === 'steer' ? 'steer' : 'queue'
      if (typeof messageId !== 'string' || !/^[A-Za-z0-9._:-]{1,200}$/.test(messageId)) {
        return fail(res, 400, 'invalid-message-id')
      }
      if (typeof sessionId !== 'string' || sessionId === '' || sessionId.length > 200) {
        return fail(res, 400, 'invalid-session-id')
      }
      if (typeof text !== 'string' || text.trim() === '' || Buffer.byteLength(text) > MAX_BODY) {
        return fail(res, 400, 'invalid-text')
      }
      const listed = await sessions.list({}, AbortSignal.timeout(15000))
      const items = Array.isArray(listed?.items) ? listed.items : []
      const summary = items.find(item => item.sessionId === sessionId)
      if (summary === undefined) return fail(res, 404, 'session-not-found')
      if (!isOrdinaryRoot(summary)) return fail(res, 409, 'subagent-session')
      const before = await sessions.state({ sessionId }, AbortSignal.timeout(15000))
      const running = before?.running === true
      await sessions.prompt({
        requestId: messageId,
        sessionId,
        mode,
        content: [{ type: 'text', text }],
        ...(config.clientTimeZone === undefined ? {} : { clientTimeZone: config.clientTimeZone }),
      }, AbortSignal.timeout(30000))
      writeJson(res, 200, {
        ok: true,
        state: running ? 'queued' : 'accepted',
        nativeId: messageId,
        running,
      })
    })

    const disposers = [
      webServer.register({ kind: 'exact', path: '/collab/dsh/v1/health', handler: health }),
      webServer.register({ kind: 'exact', path: '/collab/dsh/v1/sessions', handler: listSessions }),
      webServer.register({ kind: 'prefix', path: '/collab/dsh/v1/sessions', handler: oneSession }),
      webServer.register({ kind: 'exact', path: '/collab/dsh/v1/messages', handler: postMessage }),
    ]
    return () => {
      for (const dispose of disposers.reverse()) dispose()
    }
  })
}
