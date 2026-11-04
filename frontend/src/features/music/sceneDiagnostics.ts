export type SceneDiagnostic = {
  id: string; at: number; stage: string; status: string; message: string;
  provider?: string; query?: string; song?: string; count?: number; elapsed_ms?: number;
  error?: { code: string; message: string; retryable?: boolean };
}
export type SceneCounts = { candidates: number; analyzed: number; evaluated: number; qualified: number }
export type SceneCompletion = { kind: string; resource?: string; message: string }
export function sceneAdditionalMessage(message?: string, shown: Array<string | undefined> = [], cause?: string): string {
  let text = message?.trim() || ''
  if (cause && text.startsWith(cause) && shown.some(value => value?.includes(cause))) {
    text = text.slice(cause.length).replace(/^[；;，,。\s]+/, '')
  }
  return text && !shown.some(value => value?.includes(text)) ? text : ''
}
export function sceneLimitCompletion(progress?: { completion?: SceneCompletion | null; error?: { code: string; message: string } | null }): SceneCompletion | null {
  if (progress?.completion?.kind === 'limit') return progress.completion
  if (progress?.error?.code === 'MODEL_STOP' && progress.error.message === '模型输入或输出超出单次上限，已阻止调用') {
    return { kind: 'limit', resource: 'model_size', message: '模型单次处理达到上限，已保留现有结果' }
  }
  return null
}
export function sceneCounts(value?: Partial<SceneCounts> | null): SceneCounts {
  const count = (n?: number) => typeof n === 'number' && Number.isFinite(n) && n >= 0 ? n : 0
  return { candidates: count(value?.candidates), analyzed: count(value?.analyzed), evaluated: count(value?.evaluated), qualified: count(value?.qualified) }
}
export function sceneStatus(status: string): string {
  return ({ started: '开始', succeeded: '完成', failed: '失败', empty: '无结果', rejected: '已拒绝',
    skipped: '已跳过', switching: '切换来源', cancelled: '已取消', limited: '达到上限', partial: '部分完成',
    pending: '等待执行', running: '执行中', finished: '已完成', waiting_auth: '待认证',
    waiting_input: '待补充', usage_pending: '待核对用量', interrupted: '已中断' } as Record<string, string>)[status] || '执行记录'
}
