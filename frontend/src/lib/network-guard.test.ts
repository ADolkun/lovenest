// The node project's half of src/test/network-guard.test.ts.
import http from 'node:http'
import { describe, expect, it } from 'vitest'

import { takeRequests } from '@/test/network-guard'

const HOST = 'localhost:58111'

describe('a request from the node project', () => {
  it.each<[string, () => Promise<unknown>, string]>([
    ['fetch', () => fetch(`http://${HOST}/x`), `fetch GET http://${HOST}/x`],
    [
      'http.get',
      () => new Promise<void>((done) => void http.get(`http://${HOST}/x`).on('error', () => done())),
      `connect ${HOST}`,
    ],
  ])('is blocked and recorded: %s', async (_name, send, recorded) => {
    await send().catch(() => undefined)
    expect(takeRequests()).toStrictEqual([recorded])
  })

  it.fails('fails the test when swallowed', async () => {
    await fetch(`http://${HOST}/x`).catch(() => undefined)
  })
})
