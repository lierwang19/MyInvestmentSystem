import { ElMessageBox } from 'element-plus'

const TRANS_TYPE_LABEL: Record<string, string> = {
  BUY: '买入',
  SELL: '卖出',
  DIVIDEND: '分红',
  SPLIT: '送股',
  RIGHTS: '配股',
  DIVIDEND_TAX: '红利税',
  TRANSFER_OUT: '转出',
}

export async function confirmDuplicateTransaction(detail: any): Promise<boolean> {
  const hits: any[] = Array.isArray(detail?.duplicates) ? detail.duplicates : []
  const lines = hits.map((d) => {
    const label = TRANS_TYPE_LABEL[d.trans_type] || d.trans_type
    const qty = Math.abs(Number(d.amount || 0))
    const price = Number(d.price || 0)
    const total = Number(d.total_amt || 0)
    const estTag = d.fee_source === 'estimated' ? ' [估]' : ''
    const rmk = d.remarks ? ` · 备注: ${d.remarks}` : ''
    return `• #${d.id} ${d.date} ${label} ${d.name || d.ts_code} ¥${price.toFixed(3)} × ${qty}股（金额 ¥${total.toFixed(2)}${estTag}${rmk}）`
  }).join('\n')

  try {
    await ElMessageBox.confirm(
      `系统内已存在相同日期、股票与数量/金额的记录：\n\n${lines || '（已存在相同记录）'}\n\n是否确认这是一笔独立的新交易并继续新增？`,
      '检测到可能重复记录',
      {
        type: 'warning',
        confirmButtonText: '确认是另一笔，继续新增',
        cancelButtonText: '取消',
        customClass: 'dup-confirm-box',
      }
    )
    return true
  } catch {
    return false
  }
}

export async function confirmDuplicateCapitalFlow(detail: any): Promise<boolean> {
  const hits: any[] = Array.isArray(detail?.duplicates) ? detail.duplicates : []
  const lines = hits.map((d) => {
    const label = d.flow_type === 'DEPOSIT' ? '转入(入金)' : d.flow_type === 'FEE' ? '账户费用' : '转出(出金)'
    const amt = Number(d.amount || 0).toFixed(2)
    const rmk = d.remarks ? ` · 备注: ${d.remarks}` : ''
    return `• #${d.id} ${d.date} ${label} ¥${amt}${rmk}`
  }).join('\n')

  try {
    await ElMessageBox.confirm(
      `系统内同日已存在相同方向与金额的资金流水：\n\n${lines || '（已存在相同流水）'}\n\n是否确认这是一笔独立的流水并继续新增？`,
      '检测到可能重复流水',
      {
        type: 'warning',
        confirmButtonText: '确认是另一笔，继续新增',
        cancelButtonText: '取消',
        customClass: 'dup-confirm-box',
      }
    )
    return true
  } catch {
    return false
  }
}
