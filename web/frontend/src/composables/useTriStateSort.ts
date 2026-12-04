import { ref, type Ref } from 'vue'

export type TriSortOrder = 'asc' | 'desc' | null

export interface TriStateSort<K extends string = string> {
  sortKey: Ref<K | null>
  sortOrder: Ref<TriSortOrder>
  toggleSort: (key: K) => void
  resetSort: () => void
  sortIcon: (key: K) => '' | '↑' | '↓'
  sortClass: (key: K) => {
    ascending: boolean
    descending: boolean
    sorted: boolean
  }
}

/**
 * 全站统一三态循环排序：
 * - 第 1 次点击：升序（从低到高，↑）
 * - 第 2 次点击：降序（从高到低，↓）
 * - 第 3 次点击：恢复默认排序（null，无箭头）
 * - 切换至另一列：从该列升序开始
 */
export function useTriStateSort<K extends string = string>(
  initialKey: K | null = null,
  initialOrder: TriSortOrder = null,
): TriStateSort<K> {
  const sortKey = ref<K | null>(initialKey) as Ref<K | null>
  const sortOrder = ref<TriSortOrder>(initialKey ? (initialOrder ?? 'asc') : null)

  const toggleSort = (key: K) => {
    if (sortKey.value !== key) {
      sortKey.value = key
      sortOrder.value = 'asc'
      return
    }
    if (sortOrder.value === 'asc') {
      sortOrder.value = 'desc'
    } else if (sortOrder.value === 'desc') {
      sortKey.value = null
      sortOrder.value = null
    } else {
      sortOrder.value = 'asc'
    }
  }

  const resetSort = () => {
    sortKey.value = null
    sortOrder.value = null
  }

  const sortIcon = (key: K): '' | '↑' | '↓' => {
    if (sortKey.value !== key || !sortOrder.value) return ''
    return sortOrder.value === 'asc' ? '↑' : '↓'
  }

  const sortClass = (key: K) => {
    const active = sortKey.value === key && sortOrder.value !== null
    return {
      sorted: active,
      ascending: active && sortOrder.value === 'asc',
      descending: active && sortOrder.value === 'desc',
    }
  }

  return {
    sortKey,
    sortOrder,
    toggleSort,
    resetSort,
    sortIcon,
    sortClass,
  }
}

/** 通用数值比较（空值始终置底） */
export function compareNullableNumber(
  a: number | null | undefined,
  b: number | null | undefined,
  order: 'asc' | 'desc',
): number {
  const validA = a !== null && a !== undefined && !Number.isNaN(a)
  const validB = b !== null && b !== undefined && !Number.isNaN(b)
  if (!validA && !validB) return 0
  if (!validA) return 1
  if (!validB) return -1
  return order === 'asc' ? a - b : b - a
}

/** 通用中文文本比较（空值始终置底） */
export function compareNullableText(
  a: string | null | undefined,
  b: string | null | undefined,
  order: 'asc' | 'desc',
): number {
  const sa = (a ?? '').trim()
  const sb = (b ?? '').trim()
  if (!sa && !sb) return 0
  if (!sa) return 1
  if (!sb) return -1
  const cmp = sa.localeCompare(sb, 'zh-CN')
  return order === 'asc' ? cmp : -cmp
}
