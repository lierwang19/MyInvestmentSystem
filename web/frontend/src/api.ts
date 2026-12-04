/**
 * Axios global configuration with base URL and error handling interceptors.
 * Import this configured instance instead of raw axios in all components.
 */
import axios from 'axios'
import { ElMessage } from 'element-plus'

const apiBase = import.meta.env.VITE_API_BASE || ''
const ADMIN_TOKEN_STORAGE_KEY = 'invest-admin-token'
const ADMIN_TOKEN_CANCELLED = 'ADMIN_TOKEN_INPUT_CANCELLED'
const adminTokenStorage = window.localStorage
const legacyAdminTokenStorage = window.sessionStorage

const api = axios.create({
    baseURL: apiBase,
    timeout: 30000, // 30s timeout
})

api.interceptors.request.use((config) => {
    const token = adminTokenStorage.getItem(ADMIN_TOKEN_STORAGE_KEY)
    if (token) {
        config.headers = config.headers || {}
        config.headers['X-Admin-Token'] = token
    }
    return config
})

// single-flight：同一页面并发多个 401 时只弹一次令牌输入框，其余请求共享结果
let pendingTokenPrompt: Promise<string | null> | null = null

function requestAdminToken(): Promise<string | null> {
    if (!pendingTokenPrompt) {
        pendingTokenPrompt = Promise.resolve()
            .then(() => window.prompt('请输入管理员令牌')?.trim() || null)
            .finally(() => { pendingTokenPrompt = null })
    }
    return pendingTokenPrompt
}

// ── Response Interceptor ──
api.interceptors.response.use(
    (response) => response,
    async (error) => {
        // 带令牌重试后仍 401：说明本地存的是无效脏令牌，立即清除避免后续请求反复撞墙
        if (error.response?.status === 401 && (error.config as any)?._retryAdminToken) {
            adminTokenStorage.removeItem(ADMIN_TOKEN_STORAGE_KEY)
        }
        if (error.response?.status === 401 && error.config && !error.config._retryAdminToken) {
            const legacyToken = legacyAdminTokenStorage.getItem(ADMIN_TOKEN_STORAGE_KEY)
            if (legacyToken) {
                adminTokenStorage.setItem(ADMIN_TOKEN_STORAGE_KEY, legacyToken)
                legacyAdminTokenStorage.removeItem(ADMIN_TOKEN_STORAGE_KEY)
                error.config._retryAdminToken = true
                error.config.headers = error.config.headers || {}
                error.config.headers['X-Admin-Token'] = legacyToken
                return api.request(error.config)
            }
            const trimmed = await requestAdminToken()
            if (trimmed) {
                adminTokenStorage.setItem(ADMIN_TOKEN_STORAGE_KEY, trimmed)
                error.config._retryAdminToken = true
                error.config.headers = error.config.headers || {}
                error.config.headers['X-Admin-Token'] = trimmed
                return api.request(error.config)
            }
            ElMessage.info('已取消管理员令牌输入，本次写操作未执行')
            return Promise.reject(Object.assign(new Error('管理员令牌输入已取消'), {
                code: ADMIN_TOKEN_CANCELLED,
                response: error.response,
            }))
        }
        if (error.code === ADMIN_TOKEN_CANCELLED) {
            return Promise.reject(error)
        }
        // silentErrorToast：调用方自行处理错误提示时跳过拦截器弹窗（如首次读取未配置的键返回 404）
        const silent = (error.config as any)?.silentErrorToast === true
        if (error.response) {
            const status = error.response.status
            const detail = error.response.data?.detail || error.response.data?.message || error.message

            if (status === 500) {
                // Hide raw DB/schema details from users — log to console for debugging
                console.error('[API 500]', detail)
                if (!silent) ElMessage.error('服务器出错，请稍后重试')
            } else if (status === 404) {
                if (!silent) ElMessage.warning(`未找到: ${detail}`)
            } else if (status === 401) {
                if (!silent) ElMessage.warning('缺少或无效的管理员令牌')
            } else if (status >= 400) {
                if (!silent) ElMessage.warning(detail)
            }
        } else if (error.code === 'ECONNABORTED') {
            if (!silent) ElMessage.error('请求超时，请检查网络连接')
        } else {
            if (!silent) ElMessage.error('网络连接失败')
        }
        return Promise.reject(error)
    }
)

/**
 * Returns a user-friendly error message from a caught axios error.
 * 5xx (server error): generic message — never expose raw DB/schema details.
 * 4xx (client error): return detail — it's usually meaningful validation feedback.
 * Network error: generic message.
 */
export function userMessage(error: unknown, fallback = '操作失败'): string {
    const e = error as any
    if (e?.response?.status >= 500) return '服务器出错，请稍后重试'
    // detail 优先；后端 APIError 走统一响应格式时中文提示在 message 里
    return e?.response?.data?.detail || e?.response?.data?.message || e?.message || fallback
}

export default api
