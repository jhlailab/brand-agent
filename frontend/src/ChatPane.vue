<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  ArrowUp, ChevronDown, CircleAlert, ExternalLink, Globe2, LoaderCircle, MapPin, RotateCw, Square, X,
} from 'lucide-vue-next'
import {
  stream, errorText, externalUrl, localTime, type Config, type Field, type Search, type Session,
  type ReplyAction, type ReplyIntent,
} from './api'
import Modal from './Modal.vue'
import ReplyActions from './ReplyActions.vue'

const props = defineProps<{ session: Session; config?: Config }>()
const emit = defineEmits<{
  update: [data: Session, fields?: Field[]]
  busy: [value: boolean]
  refresh: []
  settings: []
}>()
const text = ref('')
const queue = ref(false)
const pending = computed(() => props.session.facts.filter(f=>f.status==='pending').map(f=>f.id))
const selection = ref<number[]>([])
const latest = computed(() => props.session.messages.at(-1))
watch([() => latest.value?.id, () => props.session.revision], () => { selection.value = [] })
const draft = ref('')
const step = ref('')
const answer = ref('')
const busy = ref(false)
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
const outOfBudget = computed(() => !!props.config && props.session.usage.model >= props.config.limits.model + (props.session.extra?.model || 0))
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
onMounted(showLatest)
onBeforeUnmount(() => controller?.abort())
function respond(intent: ReplyIntent, label = '') {
  const message = latest.value
  if (!message) return
  const action = { ...intent, message_id: message.id, expected_revision: props.session.revision }
  queue.value = false
  if (intent.kind === 'select') {
    const choices = intent.indices?.map(i => message.options?.[i]).join('、')
    send(label, false, action, [choices, label].filter(Boolean).join('，'))
  } else send(label, false, action)
}
function submit() {
  send()
}
async function send(message = text.value, initial = false, action?: ReplyAction, preview?: string) {
  message = message.trim()
  if (busy.value || (!initial && ((!message && !action) || (!action && disabled.value)))) return
  const call = new AbortController()
  controller = call
  const fromComposer = (!action || action.kind === 'select') && message === text.value.trim()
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
      received = true
      switch (event.type) {
        case 'status': step.value = event.data.message; break
        case 'assistant.delta': answer.value += event.data.text; break
        case 'search.completed': extra.value.push(event.data.search); break
        case 'profile.updated': emit('update', event.data.session, event.data.changed_fields); break
        case 'turn.completed': emit('update', event.data.session); break
        case 'error': warning.value = event.data.message; emit('refresh'); break
      }
    }, action)
  } catch (e) {
    if (fromComposer && !received && !text.value && !call.signal.aborted) text.value = message
    warning.value = call.signal.aborted ? '已停止本轮，已保存的资料会保留。' : errorText(e)
    emit('refresh')
  } finally {
    controller = undefined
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
defineExpose({ start: () => send('', true) })
</script>

<template>
  <section class="pane chat" data-testid="chat" aria-label="品牌助手">
    <header class="pane-head row">
      <h2>品牌助手</h2>
      <button v-if="pending.length" class="soft" :disabled="busy" @click="queue=true">待处理 {{ pending.length }} 项</button>
      <small v-if="session.paused">采集已暂停</small>
      <button class="status-button" title="查看运行模式和调用次数" @click="emit('settings')">
        <i :class="{ limited: !config?.model_ready || outOfBudget }"></i>
        {{ !config ? '检查配置中' : offline ? '手动模式' : outOfBudget ? '可追加额度' : config.model }}<ChevronDown />
      </button>
    </header>
    <Modal v-if="queue" title="待处理资料" @close="queue=false">
      <ReplyActions v-if="latest" :key="session.revision" v-model:selection="selection" :session="session"
        :message="{...latest,review:pending,options:[],mode:undefined}" @respond="respond" />
      <p v-if="!pending.length">已核对完毕</p>
    </Modal>
    <div ref="transcript" class="transcript scroll" @scroll="checkScroll">
      <div class="conversation">
        <template v-for="(message, index) in session.messages" :key="message.id">
          <div class="message" :class="message.role">
            <img v-if="message.role === 'assistant'" src="/mark.svg" alt="助手">
            <div class="message-content">
              <p v-if="message.role === 'user'">{{ message.text }}</p>
              <p v-else><template v-for="(chunk, i) in message.text.split(/(\*\*[^*\n]+\*\*)/g)" :key="i"><strong v-if="i % 2">{{ chunk.slice(2, -2) }}</strong><template v-else>{{ chunk }}</template></template></p>
              <small v-if="message.role==='assistant' && (message.mode || message.options?.length) && (index!==session.messages.length-1 || message.revision!==session.revision)" class="muted">此问题已失效</small>
              <ReplyActions v-if="message.role === 'assistant' && index === session.messages.length - 1 && !busy"
                :key="message.id+session.revision" v-model:selection="selection" :session="session" :message="message"
                @respond="respond" @custom="input?.focus()" @resume="send('继续完善')" />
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
            <p v-else class="step"><LoaderCircle class="spin" />{{ step }}</p>
          </div>
        </div>
      </div>
    </div>

    <div class="chat-bottom">
      <div v-if="warning" class="warn row" role="alert">
        <CircleAlert /><span>{{ warning }}</span>
        <button class="icon" title="重新读取档案" @click="emit('refresh')"><RotateCw /></button>
        <button class="icon" title="关闭提示" @click="warning = ''"><X /></button>
      </div>
      <div v-if="!busy && latest?.role==='assistant'" class="row">
        <button v-if="latest.budget || outOfBudget" class="soft" @click="respond({kind:'extend'},'追加额度')">追加 {{config?.limits.model}} 次模型、{{config?.limits.web}} 次网页、{{config?.limits.poi}} 次地图调用（按量计费）</button>
        <button v-else-if="latest.retry" class="soft" @click="respond({kind:'retry'},'重试')">重试本轮</button>
      </div>
      <button v-if="!busy && latest?.role==='user' && outOfBudget" class="soft" @click="respond({kind:'extend'},'追加额度')">追加一组调用额度（按量计费）</button>
      <button v-else-if="!busy && latest?.role==='user'" class="soft" @click="respond({kind:'retry'},'重试')">继续处理上一条消息</button>
      <form class="composer" :class="{ disabled: disabled && !busy }" @submit.prevent="submit">
        <textarea v-model="text" ref="input" rows="1" data-testid="chat-input" aria-label="输入消息"
          :disabled="disabled && !busy" :maxlength="16000" @keydown="enter"
          :placeholder="offline ? '未配置对话模型，可手动编辑品牌资料' : outOfBudget ? '可继续发送，追加额度后处理' : '输入任何想补充的信息…'" />
        <button v-if="busy" type="button" class="primary icon send" aria-label="停止" title="停止"
          @click="controller?.abort()"><Square fill="currentColor" /></button>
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
