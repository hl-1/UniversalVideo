<script setup lang="ts">
import { saveRemoteFile } from '../../shared/downloads'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Heart, ThumbsDown, AlignLeft, Download, ChevronDown, ChevronLeft, ChevronRight, CircleStop, History, LoaderCircle, Play, RefreshCw, Save, Settings2, Sparkles, Trash2, X } from 'lucide-vue-next'
import TrackCover from './components/TrackCover.vue'
import MusicListControls from './components/MusicListControls.vue'
import { useMusicList } from './useMusicList'
import { duration, playlists, providers, refreshLibrary, isLiked, toggleFavorite, libraryError, type MusicTrack } from './musicLibrary'
import { api, jsonRequest } from '../../shared/api/client'
import { playTrack, currentTrack, elapsed, seek } from './player/musicPlayer'
import LyricsView from './components/LyricsView.vue'
import { isMusicDownloaded, refreshMusicDownloadStatus } from './musicDownloads'
import { libraryRevision } from './musicLibrary'
import { createMusicBatch } from './musicBatch'
import { dislikedTracks, setMusicFeedback, sceneContext } from './musicFeedback'
import { selectListeningContext } from './discoveryEvents'
import { sceneCounts, sceneStatus, sceneLimitCompletion, sceneAdditionalMessage, type SceneDiagnostic } from './sceneDiagnostics'

type FeatureEvidence = { source?: string; confidence?: number; coverage?: string }
type RecommendedTrack = MusicTrack & { key: string; reason: string; source: { label: string }; unknown_features: string[];
  match?: { score: number | null; scoring_version?: string; breakdown?: Record<string, number>; base_score?: number | null; base_weight?: number; matched_artists?: string[]; preference_weight?: number; preference_score?: number | null; profile_revision?: number; agent_revision?: number; control_revision?: number };
  validation: { checked_at: number; reason: string; full: boolean; duration?: number }; analysis: { features: Record<string, unknown>;
    evidence: { fields?: Record<string, FeatureEvidence>; lyrics?: FeatureEvidence; audio?: FeatureEvidence } } }
type Run = { run_id: string; status: string; request: { need: string; preferences: Record<string, unknown>; parsed?: Record<string, any> };
  result_version: number; saved_playlist_id: string | null; saved_at: number | null; created_at: number;
  progress: { message: string; waiting_reason?: string; budget: Record<string, number>; current_song?: string;
    diagnostics?: SceneDiagnostic[]; error?: { code: string; message: string }; analysis_failures?: number;
    completion?: { kind: string; resource?: string; message: string };
    usage_pending?: { task_id?: string; call_id?: string; reserved_tokens: number; message: string; cause?: { code: string; message: string } };
    sources?: Array<{ provider: string; label: string; attempts: number; message: string }>;
    counts?: { candidates: number; analyzed: number; evaluated: number; qualified: number };
    usage?: { actual: number; reserved: number; unconfirmed: number; legacy?: boolean };
    limits?: { tokens: number; model_calls: number; seconds: number };
    preview?: Array<{ key: string; title: string; artist: string }> };
  steps: Array<{ tool: string; count: number; at: number; error?: { message: string } }>;
  result: { title?: string; tracks?: RecommendedTrack[]; duration_seconds?: number; gap?: { primary: string; count: number; seconds: number };
    coverage?: { artists?: Array<{ artist: string; evaluated_count: number; candidate_count: number; qualified_count: number; status: string; reasons?: string[] }>; personal_total?: number; personal_checked_until?: number; online_playlists?: Record<string, { name: string; checked_until: number; playlist_total?: number; returned_by_provider?: number; truncated_by_provider?: boolean }> };
    rejected?: Array<{ key: string; title: string; artist: string; reasons: string[] }>; notice?: string } }
const props = defineProps<{ active: boolean; downloadActive?: boolean }>()
const emit = defineEmits<{ openPlaylist: [id: string]; batchCreated: [id: string] }>()
const need = ref('')
const preferencesOpen = ref(false)
const defaultPreferences = { scene: '', vocals: 'allowed', language: '', exclusions: '', target_count: 20, target_duration_minutes: 60,
  source_mode: 'personal_first', network_allowed: true, goal: 'count', full_playback_required: true }
const values = ref({ ...defaultPreferences })
const effectiveNeed = computed(() => need.value.trim() || values.value.scene)
const changed = ref(new Set<string>())
const run = ref<Run | null>(null)
const history = ref<Run[]>([])
const historyOpen = ref(false)
const page = ref(1)
const total = ref(0)
const busy = ref(false)
const error = ref('')
const feedbackNotice = ref('')
const feedbackBusy = ref(new Set<string>())
const disliked = ref(new Set<string>())
const feedbackReady = ref(false)
let feedbackRequest = 0
async function loadFeedback() {
  const request = ++feedbackRequest
  feedbackReady.value = false
  try {
    const states = await dislikedTracks(tracks.value.map(t => t.key))
    if (!disposed && request === feedbackRequest) { disliked.value = states; feedbackReady.value = true }
  } catch (failure) { if (request === feedbackRequest) fail(failure) }
}
async function favorite(track: RecommendedTrack) {
  if (feedbackBusy.value.has(track.key)) return
  feedbackBusy.value.add(track.key); error.value = ''; feedbackNotice.value = ''; libraryError.value = ''
  try {
    await toggleFavorite(track, sceneContext(run.value?.request.parsed?.scene))
    if (libraryError.value) throw new Error(libraryError.value)
    feedbackNotice.value = isLiked(track) ? '已喜欢，后续推荐会参考这次偏好。' : '已取消喜欢，收藏依据已撤销。'
  } catch (failure) { fail(failure) }
  finally { feedbackBusy.value.delete(track.key) }
}
async function dislike(track: RecommendedTrack) {
  if (!feedbackReady.value || feedbackBusy.value.has(track.key)) return
  const revoke = disliked.value.has(track.key)
  feedbackBusy.value.add(track.key); error.value = ''; feedbackNotice.value = ''
  try {
    await setMusicFeedback(track, 'dislike', 'recording', revoke, sceneContext(run.value?.request.parsed?.scene))
    if (revoke) disliked.value.delete(track.key)
    else disliked.value.add(track.key)
    feedbackNotice.value = revoke ? '已撤销不喜欢，后续推荐可重新考虑此录音。' : '已记录不喜欢，后续推荐将排除此录音，直到你撤销。'
  } catch (failure) { fail(failure) }
  finally { feedbackBusy.value.delete(track.key) }
}

const capability = ref<{ enabled: boolean; network_enabled: boolean; scenes: string[] } | null>(null)
const saveDialog = ref<{ version: number; id: string; name: string } | null>(null)
const detail = ref<RecommendedTrack | null>(null)
const historyLoading = ref(false)
let timer: number | undefined
let disposed = false
let polling = false
let selection = 0
let submission: { signature: string; key: string } | null = null
const active = computed(() => !!run.value && ['pending', 'running'].includes(run.value.status))
const resumable = computed(() => !!run.value && ['waiting_input', 'waiting_auth', 'interrupted'].includes(run.value.status))
const tracks = computed(() => run.value?.result.tracks || [])
const counts = computed(() => sceneCounts(run.value?.progress.counts))
const completion = computed(() => sceneLimitCompletion(run.value?.progress))
const limited = computed(() => !!completion.value)
const progressMessage = computed(() => run.value?.progress.completion || !limited.value ? run.value?.progress.message : completion.value?.message)
const additionalError = computed(() => sceneAdditionalMessage(run.value?.progress.error?.message, [progressMessage.value, run.value?.result.notice]))
const additionalNotice = computed(() => sceneAdditionalMessage(run.value?.result.notice, [progressMessage.value, additionalError.value], run.value?.progress.error?.message))
const { filters: listFilters, artists: listArtists, filtered: visibleTracks, hasTime: listHasTime } = useMusicList(() => tracks.value, () => `scene:${run.value?.run_id || 'draft'}`)
const statuses: Record<string, string> = { pending: '等待执行', running: '生成中', waiting_input: '待补充', waiting_auth: '待认证',
  interrupted: '已中断', usage_pending: '待核对用量', finished: '已完成', partial: '部分完成', failed: '失败', cancelled: '已取消' }
const tools: Record<string, string> = { search_my_music: '检索个人音乐库', list_music_categories: '查询分类', search_online_playlists: '检索平台歌单',
  get_playlist_tracks: '获取歌单歌曲', search_online_tracks: '搜索歌曲', get_track_features: '分析歌曲特征', validate_tracks: '校验播放' }
const fields: Record<string, string> = { vocal_role: '演唱类型（歌词判断）', vocals: '人声', language: '语言', themes: '主题', moods: '情绪', scene_scores: '场景匹配', tempo: '节拍', energy: '能量', variation: '变化', rhythm_stability: '节奏稳定性' }
const coverageLabels: Record<string, string> = { full: '整曲', partial: '部分内容', full_document: '完整歌词文档',
  lyric_document: '歌词文档', partial_lyrics: '部分歌词', provider_track_declaration: '平台歌曲声明', none: '无证据' }
function featureValue(value: unknown): string {
  if (value === null || value === undefined) return '未知'
  if (typeof value === 'string' && value in vocalLabels) return vocalLabels[value]!
  if (typeof value === 'boolean') return value ? '有人声' : '无人声'
  if (Array.isArray(value)) return value.join('、') || '无'
  if (typeof value === 'object') return Object.entries(value).map(([key, score]) => `${key} ${Math.round(Number(score) * 100)}%`).join('、') || '未知'
  return String(value)
}
const vocalLabels: Record<string, string> = { lead: '明确演唱', background: '器乐为主、少量背景人声', instrumental: '纯音乐', unknown: '未知' }
const scoreLabels: Record<string, string> = { scene: '场景适配', vocals: '明确演唱', language: '游戏语言偏好', personal: '个人库', artist: '歌手偏好', requirements: '需求条件', request: '本次需求与场景', preference: '用户偏好' }
const artistStatuses: Record<string, string> = { qualified: '已有合格候选', no_qualified: '已评估候选均不合格', no_candidates: '本轮检索未找到匹配候选', incomplete: '尚未完成评估（受预算、来源或检索范围限制）' }
const checked = ref(new Set<string>())
const downloadBusy = ref(false)
const downloadSelection = ref<RecommendedTrack[] | null>(null)
const downloadTarget = ref('')
const downloadName = ref('')
function openDownload(all = false) {
  downloadSelection.value = downloadable.value.filter(t => all || checked.value.has(t.key))
  downloadTarget.value = ''; downloadName.value = ''
  void refreshLibrary()
}
const audioFormat = ref<'mp3' | 'm4a'>('mp3')
const lyricTrack = ref<RecommendedTrack | null>(null)
const lyricRun = ref<{ id: string; version: number } | null>(null)
const downloadable = computed(() => tracks.value.filter(t => !isMusicDownloaded(t) && t.provider !== 'local'))
const visibleDownloadable = computed(() => visibleTracks.value.filter(t => !isMusicDownloaded(t) && t.provider !== 'local'))
const allVisibleChecked = computed(() => visibleDownloadable.value.length > 0 && visibleDownloadable.value.every(t => checked.value.has(t.key)))
const lyricTime = computed(() => lyricTrack.value?.webpage_url === currentTrack.value?.webpage_url ? elapsed.value : 0)
function showLyrics(track: RecommendedTrack) {
  if (!run.value) return
  lyricRun.value = { id: run.value.run_id, version: run.value.result_version }
  lyricTrack.value = track
}
function toggleAll() {
  const next = new Set(checked.value)
  for (const track of visibleDownloadable.value) {
    if (allVisibleChecked.value) next.delete(track.key)
    else next.add(track.key)
  }
  checked.value = next
}
async function download() {
  if (downloadBusy.value || props.downloadActive) return
  const selected = downloadSelection.value || []
  if (!selected.length) return
  downloadBusy.value = true; error.value = ''
  try {
    const result = await createMusicBatch(selected, audioFormat.value, undefined, { ...(downloadTarget.value === 'new' ? { playlist_name: downloadName.value.trim() } : downloadTarget.value ? { playlist_id: downloadTarget.value } : {}) })
    downloadSelection.value = null
    void refreshLibrary()
    emit('batchCreated', result.batch_id)
    checked.value.clear()
  } catch (failure) { fail(failure) }
  finally { downloadBusy.value = false }
}
function seekLyric(seconds: number) {
  if (lyricTrack.value?.webpage_url === currentTrack.value?.webpage_url) seek(seconds)
}
watch([() => run.value?.result_version, libraryRevision], async () => { const candidates = tracks.value; try { const statuses = await refreshMusicDownloadStatus(candidates); for (const track of candidates) Object.assign(track, statuses.get(`${track.provider || 'video'}:${track.identifier || track.webpage_url}`)) } catch { /* Keep existing source states. */ } })
watch(() => run.value?.run_id, () => { checked.value.clear(); lyricTrack.value = null; downloadSelection.value = null })

function preferencePayload() {
  const result: Record<string, unknown> = {}
  for (const key of changed.value) {
    if (key === 'scene') result.scene = values.value.scene || null
    else if (key === 'language') result.languages = values.value.language ? [values.value.language] : []
    else if (key === 'exclusions') result.exclusions = values.value.exclusions.split(/[,，;；\n]/).map(s => s.trim()).filter(Boolean)
    else result[key] = values.value[key as keyof typeof values.value]
  }
  return result
}
function reflectParsedPreferences(parsed: Record<string, any>) {
  for (const key of Object.keys(values.value)) {
    if (key === 'scene') continue
    if (changed.value.has(key)) continue
    if (key === 'language') values.value.language = parsed.languages?.[0] || ''
    else if (key === 'exclusions') values.value.exclusions = (parsed.exclusions || []).join('，')
    else if (key in parsed) (values.value as Record<string, unknown>)[key] = parsed[key]
  }
}
function fail(failure: unknown) { error.value = failure instanceof Error ? failure.message : '操作失败，请重试。' }
async function loadHistory() {
  historyLoading.value = true
  try { const result = await api<{ items: Run[]; total: number }>(`/api/music/recommendations?page=${page.value}`); if (!disposed) { history.value = result.items; total.value = result.total } }
  catch (failure) { fail(failure) }
  finally { historyLoading.value = false }
}
async function selectRun(item: Run) {
  selection++
  run.value = item
  need.value = item.request.need
  values.value = { ...defaultPreferences }
  changed.value.clear()
  const saved = item.request.preferences
  for (const key of Object.keys(saved)) {
    if (key === 'scene') { values.value.scene = String(saved.scene || ''); changed.value.add('scene') }
    else if (key === 'languages') { values.value.language = (saved.languages as string[])[0] || ''; changed.value.add('language') }
    else if (key === 'exclusions') { values.value.exclusions = (saved.exclusions as string[]).join('，'); changed.value.add('exclusions') }
    else if (key in values.value) { (values.value as Record<string, unknown>)[key] = saved[key]; changed.value.add(key) }
  }
  historyOpen.value = false
  try { const revision = selection; const latest = await api<Run>(`/api/music/recommendations/${item.run_id}`); if (revision === selection && !disposed) run.value = latest }
  catch (failure) { fail(failure) }
}
async function create(retry = false) {
  if (busy.value || active.value || !effectiveNeed.value) return
  busy.value = true; error.value = ''
  const payload = { need: effectiveNeed.value, preferences: preferencePayload() }
  const signature = JSON.stringify({ payload, parent: retry ? run.value?.run_id : null })
  if (!submission || submission.signature !== signature) submission = { signature, key: crypto.randomUUID() }
  try {
    const url = retry && run.value ? `/api/music/recommendations/${run.value.run_id}/retry` : '/api/music/recommendations'
    const options = jsonRequest('POST', payload)
    options.headers = { ...options.headers as Record<string, string>, 'Idempotency-Key': submission.key }
    selection++; run.value = await api<Run>(url, options); submission = null
    await loadHistory()
  } catch (failure) { fail(failure) }
  finally { busy.value = false }
}
async function fillMissing() {
  if (!run.value || busy.value) return
  if (limited.value && run.value.status === 'failed') return create(true)
  busy.value = true; error.value = ''
  const signature = `fill:${run.value.run_id}:${run.value.result_version}`
  if (!submission || submission.signature !== signature) submission = { signature, key: crypto.randomUUID() }
  try {
    const options = jsonRequest('POST', { result_version: run.value.result_version })
    options.headers = { ...options.headers as Record<string, string>, 'Idempotency-Key': submission.key }
    selection++; run.value = await api<Run>(`/api/music/recommendations/${run.value.run_id}/fill`, options)
    submission = null; await loadHistory()
  } catch (failure) { fail(failure) }
  finally { busy.value = false }
}
async function action(command: 'cancel' | 'continue') {
  if (!run.value || busy.value) return
  busy.value = true; error.value = ''
  try {
    const payload = command === 'continue' && run.value.status === 'waiting_input' ? { need: need.value, preferences: preferencePayload() } : {}
    run.value = await api<Run>(`/api/music/recommendations/${run.value.run_id}/${command}`, jsonRequest('POST', payload))
    await loadHistory()
  } catch (failure) { fail(failure) }
  finally { busy.value = false }
}
async function remove(item: Run) {
  if (!confirm(`删除任务“${item.request.need}”？`)) return
  try { await api(`/api/music/recommendations/${item.run_id}`, { method: 'DELETE' }); if (run.value?.run_id === item.run_id) { selection++; run.value = null }; await loadHistory() }
  catch (failure) { fail(failure) }
}
async function save() {
  if (!saveDialog.value || busy.value) return
  const confirmation = { ...saveDialog.value }
  busy.value = true; error.value = ''
  try {
    const result = await api<{ playlist_id: string }>(`/api/music/recommendations/${confirmation.id}/save`, jsonRequest('POST', { result_version: confirmation.version, name: confirmation.name.trim() }))
    saveDialog.value = null; await refreshLibrary(); await loadHistory()
    if (run.value) run.value = await api<Run>(`/api/music/recommendations/${run.value.run_id}`)
    emit('openPlaylist', result.playlist_id)
  } catch (failure) { fail(failure) }
  finally { busy.value = false }
}
async function play(track: RecommendedTrack) {
  selectListeningContext(sceneContext(run.value?.request.parsed?.scene))
  try { await playTrack(track, visibleTracks.value) } catch (failure) { fail(failure) }
}
async function poll() {
  if (disposed || polling || !props.active || (!active.value && !run.value?.progress.usage?.reserved) || !run.value) return
  polling = true
  const id = run.value.run_id, revision = selection
  try { const latest = await api<Run>(`/api/music/recommendations/${id}`); if (!disposed && revision === selection) { run.value = latest; if (!['pending', 'running'].includes(latest.status)) await loadHistory() } }
  catch (failure) { fail(failure) }
  finally { polling = false }
}
async function initialize() {
  try { capability.value = await api('/api/music/recommendations/capabilities'); await loadHistory(); if (!run.value && history.value[0]) await selectRun(history.value[0]) }
  catch (failure) { fail(failure) }
}
watch(() => `${run.value?.run_id || ''}:${tracks.value.map(t => t.key).join(',')}`, () => { feedbackNotice.value = ''; void loadFeedback() })
watch(() => props.active, value => { if (value) { void initialize(); void poll(); void loadFeedback() } })
watch(() => run.value?.request.parsed, parsed => { if (parsed) reflectParsedPreferences(parsed) })
onMounted(() => { if (props.active) void initialize(); timer = window.setInterval(() => { void poll() }, 1000) })
onBeforeUnmount(() => { disposed = true; selection++; clearInterval(timer) })
</script>

<template>
  <section class="scene-playlist">
    <div class="scene-toolbar"><span v-if="capability && !capability.enabled" class="scene-state">场景歌单已关闭</span><button class="mc-command" @click="historyOpen = !historyOpen; loadHistory()"><History :size="17" />历史记录</button></div>
    <p v-if="error" class="mc-error" role="alert">{{ error }}</p>
    <p v-if="feedbackNotice" class="scene-feedback-notice" role="status">{{ feedbackNotice }}</p>
    <form class="scene-form" @submit.prevent="create(!!run)">
      <label class="scene-need">听歌需求<textarea v-model="need" :required="!values.scene" maxlength="1000" rows="2" placeholder="例如：谈恋爱时听，想要甜蜜的，不要失恋主题" :disabled="active" /></label>
      <label class="scene-select">场景<select v-model="values.scene" :disabled="active" @change="changed.add('scene')"><option value="">根据描述识别</option><option v-for="scene in capability?.scenes" :key="scene" :value="scene">{{ scene }}</option></select></label>
      <div class="scene-form-actions"><button class="mc-command" type="button" :aria-expanded="preferencesOpen" @click="preferencesOpen = !preferencesOpen"><Settings2 :size="17" />偏好设置<ChevronDown :size="15" /></button><button class="mc-command primary" :disabled="busy || active || !effectiveNeed || !capability?.enabled"><LoaderCircle v-if="busy || active" class="spin" :size="17" /><Sparkles v-else :size="17" />{{ run ? '重新生成' : '生成歌单' }}</button></div>
      <div v-if="preferencesOpen" class="scene-preferences">
        <label>人声<select v-model="values.vocals" :disabled="active" @change="changed.add('vocals')"><option value="allowed">允许人声</option><option value="instrumental">纯音乐</option></select></label>
        <label>语言<select v-model="values.language" :disabled="active" @change="changed.add('language')"><option>中文</option><option>英文</option><option>日文</option><option>韩文</option><option value="">不限</option></select></label>
        <label>歌曲数量<input v-model.number="values.target_count" type="number" min="1" max="50" :disabled="active" @input="changed.add('target_count')" /></label>
        <label>目标时长（分钟）<input v-model.number="values.target_duration_minutes" type="number" min="1" max="300" :disabled="active" @input="changed.add('target_duration_minutes')" /></label>
        <label>主要目标<select v-model="values.goal" :disabled="active" @change="changed.add('goal')"><option value="count">歌曲数量</option><option value="duration">目标时长</option></select></label>
        <label>检索范围<select v-model="values.source_mode" :disabled="active" @change="changed.add('source_mode')"><option value="personal_first">个人库优先</option><option value="personal_only">仅个人库</option><option value="discover">探索新歌</option></select></label>
        <label class="scene-exclusions">排除歌曲、歌手或主题<input v-model="values.exclusions" maxlength="1000" :disabled="active" @input="changed.add('exclusions')" /></label>
        <label class="scene-checkbox"><input v-model="values.network_allowed" type="checkbox" :disabled="active || !capability?.network_enabled" @change="changed.add('network_allowed')" />允许新增网络请求</label>
        <label class="scene-checkbox"><input v-model="values.full_playback_required" type="checkbox" :disabled="active" @change="changed.add('full_playback_required')" />要求完整播放</label>
      </div>
    </form>
    <section v-if="run" class="scene-run">
      <header class="scene-run-header"><div><span class="scene-state" :data-status="limited ? 'partial' : run.status">{{ limited ? '已结束（达到上限）' : statuses[run.status] }}</span><span class="scene-date">{{ new Date(run.created_at * 1000).toLocaleString() }}</span></div><div class="scene-actions"><button v-if="active" class="mc-command" :disabled="busy" @click="action('cancel')"><CircleStop :size="17" />取消</button><button v-if="resumable" class="mc-command" :disabled="busy || !capability?.enabled" @click="action('continue')"><RefreshCw :size="17" />继续任务</button><button class="mc-icon" title="删除任务" aria-label="删除任务" :disabled="busy" @click="remove(run)"><Trash2 :size="17" /></button></div></header>
      <p class="scene-message" role="status"><LoaderCircle v-if="active" class="spin" :size="16" />{{ progressMessage }}</p>
      <div class="scene-progress" aria-live="polite">
        <p v-if="run.progress.current_song && active">当前歌曲：{{ run.progress.current_song }}</p>
        <p>候选 {{ counts.candidates }} 首 · 已分析 {{ counts.analyzed }} 首 · 已评估 {{ counts.evaluated }} 首 · 合格 {{ counts.qualified }} 首</p>
        <p v-if="run.progress.usage" class="scene-budget">已确认 {{ run.progress.usage.actual.toLocaleString() }} / {{ (run.progress.limits?.tokens || 150000).toLocaleString() }} tokens · 执行中预留 {{ run.progress.usage.reserved.toLocaleString() }} · 待确认占用 {{ run.progress.usage.unconfirmed.toLocaleString() }}<span v-if="run.progress.usage.legacy"> · 旧版任务记录</span></p>
        <p v-if="run.progress.budget" class="scene-budget">{{ run.progress.budget.model_calls || 0 }} / {{ run.progress.limits?.model_calls || 40 }} 次模型请求 · {{ run.progress.budget.network_requests || 0 }} 次网络请求 · 已用 {{ duration(run.progress.budget.seconds) }}</p>
        <div v-if="active && run.progress.preview?.length" class="scene-preview"><strong>已找到合格歌曲，正在补足歌单</strong><p v-for="track in run.progress.preview" :key="track.key">{{ track.title }} · {{ track.artist }}</p></div>
      </div>
      <div v-if="run.request.parsed" class="scene-parsed"><span>{{ run.request.parsed.scene || '通用需求（未指定场景）' }}</span><span v-if="run.request.parsed.preferred_artists?.length">优先歌手：{{ run.request.parsed.preferred_artists.join('、') }}</span><span>{{ run.request.parsed.vocals === 'instrumental' ? '纯音乐' : '允许人声' }}</span><span>{{ run.request.parsed.languages.join('、') || '语言不限' }}</span><span v-if="run.request.parsed.genres?.length">曲风偏好：{{ run.request.parsed.genres.join('、') }}</span><span v-if="run.request.parsed.popularity && run.request.parsed.popularity !== 'any'">{{ run.request.parsed.popularity === 'popular' ? '热门' : '小众' }}关键词召回</span><span>{{ run.request.parsed.target_count }} 首 / {{ run.request.parsed.target_duration_minutes }} 分钟</span><span>{{ ({ personal_first: '个人库优先', personal_only: '仅个人库', discover: '探索新歌' } as Record<string, string>)[run.request.parsed.source_mode] }}</span><span v-if="!run.request.parsed.network_allowed">禁止新增网络请求</span><span v-if="run.request.parsed.exclusions.length">排除：{{ run.request.parsed.exclusions.join('、') }}</span><span v-if="run.request.parsed.excluded_themes?.length">排除主题：{{ run.request.parsed.excluded_themes.join('、') }}</span></div>
      <p v-if="limited" class="scene-limit" role="status">已达到本次处理上限，返回当前结果。<template v-if="tracks.length">已保留 {{ tracks.length }} 首合格歌曲，可播放或保存。</template><template v-else>本次暂无合格歌曲；已保留 {{ counts.analyzed }} 首分析、{{ counts.evaluated }} 首评估记录。</template></p>
      <p v-else-if="run.status === 'usage_pending'" class="scene-limit" role="status">{{ run.progress.usage_pending?.message || '本任务的模型用量待核对，已保留完成的结果。' }} 待核对预留为 {{ run.progress.usage?.unconfirmed.toLocaleString() || '0' }} tokens，不代表实际消耗。可在剩余额度内新建独立任务；本任务须核对后继续。<span v-if="run.progress.usage_pending?.call_id">请求编号：{{ run.progress.usage_pending.call_id }}<template v-if="run.progress.usage_pending.cause"> · {{ run.progress.usage_pending.cause.code }}</template></span></p>
      <p v-else-if="additionalError" class="scene-message mc-error" role="alert">{{ additionalError }}</p>
      <p v-if="run.progress.analysis_failures" class="scene-gap" role="status">已跳过 {{ run.progress.analysis_failures }} 首分析格式未通过的歌曲{{ active ? '，正在继续处理其他候选。' : '；具体原因见未通过曲目和执行记录。' }}</p>
      <details v-if="run.progress.sources?.length" class="scene-steps"><summary>音乐来源</summary><ul><li v-for="source in run.progress.sources" :key="source.provider"><strong>{{ source.label }}</strong><span>{{ source.message }}<template v-if="source.attempts"> · {{ source.attempts }} 次</template></span></li></ul></details>
      <details v-if="run.progress.diagnostics?.length" class="scene-steps scene-diagnostics"><summary>执行记录 · 最近 {{ run.progress.diagnostics.length }} 条</summary><ol><li v-for="event in run.progress.diagnostics" :key="event.id" :data-status="event.status"><time>{{ new Date(event.at * 1000).toLocaleTimeString() }}</time><span class="scene-event-state">{{ sceneStatus(event.status) }}</span><span class="scene-event-message">{{ event.message }}</span><small v-if="event.query || event.song">{{ event.query ? `查询：${event.query}` : event.song }}</small><small v-if="event.count !== undefined || event.elapsed_ms !== undefined"><span v-if="event.count !== undefined">{{ event.count }} 项</span><span v-if="event.elapsed_ms !== undefined"> · {{ (event.elapsed_ms / 1000).toFixed(2) }} 秒</span></small></li></ol></details>
      <details v-else-if="run.steps.length" class="scene-steps"><summary>执行记录 · {{ run.steps.length }}</summary><ol><li v-for="(step, index) in run.steps" :key="index"><time>{{ new Date(step.at * 1000).toLocaleTimeString() }}</time><span>{{ tools[step.tool] || step.tool }} · {{ step.count }} 项</span><small v-if="step.error">{{ step.error.message }}</small></li></ol></details>
      <template v-if="run.result.title">
        <div class="scene-result-heading"><div><h2>{{ run.result.title }}</h2><span>{{ tracks.length }} 首 · {{ duration(run.result.duration_seconds) }}</span></div><div class="scene-actions"><button class="mc-command" :disabled="!visibleTracks.length" @click="play(visibleTracks[0]!)"><Play :size="17" />播放全部</button><button v-if="run.saved_playlist_id" class="mc-command" @click="emit('openPlaylist', run.saved_playlist_id)">查看已保存歌单</button><button v-else class="mc-command primary" :disabled="!tracks.length || !!run.saved_at || busy" @click="saveDialog = { id: run.run_id, version: run.result_version, name: run.result.title || '' }"><Save :size="17" />确认保存</button></div></div>
        <p v-if="(run.status === 'partial' || limited) && run.result.gap && (run.result.gap.primary === 'duration' ? run.result.gap.seconds > 0 : run.result.gap.count > 0)" class="scene-gap">{{ run.result.gap.primary === 'duration' ? `距离目标时长还差 ${duration(run.result.gap.seconds)}` : `距离目标还差 ${run.result.gap.count} 首` }}</p>
        <p v-if="run.saved_at && !run.saved_playlist_id" class="scene-gap">已保存的歌单已删除</p>
        <p v-if="run.status === 'partial' || limited" class="scene-gap">{{ limited ? completion?.message : additionalNotice }} <button class="mc-command" :disabled="busy" @click="fillMissing">新建任务补齐</button></p>
        <div class="scene-actions scene-downloads">
          <button class="mc-command" :disabled="!visibleDownloadable.length" @click="toggleAll">{{ allVisibleChecked ? '取消选择' : '全选筛选结果' }}</button>
          <select v-model="audioFormat" aria-label="下载格式" :disabled="downloadBusy"><option value="mp3">MP3</option><option value="m4a">M4A</option></select>
          <button class="mc-command" :disabled="!checked.size || downloadBusy || downloadActive" @click="openDownload()"><Download :size="16" />下载选中（{{ checked.size }}）</button>
          <button class="mc-command" :disabled="!downloadable.length || downloadBusy || downloadActive" @click="openDownload(true)"><LoaderCircle v-if="downloadBusy" class="spin" :size="16" />下载全部在线歌曲</button>
          <small v-if="downloadActive">下载任务进行中，进度显示在歌单下方</small>
        </div>
        <form v-if="downloadSelection" class="scene-download-panel" @submit.prevent="download" @keydown.esc="!downloadBusy && (downloadSelection = null)">
          <strong>下载 {{ downloadSelection.length }} 首歌曲</strong>
          <label>保存位置<select v-model="downloadTarget" :disabled="downloadBusy" aria-label="保存位置"><option value="">不加入歌单</option><option v-for="playlist in playlists" :key="playlist.id" :value="playlist.id">{{ playlist.name }}</option><option value="new">＋新建歌单</option></select></label>
          <label v-if="downloadTarget === 'new'">歌单名称<input v-model="downloadName" required maxlength="80" :disabled="downloadBusy" placeholder="输入自定义歌单名称" /></label>
          <small>保存到当前设备；选择歌单只添加歌曲引用。</small>
          <div class="scene-actions"><button type="button" class="mc-command" :disabled="downloadBusy" @click="downloadSelection = null">取消</button><button type="submit" class="mc-command primary" :disabled="downloadBusy || downloadActive || !downloadSelection.length || (downloadTarget === 'new' && !downloadName.trim())">{{ downloadBusy ? '正在创建任务…' : '开始下载' }}</button></div>
        </form>
        <MusicListControls v-model="listFilters" :artists="listArtists" :total="tracks.length" :count="visibleTracks.length" :has-time="listHasTime" /><div class="scene-tracks"><div v-for="(track, index) in visibleTracks" :key="track.key" class="scene-track"><input :disabled="isMusicDownloaded(track) || track.provider === 'local'" type="checkbox" :aria-label="`选择 ${track.title}`" :checked="checked.has(track.key)" @change="checked.has(track.key) ? checked.delete(track.key) : checked.add(track.key)" /><span class="scene-order">{{ index + 1 }}</span><button class="scene-track-play" :title="`播放 ${track.title}`" :aria-label="`播放 ${track.title}`" @click="play(track)"><TrackCover :src="track.thumbnail" :title="track.title" /><Play :size="16" /></button><div class="scene-track-name"><strong>{{ track.title }}</strong><span>{{ track.artist || '未知歌手' }}</span><small>{{ track.reason }}<span v-if="!track.match?.scoring_version || track.match.scoring_version === 'legacy'"> · 旧版评分，重新生成可应用新规则</span></small></div><span class="scene-provider">{{ providers[track.provider || ''] || track.source.label }}</span><span class="scene-duration">{{ duration(track.validation.duration ?? track.duration) }}</span><span v-if="!track.local_url && !track.filename"></span><a v-if="track.local_url || track.filename" :href="track.local_url || `/api/files/${encodeURIComponent(track.filename!)}`" download @click.prevent="saveRemoteFile(track.local_url || `/api/files/${encodeURIComponent(track.filename!)}`, track.filename || track.title).catch(failure => error = failure.message)" class="mc-command">已有文件</a><div class="scene-track-actions"><button class="mc-icon scene-feedback" :class="{ selected: isLiked(track) }" :title="isLiked(track) ? '取消喜欢' : '喜欢'" :aria-label="`${isLiked(track) ? '取消喜欢' : '喜欢'} ${track.title}`" :aria-pressed="isLiked(track)" :disabled="feedbackBusy.has(track.key)" @click="favorite(track)"><Heart :size="18" :fill="isLiked(track) ? 'currentColor' : 'none'" /></button><button class="mc-icon scene-feedback" :class="{ selected: disliked.has(track.key) }" :title="disliked.has(track.key) ? '撤销不喜欢' : '不喜欢'" :aria-label="`${disliked.has(track.key) ? '撤销不喜欢' : '不喜欢'} ${track.title}`" :aria-pressed="disliked.has(track.key)" :disabled="!feedbackReady || feedbackBusy.has(track.key)" @click="dislike(track)"><ThumbsDown :size="18" /></button><button class="mc-icon" title="搜索歌词" aria-label="搜索歌词" @click="showLyrics(track)"><AlignLeft :size="18" /></button><button class="mc-icon" title="匹配证据" aria-label="匹配证据" @click="detail = track"><ChevronRight :size="18" /></button></div></div><p v-if="!visibleTracks.length" class="scene-empty">{{ tracks.length ? '没有匹配的歌曲' : '暂无合格曲目' }}</p></div>
        <details v-if="run.result.coverage" class="scene-steps"><summary>检索范围</summary><p v-for="item in run.result.coverage.artists" :key="item.artist">{{ item.artist }}：已评估 {{ item.evaluated_count }} / {{ item.candidate_count }} 首，合格 {{ item.qualified_count }} 首 · {{ artistStatuses[item.status] || item.status }}<small v-if="item.reasons?.length">{{ item.reasons.join('；') }}</small></p><p v-if="run.result.coverage.personal_total !== undefined">个人库：{{ Math.min(run.result.coverage.personal_checked_until || 0, run.result.coverage.personal_total) }} / {{ run.result.coverage.personal_total }} 首</p><p v-for="(item, key) in run.result.coverage.online_playlists" :key="key">{{ item.name }}：已读取 {{ item.checked_until }} 首<span v-if="item.playlist_total"> / {{ item.playlist_total }} 首</span><span v-if="item.truncated_by_provider"> · 平台仅返回部分曲目</span></p></details>
        <details v-if="run.result.rejected?.length" class="scene-steps"><summary>未通过曲目 · {{ run.result.rejected.length }}</summary><ul><li v-for="item in run.result.rejected" :key="item.key"><span>{{ item.title }} · {{ item.artist }}</span><small>{{ item.reasons.join('；') }}</small></li></ul></details>
        <p v-if="run.status !== 'partial' && !limited && additionalNotice" class="scene-result-notice">{{ additionalNotice }}</p>
      </template>
    </section>
    <section v-if="historyOpen" class="scene-history"><header><h2>任务历史</h2><button class="mc-icon" title="关闭历史" aria-label="关闭历史" @click="historyOpen = false"><X :size="18" /></button></header><LoaderCircle v-if="historyLoading" class="spin" :size="22" /><div v-for="item in history" :key="item.run_id" class="scene-history-row"><button @click="selectRun(item)"><strong>{{ item.request.need }}</strong><small>{{ new Date(item.created_at * 1000).toLocaleString() }}</small></button><span>{{ sceneLimitCompletion(item.progress) ? '已结束（达到上限）' : statuses[item.status] }}</span><button class="mc-icon" title="删除任务" aria-label="删除任务" @click="remove(item)"><Trash2 :size="16" /></button></div><p v-if="!history.length && !historyLoading">暂无任务</p><footer><button class="mc-icon" title="上一页" aria-label="上一页" :disabled="page === 1" @click="page--; loadHistory()"><ChevronLeft :size="18" /></button><span>{{ page }} / {{ Math.max(1, Math.ceil(total / 20)) }}</span><button class="mc-icon" title="下一页" aria-label="下一页" :disabled="page * 20 >= total" @click="page++; loadHistory()"><ChevronRight :size="18" /></button></footer></section>
    <LyricsView v-if="lyricTrack && lyricRun" :track="lyricTrack" :current-time="lyricTime" :lyrics-endpoint="`/api/music/recommendations/${lyricRun.id}/tracks/${lyricTrack.key}/lyrics`" :result-version="lyricRun.version" @close="lyricTrack = null" @seek="seekLyric"><template #controls><button class="mc-command" @click="play(lyricTrack!)"><Play :size="18" />播放这首歌</button></template></LyricsView>
    <Teleport to="body"><div v-if="saveDialog || detail" class="mc-modal-backdrop" @click.self="!busy && (saveDialog = null, detail = null)" @keydown.esc="!busy && (saveDialog = null, detail = null)"><section class="mc-modal scene-dialog" role="dialog" aria-modal="true" aria-labelledby="scene-dialog-title"><header><h2 id="scene-dialog-title">{{ detail ? detail.title : '确认保存歌单' }}</h2><button class="mc-icon" title="关闭" aria-label="关闭" :disabled="busy" @click="saveDialog = null; detail = null"><X :size="20" /></button></header><p v-if="error" class="mc-error" role="alert">{{ error }}</p><form v-if="saveDialog" @submit.prevent="save"><label>歌单名称<input v-model="saveDialog.name" maxlength="80" required autofocus /></label><p>{{ tracks.length }} 首 · 结果版本 {{ saveDialog.version }}</p><footer><button class="mc-command primary" :disabled="busy || !saveDialog.name.trim()"><LoaderCircle v-if="busy" class="spin" :size="17" /><Save v-else :size="17" />保存</button></footer></form><div v-if="detail" class="scene-evidence"><p>{{ detail.reason }}</p><p>{{ detail.validation.reason }}</p><p>播放校验：{{ new Date(detail.validation.checked_at * 1000).toLocaleString() }}</p><dl v-if="detail.match && ['scene-score-v2', 'scene-score-v3', 'scene-profile-v1'].includes(detail.match.scoring_version || '')"><dt>总分（排序分）</dt><dd>{{ detail.match.score ?? '待判断' }}</dd><template v-for="(value, key) in detail.match.breakdown" :key="key"><dt>{{ scoreLabels[key] || key }}</dt><dd>{{ value }} 分</dd></template></dl><p v-if="detail.match?.scoring_version === 'scene-score-v3'">原评分 {{ detail.match.base_score ?? '未知' }} × 80% ＋ 歌手分 {{ detail.match.breakdown?.artist || 0 }} ＝ {{ detail.match.score ?? '待判断' }}<br />{{ detail.match.matched_artists?.length ? `命中歌手：${detail.match.matched_artists.join('、')}` : '未命中优先歌手' }}；上方原有分项已按 80% 折算，场景合格检查不受加分影响。</p><p v-if="detail.match?.scoring_version === 'scene-profile-v1'">本次需求适配 {{ detail.match.base_score }} × {{ Math.round((detail.match.base_weight ?? 1) * 100) }}% ＋ 个人偏好 {{ detail.match.preference_score == null ? '未知' : (detail.match.preference_score * 100).toFixed(2) }} × {{ Math.round((detail.match.preference_weight || 0) * 100) }}%。<br />画像规则版本 {{ detail.match.profile_revision }}，推断版本 {{ detail.match.agent_revision }}，控制版本 {{ detail.match.control_revision }}。{{ !detail.match.preference_weight ? '暂无可比较的偏好证据，评分只使用本次需求。' : '偏好权重由证据可信度决定，最高 20%。' }}评分用于排序。</p><dl><template v-for="(value, key) in detail.analysis.features" :key="key"><dt>{{ fields[key] || key }}</dt><dd>{{ featureValue(value) }}</dd></template></dl><details><summary>证据来源与覆盖</summary><dl><template v-for="(item, key) in detail.analysis.evidence.fields" :key="key"><dt>{{ fields[key] || key }}</dt><dd>{{ item.source || '未知来源' }}<small>{{ coverageLabels[item.coverage || 'none'] || item.coverage }} · 置信度 {{ Math.round((item.confidence || 0) * 100) }}%</small></dd></template></dl><p>歌词：{{ coverageLabels[detail.analysis.evidence.lyrics?.coverage || 'none'] }}</p><p>音频：{{ coverageLabels[detail.analysis.evidence.audio?.coverage || 'none'] }}</p></details></div></section></div></Teleport>
  </section>
</template>

<style scoped>
.scene-playlist { max-width: 1120px; --mc-border: var(--music-line, #dce1df); --mc-surface: var(--music-surface, #fff); }
.scene-toolbar,.scene-form-actions,.scene-run-header,.scene-result-heading,.scene-actions,.scene-history header,.scene-history footer { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.scene-toolbar { justify-content: flex-end; margin-bottom: 12px; }
.scene-form { padding-bottom: 24px; border-bottom: 1px solid var(--mc-border, #dce1df); }
.scene-need { display: grid; gap: 9px; font-size: 14px; font-weight: 600; }
.scene-need textarea { box-sizing: border-box; resize: vertical; width: 100%; min-height: 92px; max-height: 250px; border: 1px solid var(--mc-border, #dce1df); border-radius: 6px; padding: 14px; font: inherit; background: var(--mc-surface, #fff); color: inherit; }
.scene-form-actions { margin-top: 12px; }
.scene-select { display: flex; gap: 12px; align-items: center; margin-top: 14px; font-size: 13px; }
.scene-select select { padding: 8px 12px; color: inherit; background: var(--mc-surface); border: 1px solid var(--mc-border); border-radius: 5px; }
.scene-progress { padding: 12px 16px; border: 1px solid var(--mc-border); border-radius: 8px; background: var(--mc-surface); font-size: 13px; }
.scene-progress p { line-height: 1.7; margin: 6px 0; }
.scene-preview { margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--mc-border); }
.scene-preferences { display: grid; grid-template-columns: repeat(3,minmax(0,1fr)); gap: 16px; margin-top: 22px; }
.scene-preferences label { display: grid; gap: 7px; font-size: 13px; }
.scene-preferences input:not([type=checkbox]),.scene-preferences select { box-sizing: border-box; width: 100%; min-width: 0; padding: 9px; border: 1px solid var(--mc-border, #dce1df); border-radius: 4px; font: inherit; background: var(--mc-surface, #fff); color: inherit; }
.scene-preferences .scene-exclusions { grid-column: 1 / -1; }
.scene-preferences .scene-checkbox { display: flex; align-items: center; gap: 8px; }
.scene-download-panel { display: grid; gap: 12px; padding: 16px; margin-bottom: 16px; border: 1px solid var(--mc-border); background: var(--mc-surface); border-radius: 8px; }
.scene-download-panel label { display: grid; gap: 6px; }
.scene-download-panel select, .scene-download-panel input { width: 100%; min-width: 0; padding: 8px; color: inherit; background: var(--mc-surface); border: 1px solid var(--mc-border); }
.scene-downloads { justify-content: flex-start; margin: 16px 0; }
.scene-downloads select { background: var(--mc-surface); color: inherit; border: 1px solid var(--mc-border); padding: 8px; border-radius: 4px; }
.scene-run { padding: 24px 0; }
.scene-state { font-size: 13px; color: #36755a; font-weight: 600; }
.scene-state[data-status=failed],.scene-gap { color: #ac542f; }
.scene-date,.scene-result-heading span,.scene-result-notice { font-size: 12px; opacity: .65; margin-left: 12px; }
.scene-message { display: flex; align-items: center; gap: 8px; font-size: 14px; overflow-wrap: anywhere; }
.scene-limit { padding: 12px 14px; border-left: 3px solid #ba963d; background: var(--mc-surface, #fff); color: inherit; font-size: 13px; line-height: 1.7; overflow-wrap: anywhere; }
.scene-budget { font-size: 12px; color: inherit; overflow-wrap: anywhere; }
.scene-parsed { display: flex; gap: 8px 18px; flex-wrap: wrap; font-size: 12px; opacity: .75; line-height: 1.8; }
.scene-steps { margin: 18px 0; font-size: 13px; }
.scene-steps summary { cursor: pointer; }
.scene-steps ol,.scene-steps ul { padding: 0; list-style: none; max-height: 240px; overflow: auto; }
.scene-steps li { display: flex; flex-wrap: wrap; gap: 6px 16px; padding: 9px 0; border-bottom: 1px solid var(--mc-border, #dce1df); }
.scene-steps li small { flex-basis: 100%; opacity: .7; }
.scene-diagnostics li { overflow-wrap: anywhere; }
.scene-event-message { flex: 1 1 180px; min-width: 0; }
.scene-event-state { font-weight: 600; }
.scene-diagnostics li[data-status="failed"] .scene-event-state,.scene-diagnostics li[data-status="rejected"] .scene-event-state { color: var(--mc-danger, #bd542e); }
.scene-result-heading { margin: 26px 0 18px; }
.scene-result-heading h2,.scene-history h2 { font-size: 20px; margin: 0 0 7px; }
.scene-result-heading span { margin-left: 0; }
.scene-actions { justify-content: flex-end; }
.scene-gap { font-size: 13px; }
.scene-track { display: grid; grid-template-columns: 18px 28px 46px minmax(0,1fr) 90px 48px auto auto; align-items: center; gap: 12px; min-height: 88px; border-bottom: 1px solid var(--mc-border, #dce1df); }
.scene-track-actions { display: flex; align-items: center; gap: 4px; }
.scene-track-actions .mc-icon { width: 36px; height: 40px; flex-shrink: 0; }
.scene-feedback.selected { color: var(--music-accent, #36755a); }
.scene-feedback-notice { font-size: 13px; line-height: 1.6; color: var(--music-accent, #36755a); }
.scene-order,.scene-duration,.scene-provider { font-size: 12px; opacity: .65; }
.scene-track-play { padding: 0; width: 46px; height: 46px; position: relative; border: 0; background: transparent; border-radius: 4px; cursor: pointer; overflow: hidden; }
.scene-track-play > svg { position: absolute; left: 15px; top: 15px; color: white; filter: drop-shadow(0 1px 2px black); }
.scene-track-name { min-width: 0; display: grid; gap: 4px; padding: 10px 0; }
.scene-track-name strong { font-size: 14px; overflow-wrap: anywhere; }
.scene-track-name span { font-size: 12px; opacity: .7; }
.scene-track-name small { font-size: 11px; opacity: .6; overflow-wrap: anywhere; }
.scene-empty { text-align: center; padding: 32px; opacity: .6; }
.scene-result-notice { margin: 16px 0; }
.scene-history { border-top: 1px solid var(--mc-border, #dce1df); padding-top: 20px; }
.scene-history-row { display: flex; gap: 12px; align-items: center; padding: 12px 0; border-bottom: 1px solid var(--mc-border, #dce1df); font-size: 13px; }
.scene-history-row > button:first-child { flex: 1; min-width: 0; display: grid; gap: 6px; text-align: left; border: none; background: transparent; color: inherit; cursor: pointer; }
.scene-history-row strong { overflow-wrap: anywhere; font-weight: 500; }
.scene-history-row small { opacity: .6; }
.scene-history footer { justify-content: flex-end; padding: 14px 0; font-size: 13px; }
.scene-dialog { max-height: 85vh; overflow: auto; }
.scene-evidence { font-size: 13px; }
.scene-evidence dl { display: grid; grid-template-columns: 100px minmax(0,1fr); gap: 9px; }
.scene-evidence dd { margin: 0; overflow-wrap: anywhere; }
.scene-evidence dd small { display: block; margin-top: 4px; opacity: .65; }
@media(max-width: 700px) { .scene-preferences { grid-template-columns: repeat(2,minmax(0,1fr)); } .scene-track { grid-template-columns: 18px 20px 40px minmax(0,1fr) auto; gap: 8px; } .scene-track-play { width: 40px; height: 40px; } .scene-provider,.scene-duration { display: none; } .scene-track-actions { grid-column: 4 / -1; justify-content: flex-end; padding-bottom: 8px; } .scene-track-actions .mc-icon { width: 44px; height: 44px; } .scene-date { display: block; margin: 6px 0 0; } .scene-result-heading h2 { font-size: 18px; } }
@media(max-width: 380px) { .scene-preferences { grid-template-columns: 1fr; } }
</style>
