<script setup>
import { computed, onMounted, ref } from 'vue'

const profiles = ref([])
const runtimeAvailable = ref(null)
const selectedId = ref('')
const profileId = ref('')
const aliasesText = ref('')
const revision = ref('')
const asset = ref(null)
const file = ref(null)
const busy = ref(false)
const error = ref('')
const notice = ref('')
const pendingDelete = ref('')

const canSave = computed(() => Boolean(profileId.value.trim() && aliases.value.length && (asset.value || file.value)))
const aliases = computed(() => aliasesText.value
  .split(/[\r\n,]/)
  .map(value => value.trim())
  .filter(Boolean))

async function api(path, options) {
  const response = await fetch(path, options)
  let payload = {}
  try { payload = response.status === 204 ? {} : await response.json() } catch {}
  if (!response.ok) throw new Error(payload.error?.message ?? '操作失败，请检查本机配置。')
  return payload
}

async function refresh() {
  error.value = ''
  try {
    const result = await api('/api/v1/tokenizer-profiles')
    profiles.value = result.items ?? []
    runtimeAvailable.value = result.runtime_available === true
  } catch (problem) {
    error.value = problem.message
  }
}

function resetForm() {
  selectedId.value = ''
  profileId.value = ''
  aliasesText.value = ''
  revision.value = ''
  asset.value = null
  file.value = null
  notice.value = ''
}

function editProfile(profile) {
  selectedId.value = profile.profile_id
  profileId.value = profile.profile_id
  aliasesText.value = profile.aliases.join('\n')
  revision.value = profile.revision ?? ''
  asset.value = profile.asset
  file.value = null
  notice.value = '更新别名和资源 revision 时沿用当前本地资源；更换资源请重新选择文件。'
}

function chooseFile(event) {
  const candidate = event.target.files?.[0] ?? null
  event.target.value = ''
  error.value = ''
  notice.value = ''
  if (!candidate) return
  if (!candidate.name.toLowerCase().endsWith('.json')) {
    error.value = '请选择导出的 tokenizer.json 文件。'
    return
  }
  if (candidate.size < 1 || candidate.size > 64 * 1024 * 1024) {
    error.value = 'Tokenizer 文件须为 1 字节到 64 MiB。'
    return
  }
  file.value = candidate
  asset.value = null
}

async function saveProfile() {
  if (!canSave.value || busy.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    let stored = asset.value
    if (file.value) {
      const query = new URLSearchParams({ filename: file.value.name })
      stored = await api(`/api/v1/assets?${query}`, { method: 'POST', body: file.value })
    }
    await api('/api/v1/tokenizer-profiles', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        profile_id: profileId.value.trim(),
        aliases: aliases.value,
        asset: {
          asset_id: stored.asset_id,
          sha256: stored.sha256,
          size_bytes: stored.size_bytes,
          safe_name: stored.safe_name,
        },
        revision: revision.value.trim() || null,
        tokenizer_format: 'tokenizers_json',
        chat_template_scope: 'visible_text_only',
      }),
    })
    await refresh()
    resetForm()
    notice.value = 'Tokenizer Profile 已保存。执行时按请求中的模型标识自动匹配别名。'
  } catch (problem) {
    error.value = problem.message
  } finally {
    busy.value = false
  }
}

async function deleteProfile(profileIdToDelete) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await api(`/api/v1/tokenizer-profiles/${encodeURIComponent(profileIdToDelete)}`, { method: 'DELETE' })
    notice.value = 'Profile 已从注册表移除；共享资源文件保留，不会被自动删除。'
    pendingDelete.value = ''
    if (selectedId.value === profileIdToDelete) resetForm()
    await refresh()
  } catch (problem) {
    error.value = problem.message
  } finally {
    busy.value = false
  }
}

onMounted(refresh)
</script>

<template>
  <section class="page-heading">
    <div>
      <h1>模型与 Tokenizer 资源</h1>
      <p>登记本机已获授权的 tokenizer.json；不从公网下载，也不加载模型仓库自定义代码。</p>
    </div>
    <button class="button" type="button" :disabled="busy" @click="refresh">刷新列表</button>
  </section>

  <p v-if="runtimeAvailable === false" class="warning-note" role="status">
    当前 Python 环境未检测到 tokenizers 运行库。Profile 和哈希仍会校验，但 Token 计数会明确降级为通用估算；离线发行环境需另行包含该可选依赖。
  </p>
  <p v-else-if="runtimeAvailable" class="success-note" role="status">
    已检测到本地 tokenizers 运行库；实际 Run 仍会在请求前校验资源哈希与格式。
  </p>
  <p v-if="error" class="failed" role="alert">{{ error }}</p>
  <p v-if="notice" class="muted" role="status">{{ notice }}</p>

  <div class="tokenizer-layout">
    <section class="panel tokenizer-form" aria-labelledby="tokenizer-form-title">
      <div class="section-heading">
        <h2 id="tokenizer-form-title">{{ selectedId ? '编辑 Profile' : '登记 Profile' }}</h2>
        <button v-if="selectedId" class="button" type="button" :disabled="busy" @click="resetForm">新建</button>
      </div>
      <label class="dataset-field">
        <span>Profile ID</span>
        <input v-model="profileId" maxlength="128" :disabled="busy" :readonly="!!selectedId" placeholder="qwen3-8b-local" autocomplete="off">
      </label>
      <label class="dataset-field">
        <span>模型别名（每行一个，也可用逗号分隔）</span>
        <textarea v-model="aliasesText" :disabled="busy" rows="4" maxlength="16384" placeholder="Qwen3-8B-Instruct&#10;qwen3-8b-local"></textarea>
      </label>
      <label class="dataset-field">
        <span>Tokenizer 资源 revision / 来源版本</span>
        <input v-model="revision" :disabled="busy" maxlength="256" placeholder="例如发行包版本或模型 revision">
      </label>
      <label class="dataset-field">
        <span>输出 Token 计数范围</span>
        <p class="muted">仅统计 SSE 中拼接出的可见生成文本，不追加特殊 Token，也不计算输入 Prompt 或隐藏模板。</p>
      </label>
      <label class="dataset-field">
        <span>本地 tokenizer.json（最大 64 MiB）</span>
        <input type="file" accept=".json,application/json" :disabled="busy" @change="chooseFile">
      </label>
      <p v-if="file" class="muted">待上传：{{ file.name }} · {{ file.size }} 字节</p>
      <p v-else-if="asset" class="muted">当前资源：{{ asset.safe_name }} · {{ asset.size_bytes }} 字节 · SHA-256 {{ asset.sha256.slice(0, 16) }}…</p>
      <p class="muted">资源先按 SHA-256 写入共享 AssetStore；删除 Profile 不会删除资源。上传只接受本地文件，不会执行或联网请求。</p>
      <div class="button-row">
        <button class="button primary" type="button" :disabled="!canSave || busy" @click="saveProfile">
          {{ busy ? '正在保存…' : '保存 Profile' }}
        </button>
        <button class="button" type="button" :disabled="busy" @click="resetForm">清空</button>
      </div>
    </section>

    <section class="panel tokenizer-list" aria-labelledby="tokenizer-list-title" :aria-busy="busy">
      <div class="section-heading">
        <h2 id="tokenizer-list-title">已登记模型</h2>
        <span>{{ profiles.length }} 个 Profile</span>
      </div>
      <p v-if="!profiles.length" class="muted">尚未登记离线 Tokenizer 资源。没有精确资源时性能报告会继续标注通用估算范围。</p>
      <article v-for="profile in profiles" :key="profile.profile_id" class="tokenizer-item">
        <div class="tokenizer-item-heading">
          <strong>{{ profile.profile_id }}</strong>
          <span class="pill">{{ profile.tokenizer_format }}</span>
        </div>
        <p>别名：{{ profile.aliases.join('、') }}</p>
        <p>资源：{{ profile.asset.safe_name }} · {{ profile.asset.size_bytes }} 字节</p>
        <p>SHA-256：<code>{{ profile.asset.sha256 }}</code></p>
        <p>Revision：{{ profile.revision || '未提供' }} · {{ profile.chat_template_scope }}</p>
        <div class="button-row">
          <button class="button" type="button" :disabled="busy" @click="editProfile(profile)">编辑</button>
          <button v-if="pendingDelete !== profile.profile_id" class="button danger" type="button" :disabled="busy" @click="pendingDelete = profile.profile_id">移除 Profile</button>
          <template v-else>
            <span class="muted">仅移除别名注册；资源文件会保留。</span>
            <button class="button danger" type="button" :disabled="busy" @click="deleteProfile(profile.profile_id)">确认移除</button>
            <button class="button" type="button" :disabled="busy" @click="pendingDelete = ''">取消</button>
          </template>
        </div>
      </article>
    </section>
  </div>
</template>