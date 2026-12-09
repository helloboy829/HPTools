<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'

const emit = defineEmits(['report'])
const props = defineProps({ selectedJob: { type: Object, default: null } })
const files = ref([])
const file = ref('')
const job = ref(null)
const confirmed = ref(false)
const execution = ref(null)
const loading = ref(true)
const submitting = ref(false)
const downloading = ref(false)
const error = ref('')
const monitorError = ref(false)
const active = computed(() => ['running', 'stopping'].includes(execution.value?.status))
let generation = 0
let disposed = false
let timer

const statuses = {
  running: '执行中', stopping: '正在停止', completed: '已结束', failed: '执行失败', interrupted: '已停止',
}
const kindName = (kind) => kind === 'effect' ? '效果采集' : '性能测试'

async function request(path, data) {
  const response = await fetch(path, data === undefined ? undefined : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
  })
  const payload = await response.json()
  if (!response.ok) throw new Error(payload.error?.message ?? '操作失败，请重试。')
  return payload
}

let refreshRevision = 0
async function refresh(reloadFiles = false, preferred = null) {
  const revision = ++refreshRevision
  loading.value = true
  job.value = null
  confirmed.value = false
  error.value = ''
  try {
    if (reloadFiles) {
      const catalog = await request('/api/v1/local-jobs')
      if (revision !== refreshRevision) return
      files.value = catalog.items
      if (preferred && files.value.includes(preferred)) file.value = preferred
      if (!files.value.includes(file.value)) file.value = files.value[0] ?? ''
    }
    if (file.value) {
      const params = new URLSearchParams({ file: file.value })
      const result = await request(`/api/v1/local-jobs/preview?${params}`)
      if (revision === refreshRevision) job.value = result
    }
  } catch (problem) {
    if (revision === refreshRevision) error.value = problem.message
  } finally {
    if (revision === refreshRevision) loading.value = false
  }
}

async function poll() {
  const revision = generation
  try {
    const next = (await request('/api/v1/local-execution')).execution
    if (disposed || submitting.value || revision !== generation) return
    monitorError.value = false
    const wasActive = active.value
    execution.value = next
    if (wasActive && !active.value && next) {
      if (!next.error_code) emit('report', next.run_id)
      if (job.value?.run_id === next.run_id && !loading.value) void refresh()
    }
  } catch {
    if (!disposed) monitorError.value = true
  } finally {
    if (!disposed) timer = setTimeout(poll, active.value ? 900 : 2500)
  }
}

async function mutate(path, data) {
  submitting.value = true
  generation++
  error.value = ''
  try {
    execution.value = await request(path, data)
    confirmed.value = false
  } catch (problem) {
    error.value = problem.message
  } finally {
    submitting.value = false
  }
}

function start() {
  if (!confirmed.value || !job.value?.action) return
  void mutate('/api/v1/local-runs', {
    file: file.value, sha256: job.value.sha256, action: job.value.action, authorized: true,
  })
}

function stop() {
  if (!active.value) return
  void mutate(`/api/v1/local-runs/${execution.value.execution_id}/stop`, {})
}

async function downloadTask() {
  if (!confirmed.value || !job.value || active.value || downloading.value) return
  downloading.value = true
  error.value = ''
  try {
    const response = await fetch('/api/v1/local-jobs/export', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ file: file.value, sha256: job.value.sha256, authorized: true }),
    })
    if (!response.ok) {
      const payload = await response.json()
      throw new Error(payload.error?.message ?? '任务包导出失败，请重试。')
    }
    const blob = await response.blob()
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = `${job.value.run_id}.aiperf-task.zip`
    document.body.append(anchor)
    anchor.click()
    anchor.remove()
    URL.revokeObjectURL(url)
    confirmed.value = false
  } catch (problem) {
    error.value = problem.message
  } finally {
    downloading.value = false
  }
}

watch(() => props.selectedJob, selected => {
  if (selected) void refresh(true, selected.file)
})

onMounted(() => { void refresh(true); void poll() })
onUnmounted(() => { disposed = true; clearTimeout(timer) })
</script>

<template>
  <section class="panel execution" aria-labelledby="execution-title">
    <div class="section-heading">
      <h2 id="execution-title">本机测试</h2>
      <button class="button" type="button" :disabled="loading || submitting || downloading" @click="refresh(true)">刷新配置</button>
    </div>
    <div class="execution-body">
      <div v-if="files.length" class="job-picker">
        <label for="job-file">任务配置</label>
        <select id="job-file" v-model="file" :disabled="loading || submitting || downloading" @change="refresh()">
          <option v-for="name in files" :key="name" :value="name">{{ name }}</option>
        </select>
      </div>
      <p v-else-if="!loading && !error" class="muted">将配置 JSON 放入工作区的 <code>jobs/</code>，保留数据和附件的相对路径，然后刷新配置。</p>
      <template v-if="job">
        <dl class="facts job-facts">
          <div v-if="job.name"><dt>任务名称</dt><dd>{{ job.name }}</dd></div>
          <div><dt>测试类型</dt><dd>{{ kindName(job.test_kind) }}</dd></div>
          <div><dt>运行 ID</dt><dd><code>{{ job.run_id }}</code></dd></div>
          <div><dt>并发</dt><dd>{{ job.concurrency }}</dd></div>
          <div v-if="job.test_kind === 'effect'"><dt>每用例最多尝试</dt><dd>{{ job.max_attempts }} 次</dd></div>
          <div v-else>
            <dt>{{ job.measurement_scope === 'call_only' ? '仅业务调用' : '完整链路' }}</dt>
            <dd v-if="job.request_count !== null">{{ job.request_count }} 个事务</dd>
            <dd v-else>{{ job.duration_seconds }} 秒</dd>
          </div>
        </dl>
        <p class="job-origins"><strong>授权目标</strong><code v-for="origin in job.allowed_origins" :key="origin">{{ origin }}</code></p>
        <div class="execution-actions">
          <label>
            <input v-model="confirmed" type="checkbox" :disabled="active || submitting || downloading">
            我已获准对上述目标进行测试或导出任务包
          </label>
          <button v-if="job.action" class="button primary" type="button" :disabled="active || !confirmed || submitting || downloading" @click="start">
            {{ job.action === 'resume' ? '续跑效果采集' : `启动${kindName(job.test_kind)}` }}
          </button>
          <button class="button" type="button" :disabled="active || !confirmed || submitting || downloading" @click="downloadTask">
            {{ downloading ? '正在生成任务包…' : '下载离线任务包' }}
          </button>
        </div>
        <p class="muted">ZIP 包含执行配置、数据和附件，不包含密钥值；下载不会启动测试。</p>
        <p v-if="!job.action" class="muted">此运行 ID 已使用。要重新测试，请在配置文件中设置新的运行 ID。</p>
      </template>
      <p v-if="error" class="failed execution-error" role="alert">{{ error }}</p>
      <p v-if="monitorError" class="failed execution-error" role="alert">执行状态暂时无法读取，正在重试。</p>
      <div v-if="execution" class="execution-state">
        <p role="status"><strong>{{ statuses[execution.status] }}</strong> · <code>{{ execution.run_id }}</code>
          <span v-if="execution.error_code">（{{ execution.error_code }}）</span>
        </p>
        <button v-if="active" class="button" type="button" :disabled="submitting || execution.status === 'stopping'" @click="stop">停止测试</button>
        <button v-else-if="!execution.error_code" class="button" type="button" @click="emit('report', execution.run_id)">查看报告</button>
      </div>
    </div>
  </section>
</template>
