import { beforeEach, describe, expect, it, vi } from 'vitest'

// 注意：不能在文件顶部静态 import './api'——那会在 const 初始化前触发 element-plus
// mock 工厂（TDZ）。统一通过 beforeEach 的动态 import 拿最新模块实例。
let userMessage: (error: unknown, fallback?: string) => string

let requestInterceptor: ((config: any) => any) | undefined
let responseErrorInterceptor: ((error: any) => Promise<never>) | undefined
const mockRequest = vi.fn()
const mockMessageInfo = vi.fn()
const mockMessageWarning = vi.fn()
const mockMessageError = vi.fn()

vi.mock('axios', () => {
    const create = vi.fn(() => ({
        interceptors: {
            request: {
                use: (fn: (config: any) => any) => {
                    requestInterceptor = fn
                },
            },
            response: {
                use: (_ok: unknown, err: (error: any) => Promise<never>) => {
                    responseErrorInterceptor = err
                },
            },
        },
        request: mockRequest,
    }))

    return {
        default: { create },
        create,
    }
})

vi.mock('element-plus', () => ({
    ElMessage: {
        info: mockMessageInfo,
        warning: mockMessageWarning,
        error: mockMessageError,
    },
}))

describe('admin token interceptor', () => {
    beforeEach(async () => {
        vi.resetModules()
        window.localStorage.clear()
        window.sessionStorage.clear()
        mockRequest.mockReset()
        mockMessageInfo.mockReset()
        mockMessageWarning.mockReset()
        mockMessageError.mockReset()
        requestInterceptor = undefined
        responseErrorInterceptor = undefined
        const mod = await import('./api')
        userMessage = mod.userMessage
    })

    it('attaches admin token from localStorage', () => {
        window.localStorage.setItem('invest-admin-token', 'persisted-token')

        const config = requestInterceptor?.({ headers: {} })
        expect(config.headers['X-Admin-Token']).toBe('persisted-token')
    })

    it('cancelling token prompt aborts the write request explicitly', async () => {
        vi.spyOn(window, 'prompt').mockReturnValue(null)

        await expect(responseErrorInterceptor?.({
            response: { status: 401, data: { detail: '需要管理员令牌' } },
            config: { headers: {} },
        })).rejects.toMatchObject({ code: 'ADMIN_TOKEN_INPUT_CANCELLED' })

        expect(mockRequest).not.toHaveBeenCalled()
        expect(mockMessageInfo).toHaveBeenCalledWith('已取消管理员令牌输入，本次写操作未执行')
    })

    it('migrates legacy session token into localStorage and retries once', async () => {
        window.sessionStorage.setItem('invest-admin-token', 'legacy-token')

        await responseErrorInterceptor?.({
            response: { status: 401, data: { detail: '需要管理员令牌' } },
            config: { headers: {} },
        })

        expect(window.localStorage.getItem('invest-admin-token')).toBe('legacy-token')
        expect(window.sessionStorage.getItem('invest-admin-token')).toBeNull()
        expect(mockRequest).toHaveBeenCalledWith(expect.objectContaining({
            _retryAdminToken: true,
            headers: expect.objectContaining({
                'X-Admin-Token': 'legacy-token',
            }),
        }))
    })

    it('clears the stale token when a retried request still gets 401', async () => {
        window.localStorage.setItem('invest-admin-token', 'stale-token')

        await expect(responseErrorInterceptor?.({
            response: { status: 401, data: { detail: '无效的管理员令牌' } },
            config: { headers: {}, _retryAdminToken: true },
        })).rejects.toBeDefined()

        expect(window.localStorage.getItem('invest-admin-token')).toBeNull()
        expect(mockMessageWarning).toHaveBeenCalledWith('缺少或无效的管理员令牌')
    })

    it('prompts for the admin token only once across concurrent 401 responses', async () => {
        const promptSpy = vi.spyOn(window, 'prompt').mockReturnValue('shared-token')

        const p1 = responseErrorInterceptor?.({
            response: { status: 401, data: { detail: '需要管理员令牌' } },
            config: { headers: {} },
        })
        const p2 = responseErrorInterceptor?.({
            response: { status: 401, data: { detail: '需要管理员令牌' } },
            config: { headers: {} },
        })
        await Promise.all([p1, p2])

        expect(promptSpy).toHaveBeenCalledTimes(1)
        expect(mockRequest).toHaveBeenCalledTimes(2)
        expect(window.localStorage.getItem('invest-admin-token')).toBe('shared-token')
    })

    it('skips interceptor toasts when silentErrorToast is set', async () => {
        await expect(responseErrorInterceptor?.({
            response: { status: 404, data: { detail: 'not found' } },
            config: { headers: {}, silentErrorToast: true },
        })).rejects.toBeDefined()
        expect(mockMessageWarning).not.toHaveBeenCalled()

        // 对照：不带 silentErrorToast 时仍应弹提示
        await expect(responseErrorInterceptor?.({
            response: { status: 404, data: { detail: 'not found' } },
            config: { headers: {} },
        })).rejects.toBeDefined()
        expect(mockMessageWarning).toHaveBeenCalledWith('未找到: not found')
    })

    it('shows interceptor toast from data.message when detail is absent', async () => {
        await expect(responseErrorInterceptor?.({
            response: { status: 400, data: { message: '持仓不足，无法卖出' } },
            config: { headers: {} },
        })).rejects.toBeDefined()
        expect(mockMessageWarning).toHaveBeenCalledWith('持仓不足，无法卖出')
    })

    it('userMessage falls back to response data.message for APIError payloads', () => {
        expect(userMessage({ response: { status: 409, data: { message: '该交易已被归档' } } }))
            .toBe('该交易已被归档')
        expect(userMessage({ response: { status: 400, data: { detail: '金额必须大于 0', message: 'ignored' } } }))
            .toBe('金额必须大于 0')
        expect(userMessage(new Error('network boom'))).toBe('network boom')
        expect(userMessage(null, '交易失败')).toBe('交易失败')
        expect(userMessage({ response: { status: 503, data: { message: 'db locked' } } }))
            .toBe('服务器出错，请稍后重试')
    })
})
