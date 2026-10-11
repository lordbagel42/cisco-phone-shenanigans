import { afterEach, beforeEach, expect, test } from 'bun:test'
import { mkdtemp, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import plugin from '../amp_switchboard_plugin'

const threadID = 'T-11111111-2222-3333-4444-555555555555'
const otherID = 'T-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
let directory = ''
let dispose: () => void = () => {}
let hooks: Record<string, Function>
let registered: Record<string, any>
let operations: string[]
let amp: any
const nativeFetch = globalThis.fetch
const savedEnv = { ...process.env }

const pause = (ms: number) => new Promise(resolve => setTimeout(resolve, ms))
async function until(predicate: () => boolean, timeout = 4000) {
	const deadline = Date.now() + timeout
	while (!predicate() && Date.now() < deadline) await pause(10)
	expect(predicate()).toBe(true)
}

beforeEach(async () => {
	directory = await mkdtemp(join(tmpdir(), 'amp-plugin-test-'))
	const tokenFile = join(directory, 'token')
	await writeFile(tokenFile, 'test-token', { mode: 0o600 })
	process.env.PHONE_PLATFORM_URL = 'http://127.0.0.1:9999'
	process.env.PHONE_PLATFORM_TOKEN_FILE = tokenFile
	process.env.AMP_SWITCHBOARD_CONFIG = join(directory, 'missing.json')
	hooks = {}; registered = {}; operations = []
	amp = {
		logger: { log() {} },
		on(name: string, handler: Function) { hooks[name] = handler },
		onDispose(handler: () => void) { dispose = handler },
		registerTool(tool: any) { registered[tool.name] = tool },
		threads: { get(id: string) {
			expect(id).toBe(threadID)
			return {
				async cancel() { operations.push('cancel') },
				state: { async get() { return 'idle' } },
				async appendUserMessage(message: any, options: any) {
					expect(message).toEqual({ type: 'user-message', content: 'Use blue' })
					expect(options).toEqual({ steer: true })
					operations.push('steer')
				},
			}
		} },
	}
})

afterEach(async () => {
	dispose()
	await pause(50)
	globalThis.fetch = nativeFetch
	for (const name of ['PHONE_PLATFORM_URL', 'PHONE_PLATFORM_TOKEN_FILE', 'AMP_SWITCHBOARD_CONFIG']) {
		if (savedEnv[name] === undefined) delete process.env[name]
		else process.env[name] = savedEnv[name]
	}
	await rm(directory, { recursive: true, force: true })
})

function mockRPC(handler: (method: string, params: any) => any) {
	globalThis.fetch = (async (url: string, init: any) => {
		expect(url).toBe('http://127.0.0.1:9999/api/v1/phone/rpc')
		expect(init.redirect).toBe('error')
		expect(init.headers.Authorization).toBe('Bearer test-token')
		const { method, params } = JSON.parse(init.body)
		const result = await handler(method, params)
		return result instanceof Response ? result : Response.json({ result })
	}) as typeof fetch
}

test('cancel is acknowledged only after the actual Amp thread becomes idle', async () => {
	let claimed = false
	let ack: any
	mockRPC(async (method, params) => {
		if (method === 'amp_ack') { ack = params.result; operations.push('ack'); return { accepted: true } }
		expect(params.thread_ids).toEqual([threadID])
		if (claimed) { await pause(50); return { commands: [], sessions: {} } }
		claimed = true
		return { commands: [{ id: 'stop-1', thread_id: threadID, action: 'cancel', expires: Date.now() / 1000 + 20 }], sessions: {} }
	})
	await plugin(amp)
	hooks['session.start']({ thread: { id: threadID } })
	await until(() => !!ack)
	expect(ack).toEqual({ ok: true, state: 'idle' })
	expect(operations).toEqual(['cancel', 'ack'])
})

test('a lost acknowledgment retries the acknowledgment without repeating steering', async () => {
	let claimed = false
	let acknowledgments = 0
	mockRPC(async (method) => {
		if (method === 'amp_ack') {
			acknowledgments++
			return acknowledgments === 1 ? new Response('', { status: 503 }) : { accepted: true }
		}
		if (claimed) { await pause(50); return { commands: [], sessions: {} } }
		claimed = true
		return { commands: [{ id: 'steer-1', thread_id: threadID, action: 'steer', text: 'Use blue', expires: Date.now() / 1000 + 20 }], sessions: {} }
	})
	await plugin(amp)
	hooks['session.start']({ thread: { id: threadID } })
	await until(() => acknowledgments === 2)
	expect(operations).toEqual(['steer'])
})

test('expired or unopened thread commands cannot stop any thread', async () => {
	let polled = false
	mockRPC(async () => {
		await pause(20)
		polled = true
		return { commands: [
			{ id: 'expired', thread_id: threadID, action: 'cancel', expires: Date.now() / 1000 - 1 },
			{ id: 'other', thread_id: otherID, action: 'cancel', expires: Date.now() / 1000 + 20 },
		], sessions: {} }
	})
	await plugin(amp)
	hooks['session.start']({ thread: { id: threadID } })
	await until(() => polled)
	expect(operations).toEqual([])
})

test('phone questions use the existing thread session and pending is not treated as consent', async () => {
	const methods: string[] = []
	mockRPC((method, params) => {
		methods.push(method)
		if (method === 'amp_poll') return { commands: [], sessions: { [threadID]: { id: 42, extension: '611042' } } }
		if (method === 'ask') {
			expect(params.session_id).toBe(42)
			expect(params.questions[0].question).toBe('Which project?')
			return { id: 'question-1' }
		}
		return { id: 'question-1', session_id: 42, state: 'pending', answers: {} }
	})
	await plugin(amp)
	const answer = JSON.parse(await registered.phone_ask_user.execute({ question: 'Which project?' }, { thread: { id: threadID } }))
	expect(answer.session_id).toBe(42)
	expect(answer.state).toBe('pending')
	expect(answer.instructions).toContain('no answer or approval')
	expect(methods).toEqual(['amp_poll', 'ask', 'question'])
})
