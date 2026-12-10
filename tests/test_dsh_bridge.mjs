import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import fs from 'node:fs'
import { createRequire, syncBuiltinESMExports } from 'node:module'
import os from 'node:os'
import path from 'node:path'
import { PassThrough, Readable } from 'node:stream'
import { test } from 'node:test'
import { fileURLToPath, pathToFileURL } from 'node:url'

const bridge = fileURLToPath(new URL('../dsh-bridge/index.js', import.meta.url))
const id = 'session-11111111-2222-4333-8444-555555555555'
const targetId = 'session-22222222-2222-4333-8444-555555555555'
const localUrl = 'http://127.0.0.1:40000'

async function fixture(t, { sandbox = 'read-only', attach = true } = {}) {
  const temp = fs.realpathSync.native(os.tmpdir())
  const root = fs.mkdtempSync(path.join(temp, 'dsh-bridge-test-'))
  t.after(() => {
    const actual = fs.realpathSync.native(root)
    assert.equal(path.dirname(actual), temp)
    assert.ok(path.basename(actual).startsWith('dsh-bridge-test-'))
    fs.rmSync(actual, { recursive: true, force: true })
  })
  for (const directory of ['dsh-bridge', 'dsh-bridge/skill', 'scripts']) fs.mkdirSync(path.join(root, directory))
  for (const file of ['SKILL.md', 'scripts/send.py', 'dsh-bridge/skill/SKILL.md']) fs.writeFileSync(path.join(root, file), '')
  fs.writeFileSync(path.join(root, 'local.json'), JSON.stringify({ device_id: 'fixture-pc' }))
  const copy = path.join(root, 'dsh-bridge/index.mjs')
  fs.copyFileSync(bridge, copy)
  const tokenFile = path.join(root, 'token')
  const token = 'test-token-for-local-fixture'
  fs.writeFileSync(tokenFile, token)
  const { apply } = await import(pathToFileURL(copy))
  const handlers = new Map()
  const prefixes = new Map()
  const calls = []
  const tools = new Map()
  const rows = [{ id: 'existing', title: '已有位置', path: root, sessionIds: [] }]
  const session = { permission: 'default', model: null }
  const agent = { id, session, model: {
    select(value) { session.model = value; calls.push(['model', value]) },
    current() { return session.model },
  } }
  const services = {
    webServer: {
      register({ kind, path, handler }) {
        const routes = kind === 'exact' ? handlers : prefixes
        routes.set(path, handler)
        return () => routes.delete(path)
      },
      getOrigin() { return localUrl },
    },
    workspaceRegistry: {
      list() { return rows },
      get(id) { return rows.find(row => row.id === id) },
      async create(directory, title) {
        assert.equal(fs.statSync(directory).isDirectory(), true)
        const row = { id: 'new-workspace', title, path: directory, sessionIds: [] }
        rows.push(row)
        calls.push(['workspace', title])
        return row
      },
    },
    permissionPresets: {
      resolve() { return { sandbox, approval: 'never' } },
      set(target, value) { target.permission = value; calls.push(['permission', value]) },
      current(target) { return target.permission },
    },
    llm: {
      listProviders() { return [{ id: 'test-provider' }] },
      async listModels() { return [{ id: 'test-model' }] },
      async resolveCallConfig(route) { return route },
    },
    sessionController: {
      async create(options) {
        calls.push(['session', options])
        if (options.workspaceId && attach) services.workspaceRegistry.get(options.workspaceId).sessionIds.push(id)
        return { sessionId: id }
      },
      async resolveAgent() { return { agent } },
      async prompt(packet) { calls.push(['prompt', packet.mode, session.permission]); return { accepted: true } },
      async list() { return { items: [{ sessionId: id, cwd: path.join(root, 'workspace') }, { sessionId: targetId }] } },
      async state() { return { running: true } },
    },
    skills: { register() {} },
    tools: { register(definition) { tools.set(definition.name, definition) } },
  }
  const ctx = { get: (name) => services[name], effect: (fn) => fn(),
    inject(_requirements, callback) { callback(this) } }
  apply(ctx, { tokenFile, stateFile: path.join(root, 'state.json') })
  async function request(method, suffix, body) {
    const req = Readable.from(body ? [Buffer.from(JSON.stringify(body))] : [])
    const url = '/collab/dsh/v1/' + suffix
    Object.assign(req, { method, url, headers: { host: '127.0.0.1', 'x-collab-token': token } })
    let status, value
    const handler = handlers.get(url) ?? [...prefixes].find(([prefix]) => url.startsWith(prefix + '/'))?.[1]
    await handler(req, {
      writeHead(code) { status = code },
      end(text) { value = JSON.parse(text) },
    })
    return { status, value }
  }
  return { request, calls, root, services, tools, sendTool: tools.get('a2a_send'), startTool: tools.get('a2a_start') }
}

function stubPackage(t, root, respond) {
  const python = path.join(root, '.a2a-env', 'Scripts', 'python.exe')
  fs.mkdirSync(path.dirname(python), { recursive: true })
  fs.writeFileSync(python, '')
  const calls = []
  const childProcess = createRequire(import.meta.url)('node:child_process')
  const hook = t.mock.method(childProcess, 'execFile', (binary, argv, options, callback) => {
    assert.equal(binary, python)
    const child = new EventEmitter()
    child.stdin = new PassThrough()
    let input = ''
    child.stdin.on('data', chunk => { input += chunk })
    child.stdin.on('end', () => {
      calls.push({ flags: argv.slice(4), sessionId: options.env.DSH_SESSION_ID, input })
      callback(null, respond(calls.at(-1)), '')
    })
    queueMicrotask(() => child.emit('spawn'))
    return child
  })
  syncBuiltinESMExports()
  t.after(() => { hook.mock.restore(); syncBuiltinESMExports() })
  return calls
}

test('checks DSH grouping and native read-only mode before the first message', async t => {
  const { request, calls } = await fixture(t)
  const health = await request('GET', 'health')
  assert.equal(health.value.features.create_workspace, true)
  assert.equal(health.value.features.read_only, true)
  const result = await request('POST', 'sessions', { workspace: 'new:验收', model: 'test-model',
    permission: 'read-only', messageId: 'fixture-1', text: '首信' })
  assert.equal(result.value.sessionId, id)
  assert.equal(result.value.state, 'accepted')
  assert.deepEqual(calls, [['workspace', '验收'], ['session', { workspaceId: 'new-workspace' }],
    ['permission', 'read-only'], ['model', { provider: 'test-provider', model: 'test-model' }],
    ['prompt', 'queue', 'read-only']])
  assert.equal((await request('POST', 'sessions', { workspace: 'new:验收', text: '重复', messageId: 'fixture-2' })).status, 409)
  assert.equal(calls.length, 5)
})

test('rejects a mislabeled preset and never sends into unverified workspace membership', async t => {
  const unsafe = await fixture(t, { sandbox: 'workspace-write' })
  assert.equal((await unsafe.request('GET', 'health')).value.features.read_only, false)
  assert.equal((await unsafe.request('POST', 'sessions', { workspace: 'new:验收', permission: 'read-only' })).status, 400)
  assert.deepEqual(unsafe.calls, [])
  const unmatched = await fixture(t, { attach: false })
  const result = await unmatched.request('POST', 'sessions', { workspace: '已有位置', text: '未投递', messageId: 'fixture-3' })
  assert.equal(result.value.state, 'created')
  assert.equal(result.value.sessionId, id)
  assert.deepEqual(unmatched.calls, [['session', { workspaceId: 'existing' }]])
})

test('the DSH bridge admits an explicit steer in the active chat', async t => {
  const { request, calls } = await fixture(t)
  const result = await request('POST', 'messages', { sessionId: id, text: '追加', messageId: 'fixture-4', mode: 'steer' })
  assert.equal(result.value.state, 'accepted')
  assert.deepEqual(calls, [['prompt', 'steer', 'default']])
})

test('by-id queries and delivery resolve only the named conversation', async t => {
  const { request, calls } = await fixture(t)
  const bare = id.slice('session-'.length)
  const lookup = await request('GET', 'sessions/' + bare)
  assert.equal(lookup.value.sessionId, id)
  const undefinedTarget = await request('POST', 'messages', { sessionId: 'missing', registeredSession: id,
    messageId: 'fixture-5', text: '不得改投' })
  assert.equal(undefinedTarget.status, 404)
  assert.equal(calls.length, 0)
  const routed = await request('POST', 'messages', { sessionId: bare, messageId: 'fixture-6', text: '正文' })
  assert.equal(routed.value.state, 'queued')
  assert.deepEqual(calls, [['prompt', 'queue', 'default']])
})

test('the DSH send tool uses the host spelling of its owner and a single source header', async t => {
  const { sendTool } = await fixture(t)
  const packets = []
  t.mock.method(globalThis, 'fetch', async (_url, options) => {
    const packet = JSON.parse(options.body)
    packets.push(packet)
    return new Response(JSON.stringify({ ok: true, state: 'accepted', nativeId: packet.messageId }))
  })
  const bare = id.slice('session-'.length)
  const result = await sendTool.execute({ to: '本机/dsh/' + targetId, text: '原始正文' },
    { agent: { id: bare, session: { id: bare, header: {} } } })
  assert.equal(result.state, 'accepted')
  assert.equal(result.route, 'loopback')
  assert.equal(packets.length, 1)
  assert.equal(packets[0].sessionId, targetId)
  assert.equal(packets[0].text, `来源　dsh\n来源对话　chat://fixture-pc/dsh/${id}\n\n原始正文`)
  assert.equal(packets[0].mode, 'steer')
  await sendTool.execute({ to: '本机/dsh/' + targetId, text: '排队', waitIdle: 0 }, { agent: { id } })
  assert.equal(packets[1].mode, 'queue')
})

test('the DSH send tool distinguishes an identified child from an unverified chat', async t => {
  const { sendTool } = await fixture(t)
  const fetch = t.mock.method(globalThis, 'fetch', () => { throw new Error('unexpected send') })
  const args = { to: '本机/dsh/' + targetId, text: '正文' }
  const child = await sendTool.execute(args, { agent: { id, session: { id, header: { origin: 'subagent' } } } })
  const unknown = await sendTool.execute(args, { agent: { id: 'not-in-directory' } })
  const unowned = await sendTool.execute(args, {})
  assert.match(child.error, /子代理会话/)
  assert.match(unknown.error, /原生目录核验/)
  assert.match(unowned.error, /未提供发件聊天/)
  assert.deepEqual([child.state, unknown.state, unowned.state], ['not_sent', 'not_sent', 'not_sent'])
  assert.equal(fetch.mock.callCount(), 0)
})

test('the DSH startup tool requires a verified chat and an existing launcher', async t => {
  const { startTool, sendTool } = await fixture(t)
  const unknown = await startTool.execute({}, { agent: { id: 'not-in-directory' } })
  const start = await startTool.execute({}, { agent: { id } })
  const send = await sendTool.execute({to: 'new:本机/workbuddy', text: '首信', workspace: '项目'}, { agent: { id } })
  assert.equal(unknown.state, 'not_ready')
  assert.match(unknown.error, /原生目录核验/)
  assert.equal(start.state, 'unavailable')
  assert.equal(send.state, 'not_sent')
  assert.match(send.error, /启动入口/)
})

test('the DSH tool accepts one consistent workspace selection and checks reuse options', async t => {
  const { sendTool } = await fixture(t)
  const input = { to: 'new:本机/workbuddy', text: '正文' }
  const caller = { agent: { id } }
  const missing = await sendTool.execute({ ...input, reuse: true }, caller)
  const conflicting = await sendTool.execute({ ...input, workspace: '甲', create_options: { workspace: '乙' } }, caller)
  assert.equal(missing.state, 'not_sent')
  assert.match(missing.error, /需要提供 workspace/)
  assert.equal(conflicting.state, 'not_sent')
  assert.match(conflicting.error, /工作区选项不一致/)
})

test('DSH discovery, diagnostics and receipts use the shared command and verified source', async t => {
  const { root, tools, sendTool } = await fixture(t)
  const calls = stubPackage(t, root, () => '{"state":"ready"}')
  const caller = { agent: { id: id.slice('session-'.length) } }
  const unknown = await tools.get('a2a_list').execute({}, { agent: { id: 'missing' } })
  assert.equal(unknown.state, 'not_sent')
  assert.equal(calls.length, 0)

  assert.equal((await tools.get('a2a_list').execute({}, caller)).state, 'ready')
  assert.equal((await tools.get('a2a_check').execute({ software: 'workbuddy' }, caller)).state, 'ready')
  assert.equal((await tools.get('a2a_status').execute({ messageId: 'one-message' }, caller)).state, 'ready')
  await sendTool.execute({ to: 'new:other/dsh', text: '建聊', workspace: '分区',
    model: 'test-model', permission: 'read-only' }, caller)
  await sendTool.execute({ to: 'chat://other/dsh/original', text: '续聊', delivery: 'wait', waitIdle: 30 }, caller)
  assert.deepEqual(calls.map(call => call.flags), [
    ['--list'], ['--check', '--software', 'workbuddy'], ['--status', '--message-id', 'one-message'],
    ['--stdin', '--debug'], ['--stdin', '--debug'],
  ])
  assert.ok(calls.every(call => call.sessionId === id))
  const creation = JSON.parse(calls[3].input)
  assert.equal(creation.text, '建聊')
  assert.deepEqual(creation.create_options, { workspace: '分区', model: 'test-model', permission: 'read-only' })
  const followUp = JSON.parse(calls[4].input)
  assert.equal(followUp.delivery, 'wait')
  assert.equal(followUp.wait_idle, 30)
  assert.equal(followUp.queue, false)
})

test('DSH file sending reads through native workspace access before sending once', async t => {
  const { root, services, sendTool } = await fixture(t)
  const cwd = path.join(root, 'workspace')
  const reads = []
  services.fs = {
    resolve(name, options) {
      if (name === 'external-link.txt') return path.join(root, 'private.txt')
      return path.resolve(options.cwd ?? cwd, name)
    },
    contains(parent, child) { return child.startsWith(parent + path.sep) },
    stat() { return { type: 'file' } },
    readBytes(target, _signal, limit) {
      reads.push(target)
      assert.equal(limit, 65536 + 3)
      if (path.basename(target) === 'large.txt') throw Object.assign(new Error(), { code: 'FS_TOO_LARGE' })
      return Buffer.from('\ufeff较长的正文\r\n下一行\r\n', 'utf8')
    },
  }
  const calls = stubPackage(t, root, () => '{"state":"accepted"}')
  const caller = { agent: { id } }
  const to = 'chat://other/dsh/original'
  const outside = await sendTool.execute({ to, file: 'external-link.txt' }, caller)
  assert.match(outside.error, /工作区内/)
  assert.deepEqual(reads, [])
  const oversize = await sendTool.execute({ to, file: 'large.txt' }, caller)
  assert.match(oversize.error, /超过 64 KiB/)
  assert.equal(calls.length, 0)
  const result = await sendTool.execute({ to, file: 'body.txt' }, caller)
  assert.equal(result.state, 'accepted')
  assert.equal(calls.length, 1)
  assert.deepEqual(reads, [path.join(cwd, 'large.txt'), path.join(cwd, 'body.txt')])
  assert.equal(JSON.parse(calls[0].input).text, '较长的正文\r\n下一行\r\n')
})

test('DSH does not report a launched send as unsent when its receipt is missing', async t => {
  const { root, sendTool } = await fixture(t)
  const calls = stubPackage(t, root, () => '')
  const result = await sendTool.execute({ to: 'chat://other/dsh/original', text: '检查回执' }, { agent: { id } })
  assert.equal(result.state, 'uncertain')
  assert.equal(calls.length, 1)
})
