import type { ParseResult, VideoFormat } from './types'

export function downloadExtension(selected?: VideoFormat): 'mp4' | 'm4a' | 'mp3' {
  if (selected?.has_video === true) return 'mp4'
  const ext = selected?.ext?.toLowerCase()
  if (ext === 'mp3') return 'mp3'
  if (selected?.has_video === false || ext === 'm4a'
    || /^(?:音频|audio)(?:\s|·|$)/i.test(selected?.label || '')) return 'm4a'
  return 'mp4'
}

export type VideoQualityOption = {
  label: string
  hdr: string
  format_id: string
  format_ids: string[]
}

/** A quality is a user choice; the codec and audio pairing are execution details. */
export function bilibiliQualityOptions(formats: VideoFormat[], selectedId = ''): VideoQualityOption[] {
  const groups = new Map<string, { option: VideoQualityOption; rank: number }>()
  for (const item of formats) {
    if (item.has_video === false || /^(?:音频|audio)/i.test(item.label)
      || ['m4a', 'mp3', 'aac', 'wav', 'flac', 'opus', 'ogg'].includes(item.ext?.toLowerCase() || '')) continue
    const parts = item.label.split(' · ')
    const dimensions = /^(\d+)x(\d+)$/i.exec(item.resolution || parts[0] || '')
    const height = dimensions ? Number(dimensions[2]) : Number(/(\d+)[pP]/.exec(item.resolution || '')?.[1])
    const resolution = height >= 4320 ? '8K' : height >= 2160 ? '4K' : height >= 1440 ? '2K' : height ? `${height}P` : ''
    const hdr = /HDR10\+?/i.exec(item.label)?.[0].toUpperCase() || (/HDR/i.test(item.label) ? 'HDR' : '')
    const quality = parts.find(part => /(?:\d+[pP]|[248][kK]|杜比|HDR)/.test(part) && !/^(?:H\.26[45]|AV1)$/.test(part))
    let label = /杜比/.test(item.label) ? '杜比视界' : hdr ? resolution || 'HDR' : quality || resolution || '原画'
    const fps = Number(/(\d+(?:\.\d+)?) fps/.exec(item.label)?.[1])
    if (fps > 30 && !/\d+\s*(?:帧|fps)/i.test(label)) label += ` ${Math.round(fps)}帧`
    const key = `${label}:${hdr}`
    const rank = item.label.includes('H.264') ? 0 : item.label.includes('H.265') ? 1 : item.label.includes('AV1') ? 2 : 3
    const existing = groups.get(key)
    if (!existing) {
      groups.set(key, { option: { label, hdr, format_id: item.format_id, format_ids: [item.format_id] }, rank })
    } else {
      existing.option.format_ids.push(item.format_id)
      if (rank < existing.rank) { existing.option.format_id = item.format_id; existing.rank = rank }
    }
  }
  return Array.from(groups.values(), ({ option }) => ({ ...option,
    format_id: option.format_ids.includes(selectedId) ? selectedId : option.format_id,
  }))
}

export function matchRefreshedFormat(formats: VideoFormat[], selected?: VideoFormat): VideoFormat | null {
  if (!selected) return null
  const exact = formats.find(item => item.format_id === selected.format_id && !item.format_id.startsWith('saved:'))
  if (exact) return exact
  const candidates = formats.filter(item => {
    if (selected.ext && item.ext?.toLowerCase() !== selected.ext.toLowerCase()) return false
    if (selected.has_video != null && item.has_video != null && selected.has_video !== item.has_video) return false
    if (selected.resolution && item.resolution && selected.resolution !== item.resolution) return false
    if (selected.format_id.startsWith('sniffpair:') && !item.format_id.startsWith('sniffpair:')) return false
    if (selected.format_id.startsWith('sniff:') && !item.format_id.startsWith('sniff:')) return false
    return true
  })
  const labelled = candidates.filter(item => item.label === selected.label)
  if (labelled.length === 1) return labelled[0]!
  const resolved = selected.resolution ? candidates.filter(item => item.resolution === selected.resolution) : []
  return resolved.length === 1 ? resolved[0]! : null
}

export function refreshDownloadFormats(current: ParseResult, fresh: ParseResult, selectedId: string) {
  const selected = current.formats.find(item => item.format_id === selectedId)
  if (fresh.bilibili_access && selectedId && !selectedId.startsWith('saved:') && !fresh.formats.some(item => item.format_id === selectedId)) {
    throw new Error('原先选择的下载格式已失效，请刷新画质并重新选择。')
  }
  const matched = matchRefreshedFormat(fresh.formats, selected)
  if (selectedId && !matched) throw new Error('原先选择的下载格式已失效，请重新解析并选择格式。')
  return {
    result: { ...current, formats: fresh.formats,
      ...('bilibili_access' in fresh ? { bilibili_access: fresh.bilibili_access } : {}) },
    selectedId: selectedId ? matched!.format_id : '',
  }
}

export function refreshBilibiliSelection(current: ParseResult, fresh: ParseResult, selectedId: string) {
  const matched = fresh.formats.find(item => item.format_id === selectedId)
  return {
    result: { ...current, formats: fresh.formats, bilibili_access: fresh.bilibili_access },
    selectedId: selectedId && matched ? matched.format_id : '',
    selectionLost: Boolean(selectedId && !matched),
  }
}
