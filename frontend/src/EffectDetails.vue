<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'

const props = defineProps({ runId: { type: String, required: true } })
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

    <div :aria-busy="pageLoading">
      <p v-if="pageError" class="failed export-note" role="alert">{{ pageError }} <button class="button" type="button" @click="loadPage()">重试</button></p>
      <p v-if="!page && pageLoading" class="muted export-note" role="status">正在读取用例…</p>
      <template v-if="page">
        <p v-if="!page.items.length" class="muted export-note">暂无用例。</p>
        <ul v-else class="effect-cases">
          <li v-for="item in page.items" :key="item.case_id">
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
