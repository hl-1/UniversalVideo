import { api, jsonRequest } from '../../shared/api/client'
import { trackPayload, type MusicTrack } from './musicLibrary'
import type { DailyFeed } from './dailyFeed'
export type MusicContext = 'general' | 'focus' | 'commute' | 'exercise' | 'sleep' | 'work' | 'game' | 'relax' | 'love' | 'inspire'
export function sceneContext(scene?: string | null): MusicContext {
  return ({ 工作: 'work', 专注: 'focus', 睡眠: 'sleep', 游戏: 'game', 运动: 'exercise', 放松: 'relax', 情歌: 'love', 励志: 'inspire' } as Record<string, MusicContext>)[scene || ''] || 'general'
}
export async function setMusicFeedback(track: MusicTrack, reason: string, scope = 'recording', revoke = false, context: MusicContext = 'general') {
  if (!track.key) throw new Error('缺少歌曲标识，请刷新结果后重试。')
  let scopes = [scope]
  if (revoke && reason === 'dislike') {
    const state = await api<{ track_states: Array<{ scopes: string[] }> }>(`/api/music/discovery/feedback?track_keys=${track.key}`)
    scopes = state.track_states[0]?.scopes.length ? state.track_states[0].scopes : scopes
  }
  let result: { notice: string; feed?: DailyFeed } = { notice: '' }
  for (const activeScope of scopes) result = await api('/api/music/discovery/feedback', jsonRequest(revoke ? 'DELETE' : 'PUT', {
    track_key: track.key, track: trackPayload(track), reason, scope: activeScope, context,
  }))
  window.dispatchEvent(new Event('videodream-discovery-ready'))
  return result
}
export async function dislikedTracks(keys: string[]) {
  if (!keys.length) return new Set<string>()
  const result = await api<{ track_states: Array<{ track_key: string; disliked: boolean }> }>(`/api/music/discovery/feedback?track_keys=${keys.join(',')}`)
  return new Set(result.track_states.filter(t => t.disliked).map(t => t.track_key))
}
