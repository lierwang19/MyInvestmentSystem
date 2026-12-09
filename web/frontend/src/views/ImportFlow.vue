<template>
  <div class="if-page">
    <!-- ── 顶部：账户对账单水位线 ── -->
    <section class="if-card watermark-card">
      <div class="wm-head">
        <div class="wm-title-group">
          <span class="wm-title">账户对账单水位线</span>
          <span v-if="currentAccount" class="account-badge">
            <span class="account-dot"></span>
            {{ currentAccount.name }}
            <span v-if="currentAccount.broker_name" class="wm-broker-tag">{{ currentAccount.broker_name }}</span>
          </span>
          <span v-else class="account-badge account-badge--warn">请在顶部选择账户</span>
        </div>

        <div class="wm-toggles">
          <button
            type="button"
            class="wm-toggle-btn"
            :class="{ 'is-active': showRecentEntries }"
            :disabled="!currentAccountId"
            @click="toggleRecentEntries"
          >
            最近混合对账单 ({{ watermark?.recent_entries?.length || 0 }})
          </button>
          <button
            type="button"
            class="wm-toggle-btn"
            :class="{ 'is-active': showAllProgress }"
            @click="toggleAllProgress"
          >
            全账户进度一览 ({{ allWatermarks.length }})
          </button>
        </div>
      </div>

      <div v-if="currentAccountId" class="wm-kpi-grid" v-loading="watermarkLoading">
        <div class="wm-kpi">
          <span class="wm-kpi-lbl">最近交易（买/卖）</span>
          <span class="wm-kpi-val">{{ watermark?.latest_trade?.date || '暂无' }}<small v-if="watermark?.latest_trade?.time"> {{ watermark.latest_trade.time }}</small></span>
          <span class="wm-kpi-sub">{{ formatTradeSub(watermark?.latest_trade) }}</span>
        </div>
        <div class="wm-kpi">
          <span class="wm-kpi-lbl">最近分红 / 送配股</span>
          <span class="wm-kpi-val">{{ watermark?.latest_equity?.date || '暂无' }}</span>
          <span class="wm-kpi-sub">{{ formatEquitySub(watermark?.latest_equity) }}</span>
        </div>
        <div class="wm-kpi">
          <span class="wm-kpi-lbl">最近资金流水</span>
          <span class="wm-kpi-val">{{ watermark?.latest_capital_flow?.date || '暂无' }}</span>
          <span class="wm-kpi-sub">{{ formatFlowSub(watermark?.latest_capital_flow) }}</span>
        </div>
        <div class="wm-kpi">
          <span class="wm-kpi-lbl">待核销暂估交易</span>
          <span class="wm-kpi-val" :class="{ 'is-warn': (watermark?.estimated_count || 0) > 0 }">
            {{ watermark?.estimated_count || 0 }} 笔
            <span v-if="(watermark?.estimated_count || 0) > 0" class="fee-est-badge">估</span>
          </span>
          <span class="wm-kpi-sub">
            {{ (watermark?.estimated_count || 0) > 0 ? '导入券商流水将自动核销正式税费' : '当前账户税费已全部核销' }}
          </span>
        </div>
      </div>

      <!-- 最近混合对账单预览（按日期倒序，与手机券商对账单顺序一致） -->
      <div v-if="showRecentEntries && currentAccountId" class="wm-drawer">
        <div class="wm-drawer-head">
          <span>最近混合对账单（含交易与银证转账，按日期倒序）</span>
          <span class="wm-drawer-tip">打开券商 App 对账单可按此顺序核对补录起点</span>
        </div>
        <el-table
          v-if="watermark?.recent_entries?.length"
          :data="watermark.recent_entries"
          size="small"
          class="wm-table"
        >
          <el-table-column label="日期 / 时间" width="136">
            <template #default="{ row }">
              <span class="mono">{{ row.date }}</span>
              <span v-if="row.time" class="wm-time">{{ row.time }}</span>
            </template>
          </el-table-column>
          <el-table-column label="类型" width="84" align="center">
            <template #default="{ row }">
              <el-tag size="small" :type="entryTagType(row.type)">{{ entryLabel(row.type) }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="标的 / 说明" min-width="150">
            <template #default="{ row }">
              <span v-if="row.entry_kind === 'capital_flow'">{{ row.type === 'FEE' ? '账户费用' : `银证转账 · ${row.name}` }}</span>
              <span v-else>{{ row.name }} <span class="wm-code">{{ row.ts_code }}</span></span>
            </template>
          </el-table-column>
          <el-table-column label="价格 / 数量" width="140" align="right">
            <template #default="{ row }">
              <span v-if="row.entry_kind === 'capital_flow'" class="text-muted">—</span>
              <span v-else class="mono">{{ Number(row.price).toFixed(3) }} × {{ Math.abs(row.amount) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="金额" width="120" align="right">
            <template #default="{ row }">
              <span class="mono">¥{{ Number(row.total_amt || 0).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="税费" width="110" align="right">
            <template #default="{ row }">
              <span v-if="row.entry_kind === 'transaction' && (row.type === 'BUY' || row.type === 'SELL')" class="mono">
                ¥{{ (Number(row.fee || 0) + Number(row.stamp_tax || 0)).toFixed(2) }}
                <span v-if="row.fee_source === 'estimated'" class="fee-est-badge" title="暂估税费，待券商流水核销">估</span>
              </span>
              <span v-else class="text-muted">—</span>
            </template>
          </el-table-column>
          <el-table-column prop="remarks" label="备注" min-width="120" show-overflow-tooltip />
        </el-table>
        <div v-else class="wm-empty">暂无最近流水记录</div>
      </div>

      <!-- 全账户记账进度一览 -->
      <div v-if="showAllProgress" class="wm-drawer">
        <div class="wm-drawer-head">
          <span>全账户记账进度一览</span>
          <span class="wm-drawer-tip">点击任意账户行可直接切换并补账</span>
        </div>
        <el-table
          :data="allWatermarks"
          size="small"
          class="wm-table wm-table--clickable"
          @row-click="onSelectWatermarkAccount"
        >
          <el-table-column label="账户" min-width="120">
            <template #default="{ row }">
              <strong>{{ row.account_name }}</strong>
              <span v-if="row.account_id === currentAccountId" class="wm-cur-pill">当前</span>
            </template>
          </el-table-column>
          <el-table-column prop="broker_name" label="券商" width="100">
            <template #default="{ row }">{{ row.broker_name || '—' }}</template>
          </el-table-column>
          <el-table-column label="最近交易" width="120">
            <template #default="{ row }"><span class="mono">{{ row.latest_trade_date || '暂无' }}</span></template>
          </el-table-column>
          <el-table-column label="最近分红/送股" width="126">
            <template #default="{ row }"><span class="mono">{{ row.latest_equity_date || '暂无' }}</span></template>
          </el-table-column>
          <el-table-column label="最近资金流水" width="126">
            <template #default="{ row }"><span class="mono">{{ row.latest_flow_date || '暂无' }}</span></template>
          </el-table-column>
          <el-table-column label="待核销暂估" width="110" align="right">
            <template #default="{ row }">
              <span v-if="row.estimated_count > 0" class="wm-est-count">{{ row.estimated_count }} 笔 <span class="fee-est-badge">估</span></span>
              <span v-else class="text-muted">0</span>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </section>

    <!-- ── 主录入标签栏（按录入快捷程度排序） ── -->
    <div class="entry-tabs-bar">
      <div class="entry-seg" role="tablist">
        <button
          type="button"
          role="tab"
          class="entry-seg-btn"
          :class="{ 'is-active': activeMainTab === 'broker' }"
          @click="setMainTab('broker')"
        >
          1. 券商导入
          <span class="tab-badge">批量精确</span>
        </button>
        <button
          type="button"
          role="tab"
          class="entry-seg-btn"
          :class="{ 'is-active': activeMainTab === 'screenshot' }"
          @click="setMainTab('screenshot')"
        >
          2. 截图导入
          <span class="tab-badge">日常快捷</span>
        </button>
        <button
          type="button"
          role="tab"
          class="entry-seg-btn"
          :class="{ 'is-active': activeMainTab === 'manual' }"
          @click="setMainTab('manual')"
        >
          3. 手工录入
          <span class="tab-badge">单笔补录</span>
        </button>
      </div>
    </div>

    <!-- ══ Tab 1: 券商导入 ══ -->
    <div v-if="activeMainTab === 'broker'" class="if-grid">
      <!-- ── Left: Import Workbench ── -->
      <section class="if-card if-workbench">
        <div class="workbench-head">
          <div class="target-account">
            <span class="target-label">导入目标账户</span>
            <span v-if="currentAccount" class="account-badge">
              <span class="account-dot"></span>
              {{ currentAccount.name }}
            </span>
            <span v-else class="account-badge account-badge--warn">请在顶部选择账户</span>
          </div>
          <span class="dedup-pill">自动跳过重复 · 1-对-1 核销「估」税费</span>
        </div>

        <!-- Step 1: Broker Cards -->
        <div class="form-section">
          <div class="section-head">
            <span class="step-tag">01</span>
            <span class="section-title">选择券商格式</span>
            <span v-if="currentAccount?.broker_name" class="section-hint">已按当前账户默认匹配「{{ currentAccount.broker_name }}」</span>
          </div>

          <div class="broker-grid">
            <button
              v-for="b in brokerOptions"
              :key="b.type_key"
              type="button"
              class="broker-card"
              :disabled="importing"
              :class="{ 'is-selected': importBroker === b.type_key }"
              @click="importBroker = b.type_key"
            >
              <div class="broker-card-top">
                <span class="broker-name">{{ b.name }}</span>
                <span class="broker-ext">{{ b.ext }}</span>
              </div>
              <p class="broker-desc">{{ b.desc }}</p>
              <span v-if="importBroker === b.type_key" class="broker-check" aria-hidden="true">✓</span>
            </button>
          </div>
        </div>

        <!-- Step 2: File Dropzone -->
        <div class="form-section">
          <div class="section-head">
            <span class="step-tag">02</span>
            <span class="section-title">上传交易流水文件</span>
            <span class="section-hint">{{ selectedBrokerAcceptHint }}</span>
          </div>

          <el-upload
            ref="uploadRef"
            class="if-dropzone"
            drag
            multiple
            :auto-upload="false"
            :disabled="importing"
            :limit="MAX_BATCH_FILES"
            :show-file-list="false"
            :accept="selectedBrokerAccept"
            :on-change="handleFileChange"
            :on-exceed="handleExceed"
            v-model:file-list="fileList"
          >
            <div v-if="importFiles.length === 0" class="dropzone-empty">
              <div class="dropzone-icon">
                <el-icon><UploadFilled /></el-icon>
              </div>
              <div class="dropzone-title">将流水文件拖到此处，或 <span>点击选择文件（支持多选）</span></div>
              <div class="dropzone-sub">
                {{ selectedBrokerMeta ? `${selectedBrokerMeta.name}：${selectedBrokerMeta.desc}；多文件将自动按数据时间顺序录入` : '请先在上方选择对应券商，再上传一个或多个交割单/资金流水文件' }}
              </div>
            </div>

            <div v-else-if="importFiles.length === 1" class="dropzone-file" @click.stop>
              <div class="file-icon">
                <el-icon><Document /></el-icon>
              </div>
              <div class="file-meta">
                <div class="file-name" :title="importFiles[0]!.name">{{ importFiles[0]!.name }}</div>
                <div class="file-size">{{ formatFileSize(importFiles[0]!.size) }} · 已就绪（可继续拖入更多文件）</div>
              </div>
              <div class="file-actions">
                <button type="button" class="file-add-btn" title="继续添加文件" :disabled="importing" @click.stop="triggerAddFiles">
                  继续添加
                </button>
                <button type="button" class="file-clear-btn" title="移除文件" :disabled="importing" @click.stop="clearFiles">
                  移除
                </button>
              </div>
            </div>

            <div v-else class="dropzone-batch" @click.stop>
              <div class="batch-head">
                <div class="file-icon">
                  <el-icon><Document /></el-icon>
                </div>
                <div class="file-meta">
                  <div class="file-name">已选择 {{ importFiles.length }} 个文件（共 {{ formatFileSize(totalImportBytes) }}）</div>
                  <div class="file-size">导入时将自动解析并按文件内数据时间从早到晚依次录入</div>
                </div>
                <div class="file-actions">
                  <button type="button" class="file-add-btn" title="继续添加文件" :disabled="importing" @click.stop="triggerAddFiles">
                    继续添加
                  </button>
                  <button type="button" class="file-clear-btn" title="清空全部" :disabled="importing" @click.stop="clearFiles">
                    清空
                  </button>
                </div>
              </div>
              <div class="batch-list">
                <div v-for="(f, idx) in importFiles" :key="`${f.name}-${f.size}-${f.lastModified}`" class="batch-item">
                  <span class="batch-item-name" :title="f.name">{{ f.name }}</span>
                  <span class="batch-item-size">{{ formatFileSize(f.size) }}</span>
                  <button
                    type="button"
                    class="batch-item-del"
                    title="移除此文件"
                    :disabled="importing"
                    @click.stop="removeFileAt(idx)"
                  >
                    ×
                  </button>
                </div>
              </div>
            </div>
          </el-upload>
        </div>

        <!-- Action footer -->
        <div class="workbench-foot">
          <p class="foot-note">导入后将自动解析交易明细与资金流水，核销「估」暂估单并重算持仓与余额；多文件自动按时间顺序录入。</p>
          <el-button
            type="primary"
            size="large"
            class="import-submit-btn"
            :loading="importing"
            :disabled="!importBroker || importFiles.length === 0 || !currentAccountId"
            @click="doImport"
          >
            {{ importing ? (importFiles.length > 1 ? `正在按时间顺序导入 ${importFiles.length} 个文件…` : '正在解析导入…') : (importFiles.length > 1 ? `开始批量导入 (${importFiles.length} 个文件)` : '开始导入') }}
          </el-button>
        </div>
      </section>

      <!-- ── Right: Result & Activity Log ── -->
      <aside class="if-side">
        <div v-if="importResult" class="result-card" :class="'result-' + importResult.type">
          <div class="result-head">
            <span class="result-badge">{{ importResult.type === 'success' ? '✓' : '✕' }}</span>
            <div class="result-msg">{{ importResult.message }}</div>
          </div>

          <div v-if="importResult.reconciled > 0" class="reconcile-pill">
            已核销暂估交易 {{ importResult.reconciled }} 笔，税费补差 ¥{{ Number(importResult.reconciledFeeDelta || 0).toFixed(2) }}
          </div>

          <div
            v-if="importResult.repo && (importResult.repo.matched > 0 || importResult.repo.opened > 0 || importResult.repo.pending_buy > 0)"
            class="reconcile-pill"
          >
            逆回购<template v-if="importResult.repo.matched > 0">配对结算 {{ importResult.repo.matched }} 笔（净收益 ¥{{ Number(importResult.repo.net_profit || 0) >= 0 ? '+' : '' }}{{ Number(importResult.repo.net_profit || 0).toFixed(2) }}）</template><template v-if="importResult.repo.opened > 0">{{ importResult.repo.matched > 0 ? '，' : '' }}待到期 +{{ importResult.repo.opened }} 笔</template><template v-if="importResult.repo.pending_buy > 0">{{ (importResult.repo.matched > 0 || importResult.repo.opened > 0) ? '，' : '' }}待补买入 +{{ importResult.repo.pending_buy }} 笔</template>
          </div>

          <div v-if="importResult.warnings?.length" class="result-warns">
            <div class="warns-label">以下记录已跳过（{{ importResult.warnings.length }}）</div>
            <div class="warns-list">
              <div v-for="(w, i) in importResult.warnings" :key="i" class="warn-item">{{ w }}</div>
            </div>
          </div>

          <div v-if="importResult.attributionWarnings?.length" class="result-warns attribution-warns">
            <div class="warns-head-row">
              <div class="warns-label">以下分红/红利税已入账（现金已更新），周期归属待核对（{{ importResult.attributionWarnings.length }}）</div>
              <el-button
                v-if="!(importResult.skippedBondsCount > 0 || importResult.skippedSells?.length > 0)"
                size="small"
                type="warning"
                plain
                @click="downloadCheckFile"
              >下载核对文件</el-button>
            </div>
            <div class="attribution-hint">记录已正常入账并暂计入新仓成本，请勿重复补录；请前往交易记录在备注标注「股权登记日 YYYY-MM-DD」或 [CYCLE:CLOSED]/[CYCLE:ACTIVE]。</div>
            <div class="warns-list">
              <div v-for="(w, i) in importResult.attributionWarnings" :key="i" class="warn-item">{{ w }}</div>
            </div>
          </div>

          <div v-if="importResult.skippedBondsCount > 0 || importResult.skippedSells?.length > 0" class="manual-block">
            <div class="manual-text">
              <span v-if="importResult.skippedBondsCount > 0">{{ importResult.skippedBondsCount }} 条可转债认购无法自动归并；</span>
              <span v-if="importResult.skippedSells?.length > 0">{{ importResult.skippedSells.length }} 笔卖出无对应买入；</span>
              请下载核对文件后手动补录。
            </div>
            <el-button size="small" type="warning" @click="downloadCheckFile">下载核对文件</el-button>
          </div>
        </div>

        <!-- Terminal log card -->
        <section class="if-card terminal-card">
          <div class="terminal-bar">
            <div class="terminal-bar-left">
              <span class="terminal-dot" :class="{ 'is-live': importing }"></span>
              <span class="terminal-title">导入日志</span>
              <span v-if="importing" class="terminal-live">运行中</span>
            </div>
            <button
              v-if="logText"
              type="button"
              class="terminal-clear"
              @click="clearLogs"
            >清空</button>
          </div>
          <el-input
            v-model="logText"
            :rows="14"
            type="textarea"
            readonly
            class="terminal-input"
            placeholder="等待导入操作…&#10;每次导入的耗时、入库统计与异常提示都会记录在这里。"
            ref="logRef"
          />
        </section>
      </aside>
    </div>

    <!-- ══ Tab 2: 截图导入 ══ -->
    <section v-else-if="activeMainTab === 'screenshot'" class="if-card if-panel-shell">
      <ScreenshotImportPanel
        :inline="true"
        :show-cancel="false"
        :active="activeMainTab === 'screenshot'"
        :sync-store-on-account-switch="true"
        @success="onSubImportSuccess"
      />
    </section>

    <!-- ══ Tab 3: 手工录入（交易录入 + 资金流水录入） ══ -->
    <section v-else class="if-card if-panel-shell">
      <div class="manual-sub-bar">
        <div class="manual-sub-tabs">
          <button
            type="button"
            class="manual-sub-btn"
            :class="{ 'is-active': manualSubTab === 'trade' }"
            @click="manualSubTab = 'trade'"
          >
            交易录入（买卖 / 分红 / 送配股 / 扣税）
          </button>
          <button
            type="button"
            class="manual-sub-btn"
            :class="{ 'is-active': manualSubTab === 'capital' }"
            @click="manualSubTab = 'capital'"
          >
            资金流水录入（银证转入 / 转出）
          </button>
        </div>
        <span class="manual-dedup-hint">提交时自动全库查重，若与已有记录重合会弹窗确认</span>
      </div>

      <div v-if="!currentAccountId" class="manual-no-account">
        <el-alert title="请先在顶部选择目标账户" type="warning" show-icon :closable="false" />
      </div>

      <!-- 子模块 A：交易录入 -->
      <div v-else-if="manualSubTab === 'trade'" class="manual-form-grid">
        <el-form label-width="96px" class="manual-form">
          <el-form-item label="交易类型">
            <el-radio-group v-model="tradeForm.trans_type">
              <el-radio-button value="BUY">买入</el-radio-button>
              <el-radio-button value="SELL">卖出</el-radio-button>
              <el-radio-button value="DIVIDEND">分红</el-radio-button>
              <el-radio-button value="SPLIT">送股/拆股</el-radio-button>
              <el-radio-button value="RIGHTS">配股</el-radio-button>
              <el-radio-button value="DIVIDEND_TAX">扣税</el-radio-button>
            </el-radio-group>
          </el-form-item>

          <el-form-item label="股票">
            <StockSearch
              :mode="tradeForm.trans_type === 'SELL' ? 'holdings' : 'market'"
              :holdings-list="accountHoldings"
              v-model="tradeSelectedStock"
              :placeholder="tradeForm.trans_type === 'SELL' ? '搜索当前持仓股票…' : '搜索股票代码 / 名称…'"
            />
          </el-form-item>

          <el-form-item
            v-if="tradeForm.trans_type !== 'SPLIT'"
            :label="tradePriceLabel"
          >
            <el-input-number
              v-model="tradeForm.price"
              :precision="tradeForm.trans_type === 'DIVIDEND' ? 4 : (tradeForm.trans_type === 'DIVIDEND_TAX' ? 2 : 3)"
              :step="tradeForm.trans_type === 'DIVIDEND' ? 0.01 : 0.1"
              :min="0"
              style="width: 100%"
            />
          </el-form-item>

          <el-form-item
            v-if="tradeForm.trans_type !== 'DIVIDEND_TAX'"
            :label="tradeAmountLabel"
          >
            <div class="qty-row">
              <el-input-number
                v-model="tradeForm.amount"
                :step="100"
                :min="tradeForm.trans_type === 'SPLIT' ? -1000000000 : 0"
                style="flex: 1"
              />
              <span v-if="manualSellExceeds" class="exceed-warning">超过持仓({{ tradeSelectedStock?.quantity || 0 }}股)</span>
            </div>
            <div v-if="tradeForm.trans_type === 'SELL' && (tradeSelectedStock?.quantity || 0) > 0" class="quick-ratios">
              <el-button size="small" @click="setManualSellRatio(0.25)">1/4仓</el-button>
              <el-button size="small" @click="setManualSellRatio(1/3)">1/3仓</el-button>
              <el-button size="small" @click="setManualSellRatio(0.5)">1/2仓</el-button>
              <el-button size="small" type="warning" @click="setManualSellRatio(1)">全仓</el-button>
            </div>
          </el-form-item>

          <el-form-item :label="tradeForm.trans_type === 'SPLIT' ? '登记日期' : '发生日期'">
            <el-date-picker v-model="tradeForm.date" value-format="YYYY-MM-DD" style="width: 100%" />
          </el-form-item>

          <el-form-item label="备注">
            <el-input v-model="tradeForm.remarks" placeholder="可选，如登记日/备注说明" />
          </el-form-item>

          <el-form-item>
            <el-button
              type="primary"
              :loading="manualTradeSubmitting"
              :disabled="!tradeSelectedStock || manualSellExceeds"
              @click="submitManualTrade"
            >
              确认录入交易
            </el-button>
            <el-button @click="resetManualTradeForm">重置</el-button>
          </el-form-item>
        </el-form>

        <div class="manual-preview-box">
          <div class="preview-title">入账预览</div>
          <template v-if="tradeForm.trans_type === 'BUY' || tradeForm.trans_type === 'SELL'">
            <div class="est-row">
              <span>成交金额{{ isManualHkdCounter ? ' (HKD)' : '' }}:</span>
              <span class="mono">{{ isManualHkdCounter ? 'HK$' : '¥' }}{{ (tradeForm.price * tradeForm.amount).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) }}</span>
            </div>
            <div v-if="isManualHkdCounter" class="est-note">
              港股通参考汇率 {{ manualFxRate.toFixed(4) }}，已折算人民币预估
            </div>
            <div class="est-row">
              <span>预估佣金(含过户费) <span class="fee-est-badge">估</span>:</span>
              <span class="mono">¥{{ manualEstFee.toFixed(2) }}</span>
            </div>
            <div v-if="tradeForm.trans_type === 'SELL'" class="est-row">
              <span>预估印花税{{ isManualExempt ? ' (免税)' : '' }} <span class="fee-est-badge">估</span>:</span>
              <span class="mono">¥{{ manualEstStampTax.toFixed(2) }}</span>
            </div>
            <div class="est-row est-total">
              <span>预估净额 (CNY):</span>
              <span class="mono">¥{{ manualEstTotal.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) }}</span>
            </div>
            <p class="est-footnote">手工买卖按当前券商费率暂估税费并标「估」，后续导入券商流水将自动核销替换为精确税费。</p>
          </template>
          <template v-else-if="tradeForm.trans_type === 'DIVIDEND'">
            <div class="est-row"><span>每股分红:</span><span class="mono">¥{{ Number(tradeForm.price || 0).toFixed(4) }}</span></div>
            <div class="est-row"><span>分红股数:</span><span class="mono">{{ tradeForm.amount }} 股</span></div>
            <div class="est-row est-total"><span>入账现金:</span><span class="mono">+¥{{ (Number(tradeForm.price || 0) * Number(tradeForm.amount || 0)).toFixed(2) }}</span></div>
          </template>
          <template v-else-if="tradeForm.trans_type === 'DIVIDEND_TAX'">
            <div class="est-row est-total"><span>扣税金额:</span><span class="mono">-¥{{ Number(tradeForm.price || 0).toFixed(2) }}</span></div>
            <p class="est-footnote">股息红利差异扣税记为现金支出，并计入对应持仓周期成本。</p>
          </template>
          <template v-else-if="tradeForm.trans_type === 'SPLIT'">
            <div class="est-row est-total"><span>股数变动:</span><span class="mono">{{ tradeForm.amount > 0 ? `+${tradeForm.amount}` : tradeForm.amount }} 股</span></div>
            <p class="est-footnote">正数为送股/拆股，负数为合股/缩股，总成本不变。</p>
          </template>
          <template v-else-if="tradeForm.trans_type === 'RIGHTS'">
            <div class="est-row est-total"><span>配股应付:</span><span class="mono">-¥{{ (Number(tradeForm.price || 0) * Number(tradeForm.amount || 0)).toFixed(2) }}</span></div>
          </template>
        </div>
      </div>

      <!-- 子模块 B：资金流水录入 -->
      <div v-else class="manual-form-grid">
        <el-form label-width="96px" class="manual-form">
          <el-form-item label="流水类型">
            <el-radio-group v-model="capitalForm.flow_type">
              <el-radio-button value="DEPOSIT">转入（银行转证券）</el-radio-button>
              <el-radio-button value="WITHDRAW">转出（证券转银行）</el-radio-button>
              <el-radio-button value="FEE">账户费用（组合费等）</el-radio-button>
            </el-radio-group>
          </el-form-item>

          <el-form-item label="金额 (¥)">
            <el-input-number v-model="capitalForm.amount" :min="0.01" :precision="2" :step="1000" style="width: 100%" />
          </el-form-item>

          <el-form-item label="发生日期">
            <el-date-picker v-model="capitalForm.date" type="date" value-format="YYYY-MM-DD" style="width: 100%" />
          </el-form-item>

          <el-form-item label="备注">
            <el-input v-model="capitalForm.remarks" placeholder="可选，如银行转证券" />
          </el-form-item>

          <el-form-item v-if="capitalForm.flow_type !== 'FEE' && (capitalForm.flow_type === 'WITHDRAW' || currentReserveCash > 0)" label="场外备用金">
            <el-checkbox v-model="capitalForm.sync_reserve_cash">
              {{ capitalForm.flow_type === 'DEPOSIT'
                ? `同步从场外备用金扣减（当前 ¥${fmtMoney(currentReserveCash)}）`
                : `同步计入场外备用金（当前 ¥${fmtMoney(currentReserveCash)}）` }}
            </el-checkbox>
          </el-form-item>

          <el-form-item>
            <el-button type="primary" :loading="capitalSubmitting" @click="submitManualCapitalFlow">
              确认录入流水
            </el-button>
          </el-form-item>
        </el-form>

        <div class="manual-preview-box">
          <div class="preview-title">账户资金概览</div>
          <div class="est-row"><span>当前可用现金:</span><span class="mono">¥{{ fmtMoney(currentAccount?.cash_balance || 0) }}</span></div>
          <div class="est-row"><span>当前场外备用金:</span><span class="mono">¥{{ fmtMoney(currentReserveCash) }}</span></div>
          <div class="est-row est-total">
            <span>录入后预计现金:</span>
            <span class="mono">
              ¥{{ fmtMoney(
                (currentAccount?.cash_balance || 0)
                + (capitalForm.flow_type === 'DEPOSIT' ? Number(capitalForm.amount || 0) : -Number(capitalForm.amount || 0))
              ) }}
            </span>
          </div>
          <p class="est-footnote">提交时自动与已有资金流水核对，同日同方向同金额会弹窗二次确认，防止重复加减现金。</p>
        </div>
      </div>
    </section>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, onMounted, nextTick, getCurrentInstance } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { UploadFilled, Document } from '@element-plus/icons-vue'
import api, { userMessage } from '../api'
import { useAccountStore } from '../stores/account'
import { storeToRefs } from 'pinia'
import { holdingsService, notifyHoldingsChanged } from '../services/holdings'
import ScreenshotImportPanel from '../components/ScreenshotImportPanel.vue'
import StockSearch from '../components/StockSearch.vue'
import { getShanghaiDateString } from '../utils/date'
import { confirmDuplicateTransaction, confirmDuplicateCapitalFlow } from '../utils/duplicateConfirm'

const LOG_CACHE_KEY = 'invest-import-logs'

const hasRouter = Boolean(getCurrentInstance()?.appContext.config.globalProperties.$router)
const route = hasRouter ? useRoute() : null
const router = hasRouter ? useRouter() : null

const store = useAccountStore()
const { currentAccountId, currentAccount } = storeToRefs(store)

// ── Top Tabs ──
type MainTab = 'broker' | 'screenshot' | 'manual'
type ManualSubTab = 'trade' | 'capital'

const initTab = (() => {
  const t = String(route?.query?.tab || '')
  return (t === 'broker' || t === 'screenshot' || t === 'manual') ? t : 'broker'
})()
const initSub = (() => {
  const s = String(route?.query?.sub || '')
  return (s === 'trade' || s === 'capital') ? s : 'trade'
})()

const activeMainTab = ref<MainTab>(initTab)
const manualSubTab = ref<ManualSubTab>(initSub)

const setMainTab = (tab: MainTab) => {
  activeMainTab.value = tab
  if (router) {
    router.replace({ query: { ...route?.query, tab } }).catch(() => {})
  }
}

watch(() => route?.query?.tab, (t) => {
  if (t === 'broker' || t === 'screenshot' || t === 'manual') {
    activeMainTab.value = t
  }
})
watch(() => route?.query?.sub, (s) => {
  if (s === 'trade' || s === 'capital') {
    manualSubTab.value = s
  }
})

// ── Watermarks & Mixed Ledger ──
const watermark = ref<any>(null)
const watermarkLoading = ref(false)
const allWatermarks = ref<any[]>([])
const showRecentEntries = ref(false)
const showAllProgress = ref(false)
let wmReqId = 0

const fmtMoney = (n: number) =>
  Number(n || 0).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })

const ENTRY_TYPE_LABELS: Record<string, string> = {
  BUY: '买入',
  SELL: '卖出',
  DIVIDEND: '分红',
  SPLIT: '送股',
  RIGHTS: '配股',
  DIVIDEND_TAX: '扣税',
  TRANSFER_OUT: '转出',
  DEPOSIT: '入金',
  WITHDRAW: '出金',
  FEE: '费用',
}

const entryLabel = (t?: string) => (t ? (ENTRY_TYPE_LABELS[t] || t) : '')
const entryTagType = (t?: string) => {
  if (t === 'BUY' || t === 'DEPOSIT') return 'success'
  if (t === 'SELL') return 'danger'
  if (t === 'WITHDRAW') return 'warning'
  if (t === 'DIVIDEND') return 'primary'
  return 'info'
}

const formatTradeSub = (tx: any) => {
  if (!tx) return '当前账户尚无买卖流水'
  return `${entryLabel(tx.trans_type)} ${tx.name || tx.ts_code} · ${Math.abs(Number(tx.amount || 0))}股 @ ¥${Number(tx.price || 0).toFixed(2)}`
}
const formatEquitySub = (tx: any) => {
  if (!tx) return '暂无分红/送配股/扣税记录'
  return `${entryLabel(tx.trans_type)} ${tx.name || tx.ts_code} · ¥${fmtMoney(tx.total_amt || 0)}`
}
const formatFlowSub = (cf: any) => {
  if (!cf) return '暂无银证转账记录'
  const label = cf.flow_type === 'DEPOSIT' ? '转入' : cf.flow_type === 'FEE' ? '费用' : '转出'
  return `${label} ¥${fmtMoney(cf.amount || 0)}`
}

const fetchWatermark = async () => {
  const aid = currentAccountId.value
  const reqId = ++wmReqId
  if (!aid) {
    watermark.value = null
    return
  }
  watermarkLoading.value = true
  try {
    const res = await api.get(`/api/accounts-db/${encodeURIComponent(aid)}/ledger-watermark`, { params: { limit: 10 } })
    if (reqId !== wmReqId || aid !== currentAccountId.value) return
    if (res.data?.status === 'success') {
      watermark.value = res.data
    }
  } catch {
    if (reqId === wmReqId) watermark.value = null
  } finally {
    if (reqId === wmReqId) watermarkLoading.value = false
  }
}

const fetchAllWatermarks = async () => {
  try {
    const res = await api.get('/api/accounts-db/ledger-watermarks')
    if (res.data?.status === 'success' && Array.isArray(res.data.data)) {
      allWatermarks.value = res.data.data
    }
  } catch { /* silent */ }
}

const toggleRecentEntries = () => {
  showRecentEntries.value = !showRecentEntries.value
  if (showRecentEntries.value && !watermark.value && currentAccountId.value) {
    fetchWatermark()
  }
}

const toggleAllProgress = () => {
  showAllProgress.value = !showAllProgress.value
  if (showAllProgress.value) {
    fetchAllWatermarks()
  }
}

const onSelectWatermarkAccount = (row: any) => {
  if (row?.account_id) {
    store.switchAccount(row.account_id)
  }
}

// ── Tab 1: Broker Flow Import ──
const MAX_BATCH_FILES = 300
const importing = ref(false)
const importBroker = ref('')
const importFiles = ref<File[]>([])
const importFile = computed(() => importFiles.value[0] || null)
const fileList = ref<any[]>([])
const uploadRef = ref<any>(null)
const importResult = ref<any>(null)
const logText = ref('')
const logRef = ref<any>(null)
const totalImportBytes = computed(() => importFiles.value.reduce((sum, f) => sum + (f.size || 0), 0))

const BROKER_META: Record<string, { type_key: string; ext: string; desc: string; accept: string; acceptHint: string }> = {
  '民生证券': {
    type_key: 'minsheng',
    ext: 'XLSX / CSV',
    desc: 'Excel（Sheet1，第2行为表头）或 CSV（首行表头，UTF-8 / GBK）',
    accept: '.xlsx,.csv',
    acceptHint: '支持 .xlsx / .csv',
  },
  '平安证券': {
    type_key: 'pingan',
    ext: 'XLSX / XLS / CSV',
    desc: '支持客户端导出流水（.xls / .xlsx / .csv，首行发生日期）及对账单（首行记账日期）',
    accept: '.xlsx,.xls,.csv',
    acceptHint: '支持 .xlsx / .xls / .csv',
  },
  '华林证券': {
    type_key: 'hualin',
    ext: 'XLS / CSV',
    desc: '支持电脑端导出交割单（.xls，含 A 股与港股通）及旧版 CSV（首行为表头，列名含空格）',
    accept: '.xls,.csv',
    acceptHint: '支持 .xls / .csv',
  },
}

const brokers = ref<{ id: number; name: string; type_key: string; commission_rate?: number; min_commission?: number; stamp_tax_rate?: number; transfer_fee_rate?: number }[]>([])

const brokerOptions = computed(() => {
  if (brokers.value.length > 0) {
    return brokers.value.map((b) => ({
      ...b,
      ext: BROKER_META[b.name]?.ext || 'XLSX / CSV',
      desc: BROKER_META[b.name]?.desc || '',
      accept: BROKER_META[b.name]?.accept || '.xlsx,.csv',
      acceptHint: BROKER_META[b.name]?.acceptHint || '支持 .xlsx / .csv',
    }))
  }
  return Object.entries(BROKER_META).map(([name, meta], idx) => ({
    id: idx + 1,
    name,
    ...meta,
  }))
})

const selectedBrokerMeta = computed(() =>
  brokerOptions.value.find((b) => b.type_key === importBroker.value) || null
)
const selectedBrokerAccept = computed(() => selectedBrokerMeta.value?.accept || '.xlsx,.csv')
const selectedBrokerAcceptHint = computed(() => selectedBrokerMeta.value?.acceptHint || '支持 .xlsx / .csv')

const fetchBrokers = async () => {
  try {
    const res = await api.get('/api/brokers')
    brokers.value = (res.data.data || [])
      .filter((b: any) => BROKER_META[b.name])
      .map((b: any) => ({
        id: b.id,
        name: b.name,
        type_key: BROKER_META[b.name]!.type_key,
        commission_rate: b.commission_rate,
        min_commission: b.min_commission,
        stamp_tax_rate: b.stamp_tax_rate,
        transfer_fee_rate: b.transfer_fee_rate,
      }))
  } catch { /* silent */ }
}

watch([currentAccount, brokerOptions], ([acct, opts]) => {
  const bName = acct?.broker_name
  const matched = opts.find((o) => o.name === bName)
  if (matched) {
    importBroker.value = matched.type_key
  }
}, { immediate: true })

const _fileKey = (f: File) => `${f.name}::${f.size}::${f.lastModified}`

const _syncFileList = () => {
  fileList.value = importFiles.value.map((raw) => ({ name: raw.name, size: raw.size, raw }))
}

const handleFileChange = (file: any) => {
  const raw: File | undefined = file?.raw
  if (!raw) return
  const existing = new Set(importFiles.value.map(_fileKey))
  if (!existing.has(_fileKey(raw))) {
    if (importFiles.value.length >= MAX_BATCH_FILES) {
      ElMessage.warning(`单次最多选择 ${MAX_BATCH_FILES} 个文件`)
      _syncFileList()
      return
    }
    importFiles.value = [...importFiles.value, raw]
  }
  _syncFileList()
}

const handleExceed = (files: File[]) => {
  if (!files?.length) return
  ElMessage.warning(`单次最多选择 ${MAX_BATCH_FILES} 个文件，超出部分已忽略`)
}

const removeFileAt = (index: number) => {
  importFiles.value = importFiles.value.filter((_, i) => i !== index)
  _syncFileList()
}

const triggerAddFiles = () => {
  if (importing.value) return
  const input = uploadRef.value?.$el?.querySelector('input[type="file"]') as HTMLInputElement | null
  input?.click()
}

const clearFiles = () => {
  importFiles.value = []
  fileList.value = []
  uploadRef.value?.clearFiles?.()
}
const clearFile = clearFiles

const formatFileSize = (bytes: number): string => {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

const appendLog = (msg: string) => {
  const line = `[${new Date().toLocaleTimeString()}] ${msg}`
  const lines = logText.value ? logText.value.split('\n') : []
  lines.push(line)
  if (lines.length > 200) lines.splice(0, lines.length - 200)
  logText.value = lines.join('\n')
  try { sessionStorage.setItem(LOG_CACHE_KEY, logText.value) } catch { /* ignore */ }
  nextTick(() => {
    const el = logRef.value?.$el?.querySelector('textarea')
    if (el) el.scrollTop = el.scrollHeight
  })
}

const clearLogs = () => {
  logText.value = ''
  try { sessionStorage.removeItem(LOG_CACHE_KEY) } catch { /* ignore */ }
}

const doImport = async () => {
  if (importing.value || !importBroker.value || importFiles.value.length === 0 || !currentAccountId.value) return
  const switchEpoch = accountSwitchEpoch
  const accountId = currentAccountId.value
  const accountName = currentAccount.value?.name || accountId
  const brokerType = importBroker.value
  const files = [...importFiles.value]
  const isBatch = files.length > 1
  importing.value = true
  importResult.value = null
  const form = new FormData()
  form.append('account_id', accountId)
  form.append('broker_type', brokerType)
  if (isBatch) {
    files.forEach((f) => form.append('files', f))
  } else {
    form.append('file', files[0]!)
  }
  try {
    const res = await api.post(isBatch ? '/api/import/flow/batch' : '/api/import/flow', form, {
      headers: { 'Content-Type': 'multipart/form-data' },
      timeout: isBatch ? 600000 : 300000,
    })
    const d = res.data
    const hasManual = (d.skipped_bonds_count ?? 0) > 0 || (d.skipped_sells?.length ?? 0) > 0
    const attributionWarnings: string[] = Array.isArray(d.attribution_warnings) ? d.attribution_warnings : []
    if (switchEpoch === accountSwitchEpoch && accountId === currentAccountId.value) importResult.value = {
      type: 'success',
      brokerType,
      message: d.message,
      warnings: d.warnings,
      skippedBondsCount: d.skipped_bonds_count ?? 0,
      skippedBondsCsv: d.skipped_bonds_csv ?? '',
      skippedSells: d.skipped_sells ?? [],
      attributionWarnings,
      reconciled: d.result?.reconciled ?? 0,
      reconciledFeeDelta: d.result?.reconciled_fee_delta ?? 0,
      repo: d.result?.repo ?? null,
    }
    if (isBatch && Array.isArray(d.ordered_files) && d.ordered_files.length > 0) {
      const dated = d.ordered_files.filter((x: any) => x.min_date)
      const rangeStr = dated.length > 0
        ? `（数据时间 ${dated[0].min_date} ~ ${dated[dated.length - 1].max_date || dated[dated.length - 1].min_date}）`
        : ''
      appendLog(`[${accountName}] 批量导入 ${d.ordered_files.length} 个文件完成${rangeStr}: ${d.message}`)
    } else {
      appendLog(`[${accountName}] 导入完成: ${d.message}`)
    }
    notifyHoldingsChanged(accountId)
    await store.fetchAccounts()
    fetchWatermark()
    fetchAllWatermarks()
    if (hasManual) {
      ElMessage.warning('存在需要手动补录的记录，请下载核对文件')
    } else if (attributionWarnings.length > 0) {
      ElMessage.warning('分红/红利税已入账，存在周期归属待核对提示（无需重复补录），请查看右侧明细')
    } else {
      ElMessage.success(d.message)
    }
  } catch (e: any) {
    const msg = e.response?.data?.detail || e.message
    if (switchEpoch === accountSwitchEpoch && accountId === currentAccountId.value) importResult.value = { type: 'error', message: `导入失败: ${msg}`, warnings: [], brokerType }
    appendLog(`[${accountName}] 导入失败: ${msg}`)
    ElMessage.error(typeof msg === 'string' ? msg.split('\n')[0] : '导入失败')
  } finally {
    importing.value = false
  }
}

const downloadCheckFile = () => {
  const res = importResult.value
  if (!res) return
  const lines: string[] = ['\uFEFF类型,说明']
  if (res.skippedBondsCsv) {
    const bondLines = res.skippedBondsCsv.replace(/^\uFEFF/, '').split('\n')
    bondLines.slice(1).forEach((row: string) => {
      if (row.trim()) lines.push(`可转债认购无法归并,${row}`)
    })
  }
  ;(res.skippedSells ?? []).forEach((msg: string) => {
    lines.push(`卖出无对应买入,${msg.replace(/,/g, '，')}`)
  })
  ;(res.attributionWarnings ?? []).forEach((msg: string) => {
    lines.push(`分红/红利税归属待核对(已入账勿重录),${msg.replace(/,/g, '，')}`)
  })
  const blob = new Blob([lines.join('\n')], { type: 'text/csv;charset=utf-8;' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  const d = new Date()
  const ts = `${d.getFullYear()}${String(d.getMonth() + 1).padStart(2, '0')}${String(d.getDate()).padStart(2, '0')}`
  a.download = `导入核对文件_${res.brokerType}_${ts}.csv`
  a.click()
  URL.revokeObjectURL(url)
}

const onSubImportSuccess = async (payload: { accountId: string }) => {
  notifyHoldingsChanged(payload.accountId)
  await store.fetchAccounts()
  fetchWatermark()
  fetchAllWatermarks()
}

// ── Tab 3: 手工录入（交易 + 资金流水） ──
const accountHoldings = ref<any[]>([])
const tradeSelectedStock = ref<any>(null)
const tradeForm = ref<{
  trans_type: 'BUY' | 'SELL' | 'DIVIDEND' | 'SPLIT' | 'RIGHTS' | 'DIVIDEND_TAX'
  price: number
  amount: number
  date: string
  remarks: string
}>({
  trans_type: 'BUY',
  price: 0,
  amount: 0,
  date: getShanghaiDateString(),
  remarks: '',
})
const manualTradeSubmitting = ref(false)
const manualFxRate = ref(0.92)

const EXEMPT_STAMP_TRANSFER_PREFIXES = [
  '110', '111', '113', '118', '123', '127', '128',
  '51', '52', '56', '58', '159', '16',
]
const round2 = (n: number): number => Math.round((Number(n) || 0) * 100) / 100

const currentBrokerRates = computed(() => {
  const b = brokers.value.find((item) => item.id === currentAccount.value?.broker_id)
  return {
    commission_rate: b?.commission_rate ?? 0.0003,
    min_commission: b?.min_commission ?? 5.0,
    stamp_tax_rate: b?.stamp_tax_rate ?? 0.001,
    transfer_fee_rate: b?.transfer_fee_rate ?? 0.00002,
  }
})

const isManualHkdCounter = computed(() => {
  const code = String(tradeSelectedStock.value?.ts_code || '').toUpperCase().trim()
  return code.endsWith('.HK') && !/^8\d{4}\.HK$/.test(code)
})
const isManualHkAny = computed(() =>
  String(tradeSelectedStock.value?.ts_code || '').toUpperCase().trim().endsWith('.HK')
)
const isManualExempt = computed(() => {
  const code = String(tradeSelectedStock.value?.ts_code || '').toUpperCase().trim()
  const [base = '', suffix = ''] = code.split('.')
  if (suffix !== 'SH' && suffix !== 'SZ') return false
  return base.length === 6 && EXEMPT_STAMP_TRANSFER_PREFIXES.some((p) => base.startsWith(p))
})

const tradePriceLabel = computed(() => {
  if (tradeForm.value.trans_type === 'RIGHTS') return '配股价格'
  if (tradeForm.value.trans_type === 'DIVIDEND') return '每股分红'
  if (tradeForm.value.trans_type === 'DIVIDEND_TAX') return '扣税金额'
  return '成交价格'
})

const tradeAmountLabel = computed(() => {
  const map: Record<string, string> = {
    SPLIT: '送股数量', RIGHTS: '配股数量', DIVIDEND: '分红股数', BUY: '成交数量', SELL: '成交数量',
  }
  return map[tradeForm.value.trans_type] || '成交数量'
})

const manualSellExceeds = computed(() => {
  if (tradeForm.value.trans_type !== 'SELL') return false
  const qty = Number(tradeSelectedStock.value?.quantity || 0)
  return Number(tradeForm.value.amount || 0) > qty
})

const manualTradeCnyAmt = computed(() =>
  round2(Number(tradeForm.value.price || 0) * Math.abs(Number(tradeForm.value.amount || 0)) * (isManualHkdCounter.value ? manualFxRate.value : 1.0))
)
const manualTransferFee = computed(() =>
  (isManualHkAny.value || isManualExempt.value)
    ? 0
    : manualTradeCnyAmt.value * currentBrokerRates.value.transfer_fee_rate
)
const manualEstFee = computed(() =>
  round2(
    Math.max(manualTradeCnyAmt.value * currentBrokerRates.value.commission_rate, currentBrokerRates.value.min_commission)
    + manualTransferFee.value
  )
)
const manualEstStampTax = computed(() =>
  (tradeForm.value.trans_type === 'SELL' && !isManualExempt.value)
    ? round2(manualTradeCnyAmt.value * currentBrokerRates.value.stamp_tax_rate)
    : 0
)
const manualEstTotal = computed(() =>
  tradeForm.value.trans_type === 'BUY'
    ? round2(manualTradeCnyAmt.value + manualEstFee.value)
    : round2(manualTradeCnyAmt.value - manualEstFee.value - manualEstStampTax.value)
)

const fetchHoldingsForManual = async () => {
  const aid = currentAccountId.value
  if (!aid) {
    accountHoldings.value = []
    return
  }
  try {
    const res = await holdingsService.analyzeHoldings(aid)
    if (aid === currentAccountId.value && Array.isArray(res?.data?.holdings)) {
      accountHoldings.value = res.data.holdings.filter((h: any) => Number(h.quantity || 0) > 0)
    }
  } catch {
    accountHoldings.value = []
  }
}

watch([() => activeMainTab.value, () => manualSubTab.value, currentAccountId], ([mTab, sTab, aid]) => {
  if (mTab === 'manual' && sTab === 'trade' && aid) {
    fetchHoldingsForManual()
  }
})

watch([isManualHkdCounter, () => tradeForm.value.date], async ([isHkd, dt]) => {
  if (!isHkd) {
    manualFxRate.value = 1.0
    return
  }
  try {
    const res = await api.get('/api/fx-rate', { params: dt ? { trade_date: dt } : {} })
    const r = Number(res.data?.rate)
    if (Number.isFinite(r) && r > 0.5 && r < 2.0) {
      manualFxRate.value = r
    }
  } catch { /* fallback */ }
})

watch(tradeSelectedStock, (stk) => {
  if (!stk) return
  if (tradeForm.value.trans_type === 'BUY' || tradeForm.value.trans_type === 'SELL') {
    tradeForm.value.price = Number(stk.price || 0)
  } else if (tradeForm.value.trans_type === 'DIVIDEND') {
    tradeForm.value.amount = Number(stk.quantity || 0)
  }
})

watch(() => tradeForm.value.trans_type, (tt) => {
  if (tt === 'SELL') {
    tradeSelectedStock.value = null
    tradeForm.value.amount = 0
  } else if (tt === 'DIVIDEND_TAX') {
    tradeForm.value.amount = 1
  }
})

const setManualSellRatio = (ratio: number) => {
  const held = Number(tradeSelectedStock.value?.quantity || 0)
  if (ratio >= 1) {
    tradeForm.value.amount = held
    return
  }
  const lots = Math.floor((held * ratio) / 100) * 100
  tradeForm.value.amount = lots > 0 ? lots : Math.min(held, 100)
}

const resetManualTradeForm = () => {
  tradeSelectedStock.value = null
  tradeForm.value = {
    trans_type: 'BUY',
    price: 0,
    amount: 0,
    date: getShanghaiDateString(),
    remarks: '',
  }
}

const MANUAL_TRADE_IDEM_PREFIX = 'invest-manual-trade-idem-v1:'
const MANUAL_CF_IDEM_PREFIX = 'invest-manual-cf-idem-v1:'
let accountSwitchEpoch = 0
const newManualReqId = (prefix = 'mf') => `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`

function readStoredReqId(key: string): string {
  try {
    return sessionStorage.getItem(key) || ''
  } catch {
    return ''
  }
}

function saveStoredReqId(key: string, reqId: string) {
  try {
    sessionStorage.setItem(key, reqId)
  } catch { /* ignore */ }
}

function clearStoredReqId(key: string) {
  try {
    sessionStorage.removeItem(key)
  } catch { /* ignore */ }
}

const submitManualTrade = async () => {
  if (manualTradeSubmitting.value || !currentAccountId.value || !tradeSelectedStock.value) return
  const accId = currentAccountId.value
  const switchEpoch = accountSwitchEpoch
  const accName = currentAccount.value?.name || accId
  const tt = tradeForm.value.trans_type
  const stockName = tradeSelectedStock.value.name
  const tsCode = String(tradeSelectedStock.value.ts_code || '').toUpperCase().trim()
  const amt = tt === 'SELL'
    ? -Math.abs(Number(tradeForm.value.amount || 0))
    : tt === 'DIVIDEND_TAX'
      ? 1
      : tt === 'SPLIT'
        ? Math.trunc(Number(tradeForm.value.amount || 0))
        : Math.abs(Number(tradeForm.value.amount || 0))

  const basePayload: Record<string, unknown> = {
    ts_code: tsCode,
    name: stockName,
    trans_type: tt,
    price: Number(tradeForm.value.price || 0),
    amount: amt,
    date: String(tradeForm.value.date || '').trim(),
    remarks: tradeForm.value.remarks || '',
  }
  if (isManualHkdCounter.value && ['BUY', 'SELL', 'RIGHTS'].includes(tt)) {
    basePayload.price_currency = 'HKD'
  }
  if (tt === 'BUY' && Number(tradeSelectedStock.value.pb || 0) > 0) {
    basePayload.buy_pb = Number(tradeSelectedStock.value.pb)
  }

  // 与后端 _transaction_request_hash 对齐完整请求快照，防止修改 remarks / buy_pb / 超过4位价格后误复用旧 client_request_id
  const intentKey = MANUAL_TRADE_IDEM_PREFIX + JSON.stringify({
    account_id: accId,
    ts_code: tsCode,
    name: stockName,
    trans_type: tt,
    price: Number(basePayload.price),
    amount: Math.trunc(amt),
    date: basePayload.date,
    remarks: basePayload.remarks,
    price_currency: basePayload.price_currency ?? null,
    buy_pb: basePayload.buy_pb ?? null,
  })
  const usedReqId = readStoredReqId(intentKey) || newManualReqId('mt')
  saveStoredReqId(intentKey, usedReqId)

  manualTradeSubmitting.value = true
  try {
    const res = await api.post(`/api/transactions/${encodeURIComponent(accId)}`, {
      ...basePayload,
      client_request_id: usedReqId,
    })
    clearStoredReqId(intentKey)
    ElMessage.success(`录入成功！资金变动: ¥${res.data.cash_change}`)
    appendLog(`[${accName}] 手工录入交易: ${entryLabel(tt)} ${stockName} (${tsCode})`)
    if (currentAccountId.value === accId) {
      resetManualTradeForm()
    }
    await onSubImportSuccess({ accountId: accId })
    if (currentAccountId.value === accId) {
      fetchHoldingsForManual()
    }
  } catch (e: any) {
    const status = e?.response?.status
    const detail = e?.response?.data?.detail
    if (status === 409 && detail?.code === 'DUPLICATE_TRANSACTION') {
      clearStoredReqId(intentKey)
      const ok = await confirmDuplicateTransaction(detail)
      if (!ok) return
      if (currentAccountId.value !== accId || accountSwitchEpoch !== switchEpoch) {
        ElMessage.warning('当前账户已切换，已取消重复交易录入')
        return
      }
      const freshReqId = newManualReqId('mt')
      saveStoredReqId(intentKey, freshReqId)
      try {
        const retryRes = await api.post(`/api/transactions/${encodeURIComponent(accId)}`, {
          ...basePayload,
          allow_duplicate: true,
          client_request_id: freshReqId,
        })
        clearStoredReqId(intentKey)
        ElMessage.success(`录入成功！资金变动: ¥${retryRes.data.cash_change}`)
        appendLog(`[${accName}] 手工录入交易(已确认重复): ${entryLabel(tt)} ${stockName} (${tsCode})`)
        if (currentAccountId.value === accId) {
          resetManualTradeForm()
        }
        await onSubImportSuccess({ accountId: accId })
        if (currentAccountId.value === accId) {
          fetchHoldingsForManual()
        }
      } catch (retryErr: any) {
        const retryStatus = retryErr?.response?.status
        if (retryStatus && retryStatus >= 400 && retryStatus < 500) {
          clearStoredReqId(intentKey)
        }
        ElMessage.error(userMessage(retryErr, '录入失败'))
      }
      return
    }
    if (!status || status >= 500) {
      saveStoredReqId(intentKey, usedReqId)
    } else if (status >= 400 && status < 500) {
      clearStoredReqId(intentKey)
    }
    ElMessage.error(userMessage(e, '录入失败'))
  } finally {
    manualTradeSubmitting.value = false
  }
}

// 子模块 B：资金流水录入
const currentReserveCash = computed(() => Math.max(0, Number(currentAccount.value?.reserve_cash || 0)))
const capitalForm = ref({
  flow_type: 'DEPOSIT' as 'DEPOSIT' | 'WITHDRAW' | 'FEE',
  amount: 10000,
  date: getShanghaiDateString(),
  remarks: '',
  sync_reserve_cash: false,
})
const capitalSubmitting = ref(false)

watch(
  [() => capitalForm.value.flow_type, currentAccountId, activeMainTab, manualSubTab],
  ([ft, _aid, mTab, sTab]) => {
    if (mTab === 'manual' && sTab === 'capital') {
      capitalForm.value.sync_reserve_cash = ft === 'DEPOSIT' && currentReserveCash.value > 0
    }
  },
  { immediate: true },
)

const resetCapitalForm = () => {
  capitalForm.value = {
    flow_type: 'DEPOSIT',
    amount: 10000,
    date: getShanghaiDateString(),
    remarks: '',
    sync_reserve_cash: currentReserveCash.value > 0,
  }
}

const submitManualCapitalFlow = async () => {
  if (capitalSubmitting.value || !currentAccountId.value) return
  const accId = currentAccountId.value
  const switchEpoch = accountSwitchEpoch
  const accName = currentAccount.value?.name || accId
  if (!capitalForm.value.amount || capitalForm.value.amount <= 0 || !capitalForm.value.date) {
    ElMessage.warning('请填写完整金额与日期')
    return
  }
  const baseFlowPayload = {
    flow_type: capitalForm.value.flow_type,
    amount: Number(capitalForm.value.amount),
    date: String(capitalForm.value.date || '').trim(),
    remarks: capitalForm.value.remarks || '',
    sync_reserve_cash: capitalForm.value.flow_type === 'FEE' ? false : Boolean(capitalForm.value.sync_reserve_cash),
  }
  const cfIntentKey = MANUAL_CF_IDEM_PREFIX + JSON.stringify({
    account_id: accId,
    flow_type: baseFlowPayload.flow_type,
    amount: Number(baseFlowPayload.amount),
    date: baseFlowPayload.date,
    sync_reserve_cash: baseFlowPayload.sync_reserve_cash,
    remarks: baseFlowPayload.remarks.trim(),
  })
  const usedReqId = readStoredReqId(cfIntentKey) || newManualReqId('mcf')
  saveStoredReqId(cfIntentKey, usedReqId)

  capitalSubmitting.value = true
  try {
    await api.post(`/api/accounts-db/${encodeURIComponent(accId)}/capital-flows`, {
      ...baseFlowPayload,
      client_request_id: usedReqId,
    })
    clearStoredReqId(cfIntentKey)
    ElMessage.success('资金流水录入成功')
    appendLog(`[${accName}] 手工录入资金流水: ${entryLabel(baseFlowPayload.flow_type)} ¥${baseFlowPayload.amount}`)
    if (currentAccountId.value === accId) {
      resetCapitalForm()
    }
    await onSubImportSuccess({ accountId: accId })
  } catch (e: any) {
    const status = e?.response?.status
    const detail = e?.response?.data?.detail
    if (status === 409 && detail?.code === 'DUPLICATE_CAPITAL_FLOW') {
      clearStoredReqId(cfIntentKey)
      const ok = await confirmDuplicateCapitalFlow(detail)
      if (!ok) return
      if (currentAccountId.value !== accId || accountSwitchEpoch !== switchEpoch) {
        ElMessage.warning('当前账户已切换，已取消重复资金流水录入')
        return
      }
      const freshReqId = newManualReqId('mcf')
      saveStoredReqId(cfIntentKey, freshReqId)
      try {
        await api.post(`/api/accounts-db/${encodeURIComponent(accId)}/capital-flows`, {
          ...baseFlowPayload,
          allow_duplicate: true,
          client_request_id: freshReqId,
        })
        clearStoredReqId(cfIntentKey)
        ElMessage.success('资金流水录入成功')
        appendLog(`[${accName}] 手工录入资金流水(已确认重复): ${entryLabel(baseFlowPayload.flow_type)} ¥${baseFlowPayload.amount}`)
        if (currentAccountId.value === accId) {
          resetCapitalForm()
        }
        await onSubImportSuccess({ accountId: accId })
      } catch (retryErr: any) {
        const retryStatus = retryErr?.response?.status
        if (retryStatus && retryStatus >= 400 && retryStatus < 500) {
          clearStoredReqId(cfIntentKey)
        }
        ElMessage.error(userMessage(retryErr, '录入失败'))
      }
      return
    }
    if (!status || status >= 500) {
      saveStoredReqId(cfIntentKey, usedReqId)
    } else if (status >= 400 && status < 500) {
      clearStoredReqId(cfIntentKey)
    }
    ElMessage.error(userMessage(e, '录入失败'))
  } finally {
    capitalSubmitting.value = false
  }
}

watch(currentAccountId, () => {
  accountSwitchEpoch++
  clearFile()
  importResult.value = null
  importBroker.value = ''
  resetManualTradeForm()
  resetCapitalForm()
  fetchWatermark()
  if (activeMainTab.value === 'manual' && manualSubTab.value === 'trade') {
    fetchHoldingsForManual()
  }
}, { flush: 'sync' })

onMounted(() => {
  try { logText.value = sessionStorage.getItem(LOG_CACHE_KEY) || '' } catch { /* ignore */ }
  fetchBrokers()
  fetchWatermark()
  fetchAllWatermarks()
})

defineExpose({
  activeMainTab,
  manualSubTab,
  importBroker,
  importFile,
  importFiles,
  importResult,
  logText,
  watermark,
  allWatermarks,
  brokers,
  tradeForm,
  tradeSelectedStock,
  capitalForm,
  isManualExempt,
  manualEstFee,
  manualEstStampTax,
  manualEstTotal,
  submitManualTrade,
  submitManualCapitalFlow,
  handleFileChange,
  handleExceed,
  clearFile,
  clearFiles,
  removeFileAt,
  doImport,
  downloadCheckFile,
})
</script>

<style scoped>
.if-page {
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.if-card {
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 14px;
  box-shadow: var(--glass-shadow);
  overflow: hidden;
}

/* ── Watermark Card ── */
.watermark-card {
  padding: 14px 18px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.wm-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
}

.wm-title-group {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.wm-title {
  font-size: 14px;
  font-weight: 700;
  color: var(--text-color);
}

.wm-broker-tag {
  font-weight: 500;
  opacity: 0.8;
  font-size: 11.5px;
}

.wm-toggles {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.wm-toggle-btn {
  padding: 5px 11px;
  border-radius: 999px;
  border: 1px solid var(--border-color);
  background: transparent;
  color: var(--text-secondary);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  font-family: inherit;
  transition: all 0.15s ease;
}

.wm-toggle-btn:hover:not(:disabled) {
  color: var(--text-color);
  border-color: var(--primary-color);
}

.wm-toggle-btn.is-active {
  background: var(--primary-glow);
  border-color: var(--primary-color);
  color: var(--primary-color);
  font-weight: 600;
}

.wm-kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}

.wm-kpi {
  padding: 10px 12px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.03);
  border: 1px solid var(--border-color);
  display: flex;
  flex-direction: column;
  gap: 3px;
}

[data-theme="light"] .wm-kpi {
  background: #f8fafc;
}

.wm-kpi-lbl {
  font-size: 11px;
  color: var(--text-muted);
}

.wm-kpi-val {
  font-size: 15px;
  font-weight: 700;
  color: var(--text-color);
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
}

.wm-kpi-val.is-warn {
  color: #d97706;
}

.wm-kpi-val small {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-secondary);
}

.wm-kpi-sub {
  font-size: 11.5px;
  color: var(--text-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.wm-drawer {
  border-top: 1px solid var(--border-color);
  padding-top: 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.wm-drawer-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}

.wm-drawer-tip {
  font-weight: 400;
  font-size: 11.5px;
  color: var(--text-muted);
}

.wm-table {
  width: 100%;
}

.wm-table--clickable :deep(.el-table__row) {
  cursor: pointer;
}

.wm-time {
  margin-left: 6px;
  font-size: 11px;
  color: var(--text-muted);
}

.wm-code {
  font-size: 11px;
  color: var(--text-muted);
  font-family: monospace;
  margin-left: 4px;
}

.wm-cur-pill {
  margin-left: 6px;
  font-size: 10.5px;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--primary-glow);
  color: var(--primary-color);
}

.wm-est-count {
  color: #d97706;
  font-weight: 600;
}

.wm-empty {
  font-size: 12px;
  color: var(--text-muted);
  padding: 8px 0;
}

/* ── Main Entry Tabs ── */
.entry-tabs-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.entry-seg {
  display: inline-flex;
  padding: 4px;
  border-radius: 12px;
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  gap: 4px;
}

.entry-seg-btn {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 8px 16px;
  border-radius: 9px;
  border: 0;
  background: transparent;
  color: var(--text-secondary);
  font-size: 13.5px;
  font-weight: 600;
  cursor: pointer;
  font-family: inherit;
  transition: all 0.16s ease;
}

.entry-seg-btn:hover {
  color: var(--text-color);
}

.entry-seg-btn.is-active {
  background: var(--primary-color);
  color: #fff;
}

.tab-badge {
  font-size: 10.5px;
  font-weight: 500;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(128, 128, 128, 0.16);
}

.entry-seg-btn.is-active .tab-badge {
  background: rgba(255, 255, 255, 0.22);
}

.if-panel-shell {
  padding: 20px 22px;
}

/* ── Manual Entry Sub-modules ── */
.manual-sub-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  padding-bottom: 14px;
  margin-bottom: 16px;
  border-bottom: 1px solid var(--border-color);
}

.manual-sub-tabs {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

.manual-sub-btn {
  padding: 6px 14px;
  border-radius: 8px;
  border: 1px solid var(--border-color);
  background: transparent;
  color: var(--text-secondary);
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  font-family: inherit;
}

.manual-sub-btn.is-active {
  background: var(--primary-glow);
  border-color: var(--primary-color);
  color: var(--primary-color);
}

.manual-dedup-hint {
  font-size: 12px;
  color: var(--text-muted);
}

.manual-no-account {
  padding: 12px 0;
}

.manual-form-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.35fr) minmax(260px, 0.9fr);
  gap: 20px;
  align-items: start;
}

.manual-form {
  max-width: 640px;
}

.qty-row {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
}

.exceed-warning {
  color: var(--danger-color);
  font-size: 12px;
  white-space: nowrap;
}

.quick-ratios {
  display: flex;
  gap: 6px;
  margin-top: 8px;
}

.manual-preview-box {
  padding: 16px;
  border-radius: 12px;
  background: rgba(255, 255, 255, 0.025);
  border: 1px solid var(--border-color);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

[data-theme="light"] .manual-preview-box {
  background: #f8fafc;
}

.preview-title {
  font-size: 13px;
  font-weight: 700;
  color: var(--text-color);
  margin-bottom: 4px;
}

.est-row {
  display: flex;
  justify-content: space-between;
  font-size: 13px;
  color: var(--text-secondary);
}

.est-total {
  border-top: 1px solid var(--border-color);
  padding-top: 8px;
  margin-top: 4px;
  font-weight: 700;
  color: var(--text-color);
}

.est-note, .est-footnote {
  font-size: 11.5px;
  color: var(--text-muted);
  margin: 2px 0 0;
  line-height: 1.5;
}

.mono {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}

.fee-est-badge {
  display: inline-block;
  margin-left: 3px;
  padding: 0 4px;
  font-size: 10px;
  line-height: 15px;
  border-radius: 3px;
  color: #d97706;
  background: rgba(245, 158, 11, 0.16);
  border: 1px solid rgba(245, 158, 11, 0.35);
  font-weight: 600;
  vertical-align: middle;
}

/* ── Grid & Broker Workbench ── */
.if-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.35fr) minmax(300px, 0.95fr);
  gap: 16px;
  align-items: start;
}

.if-workbench {
  padding: 20px 22px 22px;
  display: flex;
  flex-direction: column;
  gap: 20px;
}

.workbench-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  padding-bottom: 14px;
  border-bottom: 1px solid var(--border-color);
}

.target-account {
  display: flex;
  align-items: center;
  gap: 10px;
}

.target-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-muted);
}

.account-badge {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 4px 11px;
  border-radius: 999px;
  background: var(--primary-glow);
  border: 1px solid rgba(10, 132, 255, 0.24);
  font-size: 12.5px;
  font-weight: 600;
  color: var(--primary-color);
}

.account-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}

.account-badge--warn {
  background: rgba(255, 159, 10, 0.12);
  border-color: rgba(255, 159, 10, 0.28);
  color: var(--warning-color);
}

.dedup-pill {
  font-size: 11.5px;
  color: var(--text-secondary);
  padding: 3px 9px;
  border-radius: 6px;
  background: rgba(128, 128, 128, 0.08);
  border: 1px solid var(--border-color);
}

.form-section {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.section-head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.step-tag {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 20px;
  padding: 0 7px;
  border-radius: 6px;
  background: var(--primary-glow);
  color: var(--primary-color);
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 11px;
  font-weight: 700;
}

.section-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-color);
}

.section-hint {
  font-size: 11.5px;
  color: var(--text-muted);
  margin-left: auto;
}

.broker-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
}

.broker-card {
  position: relative;
  text-align: left;
  padding: 13px 14px;
  border-radius: 11px;
  border: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.025);
  color: var(--text-color);
  cursor: pointer;
  font-family: inherit;
  transition: border-color 0.16s ease, background 0.16s ease, box-shadow 0.16s ease, transform 0.16s ease;
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.broker-card:hover {
  border-color: rgba(10, 132, 255, 0.35);
  background: var(--card-bg-hover);
  transform: translateY(-1px);
}

.broker-card.is-selected {
  border-color: var(--primary-color);
  background: var(--primary-glow);
  box-shadow: 0 0 0 1px rgba(10, 132, 255, 0.18);
}

.broker-card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding-right: 18px;
}

.broker-name {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-color);
}

.broker-ext {
  font-size: 10px;
  font-weight: 600;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  color: var(--text-muted);
  padding: 2px 5px;
  border-radius: 4px;
  background: rgba(128, 128, 128, 0.10);
  white-space: nowrap;
}

.broker-card.is-selected .broker-ext {
  color: var(--primary-color);
  background: rgba(10, 132, 255, 0.14);
}

.broker-desc {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--text-secondary);
}

.broker-check {
  position: absolute;
  top: 10px;
  right: 10px;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: var(--primary-color);
  color: #fff;
  font-size: 11px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.if-dropzone { width: 100%; }
.if-dropzone :deep(.el-upload) { width: 100%; }
.if-dropzone :deep(.el-upload-dragger) {
  width: 100%;
  padding: 28px 20px;
  border-radius: 12px;
  border: 1.5px dashed rgba(148, 163, 184, 0.30);
  background: rgba(255, 255, 255, 0.02);
  transition: border-color 0.18s ease, background 0.18s ease;
}
.if-dropzone :deep(.el-upload-dragger:hover),
.if-dropzone :deep(.el-upload-dragger.is-dragover) {
  border-color: var(--primary-color);
  background: var(--primary-glow);
}

.dropzone-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
}

.dropzone-icon {
  width: 44px;
  height: 44px;
  border-radius: 12px;
  background: var(--primary-glow);
  color: var(--primary-color);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 22px;
  margin-bottom: 2px;
}

.dropzone-title { font-size: 13.5px; font-weight: 500; color: var(--text-color); }
.dropzone-title span { color: var(--primary-color); font-weight: 600; }
.dropzone-sub { font-size: 12px; color: var(--text-muted); max-width: 480px; line-height: 1.5; }

.dropzone-file {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px 14px;
  border-radius: 10px;
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  text-align: left;
}

.dropzone-batch {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 10px 14px;
  border-radius: 10px;
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  text-align: left;
}

.batch-head {
  display: flex;
  align-items: center;
  gap: 12px;
}

.file-actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

.file-add-btn {
  padding: 4px 10px;
  border-radius: 6px;
  border: 1px solid var(--border-color);
  background: transparent;
  color: var(--primary-color, #2563eb);
  font-size: 12px;
  cursor: pointer;
}

.file-add-btn:hover:not(:disabled) {
  background: rgba(37, 99, 235, 0.08);
}

.batch-list {
  max-height: 156px;
  overflow-y: auto;
  border-top: 1px solid var(--border-color);
  padding-top: 8px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.batch-item {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  padding: 3px 6px;
  border-radius: 6px;
  background: var(--bg-soft, rgba(0, 0, 0, 0.03));
}

.batch-item-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-color);
}

.batch-item-size {
  color: var(--text-secondary);
  flex-shrink: 0;
}

.batch-item-del {
  border: none;
  background: transparent;
  color: var(--text-secondary);
  cursor: pointer;
  font-size: 14px;
  line-height: 1;
  padding: 0 4px;
}

.batch-item-del:hover {
  color: var(--danger-color, #ef4444);
}

.file-icon {
  width: 36px;
  height: 36px;
  border-radius: 9px;
  background: rgba(48, 209, 88, 0.12);
  color: var(--success-color);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 18px;
  flex-shrink: 0;
}

.file-meta { flex: 1; min-width: 0; }
.file-name { font-size: 13px; font-weight: 600; color: var(--text-color); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.file-size { font-size: 11.5px; color: var(--text-muted); margin-top: 2px; }

.file-clear-btn {
  border: 1px solid var(--border-color);
  background: transparent;
  color: var(--text-secondary);
  font-size: 12px;
  padding: 5px 10px;
  border-radius: 7px;
  cursor: pointer;
  font-family: inherit;
}

.file-clear-btn:hover {
  color: var(--danger-color);
  border-color: rgba(255, 69, 58, 0.35);
  background: rgba(255, 69, 58, 0.08);
}

.workbench-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding-top: 16px;
  border-top: 1px solid var(--border-color);
  flex-wrap: wrap;
}

.foot-note { margin: 0; font-size: 12px; color: var(--text-muted); }
.import-submit-btn { min-width: 132px; }

/* ── Right Column ── */
.if-side { display: flex; flex-direction: column; gap: 14px; }

.result-card {
  padding: 14px 16px;
  border-radius: 12px;
  border: 1px solid;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.result-success { background: rgba(48, 209, 88, 0.07); border-color: rgba(48, 209, 88, 0.25); }
.result-error { background: rgba(255, 69, 58, 0.07); border-color: rgba(255, 69, 58, 0.25); }

.result-head { display: flex; align-items: flex-start; gap: 10px; }
.result-badge {
  width: 20px; height: 20px; border-radius: 50%;
  display: inline-flex; align-items: center; justify-content: center;
  font-size: 12px; font-weight: 700; flex-shrink: 0; margin-top: 1px;
}
.result-success .result-badge { background: rgba(48, 209, 88, 0.16); color: var(--success-color); }
.result-error .result-badge { background: rgba(255, 69, 58, 0.16); color: var(--danger-color); }

.result-msg {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-color);
  line-height: 1.55;
  white-space: pre-line;
}

.reconcile-pill {
  font-size: 12px;
  font-weight: 600;
  color: var(--primary-color);
  background: var(--primary-glow);
  padding: 6px 10px;
  border-radius: 8px;
}

.result-warns { border-top: 1px solid var(--border-color); padding-top: 8px; }
.warns-head-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.warns-label { font-size: 11px; font-weight: 600; color: var(--text-muted); margin-bottom: 5px; }
.warns-list { max-height: 120px; overflow-y: auto; display: flex; flex-direction: column; gap: 2px; }
.warn-item { font-size: 11.5px; color: var(--text-secondary); }
.attribution-hint { font-size: 11.5px; color: var(--text-muted); margin-bottom: 6px; line-height: 1.45; }

.manual-block {
  padding: 10px 12px;
  border-radius: 8px;
  background: rgba(255, 159, 10, 0.09);
  border: 1px solid rgba(255, 159, 10, 0.24);
  font-size: 12px;
  color: var(--warning-color);
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}

.terminal-card { display: flex; flex-direction: column; }
.terminal-bar {
  display: flex; align-items: center; justify-content: space-between;
  padding: 11px 14px; border-bottom: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.02);
}
.terminal-bar-left { display: flex; align-items: center; gap: 8px; }
.terminal-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--text-muted); opacity: 0.5; }
.terminal-dot.is-live { background: var(--warning-color); opacity: 1; animation: blink 1.2s ease-in-out infinite; }
.terminal-title { font-size: 12px; font-weight: 600; color: var(--text-secondary); }
.terminal-live { font-size: 11px; color: var(--warning-color); font-weight: 600; }
.terminal-clear {
  border: 0; background: transparent; color: var(--text-muted); font-size: 11.5px;
  cursor: pointer; padding: 2px 6px; border-radius: 5px; font-family: inherit;
}
.terminal-clear:hover { color: var(--text-color); background: rgba(128, 128, 128, 0.12); }

@keyframes blink {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
}

.terminal-input :deep(textarea) {
  background: rgba(0, 0, 0, 0.24) !important;
  border: none !important;
  border-radius: 0 !important;
  box-shadow: none !important;
  color: rgba(203, 213, 225, 0.85) !important;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace !important;
  font-size: 11.5px !important;
  line-height: 1.7 !important;
  padding: 14px !important;
  resize: none !important;
}

[data-theme="light"] .broker-card { background: #f8fafc; }
[data-theme="light"] .broker-card:hover { background: #f1f5f9; }
[data-theme="light"] .broker-card.is-selected { background: rgba(37, 99, 235, 0.06); }
[data-theme="light"] .if-dropzone :deep(.el-upload-dragger) { background: #f8fafc; border-color: rgba(15, 23, 42, 0.15); }
[data-theme="light"] .terminal-bar { background: #f8fafc; }
[data-theme="light"] .terminal-input :deep(textarea) { background: #ffffff !important; color: #334155 !important; }

@media (max-width: 1080px) {
  .if-grid, .manual-form-grid { grid-template-columns: minmax(0, 1fr); }
  .wm-kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}

@media (max-width: 720px) {
  .broker-grid, .wm-kpi-grid { grid-template-columns: minmax(0, 1fr); }
  .workbench-foot { flex-direction: column; align-items: stretch; }
  .import-submit-btn { width: 100%; }
}
</style>
