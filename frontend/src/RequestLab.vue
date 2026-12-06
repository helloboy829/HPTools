<script setup>
import { computed, ref, watch } from 'vue'
import RequestPairs from './RequestPairs.vue'

const emit = defineEmits(['job-selected'])
const command = ref('')
const draft = ref(null)
const bodyText = ref('')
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

watch([draft, bodyText, timeout], () => {
  confirmed.value = false
  response.value = null
  saved.value = null
  error.value = ''
}, { deep: true })
watch(credentialRefs, names => {
  secrets.value = Object.fromEntries(names.map(name => [name, Object.hasOwn(secrets.value, name) ? secrets.value[name] : '']))
})

async function post(path, payload) {
  const result = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: payload })
  const data = await result.json()
  if (!result.ok) throw new Error(data.error?.message ?? '操作失败。')
  return data
}

async function action(name, work) {
  if (pending.value) return
  pending.value = name
  error.value = ''
  try {
    await work()
  } catch (problem) {
    error.value = problem.message
  } finally {
    pending.value = ''
  }
}

function startDraft(value, text = '', requestedRedirect = false) {
  draft.value = value
  bodyText.value = text
  redirect.value = requestedRedirect
  secrets.value = {}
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
    startDraft({ ...request, body: { kind: parsedBody.kind } }, text, data.redirect_requested)
    command.value = ''
  })
}

function changeKind() {
  const kind = draft.value.body.kind
  bodyText.value = kind === 'json' ? '{}' : ['form', 'multipart'].includes(kind) ? '[]' : ''
}

function authorizedPayload(settings) {
  const { body: { kind }, ...fields } = draft.value
  // valueSource is either JSON.stringify output or validated above with JSON.parse.
  const fieldsJson = JSON.stringify(fields).slice(0, -1)
  const draftSource = `${fieldsJson},"body":{"kind":${JSON.stringify(kind)},"value":${body.value.valueSource},"parts":${JSON.stringify(body.value.parts)}}}`
  const auth = JSON.stringify({ origin: origin.value, authorized: true, timeout_seconds: timeout.value, ...settings })
  return `${auth.slice(0, -1)},"draft":${draftSource}}`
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
  if (!canSubmit.value) return
  return action('save', async () => {
    saved.value = null
    const settings = { test_kind: mode.value }
    if (mode.value === 'performance') {
      settings.concurrency = concurrency.value
      if (stopBy.value === 'count') settings.request_count = count.value
      else settings.duration_seconds = duration.value
    }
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
        </fieldset>
      </section>

      <div class="lab-side">
        <section class="panel" aria-labelledby="trial-title">
          <div class="section-heading"><h2 id="trial-title">单次试发</h2></div>
          <fieldset class="lab-block" :disabled="!!pending">
            <p class="muted">目标 <code>{{ origin || '—' }}</code></p>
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
            <p class="muted">任务使用一条示例用例，复用草稿中的固定请求参数。</p>
            <button type="button" class="button lab-start" :disabled="!canSubmit" @click="save">{{ pending === 'save' ? '正在保存…' : '保存任务' }}</button>
            <div v-if="saved" class="lab-result" role="status">
              <p>任务已保存 <code>{{ saved.file }}</code></p>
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
