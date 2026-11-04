import assert from 'node:assert/strict'
import test from 'node:test'
import { sceneCounts, sceneStatus, sceneLimitCompletion, sceneAdditionalMessage } from '../src/features/music/sceneDiagnostics.ts'

test('missing and invalid scene counts render as zero, including legacy empty objects', () => {
  assert.deepEqual(sceneCounts({}), { candidates: 0, analyzed: 0, evaluated: 0, qualified: 0 })
  assert.deepEqual(sceneCounts({ candidates: 12, analyzed: NaN, evaluated: -1 }), { candidates: 12, analyzed: 0, evaluated: 0, qualified: 0 })
})
test('source outcomes and terminal states have Chinese labels', () => {
  assert.equal(sceneStatus('empty'), '无结果')
  assert.equal(sceneStatus('rejected'), '已拒绝')
  assert.equal(sceneStatus('switching'), '切换来源')
  assert.equal(sceneStatus('limited'), '达到上限')
  assert.equal(sceneStatus('usage_pending'), '待核对用量')
  assert.equal(sceneStatus('unrecognized'), '执行记录')
})
test('historical local model limits show existing results while protocol failures retain errors', () => {
  const completion = { kind: 'limit', resource: 'tokens', message: '本次额度已用完' }
  assert.equal(sceneLimitCompletion({ completion }), completion)
  assert.equal(sceneLimitCompletion({ error: { code: 'MODEL_STOP', message: '模型输入或输出超出单次上限，已阻止调用' } })?.kind, 'limit')
  assert.equal(sceneLimitCompletion({ error: { code: 'MODEL_STOP', message: '模型协议异常' } }), null)
})
test('a cause already present in progress or notice is displayed once', () => {
  const cause = '模型字段 scene_scores.失恋：枚举值不受支持'
  assert.equal(sceneAdditionalMessage(cause, [`${cause}；已生成 1 首合格歌曲`]), '')
  assert.equal(sceneAdditionalMessage(cause, ['已结束生成', `${cause}；已保留结果`]), '')
  assert.equal(sceneAdditionalMessage(cause, ['正在处理']), cause)
  assert.equal(sceneAdditionalMessage(undefined, []), '')
  assert.equal(sceneAdditionalMessage(`${cause}；已保留结果`, [`${cause}；已生成 1 首`], cause), '已保留结果')
})
