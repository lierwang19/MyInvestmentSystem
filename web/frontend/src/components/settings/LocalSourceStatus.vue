<template>
  <div class="settings-section">
    <h3>实际行情数据源</h3>
    <p v-if="error" role="alert">行情源状态暂时无法读取，请稍后刷新；当前来源尚未确认。</p>
    <template v-else-if="source">
      <template v-if="source.enabled">
        <p><el-tag :type="source.ready ? 'success' : 'warning'">{{ source.ready ? '本地行情已启用' : '本地行情暂不可用' }}</el-tag></p>
        <p>主通道：通达信官网下载；备用：通过校验的 Windows 客户端数据。</p>
        <p>数据日期：{{ source.as_of || '待确认' }}；备用数据：{{ source.backup_ready ? '可用' : '尚无通过验收的数据' }}。</p>
        <p>K 线与历史低点使用盘后前复权数据；持仓现价、市值和盈亏优先使用实时行情，实时价缺失时以收盘价兜底。</p>
        <p v-if="!source.current_pb_enabled">PB、PE、全市场估值和评分入库仍沿用原数据流程；实时行情、港股及可转债保持各自来源。</p>
      </template>
      <p v-else>当前使用原行情数据源。</p>
      <p v-if="source.valuation_source === 'canonical_valuation'">A 股 PB/PE 与选股估值输入统一采用正式库中已验收的通达信行情、财务和股本；其他来源仅用于提示差异。市场整体估值继续显示已验收的历史汇总，风险数据缺失时评分暂停。</p>
      <p v-else-if="source.current_pb_enabled">A 股持仓及自选股当前 PB 使用最新已披露财务数据和当前价格；持仓评分及目标仓位同步重算。PE、全市场估值和评分入库仍沿用原流程。</p>
    </template>
    <p v-else>正在读取行情源状态…</p>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import api from '../../api'

interface SourceStatus {
  enabled: boolean
  ready?: boolean
  as_of?: string
  backup_ready?: boolean
  current_pb_enabled?: boolean
  valuation_source?: string
}
const source = ref<SourceStatus | null>(null)
const error = ref(false)
onMounted(async () => {
  try {
    const response = await api.get<{ status: string; data: SourceStatus }>('/api/market/source-status')
    if (response.data.status !== 'success' || typeof response.data.data?.enabled !== 'boolean') throw new Error('Unconfirmed source')
    source.value = response.data.data
  } catch {
    error.value = true
  }
})
</script>
