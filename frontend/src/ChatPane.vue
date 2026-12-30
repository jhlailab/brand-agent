<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  ArrowUp, ChevronDown, CircleAlert, ExternalLink, Globe2, LoaderCircle, MapPin, Square, X,
} from 'lucide-vue-next'
import {
  stream, api, ApiError, errorText, externalUrl, localTime, type Config, type Field, type Search, type Session,
  type Message, type ReplyAction, type ReplyIntent,
} from './api'
import Modal from './Modal.vue'
import ReplyActions from './ReplyActions.vue'
import AddressCard from './AddressCard.vue'

const props = defineProps<{ session: Session; config?: Config }>()
const emit = defineEmits<{
  update: [data: Session, fields?: Field[]]
  busy: [value: boolean]
  refresh: []
  ready: []
  settings: []
}>()
const text = ref('')
const selection = ref<number[]>([])
const latest = computed(() => props.session.messages.at(-1))
watch([() => latest.value?.id, () => props.session.revision], () => { selection.value = [] })
const draft = ref('')
const step = ref('')
const answer = ref('')
const busy = ref(false)
const elapsed = ref(0)
let clock: ReturnType<typeof setInterval> | undefined
watch(busy, active => {
  clearInterval(clock)
  elapsed.value = 0
  if (active) {
    const start = Date.now()
    clock = setInterval(() => { elapsed.value = Math.floor((Date.now() - start) / 1000) }, 1000)
  }
})
const warning = ref('')
const transcript = ref<HTMLElement>()
const input = ref<HTMLTextAreaElement>()
const historyLength = ref(0)
const searchDetail = ref<Search>()
const extra = ref<Search[]>([])
const expanded = ref(false)
const statusLabels = { success: '有结果', empty: '未匹配', error: '检索失败', unavailable: '暂不可用' }
const searchLog = computed(() => {
  const saved = props.session.searches
  const matching = (a: Search, b: Search) => a.kind === b.kind && a.query === b.query && a.city === b.city
  return [...saved, ...extra.value.filter(a => !saved.some(b => matching(a, b)))]
})
const offline = computed(() => props.config?.model_ready === false)

function questionText(m:Session['messages'][number]){
  if(m.role!=='assistant'||!m.options?.length||/（单选）|（可多选）/.test(m.text))return m.text
  return m.text+(m.mode==='multi'?'（可多选）':'（单选）')
}
const disabled = computed(() => offline.value)
const optimistic = computed(() => draft.value && props.session.messages.length <= historyLength.value)
let controller: AbortController | undefined
let follow = true
function checkScroll() {
  const el = transcript.value!
  follow = el.scrollHeight - el.scrollTop - el.clientHeight < 80
}
async function showLatest() {
  await nextTick()
  const el = transcript.value
  if (!follow || !el) return
  const last = el.querySelector<HTMLElement>('.message.assistant:last-child')
  if (!busy.value && last && last.offsetHeight > el.clientHeight - 36) {
    // Keep the question and the start of a tall review card in view on small screens.
    el.scrollTop += last.getBoundingClientRect().top - el.getBoundingClientRect().top - 12
  } else el.scrollTop = el.scrollHeight
}
watch([step, answer, busy, searchLog, () => props.session.messages.length], showLatest)
watch(text, async () => {
  await nextTick()
  if (!input.value) return
  input.value.style.height = 'auto'
  input.value.style.height = input.value.scrollHeight + 'px'
})
let runId = ''
function stopTurn() {
  if (busy.value && runId) {
    api('/sessions/'+props.session.id+'/runs/'+runId+'/stop',{}).catch(e=>{warning.value=errorText(e)})
  }
}
function resumeActive() {
  const id = props.session.active_run
  if (id && !busy.value) void send('',false,undefined,'',id)
}
onMounted(() => {
  showLatest()
  if (latest.value?.role==='user' && props.session.last_run?.state==='cancelled') {
    warning.value='上轮已停止，已保存的资料会保留。'
  } else if(latest.value?.role==='user' && props.session.last_run?.state==='failed') {
    warning.value='上轮未能完成，你的输入已保留。可以接着聊。'
  }
  resumeActive()
})
function restoreOnReconnect() {
  if (!busy.value) api<Session>('/sessions/'+props.session.id).then(async s => {
    if (busy.value || s.id!==props.session.id) return
    emit('update',s)
    await nextTick()
    resumeActive()
  }).catch(()=>{})
}
onMounted(()=>window.addEventListener('online',restoreOnReconnect))
onBeforeUnmount(()=>window.removeEventListener('online',restoreOnReconnect))
onBeforeUnmount(() => {
  clearInterval(clock)
  controller?.abort()
})
function picked(m: Message) {
  if (m.selected?.length) return m.selected
  return m.reviewed?.map(f=>[f.scope,f.value].filter(Boolean).join(' · ')) || []
}
function respond(intent: ReplyIntent, label = '') {
  const message = latest.value
  if (!message || busy.value) return
  const action = { ...intent, message_id: message.id, expected_revision: props.session.revision }


  if(intent.kind==='address') {
    const source=props.session.searches.flatMap(r=>r.sources).find(r=>r.id===intent.fact_ids?.[0])
    send(source?'确认高德地址':label,false,action,label)
    return
  }
  if (intent.kind === 'select') {
    const choices = intent.indices?.map(i => message.options?.[i]).join('、')
    send(label, false, action, [choices, label].filter(Boolean).join('，'))
  } else send(label, false, action)
}
function submit() {
  send()
}
async function send(message = text.value, initial = false, action?: ReplyAction, preview?: string, resumeId?: string, editRevision?: number) {
  message = message.trim()
  if (busy.value || (!resumeId && editRevision===undefined && !initial && ((!message && !action) || (!action && disabled.value)))) return
  runId = resumeId || crypto.randomUUID()
  const call = new AbortController()
  controller = call
  const fromComposer = !action && !resumeId && editRevision===undefined && message === text.value.trim()
  if (fromComposer) text.value = ''
  historyLength.value = props.session.messages.length
  draft.value = preview || message
  warning.value = ''
  step.value = initial ? '正在查找公开资料…' : '正在整理你的补充…'
  follow = true
  busy.value = true
  emit('busy', true)

  let received = false
  try {
    await stream(props.session.id, message, call.signal, event => {
      if (event.type === 'run.started') received = true
      switch (event.type) {
        case 'initial.ready': step.value='正在整理可能相关的经营信息…'; emit('ready'); break
        case 'status': step.value = event.data.message; break
        case 'assistant.reset': answer.value=''; break
        case 'assistant.delta': answer.value += event.data.text; break
        case 'search.completed': extra.value.push(event.data.search); break
        case 'profile.updated': emit('update', event.data.session, event.data.changed_fields); break
        case 'turn.completed': emit('update', event.data.session); break
        case 'error': warning.value = event.data.message; emit('refresh'); break
      }
    }, action, runId, !!resumeId, editRevision)
  } catch (e) {
    if (fromComposer && !received && !text.value && !call.signal.aborted) text.value = message
    warning.value = call.signal.aborted ? '已停止本轮，已保存的资料会保留。' : errorText(e)
    if (!call.signal.aborted && (received || !(e instanceof ApiError) || e.status===409)) {
      try {
        const saved = await api<Session>('/sessions/'+props.session.id)
        emit('update', saved)
        if (saved.messages.some(m=>m.request_id===runId) && fromComposer && text.value===message) text.value=''
        if (saved.active_run === runId) {
          warning.value = '回复仍在后台生成，重新打开档案可接着查看。'
        } else if (saved.last_run?.id === runId && saved.last_run.state!=='failed') {
          warning.value = ''
        }
      } catch { /* The disconnected client keeps the unsent draft. */ }
    }
  } finally {
    if (received && props.session.messages.length>historyLength.value) selection.value = []
    if (initial || resumeId) emit('ready')
    controller = undefined
    runId = ""
    busy.value = false
    answer.value = draft.value = step.value = ''
    extra.value = []
    emit('busy', false)
    if (window.matchMedia('(pointer: fine)').matches) input.value?.focus({ preventScroll: true })
  }
}
function enter(event: KeyboardEvent) {
  if (event.key !== 'Enter' || event.shiftKey || event.isComposing || event.keyCode === 229) return
  event.preventDefault()
  submit()
}
defineExpose({
  start: () => send('', true),
  edited: (revision:number) => send('',false,undefined,'',undefined,revision)
})
</script>

<template>
  <section class="pane chat" data-testid="chat" aria-label="品牌助手">
    <header class="pane-head row">
      <h2>品牌助手</h2>
      <small v-if="session.paused">采集已暂停</small>
      <button class="status-button" title="查看服务状态" @click="emit('settings')">
        <i :class="{ limited: !config?.model_ready }"></i>
        {{ !config ? '检查配置中' : offline ? '手动模式' : config.model }}<ChevronDown />
      </button>
    </header>
    <div ref="transcript" class="transcript scroll" @scroll="checkScroll">
      <div class="conversation">
        <template v-for="(message, index) in session.messages" :key="message.id">
          <div v-if="(index!==0 || message.role!=='user') && message.action!=='manual'" class="message" :class="message.role">
            <img v-if="message.role === 'assistant'" src="/mark.svg" alt="助手">
            <div class="message-content">
              <div v-if="message.role==='user' && picked(message).length" class="picked">
                <small v-if="message.action==='reject'">已排除</small>
                <span v-for="(item,n) in picked(message)" :key="n">{{message.action==='reject'?'×':'✓'}} {{item}}</span>
                <p v-if="message.supplement">{{message.supplement}}</p>
              </div>
              <p v-else-if="message.role === 'user'">{{ message.text }}</p>
              <p v-else><template v-for="(chunk, i) in questionText(message).split(/(\*\*[^*\n]+\*\*)/g)" :key="i"><strong v-if="i % 2">{{ chunk.slice(2, -2) }}</strong><template v-else>{{ chunk }}</template></template></p>
              <small v-if="message.superseded" class="muted">档案已手动更新，按最新资料继续。</small>
              <AddressCard v-if="index===session.messages.length-1 && !busy && !message.superseded && (message.mode==='address'||message.source_ids?.length)" :session="session" @update="emit('update',$event)" @respond="respond" />
              <div v-if="message.review_items?.length && (message.superseded || (session.messages[index+1] && !['confirm','reject'].includes(session.messages[index+1]?.action||'')))" class="picked">
                <span v-for="item in message.review_items" :key="item.id">{{item.scope}} {{item.value}}</span>
              </div>
              <ReplyActions v-if="message.role === 'assistant' && index === session.messages.length - 1 && !message.superseded && message.mode!=='address' && !message.source_ids?.length"
                v-show="!busy" :inert="busy" @update="emit('update',$event)" :key="message.id"  v-model:selection="selection" :session="session" :message="message" @respond="respond" />
            </div>
          </div>
          <div v-if="index === 0 && searchLog.length" class="searches">
            <button v-for="(s, n) in searchLog" :key="n" :class="{ limited: ['error','unavailable'].includes(s.status) }"
              :title="s.message || s.query" @click="searchDetail = s">
              <component :is="s.kind === 'poi' ? MapPin : Globe2" />
              {{ s.kind === 'poi' ? '高德地图' : '网页搜索' }}
              <span>{{ s.sources.length ? s.sources.length + ' 条' : statusLabels[s.status] }}</span><ChevronDown />
            </button>
          </div>
        </template>
        <div v-if="optimistic" class="message user"><div class="message-content"><p>{{ draft }}</p></div></div>
        <div v-if="busy" class="message assistant" role="status">
          <img src="/mark.svg" alt="助手">
          <div class="message-content">
            <p v-if="answer" class="stream">{{ answer }}</p>
            <p v-else class="step"><LoaderCircle class="spin" />{{ step }} <small v-if="elapsed>=4">{{elapsed}} 秒</small></p>
          </div>
        </div>
      </div>
    </div>

    <div class="chat-bottom">
      <div v-if="warning" class="warn row" role="alert">
        <CircleAlert /><span>{{ warning }}</span>
        <button class="icon" title="关闭提示" @click="warning = ''"><X /></button>
      </div>
      <form class="composer" :class="{ disabled: disabled && !busy }" @submit.prevent="submit">
        <textarea v-model="text" ref="input" rows="1" data-testid="chat-input" aria-label="输入消息"
          :disabled="disabled && !busy" :maxlength="16000" @keydown="enter"
          :placeholder="offline ? '未配置对话模型，可手动编辑品牌资料' : '可以回答问题，也可以直接提问或修改资料…'" />
        <button v-if="busy" type="button" class="primary icon send" aria-label="停止" title="停止"
          @click="stopTurn"><Square fill="currentColor" /></button>
        <button v-else class="primary icon send" aria-label="发送" title="发送" data-testid="send"
          :disabled="disabled || !text.trim()"><ArrowUp /></button>
      </form>
      <div class="composer-foot">
        <span>公开资料需经你确认后才会导出</span>
        <button v-if="searchLog.length" @click="expanded = true"><Globe2 />检索记录</button>
      </div>
    </div>

    <Modal v-if="expanded && !searchDetail" title="检索记录" @close="expanded = false">
      <div class="form">
        <button v-for="(s, index) in searchLog" :key="index" class="list-row row" @click="searchDetail = s">
          <div><strong>{{ s.query }} {{ s.city }}</strong><p class="muted">{{ s.provider }}</p></div>
          <span>{{ statusLabels[s.status] }}</span>
        </button>
      </div>
    </Modal>
    <Modal v-if="searchDetail" :title="searchDetail.kind === 'poi' ? '高德地图检索' : '网页检索'"
      @close="searchDetail = undefined">
      <div class="form">
        <strong>{{ searchDetail.query }} {{ searchDetail.city }}</strong>
        <p class="muted">{{ searchDetail.provider }} · {{ statusLabels[searchDetail.status] }}</p>
        <p v-if="searchDetail.message" :class="['error','unavailable'].includes(searchDetail.status) ? 'warn' : 'muted'">
          {{ searchDetail.message }}
        </p>
        <article class="result" v-for="s in searchDetail.sources" :key="s.id">
          <a v-if="externalUrl(s.url)" class="link" :href="externalUrl(s.url)" target="_blank" rel="noopener noreferrer">
            {{ s.title }} <ExternalLink />
          </a>
          <strong v-else>{{ s.title }}</strong>
          <p v-if="s.category" class="muted">{{ s.category }}</p>
          <p v-if="s.has_body === false" class="pending">仅有摘要，未取得网页正文</p>
          <p class="source-detail">{{ s.address || s.content }}</p>
          <small class="muted">{{ localTime(s.at) }}</small>
        </article>
      </div>
    </Modal>
  </section>
</template>
<style scoped>
.pane-head{gap:6px;flex-wrap:wrap;height:auto;min-height:60px}
</style>
<style scoped>
.picked{display:flex;flex-wrap:wrap;justify-content:flex-end;gap:6px}
.picked span{max-width:100%;overflow-wrap:anywhere;white-space:normal;line-height:1.55;border:1px solid #d5cdfa;border-radius:9px;padding:4px 10px;background:#faf9ff;color:#514498;font-size:14px}
.picked p,.picked small{width:100%;text-align:left}
.chat-bottom{border-top:1px solid #eeedf4}
.message.user .message-content p{line-height:1.75}
</style>
