import { defineStore } from 'pinia'
import api from '../api'
import { ref, computed } from 'vue'
import { ElMessage } from 'element-plus'

export interface Account {
    id: string
    name: string
    broker_id?: number
    broker_name?: string
    net_invested?: number
    total_assets?: number
    cash_balance?: number
    reserve_cash?: number
    effective_total_assets?: number
    show_in_header?: boolean
    display_order?: number | null
}

function isShownInHeader(acc: Account): boolean {
    return acc.show_in_header !== false
}

export function sortAccountsList<T extends { name: string; display_order?: number | null }>(list: T[]): T[] {
    return [...list].sort((a, b) => {
        const aHas = typeof a.display_order === 'number' && Number.isFinite(a.display_order)
        const bHas = typeof b.display_order === 'number' && Number.isFinite(b.display_order)
        if (aHas && bHas && a.display_order !== b.display_order) {
            return (a.display_order as number) - (b.display_order as number)
        }
        if (aHas !== bHas) return aHas ? -1 : 1
        return a.name.localeCompare(b.name, 'zh-CN', { sensitivity: 'base' })
    })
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

    const headerAccounts = computed(() => {
        return accounts.value.filter(isShownInHeader)
    })

    const currentAccount = computed(() => {
        return accounts.value.find(a => a.id === currentAccountId.value)
    })

    const reconcileCurrentAccount = (prevAccounts: Account[], options?: { hiddenAccountId?: string }) => {
        // 1. 当前账户不存在（首帧无记忆或已被删除）时，优先选顶栏首个可见账户，全部隐藏时回退到全部列表首个。
        // 2. 当前账户仍存在但刚刚从「顶栏可见」切换为「隐藏」时，若顶栏仍有可见账户则自动切到首个可见账户。
        // 3. 若用户主动切入一个原本就隐藏的账户（如点击资金流水），普通数据刷新或隐藏其他账户应保留当前选择而不强行切走。
        const candidate = currentAccountId.value || readSavedAccountId()
        const visible = headerAccounts.value
        const candidateAcc = accounts.value.find(a => a.id === candidate)
        if (!candidateAcc) {
            currentAccountId.value = visible[0]?.id || accounts.value[0]?.id || ''
        } else if (!isShownInHeader(candidateAcc)) {
            const prevAcc = prevAccounts.find(a => a.id === candidate)
            const justHidden = options?.hiddenAccountId === candidate || (prevAcc !== undefined && isShownInHeader(prevAcc))
            if (justHidden && visible.length > 0) {
                currentAccountId.value = visible[0]?.id || candidate
            } else {
                currentAccountId.value = candidate
            }
        } else {
            currentAccountId.value = candidate
        }
        saveAccountId(currentAccountId.value)
    }

    const applyAccountsSnapshot = (list: Account[], options?: { hiddenAccountId?: string }) => {
        invalidateFetch()
        const prevAccounts = accounts.value
        accounts.value = sortAccountsList(list)
        accountsLoaded.value = true
        reconcileCurrentAccount(prevAccounts, options)
    }

    const fetchAccounts = async () => {
        const seq = ++fetchSeq
        try {
            const res = await api.get('/api/accounts-db')
            if (seq !== fetchSeq) return
            const prevAccounts = accounts.value
            if (res.data.status === 'success') {
                accounts.value = sortAccountsList(res.data.data as Account[])
            } else {
                accounts.value = []
            }
            reconcileCurrentAccount(prevAccounts)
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
        headerAccounts,
        accountsLoaded,
        currentAccountId,
        currentAccount,
        fetchAccounts,
        applyAccountsSnapshot,
        invalidateFetch,
        switchAccount,
        createAccount
    }
})
