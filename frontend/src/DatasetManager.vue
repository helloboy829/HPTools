<script setup>
import { computed, onMounted, ref } from 'vue'

const formats = [
  { id: 'jsonl', label: 'JSONL' },
  { id: 'json', label: 'JSON' },
  { id: 'csv', label: 'CSV' },
]
const items = ref([])
const nextCursor = ref(null)
const selectedId = ref('')
const selectedRevision = ref('')
const name = ref('')
const sourceFormat = ref('jsonl')
const file = ref(null)
const preview = ref(null)
const keepRevision = ref(false)
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const notice = ref('')
const selected = computed(() => items.value.find(item => item.dataset_id === selectedId.value) ?? null)
const revisions = computed(() => selected.value?.revisions ?? [])

async function responseData(response) {
  if (response.ok) return response
  let message = '操作失败，请检查数据文件后重试。'
  try { message = (await response.json()).error?.message ?? message } catch {}
  throw new Error(message)
}

async function loadItems(preferred = selectedId.value, cursor = null, append = false) {
  loading.value = true
  error.value = ''
  try {
    const params = new URLSearchParams({ limit: '100' })
    if (cursor) params.set('cursor', cursor)
    const response = await responseData(await fetch(`/api/v1/datasets?${params}`))
    const page = await response.json()
    items.value = append ? [...items.value, ...page.items] : page.items
    nextCursor.value = page.next_cursor
    if (preferred && !items.value.some(item => item.dataset_id === preferred)) {
      const metadataResponse = await responseData(await fetch(`/api/v1/datasets/${encodeURIComponent(preferred)}`))
      const metadata = await metadataResponse.json()
      items.value.unshift(metadata)
    }
    if (preferred && items.value.some(item => item.dataset_id === preferred)) {
      await chooseDataset(preferred)
    } else if (items.value.length) {
      await chooseDataset(items.value[0].dataset_id)
    } else {
      selectedId.value = ''
      name.value = ''
      file.value = null
      preview.value = null
    }
  } catch (problem) {
    error.value = problem.message
  } finally {
    loading.value = false
  }
}

async function chooseDataset(datasetId, revisionId = '') {
  error.value = ''
  notice.value = ''
  try {
    const metadataResponse = await responseData(await fetch(`/api/v1/datasets/${encodeURIComponent(datasetId)}`))
    const metadata = await metadataResponse.json()
    selectedId.value = metadata.dataset_id
    selectedRevision.value = revisionId
    name.value = metadata.name
    sourceFormat.value = metadata.source_format
    const query = new URLSearchParams()
    if (revisionId) query.set('revision_id', revisionId)
    const suffix = query.size ? `?${query}` : ''
    const sourceResponse = await responseData(await fetch(`/api/v1/datasets/${metadata.dataset_id}/source${suffix}`))
    const blob = await sourceResponse.blob()
    file.value = new File([blob], `${metadata.name}.${metadata.source_format}`, { type: blob.type })
    const previewResponse = await responseData(await fetch(`/api/v1/datasets/${metadata.dataset_id}/preview${suffix}`))
    preview.value = await previewResponse.json()
  } catch (problem) {
    error.value = problem.message
  }
}

function chooseFile(event) {
  file.value = event.target.files?.[0] ?? null
  preview.value = null
  notice.value = ''
  if (file.value) {
    const extension = file.value.name.split('.').at(-1)?.toLowerCase()
    if (formats.some(item => item.id === extension)) sourceFormat.value = extension
  }
}

function newDataset() {
  selectedId.value = ''
  selectedRevision.value = ''
  name.value = ''
  sourceFormat.value = 'jsonl'
  file.value = null
  preview.value = null
  keepRevision.value = false
  error.value = ''
  notice.value = ''
}

async function previewFile() {
  if (!file.value) return
  loading.value = true
  error.value = ''
  try {
    const query = new URLSearchParams({ source_format: sourceFormat.value })
    const response = await responseData(await fetch(`/api/v1/datasets/preview?${query}`, {
      method: 'POST', body: file.value,
    }))
    preview.value = await response.json()
  } catch (problem) {
    error.value = problem.message
  } finally {
    loading.value = false
  }
}

async function saveDataset() {
  if (!file.value || !name.value.trim()) return
  saving.value = true
  error.value = ''
  notice.value = ''
  const wasUpdate = Boolean(selectedId.value)
  try {
    const query = new URLSearchParams({ source_format: sourceFormat.value })
    let path = '/api/v1/datasets'
    let method = 'POST'
    if (selectedId.value) {
      path += `/${encodeURIComponent(selectedId.value)}`
      query.set('save_revision', String(keepRevision.value))
      query.set('name', name.value.trim())
      method = 'PUT'
    } else {
      query.set('name', name.value.trim())
    }
    const response = await responseData(await fetch(`${path}?${query}`, {
      method, body: file.value,
    }))
    const saved = await response.json()
    await loadItems(saved.dataset_id)
    notice.value = wasUpdate
      ? (keepRevision.value ? '已更新，并保留修改前版本。' : '已更新当前工作数据集。')
      : '已创建数据集。'
  } catch (problem) {
    error.value = problem.message
  } finally {
    saving.value = false
  }
}

function loadMore() {
  if (nextCursor.value) void loadItems('', nextCursor.value, true)
}

onMounted(() => loadItems(''))
</script>

<template>
  <div class="dataset-page">
    <div class="page-heading">
      <div>
        <h1>数据集</h1>
        <p>工作数据可以继续编辑；是否保留历史版本由你选择。已经启动的 Run 使用自己的快照。</p>
      </div>
      <button class="button" type="button" :disabled="loading" @click="loadItems()">
        {{ loading ? '处理中…' : '刷新列表' }}
      </button>
    </div>

    <div class="dataset-layout">
      <aside class="panel dataset-sidebar" aria-label="数据集列表">
        <div class="section-heading"><h2>工作数据</h2><span>{{ items.length }} 个</span></div>
        <button class="button dataset-new" type="button" @click="newDataset">＋ 新建数据集</button>
        <ul class="run-list">
          <li v-for="item in items" :key="item.dataset_id">
            <button class="run-item" type="button" :aria-current="selectedId === item.dataset_id ? 'true' : undefined"
              @click="chooseDataset(item.dataset_id)">
              <span class="run-id">{{ item.name }}</span>
              <span class="run-state">{{ item.case_count }} 条 · {{ item.source_format.toUpperCase() }}</span>
            </button>
          </li>
        </ul>
        <p v-if="!items.length" class="list-note">还没有数据集。选择 CSV、JSON 或 JSONL 文件开始。</p>
        <button v-if="nextCursor" class="button dataset-new" type="button" :disabled="loading" @click="loadMore">加载更多</button>
      </aside>

      <section class="panel dataset-editor" aria-label="编辑数据集">
        <div class="section-heading">
          <h2>{{ selected ? '编辑工作数据' : '导入数据集' }}</h2>
          <span v-if="selected">当前 SHA-256：<code>{{ selected.source_sha256.slice(0, 12) }}…</code></span>
        </div>
        <div class="dataset-form">
          <label class="dataset-field">
            <span>数据集名称</span>
            <input v-model="name" type="text" maxlength="200" placeholder="例如：问答效果用例" />
          </label>
          <label class="dataset-field">
            <span>文件格式</span>
            <select v-model="sourceFormat">
              <option v-for="format in formats" :key="format.id" :value="format.id">{{ format.label }}</option>
            </select>
          </label>
          <label class="dataset-field dataset-file">
            <span>用例文件 <small>最大 32 MiB</small></span>
            <input type="file" accept=".csv,.json,.jsonl,text/csv,application/json" @change="chooseFile" />
            <small v-if="file">{{ file.name }} · {{ file.size.toLocaleString() }} 字节</small>
          </label>
          <label v-if="selected" class="dataset-check">
            <input v-model="keepRevision" type="checkbox" />
            保存当前内容为可选历史版本
          </label>
          <div class="dataset-actions">
            <button class="button" type="button" :disabled="!file || loading || saving" @click="previewFile">预览文件</button>
            <button class="button primary" type="button" :disabled="!file || !name.trim() || saving" @click="saveDataset">
              {{ saving ? '正在保存…' : (selected ? '保存修改' : '创建数据集') }}
            </button>
          </div>
          <p v-if="error" class="dataset-message error-message" role="alert">{{ error }}</p>
          <p v-if="notice" class="dataset-message success-message" role="status">{{ notice }}</p>
          <p class="muted dataset-policy">字段映射需结合具体请求目标确认，将在工作流/请求编辑器中配置；此页面只展示数据字段，不会自动猜测业务含义。附件与本地路径引用由后续受管理附件流程处理，不会因导入命令而读取任意路径。</p>
        </div>

        <div v-if="selected?.revisions?.length" class="dataset-revisions">
          <div class="section-heading"><h3>可选历史版本</h3><span>仅显示主动保留的版本</span></div>
          <div class="revision-list">
            <button v-for="revision in selected.revisions" :key="revision.revision_id" type="button"
              class="button" :aria-pressed="selectedRevision === revision.revision_id"
              @click="chooseDataset(selected.dataset_id, revision.revision_id)">
              {{ new Date(revision.created_at_utc).toLocaleString() }} · {{ revision.case_count }} 条 · {{ revision.source_sha256.slice(0, 10) }}…
            </button>
          </div>
        </div>

        <div v-if="preview" class="dataset-preview">
          <div class="section-heading"><h3>数据预览</h3><span>样例 {{ preview.samples.length }} 条{{ preview.has_more ? ' · 还有更多' : '' }}</span></div>
          <div class="dataset-fields">
            <span v-for="field in preview.fields" :key="field.path" class="pill">
              {{ field.path }} · {{ field.observed_types.join('/') || '空' }}
            </span>
          </div>
          <article v-for="sample in preview.samples" :key="sample.case_id" class="dataset-sample">
            <strong>{{ sample.ordinal }} · {{ sample.case_id }}</strong>
            <pre>{{ JSON.stringify(sample.values, null, 2) }}</pre>
          </article>
        </div>
      </section>
    </div>
  </div>
</template>
