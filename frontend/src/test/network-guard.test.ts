import { existsSync } from 'node:fs'
import http from 'node:http'
import https from 'node:https'
import net from 'node:net'
import path from 'node:path'
import type { RunnerTestSuite } from 'vitest'
import { describe, expect, it, vi } from 'vitest'

import { api } from '@/lib/api'
import { networkAllowlist } from '@/test/network-allowlist'
import { staleComplaint, takeRequests, unstubbedComplaint } from '@/test/network-guard'

// Nothing has to listen there; a port of its own, so a hole in the guard reaches no app.
const HOST = 'localhost:58111'
const URL_ = `http://${HOST}/x`
const PAGE = `${location.origin}/x`
const LISTED = 'src/components/auth-controls.test.tsx'
const UNLISTED = 'src/components/unlisted.test.tsx'

function settled(run: (done: () => void) => void): Promise<void> {
  return new Promise<void>(run)
}

function xhr(method: string, url: string): Promise<void> {
  return settled((done) => {
    const request = new XMLHttpRequest()
    request.onloadend = () => done()
    request.open(method, url)
    request.send()
  })
}

const transports: [string, () => Promise<unknown>, string][] = [
  ['fetch of a string', () => fetch(URL_), `fetch GET ${URL_}`],
  ['fetch of a URL', () => fetch(new URL(URL_), { method: 'PUT' }), `fetch PUT ${URL_}`],
  ['fetch of a Request', () => fetch(new Request(URL_, { method: 'POST' })), `fetch POST ${URL_}`],
  ['fetch of a relative path', () => fetch('/x'), 'fetch GET /x'],
  ['XHR to a relative path', () => xhr('GET', '/x'), `XHR GET ${PAGE}`],
  ['XHR to a full URL', () => xhr('POST', URL_), `XHR POST ${URL_}`],
  ['the API client', () => api.get('/accounts'), `XHR GET ${location.origin}/api/accounts`],
  [
    'a WebSocket',
    () =>
      settled((done) => {
        new WebSocket(`ws://${HOST}/x`).onerror = () => done()
      }),
    `connect ${HOST}`,
  ],
  ['http.get', () => settled((done) => void http.get(URL_).on('error', () => done())), `connect ${HOST}`],
  ['https.get', () => settled((done) => void https.get(`https://${HOST}/x`).on('error', () => done())), `connect ${HOST}`],
  ['net.connect', () => settled((done) => void net.connect(58111).on('error', () => done())), `connect ${HOST}`],
  [
    'Socket#connect',
    () => settled((done) => void new net.Socket().on('error', () => done()).connect(58111, '127.0.0.1')),
    'connect 127.0.0.1:58111',
  ],
  ['a pipe', () => settled((done) => void net.connect('/tmp/x.sock').on('error', () => done())), 'connect /tmp/x.sock'],
]

describe('a request is blocked and recorded once', () => {
  it.each(transports)('by %s', async (_name, send, recorded) => {
    await send().catch(() => undefined)
    expect(takeRequests()).toStrictEqual([recorded])
  })

  it('by a synchronous XHR', () => {
    const request = new XMLHttpRequest()
    request.open('GET', URL_, false)
    expect(() => request.send()).toThrow('network blocked in tests')
    expect(takeRequests()).toStrictEqual([`XHR GET ${URL_}`])
  })

  it('by no beacon or event stream, which jsdom lacks', () => {
    expect('sendBeacon' in navigator).toBe(false)
    expect(typeof EventSource).toBe('undefined')
  })
})

describe('the test fails', () => {
  it.fails('when the code under test swallows the error', async () => {
    await fetch(URL_).catch(() => undefined)
  })

  it.fails('when the request is still queued as it ends', () => {
    api.get('/accounts').catch(() => undefined)
  })

  let late: Promise<unknown> | undefined

  it('but not yet when a request waits on a timer', () => {
    late = new Promise((resolve) => setTimeout(resolve, 20)).then(() => fetch(URL_)).catch(() => undefined)
    expect(takeRequests()).toStrictEqual([])
  })

  it.fails('once that request lands in a later one', async () => {
    await late
  })
})

describe('what needs no network still works', () => {
  it('fetches and requests a data URL', async () => {
    await expect((await fetch('data:text/plain,ok')).text()).resolves.toBe('ok')
    const request = new XMLHttpRequest()
    await settled((done) => {
      request.onloadend = () => done()
      request.open('GET', 'data:text/plain,ok')
      request.send()
    })
    expect(request.responseText).toBe('ok')
    expect(takeRequests()).toStrictEqual([])
  })

  it('passes a stubbed request', async () => {
    vi.stubGlobal('fetch', () => Promise.resolve(new Response('stubbed')))
    await expect((await fetch(URL_)).text()).resolves.toBe('stubbed')
    vi.unstubAllGlobals()
    vi.spyOn(api, 'get').mockResolvedValue({ data: 'stubbed' })
    await expect(api.get('/accounts')).resolves.toStrictEqual({ data: 'stubbed' })
    vi.restoreAllMocks()
    expect(takeRequests()).toStrictEqual([])
  })
})

function task(mode: string): unknown {
  return { type: 'test', mode }
}

function suite(...tasks: unknown[]): RunnerTestSuite {
  return { type: 'suite', tasks } as RunnerTestSuite
}

describe('the allowlist', () => {
  it.each(Object.keys(networkAllowlist))('lists a file that exists: %s', (file) => {
    expect(existsSync(path.join(import.meta.dirname, '../..', file))).toBe(true)
  })

  it.each<[string, string, string[], string | undefined]>([
    ['an unlisted file that asked', UNLISTED, ['a', 'b', 'a'], 'a\n  b'],
    ['an unlisted file that did not', UNLISTED, [], undefined],
    ['a listed file that asked', LISTED, ['a'], undefined],
    ['a listed file that did not', LISTED, [], undefined],
  ])('judges a test of %s', (_name, file, requests, listedRequests) => {
    const complaint = unstubbedComplaint(file, requests)
    expect(complaint?.slice(complaint.indexOf('\n') + 3)).toBe(listedRequests)
  })

  it.each<[string, string, RunnerTestSuite, boolean, boolean]>([
    ['a listed file that asked for nothing', LISTED, suite(task('run')), false, true],
    ['and ran a nested suite whole', LISTED, suite(suite(task('run')), task('run')), false, true],
    ['a listed file that asked', LISTED, suite(task('run')), true, false],
    ['a listed file run in part', LISTED, suite(task('run'), task('skip')), false, false],
    ['with the left-out test in a nested suite', LISTED, suite(suite(task('skip'))), false, false],
    ['with a test still to write', LISTED, suite(task('todo')), false, false],
    ['an unlisted file that asked for nothing', UNLISTED, suite(task('run')), false, false],
  ])('calls an entry stale for %s', (_name, file, tasks, asked, stale) => {
    expect(staleComplaint(file, tasks, asked) !== undefined).toBe(stale)
  })
})
