<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, useId, watch } from 'vue'
import { saveRemoteFile } from '../../shared/downloads'
import BilingualTranscript from './components/BilingualTranscript.vue'
import BilingualSummary from './components/BilingualSummary.vue'
import MindMapCanvas from './components/MindMapCanvas.vue'
import ExecutionTiming from './components/ExecutionTiming.vue'
import BilibiliLoginDialog from './components/BilibiliLoginDialog.vue'
import VideoHistory from './components/VideoHistory.vue'
import WatermarkEditor from '../watermark/WatermarkEditor.vue'
import OverseasPlatforms from './OverseasPlatforms.vue'
import { ArrowRight, ChevronDown, Download, Eraser, ExternalLink, History, LoaderCircle, Music2, Play, RotateCcw, ShieldCheck, Trash2, Video, X } from 'lucide-vue-next'
import { formatDuration, plainMarkdown } from './format'
import { useVideoWorkspace } from './useVideoWorkspace'
import { bilibiliQualityOptions } from './videoFormats'

const emit = defineEmits<{ back: []; activate: [] }>()
const returnMusicCenter = () => { resetPreview(); emit('back') }
const {
  audio, learning, audioTracks, playbackTime,
  bilibiliStatus, bilibiliDialog, bilibiliForSummary, bilibiliSpeechOnly, bilibiliBusy, bilibiliError, bilibiliQr,
  openBilibiliLogin, refreshBilibiliQr, closeBilibiliLogin, disconnectBilibili,
  loadingFormats, refreshBilibiliFormats,
  activeRecordId,
  browserBusy,
  browserSession,
  canDownload,
  canPauseDownload,
  downloadDestination,
  canResumeDownload,
  canRestartDownload,
  canPreview,
  canSummarize,
  cancelSave,
  changeMapView,
  changeMode,
  closeVerificationBrowser,
  coverFailed,
  currentMapView,
  errorMessage,
  fileSaved,
  downloadProgress,
  downloadState,
  downloadControlBusy,
  handlePreviewError,
  handlePreviewReady,
  handlePreviewFirstFrame,
  hasRecentLinks,
  hideRecentLinksSoon,
  historyPanel,
  loadingDownload,
  loadingMindMap,
  loadingParse,
  loadingSummary,
  generateMindMap,
  statusFetchMs,
  mapRenderMs,
  mindMapTask,
  mindMapTone,
  mindMapVersions,
  mode,
  open,
  openVerificationBrowser,
  openVideoRecord,
  parseResult,
  parseVideo,
  pauseDownload,
  previewError,
  previewMessage,
  previewNotice,
  silentPreviewUrl,
  continueSilentPreview,
  previewState,
  previewUrl,
  previewVideoRef,
  recentLinks,
  recordMessage,
  removeRecentLink,
  removedVideoRecord,
  renderedMindMap,
  reparseHistory,
  resetPreview,
  resumeDownload,
  restartDownload,
  retryVerifiedVideo,
  saveFinishedFile,
  saveMessage,
  saveProgress,
  savePlaybackProgress,
  saveVideoView,
  savingFile,
  scheduleVideoView,
  seekToTimestamp,
  selectMindMap,
  selectRecentLink,
  selectSummary,
  selectedFormat,
  showRecentLinks,
  sourceHost,
  startDownload,
  startMindMap,
  startPreview,
  startSummary,
  summaryTab,
  summaryTask,
  summaryTone,
  summaryVersions,
  supported,
  task,
  taskTone,
  url,
  verificationMessage,
  verificationTarget,
  videoWorkspace,
  viewSaveStatus,
} = useVideoWorkspace(returnMusicCenter, () => emit('activate'))

const manuscript = computed(() => summaryTask.value?.result?.bilingual)
async function cancelLearning() {
  const id = summaryTask.value?.task_id
  if (!id) return
  try {
    const res = await fetch('/api/summaries/' + id + '/cancel', { method: 'POST' })
    if (!res.ok) throw new Error()
  } catch { if (id === summaryTask.value?.task_id) errorMessage.value = '未能取消文稿任务，请刷新后重试。' }
}

// 暂停和刷新恢复后仍保留进度卡片，保存完成由服务端确认决定。
const showingDownloadProgress = computed(() => savingFile.value || Boolean(downloadProgress.value
  && ['running', 'paused', 'retryable', 'verifying', 'failed'].includes(downloadState.value)))
const downloadTaskTitle = computed(() => {
  if (downloadState.value === 'paused') return '已暂停'
  if (downloadState.value === 'retryable') return '下载中断，可继续'
  if (downloadState.value === 'failed') return '下载无法继续，请重新下载'
  if (showingDownloadProgress.value) return downloadProgress.value?.phase === 'preparing' ? '准备下载'
    : downloadState.value === 'verifying' || downloadProgress.value?.phase === 'closing' ? '下载完成，正在校验并保存' : '下载并保存'
  if (task.value?.status === 'finished') return fileSaved.value ? '已保存到本机'
    : task.value.message?.includes('已交给浏览器') ? '已交给浏览器下载' : '视频文件已就绪'
  return task.value?.status === 'failed' ? '下载失败' : task.value?.status === 'cancelled' ? '已取消' : '任务进行中'
})
const downloadTaskMessage = computed(() => {
  if (['paused', 'retryable', 'failed'].includes(downloadState.value)) return downloadProgress.value?.message || saveProgress.value || task.value?.message
  return showingDownloadProgress.value ? saveProgress.value : fileSaved.value ? '已保存到你选择的位置。' : task.value?.message
})

const qualityMenuOpen = ref(false)
const qualityMenuAbove = ref(false)
const qualityMenuHeight = ref(440)
const qualityRoot = ref<HTMLElement | null>(null)
const qualityTrigger = ref<HTMLButtonElement | null>(null)
const qualityMenuId = useId()
const isBilibili = computed(() => Boolean(parseResult.value?.bilibili_access)
  || sourceHost.value === 'bilibili.com' || sourceHost.value.endsWith('.bilibili.com') || sourceHost.value === 'b23.tv')
const qualities = computed(() => bilibiliQualityOptions(parseResult.value?.formats || [], selectedFormat.value))
const selectedQuality = computed(() => qualities.value.find(item => item.format_ids.includes(selectedFormat.value)))
function toggleQualityMenu() {
  if (!qualityMenuOpen.value) {
    const rect = qualityTrigger.value?.getBoundingClientRect()
    if (rect) {
      const above = rect.top - 16
      const below = window.innerHeight - rect.bottom - 16
      const needed = Math.min(440, (qualities.value.length + 1) * 48 + 18)
      qualityMenuAbove.value = below < needed && above > below
      qualityMenuHeight.value = Math.max(80, Math.min(440, qualityMenuAbove.value ? above : below))
    }
  }
  qualityMenuOpen.value = !qualityMenuOpen.value
}
function chooseQuality(id: string) {
  selectedFormat.value = id
  qualityMenuOpen.value = false
  resetPreview()
  void nextTick(() => qualityTrigger.value?.focus())
}
function closeQualityMenu(event: PointerEvent) {
  if (event.target instanceof Node && !qualityRoot.value?.contains(event.target)) qualityMenuOpen.value = false
}
function leaveQualityMenu(event: FocusEvent) {
  if (!(event.relatedTarget instanceof Node) || !qualityRoot.value?.contains(event.relatedTarget)) qualityMenuOpen.value = false
}
async function qualityKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && qualityMenuOpen.value) {
    event.preventDefault(); qualityMenuOpen.value = false; qualityTrigger.value?.focus(); return
  }
  if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return
  event.preventDefault()
  if (!qualityMenuOpen.value) toggleQualityMenu()
  await nextTick()
  const options = Array.from(qualityRoot.value?.querySelectorAll<HTMLButtonElement>('[role="option"]') || [])
  if (!options.length) return
  const index = options.findIndex(item => item === document.activeElement)
  const next = event.key === 'Home' ? 0 : event.key === 'End' ? options.length - 1
    : event.key === 'ArrowDown' ? (index + 1) % options.length : index < 0 ? options.length - 1 : (index - 1 + options.length) % options.length
  options[next]?.focus()
}
watch([activeRecordId, loadingFormats], () => { qualityMenuOpen.value = false })
watch([isBilibili, qualities, selectedFormat], () => {
  const selected = parseResult.value?.formats.find(item => item.format_id === selectedFormat.value)
  if (isBilibili.value && selected && (selected.has_video === false || /^(?:音频|audio)/i.test(selected.label)
    || ['m4a', 'mp3', 'aac', 'wav', 'flac', 'opus', 'ogg'].includes(selected.ext?.toLowerCase() || ''))) {
    selectedFormat.value = ''; resetPreview()
  }
})
onMounted(() => document.addEventListener('pointerdown', closeQualityMenu))
onBeforeUnmount(() => document.removeEventListener('pointerdown', closeQualityMenu))
defineExpose({ open })
</script>

<template>
  <div class="tools-page">
    <header class="topbar">
      <a class="brand" href="#" @click.prevent="returnMusicCenter">
        <span class="brand-mark">VD</span>
        <span>VideoDream</span>
      </a>
      <nav class="nav-links" aria-label="主导航">
        <a href="#" @click.prevent="returnMusicCenter">音乐中心</a>
        <a href="#workspace">下载工作台</a>
        <a href="#watermark">视频去水印</a>
        <a href="#platforms">支持平台</a>
        <a href="#notice">授权提醒</a>
      </nav>
      <a class="login-pill" href="#workspace"><Download :size="16" />下载工作台</a>
    </header>

    <main>
      <section id="workspace" class="hero">
        <div class="hero-copy">
          <span class="eyebrow">视频与音乐</span>
          <h1>VideoDream</h1>
        </div>
        <section class="download-panel" aria-label="下载工作台">
          <div class="download-modes" role="tablist" aria-label="下载类型">
            <button id="video-tab" role="tab" :aria-selected="mode === 'video'" :tabindex="mode === 'video' ? 0 : -1" aria-controls="video-panel" :class="{ active: mode === 'video' }" @click="changeMode('video')" @keydown.right.prevent="changeMode('music', true)" @keydown.left.prevent="changeMode('music', true)"><Video :size="21" /><span>视频下载</span></button>
            <button type="button" @click="changeMode('music')"><Music2 :size="21" /><span>音乐中心</span></button>
          </div>
          <div v-show="mode === 'video'" id="video-panel" role="tabpanel" aria-labelledby="video-tab">
          <nav class="video-workspace-tabs" aria-label="视频工作台视图"><button :class="{ active: videoWorkspace === 'current' }" @click="videoWorkspace = 'current'"><Video :size="17" />当前视频</button><button :class="{ active: videoWorkspace === 'history' }" @click="saveVideoView(); videoWorkspace = 'history'"><History :size="17" />解析历史</button></nav>
          <VideoHistory v-if="videoWorkspace === 'history'" ref="historyPanel" @open="openVideoRecord" @reparse="reparseHistory" @removed="removedVideoRecord" />
          <div v-show="videoWorkspace === 'current'">
          <div class="search-area">
            <form class="link-composer" @submit.prevent="parseVideo()">
              <textarea
                v-model="url"
                aria-label="视频链接或分享文字"
                placeholder="粘贴视频链接或分享文字…"
                autocomplete="off"
                @focus="showRecentLinks = true"
                @blur="hideRecentLinksSoon"
                @keydown.ctrl.enter.prevent="parseVideo()"
              />
              <div class="composer-footer"><span class="composer-source">抖音 · B站 · 小红书 · 微博</span><button class="composer-submit" type="submit" :disabled="loadingParse || !url.trim()"><LoaderCircle v-if="loadingParse" :size="18" class="spin" /><ArrowRight v-else :size="18" />{{ loadingParse ? '解析中' : '解析视频' }}</button></div>
            </form>
            <div v-if="showRecentLinks && hasRecentLinks" class="recent-links" aria-label="最近输入链接">
              <div class="video-recent-head"><span>最近提交</span><button class="video-icon" title="清空最近链接" aria-label="清空最近链接" @mousedown.prevent="removeRecentLink()"><Trash2 :size="15" /></button></div>
              <div v-for="item in recentLinks" :key="item.id" class="video-recent-row"><button type="button" @mousedown.prevent="selectRecentLink(item.url)"><span>最近</span><strong>{{ item.url }}</strong></button><button class="video-icon" title="删除最近链接" aria-label="删除最近链接" @mousedown.prevent="removeRecentLink(item.id)"><X :size="15" /></button></div>
            </div>
          </div>

          <p v-if="errorMessage" class="error-text">{{ errorMessage }}</p>
          <p v-if="recordMessage" class="video-record-message">{{ recordMessage }}</p>
          <p v-if="activeRecordId && viewSaveStatus" class="video-save-status" :class="{ failed: !['已保存', '保存中'].includes(viewSaveStatus) }" role="status">{{ viewSaveStatus === '已保存' ? '播放进度与选项已保存' : viewSaveStatus === '保存中' ? '正在保存播放进度与选项' : viewSaveStatus }}</p>
          <div v-if="verificationTarget || browserSession?.visible" class="browser-verification" role="status" aria-live="polite">
            <div class="verification-status"><ShieldCheck :size="18" /><span>{{ verificationMessage }}</span></div>
            <div class="verification-actions">
              <button v-if="verificationTarget" type="button" class="secondary-action compact" :disabled="browserBusy || loadingParse" @click="openVerificationBrowser"><ExternalLink :size="16" />{{ browserSession?.visible ? '显示验证窗口' : '打开验证窗口' }}</button>
              <button v-if="verificationTarget" type="button" class="composer-submit" :disabled="browserBusy || loadingParse" @click="retryVerifiedVideo"><LoaderCircle v-if="loadingParse" :size="16" class="spin" /><RotateCcw v-else :size="16" />验证完成，重新解析</button>
              <button v-if="browserSession?.visible" type="button" class="verification-icon" aria-label="关闭验证窗口" title="关闭验证窗口，保留会话" :disabled="browserBusy || loadingParse" @click="closeVerificationBrowser()"><X :size="18" /></button>
              <button type="button" class="verification-icon" aria-label="清除抖音会话" title="清除抖音会话" :disabled="browserBusy || loadingParse" @click="closeVerificationBrowser(true)"><Eraser :size="18" /></button>
            </div>
          </div>
          <p v-if="saveMessage" class="success-text">{{ saveMessage }}</p>

          <div v-if="parseResult" class="result-card">
            <div class="cover-wrap">
              <video
                v-if="previewUrl"
                ref="previewVideoRef"
                :src="previewUrl"
                :poster="parseResult.thumbnail || undefined"
                controls
                playsinline
                preload="metadata"
                @timeupdate="savePlaybackProgress"
                @pause="scheduleVideoView"
                @loadedmetadata="handlePreviewReady"
                @loadeddata="handlePreviewFirstFrame"
                @error="handlePreviewError"
              />
              <template v-else>
                <img
                  v-if="parseResult.thumbnail && !coverFailed"
                  :src="parseResult.thumbnail"
                  :alt="parseResult.title"
                  @error="coverFailed = true"
                />
                <div v-else class="cover-empty">VD</div>
                <button
                  v-if="canPreview"
                  type="button"
                  class="preview-play-button"
                  :aria-label="previewState === 'error' ? '重新连接视频' : '播放视频'"
                  :title="previewState === 'error' ? '重新连接视频' : '播放视频'"
                  @click="silentPreviewUrl ? continueSilentPreview() : startPreview()"
                >
                  <RotateCcw v-if="previewState === 'error'" :size="21" /><Play v-else :size="21" />
                </button>
              </template>
              <div v-if="previewState === 'loading'" class="preview-loading" role="status">
                <span class="preview-spinner" aria-hidden="true"></span>
                <span>{{ previewMessage || '正在连接视频' }}</span>
                <button type="button" class="secondary-action compact" @click="resetPreview">取消</button>
              </div>
            </div>
            <div class="video-meta">
              <span class="status-chip">解析成功</span>
              <h2>{{ parseResult.title }}</h2>
              <div class="meta-row">
                <span v-if="parseResult.uploader">{{ parseResult.uploader }}</span>
                <span v-if="parseResult.duration">{{ formatDuration(parseResult.duration) }}</span>
                <a
                  v-if="parseResult.webpage_url"
                  :href="parseResult.webpage_url"
                  target="_blank"
                  rel="noreferrer"
                >
                  {{ sourceHost || '打开原网页' }}
                </a>
              </div>
              <div v-if="previewState === 'error' && previewError" class="preview-error" role="alert">
                <span>{{ previewError }}</span>
                <button type="button" class="secondary-action compact" @click="startPreview()">重试播放</button>
              </div>
              <p v-if="previewNotice" class="video-record-message" role="status">{{ previewNotice }}<button v-if="silentPreviewUrl" type="button" class="secondary-action compact" @click="continueSilentPreview">继续无声预览</button></p>
              <div class="study-switch" role="group" aria-label="下载类型">
                <button :aria-pressed="!audio.enabled" :disabled="loadingDownload || savingFile" @click="audio.enabled = false"><Video :size="16"/> 视频下载</button>
                <button :aria-pressed="audio.enabled" :disabled="loadingDownload || savingFile" @click="audio.enabled = true"><Music2 :size="16"/> 音频下载</button>
              </div>
              <label v-if="(audio.enabled || learning.enabled) && audioTracks.length" class="format-select">
                <span>下载和转写音轨</span>
                <select v-model="audio.track" :disabled="loadingDownload || !canSummarize">
                  <option value="">自动选择最佳音轨</option>
                  <option v-for="f in audioTracks" :key="f.format_id" :value="f.format_id">{{ f.language || '语言未标注' }} · {{ f.label }}</option>
                </select>
              </label>
              <label v-if="audio.enabled" class="format-select">
                <span>音频格式</span>
                <select v-model="audio.format" :disabled="loadingDownload">
                  <option value="mp3">MP3 · 推荐</option><option value="m4a">M4A</option><option value="original">原始音频 · 合并源转 M4A</option>
                </select>
                <small>仅保存原声音频到本机，保留背景音。</small>
              </label>
              <div v-else-if="isBilibili" ref="qualityRoot" class="quality-select" @keydown="qualityKeydown" @focusout="leaveQualityMenu">
                <span class="quality-caption">下载画质</span>
                <button ref="qualityTrigger" type="button" class="quality-trigger" :disabled="loadingFormats"
                  aria-label="下载画质" aria-haspopup="listbox" :aria-expanded="qualityMenuOpen" :aria-controls="qualityMenuId"
                  @click="toggleQualityMenu">
                  <span>{{ selectedQuality?.label || '自动' }}<em v-if="selectedQuality?.hdr"> · {{ selectedQuality.hdr }}</em></span>
                  <ChevronDown :size="17" aria-hidden="true" :class="{ rotated: qualityMenuOpen }" />
                </button>
                <div v-if="qualityMenuOpen" :id="qualityMenuId" class="quality-menu" :class="{ 'opens-above': qualityMenuAbove }"
                  :style="{ maxHeight: `${qualityMenuHeight}px` }" role="listbox" aria-label="下载画质选项">
                  <button v-for="item in qualities" :key="`${item.label}:${item.hdr}`" type="button" role="option"
                    :aria-selected="item.format_ids.includes(selectedFormat)" @click="chooseQuality(item.format_id)">
                    <span>{{ item.label }}<em v-if="item.hdr"> · {{ item.hdr }}</em></span>
                  </button>
                  <button type="button" role="option" :aria-selected="selectedFormat === ''" @click="chooseQuality('')">自动</button>
                </div>
              </div>
              <label v-else class="format-select">
                <span>下载格式</span>
                <select v-model="selectedFormat" :disabled="loadingFormats" @change="resetPreview">
                  <option value="">自动选择最佳格式</option>
                  <option v-for="item in parseResult.formats" :key="item.format_id" :value="item.format_id">
                    {{ item.label }}
                  </option>
                </select>
              </label>
              <p v-if="isBilibili && !audio.enabled" class="quality-audio-hint">自动合并音视频，保存为一个带声音的视频文件。</p>
              <select v-if="!audio.enabled" v-model="downloadDestination" :disabled="loadingDownload || savingFile" aria-label="下载保存目标"><option value="device">保存到本机</option><option value="library">保存到云端资料库</option></select>
              <button class="primary-action" :disabled="!canDownload" @click="startDownload">
                {{ loadingDownload ? '下载处理中' : audio.enabled ? '下载原声音频' : downloadDestination === 'library' ? '保存到云端资料库' : '选择位置并下载' }}
              </button>
              <div class="study-switch" role="group" aria-label="AI 内容生成">
                <button :aria-pressed="!learning.enabled" @click="learning.enabled = false">视频总结</button>
                <button :aria-pressed="learning.enabled" @click="learning.enabled = true">双语文稿</button>
              </div>
              <template v-if="learning.enabled">
                <div class="study-fields">
                  <label>原文语言 → 简体中文
                    <select v-model="learning.language">
                      <option value="auto">自动识别原语言</option><option value="en">英语</option><option value="ja">日语</option>
                      <option value="ko">韩语</option><option value="zh">中文</option><option value="fr">法语</option><option value="es">西班牙语</option>
                    </select>
                  </label>
                  <label>文稿来源
                    <select v-model="learning.source">
                      <option value="hybrid">智能混合 · 推荐（需授权）</option><option value="auto">自动 · 原语言字幕优先</option><option value="subtitle">仅平台字幕</option><option value="ocr">画面字幕 OCR</option><option value="speech">快速音频转写</option>
                    </select>
                  </label>
                </div>
                <div class="study-fields">
                  <label>学习段落长度
                    <select :value="learning.wordTarget ?? 110" @change="learning.wordTarget = Number(($event.target as HTMLSelectElement).value) as 60 | 110 | 150">
                      <option value="110">智能段落 · 约 110 词</option>
                      <option value="60">短段落 · 约 60 词</option>
                      <option value="150">长段落 · 约 150 词</option>
                    </select>
                  </label>
                </div>
                <div v-if="['auto','ocr','hybrid'].includes(learning.source)" class="study-fields">
                  <label>画面识别区域<select v-model="learning.region">
                    <option value="auto">自动 · 下半屏查找字幕</option><option value="bottom">底部 28%</option><option value="custom">自定义高度范围</option>
                  </select></label>
                  <template v-if="learning.region === 'custom'">
                    <label>距顶部起点 (%)<input v-model.number="learning.top" type="number" min="0" max="95"/></label>
                    <label>距顶部终点 (%)<input v-model.number="learning.bottom" type="number" min="5" max="100"/></label>
                  </template>
                </div>
                <small v-if="['auto','ocr','hybrid'].includes(learning.source)">本机读取视频画面识别字幕，文字会发送至已配置的翻译服务。画面时间为采样估计。</small>
                <label v-if="learning.source === 'hybrid'" class="generation-option"><input v-model="learning.allowSpeech" type="checkbox"/>允许将音频发送至语音服务（可能计费）。优先复用已有转写，画面识别限时辅助。</label>
                <label v-if="learning.source === 'auto'" class="generation-option"><input v-model="learning.allowSpeech" type="checkbox"/>允许无字幕时转写，并将 ≥30 秒的字幕空白段发送至语音服务补录</label>
                <small v-if="learning.source === 'speech'">转写会将音频发送至已配置的语音服务。</small>
                <label class="generation-option"><input v-model="learning.proofread" type="checkbox"/>校对英文标点、时间与对话断句</label>
                <label class="generation-option"><input v-model="learning.summary" type="checkbox"/>同时生成双语总结</label>
                <label class="generation-option"><input v-model="learning.map" type="checkbox"/>同时生成思维导图</label>
              </template>
              <button class="secondary-action full-width" :disabled="!canSummarize || (learning.enabled && learning.source === 'hybrid' && !learning.allowSpeech)" @click="startSummary()">
                {{ loadingSummary ? '启动生成中' : learning.enabled ? '生成双语学习文稿' : generateMindMap ? '生成总结与思维导图' : '生成 AI 总结' }}
              </button>
              <label v-if="!learning.enabled" class="generation-option"><input v-model="generateMindMap" type="checkbox" :disabled="!canSummarize" />同时生成思维导图</label>
              <div v-if="sourceHost === 'bilibili.com' || sourceHost.endsWith('.bilibili.com') || sourceHost === 'b23.tv'" class="bili-binding">
                <span>{{ bilibiliStatus.bound ? `B站已连接 · ${bilibiliStatus.nickname}` : 'B站未连接' }}</span>
                <button :disabled="loadingFormats || loadingParse" @click="refreshBilibiliFormats">{{ loadingFormats ? '刷新中…' : '刷新画质' }}</button>
                <button v-if="bilibiliStatus.bound" :disabled="bilibiliBusy" @click="disconnectBilibili">解除绑定</button>
                <button v-else :disabled="bilibiliBusy" @click="openBilibiliLogin">扫码登录</button>
                <small v-if="bilibiliError && !bilibiliDialog" role="alert">{{ bilibiliError }}</small>
                <small v-if="parseResult.bilibili_access?.mode === 'expired'" role="status">B站连接已失效，当前为游客画质，请重新扫码连接。</small>
                <small v-else-if="parseResult.bilibili_access?.mode === 'guest'">当前为游客画质，连接 B站账号可获取更多画质。</small>
                <small v-if="parseResult.bilibili_access?.restricted_qualities.length">未开放画质：{{ parseResult.bilibili_access.restricted_qualities.map(item => `${item.label}（${item.requirement === 'vip' ? '需要大会员' : item.requirement === 'login' ? '需要登录' : '平台暂未提供'}）`).join('、') }}</small>
              </div>
            </div>
          </div>

          <ExecutionTiming v-if="summaryTask" :summary="summaryTask" :map="mindMapTask" :render-ms="mapRenderMs" :fetch-ms="statusFetchMs" />
          <div v-if="summaryTask" class="summary-card" :class="`tone-${summaryTone}`">
            <div class="task-head">
              <span v-if="summaryTask.generation_mode === 'bilingual'">双语文稿 · {{ ({pending:'排队中',running:'生成中',failed:'失败',finished:'完成',cancelled:'已取消'})[summaryTask.status] }}</span>
              <span v-else>{{ summaryTask.status === 'finished' ? '总结完成' : summaryTask.status === 'failed' ? '总结失败' : '正在总结' }}</span>
              <strong>{{ Math.round(summaryTask.progress) }}%</strong>
            </div>
            <div class="progress-track">
              <span :style="{ width: `${Math.max(4, summaryTask.progress)}%` }"></span>
            </div>
            <button v-if="summaryTask.generation_mode === 'bilingual' && ['pending','running'].includes(summaryTask.status)" class="secondary-action compact" @click="cancelLearning">取消生成</button>
            <p class="summary-message">{{ summaryTask.error || summaryTask.message }}</p>
            <div v-if="summaryVersions.length > 1" class="video-version-controls"><label>总结版本<select :value="summaryTask.task_id" aria-label="总结版本" @change="selectSummary"><option v-for="item in summaryVersions" :key="item.task_id" :value="item.task_id">{{ new Date(item.created_at * 1000).toLocaleString() }} · {{ item.status === 'finished' ? '完成' : item.status === 'failed' ? '失败' : item.status === 'cancelled' ? '已取消' : '处理中' }}</option></select></label></div>

            <div v-if="summaryTask.result || mindMapTask" class="summary-result">
              <div v-if="summaryTask.result" class="summary-meta">
                <span>{{ summaryTask.result.source }}</span>
                <span>{{ summaryTask.result.language }}</span>
                <span>{{ manuscript?.paragraphs.length ?? summaryTask.result.transcript.length }} 段文本</span>
              </div>
              <div v-if="summaryTask.result" class="summary-actions">
                <a v-if="summaryTask.result.markdown_url" :href="summaryTask.result.markdown_url" download @click.prevent="saveRemoteFile(summaryTask.result.markdown_url!, manuscript ? summaryTask.result.title + '_双语文稿.md' : 'summary.md').catch(e => errorMessage = e.message)">下载 Markdown</a>
                <a v-if="summaryTask.result.json_url" :href="summaryTask.result.json_url" download @click.prevent="saveRemoteFile(summaryTask.result.json_url!, manuscript ? summaryTask.result.title + '_双语文稿.json' : 'summary.json').catch(e => errorMessage = e.message)">下载 JSON</a>
              </div>
              <p v-for="warning in manuscript?.warnings" :key="warning" role="status">{{ warning }}</p>
              <button v-if="manuscript && manuscript.extraction_complete !== false && canSummarize" class="secondary-action compact" @click="startSummary(summaryTask.task_id, true)">用原文重新校对及翻译</button>
              <button v-if="manuscript && manuscript.extraction_complete !== false && (manuscript.warnings.some(w => /重试|缺少译文/.test(w)) || ['failed','cancelled'].includes(summaryTask.status))" :disabled="!canSummarize" class="secondary-action compact" @click="startSummary(summaryTask.task_id)">重试未完成部分</button>
              <div class="summary-tabs" role="tablist" aria-label="总结视图">
                <button type="button" role="tab" :aria-selected="summaryTab === 'summary'" @click="summaryTab = 'summary'">{{ manuscript ? '双语总结' : '总结' }}</button>
                <button type="button" role="tab" :aria-selected="summaryTab === 'transcript'" @click="summaryTab = 'transcript'">{{ manuscript ? '双语文稿' : '字幕与转写' }}</button>
                <button type="button" role="tab" :aria-selected="summaryTab === 'mind-map'" @click="summaryTab = 'mind-map'">思维导图</button>
              </div>
              <section v-if="summaryTab === 'summary'" class="summary-text" aria-label="AI 总结">
                <BilingualSummary v-if="manuscript" :data="manuscript" />
                <pre v-else-if="summaryTask.result">{{ plainMarkdown(summaryTask.result.summary_markdown) }}</pre>
                <p v-else>{{ summaryTask.error || summaryTask.message }}</p>
              </section>
              <BilingualTranscript v-else-if="summaryTab === 'transcript' && manuscript && summaryTask.result" :key="summaryTask.task_id"
                :data="manuscript" :title="summaryTask.result.title" :video="previewVideoRef" :time="playbackTime" @seek="seekToTimestamp" />
              <section v-else-if="summaryTab === 'transcript'" class="transcript-list" aria-label="字幕文本">
                <div v-for="item in summaryTask.result?.transcript.slice(0, 80) || []" :key="`${item.timestamp}-${item.text}`">
                  <time>{{ item.timestamp }}</time>
                  <span>{{ item.text }}</span>
                </div>
              </section>
              <section v-else class="mind-map-panel" aria-label="思维导图">
                <div v-if="mindMapVersions.length" class="video-version-controls"><label>导图版本<select :value="mindMapTask?.task_id || renderedMindMap?.task_id" aria-label="导图版本" @change="selectMindMap"><option v-for="item in mindMapVersions" :key="item.task_id" :value="item.task_id">v{{ item.version }} · {{ item.status === 'finished' ? '完成' : item.status === 'failed' ? '失败' : item.status === 'cancelled' ? '已取消' : '生成中' }}</option></select></label><button class="video-icon" title="重新生成思维导图" aria-label="重新生成思维导图" :disabled="loadingMindMap || ['pending', 'running'].includes(mindMapTask?.status || '')" @click="startMindMap(true)"><RotateCcw :size="17" /></button></div>
                <div v-if="!mindMapTask" class="mind-map-empty">
                  <button type="button" class="secondary-action" :disabled="loadingMindMap" @click="startMindMap(false)">
                    {{ loadingMindMap ? '正在启动' : '生成思维导图' }}
                  </button>
                </div>
                <template v-else>
                  <div class="task-head mind-map-task-head">
                    <span>{{ mindMapTask.status === 'finished' ? '思维导图完成' : mindMapTask.status === 'failed' ? '生成失败' : '正在生成思维导图' }}</span>
                    <strong>{{ Math.round(mindMapTask.progress) }}%</strong>
                  </div>
                  <div class="progress-track" :class="`tone-${mindMapTone}`">
                    <span :style="{ width: `${Math.max(4, mindMapTask.progress)}%` }"></span>
                  </div>
                  <p v-if="mindMapTask.error || mindMapTask.status !== 'finished'" class="summary-message">
                    {{ mindMapTask.error || mindMapTask.message }}
                  </p>
                  <div v-if="mindMapTask.status === 'failed'" class="mind-map-retry">
                    <button type="button" class="secondary-action" :disabled="loadingMindMap" @click="startMindMap(true)">重新生成</button>
                  </div>
                  <div v-if="renderedMindMap?.result" class="mind-map-tree-wrap">
                    <MindMapCanvas
                      :key="renderedMindMap.task_id"
                      :result="renderedMindMap.result"
                      :saved-view="currentMapView"
                      :seek-enabled="Boolean(previewVideoRef || canPreview)"
                      @seek="seekToTimestamp"
                      @view-change="changeMapView"
                      @rendered="mapRenderMs = $event"
                    />
                  </div>
                </template>
              </section>
            </div>
          </div>

          <div v-if="task" class="task-card" :class="`tone-${taskTone}`">
            <ol v-if="showingDownloadProgress" class="download-stages" aria-label="下载阶段">
              <li :class="{ active: downloadProgress?.phase === 'preparing', done: downloadProgress?.phase !== 'preparing' }"><span>{{ downloadProgress?.phase === 'preparing' ? '1' : '✓' }}</span>准备下载</li>
              <li :class="{ active: downloadProgress?.phase !== 'preparing' }"><span>2</span>下载并保存</li>
            </ol>
            <div class="task-head">
              <span>{{ downloadTaskTitle }}</span>
              <strong v-if="!showingDownloadProgress || downloadProgress?.percent != null">{{ showingDownloadProgress ? '已下载 ' : '' }}{{ Math.round(showingDownloadProgress ? downloadProgress?.percent || 0 : task.progress) }}%</strong>
            </div>
            <progress v-if="showingDownloadProgress" class="download-progress" :value="downloadProgress?.percent ?? undefined" max="100" aria-label="视频下载进度" />
            <div v-else class="progress-track">
              <span :style="{ width: `${Math.max(4, task.progress)}%` }"></span>
            </div>
            <p aria-live="polite">{{ task.error || downloadTaskMessage }}</p>
            <div class="download-actions">
              <button v-if="task.download_url" class="download-link" :disabled="showingDownloadProgress || fileSaved" @click="saveFinishedFile()">
                {{ showingDownloadProgress ? '保存中' : fileSaved ? '已保存' : '另存为' }}
              </button>
              <button v-if="fileSaved && !savingFile" class="secondary-action compact" @click="saveFinishedFile()">再次另存为</button>
              <button v-if="canPauseDownload" class="secondary-action compact" :disabled="downloadControlBusy" @click="pauseDownload">暂停下载</button>
              <button v-if="canResumeDownload" class="secondary-action compact" :disabled="downloadControlBusy" @click="resumeDownload">继续下载</button>
              <button v-if="canRestartDownload" class="secondary-action compact" :disabled="downloadControlBusy" @click="restartDownload">重新下载</button>
              <button v-if="showingDownloadProgress" class="secondary-action compact" :disabled="downloadControlBusy" @click="cancelSave">取消下载</button>
              <a v-if="task.status === 'finished' && task.filename && task.destination !== 'device'" class="secondary-action compact watermark-entry" href="#watermark"><Eraser :size="16" aria-hidden="true" />去水印</a>
            </div>
          </div>
          </div>
          </div>
        </section>
      </section>

      <WatermarkEditor :preferred-filename="task?.status === 'finished' && task.destination !== 'device' ? task.filename : null" />

      <section id="platforms" class="platform-band">
        <div class="section-title">
          <span>通用支持</span>
          <h2>来源平台</h2>
        </div>
        <div class="tag-grid">
          <a v-for="item in supported" :key="item.href" :href="item.href" target="_blank" rel="noreferrer">
            {{ item.label }}
          </a>
        </div>
        <OverseasPlatforms />
      </section>

      <section id="notice" class="notice">
        <strong>授权提醒</strong>
        <span>请仅下载你拥有权利、获得授权或平台允许保存的内容。</span>
      </section>
    </main>
  </div>
  <BilibiliLoginDialog :open="bilibiliDialog" :for-summary="bilibiliForSummary" :speech-only="bilibiliSpeechOnly" :busy="bilibiliBusy" :error="bilibiliError" :qr="bilibiliQr" @close="closeBilibiliLogin()" @speech="closeBilibiliLogin('speech')" @refresh="refreshBilibiliQr" />
</template>

<style scoped>
.download-stages { display: flex; flex-wrap: wrap; gap: 12px 28px; list-style: none; padding: 0; margin: 0 0 18px; font-size: 13px; color: #64748b; }
.download-stages li { display: flex; align-items: center; gap: 8px; }
.download-stages li span { display: inline-grid; place-items: center; width: 24px; height: 24px; border: 1px solid #cbd5e1; border-radius: 50%; }
.download-stages li.active { color: #176bba; font-weight: 700; }
.download-stages li.active span { color: #fff; background: #176bba; border-color: #176bba; }
.download-stages li.done { color: #15803d; }
.download-progress { display: block; width: 100%; height: 8px; margin: 12px 0; accent-color: #176bba; }
.task-card .task-head { flex-wrap: wrap; gap: 6px 14px; }
.task-card .task-head > span { min-width: 0; overflow-wrap: anywhere; }
.task-card .task-head > strong { white-space: nowrap; }
.download-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.download-actions > * { margin: 0; }
.download-actions button:disabled { cursor: wait; opacity: .6; }
.bili-binding { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; margin-top: 8px; font-size: 12px; color: #64748b; }
.bili-binding button { border: 0; background: transparent; padding: 5px 0; font: inherit; color: #4268d9; cursor: pointer; }
.bili-binding small { width: 100%; overflow-wrap: anywhere; color: #64748b; }
.bili-binding small[role="alert"] { color: #bf3445; }
.quality-select { position: relative; margin-top: 16px; min-width: 0; }
.quality-caption { display: block; margin-bottom: 8px; color: #475569; font-size: 13px; font-weight: 700; }
.quality-trigger { display: flex; width: 100%; min-height: 44px; align-items: center; justify-content: space-between; gap: 12px; padding: 10px 12px; border: 1px solid #e2e8f0; border-radius: 10px; background: #f8fafc; color: #0f172a; font: inherit; text-align: left; cursor: pointer; }
.quality-trigger em, .quality-menu em { font-style: italic; font-weight: 800; white-space: nowrap; }
.quality-trigger svg { flex-shrink: 0; transition: transform .15s; }
.quality-trigger svg.rotated { transform: rotate(180deg); }
.quality-trigger:disabled { opacity: .6; cursor: wait; }
.quality-menu { position: absolute; top: calc(100% + 6px); right: 0; z-index: 30; width: min(100%, 320px); max-height: min(440px, 65dvh); overflow-y: auto; overscroll-behavior: contain; padding: 8px 0; border: 1px solid #ffffff12; border-radius: 10px; background: rgb(28 28 30 / 96%); box-shadow: 0 12px 32px #0f172a38; }
.quality-menu.opens-above { top: auto; bottom: calc(100% - 22px); }
.quality-menu button { display: flex; width: 100%; min-height: 48px; align-items: center; padding: 12px 20px; border: 0; background: transparent; color: #f8fafc; font: inherit; font-size: 16px; line-height: 1.4; text-align: left; cursor: pointer; }
.quality-menu button[aria-selected="true"] { color: #00b8ec; }
.quality-menu button:hover, .quality-menu button:focus-visible { background: #ffffff0f; outline: 2px solid #00b8ec; outline-offset: -2px; }
.quality-audio-hint { margin: 8px 0; color: #64748b; font-size: 12px; line-height: 1.6; }
@media (max-width: 480px) { .quality-menu button { padding: 12px 16px; } }
.generation-option{display:flex;align-items:center;gap:8px;font-size:13px;color:#52647c;padding-top:10px}.generation-option input{width:16px;height:16px}
</style>
