import assert from 'node:assert/strict'
import test from 'node:test'
import { downloadExtension, bilibiliQualityOptions, matchRefreshedFormat, refreshDownloadFormats, refreshBilibiliSelection } from '../src/features/video/videoFormats.ts'
import type { ParseResult } from '../src/features/video/types.ts'

const current: ParseResult = {
  record_id: 'original-record', title: '原始标题', thumbnail: '/api/thumbnails/original.jpg',
  uploader: '作者', duration: 90, webpage_url: 'https://example.com/video',
  formats: [
    { format_id: '360', label: 'MP4', ext: 'mp4', resolution: '640x360' },
    { format_id: '720', label: 'MP4', ext: 'mp4', resolution: '1280x720' },
  ],
}

test('video paired with best audio still suggests an MP4 filename, including legacy metadata', () => {
  const video = { format_id: '30080+bestaudio/best', ext: 'mp4', label: '4K 超高清 · MP4 · 含最佳音频' }
  assert.equal(downloadExtension({ ...video, has_video: true }), 'mp4')
  assert.equal(downloadExtension(video), 'mp4')
  assert.equal(downloadExtension({ ...video, ext: null }), 'mp4')
  assert.equal(downloadExtension(), 'mp4')
  assert.equal(downloadExtension({ ...video, label: '视频含音频', has_video: true }), 'mp4')
})

test('audio-only choices keep their audio extension without overriding a known video track', () => {
  assert.equal(downloadExtension({ format_id: 'audio', label: '音频 · M4A', ext: 'm4a', has_video: false }), 'm4a')
  assert.equal(downloadExtension({ format_id: 'mp3', label: '音频', ext: 'MP3', has_video: false }), 'mp3')
  assert.equal(downloadExtension({ format_id: 'legacy-audio', label: '音频 · M4A' }), 'm4a')
  assert.equal(downloadExtension({ format_id: 'video', label: '音频 · M4A', ext: 'm4a', has_video: true }), 'mp4')
})

test('Bilibili refresh replaces guest permissions and clears an unavailable exact codec', () => {
  const fresh: ParseResult = { title: '', formats: [{ ...current.formats[1]!, format_id: '720-hevc' }],
    bilibili_access: { mode: 'bound', restricted_qualities: [] } }
  const changed = refreshBilibiliSelection(current, fresh, '720')
  assert.equal(changed.result.title, current.title)
  assert.deepEqual(changed.result.formats, fresh.formats)
  assert.equal(changed.result.bilibili_access?.mode, 'bound')
  assert.equal(changed.selectedId, '')
  assert.equal(changed.selectionLost, true)
  assert.throws(() => refreshDownloadFormats(current, fresh, '720'), /原先选择的下载格式已失效/)
  const exact = refreshBilibiliSelection(current, { ...fresh, formats: current.formats }, '720')
  assert.equal(exact.selectedId, '720')
  assert.equal(exact.selectionLost, false)
})

test('Bilibili quality menu keeps seven quality tiers from nineteen codecs and excludes standalone audio', () => {
  const tiers = [['3840x2160', '4K 超高清'], ['1920x1080', '1080P 高码率'], ['1920x1080', '1080P 高清'],
    ['1280x720', '720P 准高清'], ['852x480', '480P 标清'], ['640x360', '360P 流畅']]
  const formats = tiers.flatMap(([resolution, quality], index) => ['AV1', 'H.265', 'H.264'].map((codec, i) => ({
    format_id: `${index}-${codec}+bestaudio/best`, resolution, ext: 'mp4', has_video: true,
    label: `${resolution} · ${quality} · MP4 · ${20 + i}.0 MB · ${codec} · 25 fps · 含最佳音频`,
  })))
  formats.unshift({ format_id: 'hdr+bestaudio/best', resolution: '3840x2160', ext: 'mp4', has_video: true,
    label: '3840x2160 · HDR 真彩 · MP4 · 500.0 MB · H.265 · 25 fps · HDR10 · 含最佳音频' })
  for (const ext of ['m4a', 'flac', 'mp4']) formats.push({ format_id: `audio-${ext}`, resolution: '', ext, has_video: false, label: `音频 · ${ext}` })
  const options = bilibiliQualityOptions(formats)
  assert.deepEqual(options.map(item => [item.label, item.hdr]), [
    ['4K', 'HDR10'], ['4K 超高清', ''], ['1080P 高码率', ''], ['1080P 高清', ''],
    ['720P 准高清', ''], ['480P 标清', ''], ['360P 流畅', ''],
  ])
  assert.equal(options[0]!.format_id, 'hdr+bestaudio/best')
  assert.ok(options.slice(1).every(item => item.format_id.includes('H.264+bestaudio/best')))
})

test('grouping preserves a previously selected codec without adding duplicate quality options', () => {
  const formats = ['AV1', 'H.265', 'H.264'].map(codec => ({ format_id: codec, resolution: '1920x1080', has_video: true,
    label: `1920x1080 · 1080P 高清 · MP4 · ${codec} · 25 fps · 含最佳音频` }))
  const options = bilibiliQualityOptions(formats, 'H.265')
  assert.equal(options.length, 1)
  assert.equal(options[0]!.format_id, 'H.265')
  assert.deepEqual(options[0]!.format_ids, ['AV1', 'H.265', 'H.264'])
  assert.equal(bilibiliQualityOptions(formats, 'audio')[0]!.format_id, 'H.264')
})

test('HDR, Dolby and high frame rate streams remain distinct from ordinary streams at the same resolution', () => {
  const options = bilibiliQualityOptions([
    { format_id: 'sdr', resolution: '1920x1080', label: '1920x1080 · 1080P 高清 · H.264 · 25 fps' },
    { format_id: '60fps', resolution: '1920x1080', label: '1920x1080 · 1080P 高清 · H.264 · 60 fps' },
    { format_id: 'hdr', resolution: '1920x1080', label: '1920x1080 · HDR 真彩 · H.265 · 25 fps · HDR10' },
    { format_id: 'dolby', resolution: '1920x1080', label: '1920x1080 · 杜比视界 · H.265 · 25 fps' },
    { format_id: 'old-audio', ext: 'm4a', label: 'M4A' },
  ])
  assert.deepEqual(options.map(item => [item.label, item.hdr]), [
    ['1080P 高清', ''], ['1080P 高清 60帧', ''], ['1080P', 'HDR10'], ['杜比视界', ''],
  ])
})

test('download refresh keeps metadata and exact selection despite duplicate labels and reordering', () => {
  const fresh: ParseResult = { title: '缺失信息的刷新结果', thumbnail: null, formats: [...current.formats].reverse() }
  const refreshed = refreshDownloadFormats(current, fresh, '720')
  assert.deepEqual(refreshed.result, { ...current, formats: fresh.formats })
  assert.equal(refreshed.selectedId, '720')
  assert.equal(current.formats[0]?.format_id, '360')
})

test('automatic download selection survives a refresh including an empty format list', () => {
  for (const formats of [current.formats, []]) {
    assert.equal(refreshDownloadFormats(current, { title: '', formats }, '').selectedId, '')
  }
})

test('saved and expired signed IDs map to the same quality without depending on list position', () => {
  const fresh = current.formats.map(item => ({ ...item, format_id: `fresh:${item.format_id}`, label: `新的 ${item.label}` })).reverse()
  for (const format_id of ['saved:1', 'old-signed-id']) {
    assert.equal(matchRefreshedFormat(fresh, { ...current.formats[1]!, format_id })?.format_id, 'fresh:720')
  }
})

test('matching excludes different containers, audio-only streams, resolutions and sniff kinds', () => {
  const selected = { ...current.formats[1]!, format_id: 'sniff:old', has_video: true }
  const wrong = [
    { ...selected, format_id: 'sniff:webm', ext: 'webm' },
    { ...selected, format_id: 'sniff:audio', has_video: false },
    { ...selected, format_id: 'sniff:360', resolution: '640x360' },
    { ...selected, format_id: 'sniffpair:pair' },
  ]
  assert.equal(matchRefreshedFormat(wrong, selected), null)
  assert.equal(matchRefreshedFormat([...wrong, { ...selected, format_id: 'sniff:new', ext: 'MP4' }], selected)?.format_id, 'sniff:new')
})

test('an unavailable or ambiguous explicit choice never silently downloads the first format', () => {
  const saved = { ...current, formats: [{ ...current.formats[1]!, format_id: 'saved:1' }] }
  for (const formats of [[current.formats[0]!], [
    { ...current.formats[1]!, format_id: 'one' }, { ...current.formats[1]!, format_id: 'two' },
  ]]) {
    assert.throws(() => refreshDownloadFormats(saved, { title: '', formats }, 'saved:1'), /原先选择的下载格式已失效/)
    assert.equal(saved.thumbnail, current.thumbnail)
    assert.equal(saved.formats[0]?.format_id, 'saved:1')
  }
})
