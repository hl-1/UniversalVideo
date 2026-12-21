<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { formatDuration } from '../format'
import type { Paragraph } from '../types'
const props = defineProps<{ video: HTMLVideoElement | null; time: number; track?: string | null }>()
const emit = defineEmits<{ seek: [time: number]; position: [time: number] }>()
const local = ref<HTMLAudioElement | null>(null)
const url = ref('')
const player = computed(() => url.value ? local.value : props.video)
const loop = ref<Paragraph>()
const rate = ref(1)
const position = ref(props.time)
const paused = ref(true)
const notice = ref('')
let seeking = false
function tick() {
  const el = player.value
  if (!el) return
  paused.value = el.paused
  position.value = el.currentTime
  emit('position', el.currentTime)
  if (!seeking && loop.value?.end && el.currentTime >= loop.value.end) {
    el.currentTime = loop.value.start
    if (el.paused) void el.play().catch(() => {})
  }
}
watch(player, (el, old, cleanup) => {
  if (!el) return
  el.playbackRate = rate.value
  const events = ['timeupdate','play','pause','ended','seeked','loadedmetadata']
  events.forEach(e => el.addEventListener(e, tick))
  cleanup(() => { events.forEach(e => el.removeEventListener(e, tick)); el.playbackRate = 1 })
  tick()
}, { immediate: true })
watch(rate, value => { if (player.value) player.value.playbackRate = value })
function seek(seconds: number) {
  notice.value = ''
  const el = player.value
  if (!url.value && props.track) {
    notice.value = '已指定音轨，请载入下载的对应音频进行精听。'
    return
  }
  if (!url.value) emit('seek', seconds)
  else if (el) {
    el.currentTime = Math.min(seconds, el.duration || seconds)
    void el.play().catch(() => { notice.value = '音频无法播放，请检查文件。' })
  }
}
function segment(row: Paragraph, repeat: boolean) {
  if (repeat && row.id === loop.value?.id) { loop.value = undefined; return }
  loop.value = repeat ? row : undefined
  seeking = true
  seek(row.start)
  seeking = false
}
function load(event: Event) {
  const file = (event.target as HTMLInputElement).files?.[0]
  if (!file) return
  props.video?.pause()
  URL.revokeObjectURL(url.value)
  url.value = URL.createObjectURL(file)
  notice.value = ''
  loop.value = undefined
}
onBeforeUnmount(() => URL.revokeObjectURL(url.value))
defineExpose({ segment, loop })
</script>
<template>
  <div class="listen">
    <audio v-if="url" ref="local" :src="url" controls @error="notice='浏览器无法播放该文件，请尝试 MP3。'"/>
    <button @click="paused ? seek(position) : player?.pause()">{{ paused ? '▶ 播放' : '暂停' }} · {{ formatDuration(position) || '0:00' }}</button>
    <select v-model="rate" aria-label="播放速度"><option v-for="r in [0.5,0.75,1,1.25,1.5,2]" :key="r" :value="r">{{ r }}×</option></select>
    <label>载入本机音频<input type="file" accept="audio/*,.webm" @change="load"/></label>
    <button v-if="loop" @click="loop = undefined">停止循环 · {{ loop.id }}</button>
    <small v-if="notice" role="status">{{ notice }}</small>
  </div>
</template>
<style scoped>
.listen { display:flex; flex-wrap:wrap; gap:8px; align-items:center; padding:10px 0; }
audio { width:100%; }
button,select,label { position:relative; font:inherit; padding:9px; color:#135bb8; background:#eef5ff; border:none; border-radius:9px; cursor:pointer; }
input { position:absolute; inset:0; width:100%; opacity:0; cursor:pointer; }
label:focus-within { outline:2px solid #2167db; }
</style>
