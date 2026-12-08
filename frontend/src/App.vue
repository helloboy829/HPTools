<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import LocalExecution from './LocalExecution.vue'
import EffectDetails from './EffectDetails.vue'
import RequestLab from './RequestLab.vue'
import DatasetManager from './DatasetManager.vue'
import TokenizerProfiles from './TokenizerProfiles.vue'
import WorkflowEditor from './WorkflowEditor.vue'

const statuses = {
  completed: '已结束',
  interrupted: '已中断',
  failed: '运行失败',
  running: '未写入终态',
  unavailable: '日志不可读',
}
const view = ref('runs')
const selectedJob = ref(null)
function selectJob(file) {
  selectedJob.value = { file }
  view.value = 'runs'
}
const runs = ref([])
const cursorStack = ref([null])
const nextCursor = ref(null)
const selected = ref(null)
const report = ref(null)
const listLoading = ref(true)
const reportLoading = ref(false)
const listError = ref('')
const reportError = ref(null)
const page = computed(() => cursorStack.value.length)
let listRequest
let reportRequest

const integer = new Intl.NumberFormat('zh-CN')
const decimal = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 })
const number = (value, format = integer) => value == null ? '—' : format.format(value)
const percent = value => value == null ? '—' : `${decimal.format(value * 100)}%`
const metrics = computed(() => {
  const data = report.value
  if (!data) return []
  if (data.test_kind === 'effect') {
    return [
      ['采集完成', `${number(data.completed_cases)} / ${number(data.case_count)}`, '逻辑用例'],
      ['失败用例', number(data.failed_cases), '最终执行结果'],
      ['尝试总数', number(data.total_attempts), `含 ${number(data.retry_attempts)} 次重试`],
      ['HTTP 请求', number(data.http_requests), '实际网络尝试'],
    ]
  }
  return [
    ['完成事务', number(data.completed_count), `已派发 ${number(data.scheduled_count)}`],
    ['成功事务', number(data.success_count), `失败 ${number(data.failed_count)}`],
    ['事务吞吐', number(data.transactions_per_second, decimal),
      data.transactions_per_second == null ? '缺少连续计时' : '事务 / 秒'],
    ['P95 时延', number(data.latency_ms.p95, decimal), `毫秒 · ${number(data.latency_ms.sample_count)} 个样本`],
  ]
})

async function get(path, signal) {
  const response = await fetch(path, { signal })
  const payload = await response.json()
  if (!response.ok) throw (payload.error ?? new Error('Unable to load history'))
  return payload
}

async function selectRun(runId) {
  reportRequest?.abort()
  selected.value = runId
  report.value = null
  reportError.value = null
  reportLoading.value = Boolean(runId)
  if (!runId) return
  const request = new AbortController()
  reportRequest = request
  try {
    report.value = await get(`/api/v1/runs/${encodeURIComponent(runId)}/report`, request.signal)
  } catch (error) {
    if (!request.signal.aborted) {
      const states = {
        RUN_NOT_FINALIZED: { title: '运行日志尚未写入终态', text: '运行结束后，可点「刷新记录」重新读取结果。' },
        RUN_NOT_FOUND: { title: '没有可用的运行记录', text: '如果任务在初始化期间停止，本次可能还没有生成报告。' },
      }
      reportError.value = states[error.code] ?? { title: '报告暂时不可用', text: '请检查本地运行记录后刷新重试。' }
    }
  } finally {
    if (!request.signal.aborted) reportLoading.value = false
  }
}

async function loadPage(cursors = cursorStack.value, reportId = null) {
  listRequest?.abort()
  const request = new AbortController()
  listRequest = request
  listLoading.value = true
  listError.value = ''
  const cursor = cursors.at(-1)
  const params = new URLSearchParams({ limit: '12' })
  if (cursor) params.set('cursor', cursor)
  try {
    const payload = await get(`/api/v1/runs?${params}`, request.signal)
    runs.value = payload.items
    nextCursor.value = payload.next_cursor
    cursorStack.value = cursors
    const kept = runs.value.find(({ run_id }) => run_id === selected.value)
    void selectRun(reportId ?? kept?.run_id ?? runs.value[0]?.run_id ?? null)
  } catch {
    if (!request.signal.aborted) listError.value = '读取运行列表失败，请刷新重试。'
  } finally {
    if (!request.signal.aborted) listLoading.value = false
  }
}

onMounted(() => loadPage())
onUnmounted(() => {
  listRequest?.abort()
  reportRequest?.abort()
})
</script>

<template>
  <header class="topbar">
    <div class="topbar-inner">
      <div class="brand"><span class="brand-mark" aria-hidden="true">AP</span><strong>AI-PERF</strong></div>
      <nav class="topnav" aria-label="主导航">
        <button type="button" :aria-current="view === 'runs' ? 'page' : undefined" @click="view = 'runs'">本机测试</button>
        <button type="button" :aria-current="view === 'requests' ? 'page' : undefined" @click="view = 'requests'">请求调试</button>
        <button type="button" :aria-current="view === 'datasets' ? 'page' : undefined" @click="view = 'datasets'">数据集</button>
        <button type="button" :aria-current="view === 'workflow' ? 'page' : undefined" @click="view = 'workflow'">工作流</button>
        <button type="button" :aria-current="view === 'tokenizers' ? 'page' : undefined" @click="view = 'tokenizers'">模型资源</button>
      </nav>
      <span class="workspace"><span class="dot" aria-hidden="true"></span> 本机</span>
    </div>
  </header>

  <main class="layout">
    <RequestLab v-show="view === 'requests'" @job-selected="selectJob" />
    <DatasetManager v-if="view === 'datasets'" />
    <WorkflowEditor v-if="view === 'workflow'" @job-selected="selectJob" />
    <TokenizerProfiles v-if="view === 'tokenizers'" />
    <div v-show="view === 'runs'">
      <div class="page-heading">
        <div>
          <h1>效果与性能测试</h1>
          <p>执行本机测试，查看采集与性能报告。</p>
        </div>
        <button class="button" type="button" :disabled="listLoading" @click="loadPage()">
          {{ listLoading ? '读取中…' : '刷新记录' }}
        </button>
      </div>

      <LocalExecution :selected-job="selectedJob" @report="(id) => loadPage(cursorStack, id)" />

      <div class="history-grid">
        <aside class="panel sidebar" aria-labelledby="list-title" :aria-busy="listLoading">
          <div class="section-heading">
            <h2 id="list-title">运行记录</h2>
            <span>按 ID 排序</span>
          </div>
          <p v-if="listError" class="list-note" role="alert">{{ listError }}</p>
          <p v-else-if="!runs.length" class="list-note">
            {{ listLoading ? '正在读取记录…' : '这一页还没有运行记录。' }}
          </p>
          <ul v-else class="run-list" aria-label="运行记录">
            <li v-for="run in runs" :key="run.run_id">
              <button type="button" class="run-item" :aria-current="selected === run.run_id ? 'true' : undefined"
                @click="selectRun(run.run_id)">
                <span class="run-id">{{ run.run_id }}</span>
                <span class="run-state" :class="run.status"><span class="dot" aria-hidden="true"></span>{{ statuses[run.status] }}</span>
              </button>
            </li>
          </ul>
          <div v-if="page > 1 || nextCursor" class="pagination" aria-label="运行记录分页">
            <button type="button" class="button" :disabled="page === 1 || listLoading"
              @click="loadPage(cursorStack.slice(0, -1))">上一页</button>
            <span>第 {{ page }} 页</span>
            <button type="button" class="button" :disabled="!nextCursor || listLoading"
              @click="loadPage([...cursorStack, nextCursor])">下一页</button>
          </div>
        </aside>

        <section class="panel report" aria-label="运行报告" :aria-busy="reportLoading">
          <template v-if="report">
            <div class="report-heading">
              <div>
                <div class="eyebrow">{{ report.test_kind === 'effect' ? '效果采集' : '性能测试' }}</div>
                <h2 class="report-id">{{ report.run_id }}</h2>
              </div>
              <span class="pill" :class="report.status"><span class="dot" aria-hidden="true"></span>{{ statuses[report.status] }}</span>
            </div>

            <dl class="metrics" aria-label="关键指标">
              <div v-for="[label, value, hint] in metrics" :key="label" class="metric">
                <dt>{{ label }}</dt><dd>{{ value }}</dd><small>{{ hint }}</small>
              </div>
            </dl>

            <div v-if="report.test_kind === 'effect'" class="details">
              <div class="detail-title"><h3>用例覆盖</h3><span>答案未评估</span></div>
              <progress v-if="report.case_count > 0" :max="report.case_count" :value="report.completed_cases"
                :aria-label="`采集完成 ${report.completed_cases} / ${report.case_count}`"></progress>
              <dl class="facts">
                <div><dt>已采集</dt><dd>{{ number(report.completed_cases) }}</dd></div>
                <div><dt>失败</dt><dd>{{ number(report.failed_cases) }}</dd></div>
                <div><dt>中断</dt><dd>{{ number(report.interrupted_cases) }}</dd></div>
                <div><dt>未开始</dt><dd>{{ number(report.not_started_cases) }}</dd></div>
              </dl>
              <p class="muted">登记产物 {{ number(report.recorded_artifact_bytes) }} 字节。完整性可通过采集包导出校验。</p>
            </div>
            <div v-else class="details">
              <div class="detail-title"><h3>事务时延</h3><span>毫秒</span></div>
              <dl class="facts">
                <div v-for="percent in [50, 90, 95, 99]" :key="percent">
                  <dt>P{{ percent }}</dt><dd>{{ number(report.latency_ms[`p${percent}`], decimal) }}</dd>
                </div>
              </dl>
              <p class="muted">使用最近秩法统计已完成事务，包含失败，排除取消。</p>
              <div class="detail-title separated"><h3>执行口径</h3>
                <span>{{ report.measurement_scope === 'call_only' ? '仅业务调用' : '完整链路' }}</span>
              </div>
              <dl class="facts">
                <div><dt>正式 HTTP</dt><dd>{{ number(report.http_requests) }}</dd></div>
                <div><dt>准备 HTTP</dt><dd>{{ number(report.preparation_http_requests) }}</dd></div>
                <div><dt>取消事务</dt><dd>{{ number(report.cancelled_count) }}</dd></div>
                <div><dt>未确认尝试</dt><dd>{{ number(report.uncertain_attempts) }}</dd></div>
              </dl>
              <div class="detail-title separated"><h3>流式生成指标</h3><span>{{ report.generation_observation_count ? `已观测 ${report.generation_observation_count} 个步骤` : '未配置 SSE Profile' }}</span></div>
              <dl class="facts">
                <div><dt>平均 TTFT</dt><dd>{{ number(report.ttft_ms, decimal) }} ms</dd></div>
                <div><dt>TTFT 覆盖率</dt><dd>{{ percent(report.ttft_coverage) }}</dd></div>
                <div><dt>估算 TPOT</dt><dd>{{ number(report.token_timing?.estimated_tpot_mean_ms, decimal) }} ms</dd></div>
                <div><dt>实测 ITL</dt><dd>{{ number(report.token_timing?.measured_itl_mean_ms, decimal) }} ms</dd></div>
                <div><dt>输出 Token（报告计数）</dt><dd>{{ number(report.output_tokens?.reported_count_sum) }}</dd></div>
                <div><dt>生成窗 Token/s</dt><dd>{{ number(report.output_tokens?.generation_token_per_second, decimal) }}</dd></div>
                <div><dt>Token 来源</dt><dd>{{ Object.entries(report.output_tokens?.source_counts ?? {}).map(([source, count]) => `${source}: ${count}`).join('；') || '不可测' }}</dd></div>
              </dl>
              <p class="muted">{{ report.ttft_unavailable_reason ? `TTFT 不可测原因：${report.ttft_unavailable_reason}` : 'TTFT 为已观测生成步骤的平均值。' }} Token 吞吐及范围按报告的计数来源解释；若仅有块级事件，不会冒称逐 Token 实测 ITL。</p>
              <div v-if="Object.keys(report.cv_metrics ?? {}).length" class="detail-title separated"><h3>CV / 图像与视频工作量</h3><span>显式数据集事实，不含视觉 Token 推测</span></div>
              <section v-for="(cv, stepId) in (report.cv_metrics ?? {})" :key="stepId" class="cv-report">
                <h4>步骤 {{ stepId }}</h4>
                <dl class="facts">
                  <div><dt>CV 请求 / 秒</dt><dd>{{ number(cv.requests_per_second, decimal) }} · 实际尝试 {{ number(cv.observation_count) }} / 计划 {{ percent(cv.observation_coverage) }}；未尝试 {{ number(cv.not_attempted_observations) }}</dd></div>
                  <div><dt>CV 步骤状态</dt><dd>完成 {{ number(cv.completed_steps) }} · 失败 {{ number(cv.failed_steps) }} · 中断 {{ number(cv.interrupted_steps) }} · 跳过 {{ number(cv.skipped_steps) }} · 未记录 {{ number(cv.unrecorded_steps) }}</dd></div>
                  <div><dt>图片数 / 覆盖</dt><dd>{{ number(cv.images?.total) }} / {{ percent(cv.images?.coverage) }}</dd></div>
                  <div><dt>输入图片 / 秒</dt><dd>{{ number(cv.images_per_second, decimal) }}</dd></div>
                  <div><dt>帧数 / 覆盖</dt><dd>{{ number(cv.frames?.total) }} / {{ percent(cv.frames?.coverage) }}</dd></div>
                  <div><dt>输入帧 / 秒</dt><dd>{{ number(cv.frames_per_second, decimal) }}</dd></div>
                  <div><dt>像素总量</dt><dd>{{ number(cv.pixels?.total) }} · 覆盖 {{ percent(cv.pixels?.coverage) }}</dd></div>
                  <div><dt>输入尺寸范围</dt><dd>{{ cv.dimensions?.width_min == null ? "—" : `${cv.dimensions.width_min}–${cv.dimensions.width_max} × ${cv.dimensions.height_min}–${cv.dimensions.height_max}` }} · 覆盖 {{ percent(cv.dimensions?.width_coverage) }}</dd></div>
                  <div><dt>输入字节</dt><dd>{{ number(cv.input_bytes?.total) }} · 覆盖 {{ percent(cv.input_bytes?.coverage) }}</dd></div>
                  <div><dt>HTTP 响应字节</dt><dd>{{ number(cv.response_bytes?.total) }} · 覆盖 {{ percent(cv.response_bytes?.coverage) }}</dd></div>
                  <div><dt>响应完整性 / 覆盖</dt><dd>{{ cv.response_bytes?.all_complete === true ? '全部完整' : cv.response_bytes?.all_complete === false ? `完整 ${cv.response_bytes?.complete_observations ?? 0} / 不完整 ${cv.response_bytes?.incomplete_observations ?? 0}` : '部分不可判定' }} · {{ percent(cv.response_bytes?.completeness_coverage) }}</dd></div>
                  <div><dt>CV 步骤平均时延</dt><dd>{{ number(cv.observed_step_latency_ms, decimal) }} ms</dd></div>
                  <div><dt>摊销时延 / 图片</dt><dd>{{ number(cv.amortized_ms_per_image, decimal) }} ms</dd></div>
                  <div><dt>摊销时延 / 帧</dt><dd>{{ number(cv.amortized_ms_per_frame, decimal) }} ms</dd></div>
                  <div><dt>视觉 Token</dt><dd>{{ cv.visual_tokens?.count == null ? '不可测' : number(cv.visual_tokens.count) }}</dd></div>
                </dl>
                <p class="muted">请求图片/s 与帧/s 按 Run 正式测量窗口计算，表示实际尝试请求携带的显式输入工作量而非服务端成功处理计数；摊销时延是匹配计数样本的步骤时延总和除以相应图片/帧数，不等同单张/单帧实测延迟。{{ cv.visual_tokens?.reason === 'visual_preprocessor_not_configured' ? '未配置视觉预处理器，不推测视觉 Token。' : '' }}</p>
              </section>
            </div>

            <EffectDetails v-if="report.test_kind === 'effect'" :key="report.run_id" :run-id="report.run_id" @job-selected="selectJob" />
            <details class="snapshot"><summary>快照 SHA-256</summary><code>{{ report.snapshot_sha256 }}</code></details>
          </template>
          <div v-else class="message" role="status">
            <template v-if="reportLoading || (listLoading && !selected)"><h2>正在读取</h2></template>
            <template v-else-if="reportError"><h2>{{ reportError.title }}</h2><p>{{ reportError.text }}</p></template>
            <template v-else><h2>暂无报告</h2><p>完成一次效果采集或性能测试后，这里会显示报告。</p></template>
          </div>
        </section>
      </div>
    </div>
  </main>
</template>
