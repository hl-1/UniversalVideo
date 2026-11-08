import assert from 'node:assert/strict'
import fs from 'node:fs'
import test from 'node:test'
import ts from 'typescript'
import * as vue from 'vue'

for (const oldFailure of [false, true]) test(`only the latest view snapshot controls saved status (old failure: ${oldFailure})`, async t => {
  const previous = globalThis.window
  globalThis.window = { clearTimeout() {}, setTimeout: () => 1 } as any
  t.after(() => { globalThis.window = previous })
  const requests: { payload: any; resolve: () => void; reject: (error: Error) => void }[] = []
  const noop = () => {}
  const generic = new Proxy({}, { get: () => noop })
  const stubs: Record<string, any> = {
    vue: { ...vue, watch: noop, onMounted: noop, onBeforeUnmount: noop },
    './useBilibiliSession': { useBilibiliSession: () => ({ bilibiliStatus: vue.ref({}) }) },
    './useBrowserSession': { useBrowserSession: () => generic },
    './useVideoSummary': { useVideoSummary: () => generic },
    './useVideoDownload': { useVideoDownload: () => generic },
    '../accounts/auth': { account: vue.ref(null) },
    '../../shared/api/client': { api: (_: string, options: any) => new Promise<void>((resolve, reject) => requests.push({ payload: JSON.parse(options.body), resolve, reject })) },
  }
  const source = fs.readFileSync(new URL('../src/features/video/useVideoWorkspace.ts', import.meta.url), 'utf8')
  const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText
  const module: any = {}
  new Function('require', 'exports', compiled)((id: string) => stubs[id] || generic, module)
  const workspace = module.useVideoWorkspace(noop, noop)
  workspace.activeRecordId.value = 'record'
  workspace.selectedFormat.value = '1080p'
  const oldSave = workspace.saveVideoView()
  await Promise.resolve()
  workspace.selectedFormat.value = '4k'
  workspace.scheduleVideoView()
  if (oldFailure) requests[0]!.reject(new Error('old request failed'))
  else requests[0]!.resolve()
  await oldSave
  assert.equal(workspace.viewSaveStatus.value, '保存中')
  const latestSave = workspace.saveVideoView()
  await Promise.resolve()
  assert.equal(requests[1]!.payload.selected_format, '4k')
  requests[1]!.resolve()
  await latestSave
  assert.equal(workspace.viewSaveStatus.value, '已保存')
})
