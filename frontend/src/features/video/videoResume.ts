import type { DeliveryPlan, DownloadProgress, MediaRequest } from '../../shared/downloads.ts'
import { readApiError } from '../../shared/api/client.ts'
import type { FilePickerHandle, FilePickerWritable } from './types.ts'

export type VideoDownloadState = 'idle' | 'running' | 'paused' | 'retryable' | 'verifying' | 'completed' | 'failed' | 'cancelled'
export type VideoResumeState = {
  status: 'ready' | 'running' | 'paused' | 'retryable' | 'verified' | 'completed' | 'cancelled' | 'failed'
  generation: string
  stage?: 'preparing' | 'transferring' | 'verifying' | 'verified'
  source_bytes: number
  source_total: number
  source_speed: number
  output_bytes: number
  error?: string
  expires_at?: number
}
export type VideoCheckpoint = {
  key: string
  plan: DeliveryPlan
  request: MediaRequest
  handle: FilePickerHandle
  generation: string
  bytes: number
  size: number
  modified: number
  prefixHash: string
  state: VideoResumeState
  updatedAt: number
}
export type VideoResumeStore = {
  get(key: string): Promise<VideoCheckpoint | undefined>
  put(checkpoint: VideoCheckpoint): Promise<void>
  delete(key: string): Promise<void>
}
export type VideoResumeControls = {
  pause(): Promise<void>
  resume(): Promise<void>
  restart(): Promise<void>
  cancel(): Promise<void>
  detach(): Promise<void>
}

export class VideoDownloadDetached extends Error {
  constructor() { super('下载进度已保存，可回到视频页面继续。'); this.name = 'VideoDownloadDetached' }
}

const CHUNK_BYTES = 1024 * 1024
const CHECKPOINT_BYTES = 64 * CHUNK_BYTES
const HASH_BYTES = 64 * 1024
let database: Promise<IDBDatabase> | undefined
const sessions = new Map<string, { detach: () => Promise<void> }>()

function openDatabase() {
  return database ||= new Promise<IDBDatabase>((resolve, reject) => {
    if (typeof indexedDB === 'undefined') { reject(new Error('浏览器无法保存续传记录。')); return }
    const request = indexedDB.open('videodream-video-downloads', 1)
    request.onupgradeneeded = () => request.result.createObjectStore('checkpoints', { keyPath: 'key' })
    request.onsuccess = () => resolve(request.result)
    request.onerror = () => reject(request.error)
    request.onblocked = () => reject(new Error('续传记录被其他页面占用。'))
  }).catch(error => { database = undefined; throw error })
}

async function transaction<T>(mode: IDBTransactionMode, operation: (store: IDBObjectStore) => IDBRequest<T>): Promise<T> {
  const db = await openDatabase()
  return new Promise<T>((resolve, reject) => {
    const tx = db.transaction('checkpoints', mode)
    const request = operation(tx.objectStore('checkpoints'))
    tx.oncomplete = () => resolve(request.result)
    tx.onerror = () => reject(tx.error || request.error)
    tx.onabort = () => reject(tx.error || new Error('续传记录未保存。'))
  })
}

export const videoResumeStore: VideoResumeStore = {
  get: key => transaction('readonly', store => store.get(key)),
  async put(checkpoint) { await transaction('readwrite', store => store.put(checkpoint)) },
  async delete(key) { await transaction('readwrite', store => store.delete(key)) },
}

export const videoResumeKey = (uid: string, device: string, record: string) => JSON.stringify([uid, device, record])

export async function probeVideoResumeHandle(handle: FilePickerHandle | null): Promise<boolean> {
  if (!handle?.getFile || !globalThis.crypto?.subtle || typeof indexedDB === 'undefined') return false
  let writer: FilePickerWritable | undefined
  try {
    await openDatabase()
    writer = await handle.createWritable({ keepExistingData: true })
    return Boolean(writer.seek && writer.truncate)
  } catch { return false }
  finally { await writer?.abort?.().catch(() => {}) }
}

export async function authorizeVideoHandle(handle: FilePickerHandle) {
  const permission = await handle.queryPermission?.({ mode: 'readwrite' })
  if (permission && permission !== 'granted' && await handle.requestPermission?.({ mode: 'readwrite' }) !== 'granted') {
    throw new Error('需要授权原文件的读写权限才能继续。')
  }
}

export async function sha256(data: Uint8Array<ArrayBuffer>) {
  const digest = await crypto.subtle.digest('SHA-256', data)
  return [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, '0')).join('')
}

async function fileHash(file: File) {
  const head = new Uint8Array(await file.slice(0, HASH_BYTES).arrayBuffer())
  const tail = new Uint8Array(await file.slice(Math.max(head.length, file.size - HASH_BYTES)).arrayBuffer())
  const sample = new Uint8Array(head.length + tail.length)
  sample.set(head); sample.set(tail, head.length)
  return sha256(sample)
}

export async function validateVideoCheckpoint(checkpoint: VideoCheckpoint) {
  if (!checkpoint.handle.getFile) throw new Error('浏览器无法读取原文件，请重新下载。')
  const file = await checkpoint.handle.getFile()
  if (file.size !== checkpoint.bytes || file.size !== checkpoint.size || file.lastModified !== checkpoint.modified
      || await fileHash(file) !== checkpoint.prefixHash) {
    throw new Error('原文件已被修改或替换。为避免损坏文件，请选择重新下载。')
  }
}

export function resumeProgress(state: VideoResumeState, bytes: number, status: VideoDownloadState, message?: string): DownloadProgress {
  const downloaded = state.source_total > 0 && state.source_bytes >= state.source_total
  const closing = downloaded || state.stage === 'verifying' || state.status === 'verified'
  return { video: true, phase: closing ? 'closing' : state.stage === 'preparing' ? 'preparing' : 'transferring',
    bytes, total: state.status === 'verified' ? state.output_bytes : null, speed: 0, eta: null,
    sourceBytes: state.source_bytes, sourceTotal: state.source_total || null, sourceSpeed: Math.max(0, state.source_speed),
    percent: state.source_total > 0 ? Math.min(100, state.source_bytes / state.source_total * 100) : null,
    status, message: message || (status === 'paused' ? '已暂停，已保存当前进度' : status === 'retryable' || status === 'failed' ? state.error || '下载中断，可继续下载'
      : closing ? '下载完成，正在校验并保存' : '正在下载并保存') }
}

class ResumeHttpError extends Error {
  readonly status: number
  constructor(message: string, status: number) { super(message); this.status = status }
}

async function jsonState(response: Response): Promise<VideoResumeState> {
  if (!response.ok) throw new ResumeHttpError(await readApiError(response), response.status)
  const raw = await response.json()
  if (typeof raw.generation !== 'string' || !raw.generation) throw new Error('下载状态缺少有效的文件版本。')
  for (const name of ['source_bytes', 'source_total', 'output_bytes']) {
    const value = Number(raw[name] || 0)
    if (!Number.isSafeInteger(value) || value < 0) throw new Error('下载进度数据无效。')
    raw[name] = value
  }
  raw.source_speed = Number(raw.source_speed || 0)
  return raw
}

async function verifiedChunk(response: Response, generation: string, offset: number, available: number) {
  if (response.status === 204 || response.status === 409) { void response.body?.cancel(); return null }
  if (response.status !== 206) throw new ResumeHttpError(await readApiError(response), response.status)
  const range = /^bytes (\d+)-(\d+)\/(\*|\d+)$/.exec(response.headers.get('Content-Range') || '')
  const length = range ? Number(range[2]) - Number(range[1]) + 1 : 0
  if (!range || Number(range[1]) !== offset || length <= 0 || length > CHUNK_BYTES
      || (range[3] !== '*' && (Number(range[3]) < available || Number(range[2]) >= Number(range[3])))
      || response.headers.get('X-Generation') !== generation) {
    void response.body?.cancel()
    throw new Error('下载块的文件版本或偏移不匹配，未写入文件。')
  }
  const chunk = new Uint8Array(length), reader = response.body?.getReader()
  if (!reader) throw new Error('下载块缺少数据，可继续重试。')
  let written = 0
  try {
    while (true) {
      const next = await reader.read()
      if (next.done) break
      if (written + next.value.byteLength > length) throw new Error('下载块超过声明长度，未写入文件。')
      chunk.set(next.value, written); written += next.value.byteLength
    }
    if (written !== length || await sha256(chunk) !== response.headers.get('X-Chunk-SHA256')?.toLowerCase()) throw new Error('下载块完整性校验失败，可继续重试。')
    return chunk
  } finally { void reader.cancel().catch(() => {}); reader.releaseLock() }
}

type ResumeOptions = {
  key: string
  request: MediaRequest
  checkpoint?: VideoCheckpoint
  store?: VideoResumeStore
  pollMs?: number
  onControls?: (controls: VideoResumeControls) => void
  onProgress?: (progress: DownloadProgress) => void
  onState?: (status: VideoDownloadState, busy: boolean) => void
  onCheckpoint?: (checkpoint: VideoCheckpoint) => void
  replan?: () => Promise<DeliveryPlan>
  complete: (plan: DeliveryPlan, bytes: number, generation: string) => Promise<void>
}

export async function saveResumableVideo(initialPlan: DeliveryPlan, handle: FilePickerHandle, controller: AbortController, options: ResumeOptions) {
  let previousSession = false
  while (sessions.has(options.key)) {
    previousSession = true
    await sessions.get(options.key)!.detach()
  }
  const store = options.store || videoResumeStore
  let plan = initialPlan, checkpoint = options.checkpoint, generation = checkpoint?.generation || ''
  let bytes = checkpoint?.bytes || 0, committed = bytes, writer: FilePickerWritable | undefined
  let state: VideoResumeState = checkpoint?.state || { status: 'ready', generation: '', source_bytes: 0, source_total: 0, source_speed: 0, output_bytes: 0 }
  let status: VideoDownloadState = 'running', busy = false, finished = false
  let detachRequested = false, finishDetach!: () => void
  const detached = new Promise<void>(resolve => { finishDetach = resolve })
  let action: 'pause' | 'resume' | 'restart' | 'cancel' | undefined
  let activeRead: AbortController | undefined, wake: (() => void) | undefined
  let writeFailed = false
  let actionDone: { resolve: () => void; reject: (error: unknown) => void } | undefined
  const publish = (message?: string) => { options.onState?.(status, busy); options.onProgress?.(resumeProgress(state, bytes, status, message)) }
  const request = async <T>(operation: (signal: AbortSignal) => Promise<T>): Promise<T> => {
    const current = new AbortController()
    activeRead = current
    const relay = () => current.abort(controller.signal.reason)
    if (controller.signal.aborted) relay()
    else controller.signal.addEventListener('abort', relay, { once: true })
    const timer = setTimeout(() => current.abort(new Error('连接超过 30 秒没有进展，可继续重试。')), 30_000)
    let stop: (() => void) | undefined
    try {
      return await Promise.race([operation(current.signal), new Promise<T>((_, reject) => {
        stop = () => reject(current.signal.reason || new DOMException('下载已暂停', 'AbortError'))
        if (current.signal.aborted) stop()
        else current.signal.addEventListener('abort', stop, { once: true })
      })])
    } finally {
      clearTimeout(timer); controller.signal.removeEventListener('abort', relay)
      if (stop) current.signal.removeEventListener('abort', stop)
      if (activeRead === current) activeRead = undefined
    }
  }
  const readState = async () => request(async signal => jsonState(await fetch(plan.state_url!, { signal })))
  const control = async (name: 'start' | 'pause' | 'resume' | 'restart' | 'cancel') => request(async signal => jsonState(await fetch(plan.control_url!, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: name, generation: generation || undefined, committed_bytes: bytes }), signal,
  })))
  const requestAction = (next: NonNullable<typeof action>) => {
    if (finished) return Promise.resolve()
    if (busy) return Promise.reject(new Error('正在处理上一个操作，请稍候。'))
    busy = true; action = next; activeRead?.abort(); wake?.(); publish()
    return new Promise<void>((resolve, reject) => { actionDone = { resolve, reject } })
  }
  const controls: VideoResumeControls = {
    pause: () => requestAction('pause'),
    async resume() { await authorizeVideoHandle(handle); await requestAction('resume') },
    async restart() { await authorizeVideoHandle(handle); await requestAction('restart') },
    cancel: () => requestAction('cancel'),
    detach() { detachRequested = true; activeRead?.abort(); wake?.(); return detached },
  }
  const session = { detach: controls.detach }
  sessions.set(options.key, session)
  options.onControls?.(controls)
  const aborted = () => { activeRead?.abort(controller.signal.reason); wake?.() }
  controller.signal.addEventListener('abort', aborted)
  const pauseOnLeave = () => { if (!finished && ['running', 'verifying'].includes(status) && !busy) void controls.pause().catch(() => {}) }
  if (typeof window !== 'undefined') window.addEventListener?.('pagehide', pauseOnLeave)

  const persist = async () => {
    if (!handle.getFile) throw new Error('浏览器无法保存续传记录。')
    const file = await handle.getFile()
    if (file.size !== bytes) throw new Error('目标文件大小与下载进度不一致，请重新下载。')
    checkpoint = { key: options.key, plan, request: options.request, handle, generation, bytes,
      size: file.size, modified: file.lastModified, prefixHash: await fileHash(file), state: { ...state }, updatedAt: Date.now() }
    await store.put(checkpoint)
    committed = bytes; options.onCheckpoint?.(checkpoint)
  }
  const closeWriter = async () => {
    if (writer) {
      const current = writer; writer = undefined
      if (writeFailed) { await current.abort?.(); bytes = committed; writeFailed = false }
      else {
        try { await current.truncate!(bytes); await current.close() }
        catch (error) { await current.abort?.().catch(() => {}); bytes = committed; throw error }
      }
    }
    await persist()
  }
  const openWriter = async () => {
    if (checkpoint) await validateVideoCheckpoint(checkpoint)
    else if (bytes && (!handle.getFile || (await handle.getFile()).size !== bytes)) throw new Error('本地文件与保存进度不一致，请重新下载。')
    writer = await handle.createWritable({ keepExistingData: true })
    if (!writer.seek || !writer.truncate) {
      await writer.abort?.(); writer = undefined
      throw new Error('浏览器不支持文件续写，请使用普通下载。')
    }
    if (!bytes) await writer.truncate(0)
    await writer.seek(bytes)
  }
  const rebase = async (next: VideoResumeState) => {
    if (generation && generation !== next.generation) {
      await writer?.abort?.(); writer = undefined
      bytes = committed = 0; checkpoint = undefined
      await store.delete(options.key)
    }
    generation = next.generation; state = next
  }
  const wait = (ms = options.pollMs ?? 500) => new Promise<void>(resolve => {
    const done = () => { clearTimeout(timer); wake = undefined; resolve() }
    const timer = setTimeout(done, ms)
    wake = done
    if (controller.signal.aborted || action) done()
  })
  const settleAction = (error?: unknown) => {
    busy = false
    if (error) actionDone?.reject(error); else actionDone?.resolve()
    actionDone = undefined; publish()
  }

  try {
    if (previousSession) {
      const latest = await store.get(options.key)
      if (latest) {
        checkpoint = latest; generation = latest.generation; bytes = committed = latest.bytes; state = latest.state
        plan = latest.plan
      }
    }
    try {
      await rebase(await readState())
      if (checkpoint) {
        await validateVideoCheckpoint(checkpoint)
        if (!['verified', 'completed'].includes(state.status)) await rebase(await control('resume'))
      } else await rebase(await control('start'))
      if (!['verified', 'completed'].includes(state.status) || state.output_bytes !== bytes) await openWriter()
      publish()
    } catch (error) {
      state.error = error instanceof Error ? error.message : '下载准备失败。'
      status = error instanceof ResumeHttpError && [401, 403, 404, 410].includes(error.status) ? 'failed' : 'retryable'
      publish()
    }
    while (true) {
      controller.signal.throwIfAborted()
      if (detachRequested) {
        const paused = await control('pause').catch(() => undefined)
        if (paused) await rebase(paused)
        if (generation) await closeWriter()
        status = 'paused'; publish()
        throw new VideoDownloadDetached()
      }
      if (action) {
        const requested = action; action = undefined
        try {
          if (requested === 'cancel') {
            await writer?.abort?.(); writer = undefined; bytes = committed
            await control('cancel'); await store.delete(options.key)
            status = 'cancelled'; settleAction(); throw new DOMException('下载已取消', 'AbortError')
          }
          if (requested === 'pause') {
            await rebase(await control('pause'))
            await closeWriter(); status = 'paused'
          } else {
            if (requested === 'restart') {
              await writer?.abort?.(); writer = undefined; bytes = committed = 0; checkpoint = undefined
              await store.delete(options.key)
              try { await rebase(await control('restart')) }
              catch (error) {
                if (!(error instanceof ResumeHttpError && [409, 410].includes(error.status) && options.replan)) throw error
                plan = await options.replan(); generation = ''; await rebase(await readState()); await rebase(await control('start'))
              }
            } else {
              if (checkpoint) await validateVideoCheckpoint(checkpoint)
              const next = await readState()
              await rebase(next)
              if (!['verified', 'completed'].includes(next.status)) await rebase(await control('resume'))
            }
            if (!['verified', 'completed'].includes(state.status) || state.output_bytes !== bytes) await openWriter()
            status = 'running'
          }
          settleAction()
        } catch (error) {
          if (status === 'cancelled') throw error
          state.error = error instanceof Error ? error.message : '下载操作失败，可重试。'
          status = error instanceof ResumeHttpError && [401, 403, 404, 410].includes(error.status) ? 'failed' : 'retryable'
          settleAction(error)
        }
        continue
      }
      if (['paused', 'retryable', 'failed'].includes(status)) { await wait(60_000); continue }
      try {
        await rebase(await readState())
        if (['retryable', 'paused', 'failed', 'cancelled'].includes(state.status)) {
          await closeWriter()
          status = state.status === 'cancelled' ? 'cancelled' : state.status === 'failed' ? 'failed' : state.status === 'retryable' ? 'retryable' : 'paused'
          publish()
          if (status === 'cancelled') throw new DOMException('下载已取消', 'AbortError')
          continue
        }
        status = state.stage === 'verifying' || state.source_total > 0 && state.source_bytes >= state.source_total ? 'verifying' : 'running'
        publish()
        if (state.output_bytes < bytes) throw new Error('服务端文件前缀短于本地进度，请重新下载。')
        if (['verified', 'completed'].includes(state.status) && state.output_bytes === bytes && bytes > 0) {
          await closeWriter()
          await options.complete(plan, bytes, generation)
          await store.delete(options.key)
          status = 'completed'; finished = true; publish('已保存到你选择的位置。')
          return { status: 'saved' as const, bytes, plan }
        }
        if (!writer) await openWriter()
        if (state.output_bytes > bytes) {
          if (controller.signal.aborted) controller.signal.throwIfAborted()
          const query = new URLSearchParams({ generation, offset: String(bytes), limit: String(CHUNK_BYTES) })
          const chunk = await request(async signal => verifiedChunk(await fetch(`${plan.chunk_url!}${plan.chunk_url!.includes('?') ? '&' : '?'}${query}`, { signal }), generation, bytes, state.output_bytes))
          if (!chunk) { await wait(); continue }
          if (action) continue
          if (!writer) throw new Error('本地文件写入器已关闭，可继续重试。')
          writeFailed = true; await writer.write(chunk); writeFailed = false
          bytes += chunk.byteLength; publish()
          if (bytes >= Math.max(CHECKPOINT_BYTES, committed * 2)) { await closeWriter(); await openWriter() }
          continue
        }
        await wait()
      } catch (error) {
        if (controller.signal.aborted) throw error
        if (action) continue
        if (status === 'cancelled') throw error
        try { await closeWriter() }
        catch (commitError) { state.error = commitError instanceof Error ? commitError.message : '当前进度未能保存。' }
        state.error ||= error instanceof Error ? error.message : '连接中断，可继续下载。'
        status = error instanceof ResumeHttpError && [401, 403, 404, 410].includes(error.status) ? 'failed' : 'retryable'
        publish()
      } finally { activeRead = undefined }
    }
  } catch (error) {
    if (controller.signal.aborted || status === 'cancelled') {
      await writer?.abort?.().catch(() => {}); writer = undefined
      if (status !== 'cancelled') await fetch(plan.control_url!, { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'cancel', generation, committed_bytes: committed }) }).catch(() => {})
      await store.delete(options.key).catch(() => {})
    }
    throw error
  } finally {
    finished = true; settleAction()
    await writer?.abort?.().catch(() => {})
    controller.signal.removeEventListener('abort', aborted)
    if (typeof window !== 'undefined') window.removeEventListener?.('pagehide', pauseOnLeave)
    if (sessions.get(options.key) === session) sessions.delete(options.key)
    finishDetach()
  }
}
