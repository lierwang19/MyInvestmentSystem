import { afterEach, describe, expect, it, vi } from 'vitest'
import { useAiAnalysis } from './useAiAnalysis'

function mockStream(chunks: string[]) {
  const encoder = new TextEncoder()
  let i = 0
  const reader = {
    read: async () => (i < chunks.length
      ? { done: false, value: encoder.encode(chunks[i++]) }
      : { done: true, value: undefined }),
    cancel: async () => undefined,
  }
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, body: { getReader: () => reader } })))
}

describe('useAiAnalysis', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('joins multi-line data within one SSE event with newlines and handles done/CRLF', async () => {
    // 后端把含换行的 token 拆成多行 data:；chunk 边界故意切在行中间，并兼容 \r\n
    mockStream(['data: 1. 估值\r\n\r\ndata: ：低估\ndata: 2. 风', '险：无\n\nevent: done\ndata: \n\n'])
    const { aiResult, aiError, aiAnalyzing, runAiAnalysis } = useAiAnalysis()
    await runAiAnalysis('000001.SZ', '平安银行')
    expect(aiResult.value).toBe('1. 估值：低估\n2. 风险：无')
    expect(aiError.value).toBe('')
    expect(aiAnalyzing.value).toBe(false)
  })

  it('routes event: error payloads to aiError instead of appending into aiResult', async () => {
    mockStream(['data: 部分分析\n\nevent: error\ndata: LLM调用异常: refused\n\n'])
    const { aiResult, aiError, aiAnalyzing, runAiAnalysis } = useAiAnalysis()
    await runAiAnalysis('000001.SZ', '')
    expect(aiResult.value).toBe('部分分析')
    expect(aiError.value).toBe('LLM调用异常: refused')
    expect(aiAnalyzing.value).toBe(false)
  })

  it('does not let an aborted older request clear the newer request aiAnalyzing flag', async () => {
    const encoder = new TextEncoder()
    let resolveFirstAbort!: () => void
    const firstReaderCancelled = new Promise<void>((res) => { resolveFirstAbort = res })
    let releaseSecond!: () => void
    const secondDone = new Promise<void>((res) => { releaseSecond = res })

    let callCount = 0
    vi.stubGlobal('fetch', vi.fn((_url: string, init?: RequestInit) => {
      callCount++
      const idx = callCount
      if (idx === 1) {
        return new Promise((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () => {
            // Delay rejecting slightly so second call is already running
            setTimeout(() => {
              resolveFirstAbort()
              const err = new Error('Aborted')
              err.name = 'AbortError'
              reject(err)
            }, 0)
          })
        })
      }
      const reader = {
        step: 0,
        async read() {
          if (this.step === 0) {
            this.step++
            await secondDone
            return { done: false, value: encoder.encode('data: 第二轮结果\n\n') }
          }
          return { done: true, value: undefined }
        },
        cancel: async () => undefined,
      }
      return Promise.resolve({ ok: true, body: { getReader: () => reader } })
    }))

    const { aiAnalyzing, aiResult, aiError, runAiAnalysis } = useAiAnalysis()
    const p1 = runAiAnalysis('000001.SZ', '平安银行')
    expect(aiAnalyzing.value).toBe(true)

    const p2 = runAiAnalysis('600519.SH', '贵州茅台')
    await firstReaderCancelled
    await p1

    // First request's finally must NOT clear second request's loading indicator
    expect(aiAnalyzing.value).toBe(true)
    expect(aiError.value).toBe('')

    releaseSecond()
    await p2
    expect(aiResult.value).toBe('第二轮结果')
    expect(aiAnalyzing.value).toBe(false)
  })

  it('stops delivering buffered SSE chunks after stopAnalysis()', async () => {
    const encoder = new TextEncoder()
    let deliverChunk!: (v: any) => void
    const reader = {
      read: () => new Promise((res) => { deliverChunk = res }),
      cancel: vi.fn(async () => undefined),
    }
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, body: { getReader: () => reader } })))

    const { aiAnalyzing, aiResult, runAiAnalysis, stopAnalysis } = useAiAnalysis()
    const p = runAiAnalysis('000001.SZ', '平安银行')
    await Promise.resolve()
    await Promise.resolve()

    stopAnalysis()
    expect(aiAnalyzing.value).toBe(false)

    deliverChunk({ done: false, value: encoder.encode('data: 过期分片\n\n') })
    await p
    expect(aiResult.value).toBe('')
  })
})
