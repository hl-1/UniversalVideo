export type VideoFormat = {
  language?: string | null
  format_id: string
  label: string
  ext?: string | null
  resolution?: string | null
  filesize?: number | null
  has_video?: boolean | null
}

export type ParseResult = {
  record_id?: string | null
  title: string
  thumbnail?: string | null
  duration?: number | null
  uploader?: string | null
  webpage_url?: string | null
  formats: VideoFormat[]
  bilibili_access?: {
    mode: 'guest' | 'bound' | 'expired'
    restricted_qualities: Array<{ quality: number; label: string; requirement: 'login' | 'vip' | 'unavailable' }>
  } | null
}

export type TaskStatus = 'pending' | 'running' | 'finished' | 'failed' | 'cancelled'
export type PreviewState = 'idle' | 'loading' | 'ready' | 'error'
export type SummaryTab = 'summary' | 'transcript' | 'mind-map'

export type TaskResult = {
  destination?: 'device' | 'library'
  task_id: string
  status: TaskStatus
  progress: number
  message: string
  filename?: string | null
  download_url?: string | null
  error?: string | null
}

export type SubtitleSegment = {
  start: number
  end?: number | null
  timestamp: string
  text: string
}

export type LearningSettings = {
  wordTarget?: 60 | 110 | 150
  enabled: boolean
  language: string
  source: 'auto' | 'subtitle' | 'speech' | 'ocr' | 'hybrid'
  region: 'auto' | 'bottom' | 'custom'
  top: number
  bottom: number
  proofread: boolean
  allowSpeech: boolean
  summary: boolean
  map: boolean
}
export type AudioSettings = { enabled: boolean; format: 'original' | 'mp3' | 'm4a'; track: string }
export type Paragraph = { topic_end?: boolean; raw_text?: string; needs_review?: boolean; id: number; original: string; translation: string; start: number; end: number | null }
export type LearningResult = {
  word_target?: number | null
  cues?: Paragraph[]
  source?: string
  extraction_complete?: boolean
  proofread?: boolean
  stats?: { reused_audio?: number; reused_screen?: number; seconds?: number; calls?: number; skipped?: number; first_ms?: number; translated?: number; uncertain?: number }
  source_language: string
  audio_track_id?: string | null
  precise: boolean
  paragraphs: Paragraph[]
  summary: { original?: string; translation?: string }
  warnings: string[]
  generate_summary: boolean
}
export type SummaryResult = {
  bilingual?: LearningResult | null
  title: string
  webpage_url: string
  language: string
  source: string
  summary_markdown: string
  transcript: SubtitleSegment[]
  markdown_url?: string | null
  json_url?: string | null
}

export type SummaryTaskResult = {
  generation_mode?: string
  task_id: string
  status: TaskStatus
  progress: number
  message: string
  error?: string | null
  result?: SummaryResult | null
  timing?: import('./executionTiming').ExecutionTiming | null
  model_info?: import('./executionTiming').ModelInfo | null
  mind_map_task_id?: string | null
}

export type FilePickerWritable = {
  write(data: Blob | Uint8Array<ArrayBuffer>): Promise<void>
  seek?(position: number): Promise<void>
  truncate?(size: number): Promise<void>
  close(): Promise<void>
  abort?(): Promise<void>
}

export type FilePickerHandle = {
  getFile?: () => Promise<File>
  queryPermission?: (options: { mode: 'read' | 'readwrite' }) => Promise<PermissionState>
  requestPermission?: (options: { mode: 'read' | 'readwrite' }) => Promise<PermissionState>
  createWritable(options?: { keepExistingData?: boolean }): Promise<FilePickerWritable>
}

declare global {
  interface Window {
    showSaveFilePicker?: (options?: {
      suggestedName?: string
      startIn?: 'downloads'
      types?: Array<{
        description: string
        accept: Record<string, string[]>
      }>
    }) => Promise<FilePickerHandle>
  }
}

export type ReadingMode = 'smart' | 'short' | 'long' | 'cue'

export function readingGroups(data: LearningResult, mode: ReadingMode): Paragraph[] {
  const target = { smart:110, short:60, long:150, cue:0 }[mode]
  const rows = data.cues?.length ? data.cues : data.paragraphs
  if (mode === 'cue') return rows
  if (data.cues?.length && target === data.word_target) return data.paragraphs
  // Same break costs as paragraphs.boundaries for legacy, partial and alternate views.
  const weights = rows.map(p => Math.max(1, p.original.trim().split(/\s+/).length,
    Math.ceil((p.original.match(/[\u3040-\u30ff\u3400-\u9fff]/g)?.length || 0)/2)))
  const costs = [0], back = [0]
  for (let stop=1; stop<=rows.length; stop++) {
    const row = rows[stop-1], next = rows[stop]
    const pause = row.end != null && next?.end != null && next.start-row.end >= 3
    const ending = row.original.replace(/[ "”’]+$/g, '')
    let penalty = /[.!。！]$/.test(ending) ? 0 : .35
    if (/[?？]$/.test(ending)) penalty += .35
    if (pause || row.topic_end) penalty -= .14
    let size = 0, best = Infinity, start = stop-1
    for (let left=stop-1; left>=0; left--) {
      size += weights[left]
      if (size > target*1.45 && left<stop-1) break
      const value = costs[left] + ((size-target)/target)**2 + penalty + (size<45 ? .8 : 0)
      if (value<=best) { best=value; start=left }
    }
    costs.push(best)
    back.push(start)
  }
  const groups: Paragraph[][] = []
  for (let stop=rows.length; stop>0; stop=back[stop]) groups.push(rows.slice(back[stop],stop))
  return groups.reverse().map((group, i) => {
    const first = group[0], last = group.at(-1)!
    return {
      id: i+1, start: first.start,
      end: first.end != null && last.end != null && last.end > first.start ? last.end : null,
      original: group.map(p => p.original).join(' '),
      raw_text: group.map(p => p.raw_text || p.original).join(' '),
      translation: group.some(p => p.translation) ? group.map(p => p.translation || '〔缺少对应译文〕').join('') : '',
      needs_review: group.some(p => p.needs_review),
    }
  })
}
