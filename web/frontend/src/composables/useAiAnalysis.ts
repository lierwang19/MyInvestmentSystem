import { getCurrentScope, onScopeDispose, ref } from 'vue'

/**
 * AI 风险分析 Composable
 * 通过 SSE 流式调用工作站 sglang，逐 token 输出分析结果。
 * 使用 fetch() + ReadableStream 手动解析 SSE（而非 EventSource，
 * 因为 EventSource 不支持自定义请求头且错误处理有限）。
 */
export function useAiAnalysis() {
  const aiAnalyzing = ref(false)
  const aiResult = ref('')
  const aiError = ref('')
  let abortController: AbortController | null = null
  let reqSeq = 0

  const runAiAnalysis = async (tsCode: string, name: string) => {
    // 中止上一次未完成的请求并递增请求序号，防止旧请求 finally 误清新品状态
    const seq = ++reqSeq
    abortController?.abort()
    const controller = new AbortController()
    abortController = controller

    aiAnalyzing.value = true
    aiResult.value = ''
    aiError.value = ''

    try {
      const apiBase = import.meta.env.VITE_API_BASE || ''
      const url = `${apiBase}/api/ai/analyze?ts_code=${encodeURIComponent(tsCode)}&name=${encodeURIComponent(name)}`
      const headers: Record<string, string> = {}
      const token = window.localStorage.getItem('invest-admin-token')
      if (token) headers['X-Admin-Token'] = token
      const resp = await fetch(url, { signal: controller.signal, headers })
      if (seq !== reqSeq) return

      if (!resp.ok) {
        const err = await resp.json().catch(() => ({ detail: resp.statusText }))
        if (seq !== reqSeq) return
        throw new Error(err.detail || `请求失败 (${resp.status})`)
      }

      const reader = resp.body!.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      let eventType = 'message'
      // 同一 SSE 事件内的多行 data: 以换行拼接（后端把 token 中的换行拆成多行 data:）
      let eventData: string[] = []

      const flushEvent = (): 'message' | 'done' | 'error' | 'empty' => {
        if (seq !== reqSeq) return 'done'
        if (eventData.length === 0 && eventType === 'message') return 'empty'
        const type = eventType
        const payload = eventData.join('\n')
        eventType = 'message'
        eventData = []
        if (type === 'done') return 'done'
        if (type === 'error') {
          aiError.value = payload.trim() || 'AI 分析流式调用失败'
          return 'error'
        }
        aiResult.value += payload
        return 'message'
      }

      const processLine = (rawLine: string): 'message' | 'done' | 'error' | 'empty' => {
        const line = rawLine.replace(/\r$/, '')
        if (line.startsWith(':')) return 'empty'
        if (line.startsWith('event:')) {
          eventType = line.slice(6).trim() || 'message'
          return 'empty'
        }
        if (line.startsWith('data:')) {
          eventData.push(line.startsWith('data: ') ? line.slice(6) : line.slice(5))
          return 'empty'
        }
        if (line === '') {
          return flushEvent()
        }
        return 'empty'
      }

      while (true) {
        const { done, value } = await reader.read()
        if (seq !== reqSeq) {
          reader.cancel().catch(() => {})
          return
        }
        if (done) break

        buffer += decoder.decode(value, { stream: true })
        // 按换行拆分，处理完整的 SSE 行
        const lines = buffer.split('\n')
        buffer = lines.pop() ?? '' // 最后一行可能不完整，留到下次

        for (const rawLine of lines) {
          const outcome = processLine(rawLine)
          if (outcome === 'done' || outcome === 'error') {
            reader.cancel().catch(() => {})
            return
          }
        }
      }

      buffer += decoder.decode()
      if (buffer) {
        processLine(buffer)
      }
      flushEvent()
    } catch (e: any) {
      if (seq !== reqSeq) return
      if (e?.name !== 'AbortError') {
        aiError.value = e?.message || 'AI 分析请求失败'
      }
    } finally {
      if (seq === reqSeq) {
        aiAnalyzing.value = false
      }
    }
  }

  const stopAnalysis = () => {
    reqSeq++
    abortController?.abort()
    abortController = null
    aiAnalyzing.value = false
  }

  // 组件/作用域销毁时自动中止未完成的 SSE 流，避免离开页面后后台继续推流
  // （getCurrentScope 判断兼容测试中非组件作用域直接调用的场景）
  if (getCurrentScope()) onScopeDispose(stopAnalysis)

  return { aiAnalyzing, aiResult, aiError, runAiAnalysis, stopAnalysis }
}
