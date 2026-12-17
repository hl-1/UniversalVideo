import assert from 'node:assert/strict'
import test from 'node:test'
import { resumeProgress, saveResumableVideo, videoResumeKey, type VideoCheckpoint, type VideoResumeStore } from '../src/features/video/videoResume.ts'
import type { DeliveryPlan, MediaRequest } from '../src/shared/downloads.ts'
import type { FilePickerHandle, FilePickerWritable } from '../src/features/video/types.ts'

const plan: DeliveryPlan = { download_id: 'download', mode: 'stream', destination: 'device', filename: 'video.mp4', url: '/content', fallback_url: '/content', state_url: '/state', control_url: '/control', chunk_url: '/chunk', resumable: true }
const request: MediaRequest = { url: 'https://example.com/video', media_type: 'video', destination: 'device', resume_video: true }

class MemoryStore implements VideoResumeStore {
  values = new Map<string, VideoCheckpoint>()
  async get(key: string) { return this.values.get(key) }
  async put(value: VideoCheckpoint) { this.values.set(value.key, value) }
  async delete(key: string) { this.values.delete(key) }
}

function fileHandle(initial = '') {
  let data = new TextEncoder().encode(initial)
  let modified = 1
  const handle: FilePickerHandle = {
    async getFile() { return new File([data], 'video.mp4', { type: 'video/mp4', lastModified: modified }) },
    async createWritable() {
      let cursor = 0
      const original = data.slice()
      const writer: FilePickerWritable = {
        async seek(position) { cursor = position },
        async truncate(size) { data = data.slice(0, size); if (data.byteLength < size) { const next = new Uint8Array(size); next.set(data); data = next } },
        async write(chunk) { const next = new Uint8Array(Math.max(data.byteLength, cursor + chunk.byteLength)); next.set(data); next.set(chunk, cursor); data = next; cursor += chunk.byteLength },
        async close() { modified++ },
        async abort() { data = original },
      }
      return writer
    },
  }
  return { handle, read: () => new TextDecoder().decode(data) }
}

async function checkpointFor(handle: FilePickerHandle, state: any): Promise<VideoCheckpoint> {
  const file = await handle.getFile!()
  const data = new Uint8Array(await file.arrayBuffer())
  const hash = [...new Uint8Array(await crypto.subtle.digest('SHA-256', data))].map(byte => byte.toString(16).padStart(2, '0')).join('')
  return { key: 'key', plan, request, handle, generation: state.generation, bytes: file.size, size: file.size, modified: file.lastModified, prefixHash: hash, state, updatedAt: Date.now() }
}

const settle = () => new Promise<void>(resolve => setImmediate(resolve))
async function waitUntil(condition: () => boolean) {
  for (let count = 0; count < 100 && !condition(); count++) await settle()
  assert.ok(condition(), 'expected resume state was not reached')
}

async function chunkResponse(text: string, generation: string, offset = 0, total = '*') {
  const body = new TextEncoder().encode(text)
  const hash = [...new Uint8Array(await crypto.subtle.digest('SHA-256', body))].map(byte => byte.toString(16).padStart(2, '0')).join('')
  return new Response(body, { status: 206, headers: { 'Content-Range': `bytes ${offset}-${offset + body.length - 1}/${total}`, 'X-Generation': generation, 'X-Chunk-SHA256': hash } })
}

test('resume progress keeps source completion separate from final verified save', () => {
  const progress = resumeProgress({ status: 'verified', generation: 'g', source_bytes: 100, source_total: 100, source_speed: 0, output_bytes: 4, stage: 'verified' }, 4, 'verifying')
  assert.equal(progress.phase, 'closing')
  assert.equal(progress.percent, 100)
  assert.match(progress.message!, /校验并保存/)
  assert.equal(videoResumeKey('u', 'd', 'r'), '["u","d","r"]')
})

test('resumable writer verifies each chunk, persists a checkpoint, and completes only after final state', async t => {
  const previousFetch = globalThis.fetch
  const store = new MemoryStore()
  const target = fileHandle()
  const states = [
    { status: 'running', generation: 'g1', stage: 'transferring', source_bytes: 1, source_total: 4, source_speed: 10, output_bytes: 0 },
    { status: 'verified', generation: 'g1', stage: 'verified', source_bytes: 4, source_total: 4, source_speed: 0, output_bytes: 4 },
  ]
  let stateReads = 0, completed: unknown
  globalThis.fetch = async (input, options) => {
    const url = String(input)
    if (url === '/control') return Response.json({ status: 'running', generation: 'g1', stage: 'transferring', source_bytes: 0, source_total: 4, source_speed: 0, output_bytes: 0 })
    if (url === '/state') return Response.json(states[Math.min(stateReads++, states.length - 1)])
    if (url.startsWith('/chunk?')) {
      const body = new Uint8Array([1, 2, 3, 4])
      const hash = [...new Uint8Array(await crypto.subtle.digest('SHA-256', body))].map(byte => byte.toString(16).padStart(2, '0')).join('')
      return new Response(body, { status: 206, headers: { 'Content-Range': 'bytes 0-3/*', 'X-Generation': 'g1', 'X-Chunk-SHA256': hash } })
    }
    assert.fail(`unexpected request ${url} ${String(options?.method || 'GET')}`)
  }
  t.after(() => { globalThis.fetch = previousFetch })
  const result = await saveResumableVideo(plan, target.handle, new AbortController(), {
    key: 'resume-key', request, store,
    complete: async (actual, bytes, generation) => { completed = { actual, bytes, generation } },
  })
  assert.equal(result.status, 'saved')
  assert.equal(target.read(), '\x01\x02\x03\x04')
  assert.deepEqual(completed && { bytes: (completed as any).bytes, generation: (completed as any).generation }, { bytes: 4, generation: 'g1' })
  assert.equal(store.values.size, 0)
})

test('pause commits the exact written prefix and resume seeks from that checkpoint', async t => {
  const previousFetch = globalThis.fetch
  const store = new MemoryStore(), target = fileHandle()
  let server = { status: 'ready', generation: 'g1', stage: 'transferring', source_bytes: 3, source_total: 6, source_speed: 3, output_bytes: 3 }
  let controls: any, state = '', wrote = 0
  const offsets: number[] = []
  globalThis.fetch = async (input, options) => {
    const url = String(input)
    if (url === '/state') return Response.json(server)
    if (url === '/control') {
      const action = JSON.parse(String(options?.body)).action
      if (action === 'pause') server = { ...server, status: 'paused' }
      else server = { ...server, status: 'running' }
      return Response.json(server)
    }
    const offset = Number(new URL(url, 'http://localhost').searchParams.get('offset')); offsets.push(offset)
    return chunkResponse(offset === 0 ? 'abc' : 'def', 'g1', offset, '*')
  }
  t.after(() => { globalThis.fetch = previousFetch })
  const operation = saveResumableVideo(plan, target.handle, new AbortController(), { key: 'key', request, store, pollMs: 1,
    onControls: value => { controls = value }, onState: value => { state = value }, onProgress: value => { wrote = value.bytes }, complete: async () => {} })
  await waitUntil(() => wrote === 3)
  await controls.pause()
  assert.equal(state, 'paused')
  assert.equal(target.read(), 'abc')
  assert.equal((await store.get('key'))?.bytes, 3)
  server = { ...server, status: 'verified', stage: 'verified', source_bytes: 6, output_bytes: 6 }
  await controls.resume()
  assert.equal((await operation).bytes, 6)
  assert.equal(target.read(), 'abcdef')
  assert.deepEqual(offsets, [0, 3])
})

test('a changed generation rewrites from zero and never appends a different MP4', async t => {
  const previousFetch = globalThis.fetch
  const store = new MemoryStore(), target = fileHandle('old')
  const saved = await checkpointFor(target.handle, { status: 'paused', generation: 'old', source_bytes: 3, source_total: 3, source_speed: 0, output_bytes: 3 })
  await store.put(saved)
  const state = { status: 'verified', generation: 'new', stage: 'verified', source_bytes: 3, source_total: 3, source_speed: 0, output_bytes: 3 }
  const offsets: number[] = []
  globalThis.fetch = async input => {
    if (String(input) === '/state') return Response.json(state)
    if (String(input) === '/control') return Response.json(state)
    const query = new URL(String(input), 'http://localhost').searchParams
    offsets.push(Number(query.get('offset')))
    assert.equal(query.get('generation'), 'new')
    return chunkResponse('new', 'new', 0, '3')
  }
  t.after(() => { globalThis.fetch = previousFetch })
  const result = await saveResumableVideo(plan, target.handle, new AbortController(), { key: 'key', request, store, checkpoint: saved, complete: async () => {} })
  assert.equal(result.bytes, 3)
  assert.equal(target.read(), 'new')
  assert.deepEqual(offsets, [0])
})

test('network interruption preserves a prefix and a corrupted chunk can be retried', async t => {
  const previousFetch = globalThis.fetch
  const store = new MemoryStore(), target = fileHandle()
  const state = { status: 'verified', generation: 'g', stage: 'verified', source_bytes: 4, source_total: 4, source_speed: 0, output_bytes: 4 }
  let controls: any, status = '', attempts = 0
  globalThis.fetch = async input => {
    if (['/state', '/control'].includes(String(input))) return Response.json(state)
    attempts++
    if (attempts === 1) return new Response('evil', { status: 206, headers: { 'Content-Range': 'bytes 0-3/4', 'X-Generation': 'g', 'X-Chunk-SHA256': '0'.repeat(64) } })
    return chunkResponse('good', 'g', 0, '4')
  }
  t.after(() => { globalThis.fetch = previousFetch })
  const operation = saveResumableVideo(plan, target.handle, new AbortController(), { key: 'key', request, store, onControls: value => { controls = value }, onState: value => { status = value }, complete: async () => {} })
  await waitUntil(() => status === 'retryable')
  assert.equal(target.read(), '')
  assert.equal((await store.get('key'))?.bytes, 0)
  await controls.resume()
  assert.equal((await operation).bytes, 4)
  assert.equal(target.read(), 'good')
})

test('an acknowledgement lost after server completion retries without another file writer', async t => {
  const previousFetch = globalThis.fetch
  const store = new MemoryStore(), target = fileHandle('data')
  const saved = await checkpointFor(target.handle, { status: 'verified', generation: 'g', stage: 'verified', source_bytes: 4, source_total: 4, source_speed: 0, output_bytes: 4 })
  let controls: any, status = '', confirms = 0, writers = 0
  target.handle.createWritable = async () => { writers++; throw new Error('completed file must not be rewritten') }
  const state = { ...saved.state, status: 'completed' }
  globalThis.fetch = async input => {
    assert.equal(String(input), '/state')
    return Response.json(state)
  }
  t.after(() => { globalThis.fetch = previousFetch })
  const operation = saveResumableVideo(plan, target.handle, new AbortController(), { key: 'key', request, store, checkpoint: saved,
    onControls: value => { controls = value }, onState: value => { status = value },
    complete: async () => { if (++confirms === 1) throw new TypeError('network interrupted') },
  })
  await waitUntil(() => status === 'retryable')
  assert.equal((await store.get('key'))?.bytes, 4)
  await controls.resume()
  assert.equal((await operation).bytes, 4)
  assert.equal(writers, 0)
  assert.equal(confirms, 2)
})

test('changed local files are preserved until an explicit restart', async t => {
  const previousFetch = globalThis.fetch
  const store = new MemoryStore(), target = fileHandle('good')
  const saved = await checkpointFor(target.handle, { status: 'paused', generation: 'g', source_bytes: 4, source_total: 8, source_speed: 0, output_bytes: 4 })
  saved.modified = 0
  let controls: any, status = '', writes = 0
  target.handle.createWritable = async () => { writes++; throw new Error('must not open a changed file') }
  globalThis.fetch = async (input, options) => {
    if (String(input) === '/control') return Response.json({ ...saved.state, status: JSON.parse(String(options?.body)).action === 'cancel' ? 'cancelled' : 'paused' })
    assert.equal(String(input), '/state'); return Response.json(saved.state)
  }
  t.after(() => { globalThis.fetch = previousFetch })
  const controller = new AbortController()
  const operation = saveResumableVideo(plan, target.handle, controller, { key: 'key', request, store, checkpoint: saved,
    onControls: value => { controls = value }, onState: value => { status = value }, complete: async () => {} })
  await waitUntil(() => status === 'retryable' || status === 'failed')
  assert.equal(writes, 0)
  assert.equal(target.read(), 'good')
  const rejected = assert.rejects(operation, { name: 'AbortError' })
  await controls.cancel()
  await rejected
})

test('detaching commits before another session for the same video opens its writer', async t => {
  const previousFetch = globalThis.fetch
  const store = new MemoryStore(), target = fileHandle()
  let server = { status: 'ready', generation: 'g', stage: 'transferring', source_bytes: 3, source_total: 6, source_speed: 3, output_bytes: 3 }
  let controls: any, written = 0, activeWriters = 0, maxWriters = 0
  const create = target.handle.createWritable.bind(target.handle)
  target.handle.createWritable = async options => {
    const writer = await create(options)
    activeWriters++; maxWriters = Math.max(maxWriters, activeWriters)
    const close = writer.close.bind(writer), abort = writer.abort!.bind(writer)
    writer.close = async () => { await settle(); await close(); activeWriters-- }
    writer.abort = async () => { await abort(); activeWriters-- }
    return writer
  }
  globalThis.fetch = async (input, options) => {
    if (String(input) === '/state') return Response.json(server)
    if (String(input) === '/control') {
      const action = JSON.parse(String(options?.body)).action
      if (action === 'pause') server = { ...server, status: 'paused' }
      else if (action === 'resume') server = { ...server, status: 'verified', stage: 'verified', source_bytes: 6, output_bytes: 6 }
      else server = { ...server, status: 'running' }
      return Response.json(server)
    }
    const offset = Number(new URL(String(input), 'http://localhost').searchParams.get('offset'))
    return chunkResponse(offset ? 'def' : 'abc', 'g', offset)
  }
  t.after(() => { globalThis.fetch = previousFetch })
  const first = saveResumableVideo(plan, target.handle, new AbortController(), { key: 'same-video', request, store, pollMs: 1,
    onControls: value => { controls = value }, onProgress: value => { written = value.bytes }, complete: async () => {} })
  const ended = assert.rejects(first, { name: 'VideoDownloadDetached' })
  await waitUntil(() => written === 3)
  const detaching = controls.detach()
  const second = saveResumableVideo(plan, target.handle, new AbortController(), { key: 'same-video', request, store, complete: async () => {} })
  await detaching; await ended
  assert.equal((await second).bytes, 6)
  assert.equal(target.read(), 'abcdef')
  assert.equal(maxWriters, 1)
  assert.equal(activeWriters, 0)
})

