import { afterEach, describe, expect, it, vi } from 'vitest'
import { displayPreviewNumber, localPreviewService, PreviewApiError } from './localPreview'

afterEach(() => vi.unstubAllGlobals())
describe('preview service contract', () => {
    it('distinguishes missing and zero', () => {
        expect(displayPreviewNumber(null)).toBe('—')
        expect(displayPreviewNumber(undefined)).toBe('—')
        expect(displayPreviewNumber(0)).toBe('0.00')
    })
    it('uses only same-origin preview GET with an explicit chart basis', async () => {
        const fetcher = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ status: 'success', data: [] }) })
        vi.stubGlobal('fetch', fetcher)
        await localPreviewService.kline('600000.SH', '20261027', 'qfq_affine')
        expect(fetcher.mock.calls[0]?.[0]).toBe('/preview/stocks/kline/600000.SH?as_of=20261027&price_basis=qfq_affine&days=30')
    })
    it('gives readable unavailable and unsupported-action errors', async () => {
        vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 503 }))
        await expect(localPreviewService.latest('600000.SH', '20261027')).rejects.toThrow('本地数据暂不可用')
        expect(new PreviewApiError(409).message).toContain('选择原价')
    })
    it('handles an HTML or malformed preview response without showing parser internals', async () => {
        vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => { throw new SyntaxError('internal parser text') } }))
        await expect(localPreviewService.latest('600000.SH', '20261027')).rejects.toThrow('预览服务返回格式异常')
    })
})
