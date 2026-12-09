/**
 * Unit tests for upgraded strategy, portfolio, and backtest frontend services.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'

vi.mock('../api', () => {
  const mockApi = {
    get: vi.fn().mockResolvedValue({ data: { status: 'success' } }),
    post: vi.fn().mockResolvedValue({ data: { status: 'success' } }),
    put: vi.fn().mockResolvedValue({ data: { status: 'success' } }),
    patch: vi.fn().mockResolvedValue({ data: { status: 'success' } }),
    delete: vi.fn().mockResolvedValue({ data: { status: 'success' } }),
  }
  return { default: mockApi }
})

import api from '../api'
import { strategyService } from './strategy'
import { portfolioService } from './portfolio'
import { backtestService } from './backtest'

describe('strategyService', () => {
  beforeEach(() => vi.clearAllMocks())

  it('supports structured updateConfig with expected_hash', async () => {
    const payload = { config: {} as any, expected_hash: 'abc123' }
    await strategyService.updateConfig('dashu_v1', payload)
    expect(api.put).toHaveBeenCalledWith('/api/strategy/dashu_v1/config', payload)
  })

  it('supports legacy raw yaml updateConfig', async () => {
    await strategyService.updateConfig('dashu_v1', 'buy_rules: {}')
    expect(api.put).toHaveBeenCalledWith('/api/strategy/dashu_v1/config', { config_yaml: 'buy_rules: {}' })
  })

  it('calls clone, preview, rollback and decision status endpoints', async () => {
    await strategyService.cloneStrategy({ source_id: 'dashu_v1', new_id: 'dashu_v2', name: '稳健版' })
    expect(api.post).toHaveBeenCalledWith('/api/strategy/clone', { source_id: 'dashu_v1', new_id: 'dashu_v2', name: '稳健版' })

    await strategyService.rollbackConfig('dashu_v1', 'backup', 'hash-v1')
    expect(api.post).toHaveBeenCalledWith('/api/strategy/dashu_v1/rollback', {
      mode: 'backup',
      expected_hash: 'hash-v1',
    })

    await strategyService.updateDecisionStatus(42, 'executed')
    expect(api.patch).toHaveBeenCalledWith('/api/strategy/decisions/42', { status: 'executed' })
  })
})

describe('portfolioService', () => {
  beforeEach(() => vi.clearAllMocks())

  it('fetches defaults with account_id and generates plan', async () => {
    await portfolioService.getDefaults('acc1')
    expect(api.get).toHaveBeenCalledWith('/api/portfolio/defaults?account_id=acc1')

    await portfolioService.generate({ capital: 500000, industry_cap: 0.03, account_id: 'acc1', rank_by: 'score' })
    expect(api.post).toHaveBeenCalledWith('/api/portfolio/generate', {
      capital: 500000,
      industry_cap: 0.03,
      account_id: 'acc1',
      rank_by: 'score',
    })
  })
})

describe('backtestService', () => {
  beforeEach(() => vi.clearAllMocks())

  it('calls data-range, async run, status, positions, attribution, cancel', async () => {
    await backtestService.getDataRange()
    expect(api.get).toHaveBeenCalledWith('/api/backtest/data-range')

    await backtestService.runBacktest({
      strategy_id: 'dashu_v1',
      start_date: '2024-01-01',
      end_date: '2025-01-01',
      init_cash: 1000000,
      async_mode: true,
    })
    expect(api.post).toHaveBeenCalledWith(
      '/api/backtest/run',
      expect.objectContaining({ async_mode: true }),
      { timeout: 30000 },
    )

    await backtestService.getStatus(9)
    expect(api.get).toHaveBeenCalledWith('/api/backtest/9/status')

    await backtestService.getPositions(9, '2025-01-31')
    expect(api.get).toHaveBeenCalledWith('/api/backtest/9/positions?date=2025-01-31')

    await backtestService.getAttribution(9)
    expect(api.get).toHaveBeenCalledWith('/api/backtest/9/attribution')

    await backtestService.cancelBacktest(9)
    expect(api.post).toHaveBeenCalledWith('/api/backtest/9/cancel')
  })
})
