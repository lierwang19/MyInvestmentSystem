/**
 * System management API service
 */
import api from '../api'

export const systemService = {
    // Market data refresh
    refreshMarketData: () => api.post('/api/system/refresh-market'),

    // ETL market
    triggerEtl: () => api.post('/api/system/etl-market'),

    // System status
    getStatus: () => api.get('/api/system/status'),

    // Scheduler config
    getSchedulerConfig: () => api.get('/api/system/scheduler-config'),
    updateSchedulerConfig: (data: Record<string, unknown>) => api.put('/api/system/scheduler-config', data),

    // Backup & Restore
    backup: () => api.get('/api/system/backup', { responseType: 'blob' }),
    restore: (file: File) => {
        const form = new FormData()
        form.append('file', file)
        return api.post('/api/system/restore', form)
    },

    // Data health
    getDataHealth: () => api.get('/api/system/data-health'),

    // Logs
    listLogs: (limit = 30) => api.get('/api/system/logs', { params: { limit } }),
    getLog: (filename: string, tail?: number) =>
        tail !== undefined
            ? api.get(`/api/system/logs/${filename}`, { params: { tail } })
            : api.get(`/api/system/logs/${filename}`),

    // Industry sync
    syncIndustry: () => api.post('/api/system/sync-industry'),
    pullWindowsIndustry: (autoSync = true) =>
        api.post('/api/system/pull-windows-industry', { auto_sync: autoSync }),
    getSyncIndustryStatus: (requestId?: string) =>
        api.get('/api/system/sync-industry/status', {
            params: requestId ? { request_id: requestId } : undefined,
        }),
    getInconStatus: () => api.get('/api/system/incon-status'),
    saveTdxClientDir: (clientDir: string) =>
        api.put('/api/system/tdx-client-dir', { client_dir: clientDir }),
    browseTdxClientDir: (initialDir = '') =>
        api.post('/api/system/tdx-client-dir/browse', { initial_dir: initialDir }, { timeout: 135000 }),
    getIndustrySyncReport: () => api.get('/api/system/industry-sync-report'),
    confirmUnknownIndustryCodes: (mappings: Array<{ code: string; name: string }>) =>
        api.post('/api/system/industry-unknown/confirm', { mappings }),

    // Industry mapping upload
    uploadIndustryMapping: (file: File, autoSync = true) => {
        const form = new FormData()
        form.append('file', file)
        return api.post('/api/system/upload-industry-mapping', form, {
            params: { auto_sync: autoSync },
        })
    },
}
