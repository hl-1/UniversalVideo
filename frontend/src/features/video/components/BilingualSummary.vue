<script setup lang="ts">
import type { LearningResult } from '../types'
import { plainMarkdown } from '../format'
defineProps<{data: LearningResult}>()
</script>
<template>
  <div>
    <template v-if="data.summary.original">
      <h4>原文总结</h4>
      <pre>{{ plainMarkdown(data.summary.original) }}</pre>
      <template v-if="data.summary.translation"><h4>中文翻译</h4><pre>{{ plainMarkdown(data.summary.translation) }}</pre></template>
    </template>
    <p v-else>{{ data.generate_summary ? '暂未生成总结，可先阅读文稿。' : '本次仅生成文稿。' }}</p>
  </div>
</template>
