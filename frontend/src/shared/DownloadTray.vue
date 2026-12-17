<script setup lang="ts">
import { activeDownloads, downloadNotice } from './downloads'
import { onBeforeUnmount, watch } from 'vue'
let noticeTimer: ReturnType<typeof setTimeout> | undefined
watch(downloadNotice, value => {
  clearTimeout(noticeTimer)
  if (value) noticeTimer = setTimeout(() => { downloadNotice.value = '' }, 6000)
})
onBeforeUnmount(() => clearTimeout(noticeTimer))
</script>

<template>
  <aside v-if="activeDownloads.size || downloadNotice" class="download-tray" aria-label="本机下载" aria-live="polite">
    <div v-for="[id, download] in activeDownloads" :key="id">
      <strong>{{ download.label }}</strong>
      <small v-if="download.detail?.video">{{ download.detail.phase === 'preparing' ? '1 / 2 · 准备下载' : '2 / 2 · 下载并保存' }}<template v-if="download.state === 'paused'"> · 已暂停</template><template v-else-if="download.state === 'retryable'"> · 可继续</template><template v-else-if="download.state === 'failed'"> · 需要重新下载</template><template v-else-if="download.state === 'verifying' || download.detail.phase === 'closing'"> · 正在校验并保存</template></small>
      <p>{{ download.progress }}</p>
      <progress v-if="download.detail" :value="download.detail.video ? download.detail.percent ?? undefined : download.detail.phase === 'transferring' && download.detail.total ? Math.min(99, download.detail.bytes / download.detail.total * 100) : undefined" max="100" :aria-label="`${download.label} 下载进度`" />
      <div class="download-actions">
        <button v-if="download.pause && download.state === 'running'" type="button" :disabled="download.controlBusy" @click="download.pause">暂停下载</button>
        <button v-if="download.resume && ['paused', 'retryable'].includes(download.state || '')" type="button" :disabled="download.controlBusy" @click="download.resume">继续下载</button>
        <button v-if="download.restart && download.state && !['completed', 'cancelled'].includes(download.state)" type="button" :disabled="download.controlBusy" @click="download.restart">重新下载</button>
        <button type="button" :disabled="download.controlBusy" @click="download.cancel">取消下载</button>
      </div>
    </div>
    <div v-if="downloadNotice"><span>{{ downloadNotice }}</span><button type="button" aria-label="关闭下载提示" @click="downloadNotice = ''">关闭</button></div>
  </aside>
</template>

<style scoped>
.download-tray { position: fixed; right: 16px; bottom: 100px; z-index: 1100; box-sizing: border-box; width: min(400px, calc(100vw - 32px)); max-height: 30vh; overflow: auto; padding: 14px; color: var(--music-text, #203044); background: var(--music-surface, #fff); border: 1px solid var(--music-line, #ccd6df); border-radius: 8px; box-shadow: 0 4px 20px #0002; font-size: 13px; }
.download-tray strong { overflow-wrap: anywhere; }
.download-tray small { display: block; margin-top: 6px; opacity: .75; }
.download-tray p { margin: 6px 0; overflow-wrap: anywhere; }
.download-tray > div + div { margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--music-line, #ccd6df); }
.download-tray progress { display: block; width: 100%; height: 6px; margin: 10px 0 6px; accent-color: var(--music-accent, #228c74); }
.download-tray button { margin: 6px 0 0 8px; padding: 4px 8px; cursor: pointer; color: inherit; background: transparent; border: 1px solid #abb7c5; border-radius: 4px; }
.download-actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
.download-actions button { margin: 0; min-height: 32px; }
.download-actions button:disabled { cursor: wait; opacity: .6; }
@media (max-width: 760px) { .download-tray { bottom: calc(90px + env(safe-area-inset-bottom)); } :global(body:has(.has-music-player)) .download-tray { bottom: calc(170px + env(safe-area-inset-bottom)); } }
</style>
