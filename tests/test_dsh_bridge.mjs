import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { Readable } from 'node:stream'
import { test } from 'node:test'
import { fileURLToPath, pathToFileURL } from 'node:url'

const bridge = fileURLToPath(new URL('../dsh-bridge/index.js', import.meta.url))
const id = 'session-11111111-2222-4333-8444-555555555555'

async function fixture(t, { sandbox = 'read-only', attach = true } = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'dsh-bridge-test-'))
  t.after(() => {
    assert.ok(path.relative(os.tmpdir(), root).startsWith('dsh-bridge-test-'))
    fs.rmSync(root, { recursive: true, force: true })
  })
  for (const directory of ['dsh-bridge', 'dsh-bridge/skill', 'scripts']) fs.mkdirSync(path.join(root, directory))
  for (const file of ['SKILL.md', 'scripts/send.py', 'dsh-bridge/skill/SKILL.md']) fs.writeFileSync(path.join(root, file), '')
  const copy = path.join(root, 'dsh-bridge/index.mjs')
  fs.copyFileSync(bridge, copy)
  const tokenFile = path.join(root, 'token')
  const token = 'test-token-for-local-fixture'
  fs.writeFileSync(tokenFile, token)
  const { apply } = await import(pathToFileURL(copy))
  const handlers = new Map()
  const prefixes = new Map()
  const calls = []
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
      getOrigin() { return null },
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
      async list() { return { items: [{ sessionId: id }] } },
      async state() { return { running: true } },
    },
    skills: { register() {} },
    tools: { register() {} },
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
  return { request, calls }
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
