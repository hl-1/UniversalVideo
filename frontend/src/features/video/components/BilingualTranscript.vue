<script setup lang="ts">
import { computed, ref } from 'vue'
import { saveBlob } from '../../../shared/downloads'
import { formatDuration } from '../format'
import { readingGroups, type ReadingMode, type LearningResult } from '../types'
import AudioLearningPlayer from './AudioLearningPlayer.vue'
const props = defineProps<{ data: LearningResult; title: string; video: HTMLVideoElement | null; time: number }>()
defineEmits<{ seek: [time: number] }>()
const raw = ref(false)
const reading = ref<ReadingMode>(props.data.word_target === 60 ? 'short' : props.data.word_target === 150 ? 'long' : 'smart')
const cues = computed(() => props.data.cues?.length ? props.data.cues : props.data.paragraphs)
const incompleteMapping = computed(() => props.data.cues?.length && groups.value !== props.data.paragraphs
  && props.data.paragraphs.some(p => p.translation) && cues.value.some(p => !p.translation))
const groups = computed(() => readingGroups(props.data, reading.value))
const position = ref(props.time)
const player = ref<InstanceType<typeof AudioLearningPlayer>>()
const mode = ref('both')
const message = ref('')
const chinese = computed(() => props.data.source_language.toLowerCase().replace(/^ai-/, '').startsWith('zh'))
function stamp(seconds: number) {
  const ms = Math.round(seconds * 1000)
  const pad = (n: number) => String(Math.floor(n)).padStart(2, '0')
  return pad(ms/3600000) + ':' + pad(ms/60000%60) + ':' + pad(ms/1000%60) + ',' + String(ms%1000).padStart(3,'0')
}
function text(srt = false) {
  return (srt ? cues.value : groups.value).map(p => {
    const timing = p.end != null && (props.data.precise || props.data.source === "hybrid") ? stamp(p.start) + ' --> ' + stamp(p.end!) : ''
    const head = srt ? p.id + '\n' + timing : [p.id, timing].join(' ').trim()
    return [head, p.original, p.translation].filter(Boolean).join('\n')
  }).join('\n\n') + '\n'
}
async function output(kind: 'txt' | 'srt' | 'copy') {
  message.value = ''
  try {
    if (kind === 'copy') { await navigator.clipboard.writeText(text()); message.value = '已复制双语文稿'; return }
    await saveBlob(new Blob(['\ufeff', text(kind === 'srt')], { type:'text/plain;charset=utf-8' }),
      props.title.replace(/[\\/:*?"<>|]/g, ' ').slice(0,80) + '_双语文稿.' + kind)
  } catch (err) { if ((err as Error).name !== 'AbortError') message.value = '操作失败，请检查浏览器权限。' }
}
</script>
<template>
  <section class="reading" aria-label="双语学习文稿">
    <p v-if="data.stats?.reused_audio || data.stats?.reused_screen">已复用 {{ data.stats.reused_audio || 0 }} 条语音记录、{{ data.stats.reused_screen || 0 }} 条画面字幕</p>
    <p v-if="data.stats?.calls" class="scan-details">
      画面扫描至 {{ Math.floor(data.stats.seconds || 0) }} 秒 · OCR 调用 {{ data.stats.calls }} 次 · 跳过 {{ data.stats.skipped }} 帧
      <span v-if="data.stats.first_ms"> · 首条 {{ (data.stats.first_ms / 1000).toFixed(1) }} 秒</span>
      <span v-if="data.extraction_complete === false"> · 文稿不完整</span>
    </p>
    <div class="tools">
      <select v-model="reading" aria-label="文稿分段方式" @change="player && (player.loop = undefined)">
        <option value="smart">智能段落 · 110 词</option><option value="short">短段落 · 60 词</option>
        <option value="long">长段落 · 150 词</option><option value="cue">逐句字幕</option>
      </select>
      <button v-if="data.proofread" :aria-pressed="raw" @click="raw = !raw">{{ raw ? '查看校对稿' : '查看识别原文' }}</button>
      <select v-if="!chinese" v-model="mode" aria-label="文稿显示方式">
        <option value="both">双语对照</option><option value="original">仅原文</option><option value="translation">仅中文</option>
      </select>
      <button @click="output('txt')">导出 TXT</button>
      <button v-if="data.precise" @click="output('srt')">导出 SRT</button>
      <button @click="output('copy')">复制全文</button>
      <small role="status">{{ message }}</small>
    </div>
    <p class="scan-details">{{ groups.length }} {{ reading === 'cue' ? '条字幕' : '个学习段落' }} · 原始字幕 {{ cues.length }} 条</p>
    <small v-if="incompleteMapping">部分字幕没有独立译文，可切回生成时的段落长度查看整段译文。</small>
    <AudioLearningPlayer ref="player" :video="video" :time="time" :track="data.audio_track_id" @seek="$emit('seek', $event)" @position="position = $event"/>
    <small v-if="!data.precise">时间戳不完整，仅已对齐的段落可定位和循环。</small>
    <div class="rows">
      <article v-for="p in groups" :key="p.id" :class="{ active: p.end != null && position >= p.start && position < p.end! }">
        <div class="tools">
          <small>#{{ p.id }}</small>
          <template v-if="p.end != null">
            <button @click="player?.segment(p,false)">▶ {{ formatDuration(p.start) || '0:00' }}</button>
            <button :aria-pressed="player?.loop?.id === p.id" @click="player?.segment(p,true)">{{ player?.loop?.id === p.id ? '停止循环' : '循环本段' }}</button>
          </template>
        </div>
        <p v-if="mode !== 'translation' || chinese">{{ raw && p.raw_text ? p.raw_text : p.original }}</p>
        <small v-if="p.needs_review">请核对原声</small>
        <p v-if="mode !== 'original' && !chinese" class="translated">{{ p.translation || (incompleteMapping ? '暂无独立译文' : '待翻译') }}</p>
      </article>
    </div>
  </section>
</template>
<style scoped>
.reading { min-width:0; font-size:14px; }
.tools { display:flex; flex-wrap:wrap; align-items:center; gap:8px; }
.tools button,.tools select { font:inherit; max-width:100%; min-height:38px; color:#1959ad; border:1px solid #dce6f5; background:white; padding:6px 10px; border-radius:10px; cursor:pointer; }
.tools button[aria-pressed=true] { color:white; background:#1d62c9; }
.rows { max-height:60vh; overflow:auto; }
article { padding:14px 10px; border-bottom:1px solid #e6ebf3; overflow-wrap:anywhere; }
article.active { background:#eff6ff; box-shadow:inset 3px 0 #2777e5; }
article p { white-space:pre-line; color:#172641; font-size:18px; line-height:1.6; margin:6px 0; }
article .translated { font-size:15px; color:#52647f; }
</style>
