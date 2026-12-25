/**
 * No test reaches the network: jsdom serves from localhost:3000, where a
 * running app listens. Every request is blocked, and fails the test that made
 * it even when the code under test swallows the error.
 */
import { AsyncLocalStorage } from 'node:async_hooks'
import net from 'node:net'
import { setImmediate } from 'node:timers/promises'
import { afterAll, afterEach, type RunnerTestSuite } from 'vitest'

import { networkAllowlist } from './network-allowlist'

const BLOCKED = 'network blocked in tests'
Reflect.set(globalThis, 'networkGuardInstalled', true)
// Set while an already recorded request runs, so its socket is not recorded again.
const recorded = new AsyncLocalStorage<boolean>()
let pending: string[] = []
let requested = false
let finishedFile: string | undefined

/** The requests recorded since the last call, which no longer fail anything. */
export function takeRequests(): string[] {
  const requests = pending
  pending = []
  return requests
}

export function unstubbedComplaint(file: string, requests: readonly string[]): string | undefined {
  if (requests.length === 0 || file in networkAllowlist) return undefined
  return [
    'Unstubbed network request (blocked). Stub it at the API module, see .claude/rules/frontend-tests.md:',
    ...new Set(requests),
  ].join('\n  ')
}

function ranWhole(suite: Readonly<RunnerTestSuite>): boolean {
  return suite.tasks.every((task) => (task.type === 'suite' ? ranWhole(task) : task.mode === 'run'))
}

export function staleComplaint(
  file: string,
  suite: Readonly<RunnerTestSuite>,
  madeRequests: boolean,
): string | undefined {
  // A filtered or skipped test may be the one that makes the request.
  if (madeRequests || !(file in networkAllowlist) || !ranWhole(suite)) return undefined
  return `${file} made no unstubbed request: delete its entry in src/test/network-allowlist.ts`
}

function record(request: string): void {
  requested = true
  pending.push(request)
  if (finishedFile === undefined) return
  // No hook is left to fail, so fail the run.
  const complaint = unstubbedComplaint(finishedFile, takeRequests())
  if (complaint) {
    process.nextTick(() => {
      throw new Error(complaint)
    })
  }
}

function socketTarget(first: unknown, second: unknown): string {
  // net.connect() hands Socket#connect its arguments already normalized into an array.
  const target: unknown = Array.isArray(first) ? first[0] : first
  if (typeof target === 'number') return `${typeof second === 'string' ? second : 'localhost'}:${target}`
  if (typeof target !== 'object' || target === null) return String(target)
  const { host, port, path } = target as { host?: string; port?: number; path?: string }
  return port === undefined ? String(path) : `${host ?? 'localhost'}:${port}`
}

// Every TCP and pipe connection starts here, whatever library opens it.
net.Socket.prototype.connect = function (this: net.Socket, ...args: unknown[]): net.Socket {
  if (!recorded.getStore()) record(`connect ${socketTarget(args[0], args[1])}`)
  process.nextTick(() => this.destroy(new Error(BLOCKED)))
  return this
} as typeof net.Socket.prototype.connect

const realFetch = globalThis.fetch
globalThis.fetch = (input, init): Promise<Response> => {
  const request = input instanceof Request ? input : undefined
  const url = request?.url ?? String(input)
  if (/^(data|blob):/.test(url)) return realFetch(input, init)
  record(`fetch ${init?.method ?? request?.method ?? 'GET'} ${url}`)
  return Promise.reject(new TypeError('fetch failed', { cause: new Error(BLOCKED) }))
}

if (typeof XMLHttpRequest !== 'undefined') {
  const opened = new WeakMap<XMLHttpRequest, { request: string; url: string; sync: boolean }>()
  const { open, send } = XMLHttpRequest.prototype
  XMLHttpRequest.prototype.open = function (this: XMLHttpRequest, ...args: unknown[]): void {
    Reflect.apply(open, this, args)
    const url = new URL(String(args[1]), document.baseURI).href
    opened.set(this, {
      request: `XHR ${String(args[0])} ${url}`,
      url,
      sync: args[2] === false,
    })
  }
  XMLHttpRequest.prototype.send = function (this: XMLHttpRequest, body): void {
    const xhr = opened.get(this)
    if (!xhr || !/^https?:/.test(xhr.url)) {
      send.call(this, body)
      return
    }
    record(xhr.request)
    // jsdom runs a synchronous request in a worker thread, out of the socket block's reach.
    if (xhr.sync) throw new DOMException(BLOCKED, 'NetworkError')
    recorded.run(true, () => send.call(this, body))
  }
}

async function failOnRequests(file: string): Promise<void> {
  // A request made as the test ends is still in the client's promise chain.
  await setImmediate()
  const complaint = unstubbedComplaint(file, takeRequests())
  if (complaint) throw new Error(complaint)
}

// Registered before the other setup files' hooks, so it runs after their cleanup.
afterEach(({ task }) => failOnRequests(task.file.name))

// eslint-disable-next-line no-empty-pattern -- vitest reads the fixtures a hook uses off its first parameter
afterAll(async ({}, suite) => {
  const { name } = suite.file ?? suite
  await failOnRequests(name)
  finishedFile = name
  const complaint = staleComplaint(name, suite, requested)
  if (complaint) throw new Error(complaint)
})
