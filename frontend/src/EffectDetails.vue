<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'

const props = defineProps({ runId: { type: String, required: true } })
const emit = defineEmits(['job-selected'])
const endpoint = computed(() => `/api/v1/runs/${encodeURIComponent(props.runId)}/effect`)
const pageSize = 10
const offset = ref(0)
const page = ref(null)
const selected = ref(null)
const detail = ref(null)
const stepOffset = ref(0)
const pageLoading = ref(false)
const detailLoading = ref(false)
const pageError = ref('')
const detailError = ref('')
const exportError = ref('')
const exporting = ref(false)
const selectedCaseIds = ref([])
const rerunAuthorized = ref(false)
const rerunLoading = ref(false)
const rerunError = ref('')
const rerunRetry = ref(false)
const rerunMaxAttempts = ref(2)
const rerunDelay = ref(1)
const rerunMaxDelay = ref(5)
const rerunBackoff = ref('exponential')
const rerunReplay = ref(false)
const rerunConditions = ref(['CONNECT_ERROR', 'CONNECT_TIMEOUT', 'CONNECTION_RESET', 'REQUEST_TIMEOUT'])
const format = ref('xlsx')
let pageRequest, detailRequest, exportRequest

const states = {
  completed: '已完成', failed: '失败', interrupted: '中断', running: '未确认', not_started: '未开始',
}
const bodyStates = {
  complete: '完整采集', incomplete: '采集不完整', unavailable: '缺失或校验失败',
  not_recorded: '未记录', too_large: '超出预览校验上限',
}
const currentAttempt = computed(() => detail.value?.attempts.find(row => row.attempt_index === detail.value.attempt_index))
const descriptions = {
  xlsx: '含用例、尝试和步骤表，正文为文本预览。',
  json: '含各次尝试与步骤，以及可用的完整落盘正文。',
  zip: '含原始采集产物、执行快照和完整性校验文件。',
}

async function request(path, signal) {
  const response = await fetch(path, { signal })
  if (!response.ok) {
    const data = await response.json().catch(() => null)
    throw new Error(data?.error?.message ?? '请求失败，请重试。')
  }
  return response
}

async function loadPage(next = offset.value) {
  pageRequest?.abort()
  detailRequest?.abort()
  const controller = new AbortController()
  pageRequest = controller
  pageLoading.value = true
  pageError.value = ''
  selected.value = null
  detail.value = null
  try {
    const response = await request(`${endpoint.value}/cases?offset=${next}&limit=${pageSize}`, controller.signal)
    const data = await response.json()
    if (controller.signal.aborted) return
    page.value = data
    offset.value = next
  } catch (error) {
    if (!controller.signal.aborted) pageError.value = error.message
  } finally {
    if (!controller.signal.aborted) pageLoading.value = false
  }
}

async function loadDetail(caseId, attempt = null, step = 0) {
  detailRequest?.abort()
  const controller = new AbortController()
  detailRequest = controller
  if (selected.value !== caseId) detail.value = null
  selected.value = caseId
  detailError.value = ''
  detailLoading.value = true
  const query = new URLSearchParams({ step_offset: step })
  if (attempt !== null) query.set('attempt', attempt)
  try {
    const response = await request(`${endpoint.value}/cases/${encodeURIComponent(caseId)}?${query}`, controller.signal)
    const data = await response.json()
    if (controller.signal.aborted) return
    detail.value = data
    stepOffset.value = step
  } catch (error) {
    if (!controller.signal.aborted) detailError.value = error.message
  } finally {
    if (!controller.signal.aborted) detailLoading.value = false
  }
}

function toggleCase(caseId) {
  if (selected.value === caseId) {
    detailRequest?.abort()
    selected.value = null
    detail.value = null
    return
  }
  void loadDetail(caseId)
}

async function download() {
  const kind = format.value
  const controller = new AbortController()
  exportRequest = controller
  exporting.value = true
  exportError.value = ''
  try {
    const response = await request(`${endpoint.value}/export?format=${kind}`, controller.signal)
    const content = await response.blob()
    if (controller.signal.aborted) return
    const url = URL.createObjectURL(content)
    const link = document.createElement('a')
    link.href = url
    link.download = `${props.runId}-effect.${kind}`
    document.body.append(link)
    link.click()
    link.remove()
    setTimeout(() => URL.revokeObjectURL(url), 30_000)
  } catch (error) {
    if (!controller.signal.aborted) exportError.value = error.message
  } finally {
    if (!controller.signal.aborted) exporting.value = false
  }
}

function toggleSelectedCase(caseId, checked) {
  selectedCaseIds.value = checked
    ? [...new Set([...selectedCaseIds.value, caseId])]
    : selectedCaseIds.value.filter(value => value !== caseId)
}

async function createRerun(selectedOnly) {
  if (!rerunAuthorized.value || rerunLoading.value) return
  if (rerunRetry.value && (!rerunReplay.value || !rerunConditions.value.length || rerunDelay.value <= 0 || rerunMaxDelay.value < rerunDelay.value)) {
    rerunError.value = '重试需要确认允许从头重放，并设置有效的错误类型和间隔。'
    return
  }
  rerunLoading.value = true
  rerunError.value = ''
  try {
    const response = await fetch(`/api/v1/runs/${encodeURIComponent(props.runId)}/rerun`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        authorized: true,
        case_ids: selectedOnly ? selectedCaseIds.value : null,
        retry: rerunRetry.value ? {
          max_attempts: Number(rerunMaxAttempts.value),
          delay_seconds: Number(rerunDelay.value),
          max_delay_seconds: Number(rerunMaxDelay.value),
          backoff: rerunBackoff.value,
          retryable_conditions: rerunConditions.value,
          replay_from_start: rerunReplay.value,
        } : undefined,
      }),
    })
    const result = await response.json()
    if (!response.ok) throw new Error(result.error?.message ?? '无法创建子 Run。')
    emit('job-selected', result.file)
  } catch (problem) { rerunError.value = problem.message }
  finally { rerunLoading.value = false }
}

function localTime(value) {
  return value ? new Date(value).toLocaleString() : '—'
}

onMounted(() => loadPage())
onUnmounted(() => {
  pageRequest?.abort()
  detailRequest?.abort()
  exportRequest?.abort()
})
</script>

<template>
  <section class="details effect-details" aria-label="采集明细">
    <div class="detail-title effect-toolbar">
      <h3>采集明细</h3>
      <div class="effect-actions">
        <label for="effect-export-format" class="muted">格式</label>
        <select id="effect-export-format" v-model="format" :disabled="exporting">
          <option value="xlsx">Excel (.xlsx)</option>
          <option value="json">JSON (.json)</option>
          <option value="zip">采集包 (.zip)</option>
        </select>
        <button class="button primary" type="button" :disabled="exporting" @click="download">
          {{ exporting ? '正在导出…' : '导出' }}
        </button>
      </div>
    </div>
    <p class="muted export-note">{{ descriptions[format] }} 文件可能包含业务数据，请在授权范围内分享。</p>
    <p v-if="exportError" class="failed export-note" role="alert">{{ exportError }}</p>

    <section class="rerun-panel" aria-label="效果用例重跑">
      <div class="rerun-settings">
        <strong>从此 Run 创建效果子任务</strong>
        <label class="dataset-check"><input v-model="rerunAuthorized" type="checkbox" /> 我确认仍有权对父 Run 目标发起重跑</label>
        <label class="dataset-check"><input v-model="rerunRetry" type="checkbox" /> 为子任务启用有界重试</label>
        <template v-if="rerunRetry">
          <label>尝试总次数（含首发）<input v-model.number="rerunMaxAttempts" type="number" min="2" max="100" /></label>
          <label>首次等待秒数<input v-model.number="rerunDelay" type="number" min="0.01" /></label>
          <label>最大等待秒数<input v-model.number="rerunMaxDelay" type="number" min="0.01" /></label>
          <label>退避<select v-model="rerunBackoff"><option value="fixed">固定</option><option value="exponential">指数</option></select></label>
          <fieldset class="rerun-conditions"><legend>可重试错误</legend>
            <label v-for="condition in ['CONNECT_ERROR','CONNECT_TIMEOUT','CONNECTION_RESET','REQUEST_TIMEOUT','HTTP_429','HTTP_503']" :key="condition"><input v-model="rerunConditions" type="checkbox" :value="condition" />{{ condition }}</label>
          </fieldset>
          <label class="dataset-check"><input v-model="rerunReplay" type="checkbox" /> 我确认失败时可以从头重放整个多步骤流程</label>
        </template>
        <div class="effect-actions">
          <button class="button" type="button" :disabled="!rerunAuthorized || rerunLoading" @click="createRerun(false)">{{ rerunLoading ? '正在创建…' : '重跑失败/未完成项' }}</button>
          <button class="button" type="button" :disabled="!rerunAuthorized || !selectedCaseIds.length || rerunLoading" @click="createRerun(true)">重跑选中 {{ selectedCaseIds.length }} 项</button>
        </div>
        <p v-if="rerunError" class="failed" role="alert">{{ rerunError }}</p>
        <p class="muted">成功父记录不会覆盖；子任务保存父快照来源。创建后仍需在本机测试页确认目标并启动。</p>
      </div>
    </section>

    <div :aria-busy="pageLoading">
      <p v-if="pageError" class="failed export-note" role="alert">{{ pageError }} <button class="button" type="button" @click="loadPage()">重试</button></p>
      <p v-if="!page && pageLoading" class="muted export-note" role="status">正在读取用例…</p>
      <template v-if="page">
        <p v-if="!page.items.length" class="muted export-note">暂无用例。</p>
        <ul v-else class="effect-cases">
          <li v-for="item in page.items" :key="item.case_id" class="effect-case-line">
            <label class="case-select" @click.stop>
              <input type="checkbox" :checked="selectedCaseIds.includes(item.case_id)" @change="toggleSelectedCase(item.case_id,$event.target.checked)" />
              <span class="visually-hidden">选择 {{ item.case_id }} 重跑</span>
            </label>
            <button type="button" class="effect-case" :class="{ active: selected === item.case_id }" :disabled="pageLoading"
              :aria-expanded="selected === item.case_id" @click="toggleCase(item.case_id)">
              <code>{{ item.case_id }}</code><span :class="item.status">{{ states[item.status] }}</span><span class="muted">{{ item.attempt_count }} 次尝试</span>
            </button>
            <div v-if="selected === item.case_id" class="effect-case-detail" :aria-busy="detailLoading">
              <p v-if="detailLoading" class="muted" role="status">正在读取采集产物…</p>
              <p v-else-if="detailError" class="failed" role="alert">{{ detailError }}</p>
              <p v-else-if="detail && !detail.attempts.length" class="muted">此用例尚未执行。</p>
              <template v-else-if="detail">
                <div class="effect-actions attempt-picker">
                  <label for="effect-attempt">尝试</label>
                  <select id="effect-attempt" :value="detail.attempt_index" @change="loadDetail(item.case_id, Number($event.target.value))">
                    <option v-for="row in detail.attempts" :key="row.attempt_index" :value="row.attempt_index">
                      第 {{ row.attempt_index }} 次 · {{ states[row.status] }}
                    </option>
                  </select>
                  <span v-if="currentAttempt?.error_code" class="failed"><code>{{ currentAttempt.error_code }}</code></span>
                </div>
                <p class="muted attempt-times">{{ localTime(currentAttempt?.started_utc) }} → {{ localTime(currentAttempt?.finished_utc) }}</p>
                <div v-if="detail.step" class="effect-step">
                  <div class="effect-toolbar step-heading">
                    <h4>步骤 {{ stepOffset + 1 }} <code>{{ detail.step.step_id }}</code></h4>
                    <div v-if="stepOffset > 0 || detail.has_more_steps" class="effect-actions">
                      <button type="button" class="button" :disabled="stepOffset === 0" @click="loadDetail(item.case_id, detail.attempt_index, stepOffset - 1)">上一步</button>
                      <button type="button" class="button" :disabled="!detail.has_more_steps" @click="loadDetail(item.case_id, detail.attempt_index, stepOffset + 1)">下一步</button>
                    </div>
                  </div>
                  <dl class="facts">
                    <div><dt>步骤状态</dt><dd>{{ states[detail.step.status] }}</dd></div>
                    <div><dt>HTTP 状态</dt><dd>{{ detail.step.http_status ?? '—' }}</dd></div>
                    <div><dt>耗时</dt><dd>{{ detail.step.elapsed_ms == null ? '—' : `${detail.step.elapsed_ms.toLocaleString(undefined, { maximumFractionDigits: 2 })} ms` }}</dd></div>
                    <div><dt>步骤错误码</dt><dd><code>{{ detail.step.error_code ?? '—' }}</code></dd></div>
                  </dl>
                  <div class="effect-bodies">
                    <section v-for="[key, label] in [['input', '输入'], ['output', '输出']]" :key="key" class="effect-body">
                      <h5>{{ label }}</h5>
                      <p class="muted">
                        {{ bodyStates[detail.step[key].state] }}
                        <span v-if="detail.step[key].size_bytes != null"> · {{ detail.step[key].size_bytes.toLocaleString() }} 字节</span>
                        <span v-if="detail.step[key].preview_truncated && detail.step[key].encoding === 'utf-8'"> · 仅预览前 8 KiB</span>
                      </p>
                      <pre v-if="detail.step[key].text">{{ detail.step[key].text }}</pre>
                      <p v-else-if="detail.step[key].encoding === 'utf-8'" class="effect-body-note">正文为空</p>
                      <p v-else-if="detail.step[key].encoding === 'binary'" class="effect-body-note">二进制正文可在 JSON 或 ZIP 中查看。</p>
                    </section>
                  </div>
                </div>
                <p v-else class="muted">此尝试没有步骤记录。</p>
              </template>
            </div>
          </li>
        </ul>
        <div v-if="page.total > pageSize" class="pagination" aria-label="用例分页">
          <button class="button" type="button" :disabled="pageLoading || !offset" @click="loadPage(offset - pageSize)">上一页</button>
          <span class="muted">{{ offset + 1 }}–{{ offset + page.items.length }} / {{ page.total }}</span>
          <button class="button" type="button" :disabled="pageLoading || offset + pageSize >= page.total" @click="loadPage(offset + pageSize)">下一页</button>
        </div>
      </template>
    </div>
  </section>
</template>
