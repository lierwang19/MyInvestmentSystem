import { describe, expect, it } from 'vitest'
import {
  useTriStateSort,
  compareNullableNumber,
  compareNullableText,
} from './useTriStateSort'

describe('useTriStateSort', () => {
  it('cycles asc -> desc -> default (null) on the same column', () => {
    const { sortKey, sortOrder, toggleSort, sortIcon, sortClass } = useTriStateSort<'a' | 'b'>()

    expect(sortKey.value).toBeNull()
    expect(sortOrder.value).toBeNull()
    expect(sortIcon('a')).toBe('')

    // 1st click: asc
    toggleSort('a')
    expect(sortKey.value).toBe('a')
    expect(sortOrder.value).toBe('asc')
    expect(sortIcon('a')).toBe('↑')
    expect(sortClass('a')).toEqual({ sorted: true, ascending: true, descending: false })

    // 2nd click: desc
    toggleSort('a')
    expect(sortKey.value).toBe('a')
    expect(sortOrder.value).toBe('desc')
    expect(sortIcon('a')).toBe('↓')
    expect(sortClass('a')).toEqual({ sorted: true, ascending: false, descending: true })

    // 3rd click: back to default
    toggleSort('a')
    expect(sortKey.value).toBeNull()
    expect(sortOrder.value).toBeNull()
    expect(sortIcon('a')).toBe('')
    expect(sortClass('a')).toEqual({ sorted: false, ascending: false, descending: false })
  })

  it('switches to asc when clicking a different column', () => {
    const { sortKey, sortOrder, toggleSort } = useTriStateSort<'a' | 'b'>()
    toggleSort('a')
    toggleSort('a') // desc
    toggleSort('b')
    expect(sortKey.value).toBe('b')
    expect(sortOrder.value).toBe('asc')
  })

  it('keeps null/empty values at the bottom for both asc and desc', () => {
    const nums = [3, null, 1, undefined, 2]
    expect([...nums].sort((a, b) => compareNullableNumber(a, b, 'asc'))).toEqual([1, 2, 3, null, undefined])
    expect([...nums].sort((a, b) => compareNullableNumber(a, b, 'desc'))).toEqual([3, 2, 1, null, undefined])

    const texts = ['银行', '', '半导体', null]
    const ascTexts = [...texts].sort((a, b) => compareNullableText(a, b, 'asc'))
    expect(ascTexts.slice(0, 2)).toEqual(['半导体', '银行'])
    expect(ascTexts.slice(2)).toEqual(['', null])
  })
})
