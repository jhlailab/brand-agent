<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import {
  ArrowRight, BookOpen, Check, ChevronDown, ChevronRight, CircleCheck, Download, FolderClosed,
  Laptop, LoaderCircle, Plus, Save, Store, X,
} from 'lucide-vue-next'
import {
  api, ApiError, errorText, fields, labels, localTime, type Config, type ExportData, type Field,
  type Operation, type Session, type Summary,
} from './api'
import ChatPane from './ChatPane.vue'
import Modal from './Modal.vue'
import Profile from './Profile.vue'

const config = ref<Config>()
const current = ref<Session>()
const name = ref('')
const chat = ref<InstanceType<typeof ChatPane>>()
const loading = ref(false)
const opening = ref(false)
const streaming = ref(false)
const patching = ref(false)
const saving = ref(false)
const busy = computed(() => opening.value || loading.value || streaming.value || patching.value || saving.value)
const panel = ref(false)
const pop = ref<'export' | 'history' | 'config' | ''>('')
const history = ref<Summary[]>([])
const changed = ref<Field[]>([])
const warning = ref('')
const success = ref('')
const downloaded = ref(false)
const welcome = computed(() => {
  const cfg = config.value
  if (!cfg) return '输入品牌或门店名称，创建你的品牌档案。'
  if (!cfg.model_ready) return '当前为手动模式，创建后可以直接填写品牌资料。'
  if (!cfg.web_ready && !cfg.poi_ready) return '联网搜索尚未配置，我们可以通过对话完善档案。'
  return '我会查找公开资料，和你一起完善品牌档案。'
})
const partial = computed(() => !config.value?.model_ready || !config.value.poi_ready || !config.value.web_ready)
const pending = computed(() => current.value?.facts.filter(f => f.status === 'pending').length ?? 0)
const details = computed(() => {
  const cfg = config.value
  if (!cfg) return []
  return [
    { key: 'model', label: '对话模型', name: cfg.model, ready: cfg.model_ready },
    { key: 'poi', label: '门店检索', name: '高德地图', ready: cfg.poi_ready },
    { key: 'web', label: '网页检索', name: cfg.web, ready: cfg.web_ready },
  ] as const
})
let timer: number
let highlight: number
function notify(text: string) {
  success.value = text
  window.clearTimeout(timer)
  timer = window.setTimeout(() => { success.value = '' }, 2300)
}
function update(next: Session, changes: Field[] = []) {
  const previous = current.value
  if (previous && (previous.id !== next.id || previous.revision > next.revision ||
    (previous.revision === next.revision && previous.updated_at > next.updated_at))) return
  current.value = next
  document.title = next.name + ' · Brand Agent'
  if (changes.length) {
    changed.value = changes
    window.clearTimeout(highlight)
    highlight = window.setTimeout(() => { changed.value = [] }, 2100)
  }
}
function select(item?: Session) {
  const hash = item ? '#/' + item.id : ''
  window.history.replaceState(null, '', location.pathname + hash)
  document.title = item ? item.name + ' · Brand Agent' : 'Brand Agent · 品牌档案'
  opening.value = !!item?.active_run && item.messages.length === 1 && item.searches.length < 2
  current.value = item
  pop.value = ''
  name.value = warning.value = success.value = ''
  panel.value = false
  changed.value = []
}
async function create() {
  if (!name.value.trim() || busy.value) return
  warning.value = ''
  loading.value = true
  try {
    select(await api<Session>('/sessions', { name: name.value.trim() }))
    opening.value = true
    await nextTick()
    chat.value?.start()
  } catch (e) { warning.value = errorText(e) }
  finally { loading.value = false }
}
async function openSession(id: string) {
  loading.value = true
  pop.value = ''
  try { select(await api<Session>('/sessions/' + id)) }
  catch (e) { warning.value = errorText(e) }
  finally { loading.value = false }
}
async function removeSession(id:string, name:string) {
  if(busy.value || !window.confirm('确定删除「'+name+'」及其对话和检索记录吗？删除后无法恢复。'))return
  loading.value=true
  try {
    await api('/sessions/'+id,undefined,'DELETE')
    if(current.value?.id===id) select()
    history.value=history.value.filter(row=>row.id!==id)
    pop.value='history'
    notify('档案已删除')
  }catch(e){pop.value='';warning.value=errorText(e)}
  finally{loading.value=false}
}
async function showHistory() {
  loading.value = true
  warning.value = ''
  try {
    history.value = await api<Summary[]>('/sessions')
    pop.value = 'history'
  } catch (e) { warning.value = errorText(e) }
  finally { loading.value = false }
}
async function refresh(save = false) {
  if (!current.value) return
  saving.value = true
  warning.value = ''
  try {
    update(await api<Session>('/sessions/' + current.value.id))
    if (save) notify('已保存到本机')
  } catch (e) { warning.value = errorText(e) }
  finally { saving.value = false }
}
async function patch(operations: Operation[], expected_revision: number) {
  const prev = current.value!
  patching.value = true
  try {
    const next = await api<Session>('/sessions/' + prev.id + '/profile', { operations, expected_revision }, 'PATCH')
    const differences = fields.filter(field => {
      const byField = (s: Session) => JSON.stringify(s.facts.filter(f => f.field === field))
      return byField(prev) !== byField(next)
    })
    update(next, differences)
    if (next.messages.at(-1)?.superseded && !next.paused && config.value?.model_ready) {
      await nextTick()
      chat.value?.edited(next.revision)
    }
    notify('档案已更新')
  } catch (e) {
    if (e instanceof ApiError && e.status === 409) await refresh()
    throw e
  } finally { patching.value = false }
}
async function preview() {
  const active = current.value!
  const revision = active.revision
  saving.value = true
  warning.value = ''
  try {
    const result = await api<ExportData>('/sessions/' + active.id + '/export')
    if (current.value?.revision === revision) current.value.export = result
    downloaded.value = false
    pop.value = 'export'
  } catch (e) { warning.value = errorText(e) }
  finally { saving.value = false }
}
function download() {
  const { name, export: data } = current.value!
  const content = data.compatible ? data.payload : data
  const blob = new Blob([JSON.stringify(content, null, 2)], { type: 'application/json' })
  const a = document.createElement('a')
  a.href = URL.createObjectURL(blob)
  a.download = name.replace(/[<>:"/\\|?*]/g, '_') + (data.compatible ? '-GEO' : '-草稿') + '.json'
  a.click()
  window.setTimeout(() => URL.revokeObjectURL(a.href), 8000)
  downloaded.value = true
}
async function loadConfig() {
  try {
    config.value = await api<Config>('/config')
    warning.value = ''
  } catch (e) { warning.value = errorText(e) }
}
onMounted(async () => {
  await loadConfig()
  const id = location.hash.match(/^#\/([\w-]+)$/)?.[1]
  if (id) await openSession(id)
})
</script>

<template>
  <div class="shell" :class="{ active: current && !opening }">
    <header class="topbar row">
      <button class="brand" title="新建品牌档案" :disabled="busy" @click="select()">
        <img src="/mark.svg" alt=""><span>Brand Agent</span>
      </button>
      <span class="divider" v-if="current && !opening" />
      <span class="session-name" v-if="current && !opening">{{ current.name }}</span>
      <nav class="row">
        <button v-if="!opening" data-testid="history" class="history ghost" :disabled="busy" aria-label="我的品牌档案"
          title="我的品牌档案" @click="showHistory"><FolderClosed /><span>我的品牌档案</span></button>
        <template v-if="current && !opening">
          <button data-testid="save" class="ghost" aria-label="保存" title="保存到本机" :disabled="patching || saving"
            @click="refresh(true)"><Save /><span>保存</span></button>
          <button data-testid="export" class="primary" :disabled="patching || saving" @click="preview">
            <Download /><span>完成与导出</span>
          </button>
        </template>
      </nav>
    </header>

    <div v-if="warning" class="warn row banner" role="alert">
      <span>{{ warning }}</span>
      <button v-if="!config" class="link" @click="loadConfig">重新连接</button>
      <button aria-label="关闭提示" class="icon" @click="warning = ''"><X /></button>
    </div>

    <template v-if="!current">
      <main class="welcome scroll">
        <div class="hero">
          <img class="hero-art" src="/archive.svg" alt="">
          <h1>你的品牌叫什么名字？</h1>
          <p>{{ welcome }}</p>
          <form class="create row" @submit.prevent="create">
            <Store />
            <input v-model="name" aria-label="品牌名称" data-testid="brand-name" maxlength="100" required
              placeholder="输入品牌或门店名称" autocomplete="organization">
            <button type="submit" class="primary" :disabled="loading || !name.trim()" data-testid="create">
              <LoaderCircle v-if="loading" class="spin" />
              <template v-else>开始<ArrowRight /></template>
            </button>
          </form>
          <p class="privacy">档案保存在本机，仅导出你确认的资料</p>
        </div>
      </main>
      <footer class="home-foot">
        <button class="status-button" @click="pop = 'config'">
          <i :class="{ limited: partial }"></i>
          {{ !config ? '检查配置中' : !config.model_ready ? '手动模式' : config.model }}
          {{ config?.model_ready && partial ? '· 部分检索未配置' : '' }}
          <ChevronDown />
        </button>
      </footer>
    </template>

    <main v-else-if="opening" class="brand-loading" role="status" aria-live="polite" data-testid="brand-loading">
      <div class="lookup-mark" aria-hidden="true"><img src="/mark.svg" alt=""></div>
      <h1>正在查找品牌公开资料</h1>
      <p>我会整理与「{{current?.name}}」相关的经营线索。</p>
      <p>接下来，你可以核对资料，也可以直接补充。</p>
    </main>
    <main v-if="current" v-show="!opening" class="workspace" :class="{ showProfile: panel }">
      <button class="mobile-profile row" data-testid="mobile-profile" :aria-expanded="panel" @click="panel = !panel">
        <BookOpen />品牌资料
        <ChevronDown :class="{ flipped: panel }"/>
      </button>
      <Profile :session="current" :changed="changed" :patch="patch" :key="'p' + current.id" />
      <ChatPane @ready="opening = false" :session="current" :config="config" ref="chat" :key="current.id"
        @settings="pop = 'config'" @update="update" @busy="streaming = $event" @refresh="refresh()" />
    </main>
    <div v-if="success" class="toast" role="status"><Check />{{ success }}</div>

    <Modal v-if="pop === 'history'" title="我的品牌档案" @close="pop = ''">
      <p v-if="!history.length" class="muted">还没有档案，输入品牌名称即可开始。</p>
      <div v-for="item in history" :key="item.id" class="row"><button class="list-row row" style="flex:1;min-width:0" @click="openSession(item.id)">
        <span class="initial">{{ item.name.slice(0, 1) }}</span>
        <div><strong>{{ item.name }}</strong><p class="muted">{{ localTime(item.updated_at) }}</p></div>
        <span :class="item.compatible ? 'ok' : 'muted'">{{ item.compatible ? '可提交' : '草稿' }}</span>
        <ChevronRight />
      </button>
      <button class="ghost" style="color:#ac3745" :aria-label="'删除档案'+item.name" data-testid="delete-session" :disabled="busy" @click="removeSession(item.id,item.name)">删除</button>
      </div>
      <template #footer><button class="primary" data-testid="new" @click="select()"><Plus />新建档案</button></template>
    </Modal>

    <Modal v-if="pop === 'config'" title="运行状态" @close="pop = ''">
      <div class="form">
        <p class="muted"><Laptop /> 档案自动保存在本机。检索使用品牌名称等公开线索，对话资料发送至所配置的模型。</p>
        <div class="list-row row" v-for="item in details" :key="item.key">
          <div><strong>{{ item.label }}</strong><p class="muted">{{ item.name }}</p></div>
          <span :class="item.ready ? 'ok' : 'pending'">{{ item.ready ? '已配置' : '未配置' }}</span>
        </div>
        <p v-if="partial" class="note">部分服务尚未配置，请检查项目根目录的 .env 文件并重启服务。</p>
      </div>
    </Modal>

    <Modal v-if="pop === 'export' && current" title="完成与导出" wide @close="pop = ''">
      <div class="form">
        <strong class="ok" v-if="current.export.compatible"><CircleCheck /> 满足 GEO 提交要求</strong>
        <div class="note" v-else>
          <strong>当前可导出草稿</strong>
          <ul><li v-for="issue in current.export.issues" :key="issue">{{ issue }}</li></ul>
        </div>
        <p class="muted">仅导出已确认资料{{ pending ? '，已排除 ' + pending + ' 项待确认内容' : '' }}。</p>
        <dl class="facts-list">
          <template v-for="key in fields" :key="key">
            <dt>{{ labels[key] }}</dt>
            <dd>{{ current.export.payload[key] || '—' }}</dd>
          </template>
        </dl>
      </div>
      <template #footer>
        <button class="ghost" @click="pop = ''">继续补充</button>
        <button class="primary" data-testid="download" @click="download">
          <Check v-if="downloaded" /><Download v-else />
          {{ current.export.compatible ? '下载 GEO JSON' : '下载草稿 JSON' }}
        </button>
      </template>
    </Modal>
  </div>
</template>

<style scoped>
.brand-loading {
  flex: 1;
  min-height: 0;
  overflow: auto;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  padding: 24px 24px 12vh;
  overflow-wrap: anywhere;
}
.lookup-mark { position:relative; padding:14px; margin-bottom:26px }
.lookup-mark img { width:48px;display:block }
.lookup-mark::before {
  content:"";
  position:absolute;
  inset:0;
  border:2px solid #e7e4ff;
  border-top-color:var(--primary);
  border-radius:50%;
  animation:lookup-turn 1.4s linear infinite;
}
.brand-loading h1 { font-size:clamp(23px,3vw,30px);margin:0 0 12px }
.brand-loading p { color:var(--muted);max-width:100%;margin:2px 0;line-height:1.75 }
@keyframes lookup-turn { to {transform:rotate(360deg)} }
@media(prefers-reduced-motion:reduce) { .lookup-mark::before {animation:none} }
</style>
