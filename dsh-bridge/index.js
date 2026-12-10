/**
 * AI collaboration bridge for DeepSeek Harness.
 *
 * Host-only plugin: it serves a bounded loopback protocol so the
 * ai-collaboration package can address a DSH original chat and deliver a
 * message. It owns no business state: DSH's own Session service remains the
 * source of truth for sessions, titles, queueing and idempotency.
 */
import { createHash, randomBytes, randomUUID, timingSafeEqual } from 'node:crypto'
import { spawn, execFileSync } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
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
    description: '用本机协作包给另一台设备或另一个软件的原聊天发信，并判读回执。',
    whenToUse: '要联系别的电脑或别的软件里的 AI（Codex、WorkBuddy、Minis、DSH），'
      + '或收到以【A2A 来信】开头的消息需要回信时。',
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
function runPackage(root, sessionId, extraArgv, request) {
  return new Promise((resolve) => {
    const python = path.join(root, '.a2a-env', 'Scripts', 'python.exe')
    const script = path.join(root, 'scripts', 'send.py')
    if (!fs.existsSync(python)) {
      resolve({ state: 'not_sent', error: '协作包的 Python 环境不存在：' + python })
      return
    }
    const argv = ['-X', 'utf8', '-B', script, ...extraArgv]
    let child
    try {
      child = spawn(python, argv, {
        cwd: root,
        windowsHide: true,
        env: {
          ...process.env,
          DSH_SESSION_ID: sessionId ?? '',
          // The host knows the registered spelling of the calling chat; the
          // package otherwise trusts the environment's convention.
          ...(request === undefined || request.registeredSession === undefined
            ? { A2A_SOURCE_CONVERSATION: '' }
            : { A2A_SOURCE_CONVERSATION: request.registeredSession }),
        },
      })
    } catch (error) {
      resolve({ state: 'not_sent', error: '无法启动协作包进程：' + (error?.code ?? 'error') })
      return
    }
    let stdout = ''
    let stderr = ''
    const timer = setTimeout(() => {
      try {
        child.kill()
      } catch {
        // The close handler still settles the promise.
      }
    }, 900000)
    child.stdout.on('data', (chunk) => {
      stdout += chunk
    })
    child.stderr.on('data', (chunk) => {
      stderr += chunk
    })
    child.on('error', (error) => {
      clearTimeout(timer)
      resolve({ state: 'not_sent', error: '无法启动协作包进程：' + (error?.code ?? 'error') })
    })
    child.on('close', (code) => {
      clearTimeout(timer)
      const line = stdout.trim().split('\n').filter(Boolean).pop()
      if (line) {
        try {
          resolve(JSON.parse(line))
          return
        } catch {
          // Fall through to the diagnostic below.
        }
      }
      const detail = (stderr || stdout).trim().split('\n').filter(Boolean).pop()
      resolve({ state: 'not_sent', error: detail ?? ('send.py 退出码 ' + code) })
    })
    child.stdin.on('error', () => {})
    if (request === undefined || request.noPayload === true) {
      child.stdin.end()
      return
    }
    const payload = { to: request.to, text: request.text }
    if (typeof request.sourceConversation === 'string' && request.sourceConversation !== '') {
      payload.source_conversation = request.sourceConversation
    }
    if (request.createOptions !== undefined) payload.create_options = request.createOptions
    if (request.reuse === true) payload.reuse = true
    child.stdin.end(JSON.stringify(payload))
  })
}

function sendThroughPackage(root, sessionId, request) {
  const useFile = typeof request.filePath === 'string' && request.filePath !== ''
  const extra = []
  if (useFile) {
    // A body file rules out `--stdin`, so the new-chat choices travel as flags.
    extra.push('--file', request.filePath, request.to)
    const options = request.createOptions ?? {}
    if (typeof options.workspace === 'string') extra.push('--workspace', options.workspace)
    if (typeof options.model === 'string') extra.push('--model', options.model)
    if (typeof options.permission === 'string') extra.push('--permission', options.permission)
  } else {
    // With `--stdin` the package takes new-chat options from the JSON body only.
    extra.push('--stdin')
  }
  if (Number.isInteger(request.waitIdle)) {
    extra.push('--wait-idle', String(request.waitIdle))
    if (request.waitIdle === 0) extra.push('--queue')
  }
  if (request.delivery === 'insert' || request.delivery === 'wait') {
    extra.push('--delivery', request.delivery)
  }
  if (request.reuse === true) extra.push('--reuse')
  extra.push('--debug')
  return runPackage(root, sessionId, extra, useFile ? { noPayload: true } : request)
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

/**
 * Run the package's own launcher, so its bookkeeping stays in one place: a
 * state file written by anything else would leave a process that `-Mode Stop`
 * cannot recognise. This runs in the Host, which is not confined by the calling
 * session's file policy -- the reason a sandboxed chat cannot start it itself.
 */
async function startCenter(root) {
  if (root === null) return { state: 'unavailable', error: '找不到协作包目录' }
  if (centerRunning(root)) return { state: 'running', started: false }
  const script = path.join(root, 'a2a.ps1')
  if (!fs.existsSync(script)) return { state: 'unavailable', error: '协作包缺少 a2a.ps1' }
  const shell = ['pwsh.exe', 'powershell.exe'].find(name => {
    try {
      return execFileSync('where.exe', [name], { stdio: ['ignore', 'pipe', 'ignore'] })
        .toString('utf8').trim() !== ''
    } catch {
      return false
    }
  })
  if (shell === undefined) return { state: 'unavailable', error: '本机没有 PowerShell' }
  const output = await new Promise((resolve) => {
    let child
    try {
      child = spawn(shell, [
        '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
        '-File', script, '-Mode', 'Start',
      ], { cwd: root, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] })
    } catch (error) {
      resolve({ code: -1, stdout: '', stderr: String(error?.code ?? 'error') })
      return
    }
    let stdout = ''
    let stderr = ''
    child.stdout.on('data', (chunk) => { stdout += chunk })
    child.stderr.on('data', (chunk) => { stderr += chunk })
    child.on('error', (error) => resolve({ code: -1, stdout, stderr: String(error?.code ?? 'error') }))
    child.on('close', (code) => resolve({ code, stdout, stderr }))
  })
  let result = null
  try {
    result = JSON.parse(output.stdout.trim().split('\n').pop())
  } catch {
    result = null
  }
  if (output.code !== 0 || result?.state !== 'running') {
    return {
      state: 'failed',
      error: (output.stderr.trim() || output.stdout.trim() || '启动未确认').slice(0, 300),
    }
  }
  return { state: 'running', started: true, url: result.url }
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

function registerSendTool(ctx, root, config, knownSessionsFor, trustBareId = async () => true) {
  if (root === null) {
    console.warn('[ai-collaboration-bridge] package root unknown; send tool not registered')
    return
  }
  /**
   * The host knows the registered spelling of a chat; the environment only
   * carries a convention. Every tool that acts as the calling chat resolves it
   * here, so a receipt written by one tool is still found by another.
   */
  async function currentNames(exec) {
    const sessionId = typeof exec?.agent?.id === 'string' ? exec.agent.id : undefined
    const known = knownSessionsFor === undefined ? async () => null : knownSessionsFor()
    const usableId = async (name) => {
      if (name === undefined) return undefined
      const registered = await known(name)
      if (typeof registered === 'string') return registered
      if (name.startsWith('session-') || !(await trustBareId(name))) return undefined
      const prefixed = 'session-' + name
      return (await known(prefixed)) === null ? undefined : prefixed
    }
    return { sessionId, sendingId: await usableId(sessionId), known, usableId }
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
        waitIdle: {
          type: 'number',
          description: '省略或 0 时不等目标空闲、直接排队；正数表示最多等这么多秒。',
        },
        workspace: {
          type: 'string',
          description: '仅用于 new:，目标软件里的项目名或本机目录；WorkBuddy 的新聊天落不进项目，'
            + '要进项目请同时用 reuse。',
        },
        reuse: {
          type: 'boolean',
          description: '仅用于 new: 且同时给 workspace：把信发进该项目已有的聊天，不新建。',
        },
        model: {
          type: 'string',
          description: '仅用于 new:，目标软件可用的模型编号。',
        },
        permission: {
          type: 'string',
          description: '仅用于 new:，目标软件支持的新聊天权限名。',
        },
        file: {
          type: 'string',
          description: '把发件端这个文件作为正文（UTF-8），代替 text；正文很长时用它。',
        },
        delivery: {
          type: 'string',
          enum: ['insert', 'wait'],
          description: '向当前轮追加（insert）或等当前轮结束（wait）；仅对已有原聊天有效。',
        },
      },
      required: ['to'],
      additionalProperties: false,
    },
    output: {
      schema: { type: 'object', additionalProperties: true },
      render(args, value) {
        const text = JSON.stringify(value)
        return [{ type: 'text', text }]
      },
    },
    timeoutMs: 900000,
    async execute(args, exec) {
      const to = typeof args?.to === 'string' ? args.to.trim() : ''
      const text = typeof args?.text === 'string' ? args.text : ''
      const filePath = typeof args?.file === 'string' ? args.file.trim() : ''
      if (to === '' || (text.trim() === '' && filePath === '')) {
        return { state: 'not_sent', error: '需要目标地址和正文（text 或 file）' }
      }
      if (filePath !== '' && text.trim() !== '') {
        return { state: 'not_sent', error: 'text 和 file 只能给一个' }
      }
      let waitIdle = 0
      if (args?.waitIdle !== undefined) {
        if (!Number.isInteger(args.waitIdle) || args.waitIdle < 0 || args.waitIdle > 600) {
          return { state: 'not_sent', error: 'waitIdle 需为 0 到 600 的整数' }
        }
        waitIdle = args.waitIdle
      }
      const workspace = typeof args?.workspace === 'string' ? args.workspace.trim() : ''
      const model = typeof args?.model === 'string' ? args.model.trim() : ''
      const permission = typeof args?.permission === 'string' ? args.permission.trim() : ''
      if ((workspace !== '' || model !== '' || permission !== '') && !to.startsWith('new:')) {
        return { state: 'not_sent', error: 'workspace、model、permission 只能和 new: 一起用' }
      }
      if (args?.reuse === true && workspace === '') {
        return { state: 'not_sent', error: 'reuse 需要同时给出 workspace 项目名' }
      }
      if (args?.delivery !== undefined && args.delivery !== 'insert' && args.delivery !== 'wait') {
        return { state: 'not_sent', error: 'delivery 只能是 insert 或 wait' }
      }
      const createOptions = workspace === '' && model === '' && permission === ''
        ? undefined
        : { ...(workspace === '' ? {} : { workspace }),
            ...(model === '' ? {} : { model }),
            ...(permission === '' ? {} : { permission }) }
      const { sessionId, sendingId, known, usableId } = await currentNames(exec)
      /**
       * Address the receiver can reply to. A name this host knows is handed out
       * exactly as registered ("session-..." or bare); an environment name that
       * matches no registration is not an address, so the letter says so.
       */
      const senderHeader = async (name) => {
        if (typeof name !== 'string' || name === '') {
          return '来源　dsh（发件会话没有提供身份，不回信也可以）'
        }
        const registered = (await known(name)) ?? (await usableId(name))
        if (typeof registered === 'string') return '来源　dsh\n来源对话　' + registered
        return '来源　dsh（发件会话只提供了环境里的名字，未确认是原聊天，不回信也可以）'
      }
      if (waitIdle === 0 && sendingId !== undefined) {
        const identity = localIdentity(root)
        const targetSession = localTarget(to, identity)
        const endpoint = targetSession === null ? null : bridgeEndpoint(config)
        if (endpoint !== null) {
          const messageId = randomUUID()
          const from = 'chat://' + identity.deviceId + '/dsh/' + sendingId
          const header = await senderHeader(sessionId)
          const letter = header + '\n\n' + text
          const data = await loopbackSend(endpoint, {
            messageId,
            sessionId: targetSession,
            registeredSession: sendingId,
            text: letter,
            mode: 'queue',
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
      // Only forward a wait the caller actually asked for. Passing a default 0
      // would turn every send into an explicit queue request, which peers that
      // predate that wire choice reject instead of treating as "do not wait".
      const header = await senderHeader(sessionId)
      // A bare id is not an address; the package needs the four-part one to
      // authenticate the sender (a bare label for a dsh source is rejected).
      const identity = localIdentity(root)
      const envelope = identity === null ? ''
        : 'chat://' + identity.deviceId + '/dsh/' + (sendingId ?? sessionId)
      const send = () => sendThroughPackage(root, sendingId, {
        to, text: header + '\n\n' + text, waitIdle: args?.waitIdle,
        ...(filePath === '' ? {} : { filePath }),
        ...(args?.delivery === undefined ? {} : { delivery: args.delivery }),
        ...(sendingId === undefined ? {} : { registeredSession: sendingId }),
        ...(envelope === '' ? {} : { sourceConversation: envelope }),
        ...(createOptions === undefined ? {} : { createOptions }),
        ...(args?.reuse === true ? { reuse: true } : {}),
      })
      // A dead center used to end the letter with advice the caller could not
      // follow from a confined session. Start it here instead, once, and only
      // report the start when the resend still fails.
      let started
      if (!centerRunning(root)) started = await startCenter(root)
      const result = await send()
      if (result && result.state === 'not_sent' && !centerRunning(root)) {
        const retry = started?.state === 'running' ? null : await startCenter(root)
        const after = retry === null || retry.state === 'running' ? await send() : null
        if (after !== null && after.state !== 'not_sent') return after
        return {
          ...result,
          hint: '协作包后台没有运行。在 DSH 里可直接说“启动协作后台”，本插件会在宿主进程里启动它；'
            + '也可以在有权限的 PowerShell 里执行 a2a.ps1 -Mode Start。',
          ...(retry === null ? {} : { start_error: retry.state === 'running' ? undefined : retry.error }),
        }
      }
      return result
    },
  }
  const center = {
    name: 'a2a_start',
    description: '启动本机 ai-collaboration 协作包后台（a2a 中心）并确认它已在跑。'
      + '在受限沙箱里也能用：它由 Host 进程执行，写的是包目录里的运行文件，'
      + '不需要放开会话权限。已经在跑时什么也不做。',
    parameters: { type: 'object', properties: {}, additionalProperties: false },
    output: {
      schema: { type: 'object', additionalProperties: true },
      render(args, value) {
        return [{ type: 'text', text: JSON.stringify(value) }]
      },
    },
    timeoutMs: 120000,
    async execute() {
      return startCenter(root)
    },
  }
  const list = {
    name: 'a2a_list',
    description: '列出本机和私网内其它设备、每台设备上装了哪些可联系的软件（如 dsh、codex、workbuddy）。'
      + '发信前不知道对方设备名或装了哪个软件时先调它。由 Host 进程执行，受限会话也能用。',
    parameters: { type: 'object', properties: {}, additionalProperties: false },
    output: {
      schema: { type: 'object', additionalProperties: true },
      render(args, value) {
        return [{ type: 'text', text: JSON.stringify(value) }]
      },
    },
    timeoutMs: 120000,
    async execute(args, exec) {
      const { sendingId } = await currentNames(exec)
      return runPackage(root, sendingId, ['--list'], { registeredSession: sendingId, noPayload: true })
    },
  }
  const status = {
    name: 'a2a_status',
    description: '查询本原聊天此前发出的一条消息的进度与回执。只有原发件聊天查得到，'
      + '换别人查会回 not_found。',
    parameters: {
      type: 'object',
      properties: {
        messageId: { type: 'string', description: 'a2a_send 回执里的 message_id。' },
      },
      required: ['messageId'],
      additionalProperties: false,
    },
    output: {
      schema: { type: 'object', additionalProperties: true },
      render(args, value) {
        return [{ type: 'text', text: JSON.stringify(value) }]
      },
    },
    timeoutMs: 120000,
    async execute(args, exec) {
      const messageId = typeof args?.messageId === 'string' ? args.messageId.trim() : ''
      if (!/^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$/.test(messageId)) {
        return { state: 'not_sent', error: 'messageId 格式不受支持' }
      }
      const sessionIdForStatus = await currentNames(exec)
      return runPackage(root, sessionIdForStatus.sendingId ?? sessionIdForStatus.sessionId,
        ['--status', '--message-id', messageId],
        { registeredSession: sessionIdForStatus.sendingId, noPayload: true })
    },
  }
  const check = {
    name: 'a2a_check',
    description: '检查本机某个软件的协作依赖是否就绪（软件可用、桥或接口在位）。'
      + '接入新软件或排查“发不出去”时先看它。',
    parameters: {
      type: 'object',
      properties: {
        software: { type: 'string', description: '软件名，如 dsh、codex、workbuddy；省略则检查全部已接软件。' },
      },
      additionalProperties: false,
    },
    output: {
      schema: { type: 'object', additionalProperties: true },
      render(args, value) {
        return [{ type: 'text', text: JSON.stringify(value) }]
      },
    },
    timeoutMs: 180000,
    async execute(args, exec) {
      const software = typeof args?.software === 'string' ? args.software.trim() : ''
      if (software !== '' && !/^[a-z][a-z0-9_-]{0,31}$/.test(software)) {
        return { state: 'not_sent', error: 'software 名称格式不受支持' }
      }
      const names = await currentNames(exec)
      return runPackage(root, names.sendingId ?? names.sessionId,
        software === '' ? ['--check'] : ['--check', '--software', software],
        { registeredSession: names.sendingId, noPayload: true })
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

const SESSION_ID = /^[A-Za-z0-9._:-]{1,200}$/

/** One chat, named either bare or with its "session-" prefix. */
function twins(first, second) {
  const bare = (value) => (typeof value === 'string' ? value.replace(/^session-/, '') : value)
  return typeof first === 'string' && typeof second === 'string' && bare(first) === bare(second)
}

/**
 * Which registration a name refers to, for messages that carry no sender at
 * all. These two routes (`/collab/dsh/v1/...`) are decided from the request
 * itself, so with no sender the newest snapshot this plugin kept is what is
 * left. Returns the registered spelling, or null when nothing matches.
 */
function knownSessions(stateFile) {
  return async (sessionId) => {
    if (typeof sessionId !== 'string' || sessionId === '') return null
    try {
      const state = JSON.parse(await fs.promises.readFile(stateFile, 'utf8'))
      const bare = sessionId.replace(/^session-/, '')
      const candidates = [sessionId, bare, 'session-' + bare]
      if (Array.isArray(state?.sessions)) {
        const hit = state.sessions.find(item => candidates.includes(item?.sessionId))
        if (hit !== undefined) return hit.sessionId
      }
      return null
    } catch {
      // No readable snapshot: treat the name as unconfirmed rather than guess.
      return null
    }
  }
}

/** Keep a small snapshot of the directory so the send tool can check a name. */
function writeSnapshot(file, snapshot) {
  return async () => {
    const temporary = `${file}.${process.pid}.tmp`
    try {
      await fs.promises.mkdir(path.dirname(file), { recursive: true, mode: 0o700 })
      await fs.promises.writeFile(temporary, JSON.stringify(snapshot()), { mode: 0o600 })
      await fs.promises.rename(temporary, file)
    } catch (error) {
      console.warn('[ai-collaboration-bridge] session snapshot unavailable:', error?.code ?? 'error')
    }
  }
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
  const root = packageRoot()
  registerSkill(ctx, root)
  const sessionsFile = path.join(path.dirname(config.stateFile), 'dsh-sessions.json')
  const newest = { state: undefined, sessions: [] }
  /**
   * The chat driving the current tool call. `ctx.agent` is not readable from a
   * plugin mount at call time, so this asks the agents service; an absent
   * service or initiator leaves the name unconfirmed rather than guessed.
   */
  const currentAgentId = () => {
    try {
      const agents = typeof ctx.get === 'function' ? ctx.get('agents') : undefined
      const initiator = typeof agents?.currentInitiator === 'function' ? agents.currentInitiator() : undefined
      return typeof initiator?.id === 'string' && initiator.id !== '' ? initiator.id : undefined
    } catch {
      return undefined
    }
  }
  /**
   * Whether a name the directory does not list may still be the caller's chat,
   * held under the prefixed spelling. Subagents look like that: the tool sees a
   * bare id and the desktop never lists them, so the answer follows whether the
   * chat driving this call is the one being claimed.
   */
  const trustBareId = async (sessionId) => {
    // A chat the directory lists is answered by the snapshot; only an unlisted
    // name has to be judged. The initiator is whoever is driving the tool call,
    // so a chat whose agent differs from it is not the caller.
    const self = currentAgentId()
    if (self === undefined) return false
    if (typeof sessionId !== 'string' || sessionId.startsWith('session-')) return false
    return self === sessionId || self === 'session-' + sessionId
  }
  registerSendTool(ctx, root, config, () => knownSessions(sessionsFile), trustBareId)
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
          cold_resume: true, dedupe: true, create: typeof sessions.create === 'function',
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
      newest.sessions = items.map(item => ({ sessionId: item?.sessionId, title: titleOf(item) }))
      await refreshSnapshot()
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
      const { cwd, agentPreset, text, messageId } = body
      const mode = body.mode === 'steer' ? 'steer' : 'queue'
      if (cwd !== undefined && (typeof cwd !== 'string' || cwd === '' || cwd.length > 1024
        || cwd.includes('\u0000'))) {
        return fail(res, 400, 'invalid-cwd')
      }
      if (agentPreset !== undefined && (typeof agentPreset !== 'string' || agentPreset === ''
        || agentPreset.length > 200)) {
        return fail(res, 400, 'invalid-agent-preset')
      }
      if (text !== undefined && (typeof text !== 'string' || text.trim() === ''
        || Buffer.byteLength(text) > MAX_BODY)) {
        return fail(res, 400, 'invalid-text')
      }
      if (text !== undefined && (typeof messageId !== 'string'
        || !/^[A-Za-z0-9._:-]{1,200}$/.test(messageId))) {
        return fail(res, 400, 'invalid-message-id')
      }
      const created = await sessions.create({
        ...(cwd === undefined ? {} : { cwd }),
        ...(agentPreset === undefined ? {} : { agentPreset }),
      }, AbortSignal.timeout(30000))
      const sessionId = created?.sessionId
      if (typeof sessionId !== 'string' || sessionId === '') return fail(res, 500, 'create-failed')
      newest.sessions = [...newest.sessions, { sessionId, title: '' }]
      await refreshSnapshot()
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
      const registered = body.registeredSession
      if (typeof messageId !== 'string' || !/^[A-Za-z0-9._:-]{1,200}$/.test(messageId)) {
        return fail(res, 400, 'invalid-message-id')
      }
      if (typeof sessionId !== 'string' || sessionId === '' || sessionId.length > 200) {
        return fail(res, 400, 'invalid-session-id')
      }
      if (registered !== undefined && (typeof registered !== 'string' || !SESSION_ID.test(registered))) {
        return fail(res, 400, 'invalid-session-id')
      }
      if (typeof text !== 'string' || text.trim() === '' || Buffer.byteLength(text) > MAX_BODY) {
        return fail(res, 400, 'invalid-text')
      }
      const listed = await sessions.list({}, AbortSignal.timeout(15000))
      const items = Array.isArray(listed?.items) ? listed.items : []
      // A session created through the host service can record its own bare id,
      // while the same chat keeps a prefixed name in the desktop directory. Both
      // spellings of one chat are the same target.
      const summary = items.find(item => item.sessionId === sessionId)
        ?? items.find(item => item.sessionId === registered)
        ?? items.find(item => twins(item.sessionId, sessionId))
      if (summary === undefined) return fail(res, 404, 'session-not-found')
      if (!isOrdinaryRoot(summary)) return fail(res, 409, 'subagent-session')
      const target = summary.sessionId
      const before = await sessions.state({ sessionId: target }, AbortSignal.timeout(15000))
      const running = before?.running === true
      await sessions.prompt({
        requestId: messageId,
        sessionId: target,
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
    // The routes can tell who is calling; the tool cannot. Leave a fresh
    // directory snapshot behind so a letter sent with no sender is still
    // checked against names this host really knows.
    const refreshSnapshot = writeSnapshot(sessionsFile, () => ({
      written_at: new Date().toISOString(),
      sessions: newest.sessions,
    }))
    // Nothing has been listed yet; start from one listing so the snapshot is real.
    Promise.resolve(sessions.list({}, AbortSignal.timeout(15000)))
      .then((listed) => {
        const items = Array.isArray(listed?.items) ? listed.items : []
        newest.sessions = items.map(item => ({ sessionId: item?.sessionId, title: titleOf(item) }))
        return refreshSnapshot()
      })
      .catch((error) => {
        console.warn('[ai-collaboration-bridge] initial session snapshot failed:', error?.code ?? 'error')
      })
    return () => {
      for (const dispose of disposers.reverse()) dispose()
    }
  })
}

