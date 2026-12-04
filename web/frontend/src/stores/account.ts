import { defineStore } from 'pinia'
import api from '../api'
import { ref, computed } from 'vue'
import { ElMessage } from 'element-plus'

interface Account {
    id: string
    name: string
    broker_id?: number
    broker_name?: string
    net_invested?: number
    total_assets?: number
    cash_balance?: number
    reserve_cash?: number
    effective_total_assets?: number
}

const ACCOUNT_STORAGE_KEY = 'invest-current-account-id'

function readSavedAccountId(): string {
    try {
        return localStorage.getItem(ACCOUNT_STORAGE_KEY) || ''
    } catch {
        return ''
    }
}

function saveAccountId(id: string) {
    try {
        if (id) localStorage.setItem(ACCOUNT_STORAGE_KEY, id)
        else localStorage.removeItem(ACCOUNT_STORAGE_KEY)
    } catch {
        // ignore storage errors
    }
}

export const useAccountStore = defineStore('account', () => {
    const accounts = ref<Account[]>([])
    const currentAccountId = ref<string>(readSavedAccountId())
    // 账户列表是否已完成首次加载（成功或失败都算完成）。
    // 用于区分「真的没有账户」与「首帧还在加载中」，避免刷新时误闪空态。
    const accountsLoaded = ref(false)
    let fetchSeq = 0

    const invalidateFetch = () => {
        fetchSeq += 1
    }

    const currentAccount = computed(() => {
        return accounts.value.find(a => a.id === currentAccountId.value)
    })

    const fetchAccounts = async () => {
        const seq = ++fetchSeq
        try {
            const res = await api.get('/api/accounts-db')
            if (seq !== fetchSeq) return
            if (res.data.status === 'success') {
                accounts.value = (res.data.data as Account[]).sort((a, b) =>
                    a.name.localeCompare(b.name, 'zh-CN', { sensitivity: 'base' })
                )
            } else {
                accounts.value = []
            }

            // 当前激活账户已被删除时回退到列表首个；未选择时优先恢复上次选中账户
            const candidate = currentAccountId.value || readSavedAccountId()
            const stillExists = accounts.value.some(a => a.id === candidate)
            if (stillExists) {
                currentAccountId.value = candidate
            } else {
                currentAccountId.value = accounts.value[0]?.id || ''
            }
            saveAccountId(currentAccountId.value)
        } catch (e) {
            if (seq === fetchSeq) console.error(e)
        } finally {
            if (seq === fetchSeq) accountsLoaded.value = true
        }
    }

    const switchAccount = (id: string) => {
        currentAccountId.value = id
        saveAccountId(id)
    }

    const createAccount = async (name: string, _capital?: number) => {
        try {
            const res = await api.post('/api/accounts-db', {
                name
            })
            if (res.data.status === 'success') {
                ElMessage.success('Account created')
                if (res.data.id) {
                    currentAccountId.value = res.data.id
                    saveAccountId(res.data.id)
                }
                invalidateFetch()
                await fetchAccounts() // Refresh list
            }
        } catch (e) {
            console.error(e)
            ElMessage.error('Failed to create account')
        }
    }

    return {
        accounts,
        accountsLoaded,
        currentAccountId,
        currentAccount,
        fetchAccounts,
        invalidateFetch,
        switchAccount,
        createAccount
    }
})
