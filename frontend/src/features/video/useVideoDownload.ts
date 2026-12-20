import { computed, reactive, ref, shallowRef, watch, type Ref } from 'vue'
import { extractHttpUrl } from '../../shared/utils/downloadInput.ts'
import { readApiError } from '../../shared/api/client.ts'
import { safeFilename } from './format.ts'
import { saveResponseToFile, waitForFileSave } from './fileSave.ts'
import { downloadFilename, downloadMedia, nativeDownload, progressText, saveMessage as deliveryMessage, type DownloadProgress } from '../../shared/downloads.ts'
import { downloadedPreviewUrl } from './videoPreview.ts'
import type { AudioSettings, ParseResult, TaskResult, FilePickerHandle } from './types'
import { authorizeVideoHandle, resumeProgress, videoResumeKey, videoResumeStore, VideoDownloadDetached, type VideoCheckpoint, type VideoDownloadState, type VideoResumeControls } from './videoResume.ts'

type DownloadContext = {
  audio: AudioSettings
  url: Ref<string>
  parseResult: Ref<ParseResult | null>
  activeRecordId: Ref<string>
  revisions: { record: number }
  errorMessage: Ref<string>
  saveMessage: Ref<string>
  loadingDownload: Ref<boolean>
  task: Ref<TaskResult | null>
  selectedFormat: Ref<string>
  saveHandle: Ref<FilePickerHandle | null>
  savingFile: Ref<boolean>
  pollingTimer: Ref<number | undefined>
  localVideoUrl: Ref<string>
  prepareFormats: () => Promise<boolean>
  suggestedExtension: () => string
  refreshTaskReferences: () => Promise<void>
  resumeScope?: () => { uid: string; device: string }
}

export function useVideoDownload(context: DownloadContext) {
  const {
    url,
    parseResult,
    activeRecordId,
    revisions,
    errorMessage,
    saveMessage,
    loadingDownload,
    task,
    selectedFormat,
    saveHandle,
    savingFile,
    pollingTimer,
    localVideoUrl,
    prepareFormats,
    suggestedExtension,
    refreshTaskReferences,
  } = context

  let pollingRevision = 0
  let activePoll: { revision: number; taskId: string } | null = null
  let handledTaskId = ''
  let activeSave: AbortController | null = null
  const savedTasks = reactive(new Set<string>())
  const fileSaved = computed(() => {
    const id = task.value?.task_id
    if (!id) return false
    if (savedTasks.has(id)) return true
    try { return window.localStorage?.getItem(`videodream.video.saved.${id}`) === '1' } catch { return false }
  })
  const saveProgress = ref('')
  const downloadProgress = ref<DownloadProgress | null>(null)
  const downloadDestination = ref<'device' | 'library'>('device')
  const downloadState = ref<VideoDownloadState>('idle')
  const downloadControlBusy = ref(false)
  const controls = shallowRef<VideoResumeControls | null>(null)
  const restoredCheckpoint = shallowRef<VideoCheckpoint | null>(null)
  let restoreRevision = 0
  const canPauseDownload = computed(() => Boolean(controls.value && downloadState.value === 'running'))
  const canResumeDownload = computed(() => Boolean((controls.value || restoredCheckpoint.value) && ['paused', 'retryable'].includes(downloadState.value)))
  const canRestartDownload = computed(() => Boolean((controls.value || restoredCheckpoint.value) && !['completed', 'cancelled'].includes(downloadState.value)))
  const checkpointKey = () => {
    const scope = context.resumeScope?.()
    return scope?.uid && activeRecordId.value ? videoResumeKey(scope.uid, scope.device, activeRecordId.value) : ''
  }
  watch(() => [checkpointKey(), parseResult.value?.webpage_url], async () => {
    const revision = ++restoreRevision, key = checkpointKey()
    if (!key || !parseResult.value || activeSave || typeof indexedDB === 'undefined') return
    try {
      const checkpoint = await videoResumeStore.get(key)
      if (!checkpoint || revision !== restoreRevision || activeSave || key !== checkpointKey()) return
      restoredCheckpoint.value = checkpoint
      downloadState.value = checkpoint.state.status === 'retryable' ? 'retryable' : 'paused'
      downloadProgress.value = resumeProgress(checkpoint.state, checkpoint.bytes, downloadState.value, '检测到未完成下载，可继续保存到原文件')
      saveProgress.value = progressText(downloadProgress.value)
      task.value = { task_id: checkpoint.plan.download_id, status: 'running', progress: downloadProgress.value.percent || 0,
        message: '检测到未完成下载，可继续保存到原文件', filename: checkpoint.plan.filename, destination: 'device' }
    } catch { /* Ordinary downloading remains available if browser storage is disabled. */ }
  }, { immediate: true, flush: 'post' })

  async function runControl(operation: (() => Promise<void>) | undefined) {
    if (!operation || downloadControlBusy.value) return
    errorMessage.value = ''
    try { await operation() }
    catch (error) { errorMessage.value = error instanceof Error ? error.message : '下载操作失败，请重试。' }
  }
  const pauseDownload = () => runControl(controls.value?.pause)
  async function resumeDownload() {
    if (controls.value) return runControl(controls.value.resume)
    const checkpoint = restoredCheckpoint.value
    if (!checkpoint || downloadControlBusy.value) return
    downloadControlBusy.value = true
    try { await authorizeVideoHandle(checkpoint.handle) }
    catch (error) { errorMessage.value = error instanceof Error ? error.message : '需要重新授权原文件。'; return }
    finally { downloadControlBusy.value = false }
    await runDownload(checkpoint)
  }
  async function restartDownload() {
    if (controls.value) return runControl(controls.value.restart)
    const checkpoint = restoredCheckpoint.value
    if (!checkpoint || downloadControlBusy.value) return
    downloadControlBusy.value = true
    try {
      await authorizeVideoHandle(checkpoint.handle)
      await fetch(checkpoint.plan.control_url!, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action: 'cancel', generation: checkpoint.generation }) }).catch(() => {})
      await videoResumeStore.delete(checkpoint.key)
      restoredCheckpoint.value = null; task.value = null
      await runDownload(undefined, checkpoint)
    } catch (error) { errorMessage.value = error instanceof Error ? error.message : '重新下载失败。' }
    finally { downloadControlBusy.value = false }
  }

  async function chooseSaveHandle(file?: TaskResult) {
    if (!window.showSaveFilePicker) return null
    const savedExtension = file?.filename?.split('.').pop()?.toLowerCase()
    const ext = !file && context.audio?.enabled ? context.audio.format : savedExtension && ['mp4', 'webm', 'mkv', 'm4a', 'mp3'].includes(savedExtension) ? savedExtension : suggestedExtension()
    return window.showSaveFilePicker({
      suggestedName: downloadFilename(file?.filename || safeFilename(parseResult.value?.title || 'VideoDream', ext)),
      types: [
        {
          description: ['m4a', 'mp3'].includes(ext) ? 'Audio file' : 'Video file',
          accept:
            ['m4a', 'mp3'].includes(ext)
              ? { 'audio/mp4': ['.m4a'], 'audio/mpeg': ['.mp3'] }
              : { 'video/mp4': ['.mp4'], 'video/webm': ['.webm'], 'video/x-matroska': ['.mkv'] },
        },
      ],
    })
  }

  async function startDownload() {
    await runDownload()
  }

  async function runDownload(checkpoint?: VideoCheckpoint, restart?: VideoCheckpoint) {
    const audio = !checkpoint && !restart && context.audio?.enabled ? { ...context.audio } : null
    const destination = audio ? 'device' : downloadDestination.value
    const target = checkpoint?.request.url || restart?.request.url || parseResult.value?.webpage_url || extractHttpUrl(url.value)
    if (!target || loadingDownload.value || savingFile.value || (!checkpoint && ['pending', 'running'].includes(task.value?.status || ''))) return
    const revision = revisions.record
    const recordId = activeRecordId.value
    errorMessage.value = ''
    saveMessage.value = ''
    downloadState.value = 'running'
    controls.value = null
    loadingDownload.value = true
    stopPolling()
    saveHandle.value = null
    handledTaskId = ''
    task.value = null

    const controller = new AbortController()
    activeSave = controller
    try {
      // The picker must run during the click, before format refresh or parsing.
      const handle = checkpoint?.handle || restart?.handle || (destination === 'device' && audio?.format !== 'original' ? await chooseSaveHandle() : null)
      savingFile.value = destination === 'device'
      task.value = { task_id: `local-${Date.now()}`, status: 'running', progress: 0, message: '正在准备下载', destination }
      downloadProgress.value = { phase: 'preparing', bytes: 0, total: null, speed: 0, eta: null, video: !audio }
      saveProgress.value = progressText(downloadProgress.value)
      if ((!checkpoint && !restart && !await prepareFormats()) || revision !== revisions.record) return
      controller.signal.throwIfAborted()
      const formats = parseResult.value?.formats || []
      const audioId = audio?.track ? 'audio-track:' + audio.track :
        (formats.find(f => f.format_id.startsWith('sniffpair:')) || formats.find(f => f.format_id.startsWith('sniff:') || f.format_id === 'douyin-public'))?.format_id
      const request = checkpoint?.request || restart?.request || { url: target, title: parseResult.value?.title?.slice(0,255), ...(audio ? { format_id: audioId, media_type: 'audio' as const, audio_format: audio.format, compatibility: true }
          : { format_id: selectedFormat.value || undefined }),
        parse_record_id: recordId || undefined, destination }
      const result = await downloadMedia(request, {
        handle, controller, resumeKey: checkpoint?.key || restart?.key || checkpointKey(), resumeCheckpoint: checkpoint,
        preparedPlan: checkpoint?.plan,
        onResumeControls(value) { if (revision === revisions.record) controls.value = value },
        onResumeState(value, busy) { if (revision === revisions.record) { downloadState.value = value; downloadControlBusy.value = busy } },
        onResumeCheckpoint(value) { if (revision === revisions.record) restoredCheckpoint.value = value },
        onTask(data) {
          if (revision !== revisions.record) return
          task.value = data
          saveProgress.value = data.message || '正在准备文件…'
          downloadProgress.value = { phase: 'transferring', bytes: 0, total: null, speed: 0, eta: null, video: !audio, percent: Math.min(99, data.progress || 0) }
        },
        onProgress(progress) {
          if (revision !== revisions.record) return
          saveProgress.value = progressText(progress)
          downloadProgress.value = progress
          if (task.value && progress.percent != null) task.value.progress = progress.percent
        },
      })
      if (revision !== revisions.record) return
      task.value = { task_id: result.plan.task_id || result.plan.download_id, status: 'finished', progress: 100,
        message: deliveryMessage(result), filename: result.plan.filename, destination,
        download_url: result.status === 'library' ? result.plan.url : undefined }
      if (result.status === 'saved') savedTasks.add(task.value.task_id)
      restoredCheckpoint.value = null; downloadState.value = 'completed'
      saveMessage.value = deliveryMessage(result)
      void refreshTaskReferences().catch(() => {})
    } catch (error) {
      if (error instanceof VideoDownloadDetached) return
      if (revision === revisions.record && !(error instanceof DOMException && error.name === 'AbortError')) {
        errorMessage.value = error instanceof Error ? error.message : '下载失败。'
        downloadState.value = 'failed'
        if (task.value) { task.value.status = 'failed'; task.value.error = errorMessage.value }
      } else if (task.value && revision === revisions.record) { task.value.status = 'cancelled'; task.value.message = '下载已取消'; downloadState.value = 'cancelled' }
    } finally {
      if (activeSave === controller) activeSave = null
      if (revision === revisions.record) { loadingDownload.value = false; savingFile.value = false; saveProgress.value = ''; downloadProgress.value = null }
    }
  }

  async function startPolling(taskId: string) {
    stopPolling()
    const polling = pollingRevision
    const tick = async () => {
      await pollTask(taskId, polling)
      if (polling === pollingRevision && task.value?.task_id === taskId && ['pending', 'running'].includes(task.value.status)) {
        pollingTimer.value = window.setTimeout(() => void tick(), 1200)
      }
    }
    await tick()
  }

  async function pollTask(taskId: string, polling = pollingRevision) {
    if (polling !== pollingRevision || activePoll?.revision === polling || restoredCheckpoint.value || controls.value) return
    const request = { revision: polling, taskId }
    activePoll = request
    const revision = revisions.record
    try {
      const response = await fetch(`/api/tasks/${taskId}`)
      if (!response.ok) throw new Error(await readApiError(response))
      const data = await response.json()
      if (polling !== pollingRevision || revision !== revisions.record || restoredCheckpoint.value || controls.value || (task.value && task.value.task_id !== taskId)) return
      task.value = data
      if (['finished', 'failed', 'cancelled'].includes(task.value?.status || '')) {
        stopPolling()
        if (handledTaskId === taskId) return
        handledTaskId = taskId
        const handle = saveHandle.value
        saveHandle.value = null
        const playable = downloadedPreviewUrl(task.value)
        if (playable) localVideoUrl.value = playable
        // History refresh must not delay or repeat the claimed automatic save.
        void refreshTaskReferences().catch(() => {})
        if (task.value?.status === 'finished' && task.value.download_url && handle) await saveFinishedFile(handle)
      }
    } catch (error) {
      if (polling !== pollingRevision || revision !== revisions.record || (task.value && task.value.task_id !== taskId)) return
      stopPolling()
      errorMessage.value = error instanceof Error ? error.message : '任务状态查询失败。'
    } finally {
      if (activePoll === request) activePoll = null
    }
  }

  async function saveFinishedFile(handle?: FilePickerHandle | null) {
    if (!task.value?.download_url || activeSave || savingFile.value) return
    const snapshot = { ...task.value }
    const revision = revisions.record
    const filename = snapshot.filename || safeFilename(parseResult.value?.title || 'VideoDream', suggestedExtension())
    const controller = new AbortController()
    activeSave = controller
    const current = () => activeSave === controller && revision === revisions.record && task.value?.task_id === snapshot.task_id
    savingFile.value = true
    saveProgress.value = '正在选择保存位置…'
    errorMessage.value = ''
    saveMessage.value = ''

    try {
      const usePicker = Boolean(handle || window.showSaveFilePicker)
      const targetHandle = usePicker ? handle || (await chooseSaveHandle(snapshot)) : null
      if (!current() || controller.signal.aborted) return
      if (usePicker && !targetHandle) return
      if (!targetHandle) {
        nativeDownload(snapshot.download_url!, filename)
        saveMessage.value = '已交给浏览器下载，请在浏览器下载列表中查看保存结果。'
        return
      }
      saveProgress.value = '正在读取视频文件…'
      const response = await waitForFileSave(() => fetch(snapshot.download_url!, { signal: controller.signal }), controller)
      if (!response.ok) throw new Error(await waitForFileSave(() => readApiError(response), controller))
      if (targetHandle) {
        await saveResponseToFile(response, targetHandle, controller, (written, total) => {
          if (!current()) return
          const size = (written / 1024 / 1024).toFixed(1)
          saveProgress.value = total
            ? `正在保存到本机：${size} / ${(total / 1024 / 1024).toFixed(1)} MB（${Math.min(99, Math.floor(written / total * 100))}%）`
            : `正在保存到本机：${size} MB`
        }, () => { if (current()) saveProgress.value = '正在完成文件写入…' })
        if (current() && !controller.signal.aborted) {
          savedTasks.add(snapshot.task_id)
          try { window.localStorage?.setItem(`videodream.video.saved.${snapshot.task_id}`, '1') } catch { /* Saving works even when browser storage is unavailable. */ }
          saveMessage.value = '已保存到你选择的位置。'
        }
        return
      }


    } catch (error) {
      if (current() && !(error instanceof DOMException && error.name === 'AbortError')) {
        errorMessage.value = error instanceof Error ? error.message : '保存文件失败，请重试另存为。'
      }
      controller.abort(error)
    } finally {
      if (activeSave === controller) {
        activeSave = null
        savingFile.value = false
        saveProgress.value = ''
      }
    }
  }

  function cancelSave() {
    if (controls.value) { void runControl(controls.value.cancel); return }
    if (restoredCheckpoint.value && !activeSave) {
      const checkpoint = restoredCheckpoint.value
      restoredCheckpoint.value = null
      void videoResumeStore.delete(checkpoint.key).catch(() => {})
      void fetch(checkpoint.plan.control_url!, { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'cancel', generation: checkpoint.generation }) }).catch(() => {})
      downloadState.value = 'cancelled'; downloadProgress.value = null; saveProgress.value = ''
      if (task.value) { task.value.status = 'cancelled'; task.value.message = '下载已取消' }
      return
    }
    if (!activeSave) return
    activeSave.abort(new DOMException('保存已取消', 'AbortError'))
    saveMessage.value = '已取消本次保存，可直接重试另存为。'
  }

  function stopPolling() {
    pollingRevision++
    if (pollingTimer.value !== undefined) {
      window.clearTimeout(pollingTimer.value)
      pollingTimer.value = undefined
    }
  }

  function resetDownload() {
    stopPolling()
    if (controls.value) {
      void controls.value.detach().catch(() => {})
    } else activeSave?.abort(new DOMException('已切换视频', 'AbortError'))
    activeSave = null
    savingFile.value = false
    saveProgress.value = ''
    downloadProgress.value = null
    controls.value = null
    restoredCheckpoint.value = null
    downloadState.value = 'idle'
    downloadControlBusy.value = false
    restoreRevision++
    saveHandle.value = null
  }

  return { chooseSaveHandle, startDownload, startPolling, pollTask, saveFinishedFile, stopPolling, resetDownload, cancelSave, fileSaved, saveProgress, downloadProgress, downloadDestination,
    downloadState, downloadControlBusy, canPauseDownload, canResumeDownload, canRestartDownload, pauseDownload, resumeDownload, restartDownload }
}
