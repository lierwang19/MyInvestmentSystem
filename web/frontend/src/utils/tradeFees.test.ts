import { describe, it, expect } from 'vitest'
import {
  DEFAULT_BROKER_RATES,
  normalizeBrokerRates,
  isExemptStampAndTransfer,
  estimateTradeFees,
} from './tradeFees'

describe('tradeFees', () => {
  it('preserves legitimate zero rates instead of falling back via ||', () => {
    const normalized = normalizeBrokerRates({
      commission_rate: 0,
      min_commission: 0,
      stamp_tax_rate: 0,
      transfer_fee_rate: 0,
    })
    expect(normalized).toEqual({
      commission_rate: 0,
      min_commission: 0,
      stamp_tax_rate: 0,
      transfer_fee_rate: 0,
    })

    const est = estimateTradeFees({
      tsCode: '600519.SH',
      transType: 'SELL',
      price: 100,
      amount: 100,
      rates: normalized,
    })
    expect(est.fee).toBe(0)
    expect(est.transferFee).toBe(0)
    expect(est.stampTax).toBe(0)
    expect(est.netTotal).toBe(10000)
  })

  it('includes transfer fee and stamp tax on normal A-share trades', () => {
    const buyEst = estimateTradeFees({
      tsCode: '600519.SH',
      transType: 'BUY',
      price: 100,
      amount: 1000,
      rates: DEFAULT_BROKER_RATES,
    })
    // total=100000; commission=max(30,5)=30; transfer=100000*0.00002=2 => fee=32
    expect(buyEst.totalAmt).toBe(100000)
    expect(buyEst.commission).toBe(30)
    expect(buyEst.transferFee).toBe(2)
    expect(buyEst.fee).toBe(32)
    expect(buyEst.stampTax).toBe(0)
    expect(buyEst.netTotal).toBe(100032)

    const sellEst = estimateTradeFees({
      tsCode: '000001.SZ',
      transType: 'SELL',
      price: 10,
      amount: 10000,
      rates: DEFAULT_BROKER_RATES,
    })
    // total=100000; fee=32; stamp=100 => netTotal=99868
    expect(sellEst.fee).toBe(32)
    expect(sellEst.stampTax).toBe(100)
    expect(sellEst.netTotal).toBe(99868)
  })

  it('exempts ETF, LOF, and convertible bonds from stamp tax and transfer fee', () => {
    for (const code of ['510300.SH', '588000.SH', '113050.SH', '159915.SZ', '127045.SZ']) {
      expect(isExemptStampAndTransfer(code)).toBe(true)
      const est = estimateTradeFees({
        tsCode: code,
        transType: 'SELL',
        price: 10,
        amount: 10000,
        rates: DEFAULT_BROKER_RATES,
      })
      expect(est.transferFee).toBe(0)
      expect(est.stampTax).toBe(0)
      expect(est.fee).toBe(30)
    }
    expect(isExemptStampAndTransfer('510300.HK')).toBe(false)
  })

  it('excludes transfer fee for HK stocks and applies fxRate', () => {
    const est = estimateTradeFees({
      tsCode: '00700.HK',
      transType: 'SELL',
      price: 400,
      amount: 100,
      fxRate: 0.92,
      rates: DEFAULT_BROKER_RATES,
    })
    // total=36800; commission=max(11.04, 5)=11.04; transfer=0; stamp=36.8
    expect(est.totalAmt).toBe(36800)
    expect(est.transferFee).toBe(0)
    expect(est.fee).toBe(11.04)
    expect(est.stampTax).toBe(36.8)
    expect(est.netTotal).toBe(36752.16)
  })

  it('matches Python IEEE 754 round(..., 2) exact half-cent behavior without tolerance drift', () => {
    // 1000 * 0.000025 in IEEE 754 is 0.02500000000000000139 -> Python round(..., 2) yields 0.03
    const pyUp = estimateTradeFees({
      tsCode: '600519.SH',
      transType: 'SELL',
      price: 10,
      amount: 100,
      rates: { commission_rate: 0.000025, min_commission: 0, stamp_tax_rate: 0, transfer_fee_rate: 0 },
    })
    expect(pyUp.commission).toBe(0.03)

    // 1000 * 0.000035 in IEEE 754 is 0.03499999999999999639 -> Python round(..., 2) yields 0.03
    const pyDown = estimateTradeFees({
      tsCode: '600519.SH',
      transType: 'SELL',
      price: 10,
      amount: 100,
      rates: { commission_rate: 0.000035, min_commission: 0, stamp_tax_rate: 0, transfer_fee_rate: 0 },
    })
    expect(pyDown.commission).toBe(0.03)

    // 1 * 0.035 in IEEE 754 is 0.03500000000000000333 -> Python round(..., 2) yields 0.04
    const pyExactUp = estimateTradeFees({
      tsCode: '600519.SH',
      transType: 'SELL',
      price: 1,
      amount: 1,
      rates: { commission_rate: 0.035, min_commission: 0, stamp_tax_rate: 0, transfer_fee_rate: 0 },
    })
    expect(pyExactUp.commission).toBe(0.04)

    // 1 * 0.045 in IEEE 754 is 0.04499999999999999833 -> Python round(..., 2) yields 0.04
    const pyExactDown = estimateTradeFees({
      tsCode: '600519.SH',
      transType: 'SELL',
      price: 1,
      amount: 1,
      rates: { commission_rate: 0.045, min_commission: 0, stamp_tax_rate: 0, transfer_fee_rate: 0 },
    })
    expect(pyExactDown.commission).toBe(0.04)
  })
})
