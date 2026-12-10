<script setup>
import { computed, ref, watch } from 'vue'
import RequestPairs from './RequestPairs.vue'

const emit = defineEmits(['job-selected'])
const command = ref('')
const draft = ref(null)
const bodyText = ref('')
const importWarnings = ref([])
const timeout = ref(30)
const redirect = ref(false)
const confirmed = ref(false)
const secrets = ref({})
const pending = ref('')
const error = ref('')
const response = ref(null)
const saved = ref(null)
const mode = ref('effect')
const concurrency = ref(1)
const stopBy = ref('count')
const count = ref(10)
const duration = ref(10)
const batchFile = ref(null)
const batchFields = ref([])
const mappings = ref([])
const batchPreview = ref(null)
const batchError = ref('')
const checkBusinessStatus = ref(false)
const responsePointer = ref('/data/status')
const responseEquals = ref('succeeded')
let nextMappingId = 0

const bodyKinds = {
  none: '无正文', json: 'JSON', text: '文本', form: '表单', multipart: 'Multipart', binary: 'UTF-8 字节',
}
const previewMessages = {
  empty: '响应没有正文。',
  over_preview_limit: '正文超出 64 KiB 预览上限。',
  unavailable: '无可显示的文本预览。',
}

const origin = computed(() => {
  try {
    const url = new URL(draft.value?.url)
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || /[?#\\]/.test(draft.value.url)) return ''
    return url.origin
  } catch {
    return ''
  }
})

const body = computed(() => {
  const kind = draft.value?.body.kind
  try {
    if (kind === 'none') return { valueSource: 'null', parts: [] }
    if (kind === 'text' || kind === 'binary') return { valueSource: JSON.stringify(bodyText.value), parts: [] }
    const parsed = JSON.parse(bodyText.value)
    if (kind === 'multipart') {
      if (!Array.isArray(parsed)) return null
      return { valueSource: 'null', parts: parsed }
    }
    if (kind === 'form' && (!Array.isArray(parsed) || !parsed.every(pair =>
      Array.isArray(pair) && pair.length === 2 && pair.every(value => typeof value === 'string'),
    ))) return null
    // Forward the validated JSON source so integers retain precision on round-trip.
    return { valueSource: bodyText.value, parts: [] }
  } catch {
    return null
  }
})

const credentialRefs = computed(() => {
  const names = new Set()
  function collect(value) {
    if (typeof value === 'string') {
      for (const match of value.matchAll(/\{\{secrets\.([A-Za-z_][A-Za-z0-9_]{0,127})\}\}/g)) names.add(match[1])
    } else if (Array.isArray(value)) value.forEach(collect)
    else if (value && typeof value === 'object') Object.values(value).forEach(collect)
  }
  if (draft.value && body.value) {
    for (const item of [...draft.value.headers, ...draft.value.query]) collect(item.value)
    collect(JSON.parse(body.value.valueSource))
    for (const part of body.value.parts) if (!part?.is_file) collect(part?.value)
  }
  return [...names].sort()
})

const hasFile = computed(() => body.value?.parts.some(part => part?.is_file))
const canSubmit = computed(() => draft.value && origin.value && body.value && !hasFile.value && confirmed.value && !pending.value)
const hasCredentials = computed(() => credentialRefs.value.every(name => typeof secrets.value[name] === 'string' && secrets.value[name].length > 0))

const canPreviewBatch = computed(() => origin.value && body.value && draft.value?.body.kind === 'json')
const canSave = computed(() => canSubmit.value && (!batchFile.value || batchPreview.value) && (
  mode.value !== 'effect' || !checkBusinessStatus.value || (responsePointer.value.startsWith('/') && responseEquals.value.length > 0)
))
const bodyTargets = computed(() => {
  if (!canPreviewBatch.value) return []
  const targets = []
  function collect(value, parent = '', depth = 0) {
    if (!value || typeof value !== 'object' || depth === 16) return
    for (const key of Object.keys(value)) {
      if (targets.length >= 256) return
      const pointer = `${parent}/${key.replaceAll('~', '~0').replaceAll('/', '~1')}`
      if (pointer.length > 512) continue
      targets.push(pointer)
      collect(value[key], pointer, depth + 1)
    }
  }
  collect(JSON.parse(body.value.valueSource))
  return targets
})

watch([draft, bodyText, timeout], () => {
  confirmed.value = false
  response.value = null
  saved.value = null
  error.value = ''
}, { deep: true })
watch([draft, bodyText, timeout, batchFile, mappings], () => {
  batchPreview.value = null
  saved.value = null
}, { deep: true, flush: 'sync' })
watch([mode, concurrency, stopBy, count, duration, checkBusinessStatus, responsePointer, responseEquals], () => {
  saved.value = null
})
watch(credentialRefs, names => {
  secrets.value = Object.fromEntries(names.map(name => [name, Object.hasOwn(secrets.value, name) ? secrets.value[name] : '']))
})

async function post(path, payload) {
  const result = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: payload })
  const data = await result.json()
  if (!result.ok) throw new Error(data.error?.message ?? '操作失败。')
  return data
}

async function action(name, work, errorTarget = error) {
  if (pending.value) return
  pending.value = name
  errorTarget.value = ''
  try {
    await work()
  } catch (problem) {
    errorTarget.value = problem.message
  } finally {
    pending.value = ''
  }
}

function startDraft(value, text = '', requestedRedirect = false, warnings = []) {
  draft.value = value
  bodyText.value = text
  importWarnings.value = warnings
  redirect.value = requestedRedirect
  secrets.value = {}
  clearBatch()
  checkBusinessStatus.value = false
}

function blank() {
  command.value = ''
  startDraft({ method: 'GET', url: '', query: [], headers: [], body: { kind: 'none' } })
}

function parse() {
  return action('parse', async () => {
    const data = await post('/api/v1/requests/parse-curl', JSON.stringify({ command: command.value }))
    const { body: parsedBody, ...request } = data.draft
    let text = ''
    if (parsedBody.kind === 'multipart') text = JSON.stringify(parsedBody.parts, null, 2)
    else if (['json', 'form'].includes(parsedBody.kind)) text = data.body_source
    else if (['text', 'binary'].includes(parsedBody.kind)) text = parsedBody.value
    startDraft({ ...request, body: { kind: parsedBody.kind } }, text, data.redirect_requested, data.warnings ?? [])
    command.value = ''
  })
}

function changeKind() {
  const kind = draft.value.body.kind
  bodyText.value = kind === 'json' ? '{}' : ['form', 'multipart'].includes(kind) ? '[]' : ''
}

function requestPayload(settings) {
  const { body: { kind }, ...fields } = draft.value
  // valueSource is either JSON.stringify output or validated above with JSON.parse.
  const fieldsJson = JSON.stringify(fields).slice(0, -1)
  const draftSource = `${fieldsJson},"body":{"kind":${JSON.stringify(kind)},"value":${body.value.valueSource},"parts":${JSON.stringify(body.value.parts)}}}`
  const options = JSON.stringify({ timeout_seconds: timeout.value, ...settings })
  return `${options.slice(0, -1)},"draft":${draftSource}}`
}

function authorizedPayload(settings) {
  return requestPayload({ origin: origin.value, authorized: true, ...settings })
}

function clearBatch() {
  batchFile.value = null
  batchFields.value = []
  mappings.value = []
  batchError.value = ''
}

function importBatch(event) {
  const file = event.target.files?.[0]
  event.target.value = ''
  if (!file) return
  return action('import-batch', async () => {
    const format = file.name.split('.').pop().toLowerCase()
    if (!/\.(csv|json|jsonl)$/i.test(file.name)) throw new Error('请选择 CSV、JSON 或 JSONL 文件。')
    if (file.size === 0 || file.size > 2 * 1024 * 1024) throw new Error('数据文件须大于 0 字节且不超过 2 MiB。')
    let text
    try {
      text = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer())
    } catch {
      throw new Error('无法读取文件，请检查文件是否为 UTF-8 编码。')
    }
    const data = await post('/api/v1/requests/preview-batch', requestPayload({ batch: { format, text } }))
    batchFile.value = { name: file.name, format, text, count: data.case_count }
    batchFields.value = data.fields
    mappings.value = []
    addMapping()
  }, batchError)
}

function addMapping() {
  mappings.value.push({ id: nextMappingId++, source: '', target: '' })
}

function batchPayload() {
  const { format, text } = batchFile.value
  return { format, text, mappings: mappings.value.map(({ source, target }) => ({ source, target })) }
}

function previewBatch() {
  batchPreview.value = null
  return action('preview-batch', async () => {
    batchPreview.value = await post('/api/v1/requests/preview-batch', requestPayload({ batch: batchPayload() }))
  }, batchError)
}

function send() {
  if (!canSubmit.value || !hasCredentials.value) return
  const credentials = Object.fromEntries(credentialRefs.value.map(name => [name, secrets.value[name]]))
  return action('send', async () => {
    response.value = null
    const payload = authorizedPayload({ credentials })
    secrets.value = {}
    response.value = await post('/api/v1/requests/send-once', payload)
  })
}

function save() {
  if (!canSave.value) return
  return action('save', async () => {
    saved.value = null
    const settings = { test_kind: mode.value }
    if (mode.value === 'performance') {
      settings.concurrency = concurrency.value
      if (stopBy.value === 'count') settings.request_count = count.value
      else settings.duration_seconds = duration.value
    }
    if (mode.value === 'effect' && checkBusinessStatus.value) {
      settings.response_check = { pointer: responsePointer.value, equals: responseEquals.value }
    }
    if (batchFile.value) settings.batch = batchPayload()
    saved.value = await post('/api/v1/local-jobs/from-request', authorizedPayload(settings))
  })
}
</script>

<template>
  <div class="request-lab">
    <div class="page-heading">
      <div>
        <h1>请求调试</h1>
        <p>检查请求参数，试发一次，再保存到本机测试。</p>
      </div>
    </div>
    <section class="panel" aria-labelledby="curl-title">
      <div class="section-heading"><h2 id="curl-title">导入 cURL</h2></div>
      <fieldset class="lab-block" :disabled="!!pending">
        <label class="lab-field">
          <span>cURL 命令</span>
          <textarea v-model="command" rows="4" maxlength="65536" autocomplete="off" spellcheck="false"
            placeholder="curl 'http://127.0.0.1:9000/example'" />
        </label>
        <p class="muted">支持浏览器的 Copy as cURL (bash)。普通字段可能包含业务数据，凭据请用专用字段。</p>
        <div class="lab-row">
          <button type="button" class="button primary" :disabled="!command.trim()" @click="parse">{{ pending === 'parse' ? '正在解析…' : '解析 cURL' }}</button>
          <button type="button" class="button" @click="blank">新建空白请求</button>
        </div>
      </fieldset>
    </section>

    <div v-if="draft" class="lab-columns">
      <section class="panel" aria-labelledby="draft-title">
        <div class="section-heading"><h2 id="draft-title">请求草稿</h2></div>
        <fieldset class="lab-block" :disabled="!!pending">
          <div class="lab-address">
            <label class="lab-field"><span>方法</span>
              <select v-model="draft.method">
                <option v-for="method in ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS']" :key="method">{{ method }}</option>
              </select>
            </label>
            <label class="lab-field"><span>URL</span><input v-model="draft.url" type="url" placeholder="http://127.0.0.1:9000/example" spellcheck="false"></label>
          </div>
          <p v-if="draft.url && !origin" class="failed muted">请输入有效的 HTTP(S) 地址，查询参数请单独填写。</p>
          <RequestPairs :items="draft.query" label="查询参数" />
          <RequestPairs :items="draft.headers" label="请求头" />
          <label class="lab-field"><span>正文类型</span>
            <select v-model="draft.body.kind" @change="changeKind">
              <option v-for="(label, value) in bodyKinds" :key="value" :value="value">{{ label }}</option>
            </select>
          </label>
          <label v-if="draft.body.kind !== 'none'" class="lab-field">
            <span>请求正文</span>
            <textarea v-model="bodyText" rows="7" spellcheck="false" autocomplete="off" />
          </label>
          <p v-if="draft.body.kind === 'form'" class="muted">表单用有序键值对数组填写，例如 <code>[["question", "示例"]]</code>。</p>
          <p v-if="!body" class="failed muted">请检查正文格式。</p>
          <p v-if="hasFile" class="failed muted">此 cURL 含文件路径提示。请在任务配置中绑定受管理附件，或删除文件项后调试。</p>
          <p v-if="redirect" class="muted">已识别 cURL 的重定向选项。试发和保存的任务均关闭自动重定向。</p>
          <p v-for="(warning, index) in importWarnings" :key="index" class="muted" role="status">{{ warning }}</p>
        </fieldset>
        <fieldset v-if="draft.body.kind === 'json' || batchFile" class="lab-block lab-batch" :disabled="!!pending">
          <h3>批量用例</h3>
          <label class="lab-field">
            <span>数据文件</span>
            <input type="file" accept=".csv,.json,.jsonl" :disabled="!canPreviewBatch" @change="importBatch">
          </label>
          <p class="muted">支持 UTF-8 CSV、JSON 对象数组和 JSONL，最多 2 MiB、5,000 条。CSV 列值按文本导入。</p>
          <p v-if="pending === 'import-batch'" role="status">正在读取用例…</p>
          <template v-if="batchFile">
            <div class="lab-row">
              <p class="lab-filename">{{ batchFile.name }} · {{ batchFile.count }} 条用例</p>
              <button type="button" class="button" @click="clearBatch">移除数据文件</button>
            </div>
            <p v-if="!canPreviewBatch" class="failed">请填写有效目标和 JSON 正文，或移除批量数据。</p>
            <p class="muted">用 <code>/字段名</code> 填写路径。同一来源可以绑定到多个目标。目标须已存在，数据类型须匹配。</p>
            <datalist id="lab-source-fields"><option v-for="field in batchFields" :key="field" :value="field" /></datalist>
            <datalist id="lab-target-fields"><option v-for="field in bodyTargets" :key="field" :value="field" /></datalist>
            <div v-for="(mapping, index) in mappings" :key="mapping.id" class="lab-pair lab-mapping">
              <label class="lab-field"><span>来源字段 {{ index + 1 }}</span>
                <input v-model="mapping.source" list="lab-source-fields" maxlength="512" placeholder="/question" spellcheck="false">
              </label>
              <label class="lab-field"><span>请求正文目标 {{ index + 1 }}</span>
                <input v-model="mapping.target" list="lab-target-fields" maxlength="512" placeholder="/inputs/userinput.query" spellcheck="false">
              </label>
              <button type="button" class="button" :aria-label="`移除映射 ${index + 1}`" @click="mappings.splice(index, 1)">移除</button>
            </div>
            <div class="lab-row">
              <button type="button" class="button" :disabled="mappings.length >= 32" @click="addMapping">添加映射</button>
              <button type="button" class="button" :disabled="!canPreviewBatch || !mappings.length || mappings.some(item => !item.source.startsWith('/') || !item.target.startsWith('/'))"
                @click="previewBatch">{{ pending === 'preview-batch' ? '正在检查…' : '预览批量请求' }}</button>
            </div>
            <div v-if="batchPreview" class="lab-result" role="status">
              <p>{{ batchPreview.case_count }} 条用例校验通过。以下是前 {{ batchPreview.samples.length }} 条绑定后的请求正文。</p>
              <details v-for="(sample, index) in batchPreview.samples" :key="sample.case_id" :open="index === 0">
                <summary>用例 {{ sample.case_id }}</summary>
                <pre v-if="sample.body_source !== null" class="lab-preview">{{ sample.body_source }}</pre>
                <p v-else class="muted">正文超出 16 KiB 预览上限。</p>
              </details>
            </div>
          </template>
          <p v-if="batchError" class="failed" role="alert">{{ batchError }}</p>
        </fieldset>
      </section>

      <div class="lab-side">
        <section class="panel" aria-labelledby="trial-title">
          <div class="section-heading"><h2 id="trial-title">单次试发</h2></div>
          <fieldset class="lab-block" :disabled="!!pending">
            <p class="muted">目标 <code>{{ origin || '—' }}</code>。试发使用草稿正文。</p>
            <label class="lab-field"><span>超时秒数</span><input v-model.number="timeout" type="number" min="1" max="120"></label>
            <label v-for="name in credentialRefs" :key="name" class="lab-field">
              <span>临时凭据 <code>{{ name }}</code></span>
              <input v-model="secrets[name]" type="password" autocomplete="off" maxlength="4096">
            </label>
            <p v-if="credentialRefs.length" class="muted">填写请求实际使用的完整值。Authorization 需含相应前缀。试发后清空。</p>
            <label class="lab-check"><input v-model="confirmed" type="checkbox" :disabled="!origin"> 我已获准请求所示目标</label>
            <button type="button" class="button primary lab-start" :disabled="!canSubmit || !hasCredentials" @click="send">{{ pending === 'send' ? '等待响应…' : '发送一次' }}</button>
            <div v-if="response" class="lab-result" role="status">
              <dl class="facts">
                <div><dt>HTTP</dt><dd>{{ response.http_status ?? '—' }}</dd></div>
                <div><dt>耗时</dt><dd>{{ response.elapsed_ms == null ? '—' : `${response.elapsed_ms.toFixed(1)} ms` }}</dd></div>
                <div><dt>响应大小</dt><dd>{{ response.received_bytes }} B</dd></div>
              </dl>
              <p v-if="response.error_code" class="failed">请求未完整结束 · <code>{{ response.error_code }}</code></p>
              <pre v-if="response.body_text !== null" class="lab-preview" aria-label="响应正文">{{ response.body_text }}</pre>
              <p v-else class="muted">{{ previewMessages[response.preview_state] }}</p>
            </div>
          </fieldset>
        </section>

        <section class="panel" aria-labelledby="save-title">
          <div class="section-heading"><h2 id="save-title">保存为任务</h2></div>
          <fieldset class="lab-block" :disabled="!!pending">
            <label class="lab-field"><span>测试类型</span>
              <select v-model="mode"><option value="effect">效果采集</option><option value="performance">性能测试</option></select>
            </label>
            <template v-if="mode === 'performance'">
              <label class="lab-field"><span>并发</span><input v-model.number="concurrency" type="number" min="1" max="100"></label>
              <label class="lab-field"><span>停止条件</span>
                <select v-model="stopBy"><option value="count">按请求数</option><option value="duration">按持续时间</option></select>
              </label>
              <label v-if="stopBy === 'count'" class="lab-field"><span>请求数</span><input v-model.number="count" type="number" min="1" max="100000"></label>
              <label v-else class="lab-field"><span>持续秒数</span><input v-model.number="duration" type="number" min="1" max="86400"></label>
            </template>
            <template v-else>
              <label class="lab-check"><input v-model="checkBusinessStatus" type="checkbox"> 检查 JSON 响应中的业务状态</label>
              <template v-if="checkBusinessStatus">
                <label class="lab-field"><span>响应字段路径</span><input v-model="responsePointer" maxlength="512" placeholder="/data/status" spellcheck="false"></label>
                <label class="lab-field"><span>期望字符串</span><input v-model="responseEquals" maxlength="128" placeholder="succeeded" spellcheck="false"></label>
                <p class="muted">字段缺失或不匹配时，用例会记为业务失败并保留响应。</p>
              </template>
            </template>
            <p v-if="!batchFile" class="muted">任务使用一条用例，复用草稿中的固定请求参数。</p>
            <p v-else class="muted">{{ batchPreview ? `使用已校验的 ${batchPreview.case_count} 条用例。` : '请先完成字段映射并预览批量请求。' }}</p>
            <button type="button" class="button lab-start" :disabled="!canSave" @click="save">{{ pending === 'save' ? '正在保存…' : '保存任务' }}</button>
            <div v-if="saved" class="lab-result" role="status">
              <p>已保存 {{ saved.case_count }} 条用例 · <code>{{ saved.file }}</code></p>
              <div v-if="Object.keys(saved.credential_env).length" class="muted">
                <p>运行前请在启动页面服务的 Python 环境中设置以下变量。</p>
                <ul><li v-for="variable in saved.credential_env" :key="variable"><code>{{ variable }}</code></li></ul>
              </div>
              <button type="button" class="button primary" @click="emit('job-selected', saved.file)">前往本机测试</button>
            </div>
          </fieldset>
        </section>
      </div>
    </div>
    <p v-if="error" class="lab-error failed" role="alert">{{ error }}</p>
  </div>
</template>
