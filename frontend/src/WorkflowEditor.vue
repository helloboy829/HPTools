<script setup>
import { computed, onMounted, ref } from 'vue'

const emit = defineEmits(['job-selected'])
const documentText = ref('')
const candidates = ref([])
const selectedCandidates = ref([])
const steps = ref([])
const nextStepNumber = ref(1)
const datasets = ref([])
const datasetId = ref('')
const datasetPreview = ref(null)
const assets = ref({})
const rendered = ref({})
const workflowName = ref('新建工作流')
const testKind = ref('effect')
const concurrency = ref(1)
const stopBy = ref('request_count')
const requestCount = ref(100)
const durationSeconds = ref(600)
const measurementScope = ref('end_to_end')
const callOnlyStart = ref('')
const reusableIds = ref(false)
const preparedTtl = ref(600)
const retryAttempts = ref(1)
const retryDelay = ref(1)
const retryMaxDelay = ref(5)
const retryBackoff = ref('exponential')
const retryFromStart = ref(false)
const retryConditions = ref(['CONNECT_ERROR', 'CONNECT_TIMEOUT', 'CONNECTION_RESET', 'REQUEST_TIMEOUT'])
const targetBaseUrl = ref('')
const authorized = ref(false)
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const notice = ref('')
const selectedDataset = computed(() => datasets.value.find(item => item.dataset_id === datasetId.value) ?? null)
const origins = computed(() => {
  const values = new Set()
  for (const step of steps.value) {
    try { values.add(new URL(step.draft.url).origin) } catch {}
  }
  if (targetBaseUrl.value) {
    try { values.add(new URL(targetBaseUrl.value).origin) } catch {}
  }
  return [...values].sort()
})
const readyToSave = computed(() => steps.value.length > 0 && selectedDataset.value && authorized.value && !saving.value &&
  (testKind.value !== 'performance' || ((stopBy.value === 'request_count' && requestCount.value > 0) || (stopBy.value === 'duration' && durationSeconds.value > 0))) &&
  (testKind.value !== 'effect' || retryAttempts.value === 1 || (retryFromStart.value && retryConditions.value.length > 0 && retryDelay.value > 0 && retryMaxDelay.value >= retryDelay.value)) &&
  (measurementScope.value !== 'call_only' || (callOnlyStart.value && reusableIds.value && preparedTtl.value > 0)))

async function request(path, options) {
  const response = await fetch(path, options)
  let payload
  try { payload = await response.json() } catch { payload = {} }
  if (!response.ok) throw new Error(payload.error?.message ?? '操作失败，请检查配置。')
  return payload
}

function pointerEscape(value) { return String(value).replaceAll('~', '~0').replaceAll('/', '~1') }
function pointerName(pointer) { return pointer.split('/').at(-1)?.replaceAll('~1', '/').replaceAll('~0', '~') ?? '' }

async function loadDatasets(preferred = datasetId.value) {
  try {
    const result = await request('/api/v1/datasets?limit=100')
    datasets.value = result.items
    if (preferred && datasets.value.some(item => item.dataset_id === preferred)) datasetId.value = preferred
    else datasetId.value = datasets.value[0]?.dataset_id ?? ''
    if (datasetId.value) await loadDatasetPreview()
  } catch (problem) { error.value = problem.message }
}

async function loadDatasetPreview() {
  if (!datasetId.value) { datasetPreview.value = null; return }
  try {
    datasetPreview.value = await request(`/api/v1/datasets/${datasetId.value}/preview`)
  } catch (problem) { error.value = problem.message; datasetPreview.value = null }
}

async function parseDocument() {
  if (!documentText.value.trim()) return
  loading.value = true
  error.value = ''
  notice.value = ''
  try {
    const result = await request('/api/v1/requests/parse-curl-document', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ document: documentText.value }),
    })
    candidates.value = result.items
    selectedCandidates.value = result.items.map((item, index) => item.status === 'supported' ? index : null).filter(index => index !== null)
    if (!result.items.length) notice.value = '没有识别到以 curl 开头的命令。'
  } catch (problem) { error.value = problem.message }
  finally { loading.value = false }
}

function addSelectedSteps() {
  const chosen = selectedCandidates.value.map(index => candidates.value[index]).filter(item => item?.status === 'supported')
  for (const candidate of chosen) {
    const number = nextStepNumber.value++
    const draft = JSON.parse(JSON.stringify(candidate.draft))
    steps.value.push({
      step_id: `step_${number}`,
      name: `步骤 ${number}`,
      draft,
      headersText: JSON.stringify(draft.headers, null, 2),
      queryText: JSON.stringify(draft.query, null, 2),
      headersError: '',
      queryError: '',
      bindings: [],
      extraction_name: '',
      extraction_pointer: '',
      extraction_type: 'string',
      streamingEnabled: false,
      streamingModelId: '',
      streamingTextPointer: '',
      streamingUsagePointer: '',
      cvMetricsEnabled: false,
      cvImagesPointer: '',
      cvFramesPointer: '',
      cvPixelsPointer: '',
      cvWidthPointer: '',
      cvHeightPointer: '',
      cvInputBytesPointer: '',
      edit_error: '',
      fileUploads: {},
    })
  }
  notice.value = `已添加 ${chosen.length} 个步骤；请检查目标、顺序、字段映射和附件。`
}

function moveStep(index, delta) {
  const target = index + delta
  if (target < 0 || target >= steps.value.length) return
  const copy = [...steps.value]
  ;[copy[index], copy[target]] = [copy[target], copy[index]]
  steps.value = copy
}

function removeStep(index) {
  const [removed] = steps.value.splice(index, 1)
  for (const step of steps.value) {
    step.bindings = step.bindings.filter(item => !item.source?.startsWith(`response:${removed.step_id}:`))
  }
  if (callOnlyStart.value === removed.step_id) callOnlyStart.value = ''
}

function bodyText(step) {
  if (step.draft.body.kind === 'json' || step.draft.body.kind === 'form') return JSON.stringify(step.draft.body.value, null, 2)
  if (step.draft.body.kind === 'multipart') return JSON.stringify(step.draft.body.parts, null, 2)
  return typeof step.draft.body.value === 'string' ? step.draft.body.value : ''
}

function updatePairs(step, key, event) {
  const errorKey = key === 'headers' ? 'headersError' : 'queryError'
  try {
    const value = JSON.parse(event.target.value)
    if (!Array.isArray(value) || value.some(pair => !pair || typeof pair.name !== 'string' || typeof pair.value !== 'string')) throw new Error()
    step.draft[key] = value
    step[errorKey] = ''
  } catch {
    step[errorKey] = '请使用名称/值数组格式；无效内容不会保存。'
  }
}

function updateBody(step, event) {
  const text = event.target.value
  step.edit_error = ''
  if (step.draft.body.kind === 'json' || step.draft.body.kind === 'form' || step.draft.body.kind === 'multipart') {
    try {
      const value = JSON.parse(text)
      if (step.draft.body.kind === 'json') step.draft.body.value = value
      else if (step.draft.body.kind === 'multipart') step.draft.body.parts = value
      else if (Array.isArray(value) && value.every(pair => Array.isArray(pair) && pair.length === 2 && pair.every(item => typeof item === 'string'))) step.draft.body.value = value
      else throw new Error()
    } catch { step.edit_error = 'JSON 格式无效；保存前必须修正。' }
  } else {
    step.draft.body.value = text
  }
}

function jsonTargets(step) {
  if (step.draft.body.kind !== 'json') return []
  const targets = []
  function visit(value, pointer = '', depth = 0) {
    if (depth > 16 || targets.length >= 128) return
    if (Array.isArray(value)) {
      value.forEach((item, index) => visit(item, `${pointer}/${index}`, depth + 1))
    } else if (value && typeof value === 'object') {
      for (const [key, item] of Object.entries(value)) visit(item, `${pointer}/${pointerEscape(key)}`, depth + 1)
    } else if (pointer) {
      targets.push(pointer)
    }
  }
  visit(step.draft.body.value)
  return targets
}

function multipartBindingFor(step, targetIndex) {
  let binding = step.bindings.find(item => item.target_kind === 'multipart' && item.target_index === targetIndex)
  if (!binding) {
    binding = { target_kind: 'multipart', target_index: targetIndex, source: '' }
    step.bindings.push(binding)
  }
  return binding
}

function mappingTargets(step) {
  const targets = []
  for (const pointer of jsonTargets(step)) {
    targets.push({ key: `json:${pointer}`, kind: 'json_body', pointer, index: null, label: pointerName(pointer) })
  }
  for (const [kind, pairs] of [['query', step.draft.query], ['header', step.draft.headers]]) {
    pairs.forEach((pair, index) => {
      if (kind === 'header' && /authorization|cookie|token|secret|password|api[-_]?key|signature|hmac/i.test(pair.name)) return
      targets.push({ key: `${kind}:${index}`, kind, pointer: '', index, label: `${kind === 'query' ? 'Query' : 'Header'} · ${pair.name}` })
    })
  }
  if (step.draft.body.kind === 'form' && Array.isArray(step.draft.body.value)) {
    step.draft.body.value.forEach((pair, index) => {
      if (!Array.isArray(pair) || pair.length !== 2) return
      if (/authorization|cookie|token|secret|password|api[-_]?key|signature|hmac/i.test(pair[0])) return
      targets.push({ key: `form:${index}`, kind: 'form', pointer: '', index, label: `Form · ${pair[0]}` })
    })
  }
  if (step.draft.body.kind === 'multipart') {
    step.draft.body.parts.forEach((part, index) => {
      if (/authorization|cookie|token|secret|password|api[-_]?key|signature|hmac/i.test(part.name)) return
      targets.push({ key: `multipart:${index}`, kind: 'multipart', pointer: '', index, label: `附件/Part · ${part.name}${part.is_file ? ' (文件)' : ''}` })
    })
  }
  if (['text', 'binary'].includes(step.draft.body.kind)) {
    targets.push({ key: `${step.draft.body.kind}:whole`, kind: step.draft.body.kind, pointer: '', index: null, label: `整个 ${step.draft.body.kind} 正文` })
  }
  return targets
}

function bindingValue(step, target) {
  return step.bindings.find(item => item.target_kind === target.kind &&
    (target.kind === 'json_body' ? item.target_pointer === target.pointer : item.target_index === target.index))?.source ?? ''
}

function setBinding(step, target, source) {
  const match = step.bindings.find(item => item.target_kind === target.kind &&
    (target.kind === 'json_body' ? item.target_pointer === target.pointer : item.target_index === target.index))
  if (!source) {
    if (match) step.bindings = step.bindings.filter(item => item !== match)
    return
  }
  const binding = match ?? {
    target_kind: target.kind,
    ...(target.kind === 'json_body' ? { target_pointer: target.pointer } : { target_index: target.index }),
    source: '',
  }
  binding.source = source
  if (!match) step.bindings.push(binding)
}

function sourceOptions(stepIndex) {
  const options = []
  for (const field of datasetPreview.value?.value_fields ?? []) {
    options.push({ value: `dataset:${field.pointer}`, label: `数据集 · ${field.pointer}` })
  }
  for (const previous of steps.value.slice(0, stepIndex)) {
    if (previous.extraction_name && previous.extraction_pointer.startsWith('/')) {
      options.push({ value: `response:${previous.step_id}:${previous.extraction_name}`, label: `步骤 ${previous.name} · ${previous.extraction_name}` })
    }
  }
  return options
}

function recommendationSignature(stepIndex) {
  const step = steps.value[stepIndex]
  return JSON.stringify({
    datasetId: datasetId.value,
    datasetHash: selectedDataset.value?.source_sha256 ?? '',
    draft: step?.draft,
    extraction: [step?.extraction_name, step?.extraction_pointer, step?.extraction_type],
    priorExtractions: steps.value.slice(0, stepIndex).map(previous => [
      previous.step_id, previous.extraction_name, previous.extraction_pointer, previous.extraction_type,
    ]),
  })
}

function recommendation(stepIndex, target) {
  const step = steps.value[stepIndex]
  const preview = rendered.value[step?.step_id]
  if (!step || !preview || preview.recommendation_signature !== recommendationSignature(stepIndex) || bindingValue(step, target)) return null
  return (preview.recommendations ?? []).find(item =>
    item.target_kind === target.kind &&
    (target.kind === 'json_body' ? item.target_pointer === target.pointer : item.target_index === target.index),
  ) ?? null
}

function applyRecommendation(step, target, suggestion) {
  if (suggestion?.source) setBinding(step, target, suggestion.source)
}
async function uploadPart(step, partIndex, event) {
  const file = event.target.files?.[0]
  if (!file) return
  error.value = ''
  notice.value = ''
  try {
    const query = new URLSearchParams({ filename: file.name })
    const asset = await request(`/api/v1/assets?${query}`, { method: 'POST', body: file })
    const part = step.draft.body.parts[partIndex]
    part.value = asset.asset_id
    part.filename = asset.safe_name
    part.is_file = true
    assets.value[asset.asset_id] = asset
    notice.value = `附件已受管理并校验 SHA-256：${asset.sha256.slice(0, 12)}…`
  } catch (problem) { error.value = problem.message }
}

async function previewStep(step) {
  error.value = ''
  try {
    if (!datasetId.value) throw new Error('请先选择数据集。')
    const workflow = buildWorkflow()
    const sampleCase = datasetPreview.value?.samples?.[0]?.case_id
    const stepIndex = steps.value.indexOf(step)
    const signature = recommendationSignature(stepIndex)
    const result = await request('/api/v1/workflows/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        dataset_id: datasetId.value,
        step_id: step.step_id,
        case_id: sampleCase ?? null,
        workflow,
      }),
    })
    rendered.value[step.step_id] = {
      ...result,
      recommendation_signature: signature,
    }
  } catch (problem) { error.value = problem.message }
}

function buildWorkflow() {
  if (steps.value.some(step => step.edit_error || step.headersError || step.queryError)) throw new Error('请先修正请求头、查询参数或请求正文的格式。')
  const bindings = []
  const extractions = []
  for (const step of steps.value) {
    for (const binding of step.bindings) {
      if (!binding.source) continue
      const target = ['query', 'header', 'form', 'multipart'].includes(binding.target_kind)
        ? { target_kind: binding.target_kind, target_index: binding.target_index }
        : { target_kind: binding.target_kind, target_pointer: binding.target_pointer ?? '' }
      if (binding.source.startsWith('dataset:')) {
        bindings.push({
          step_id: step.step_id,
          source_pointer: binding.source.slice('dataset:'.length),
          ...target,
        })
      } else if (binding.source.startsWith('response:')) {
        const [, source_step, source_name] = binding.source.split(':')
        bindings.push({
          step_id: step.step_id,
          source_pointer: '',
          source_step,
          source_name,
          ...target,
        })
      }
    }
    if (step.extraction_name || step.extraction_pointer) {
      if (!step.extraction_name || !step.extraction_pointer.startsWith('/')) throw new Error(`请完成“${step.name}”的响应提取路径。`)
      extractions.push({
        step_id: step.step_id,
        name: step.extraction_name,
        pointer: step.extraction_pointer,
        source: 'json',
        value_type: step.extraction_type,
        allow_null: false,
        allow_empty: false,
      })
    }
  }
  return {
    request: { steps: steps.value.map(step => ({
      step_id: step.step_id,
      name: step.name,
      method: step.draft.method,
      url: step.draft.url,
      query: step.draft.query,
      headers: step.draft.headers,
      body: step.draft.body,
      timeout_seconds: null,
    })) },
    bindings,
    extractions,
    policies: [],
  }
}

async function saveWorkflow() {
  saving.value = true
  error.value = ''
  notice.value = ''
  try {
    const allowedOrigins = origins.value
    if (!allowedOrigins.length) throw new Error('工作流至少需要一个有效的已授权目标。')
    for (const step of steps.value.filter(item => item.cvMetricsEnabled)) {
      const countPointer = step.cvImagesPointer.trim() || step.cvFramesPointer.trim()
      if (!countPointer) throw new Error(`“${step.name}”的 CV 配置至少需要图片数或帧数指针。`)
      if (Boolean(step.cvWidthPointer.trim()) !== Boolean(step.cvHeightPointer.trim())) throw new Error(`“${step.name}”的宽度和高度指针必须同时填写。`)
      if (step.cvPixelsPointer.trim() && (step.cvWidthPointer.trim() || step.cvHeightPointer.trim())) throw new Error(`“${step.name}”的像素数与宽高只能选择一种配置。`)
      const pointers = [step.cvImagesPointer, step.cvFramesPointer, step.cvPixelsPointer, step.cvWidthPointer, step.cvHeightPointer, step.cvInputBytesPointer].filter(Boolean)
      if (pointers.some(pointer => !pointer.startsWith('/values/'))) throw new Error(`“${step.name}”的 CV 指针必须位于 /values/ 下。`)
    }
    const payload = {
      name: workflowName.value.trim(),
      test_kind: testKind.value,
      dataset_id: datasetId.value,
      workflow: buildWorkflow(),
      streaming_profiles: testKind.value === 'performance' ? Object.fromEntries(steps.value.filter(step => step.streamingEnabled).map(step => [step.step_id, {
        model_id: step.streamingModelId || null,
        content_event_types: ['message', 'token', 'content', 'delta'],
        finish_event_types: ['done', 'finish', 'completed'],
        error_event_types: ['error'],
        usage_event_types: ['usage', 'message'],
        text_pointer: step.streamingTextPointer,
        usage_pointer: step.streamingUsagePointer || null,
      }])) : {},
      cv_profiles: testKind.value === 'performance' ? Object.fromEntries(steps.value.filter(step => step.cvMetricsEnabled).map(step => [step.step_id, {
        images_pointer: step.cvImagesPointer || null,
        frames_pointer: step.cvFramesPointer || null,
        pixels_pointer: step.cvPixelsPointer || null,
        width_pointer: step.cvWidthPointer || null,
        height_pointer: step.cvHeightPointer || null,
        input_bytes_pointer: step.cvInputBytesPointer || null,
      }])) : {},
      allowed_origins: allowedOrigins,
      authorized: authorized.value,
      base_url: targetBaseUrl.value || null,
      timeout_seconds: 30,
      concurrency: Number(concurrency.value),
      request_count: testKind.value === 'performance' && stopBy.value === 'request_count' ? Number(requestCount.value) : null,
      duration_seconds: testKind.value === 'performance' && stopBy.value === 'duration' ? Number(durationSeconds.value) : null,
      retry: testKind.value === 'effect' ? (Number(retryAttempts.value) === 1 ? {
        max_attempts: 1, delay_seconds: 0, max_delay_seconds: 0,
        backoff: 'fixed', retryable_conditions: [], replay_from_start: false,
      } : {
        max_attempts: Number(retryAttempts.value),
        delay_seconds: Number(retryDelay.value),
        max_delay_seconds: Number(retryMaxDelay.value),
        backoff: retryBackoff.value,
        retryable_conditions: retryConditions.value,
        replay_from_start: retryFromStart.value,
      }) : undefined,
      measurement_scope: measurementScope.value,
      call_only_start_step: measurementScope.value === 'call_only' ? callOnlyStart.value : null,
      remote_ids_reusable: measurementScope.value === 'call_only' ? reusableIds.value : false,
      prepared_ttl_seconds: measurementScope.value === 'call_only' ? Number(preparedTtl.value) : null,
      managed_assets: Object.values(assets.value),
    }
    const result = await request('/api/v1/local-jobs/from-workflow', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
    })
    notice.value = `已保存任务 ${result.name}；凭据变量：${Object.values(result.credential_env).join(', ') || '无'}`
    emit('job-selected', result.file)
  } catch (problem) { error.value = problem.message }
  finally { saving.value = false }
}

onMounted(() => loadDatasets())
</script>

<template>
  <div class="workflow-page">
    <div class="page-heading">
      <div>
        <h1>工作流编排</h1>
        <p>导入多个 cURL 草稿，确认步骤顺序、数据绑定和受管理附件；解析和预览不会发送请求。</p>
      </div>
    </div>

    <section class="panel workflow-import">
      <div class="section-heading"><h2>导入多条 cURL</h2><span>静态解析，不执行 Shell 或网络请求</span></div>
      <div class="workflow-pad">
        <label class="dataset-field"><span>粘贴包含命令、说明或响应样例的文档</span>
          <textarea v-model="documentText" rows="8" placeholder="curl --url https://example.test/upload ..."></textarea>
        </label>
        <div class="dataset-actions">
          <button class="button" type="button" :disabled="loading || !documentText.trim()" @click="parseDocument">解析候选命令</button>
          <button class="button primary" type="button" :disabled="!selectedCandidates.length" @click="addSelectedSteps">添加选中步骤</button>
        </div>
        <p v-if="error" class="dataset-message error-message" role="alert">{{ error }}</p>
        <p v-if="notice" class="dataset-message success-message" role="status">{{ notice }}</p>
        <div v-for="(candidate, index) in candidates" :key="`${candidate.source_start_line}-${index}`" class="curl-candidate">
          <label class="candidate-toggle">
            <input v-model="selectedCandidates" type="checkbox" :value="index" :disabled="candidate.status !== 'supported'" />
            第 {{ candidate.source_start_line }}–{{ candidate.source_end_line }} 行 · {{ candidate.status === 'supported' ? '可导入' : '不支持' }}
          </label>
          <template v-if="candidate.status === 'supported'">
            <code>{{ candidate.draft.method }} {{ candidate.draft.url }}</code>
            <span v-if="candidate.file_binding_required" class="pill">需要绑定受管理附件</span>
            <span v-if="candidate.redirect_requested" class="pill">重定向意图待审核</span>
          </template>
          <span v-else class="muted">未支持选项 · {{ candidate.error_code }}</span>
        </div>
      </div>
    </section>

    <div class="workflow-grid">
      <section class="panel workflow-config">
        <div class="section-heading"><h2>执行配置</h2><span>{{ steps.length }} 个步骤</span></div>
        <div class="workflow-pad">
          <label class="dataset-field"><span>任务名称</span><input v-model="workflowName" maxlength="200" /></label>
          <label class="dataset-field"><span>数据集</span>
            <select v-model="datasetId" @change="loadDatasetPreview">
              <option value="">请选择数据集</option>
              <option v-for="dataset in datasets" :key="dataset.dataset_id" :value="dataset.dataset_id">{{ dataset.name }} · {{ dataset.case_count }} 条</option>
            </select>
          </label>
          <p v-if="datasetPreview" class="muted">可用字段：{{ datasetPreview.value_fields.map(field => field.pointer).join('、') }}</p>
          <label class="dataset-field"><span>测试模式</span>
            <select v-model="testKind"><option value="effect">效果采集</option><option value="performance">性能测试</option></select>
          </label>
          <label class="dataset-field"><span>并发</span><input v-model.number="concurrency" type="number" min="1" max="100" /></label>
          <template v-if="testKind === 'performance'">
            <label class="dataset-field"><span>性能停止条件</span>
              <select v-model="stopBy"><option value="request_count">请求数</option><option value="duration">持续时间（秒）</option></select>
            </label>
            <label v-if="stopBy === 'request_count'" class="dataset-field"><span>计划事务数</span><input v-model.number="requestCount" type="number" min="1" /></label>
            <label v-else class="dataset-field"><span>派发时长（秒）</span><input v-model.number="durationSeconds" type="number" min="1" /></label>
            <label class="dataset-field"><span>测量范围</span>
              <select v-model="measurementScope"><option value="end_to_end">完整链路（默认）</option><option value="call_only">仅业务调用</option></select>
            </label>
            <template v-if="measurementScope === 'call_only'">
              <label class="dataset-field"><span>业务开始步骤</span><select v-model="callOnlyStart"><option value="">选择步骤</option><option v-for="step in steps.slice(1)" :key="step.step_id" :value="step.step_id">{{ step.name }}</option></select></label>
              <label class="dataset-check"><input v-model="reusableIds" type="checkbox" /> 确认本 Run 内远端 ID 可复用</label>
              <label class="dataset-field"><span>准备数据有效期（秒）</span><input v-model.number="preparedTtl" type="number" min="1" /></label>
            </template>
          </template>
          <template v-else>
            <label class="dataset-field"><span>效果尝试总次数（含首发）</span><input v-model.number="retryAttempts" type="number" min="1" max="100" /></label>
            <template v-if="retryAttempts > 1">
              <label class="dataset-check"><input v-model="retryFromStart" type="checkbox" /> 确认允许失败后从头重放完整流程</label>
              <label class="dataset-field"><span>首次重试间隔（秒）</span><input v-model.number="retryDelay" type="number" min="0.01" /></label>
              <label class="dataset-field"><span>最大重试间隔（秒）</span><input v-model.number="retryMaxDelay" type="number" min="0.01" /></label>
              <label class="dataset-field"><span>退避方式</span><select v-model="retryBackoff"><option value="fixed">固定间隔</option><option value="exponential">指数退避</option></select></label>
              <fieldset class="retry-conditions"><legend>允许重试的执行错误</legend>
                <label v-for="condition in ['CONNECT_ERROR','CONNECT_TIMEOUT','CONNECTION_RESET','REQUEST_TIMEOUT','HTTP_429','HTTP_503']" :key="condition"><input v-model="retryConditions" type="checkbox" :value="condition" /> {{ condition }}</label>
              </fieldset>
            </template>
          </template>
          <label class="dataset-field"><span>基础 URL（相对路径使用）</span><input v-model="targetBaseUrl" type="url" placeholder="https://api.example.test" /></label>
          <div v-if="origins.length" class="origin-review"><strong>将请求的目标</strong><code v-for="origin in origins" :key="origin">{{ origin }}</code></div>
          <label class="dataset-check"><input v-model="authorized" type="checkbox" /> 我确认有权对上述目标执行当前测试</label>
          <button class="button primary" type="button" :disabled="!readyToSave" @click="saveWorkflow">{{ saving ? '正在保存…' : '保存为本机任务' }}</button>
        </div>
      </section>

      <section class="panel workflow-steps">
        <div class="section-heading"><h2>步骤与绑定</h2><span>按顺序执行</span></div>
        <p v-if="!steps.length" class="list-note">解析后将命令添加为步骤。可以调整顺序并逐项检查目标和字段。</p>
        <article v-for="(step, index) in steps" :key="step.step_id" class="workflow-step">
          <div class="step-heading">
            <label class="dataset-field"><span>步骤名称</span><input v-model="step.name" maxlength="128" /></label>
            <div class="step-order"><button class="button" :disabled="index === 0" @click="moveStep(index,-1)">上移</button><button class="button" :disabled="index === steps.length-1" @click="moveStep(index,1)">下移</button><button class="button" @click="removeStep(index)">移除</button></div>
          </div>
          <label class="dataset-field"><span>请求 URL</span><input v-model="step.draft.url" maxlength="8192" /></label>
          <label class="dataset-field"><span>查询参数（有序 JSON 数组）</span><textarea rows="3" :value="step.queryText" @input="step.queryText=$event.target.value; updatePairs(step,'query',$event)"></textarea></label>
          <p v-if="step.queryError" class="dataset-message error-message">{{ step.queryError }}</p>
          <label class="dataset-field"><span>请求头（有序 JSON 数组；凭据仅可使用 secrets 引用）</span><textarea rows="4" :value="step.headersText" @input="step.headersText=$event.target.value; updatePairs(step,'headers',$event)"></textarea></label>
          <p v-if="step.headersError" class="dataset-message error-message">{{ step.headersError }}</p>
          <label v-if="['json','form','text','binary'].includes(step.draft.body.kind)" class="dataset-field">
            <span>{{ step.draft.body.kind === 'json' ? 'JSON 请求正文' : step.draft.body.kind === 'form' ? '表单键值对（JSON 数组）' : '原始请求正文' }}</span>
            <textarea rows="5" :value="bodyText(step)" @input="updateBody(step,$event)"></textarea>
          </label>
          <p v-if="step.edit_error" class="dataset-message error-message">{{ step.edit_error }}</p>
          <div v-if="step.draft.body.kind === 'multipart'" class="multipart-editor">
            <div v-for="(part,indexPart) in step.draft.body.parts" :key="`${part.name}-${indexPart}`" class="multipart-part">
              <strong>{{ part.name }}</strong>
              <span v-if="part.is_file && assets[part.value]" class="muted">{{ part.filename }} · {{ assets[part.value].size_bytes }} 字节</span>
              <label v-else-if="part.is_file" class="dataset-field"><span>选择受管理文件</span><input type="file" @change="uploadPart(step,indexPart,$event)" /></label>
              <label v-else class="dataset-field"><span>文本字段 · {{ part.name }}</span><input v-model="part.value" type="text" maxlength="65536" /></label>
            </div>
          </div>
          <div v-if="mappingTargets(step).length" class="mapping-list">
            <div class="detail-title"><h3>请求字段绑定</h3><span>本机规则候选；需手动采用，任务保存前校验全部用例</span></div>
            <div v-for="target in mappingTargets(step)" :key="target.key" class="mapping-row">
              <code>{{ target.label }}</code>
              <select :value="bindingValue(step,target)" @change="setBinding(step,target,$event.target.value)">
                <option value="">使用固定草稿值</option>
                <option v-for="option in sourceOptions(index)" :key="option.value" :value="option.value">{{ option.label }}</option>
              </select>
              <div v-if="recommendation(index,target)" class="mapping-suggestion">
                <button class="button" type="button" :title="recommendation(index,target).reason"
                  @click="applyRecommendation(step,target,recommendation(index,target))">
                  采用{{ recommendation(index,target).confidence === 'high' ? '强匹配' : '待复核' }}建议
                </button>
                <span class="muted">{{ recommendation(index,target).source_label }} · {{ recommendation(index,target).reason }}</span>
              </div>
            </div>
          </div>
          <fieldset v-if="testKind === 'performance'" class="stream-profile">
            <legend>流式 AI 指标（SSE）</legend>
            <label class="dataset-field"><span><input v-model="step.streamingEnabled" type="checkbox" /> 此步骤返回 SSE 生成内容</span></label>
            <template v-if="step.streamingEnabled">
              <label class="dataset-field"><span>模型标识（记录在运行配置，便于解释 Token 来源）</span><input v-model="step.streamingModelId" maxlength="256" placeholder="例如 qwen3-8b-local" /></label>
              <label class="dataset-field"><span>生成文本 JSON Pointer（空表示事件 data 本身是文本）</span><input v-model="step.streamingTextPointer" maxlength="2048" placeholder="/choices/0/delta/content" /></label>
              <label class="dataset-field"><span>服务端输出 Token 数 JSON Pointer（可选，优先于估算）</span><input v-model="step.streamingUsagePointer" maxlength="2048" placeholder="/usage/completion_tokens" /></label>
              <p class="muted">当前按通用 SSE 事件名识别；未接入本地模型专属资源时将明确标注为估算，不会以字符数冒充精确 Token。逐 Token 间隔只有协议明确支持时才显示实测。</p>
            </template>
          </fieldset>
          <fieldset v-if="testKind === 'performance'" class="cv-profile">
            <legend>CV / 图像与视频工作量（可选）</legend>
            <label class="dataset-field"><span><input v-model="step.cvMetricsEnabled" type="checkbox" /> 此步骤是 CV/VLM 推理步骤，使用数据集中的显式工作量字段</span></label>
            <template v-if="step.cvMetricsEnabled">
              <p class="muted">这里只读取数据集整数指针，不检查附件字节、不猜图片/帧数；至少填写图片数或帧数。像素可填总像素数，或按单图/单帧宽×高乘对应数量派生；宽高用于该请求内尺寸一致的图片或帧。若单次请求图片尺寸不同，或同时包含图片和视频帧，请显式提供合计像素数。输入字节也须由数据集显式提供。</p>
              <label class="dataset-field"><span>图片数 JSON Pointer</span><input v-model="step.cvImagesPointer" maxlength="512" placeholder="/values/image_count"></label>
              <label class="dataset-field"><span>帧数 JSON Pointer</span><input v-model="step.cvFramesPointer" maxlength="512" placeholder="/values/frame_count"></label>
              <label class="dataset-field"><span>总像素数 JSON Pointer（与宽/高二选一）</span><input v-model="step.cvPixelsPointer" maxlength="512" placeholder="/values/total_pixels"></label>
              <div class="extraction-row">
                <label class="dataset-field"><span>宽度 JSON Pointer（需同时填写高度）</span><input v-model="step.cvWidthPointer" maxlength="512" placeholder="/values/width"></label>
                <label class="dataset-field"><span>高度 JSON Pointer</span><input v-model="step.cvHeightPointer" maxlength="512" placeholder="/values/height"></label>
              </div>
              <label class="dataset-field"><span>输入字节数 JSON Pointer（可选）</span><input v-model="step.cvInputBytesPointer" maxlength="512" placeholder="/values/input_bytes"></label>
            </template>
          </fieldset>
          <div class="extraction-row">
            <label class="dataset-field"><span>响应提取名（上传 ID 等）</span><input v-model="step.extraction_name" placeholder="file_id" /></label>
            <label class="dataset-field"><span>JSON Pointer</span><input v-model="step.extraction_pointer" placeholder="/data/id" /></label>
          </div>
          <div class="dataset-actions">
            <button class="button" type="button" :disabled="!datasetId" @click="previewStep(step)">本地渲染预览并获取映射建议（不联网）</button>
          </div>
          <details v-if="rendered[step.step_id]" class="workflow-preview">
            <summary>渲染后的请求样例 · {{ rendered[step.step_id].case_id }}</summary>
            <pre>{{ JSON.stringify(rendered[step.step_id].request, null, 2) }}</pre>
            <p v-if="rendered[step.step_id].unresolved_response_bindings.length" class="muted">
              后续响应来源尚未执行，预览保留未解析映射：{{ rendered[step.step_id].unresolved_response_bindings.map(item => `${item.source_step}.${item.source_name}`).join('、') }}
            </p>
          </details>
        </article>
      </section>
    </div>
  </div>
</template>
