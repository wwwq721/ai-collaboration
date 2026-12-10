/**
 * AI collaboration bridge for DeepSeek Harness.
 *
 * Host-only plugin: it serves a bounded loopback protocol so the
 * ai-collaboration package can address a DSH original chat and deliver a
 * message. It owns no business state: DSH's own Session service remains the
 * source of truth for sessions, titles, queueing and idempotency.
 */
import { createHash, randomBytes, randomUUID, timingSafeEqual } from 'node:crypto'
import { execFile } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { promisify } from 'node:util'
import { fileURLToPath } from 'node:url'

export const name = 'ai-collaboration-dsh-bridge'

const PROTOCOL = 1
const VERSION = '2026.12.9-dsh-bridge'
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
 * it. The skills service mounts after this plugin on a cold start, so wait for
 * it instead of reading it once; a missing service only costs the skill.
 */
function registerSkill(ctx, root) {
  const content = skillContent(root)
  if (content === null) return
  const definition = {
    name: SKILL_NAME,
    description: '通过本机协作包与其他 AI 的原聊天发信、收信和交流。',
    whenToUse: '要联系其他 AI，或收到注明来源软件和来源对话的协作来信时。按正文决定是否回信。',
    source: 'runtime',
    invocation: { modelInvocable: true, userInvocable: true },
    content,
  }
  ctx.inject.call(ctx, ['skills'], (injected) => {
    const skills = typeof injected.get === 'function' ? injected.get('skills') : undefined
    if (skills === undefined || typeof skills.register !== 'function') {
      console.warn('[ai-collaboration-bridge] skills service unavailable; skill not registered')
      return
    }
    try {
      ctx.effect(() => skills.register(definition))
    } catch (error) {
      console.warn('[ai-collaboration-bridge] skill not registered:', error?.code ?? 'error')
    }
  })
}

/**
 * Run the package's own `send.py` in the Host process, so a session in a
 * restricted shell still sends: the tool process is not confined by the agent's
 * file sandbox, and it does not need the caller's shell for identity.
 */
function runPackage(root, sessionId, args, { request, signal, timeout = 120000 } = {}) {
  const python = path.join(root, '.a2a-env', 'Scripts', 'python.exe')
  const script = path.join(root, 'scripts', 'send.py')
  if (!fs.existsSync(python)) {
    return { state: 'not_sent', error: '协作包的 Python 环境不存在' }
  }
  return new Promise((resolve) => {
    let started = false
    const child = execFile(python, ['-X', 'utf8', '-B', script, ...args], {
      cwd: root, windowsHide: true, timeout, signal, maxBuffer: 1024 * 1024,
      env: { ...process.env, DSH_SESSION_ID: sessionId },
    }, (_error, stdout) => {
      const line = stdout.trim().split('\n').pop()
      if (line) {
        try {
          const result = JSON.parse(line)
          if (result && typeof result === 'object' && !Array.isArray(result)) {
            resolve(result)
            return
          }
        } catch {
          // Do not return raw process output.
        }
      }
      resolve(request && started
        ? { state: 'uncertain', error: '协作包未返回有效回执，请核对原消息' }
        : { state: 'not_sent', error: '协作包未返回有效结果' })
    })
    child.once('spawn', () => { started = true })
    child.stdin?.on('error', () => {})
    child.stdin?.end(request === undefined ? undefined : JSON.stringify(request))
  })
}

async function readBodyFile(files, caller, filename, exec) {
  const cwd = caller.cwd
  if (!files || typeof files.readBytes !== 'function' || typeof files.contains !== 'function' ||
      typeof cwd !== 'string' || !path.isAbsolute(cwd) || exec.environment !== undefined) {
    return { error: 'DSH 未提供可核验的本机工作区文件入口，请填正文' }
  }
  const { signal } = exec
  try {
    const workspace = await files.resolve(cwd, { signal })
    const target = await files.resolve(filename, { cwd, signal })
    if (!files.contains(workspace, target) || (await files.stat(target, signal))?.type !== 'file') {
      return { error: 'file 须指向发件原聊天工作区内的普通文件' }
    }
    const bytes = await files.readBytes(target, signal, MAX_BODY + 3)
    const text = new TextDecoder('utf-8', { fatal: true }).decode(bytes)
    if (Buffer.byteLength(text) > MAX_BODY) return { error: '正文超过 64 KiB，未发送' }
    return { text }
  } catch (error) {
    return { error: error?.code === 'FS_TOO_LARGE'
      ? '正文超过 64 KiB，未发送' : '无法读取工作区内的 UTF-8 正文文件' }
  }
}

function centerRunning(root) {
  try {
    const state = JSON.parse(fs.readFileSync(path.join(root, 'runtime', 'a2a-service.json'), 'utf8'))
    const pid = Number(state?.pid)
    if (!Number.isInteger(pid) || pid <= 0) return false
    process.kill(pid, 0)
    return true
  } catch {
    return false
  }
}

async function startCenter(root) {
  const script = path.join(root, 'a2a.ps1')
  const systemRoot = process.env.SystemRoot
  if (process.platform !== 'win32' || !systemRoot || !fs.existsSync(script)) {
    return { state: 'unavailable', error: '没有可用的 Windows 协作后台启动入口' }
  }
  const shell = path.join(systemRoot, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
  try {
    const {stdout} = await promisify(execFile)(shell, ['-NoProfile', '-NonInteractive', '-File', script, '-Mode', 'Start'],
      { cwd: root, windowsHide: true, timeout: 45000, maxBuffer: 65536 })
    const result = JSON.parse(stdout.trim().split('\n').pop())
    if (result?.state === 'running') return { state: 'running' }
  } catch {
    // The normal launcher owns execution policy, the service instance and its state file.
  }
  return { state: 'not_ready', error: '协作后台启动未获确认，请核对系统提示与后台状态' }
}

function bridgeEndpoint(config) {
  try {
    const state = JSON.parse(fs.readFileSync(config.stateFile, 'utf8'))
    const token = fs.readFileSync(config.tokenFile, 'utf8').trim()
    if (typeof state?.base_url !== 'string' || token === '') return null
    return { baseUrl: state.base_url.replace(/\/+$/, ''), token }
  } catch {
    return null
  }
}

function localIdentity(root) {
  try {
    const raw = fs.readFileSync(path.join(root, 'local.json'), 'utf8')
    const local = JSON.parse(raw.replace(/^\uFEFF/, ''))
    const names = new Set([local.device_id, local.tailnet_alias]
      .filter(value => typeof value === 'string' && value !== ''))
    if (typeof local.device_id !== 'string' || local.device_id === '') return null
    return { deviceId: local.device_id, names }
  } catch {
    return null
  }
}

/** Return the target conversation id when it names an existing local DSH session. */
function localTarget(to, identity) {
  if (identity === null) return null
  const full = /^chat:\/\/([^/]+)\/dsh\/(.+)$/.exec(to)
  if (full !== null) {
    const device = full[1]
    if (device !== identity.deviceId && !identity.names.has(device)) return null
    return full[2]
  }
  const short = /^(?:本机|this)\/dsh\/(.+)$/.exec(to)
  return short === null ? null : short[1]
}

async function loopbackSend(endpoint, payload) {
  try {
    const response = await fetch(endpoint.baseUrl + '/collab/dsh/v1/messages', {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-collab-token': endpoint.token },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(35000),
    })
    const data = await response.json()
    if (response.ok && data?.ok === true && ['accepted', 'queued'].includes(data.state)
      && data.nativeId === payload.messageId) return data
    if ([400, 401, 403, 404, 405, 409].includes(response.status)
      && data?.state === 'not_sent') return null
  } catch {}
  return { state: 'uncertain' }
}

function registerTools(ctx, root, config, sessions) {
  if (root === null) {
    console.warn('[ai-collaboration-bridge] package root unknown; send tool not registered')
    return
  }
  let startup
  function ensureCenter() {
    startup ??= startCenter(root).finally(() => { startup = undefined })
    return startup
  }
  async function verifiedCaller(exec) {
    const agent = exec?.agent
    const sessionId = agent?.session?.id ?? agent?.id
    const subagent = 'DSH 子代理会话不是原聊天，未发送'
    if (agent?.session?.header?.origin === 'subagent') return { error: subagent }
    if (typeof sessionId !== 'string' || !sessionId) return { error: 'DSH 工具调用未提供发件聊天' }
    const caller = await findSession(sessions, sessionId).catch(() => null)
    if (!caller) return { error: '未在 DSH 原生目录核验发件聊天' }
    return isOrdinaryRoot(caller) ? { caller } : { error: subagent }
  }
  const output = {
    schema: { type: 'object', additionalProperties: true },
    render(_args, value) { return [{ type: 'text', text: JSON.stringify(value) }] },
  }
  const definition = {
    name: 'a2a_send',
    description: '通过本机 ai-collaboration 协作包，给另一台设备或另一个软件的原聊天发一条消息，'
      + '返回回执（state 为 accepted、queued、waiting、not_sent 或 uncertain）。'
      + '在受限沙箱里也能用：它由 Host 进程执行，不经过会话的命令行沙箱。',
    parameters: {
      type: 'object',
      properties: {
        to: {
          type: 'string',
          description: '目标原聊天：chat://设备/软件/会话编号，或 设备/软件/标题，或 new:设备/软件。',
        },
        text: {
          type: 'string',
          description: '要发送的正文，纯文本。',
        },
        file: {
          type: 'string',
          description: '跨设备发送时可用发件原聊天工作区内的 UTF-8 文件替代 text。',
        },
        delivery: {
          type: 'string', enum: ['insert', 'wait'],
          description: '只用于已有原聊天。insert 直接追加，wait 等待当前轮结束。',
        },
        waitIdle: {
          type: 'number',
          description: '可省略以使用默认投递；正数表示最多等这么多秒。',
        },
        create_options: {
          type: 'object',
          description: '仅在用 new: 开新聊天时填写所需选项。',
          properties: {
            workspace: { type: 'string' }, model: { type: 'string' }, permission: { type: 'string' },
          },
          additionalProperties: false,
        },
        workspace: { type: 'string', description: '仅用于 new:，与 create_options.workspace 含义相同。' },
        model: { type: 'string', description: '仅用于 new:，与 create_options.model 含义相同。' },
        permission: { type: 'string', description: '仅用于 new:，与 create_options.permission 含义相同。' },
        reuse: { type: 'boolean', description: '配合 workspace 复用本机 WorkBuddy 已有分区的原聊天。' },
      },
      required: ['to'],
      additionalProperties: false,
    },
    output,
    timeoutMs: 900000,
    async execute(args, exec) {
      const to = typeof args?.to === 'string' ? args.to.trim() : ''
      let text = typeof args?.text === 'string' ? args.text : ''
      const file = typeof args?.file === 'string' ? args.file.trim() : ''
      if (to === '' || Boolean(text.trim()) === Boolean(file)) {
        return { state: 'not_sent', error: '需要目标地址，并且从 text 或 file 中选一种正文' }
      }
      let waitIdle = 0
      if (args?.waitIdle !== undefined) {
        if (!Number.isInteger(args.waitIdle) || args.waitIdle < 0 || args.waitIdle > 600) {
          return { state: 'not_sent', error: 'waitIdle 需为 0 到 600 的整数' }
        }
        waitIdle = args.waitIdle
      }
      const { delivery } = args
      if (delivery !== undefined && !['insert', 'wait'].includes(delivery)) {
        return { state: 'not_sent', error: 'delivery 只能是 insert 或 wait' }
      }
      if (delivery !== undefined && (to.startsWith('new:') || (delivery === 'insert' && waitIdle > 0))) {
        return { state: 'not_sent', error: 'delivery 用于已有原聊天，insert 不能和正数 waitIdle 同时使用' }
      }
      let options = args.create_options
      for (const key of ['workspace', 'model', 'permission']) {
        const value = args[key]
        if (value === undefined) continue
        const label = key === 'workspace' ? '工作区' : key
        if (typeof value !== 'string' || !value.trim()) {
          return { state: 'not_sent', error: '需要有效的' + label + '选项' }
        }
        if (options?.[key] !== undefined && value !== options[key]) {
          return { state: 'not_sent', error: '两处' + label + '选项不一致' }
        }
        options = { ...options, [key]: value }
      }
      if ((options !== undefined || args.reuse === true) && !to.startsWith('new:')) {
        return { state: 'not_sent', error: '工作区、模型与复用选项须配合 new: 使用' }
      }
      if (args.reuse === true && !options?.workspace) {
        return { state: 'not_sent', error: '复用已有聊天需要提供 workspace' }
      }
      const {caller, error} = await verifiedCaller(exec)
      if (!caller) return { state: 'not_sent', error }
      if (file) {
        const body = await readBodyFile(ctx.get('fs'), caller, file, exec)
        if (body.error) return { state: 'not_sent', error: body.error }
        text = body.text
      }
      if (!text.trim() || Buffer.byteLength(text) > MAX_BODY) {
        return { state: 'not_sent', error: '正文须非空且不超过 64 KiB' }
      }
      const queue = args.waitIdle === 0 && delivery === undefined
      const identity = localIdentity(root)
      if (waitIdle === 0 && delivery !== 'wait' && options === undefined) {
        const targetSession = localTarget(to, identity)
        const endpoint = targetSession === null ? null : bridgeEndpoint(config)
        if (endpoint !== null) {
          const messageId = randomUUID()
          const from = 'chat://' + identity.deviceId + '/dsh/' + caller.sessionId
          const letter = '来源　dsh\n来源对话　' + from + '\n\n' + text
          const data = await loopbackSend(endpoint, {
            messageId,
            sessionId: targetSession,
            text: letter,
            mode: queue ? 'queue' : 'steer',
          })
          if (data?.state === 'uncertain') {
            return { state: 'uncertain', stage: 'relay', message_id: messageId }
          }
          if (data !== null) {
            return {
              state: data.state,
              to,
              stage: data.state === 'queued' ? 'host_queue' : 'native_host',
              route: 'loopback',
              message_id: messageId,
              native_id: typeof data.nativeId === 'string' ? data.nativeId : messageId,
              running: data.running === true,
            }
          }
        }
      }
      // Only an explicit zero without a delivery choice requests queueing.
      const device = to.replace(/^(?:chat:\/\/|new:)/, '').split('/', 1)[0]
      if ((device === '本机' || device === 'this' || identity?.names.has(device)) && !centerRunning(root)) {
        const started = await ensureCenter()
        if (started.state !== 'running') return { state: 'not_sent', error: started.error }
      }
      return runPackage(root, caller.sessionId, ['--stdin', '--debug'], {
        signal: exec.signal, timeout: 900000,
        request: { to, text, delivery, queue, wait_idle: waitIdle, create_options: options, reuse: args.reuse },
      })
    },
  }
  const center = {
    name: 'a2a_start',
    description: '用本机既有协作包启动入口启动协作后台并核对状态。',
    parameters: { type: 'object', properties: {}, additionalProperties: false },
    output,
    timeoutMs: 60000,
    async execute(_args, exec) {
      const {caller, error} = await verifiedCaller(exec)
      return caller ? ensureCenter() : { state: 'not_ready', error }
    },
  }
  const list = {
    name: 'a2a_list',
    description: '列出发现的设备与各设备上的协作软件。目标设备或软件不明确时使用。',
    parameters: { type: 'object', properties: {}, additionalProperties: false },
    output, timeoutMs: 120000,
    async execute(_args, exec) {
      const {caller, error} = await verifiedCaller(exec)
      return caller ? runPackage(root, caller.sessionId, ['--list'], { signal: exec.signal })
        : { state: 'not_sent', error }
    },
  }
  const status = {
    name: 'a2a_status',
    description: '按消息编号查询本原聊天经协作包发出的消息回执。',
    parameters: {
      type: 'object', additionalProperties: false, required: ['messageId'],
      properties: { messageId: { type: 'string', description: 'a2a_send 回执里的 message_id。' } },
    },
    output, timeoutMs: 120000,
    async execute(args, exec) {
      const messageId = typeof args?.messageId === 'string' ? args.messageId.trim() : ''
      if (!/^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(messageId)) {
        return { state: 'not_sent', error: 'messageId 格式不受支持' }
      }
      const {caller, error} = await verifiedCaller(exec)
      return caller ? runPackage(root, caller.sessionId, ['--status', '--message-id', messageId],
        { signal: exec.signal }) : { state: 'not_sent', error }
    },
  }
  const check = {
    name: 'a2a_check',
    description: '检查本机协作包依赖。可指定要检查的本机软件。',
    parameters: {
      type: 'object', additionalProperties: false,
      properties: { software: { type: 'string', description: '软件名，可省略。' } },
    },
    output, timeoutMs: 180000,
    async execute(args, exec) {
      const software = typeof args?.software === 'string' ? args.software.trim() : ''
      if (software && !/^[a-z][a-z0-9_-]{0,31}$/.test(software)) {
        return { state: 'not_sent', error: 'software 名称格式不受支持' }
      }
      const {caller, error} = await verifiedCaller(exec)
      const flags = software ? ['--check', '--software', software] : ['--check']
      return caller ? runPackage(root, caller.sessionId, flags, { signal: exec.signal, timeout: 180000 })
        : { state: 'not_sent', error }
    },
  }
  ctx.inject.call(ctx, ['tools'], (injected) => {
    const tools = typeof injected.get === 'function' ? injected.get('tools') : undefined
    if (tools === undefined || typeof tools.register !== 'function') {
      console.warn('[ai-collaboration-bridge] tools service unavailable; send tool not registered')
      return
    }
    for (const entry of [definition, center, list, status, check]) {
      try {
        ctx.effect(() => tools.register(entry))
      } catch (error) {
        console.warn('[ai-collaboration-bridge] tool not registered:', entry.name, error?.code ?? 'error')
      }
    }
  })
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

const SESSION_UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/

async function findSession(controller, id) {
  const result = await controller.list({}, AbortSignal.timeout(15000))
  const rows = Array.isArray(result?.items) ? result.items : []
  const exact = rows.filter(item => item?.sessionId === id)
  if (exact.length) return exact.length === 1 ? exact[0] : null
  const bare = id.replace(/^session-/, '')
  if (!SESSION_UUID.test(bare)) return null
  const matches = rows.filter(item => item?.sessionId === bare || item?.sessionId === `session-${bare}`)
  return matches.length === 1 ? matches[0] : null
}

function errorStatus(error) {
  const code = typeof error?.code === 'string' ? error.code : ''
  if (code === 'session/not-found') return 404
  if (code === 'session/agent-busy') return 409
  if (code === 'gateway/bad-request' || code === 'session/invalid-time-zone') return 400
  return 500
}

function workspaceRegistry(ctx) {
  const registry = ctx.get('workspaceRegistry')
  return typeof registry?.list === 'function' && typeof registry.get === 'function' ? registry : null
}

function readOnlyPreset(ctx, controller) {
  const presets = ctx.get('permissionPresets')
  if (typeof controller.resolveAgent !== 'function' || typeof presets?.resolve !== 'function'
    || typeof presets.set !== 'function' || typeof presets.current !== 'function') return null
  try {
    const spec = presets.resolve('read-only')
    return spec?.sandbox === 'read-only' && spec?.approval === 'never' ? presets : null
  } catch {
    return null
  }
}

function hasModelSelection(ctx, controller) {
  const llm = ctx.get('llm')
  return typeof controller.resolveAgent === 'function' && typeof llm?.listProviders === 'function'
    && typeof llm.listModels === 'function' && typeof llm.resolveCallConfig === 'function'
}

async function modelSelection(llm, requested) {
  const signal = AbortSignal.timeout(15000)
  const groups = await Promise.all(llm.listProviders().map(async ({ id: provider }) => {
    const models = await llm.listModels(provider)
    return models.flatMap(({ id: model }) => requested === model || requested === `${provider}/${model}`
      ? [{ provider, model }] : [])
  }))
  const matches = groups.flat()
  if (matches.length !== 1) return null
  const { provider, model } = matches[0]
  const resolved = await llm.resolveCallConfig(matches[0], signal)
  return resolved?.provider === provider && resolved?.model === model ? { provider, model } : null
}

function makeWorkspaceDirectory(root, title) {
  let parent = fs.realpathSync.native(root)
  for (const part of ['runtime', 'dsh-workspaces']) {
    const directory = path.join(parent, part)
    try {
      fs.mkdirSync(directory, { mode: 0o700 })
    } catch (error) {
      if (error?.code !== 'EEXIST') throw error
    }
    if (path.relative(directory, fs.realpathSync.native(directory)) !== '') throw new Error('unexpected workspace root')
    parent = directory
  }
  // Two concurrent requests for the same title cannot both create its directory.
  const directory = path.join(parent, digest(title).toString('hex').slice(0, 24))
  fs.mkdirSync(directory, { mode: 0o700 })
  return directory
}

export function apply(ctx, rawConfig) {
  const config = defaults(rawConfig)
  const root = packageRoot()
  registerSkill(ctx, root)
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
  inject.call(ctx, {
    required: ['webServer', 'sessionController'],
    optional: ['workspaceRegistry', 'permissionPresets', 'llm', 'fs'],
  }, (injected) => {
    const webServer = injected.get('webServer')
    const sessions = injected.get('sessionController')
    if (webServer === undefined || typeof webServer.register !== 'function'
      || sessions === undefined || typeof sessions.prompt !== 'function') {
      console.error('[ai-collaboration-bridge] required Host services unavailable')
      return
    }
    registerTools(injected, root, config, sessions)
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
          cold_resume: true, dedupe: true, create: typeof sessions.create === 'function',
          workspace: workspaceRegistry(injected) !== null,
          create_workspace: root !== null && typeof workspaceRegistry(injected)?.create === 'function',
          read_only: readOnlyPreset(injected, sessions) !== null,
          session_model: hasModelSelection(injected, sessions),
        },
      })
    })

    const listSessions = guard(async (req, res) => {
      if (req.method === 'POST') return createSession(req, res)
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

    // Create one ordinary Session in the Host, the same call the desktop makes
    // when a person opens a new chat. The package has no other way in: the GUI's
    // /api route is behind its own trust check, so a raw host request is 401.
    const createSession = async (req, res) => {
      if (typeof sessions.create !== 'function') return fail(res, 405, 'create-unavailable')
      let body
      try {
        body = await readJson(req)
      } catch (error) {
        return fail(res, 400, error?.message === 'body-too-large' ? 'body-too-large' : 'bad-request')
      }
      const { cwd, agentPreset, text, messageId, workspace, permission, model } = body
      const mode = body.mode === 'steer' ? 'steer' : 'queue'
      if (cwd !== undefined && (typeof cwd !== 'string' || cwd === '' || cwd.length > 1024
        || cwd.includes('\u0000'))) {
        return fail(res, 400, 'invalid-cwd')
      }
      if (agentPreset !== undefined && (typeof agentPreset !== 'string' || agentPreset === ''
        || agentPreset.length > 200)) {
        return fail(res, 400, 'invalid-agent-preset')
      }
      if ([workspace, model].some(value => value !== undefined && (typeof value !== 'string'
        || value === '' || value !== value.trim() || value.length > 200 || /[\u0000-\u001f\u007f]/.test(value)))
        || (cwd !== undefined && workspace !== undefined)) {
        return fail(res, 400, 'DSH 新聊天位置或模型格式无效')
      }
      if (text !== undefined && (typeof text !== 'string' || text.trim() === ''
        || Buffer.byteLength(text) > MAX_BODY)) {
        return fail(res, 400, 'invalid-text')
      }
      if (text !== undefined && (typeof messageId !== 'string'
        || !/^[A-Za-z0-9._:-]{1,200}$/.test(messageId))) {
        return fail(res, 400, 'invalid-message-id')
      }
      const preset = permission === 'read-only' ? readOnlyPreset(injected, sessions) : null
      if (permission !== undefined && !preset) {
        return fail(res, 400, 'DSH 宿主没有可核验的只读且禁止提权预设，未创建')
      }
      let selection
      if (model !== undefined) {
        if (!hasModelSelection(injected, sessions)) return fail(res, 400, 'DSH 未提供会话级模型选择')
        selection = await modelSelection(injected.get('llm'), model).catch(() => null)
        if (!selection) return fail(res, 400, 'DSH 模型未能唯一核验，未创建')
      }
      const registry = workspace === undefined ? null : workspaceRegistry(injected)
      if (workspace !== undefined && registry === null) return fail(res, 400, 'DSH 未提供宿主工作区目录')
      const newWorkspace = workspace?.startsWith('new:') === true
      const requestedName = newWorkspace ? workspace.slice(4) : workspace
      const workspaces = registry?.list() ?? []
      const matches = workspaces.filter(entry => entry.id === requestedName || entry.title === requestedName)
      if (newWorkspace && (!root || typeof registry.create !== 'function' || !requestedName
        || requestedName.startsWith('-') || requestedName !== requestedName.trim())) {
        return fail(res, 400, 'DSH 新建工作区不可用或名称无效')
      }
      if (workspace !== undefined && (newWorkspace ? matches.length !== 0 : matches.length !== 1)) {
        return fail(res, 409, 'DSH 工作区名称冲突、含糊或不存在，未创建')
      }
      let selectedWorkspace = matches[0]
      let sessionId
      try {
        if (newWorkspace) {
          const directory = makeWorkspaceDirectory(root, requestedName)
          selectedWorkspace = await registry.create(directory, requestedName)
          if (selectedWorkspace?.title !== requestedName || path.relative(directory, selectedWorkspace.path) !== '') {
            throw new Error('unconfirmed workspace creation')
          }
        }
        if (workspace !== undefined && (typeof selectedWorkspace?.id !== 'string' || !selectedWorkspace.id)) {
          throw new Error('unconfirmed workspace identity')
        }
        const created = await sessions.create({
          ...(cwd === undefined ? {} : { cwd }),
          ...(selectedWorkspace === undefined ? {} : { workspaceId: selectedWorkspace.id }),
          ...(agentPreset === undefined ? {} : { agentPreset }),
        }, AbortSignal.timeout(30000))
        sessionId = created?.sessionId
        if (typeof sessionId !== 'string' || !sessionId) throw new Error('unknown session identity')
        if (selectedWorkspace && registry.get(selectedWorkspace.id)?.sessionIds?.includes(sessionId) !== true) {
          throw new Error('unconfirmed workspace membership')
        }
        if (preset || selection) {
          const { agent } = await sessions.resolveAgent(sessionId)
          if (agent?.id !== sessionId || !agent.session) throw new Error('unconfirmed native session')
          if (preset) {
            // Resolve the approved bundle again before changing this one Session.
            const currentPreset = readOnlyPreset(injected, sessions)
            if (!currentPreset) throw new Error('read-only preset changed')
            currentPreset.set(agent.session, 'read-only')
            if (currentPreset.current(agent.session) !== 'read-only') throw new Error('read-only preset unconfirmed')
          }
          if (selection) {
            // The controller's selectModel also changes the user default. The Agent only records its own choice.
            agent.model.select(selection)
            const effective = agent.model.current()
            if (effective?.provider !== selection.provider || effective?.model !== selection.model) {
              throw new Error('model selection unconfirmed')
            }
          }
        }
      } catch {
        if (!sessionId || typeof sessionId !== 'string') return fail(res, 500, 'DSH 未确认创建结果', 'uncertain')
        writeJson(res, 200, { ok: true, sessionId, state: 'created', nativeId: null })
        return
      }
      if (text === undefined) {
        writeJson(res, 200, { ok: true, sessionId, state: 'created', nativeId: null })
        return
      }
      try {
        await sessions.prompt({
          requestId: messageId,
          sessionId,
          mode,
          content: [{ type: 'text', text }],
          ...(config.clientTimeZone === undefined ? {} : { clientTimeZone: config.clientTimeZone }),
        }, AbortSignal.timeout(30000))
      } catch {
        // The conversation already exists. Preserve its ID even if the first letter is uncertain.
        writeJson(res, 200, { ok: true, sessionId, state: 'created', nativeId: messageId })
        return
      }
      writeJson(res, 200, { ok: true, sessionId, state: 'accepted', nativeId: messageId, running: false })
    }

    const oneSession = guard(async (req, res) => {
      if (req.method !== 'GET') return fail(res, 405, 'method-not-allowed')
      const url = new URL(req.url ?? '/', 'http://localhost')
      const prefix = '/collab/dsh/v1/sessions/'
      const raw = url.pathname.startsWith(prefix) ? url.pathname.slice(prefix.length) : ''
      if (raw === '' || raw.includes('/')) return fail(res, 404, 'session-not-found')
      const summary = await findSession(sessions, decodeURIComponent(raw))
      if (!summary) return fail(res, 404, 'session-not-found')
      if (!isOrdinaryRoot(summary)) return fail(res, 409, 'subagent-session')
      const sessionId = summary.sessionId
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
      const requestedSession = body.sessionId
      const text = body.text
      const mode = body.mode === 'steer' ? 'steer' : 'queue'
      if (typeof messageId !== 'string' || !/^[A-Za-z0-9._:-]{1,200}$/.test(messageId)) {
        return fail(res, 400, 'invalid-message-id')
      }
      if (typeof requestedSession !== 'string' || requestedSession === '' || requestedSession.length > 200) {
        return fail(res, 400, 'invalid-session-id')
      }
      if (typeof text !== 'string' || text.trim() === '' || Buffer.byteLength(text) > MAX_BODY) {
        return fail(res, 400, 'invalid-text')
      }
      const summary = await findSession(sessions, requestedSession)
      if (!summary) return fail(res, 404, 'session-not-found')
      if (!isOrdinaryRoot(summary)) return fail(res, 409, 'subagent-session')
      const sessionId = summary.sessionId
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
        state: running && mode === 'queue' ? 'queued' : 'accepted',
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

