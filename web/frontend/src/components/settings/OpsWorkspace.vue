<template>
  <div class="ops-root" v-loading="loading && !initialized">
    <!-- ── 顶部说明与快捷入口 ── -->
    <div class="ops-intro-bar">
      <p class="ops-intro-text">
        管理系统的<strong>定时任务调度、底层存储健康、备份恢复与运行日志</strong>；A 股行情、财务、估值缺口及港股通汇率同步请前往「行情与财务」。
      </p>
      <div class="ops-intro-actions">
        <button
          type="button"
          class="ops-link-btn"
          :disabled="refreshing"
          @click="refresh"
        >
          {{ refreshing ? '刷新中…' : '刷新状态' }}
        </button>
        <button type="button" class="ops-link-btn ops-link-btn--accent" @click="goMarketEtl">
          行情与财务 →
        </button>
      </div>
    </div>

    <!-- ── 待重启恢复全局警示 ── -->
    <div v-if="pendingRestartNotice" class="ops-banner-warn" role="alert">
      <span class="ops-banner-badge">待重启生效</span>
      <span>{{ pendingRestartNotice }}</span>
    </div>

    <!-- ── 运维状态刷新异常警示 ── -->
    <div v-if="refreshFailureSummary" class="ops-banner-warn ops-refresh-warn" role="alert">
      <span class="ops-banner-badge">读取异常</span>
      <span>{{ refreshFailureSummary }}</span>
    </div>

    <!-- ── 顶部 3 列 KPI 概览卡（与全站 .dcs-kpi-card 统一） ── -->
    <div class="dcs-grid-3">
      <!-- KPI 1: 数据通道与正式库 -->
      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">数据通道与正式库</span>
          <span :class="['dcs-pill', sourcePillClass]">{{ sourcePillText }}</span>
        </div>
        <div class="dcs-kpi-primary mono">
          {{ latestDataDate }}
          <small>正式库最新交易日</small>
        </div>
        <div class="dcs-kpi-meta">
          <template v-if="sourceStatus?.enabled">
            通达信官网主通道 · Windows 备用
            <strong>{{ sourceStatus.backup_ready ? '已就绪' : '未就绪' }}</strong>
          </template>
          <template v-else-if="sourceError">
            通道状态暂时无法读取，请稍后刷新
          </template>
          <template v-else>
            使用原有行情通道
          </template>
        </div>
        <p class="dcs-kpi-foot mono">
          行情 {{ formatCount(health?.market_db?.daily_price_stocks) }} 只
          · 估值 {{ formatCount(health?.market_db?.market_valuation_stocks ?? health?.market_db?.daily_snapshot_rows) }} 只
          <template v-if="health?.market_db?.stock_rps_latest">
            · RPS {{ health.market_db.stock_rps_latest }}
          </template>
        </p>
      </article>

      <!-- KPI 2: 定时任务调度 -->
      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">定时任务调度</span>
          <span :class="['dcs-pill', schedulerPillClass]">{{ schedulerPillText }}</span>
        </div>
        <div class="dcs-kpi-primary mono">
          {{ enabledJobCount }} / {{ schedulerRows.length }}
          <small>已启用任务</small>
        </div>
        <div class="dcs-kpi-meta">
          今日正常 <strong class="mono">{{ jobRunStats.ok }}</strong>
          · 跳过 <strong class="mono">{{ jobRunStats.skipped }}</strong>
          · 失败 <strong class="mono">{{ jobRunStats.error }}</strong>
        </div>
        <p class="dcs-kpi-foot">
          <template v-if="nextUpcomingJob">
            下一任务：{{ nextUpcomingJob.name }}
            <span class="mono">({{ formatNextRun(nextUpcomingJob.nextRun) }})</span>
          </template>
          <template v-else>
            暂无待触发的定时任务
          </template>
        </p>
      </article>

      <!-- KPI 3: 存储与日志健康 -->
      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">三库存储与日志</span>
          <span :class="['dcs-pill', storagePillClass]">{{ storagePillText }}</span>
        </div>
        <div class="dcs-kpi-primary mono">
          {{ totalDbSizeText }}
          <small>SQLite 三库占用</small>
        </div>
        <div class="dcs-kpi-meta mono">
          行情 {{ formatSizeMb(health?.market_db?.size_mb) }}
          · 公共 {{ formatSizeMb(health?.reference_db?.size_mb) }}
          · 用户 {{ formatSizeMb(health?.user_data_db?.size_mb) }}
        </div>
        <p class="dcs-kpi-foot">
          <template v-if="healthError">
            状态读取失败{{ healthCapturedAt ? `（沿用 ${healthCapturedAt} 数据）` : '' }}
          </template>
          <template v-else-if="logFiles[0]">
            最新日志：<span class="mono">{{ logFiles[0].name }}</span>（{{ logFiles[0].modified }}）<template v-if="healthCapturedAt"> · 采集于 {{ healthCapturedAt }}</template>
          </template>
          <template v-else>
            暂无日志文件<template v-if="healthCapturedAt"> · 采集于 {{ healthCapturedAt }}</template>
          </template>
        </p>
      </article>
    </div>

    <!-- ── 面板 1 & 1.5：左右并排（左：每日自动化流水线 7 步；右：宿主机采集发布与作业轨迹） ── -->
    <div :class="recentPublications.length || recentJobs.length ? 'ops-pipeline-pair' : 'ops-single-col'">
      <!-- 左卡：每日自动化流水线状态 -->
      <section class="dcs-panel ops-pair-card">
        <div class="dcs-panel-head">
          <div class="ops-head-left">
            <span class="dcs-panel-title">每日自动化流水线状态</span>
            <span class="dcs-pill pill-info">只读监控</span>
          </div>
          <span class="dcs-panel-sub">按每日依赖顺序自动调度</span>
        </div>

        <div v-if="schedulerRows.length" class="ops-pipeline-list">
          <div
            v-for="job in schedulerRows"
            :key="job.id"
            class="ops-pipe-row"
            :class="{ 'is-disabled': !job.enabled }"
          >
            <div class="ops-pipe-top">
              <div class="ops-job-card-title">
                <span class="ops-schedule-badge mono">{{ job.timeStr }}</span>
                <span class="ops-job-name">{{ job.name }}</span>
              </div>
              <div class="ops-pipe-right">
                <span :class="['dcs-pill', runStatusPillClass(job.lastRun?.status)]">
                  {{ runStatusLabel(job.lastRun?.status) }}
                </span>
                <span class="ops-next-run mono" :title="job.nextRun || ''">
                  {{ job.enabled && job.nextRun ? `下次 ${formatNextRun(job.nextRun)}` : '已停用' }}
                </span>
              </div>
            </div>
            <div class="ops-pipe-sub">
              <span class="ops-pipe-desc" :title="job.description">{{ job.description }}</span>
              <span v-if="job.lastRun?.time" class="ops-pipe-last mono" :title="job.lastRun.detail || ''">
                {{ formatLastRunWhen(job.lastRun) }}<template v-if="job.lastRun.detail"> · {{ job.lastRun.detail }}</template>
              </span>
            </div>
          </div>
        </div>
        <div v-else class="ops-empty-hint">暂无自动化流水线配置</div>
      </section>

      <!-- 右卡：宿主机采集发布与作业记录 -->
      <section v-if="recentPublications.length || recentJobs.length" class="dcs-panel ops-pair-card">
        <div class="dcs-panel-head">
          <div class="ops-head-left">
            <span class="dcs-panel-title">宿主机采集发布与作业</span>
            <span class="dcs-pill pill-info">只读轨迹</span>
          </div>
          <span class="dcs-panel-sub">16:30 官网 / 17:00 Windows</span>
        </div>

        <div class="ops-trace-stack">
          <div v-if="recentPublications.length" class="ops-trace-list">
            <div v-for="pub in recentPublications" :key="pub.id" class="ops-trace-row">
              <div class="ops-trace-main">
                <span :class="['dcs-pill', pub.source === 'desktop' ? 'pill-info' : 'pill-ok']">
                  {{ pubSourceLabel(pub.source) }}
                </span>
                <span class="mono ops-trace-date">{{ pub.as_of }}</span>
                <span class="ops-trace-meta mono">
                  {{ pub.financial_only ? '财务包同步' : (pub.rows !== null ? `${Number(pub.rows).toLocaleString()} 行` : '已发布') }}
                </span>
              </div>
              <span class="ops-trace-time mono">{{ formatIsoTime(pub.published_at) }}</span>
            </div>
          </div>

          <div v-if="recentJobs.length" class="ops-trace-jobs">
            <div class="ops-trace-jobs-head">
              <span>数据中心作业队列</span>
              <span class="ops-size-tag">近 {{ recentJobs.length }} 条</span>
            </div>
            <div class="ops-trace-list">
              <div v-for="job in recentJobs" :key="job.id" class="ops-trace-row">
                <div class="ops-trace-main">
                  <span :class="['dcs-pill', jobQueuePillClass(job.status)]">
                    {{ job.status || 'unknown' }}
                  </span>
                  <span class="mono ops-trace-date">{{ job.kind }}</span>
                  <span v-if="job.detail" class="ops-trace-detail" :title="job.detail">{{ job.detail }}</span>
                </div>
                <span class="ops-trace-time mono">{{ formatIsoTime(job.finished_at || job.started_at) }}</span>
              </div>
            </div>
          </div>
        </div>
      </section>
    </div>

    <!-- ── 面板 2：三库存储与关键文件（三列等高库卡 + 底部横向文件条） ── -->
    <section class="dcs-panel">
      <div class="dcs-panel-head">
        <div class="ops-head-left">
          <span class="dcs-panel-title">三库存储与关键文件</span>
        </div>
        <span class="dcs-panel-sub">
          行情缺口诊断与估值重算在「基础数据 → 行情与财务」；此处展示三库体积与核心表记录数
        </span>
      </div>

      <!-- ETL 实时状态提醒 -->
      <el-alert
        v-if="health?.etl_status === 'running'"
        type="info"
        :closable="false"
        class="ops-inline-alert"
      >
        <template #default>
          后台 ETL 运行中{{ health.etl_progress ? `：${health.etl_progress}` : '' }}，数据读取可能出现短暂延迟。
        </template>
      </el-alert>
      <el-alert
        v-else-if="health?.etl_last_error"
        type="error"
        :closable="false"
        class="ops-inline-alert"
      >
        <template #default>上次后台入库异常：{{ health.etl_last_error }}</template>
      </el-alert>

      <template v-if="health">
        <div class="ops-storage-grid">
          <!-- market.db -->
          <div class="ops-subcard">
            <div class="ops-subcard-head">
              <div class="ops-db-title">
                <span>行情库</span>
                <span class="ops-db-role">market.db · 只读</span>
              </div>
              <span class="mono ops-size-pill">
                {{ health.market_db?.exists ? formatSizeMb(health.market_db.size_mb) : '缺失' }}
              </span>
            </div>
            <template v-if="health.market_db?.exists">
              <div class="ops-kv-row">
                <span>日线范围</span>
                <span class="mono" :class="{ 'is-stale': isDateStale(health.market_db.daily_price_latest) }">
                  {{ health.market_db.daily_price_earliest || '—' }} ~ {{ health.market_db.daily_price_latest || '—' }}
                </span>
              </div>
              <div class="ops-kv-row">
                <span>历史跨度</span>
                <span>{{ calcSpan(health.market_db.daily_price_earliest, health.market_db.daily_price_latest) }}</span>
              </div>
              <div class="ops-kv-row">
                <span>最新日行情覆盖</span>
                <span class="mono">{{ formatCount(health.market_db.daily_price_stocks) }} 只</span>
              </div>
              <div class="ops-kv-row">
                <span>正式估值最新日</span>
                <span class="mono">
                  {{ health.market_db.market_valuation_latest || health.market_db.daily_snapshot_latest || '—' }}
                  ({{ formatCount(health.market_db.market_valuation_stocks ?? health.market_db.daily_snapshot_rows) }} 只)
                </span>
              </div>
              <div class="ops-kv-row">
                <span>RPS 强度最新日</span>
                <span class="mono">{{ health.market_db.stock_rps_latest || '—' }}</span>
              </div>
            </template>
            <div v-else class="ops-empty-hint">未找到 market.db</div>
          </div>

          <!-- reference_data.db -->
          <div class="ops-subcard">
            <div class="ops-subcard-head">
              <div class="ops-db-title">
                <span>公共基础库</span>
                <span class="ops-db-role">reference_data.db · 可重算</span>
              </div>
              <span class="mono ops-size-pill">
                {{ health.reference_db?.exists ? formatSizeMb(health.reference_db.size_mb) : '待初始化' }}
              </span>
            </div>
            <div v-if="health.reference_db?.exists" class="ops-table-counts">
              <div
                v-for="(cnt, tbl) in health.reference_db.tables"
                :key="tbl"
                class="ops-table-chip"
              >
                <span class="ops-table-name">{{ tableName(String(tbl)) }}</span>
                <strong class="mono" :class="{ 'is-stale': cnt === -1 }">
                  {{ cnt === -1 ? '缺失' : Number(cnt).toLocaleString() }}
                </strong>
              </div>
            </div>
            <div v-else class="ops-empty-hint">公共基础库待初始化</div>
          </div>

          <!-- user_data.db -->
          <div class="ops-subcard">
            <div class="ops-subcard-head">
              <div class="ops-db-title">
                <span>用户私有库</span>
                <span class="ops-db-role">user_data.db · 核心备份</span>
              </div>
              <span class="mono ops-size-pill ops-size-pill--accent">
                {{ health.user_data_db?.exists ? formatSizeMb(health.user_data_db.size_mb) : '缺失' }}
              </span>
            </div>
            <div v-if="health.user_data_db?.exists" class="ops-table-counts">
              <div
                v-for="(cnt, tbl) in health.user_data_db.tables"
                :key="tbl"
                class="ops-table-chip"
              >
                <span class="ops-table-name">{{ tableName(String(tbl)) }}</span>
                <strong class="mono" :class="{ 'is-stale': cnt === -1 }">
                  {{ cnt === -1 ? '缺失' : Number(cnt).toLocaleString() }}
                </strong>
              </div>
            </div>
            <div v-else class="ops-empty-hint">未找到 user_data.db</div>
          </div>
        </div>

        <!-- 底部横向关键文件条 -->
        <div class="ops-files-strip">
          <span class="ops-files-label">关键文件</span>
          <div class="ops-files-chips">
            <div
              v-for="(info, fname) in health.csv_files"
              :key="fname"
              class="ops-file-chip"
              :class="{ 'is-missing': !info.exists && !info.optional }"
            >
              <span class="ops-file-dot" :class="info.exists ? 'is-ok' : (info.optional ? 'is-muted' : 'is-err')" />
              <span class="mono ops-fname">{{ fname }}</span>
              <span v-if="info.exists" class="mono ops-file-meta">
                {{ info.size_kb }} KB · {{ info.modified.slice(5) }}
              </span>
              <span v-else-if="info.optional" class="ops-file-meta">可选（已用内置字典）</span>
              <span v-else class="is-stale">缺失</span>
            </div>
          </div>
        </div>
      </template>
      <div v-else class="ops-empty-hint">正在加载底层存储健康信息…</div>
    </section>

    <!-- ── 面板 3：运行日志查看器（终端一体风） ── -->
    <section class="dcs-panel">
      <div class="dcs-panel-head">
        <div class="ops-head-left">
          <span class="dcs-panel-title">运行日志查看器</span>
        </div>
        <div class="ops-log-toolbar">
          <el-select
            v-model="selectedLog"
            size="small"
            placeholder="选择日志文件"
            class="ops-log-select"
            @change="fetchLogContent"
          >
            <el-option
              v-for="f in logFiles"
              :key="f.name"
              :label="`${f.name} (${f.modified}, ${f.size_kb}KB)`"
              :value="f.name"
            />
          </el-select>
          <el-select
            v-model="logTail"
            size="small"
            class="ops-tail-select"
            @change="fetchLogContent"
          >
            <el-option :value="100" label="最近 100 行" />
            <el-option :value="200" label="最近 200 行" />
            <el-option :value="500" label="最近 500 行" />
            <el-option :value="1000" label="最近 1000 行" />
          </el-select>
          <el-input
            v-model="logFilter"
            size="small"
            clearable
            placeholder="过滤关键词…"
            class="ops-log-filter"
          />
          <el-button size="small" :loading="logLoading" @click="fetchLogContent">刷新</el-button>
          <el-button size="small" :disabled="!filteredLogText" @click="copyLog">复制</el-button>
        </div>
      </div>

      <div v-if="filteredLogText" class="ops-terminal">
        <div class="ops-terminal-bar">
          <div class="ops-terminal-left">
            <span class="ops-terminal-dot" />
            <span class="mono ops-terminal-file">{{ selectedLog }}</span>
          </div>
          <span class="mono ops-log-meta">{{ logMetaSummary }}</span>
        </div>
        <pre class="ops-log-box">{{ filteredLogText }}</pre>
      </div>
      <div v-else class="ops-empty-hint">
        {{ logFiles.length ? (logFilter ? '没有匹配该关键词的日志行' : '该日志文件为空') : 'logs/ 目录下暂无日志文件' }}
      </div>
    </section>

    <!-- ── 面板 4：数据备份与恢复（高风险区） ── -->
    <section class="dcs-panel ops-danger-panel">
      <div class="dcs-panel-head">
        <div class="ops-head-left">
          <span class="dcs-panel-title">数据备份与恢复</span>
          <span class="dcs-pill pill-pos">高风险操作</span>
        </div>
        <span class="dcs-panel-sub">
          仅打包 user_data.db（{{ formatSizeMb(health?.user_data_db?.size_mb) }}）与 config/ 配置，秒级完成
        </span>
      </div>

      <div class="ops-backup-grid">
        <div class="ops-backup-card ops-backup-card--safe">
          <div class="ops-backup-copy">
            <h4>下载用户库备份</h4>
            <p>通过 SQLite 在线备份 API 生成一致快照，打包用户私有数据与策略配置下载到本地。</p>
          </div>
          <el-button type="primary" size="small" :loading="backupDownloading" @click="downloadBackup">
            <el-icon><Download /></el-icon>
            {{ backupDownloading ? '打包下载中…' : '下载备份 (.zip)' }}
          </el-button>
        </div>

        <div class="ops-backup-card ops-backup-card--danger">
          <div class="ops-backup-copy">
            <h4>上传备份并恢复</h4>
            <p class="ops-danger-copy">
              恢复操作将覆盖当前所有用户数据与配置文件；数据库快照暂存后需重启后端容器（invest_backend）生效。
            </p>
          </div>
          <el-upload
            action="#"
            :auto-upload="false"
            :show-file-list="false"
            :on-change="handleRestore"
            accept=".zip"
          >
            <el-button type="danger" size="small" :loading="restoring">
              <el-icon><Upload /></el-icon>
              {{ restoring ? '校验恢复中…' : '上传备份并恢复' }}
            </el-button>
          </el-upload>
        </div>
      </div>
    </section>

    <!-- ── 面板 5：高级与辅助配置（默认折叠，纳入顶栏统一保存） ── -->
    <section class="dcs-panel">
      <button
        type="button"
        class="ops-collapse-head"
        :aria-expanded="advancedExpanded"
        @click="advancedExpanded = !advancedExpanded"
      >
        <div class="ops-head-left">
          <span class="dcs-panel-title">高级与辅助配置</span>
          <span v-if="advancedDirtyCount > 0" class="ops-dirty-dot">
            {{ advancedDirtyCount }} 项未保存
          </span>
          <span class="ops-collapse-sub">
            {{ canonicalMode ? '截图导入关键词映射（当前为通达信正式通道，已隐藏旧兜底源）' : '兜底数据源（旧回退链路）· 截图导入关键词映射' }}
          </span>
        </div>
        <span class="ops-collapse-toggle">{{ advancedExpanded ? '收起 ▲' : '展开 ▼' }}</span>
      </button>

      <div v-show="advancedExpanded" class="ops-advanced-body">
        <!-- 5.0 在线大模型配置（DeepSeek / OpenAI 兼容 API） -->
        <div class="ops-adv-block">
          <div class="ops-adv-title-row">
            <h4>AI 大模型配置（DeepSeek / OpenAI 兼容）</h4>
            <span class="ops-adv-note">
              未安装 agy 或本地显卡服务时，填入 DeepSeek API Key 即可开启全站 AI 诊断、AI 风险分析与 AI 简报（仅保存在本机数据库）。
            </span>
          </div>
          <el-form label-width="126px" class="ops-adv-form">
            <el-form-item label="接口地址">
              <el-input
                v-model="dataSourceForm.llmBaseUrl"
                size="small"
                placeholder="默认 https://api.deepseek.com"
                style="max-width: 360px;"
              />
            </el-form-item>
            <el-form-item label="模型名称">
              <el-input
                v-model="dataSourceForm.llmModel"
                size="small"
                placeholder="默认 deepseek-chat（也支持 deepseek-reasoner 等）"
                style="max-width: 360px;"
              />
            </el-form-item>
            <el-form-item label="API Key">
              <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap;">
                <el-input
                  v-model="dataSourceForm.llmApiKey"
                  size="small"
                  :type="showLlmKey ? 'text' : 'password'"
                  :placeholder="dataSourceForm.llmApiKeyConfigured ? '已配置，留空保持不变' : '请输入 DeepSeek / OpenAI 兼容 API Key'"
                  style="width: 320px;"
                >
                  <template #append>
                    <el-button @click="showLlmKey = !showLlmKey">{{ showLlmKey ? '隐藏' : '显示' }}</el-button>
                  </template>
                </el-input>
                <el-button
                  v-if="dataSourceForm.llmApiKeyConfigured"
                  size="small"
                  plain
                  type="danger"
                  @click="clearLlmApiKey"
                >
                  清除 Key
                </el-button>
              </div>
            </el-form-item>
          </el-form>
        </div>

        <!-- 5.1 兜底数据源配置（仅非正式通达信模式显示，避免正式模式下出现死配置） -->
        <div v-if="!canonicalMode" class="ops-adv-block">
          <div class="ops-adv-title-row">
            <h4>兜底数据源配置（回退链路）</h4>
            <span class="ops-adv-note">
              日常 A 股行情与行业已由通达信通道接管，此配置仅作用于旧回退/补漏脚本；实时行情自动腾讯→新浪兜底。
            </span>
          </div>
          <el-form label-width="126px" class="ops-adv-form">
            <el-form-item label="回退入库源">
              <el-radio-group v-model="dataSourceForm.etlSource" size="small">
                <el-radio-button value="akshare">AKShare</el-radio-button>
                <el-radio-button value="pytdx3">pytdx3</el-radio-button>
                <el-radio-button value="baostock">BaoStock</el-radio-button>
                <el-radio-button value="tushare">Tushare</el-radio-button>
              </el-radio-group>
            </el-form-item>
            <el-form-item v-if="dataSourceForm.etlSource === 'tushare'" label="Tushare Token">
              <el-input
                v-model="dataSourceForm.tushareToken"
                size="small"
                :type="showToken ? 'text' : 'password'"
                :placeholder="dataSourceForm.tushareTokenConfigured ? '已配置，留空保持不变' : '请输入 Tushare API Token'"
                style="max-width: 320px;"
              >
                <template #append>
                  <el-button @click="showToken = !showToken">{{ showToken ? '隐藏' : '显示' }}</el-button>
                </template>
              </el-input>
            </el-form-item>
          </el-form>
        </div>

        <!-- 5.2 截图识别关键词 -->
        <div class="ops-adv-block">
          <div class="ops-adv-title-row">
            <h4>截图识别关键词映射</h4>
            <el-button size="small" plain @click="resetDefaultKeywords">恢复默认关键词</el-button>
          </div>
          <div class="ops-kw-list">
            <div v-for="row in keywordRows" :key="row.type" class="ops-kw-row">
              <div class="ops-kw-type">
                <el-tag :type="typeTagType(row.type)" size="small">{{ typeLabel(row.type) }}</el-tag>
              </div>
              <div class="ops-kw-tags">
                <el-tag
                  v-for="(kw, idx) in row.keywords"
                  :key="`${row.type}-${idx}`"
                  closable
                  size="small"
                  @close="removeKeyword(row, idx)"
                >
                  {{ kw }}
                </el-tag>
                <template v-if="row._adding">
                  <el-input
                    v-model="row._newKw"
                    size="small"
                    style="width: 110px;"
                    placeholder="输入关键词"
                    @keydown.enter="confirmAddKeyword(row)"
                    @keydown.escape="row._adding = false"
                    v-focus
                  />
                  <el-button size="small" type="primary" @click="confirmAddKeyword(row)">确认</el-button>
                  <el-button size="small" @click="row._adding = false">取消</el-button>
                </template>
                <el-button
                  v-else
                  size="small"
                  plain
                  class="ops-add-kw-btn"
                  @click="row._adding = true; row._newKw = ''"
                >
                  + 添加
                </el-button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { Download, Upload } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import api, { userMessage } from '../../api'
import { settingsService } from '../../services/settings'
import { systemService } from '../../services/system'

interface SourceStatus {
  enabled: boolean
  ready?: boolean
  as_of?: string
  backup_ready?: boolean
  valuation_source?: string
}

interface LogFileItem {
  name: string
  size_kb: number
  modified: string
}

interface SchedulerLastRun {
  time?: string
  date?: string
  status?: string
  detail?: string
  reason?: string
}

interface SchedulerRow {
  id: string
  name: string
  description: string
  enabled: boolean
  timeStr: string
  lastRun: SchedulerLastRun | null
  nextRun: string | null
}

interface KwRow {
  type: string
  keywords: string[]
  _adding: boolean
  _newKw: string
}

const JOB_ORDER = [
  'ipo_calendar_sync',
  'market_update',
  'valuation_build',
  'asset_snapshot',
  'scoring',
  'strategy_run',
]

const TABLE_NAME_MAP: Record<string, string> = {
  accounts: '账户',
  brokers: '券商',
  holdings: '持仓',
  archived_holdings: '已清仓归档',
  transactions: '交易记录',
  capital_flows: '资金流水',
  watchlist_stocks: '自选股',
  stock_pool: '股票池',
  risk_flags: '风险标记',
  asset_history: '资产快照',
  fx_rates: '港股通汇率',
  hk_stocks: '港股主档',
  ipo_calendar: '打新日历',
  reference_price_cache: '历史低点缓存',
  industry_valuation_summary: '行业估值汇总',
  industry_valuation_daily: '行业估值逐日',
}

const DEFAULT_KEYWORDS: Record<string, string[]> = {
  BUY: ['买入', '证券买入'],
  SELL: ['卖出', '证券卖出'],
  DIVIDEND: ['利息入账', '红利入账', '红利派息', '股息'],
  SPLIT: ['送股到账', '送股'],
  RIGHTS: ['配股缴款', '配股'],
  DIVIDEND_TAX: ['红利税', '利息税', '红利差异税'],
  DEPOSIT: ['银行转证券', '银证转入'],
  WITHDRAW: ['证券转银行', '银证转出'],
  FEE: ['港股通组合费', '账户费用'],
  IGNORE: [],
}

const TYPE_ORDER = ['BUY', 'SELL', 'DIVIDEND', 'SPLIT', 'RIGHTS', 'DIVIDEND_TAX', 'DEPOSIT', 'WITHDRAW', 'FEE', 'IGNORE']

const vFocus = {
  mounted(el: HTMLElement) {
    const input = el.querySelector('input')
    if (input) input.focus()
  },
}

const router = useRouter()

const loading = ref(false)
const refreshing = ref(false)
const saving = ref(false)
const initialized = ref(false)
const advancedExpanded = ref(false)
const canonicalMode = ref(false)

// 1. 通道与健康状态
const sourceStatus = ref<SourceStatus | null>(null)
const sourceError = ref(false)
const health = ref<any>(null)
let etlPollTimer: ReturnType<typeof setTimeout> | null = null

// 2. 定时任务
const schedulerRows = ref<SchedulerRow[]>([])
const initialSchedulerMap = ref<Record<string, { enabled: boolean; timeStr: string }>>({})

// 3. 日志查看器
const logFiles = ref<LogFileItem[]>([])
const selectedLog = ref('')
const logTail = ref(200)
const logFilter = ref('')
const logLines = ref<string[]>([])
const logTotalLines = ref<number | null>(0)
const logTruncated = ref(false)
const logScannedLines = ref(0)
const logLoading = ref(false)

// 4. 备份与恢复
const backupDownloading = ref(false)
const restoring = ref(false)
const restoreRestartMessage = ref('')

// 5. 高级配置：AI 模型 + 兜底数据源 + 截图关键词
const showToken = ref(false)
const showLlmKey = ref(false)
const dataSourceForm = ref({
  etlSource: 'akshare',
  industrySource: 'pytdx3',
  tushareToken: '',
  tushareTokenConfigured: false,
  llmBaseUrl: 'https://api.deepseek.com',
  llmModel: 'deepseek-chat',
  llmApiKey: '',
  llmApiKeyConfigured: false,
})
const initialDataSource = ref({
  etlSource: 'akshare',
  industrySource: 'pytdx3',
  llmBaseUrl: 'https://api.deepseek.com',
  llmModel: 'deepseek-chat',
})

const clearLlmApiKey = async () => {
  try {
    const res = await settingsService.update('llm_api_key', '')
    if (res.data?.status === 'success') {
      dataSourceForm.value.llmApiKey = ''
      dataSourceForm.value.llmApiKeyConfigured = false
      ElMessage.success('已清除在线大模型 API Key')
    }
  } catch (e: any) {
    ElMessage.error('清除失败: ' + (e?.response?.data?.detail || e.message || '未知错误'))
  }
}

const keywordRows = ref<KwRow[]>([])
const initialKeywordsJson = ref('')

const goMarketEtl = () => {
  router.push('/data-center/market-etl')
}

const tableName = (tbl: string) => TABLE_NAME_MAP[tbl] || tbl

const formatCount = (n?: number | null) => {
  if (n === null || n === undefined) return '—'
  return Number(n).toLocaleString()
}

const formatSizeMb = (mb?: number | null) => {
  if (mb === null || mb === undefined) return '—'
  if (mb >= 1024) return `${(mb / 1024).toFixed(2)} GB`
  return `${mb.toFixed(1)} MB`
}

const isDateStale = (dateStr?: string | null) => {
  if (!dateStr) return true
  const d = new Date(dateStr)
  if (Number.isNaN(d.getTime())) return false
  return (Date.now() - d.getTime()) / 86400000 > 5
}

const calcSpan = (earliest?: string | null, latest?: string | null) => {
  if (!earliest || !latest) return '—'
  const days = Math.round((new Date(latest).getTime() - new Date(earliest).getTime()) / 86400000)
  if (!Number.isFinite(days) || days < 0) return '—'
  return `约 ${(days / 365).toFixed(1)} 年 (${days.toLocaleString()} 天)`
}

const formatNextRun = (raw?: string | null) => {
  if (!raw) return '—'
  return raw.length >= 16 ? raw.slice(5, 16) : raw
}

const typeLabel = (t: string) => {
  const map: Record<string, string> = {
    BUY: '买入',
    SELL: '卖出',
    DIVIDEND: '分红',
    SPLIT: '送股',
    RIGHTS: '配股',
    DIVIDEND_TAX: '红利税',
    DEPOSIT: '入金',
    WITHDRAW: '出金',
    FEE: '费用',
    IGNORE: '忽略',
  }
  return map[t] || t
}

const typeTagType = (t: string) => {
  if (t === 'BUY' || t === 'DEPOSIT') return 'success'
  if (t === 'SELL') return 'danger'
  if (t === 'WITHDRAW' || t === 'FEE') return 'warning'
  if (t === 'DIVIDEND') return 'primary'
  if (t === 'IGNORE') return 'info'
  return ''
}

const normalizeLoadedKwMap = (kwMap: Record<string, string[]>): Record<string, string[]> => {
  const out: Record<string, string[]> = {}
  for (const [k, v] of Object.entries(kwMap || {})) {
    out[k] = Array.isArray(v) ? [...v] : []
  }
  if (!('FEE' in out)) {
    const existing = Object.values(out).flat().filter(Boolean)
    out.FEE = (DEFAULT_KEYWORDS.FEE || []).filter(kw => !existing.some(e => kw.includes(e)))
  }
  return out
}

const buildKeywordRows = (kwMap: Record<string, string[]>): KwRow[] => {
  const normalized = normalizeLoadedKwMap(kwMap)
  return TYPE_ORDER.map(type => ({
    type,
    keywords: [...(normalized[type] || [])],
    _adding: false,
    _newKw: '',
  }))
}

const serializeKeywords = (rows: KwRow[]) => {
  const kwMap: Record<string, string[]> = {}
  for (const r of rows) {
    kwMap[r.type] = [...r.keywords]
  }
  return JSON.stringify(kwMap)
}

// ── KPI 计算属性 ──
const pendingRestartNotice = computed(() => {
  if (restoreRestartMessage.value) return restoreRestartMessage.value
  if (health.value?.pending_restore) {
    return '检测到已暂存的恢复备份，请尽快重启后端容器使其生效；重启前新增的数据将被覆盖。'
  }
  return ''
})

const latestDataDate = computed(
  () => sourceStatus.value?.as_of || health.value?.market_db?.daily_price_latest || '—',
)

const sourcePillText = computed(() => {
  if (sourceError.value) return '读取失败'
  if (!sourceStatus.value) return '检测中'
  if (sourceStatus.value.enabled) return sourceStatus.value.ready ? '通道就绪' : '待更新'
  return '兼容模式'
})

const sourcePillClass = computed(() => {
  if (sourceError.value) return 'pill-pos'
  if (!sourceStatus.value) return 'pill-neutral'
  if (sourceStatus.value.enabled) return sourceStatus.value.ready ? 'pill-ok' : 'pill-warn'
  return 'pill-info'
})

const enabledJobCount = computed(() => schedulerRows.value.filter(j => j.enabled).length)

const getShTodayKey = () => {
  try {
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Shanghai',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
    }).formatToParts(new Date())
    const y = parts.find(p => p.type === 'year')?.value || ''
    const m = parts.find(p => p.type === 'month')?.value || ''
    const d = parts.find(p => p.type === 'day')?.value || ''
    return `${y}${m}${d}`
  } catch {
    const now = new Date()
    return `${now.getFullYear()}${String(now.getMonth() + 1).padStart(2, '0')}${String(now.getDate()).padStart(2, '0')}`
  }
}

const formatLastRunWhen = (lr?: SchedulerLastRun | null) => {
  if (!lr?.time) return ''
  const todayKey = getShTodayKey()
  if (lr.date && lr.date.length === 8 && lr.date !== todayKey) {
    return `${lr.date.slice(4, 6)}-${lr.date.slice(6, 8)} ${lr.time}`
  }
  return lr.time
}

const jobRunStats = computed(() => {
  const todayKey = getShTodayKey()
  let ok = 0
  let skipped = 0
  let error = 0
  for (const j of schedulerRows.value) {
    if (!j.lastRun) continue
    // 仅统计上海时区当日的运行结果，避免持久化后的昨日状态混入今日统计
    if (j.lastRun.date && j.lastRun.date !== todayKey) continue
    const st = j.lastRun.status
    if (st === 'ok') ok++
    else if (st === 'skipped') skipped++
    else if (st === 'error') error++
  }
  return { ok, skipped, error }
})

const schedulerPillText = computed(() => {
  if (schedulerError.value) return schedulerRows.value.length ? '刷新失败(旧数据)' : '读取失败'
  if (jobRunStats.value.error > 0) return `${jobRunStats.value.error} 项异常`
  if (jobRunStats.value.ok > 0) return '运行正常'
  return '待触发'
})

const schedulerPillClass = computed(() => {
  if (schedulerError.value) return 'pill-pos'
  if (jobRunStats.value.error > 0) return 'pill-pos'
  if (jobRunStats.value.ok > 0) return 'pill-ok'
  return 'pill-neutral'
})

const nextUpcomingJob = computed(() => {
  const candidates = schedulerRows.value
    .filter(j => j.enabled && j.nextRun)
    .sort((a, b) => String(a.nextRun).localeCompare(String(b.nextRun)))
  return candidates[0] || null
})

const totalDbSizeText = computed(() => {
  const m = Number(health.value?.market_db?.size_mb ?? 0)
  const r = Number(health.value?.reference_db?.size_mb ?? 0)
  const u = Number(health.value?.user_data_db?.size_mb ?? 0)
  if (!m && !r && !u) return '—'
  return formatSizeMb(m + r + u)
})

const hasMissingTable = computed(() => {
  const uTables = Object.values(health.value?.user_data_db?.tables || {})
  const rTables = Object.values(health.value?.reference_db?.tables || {})
  return [...uTables, ...rTables].some(cnt => Number(cnt) < 0)
})

const storagePillText = computed(() => {
  if (pendingRestartNotice.value) return '待重启'
  if (healthError.value) return health.value ? '刷新失败(旧数据)' : '检测失败'
  if (!health.value) return '检测中'
  const allExist = Boolean(
    health.value.market_db?.exists &&
    health.value.reference_db?.exists &&
    health.value.user_data_db?.exists,
  )
  if (!allExist) return '库文件缺失'
  if (hasMissingTable.value) return '表结构异常'
  return '存储健康'
})

const storagePillClass = computed(() => {
  if (pendingRestartNotice.value) return 'pill-warn'
  if (healthError.value) return 'pill-pos'
  if (!health.value) return 'pill-neutral'
  const allExist = Boolean(
    health.value.market_db?.exists &&
    health.value.reference_db?.exists &&
    health.value.user_data_db?.exists,
  )
  if (!allExist || hasMissingTable.value) return 'pill-pos'
  return 'pill-ok'
})

const runStatusLabel = (status?: string) => {
  if (status === 'ok') return '成功'
  if (status === 'running') return '运行中'
  if (status === 'skipped') return '跳过'
  if (status === 'error') return '失败'
  return '未运行'
}

const runStatusPillClass = (status?: string) => {
  if (status === 'ok') return 'pill-ok'
  if (status === 'running') return 'pill-info'
  if (status === 'skipped') return 'pill-warn'
  if (status === 'error') return 'pill-pos'
  return 'pill-neutral'
}

const recentPublications = computed<any[]>(() =>
  Array.isArray(health.value?.recent_publications) ? health.value.recent_publications : [],
)
const recentJobs = computed<any[]>(() =>
  Array.isArray(health.value?.recent_jobs) ? health.value.recent_jobs : [],
)

const pubSourceLabel = (src?: string) => {
  if (src === 'official') return '官网主通道'
  if (src === 'official_financial') return '官网财务包'
  if (src === 'desktop') return 'Windows 备用'
  return src || '未知'
}

const jobQueuePillClass = (status?: string) => {
  if (status === 'succeeded' || status === 'ok' || status === 'done') return 'pill-ok'
  if (status === 'running' || status === 'queued' || status === 'pending') return 'pill-info'
  if (status === 'failed' || status === 'error') return 'pill-pos'
  return 'pill-neutral'
}

const formatIsoTime = (raw?: string | null) => {
  if (!raw) return '—'
  const d = new Date(raw)
  if (Number.isNaN(d.getTime())) return raw.slice(0, 16)
  const mm = String(d.getMonth() + 1).padStart(2, '0')
  const dd = String(d.getDate()).padStart(2, '0')
  const hh = String(d.getHours()).padStart(2, '0')
  const mi = String(d.getMinutes()).padStart(2, '0')
  return `${mm}-${dd} ${hh}:${mi}`
}

// ── 变更追踪（对接顶栏保存） ──
const isJobDirty = (job: SchedulerRow) => {
  const init = initialSchedulerMap.value[job.id]
  if (!init) return false
  return init.enabled !== job.enabled || init.timeStr !== job.timeStr
}

const schedulerDirtyCount = computed(() => schedulerRows.value.filter(isJobDirty).length)

const dataSourceDirty = computed(() => {
  return (
    dataSourceForm.value.etlSource !== initialDataSource.value.etlSource ||
    dataSourceForm.value.tushareToken.trim().length > 0 ||
    dataSourceForm.value.llmBaseUrl.trim() !== initialDataSource.value.llmBaseUrl ||
    dataSourceForm.value.llmModel.trim() !== initialDataSource.value.llmModel ||
    dataSourceForm.value.llmApiKey.trim().length > 0
  )
})

const keywordsDirty = computed(() => {
  if (!initialKeywordsJson.value) return false
  return serializeKeywords(keywordRows.value) !== initialKeywordsJson.value
})

const advancedDirtyCount = computed(
  () => (dataSourceDirty.value ? 1 : 0) + (keywordsDirty.value ? 1 : 0),
)

const changeCount = computed(() => schedulerDirtyCount.value + advancedDirtyCount.value)
const hasChanges = computed(() => changeCount.value > 0)

// ── 日志过滤 ──
const filteredLogLines = computed(() => {
  const kw = logFilter.value.trim().toLowerCase()
  if (!kw) return logLines.value
  return logLines.value.filter(line => line.toLowerCase().includes(kw))
})

const filteredLogText = computed(() => filteredLogLines.value.join(''))

const logMetaSummary = computed(() => {
  if (!selectedLog.value) return ''
  if (logTruncated.value || logTotalLines.value === null) {
    if (logFilter.value.trim()) {
      return `匹配 ${filteredLogLines.value.length} / 最近 ${logLines.value.length} 行（大文件仅扫描尾部 ${logScannedLines.value} 行）`
    }
    return `展示最近 ${logLines.value.length} 行（大文件已截断，仅扫描尾部 ${logScannedLines.value} 行）`
  }
  if (logFilter.value.trim()) {
    return `匹配 ${filteredLogLines.value.length} / 展示 ${logLines.value.length} 行（总 ${logTotalLines.value} 行）`
  }
  return `展示最近 ${logLines.value.length} 行 / 总 ${logTotalLines.value} 行`
})

// ── 数据加载（独立返回刷新结果与采集时间戳） ──
interface RefreshItemResult {
  ok: boolean
  label: string
  error?: string
  superseded?: boolean
}

const healthError = ref('')
const healthCapturedAt = ref('')
const schedulerError = ref('')
const schedulerCapturedAt = ref('')
const logsError = ref('')
const logContentError = ref('')

let sourceReqSeq = 0
let healthReqSeq = 0
let schedulerReqSeq = 0
let logListReqSeq = 0
let logReqSeq = 0
let refreshSeq = 0

let activeSourcePromise: Promise<RefreshItemResult> | null = null
let activeHealthPromise: Promise<RefreshItemResult> | null = null
let activeSchedulerPromise: Promise<RefreshItemResult> | null = null
let activeLogListPromise: Promise<RefreshItemResult> | null = null
let activeLogContentPromise: Promise<RefreshItemResult> | null = null

let lastSourceResult: RefreshItemResult | null = null
let lastHealthResult: RefreshItemResult | null = null
let lastSchedulerResult: RefreshItemResult | null = null
let lastLogListResult: RefreshItemResult | null = null
let lastLogContentResult: RefreshItemResult | null = null

const settleLatest = async (
  initial: RefreshItemResult,
  getActive: () => Promise<RefreshItemResult> | null,
  getLast: () => RefreshItemResult | null,
): Promise<RefreshItemResult> => {
  let current = initial
  for (let i = 0; i < 10 && current.superseded; i++) {
    const active = getActive()
    if (active) {
      current = await active
    } else {
      const last = getLast()
      if (last) {
        current = last
      } else {
        break
      }
    }
  }
  return current
}

const formatNowClock = () => {
  try {
    return new Intl.DateTimeFormat('en-GB', {
      timeZone: 'Asia/Shanghai',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: false,
    }).format(new Date())
  } catch {
    const d = new Date()
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}:${String(d.getSeconds()).padStart(2, '0')}`
  }
}

const refreshFailureSummary = computed(() => {
  const failed: string[] = []
  if (sourceError.value) failed.push('数据通道')
  if (healthError.value) failed.push(`存储健康(${healthError.value})`)
  if (schedulerError.value) failed.push(`调度配置(${schedulerError.value})`)
  if (logsError.value) failed.push(`日志列表(${logsError.value})`)
  if (logContentError.value) failed.push(`日志内容(${logContentError.value})`)
  if (failed.length === 0) return ''
  const lastCap = healthCapturedAt.value || schedulerCapturedAt.value
  const staleNote = lastCap ? `；页面仍显示 ${lastCap} 采集的旧快照` : ''
  return `${failed.join('、')} 读取失败${staleNote}。`
})

const fetchSourceStatus = (): Promise<RefreshItemResult> => {
  const seq = ++sourceReqSeq
  const p = (async (): Promise<RefreshItemResult> => {
    try {
      const res = await api.get<{ status: string; data: SourceStatus }>('/api/market/source-status')
      if (seq !== sourceReqSeq) return { ok: false, superseded: true, label: '数据通道' }
      if (res.data?.status === 'success' && typeof res.data.data?.enabled === 'boolean') {
        sourceStatus.value = res.data.data
        sourceError.value = false
        lastSourceResult = { ok: true, label: '数据通道' }
        return lastSourceResult
      }
      sourceError.value = true
      lastSourceResult = { ok: false, label: '数据通道', error: '返回状态异常' }
      return lastSourceResult
    } catch (e: any) {
      if (seq !== sourceReqSeq) return { ok: false, superseded: true, label: '数据通道' }
      sourceError.value = true
      lastSourceResult = { ok: false, label: '数据通道', error: userMessage(e, '请求失败') }
      return lastSourceResult
    } finally {
      if (seq === sourceReqSeq) activeSourcePromise = null
    }
  })()
  activeSourcePromise = p
  return p
}

const fetchHealth = (): Promise<RefreshItemResult> => {
  const seq = ++healthReqSeq
  if (etlPollTimer) {
    clearTimeout(etlPollTimer)
    etlPollTimer = null
  }
  const p = (async (): Promise<RefreshItemResult> => {
    try {
      const res = await systemService.getDataHealth()
      if (seq !== healthReqSeq) return { ok: false, superseded: true, label: '存储健康' }
      if (res.data?.status === 'success') {
        health.value = res.data.data
        healthError.value = ''
        healthCapturedAt.value = formatNowClock()
        if (typeof res.data.data?.canonical_mode === 'boolean') {
          canonicalMode.value = res.data.data.canonical_mode
        }
        if (res.data.data?.etl_status === 'running') {
          etlPollTimer = setTimeout(fetchHealth, 5000)
        }
        lastHealthResult = { ok: true, label: '存储健康' }
        return lastHealthResult
      }
      const msg = (res.data as any)?.message || '返回状态异常'
      healthError.value = msg
      lastHealthResult = { ok: false, label: '存储健康', error: msg }
      return lastHealthResult
    } catch (e: any) {
      if (seq !== healthReqSeq) return { ok: false, superseded: true, label: '存储健康' }
      const msg = userMessage(e, '请求失败')
      healthError.value = msg
      lastHealthResult = { ok: false, label: '存储健康', error: msg }
      return lastHealthResult
    } finally {
      if (seq === healthReqSeq) activeHealthPromise = null
    }
  })()
  activeHealthPromise = p
  return p
}

const fetchScheduler = (): Promise<RefreshItemResult> => {
  const seq = ++schedulerReqSeq
  const p = (async (): Promise<RefreshItemResult> => {
    try {
      const res = await systemService.getSchedulerConfig()
      if (seq !== schedulerReqSeq) return { ok: false, superseded: true, label: '调度配置' }
      if (res.data?.status === 'success' && res.data.data) {
        if (typeof res.data.canonical_mode === 'boolean') {
          canonicalMode.value = res.data.canonical_mode
        }
        const raw = res.data.data as Record<string, any>
        const keys = Object.keys(raw).sort((a, b) => {
          const ia = JOB_ORDER.indexOf(a)
          const ib = JOB_ORDER.indexOf(b)
          if (ia === -1 && ib === -1) return a.localeCompare(b)
          if (ia === -1) return 1
          if (ib === -1) return -1
          return ia - ib
        })
        const rows: SchedulerRow[] = []
        const initMap: Record<string, { enabled: boolean; timeStr: string }> = {}
        for (const jobId of keys) {
          const cfg = raw[jobId]
          const timeStr = `${String(cfg.hour ?? 0).padStart(2, '0')}:${String(cfg.minute ?? 0).padStart(2, '0')}`
          const enabled = Boolean(cfg.enabled)
          rows.push({
            id: jobId,
            name: cfg.name || jobId,
            description: cfg.description || '',
            enabled,
            timeStr,
            lastRun: cfg.last_run || null,
            nextRun: cfg.next_run || null,
          })
          initMap[jobId] = { enabled, timeStr }
        }
        schedulerRows.value = rows
        initialSchedulerMap.value = initMap
        schedulerError.value = ''
        schedulerCapturedAt.value = formatNowClock()
        lastSchedulerResult = { ok: true, label: '调度配置' }
        return lastSchedulerResult
      }
      const msg = (res.data as any)?.message || '返回状态异常'
      schedulerError.value = msg
      lastSchedulerResult = { ok: false, label: '调度配置', error: msg }
      return lastSchedulerResult
    } catch (e: any) {
      if (seq !== schedulerReqSeq) return { ok: false, superseded: true, label: '调度配置' }
      const msg = userMessage(e, '请求失败')
      schedulerError.value = msg
      lastSchedulerResult = { ok: false, label: '调度配置', error: msg }
      return lastSchedulerResult
    } finally {
      if (seq === schedulerReqSeq) activeSchedulerPromise = null
    }
  })()
  activeSchedulerPromise = p
  return p
}

const fetchLogList = (): Promise<RefreshItemResult> => {
  const seq = ++logListReqSeq
  const p = (async (): Promise<RefreshItemResult> => {
    try {
      const res = await systemService.listLogs(30)
      if (seq !== logListReqSeq) return { ok: false, superseded: true, label: '日志列表' }
      if (res.data?.status === 'success' && Array.isArray(res.data.data)) {
        logFiles.value = res.data.data
        logsError.value = ''
        const firstLog = logFiles.value[0]
        if (!selectedLog.value && firstLog) {
          selectedLog.value = firstLog.name
        }
        lastLogListResult = { ok: true, label: '日志列表' }
        return lastLogListResult
      }
      const msg = (res.data as any)?.message || '返回状态异常'
      logsError.value = msg
      lastLogListResult = { ok: false, label: '日志列表', error: msg }
      return lastLogListResult
    } catch (e: any) {
      if (seq !== logListReqSeq) return { ok: false, superseded: true, label: '日志列表' }
      const msg = userMessage(e, '请求失败')
      logsError.value = msg
      // 兼容回退到 health.log_files
      if (Array.isArray(health.value?.log_files)) {
        logFiles.value = health.value.log_files
        const firstLog = logFiles.value[0]
        if (!selectedLog.value && firstLog) {
          selectedLog.value = firstLog.name
        }
      }
      lastLogListResult = { ok: false, label: '日志列表', error: msg }
      return lastLogListResult
    } finally {
      if (seq === logListReqSeq) activeLogListPromise = null
    }
  })()
  activeLogListPromise = p
  return p
}

const fetchLogContent = (): Promise<RefreshItemResult> => {
  if (!selectedLog.value) {
    logContentError.value = ''
    lastLogContentResult = { ok: true, label: '日志内容' }
    return Promise.resolve(lastLogContentResult)
  }
  const seq = ++logReqSeq
  const targetLog = selectedLog.value
  const targetTail = logTail.value
  logLoading.value = true
  const p = (async (): Promise<RefreshItemResult> => {
    try {
      const res = await systemService.getLog(targetLog, targetTail)
      if (seq !== logReqSeq) return { ok: false, superseded: true, label: '日志内容' }
      if (res.data?.status === 'success') {
        logLines.value = Array.isArray(res.data.lines) ? res.data.lines : []
        logTruncated.value = Boolean(res.data.truncated)
        logScannedLines.value = Number(res.data.scanned_lines ?? logLines.value.length)
        logTotalLines.value =
          res.data.total_lines === null || res.data.total_lines === undefined
            ? (logTruncated.value ? null : logLines.value.length)
            : Number(res.data.total_lines)
        logContentError.value = ''
        lastLogContentResult = { ok: true, label: '日志内容' }
        return lastLogContentResult
      } else {
        const msg = res.data?.message || '未知错误'
        logLines.value = [`读取日志失败: ${msg}`]
        logTruncated.value = false
        logScannedLines.value = 1
        logTotalLines.value = 1
        logContentError.value = msg
        lastLogContentResult = { ok: false, label: '日志内容', error: msg }
        return lastLogContentResult
      }
    } catch (e: any) {
      if (seq !== logReqSeq) return { ok: false, superseded: true, label: '日志内容' }
      const msg = userMessage(e, '请求失败')
      logLines.value = ['读取日志失败，请稍后重试']
      logTruncated.value = false
      logScannedLines.value = 1
      logTotalLines.value = 1
      logContentError.value = msg
      lastLogContentResult = { ok: false, label: '日志内容', error: msg }
      return lastLogContentResult
    } finally {
      if (seq === logReqSeq) {
        logLoading.value = false
        activeLogContentPromise = null
      }
    }
  })()
  activeLogContentPromise = p
  return p
}

const fetchAdvancedSettings = async () => {
  try {
    const res = await settingsService.getAll()
    if (res.data?.status === 'success') {
      const d = res.data.data || {}
      const etlSource = d.etl_source?.value || 'akshare'
      const industrySource = d.industry_source?.value || 'pytdx3'
      const llmBaseUrl = d.llm_base_url?.value || 'https://api.deepseek.com'
      const llmModel = d.llm_model?.value || 'deepseek-chat'
      dataSourceForm.value = {
        etlSource,
        industrySource,
        tushareToken: '',
        tushareTokenConfigured: Boolean(d.tushare_token?.has_value),
        llmBaseUrl,
        llmModel,
        llmApiKey: '',
        llmApiKeyConfigured: Boolean(d.llm_api_key?.has_value),
      }
      initialDataSource.value = { etlSource, industrySource, llmBaseUrl, llmModel }
    }
  } catch {
    // 静默降级
  }

  try {
    const kwRes = await settingsService.get('screenshot_keywords', { silentErrorToast: true })
    if (kwRes.data?.status === 'success' && kwRes.data.value) {
      const parsed = JSON.parse(kwRes.data.value)
      keywordRows.value = buildKeywordRows(parsed)
    } else {
      keywordRows.value = buildKeywordRows(DEFAULT_KEYWORDS)
    }
  } catch {
    keywordRows.value = buildKeywordRows(DEFAULT_KEYWORDS)
  }
  initialKeywordsJson.value = serializeKeywords(keywordRows.value)
}

const loadAll = async () => {
  loading.value = true
  try {
    await Promise.all([
      fetchSourceStatus(),
      fetchHealth(),
      fetchScheduler(),
      fetchLogList(),
      fetchAdvancedSettings(),
    ])
    if (selectedLog.value) {
      await fetchLogContent()
    }
    initialized.value = true
  } finally {
    loading.value = false
  }
}

const refresh = async () => {
  const myRefreshSeq = ++refreshSeq
  refreshing.value = true
  try {
    const tasks: Array<Promise<RefreshItemResult>> = [
      fetchSourceStatus().then((r) => settleLatest(r, () => activeSourcePromise, () => lastSourceResult)),
      fetchHealth().then((r) => settleLatest(r, () => activeHealthPromise, () => lastHealthResult)),
      fetchLogList().then((r) => settleLatest(r, () => activeLogListPromise, () => lastLogListResult)),
    ]
    // 仅在无未保存定时任务变更时刷新调度器配置，避免冲掉用户编辑
    if (schedulerDirtyCount.value === 0) {
      tasks.push(fetchScheduler().then((r) => settleLatest(r, () => activeSchedulerPromise, () => lastSchedulerResult)))
    }
    const results = await Promise.all(tasks)
    if (selectedLog.value) {
      const logRes = await fetchLogContent().then((r) =>
        settleLatest(r, () => activeLogContentPromise, () => lastLogContentResult),
      )
      results.push(logRes)
    } else {
      logContentError.value = ''
    }
    if (myRefreshSeq !== refreshSeq) return
    const anySuperseded = results.some(r => r.superseded)
    const failed = results.filter(r => !r.ok && !r.superseded)
    if (failed.length === 0) {
      if (!anySuperseded) {
        ElMessage.success('运维状态已刷新')
      }
    } else if (failed.length === results.length) {
      ElMessage.error('运维状态刷新失败，请检查后端连接或权限后重试')
    } else {
      ElMessage.warning(`部分运维状态刷新失败（${failed.map(f => f.label).join('、')}），其余项已更新`)
    }
  } finally {
    if (myRefreshSeq === refreshSeq) {
      refreshing.value = false
    }
  }
}

// ── 关键词编辑 ──
const removeKeyword = (row: KwRow, idx: number) => {
  row.keywords.splice(idx, 1)
}

const confirmAddKeyword = (row: KwRow) => {
  const kw = row._newKw.trim()
  if (kw && !row.keywords.includes(kw)) {
    row.keywords.push(kw)
  }
  row._adding = false
  row._newKw = ''
}

const resetDefaultKeywords = () => {
  keywordRows.value = buildKeywordRows(DEFAULT_KEYWORDS)
  ElMessage.info('已恢复默认关键词，点击顶栏「保存运维配置」生效')
}

// ── 复制日志 ──
const copyLog = async () => {
  if (!filteredLogText.value) return
  try {
    await navigator.clipboard.writeText(filteredLogText.value)
    ElMessage.success('已复制当前日志内容')
  } catch {
    ElMessage.error('复制失败，请手动选中复制')
  }
}

// ── 备份与恢复 ──
const downloadBackup = async () => {
  backupDownloading.value = true
  try {
    const res = await api.get('/api/system/backup', { responseType: 'blob', timeout: 300000 })
    const blob = new Blob([res.data], { type: 'application/zip' })
    const url = window.URL.createObjectURL(blob)
    const link = document.createElement('a')
    const disposition = res.headers['content-disposition'] || ''
    const match = disposition.match(/filename=([^;]+)/i)
    const filename = match?.[1]?.replace(/"/g, '') || 'backup.zip'
    link.href = url
    link.download = filename
    document.body.appendChild(link)
    link.click()
    document.body.removeChild(link)
    window.URL.revokeObjectURL(url)
    ElMessage.success(`备份已下载：${filename}`)
  } catch (e: any) {
    ElMessage.error('下载备份失败: ' + userMessage(e, '请稍后重试'))
  } finally {
    backupDownloading.value = false
  }
}

const handleRestore = async (file: any) => {
  let loadingMsg: { close: () => void } | null = null
  try {
    await ElMessageBox.confirm(
      '恢复操作将覆盖当前所有用户数据（数据库和配置），确定要继续吗？',
      '高风险操作确认',
      {
        confirmButtonText: '确定恢复',
        cancelButtonText: '取消',
        type: 'warning',
      },
    )

    restoring.value = true
    const formData = new FormData()
    formData.append('file', file.raw)

    loadingMsg = ElMessage({
      message: '正在校验并恢复数据，请稍候…',
      type: 'info',
      duration: 0,
    })

    const res = await api.post('/api/system/restore', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
      timeout: 300000,
    })

    const skipped = Array.isArray(res.data?.skipped_members) ? res.data.skipped_members : []
    if (res.data?.status === 'success') {
      ElMessage.success(res.data.message)
      if (skipped.length > 0) {
        ElMessage.warning(`已跳过 ${skipped.length} 个非白名单成员：${skipped.slice(0, 5).join('、')}${skipped.length > 5 ? ' 等' : ''}`)
      }
      restoreRestartMessage.value = res.data.message || '备份已暂存，请尽快重启后端使其生效'
      await fetchHealth()
    } else if (res.data?.status === 'warning') {
      const skipHint = skipped.length > 0
        ? `（已跳过 ${skipped.length} 个非白名单成员：${skipped.slice(0, 5).join('、')}${skipped.length > 5 ? ' 等' : ''}）`
        : ''
      ElMessage.warning((res.data?.message || '未找到可恢复的白名单文件') + skipHint)
    } else {
      ElMessage.error(res.data?.message || '恢复失败')
    }
  } catch (e: any) {
    if (e !== 'cancel' && e !== 'close') {
      ElMessage.error('恢复操作失败: ' + userMessage(e, '请检查备份文件'))
    }
  } finally {
    restoring.value = false
    loadingMsg?.close()
  }
}

// ── 统一保存 & 重置（供 SystemSettings.vue 顶栏调用） ──
const reset = () => {
  for (const job of schedulerRows.value) {
    const init = initialSchedulerMap.value[job.id]
    if (init) {
      job.enabled = init.enabled
      job.timeStr = init.timeStr
    }
  }
  dataSourceForm.value.etlSource = initialDataSource.value.etlSource
  dataSourceForm.value.industrySource = initialDataSource.value.industrySource
  dataSourceForm.value.tushareToken = ''
  dataSourceForm.value.llmBaseUrl = initialDataSource.value.llmBaseUrl
  dataSourceForm.value.llmModel = initialDataSource.value.llmModel
  dataSourceForm.value.llmApiKey = ''
  if (initialKeywordsJson.value) {
    try {
      keywordRows.value = buildKeywordRows(JSON.parse(initialKeywordsJson.value))
    } catch {
      keywordRows.value = buildKeywordRows(DEFAULT_KEYWORDS)
    }
  }
  ElMessage.info('已重置未保存的运维配置更改')
}

const save = async (): Promise<boolean> => {
  if (!hasChanges.value) {
    ElMessage.info('当前运维配置暂无更改')
    return true
  }
  saving.value = true
  try {
    const savedParts: string[] = []

    if (schedulerDirtyCount.value > 0) {
      const payload: Record<string, { hour: number; minute: number; enabled: boolean }> = {}
      for (const job of schedulerRows.value) {
        const [h = 0, m = 0] = (job.timeStr || '00:00').split(':').map(Number)
        payload[job.id] = { hour: h, minute: m, enabled: job.enabled }
      }
      const res = await systemService.updateSchedulerConfig({ config: payload })
      if (res.data?.status !== 'success') {
        throw new Error(res.data?.message || '保存定时任务配置失败')
      }
      savedParts.push('定时任务')
    }

    if (dataSourceDirty.value) {
      const nextLlmBaseUrl = dataSourceForm.value.llmBaseUrl.trim() || 'https://api.deepseek.com'
      const nextLlmModel = dataSourceForm.value.llmModel.trim() || 'deepseek-chat'
      const llmChanged =
        nextLlmBaseUrl !== initialDataSource.value.llmBaseUrl ||
        nextLlmModel !== initialDataSource.value.llmModel ||
        dataSourceForm.value.llmApiKey.trim().length > 0
      const dsPayload: Record<string, string> = {
        etl_source: dataSourceForm.value.etlSource,
        industry_source: dataSourceForm.value.industrySource,
      }
      if (llmChanged) {
        dsPayload.llm_base_url = nextLlmBaseUrl
        dsPayload.llm_model = nextLlmModel
      }
      if (dataSourceForm.value.tushareToken.trim()) {
        dsPayload.tushare_token = dataSourceForm.value.tushareToken.trim()
      }
      if (dataSourceForm.value.llmApiKey.trim()) {
        dsPayload.llm_api_key = dataSourceForm.value.llmApiKey.trim()
      }
      const res = await settingsService.updateAll(dsPayload)
      if (res.data?.status !== 'success') {
        throw new Error(res.data?.message || '保存数据源与 AI 配置失败')
      }
      if (dsPayload.tushare_token) {
        dataSourceForm.value.tushareTokenConfigured = true
      }
      if (dsPayload.llm_api_key) {
        dataSourceForm.value.llmApiKeyConfigured = true
      }
      dataSourceForm.value.tushareToken = ''
      dataSourceForm.value.llmApiKey = ''
      dataSourceForm.value.llmBaseUrl = nextLlmBaseUrl
      dataSourceForm.value.llmModel = nextLlmModel
      initialDataSource.value = {
        etlSource: dataSourceForm.value.etlSource,
        industrySource: dataSourceForm.value.industrySource,
        llmBaseUrl: nextLlmBaseUrl,
        llmModel: nextLlmModel,
      }
      savedParts.push('AI 与数据源配置')
    }

    if (keywordsDirty.value) {
      const kwJson = serializeKeywords(keywordRows.value)
      const res = await settingsService.update('screenshot_keywords', kwJson)
      if (res.data?.status !== 'success') {
        throw new Error(res.data?.message || '保存截图关键词失败')
      }
      initialKeywordsJson.value = kwJson
      savedParts.push('截图关键词')
    }

    if (savedParts.includes('定时任务')) {
      await fetchScheduler()
    }
    ElMessage.success(`运维配置已保存（${savedParts.join('、')}）`)
    return true
  } catch (e: any) {
    ElMessage.error(userMessage(e, e?.message || '保存运维配置失败'))
    return false
  } finally {
    saving.value = false
  }
}

onMounted(loadAll)

onUnmounted(() => {
  if (etlPollTimer) {
    clearTimeout(etlPollTimer)
    etlPollTimer = null
  }
})

defineExpose({
  hasChanges,
  changeCount,
  loading,
  saving,
  save,
  reset,
  refresh,
})
</script>

<style scoped>
.ops-root {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.mono {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}

/* ── 顶部说明条（与 StrategyParamsWorkspace 统一） ── */
.ops-intro-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}
.ops-intro-text {
  margin: 0;
  font-size: 12.5px;
  color: var(--text-secondary);
}
.ops-intro-text strong {
  color: var(--text-color);
  font-weight: 600;
}
.ops-intro-actions {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}
.ops-link-btn {
  padding: 5px 11px;
  border-radius: 8px;
  border: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.04);
  color: var(--text-color);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  font-family: inherit;
  transition: all 0.15s ease;
}
.ops-link-btn:hover:not(:disabled) {
  background: rgba(255, 255, 255, 0.09);
  border-color: var(--primary-color);
}
.ops-link-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.ops-link-btn--accent {
  color: var(--primary-color);
}
[data-theme="light"] .ops-link-btn {
  background: rgba(15, 23, 42, 0.03);
}

/* ── 待重启警示条 ── */
.ops-banner-warn {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 14px;
  border-radius: 10px;
  background: rgba(245, 158, 11, 0.12);
  border: 1px solid rgba(245, 158, 11, 0.35);
  color: var(--text-color);
  font-size: 12.5px;
}
.ops-banner-badge {
  flex-shrink: 0;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(245, 158, 11, 0.22);
  color: #f59e0b;
  font-size: 11px;
  font-weight: 600;
}

/* ── 全站 .dcs-grid-3 / .dcs-kpi-card / .dcs-panel 规范 ── */
.dcs-grid-3 {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 14px;
}
.dcs-kpi-card {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 16px 18px;
  border-radius: 12px;
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  box-shadow: var(--glass-shadow);
}
.dcs-kpi-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.dcs-kpi-label {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-secondary);
}
.dcs-kpi-primary {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 22px;
  font-weight: 700;
  color: var(--text-color);
  letter-spacing: -0.02em;
}
.dcs-kpi-primary small {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-muted);
}
.dcs-kpi-meta {
  font-size: 12px;
  color: var(--text-secondary);
}
.dcs-kpi-meta strong {
  color: var(--text-color);
}
.dcs-kpi-foot {
  margin: 0;
  font-size: 11.5px;
  color: var(--text-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.dcs-pill {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  white-space: nowrap;
}
.pill-ok {
  background: rgba(34, 197, 94, 0.14);
  color: #22c55e;
}
.pill-warn {
  background: rgba(245, 158, 11, 0.15);
  color: #f59e0b;
}
.pill-pos {
  background: rgba(239, 68, 68, 0.14);
  color: #ef4444;
}
.pill-info {
  background: rgba(59, 130, 246, 0.14);
  color: #3b82f6;
}
.pill-neutral {
  background: rgba(148, 163, 184, 0.14);
  color: var(--text-secondary);
}

.dcs-panel {
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 12px;
  padding: 18px 20px;
  box-shadow: var(--glass-shadow);
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.dcs-panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}
.dcs-panel-title {
  font-size: 14.5px;
  font-weight: 600;
  color: var(--text-color);
}
.dcs-panel-sub {
  font-size: 12px;
  color: var(--text-muted);
}
.ops-head-left {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.ops-dirty-dot {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(245, 158, 11, 0.16);
  color: #f59e0b;
}

/* ── 每日自动化流水线 + 宿主机发布：左右并排等高卡片 ── */
.ops-pipeline-pair {
  display: grid;
  grid-template-columns: minmax(0, 1.18fr) minmax(0, 0.82fr);
  gap: 14px;
  align-items: stretch;
}
.ops-pair-card {
  height: 100%;
  box-sizing: border-box;
}
.ops-pipeline-list {
  display: flex;
  flex-direction: column;
  gap: 0;
  border: 1px solid var(--border-color);
  border-radius: 10px;
  overflow: hidden;
  background: rgba(255, 255, 255, 0.015);
}
[data-theme="light"] .ops-pipeline-list {
  background: rgba(15, 23, 42, 0.015);
}
.ops-pipe-row {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 9px 12px;
  border-bottom: 1px solid var(--border-color);
  transition: background 0.15s ease;
}
.ops-pipe-row:last-child {
  border-bottom: none;
}
.ops-pipe-row:hover {
  background: rgba(255, 255, 255, 0.03);
}
[data-theme="light"] .ops-pipe-row:hover {
  background: rgba(15, 23, 42, 0.03);
}
.ops-pipe-row.is-disabled {
  opacity: 0.6;
}
.ops-pipe-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.ops-pipe-right {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.ops-pipe-sub {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  font-size: 11.5px;
}
.ops-pipe-desc {
  color: var(--text-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}
.ops-pipe-last {
  color: var(--text-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 45%;
  flex-shrink: 0;
}
.ops-trace-stack {
  display: flex;
  flex-direction: column;
  gap: 12px;
  flex: 1;
}
.ops-trace-jobs {
  padding-top: 10px;
  border-top: 1px dashed var(--border-color);
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.ops-trace-jobs-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}
.ops-job-card-title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.ops-schedule-badge {
  flex-shrink: 0;
  padding: 1px 7px;
  border-radius: 6px;
  font-size: 11.5px;
  font-weight: 600;
  background: rgba(59, 130, 246, 0.12);
  color: var(--primary-color);
  border: 1px solid rgba(59, 130, 246, 0.22);
}
.ops-job-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-color);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.ops-next-run {
  font-size: 11.5px;
  color: var(--text-muted);
  white-space: nowrap;
  flex-shrink: 0;
}

/* ── 存储健康 ── */
.ops-inline-alert {
  margin-bottom: 2px;
}
.ops-storage-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
  align-items: stretch;
}
.ops-subcard {
  padding: 14px 16px;
  border-radius: 10px;
  border: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.02);
  display: flex;
  flex-direction: column;
  gap: 8px;
}
[data-theme="light"] .ops-subcard {
  background: rgba(15, 23, 42, 0.018);
}
.ops-subcard-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-color);
  padding-bottom: 8px;
  border-bottom: 1px solid rgba(148, 163, 184, 0.12);
}
.ops-db-title {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.ops-db-role {
  font-size: 11px;
  font-weight: 400;
  color: var(--text-muted);
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
}
.ops-size-pill {
  flex-shrink: 0;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--text-secondary);
  background: rgba(148, 163, 184, 0.14);
}
.ops-size-pill--accent {
  color: #22c55e;
  background: rgba(34, 197, 94, 0.14);
}
.ops-size-tag {
  font-size: 11.5px;
  font-weight: 500;
  color: var(--text-secondary);
}

/* ── 横向关键文件条 ── */
.ops-files-strip {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  padding: 10px 14px;
  border-radius: 10px;
  border: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.018);
}
[data-theme="light"] .ops-files-strip {
  background: rgba(15, 23, 42, 0.018);
}
.ops-files-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
  white-space: nowrap;
}
.ops-files-chips {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  flex: 1;
}
.ops-file-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 8px;
  border: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.03);
  font-size: 11.5px;
}
[data-theme="light"] .ops-file-chip {
  background: rgba(255, 255, 255, 0.75);
}
.ops-file-chip.is-missing {
  border-color: rgba(239, 68, 68, 0.35);
}
.ops-file-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex-shrink: 0;
}
.ops-file-dot.is-ok {
  background: #22c55e;
}
.ops-file-dot.is-err {
  background: #ef4444;
}
.ops-file-dot.is-muted {
  background: #94a3b8;
}
.ops-file-meta {
  color: var(--text-muted);
  font-size: 11px;
}

/* ── 宿主机发布与作业轨迹 ── */
.ops-single-col {
  display: block;
}
.ops-trace-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 6px 18px;
}

/* ── 终端日志外壳 ── */
.ops-terminal {
  border-radius: 10px;
  border: 1px solid var(--border-color);
  overflow: hidden;
  background: rgba(0, 0, 0, 0.42);
}
[data-theme="light"] .ops-terminal {
  background: #f8fafc;
}
.ops-terminal-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 7px 12px;
  background: rgba(255, 255, 255, 0.04);
  border-bottom: 1px solid var(--border-color);
  font-size: 11.5px;
}
[data-theme="light"] .ops-terminal-bar {
  background: rgba(15, 23, 42, 0.04);
}
.ops-terminal-left {
  display: inline-flex;
  align-items: center;
  gap: 7px;
}
.ops-terminal-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #22c55e;
}
.ops-terminal-file {
  font-weight: 600;
  color: var(--text-color);
}
.ops-log-box {
  margin: 0;
  background: transparent;
  color: rgba(196, 224, 196, 0.9);
  font-family: 'SF Mono', 'JetBrains Mono', 'Fira Code', 'Consolas', monospace;
  font-size: 11.5px;
  line-height: 1.65;
  padding: 12px 14px;
  border: 0;
  max-height: 340px;
  overflow-y: auto;
  white-space: pre-wrap;
  word-break: break-all;
}
[data-theme="light"] .ops-log-box {
  background: transparent;
  color: #1e293b;
}

/* ── 备份卡片对齐 ── */
.ops-backup-card {
  padding: 16px 18px;
  border-radius: 10px;
  border: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.025);
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 12px;
  align-items: flex-start;
}
.ops-backup-card--safe {
  border-color: rgba(59, 130, 246, 0.25);
}
.ops-backup-copy {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.ops-kv-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  padding: 4px 0;
  font-size: 12px;
  color: var(--text-secondary);
  border-bottom: 1px solid rgba(148, 163, 184, 0.12);
}
.ops-kv-row:last-child {
  border-bottom: none;
}
.ops-kv-row span:last-child {
  color: var(--text-color);
  font-weight: 500;
  text-align: right;
}
.ops-fname {
  font-size: 11.5px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ops-file-ok {
  font-size: 11.5px;
  white-space: nowrap;
}
.is-stale {
  color: #ef4444 !important;
}
.ops-table-counts {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 6px;
}
.ops-table-chip {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 5px 8px;
  border-radius: 7px;
  background: rgba(255, 255, 255, 0.03);
  border: 1px solid rgba(148, 163, 184, 0.12);
  font-size: 11.5px;
}
[data-theme="light"] .ops-table-chip {
  background: rgba(255, 255, 255, 0.7);
}
.ops-table-name {
  color: var(--text-secondary);
}

/* ── 日志查看器 ── */
.ops-log-meta {
  font-size: 11.5px;
  color: var(--text-muted);
}
.ops-log-toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.ops-log-select {
  width: 280px;
}
.ops-tail-select {
  width: 120px;
}
.ops-log-filter {
  width: 160px;
}
.ops-log-box {
  margin: 0;
  background: rgba(0, 0, 0, 0.42);
  color: rgba(196, 224, 196, 0.88);
  font-family: 'SF Mono', 'JetBrains Mono', 'Fira Code', 'Consolas', monospace;
  font-size: 11.5px;
  line-height: 1.65;
  padding: 12px 14px;
  border-radius: 8px;
  border: 1px solid var(--border-color);
  max-height: 360px;
  overflow-y: auto;
  white-space: pre-wrap;
  word-break: break-all;
}
[data-theme="light"] .ops-log-box {
  background: #f8fafc;
  color: #1e293b;
}

/* ── 备份与恢复 ── */
.ops-danger-panel {
  border-color: rgba(239, 68, 68, 0.25);
}
.ops-backup-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}
.ops-backup-card {
  padding: 14px 16px;
  border-radius: 10px;
  border: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.025);
  display: flex;
  flex-direction: column;
  gap: 8px;
  align-items: flex-start;
}
[data-theme="light"] .ops-backup-card {
  background: rgba(15, 23, 42, 0.02);
}
.ops-backup-card--danger {
  border-color: rgba(239, 68, 68, 0.25);
}
.ops-backup-card h4 {
  margin: 0;
  font-size: 13.5px;
  color: var(--text-color);
}
.ops-backup-card p {
  margin: 0;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.5;
}
.ops-danger-copy {
  color: #ef4444 !important;
}

/* ── 折叠高级配置 ── */
.ops-collapse-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  width: 100%;
  padding: 0;
  border: 0;
  background: transparent;
  cursor: pointer;
  font-family: inherit;
  text-align: left;
}
.ops-collapse-sub {
  font-size: 12px;
  color: var(--text-muted);
}
.ops-collapse-toggle {
  font-size: 12px;
  color: var(--text-secondary);
  white-space: nowrap;
}
.ops-advanced-body {
  display: flex;
  flex-direction: column;
  gap: 16px;
  padding-top: 12px;
  border-top: 1px solid var(--border-color);
}
.ops-adv-block {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.ops-adv-title-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.ops-adv-title-row h4 {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-color);
}
.ops-adv-note {
  font-size: 11.5px;
  color: var(--text-muted);
}
.ops-adv-form :deep(.el-form-item) {
  margin-bottom: 10px;
}
.ops-kw-list {
  display: flex;
  flex-direction: column;
  border: 1px solid var(--border-color);
  border-radius: 8px;
  overflow: hidden;
}
.ops-kw-row {
  display: grid;
  grid-template-columns: 88px minmax(0, 1fr);
  align-items: center;
  gap: 10px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--border-color);
}
.ops-kw-row:last-child {
  border-bottom: none;
}
.ops-kw-type {
  display: flex;
  justify-content: center;
}
.ops-kw-tags {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}
.ops-add-kw-btn {
  height: 22px;
  padding: 0 8px;
  font-size: 11.5px;
}

.ops-empty-hint {
  font-size: 12.5px;
  color: var(--text-muted);
  padding: 12px 0;
  text-align: center;
}

/* ── 宿主机发布与作业轨迹 ── */
.ops-two-col {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}
.ops-trace-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.ops-trace-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 5px 0;
  border-bottom: 1px solid rgba(148, 163, 184, 0.12);
  font-size: 12px;
}
.ops-trace-row:last-child {
  border-bottom: none;
}
.ops-trace-main {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}
.ops-trace-date {
  font-weight: 600;
  color: var(--text-color);
  white-space: nowrap;
}
.ops-trace-meta,
.ops-trace-detail {
  color: var(--text-muted);
  font-size: 11.5px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ops-trace-time {
  font-size: 11.5px;
  color: var(--text-secondary);
  white-space: nowrap;
  flex-shrink: 0;
}

@media (max-width: 1080px) {
  .dcs-grid-3,
  .ops-storage-grid,
  .ops-two-col,
  .ops-pipeline-pair {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 760px) {
  .ops-backup-grid {
    grid-template-columns: 1fr;
  }
  .ops-log-select,
  .ops-tail-select,
  .ops-log-filter {
    width: 100%;
  }
}
</style>
