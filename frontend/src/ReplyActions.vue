<script setup lang="ts">
import Modal from './Modal.vue'
import AddressCard from './AddressCard.vue'
import { computed, ref } from 'vue'
import { Check, ExternalLink, Globe2, MapPin, PencilLine, ShieldCheck } from 'lucide-vue-next'
import {
  externalUrl, labels, single, sourceLabels, type Fact, type Message, type ReplyIntent, type Session,
} from './api'

const props = defineProps<{ message: Message; session: Session }>()
const selection = defineModel<number[]>('selection', { required: true })
const emit = defineEmits<{
  update: [session: Session]
  respond: [intent: ReplyIntent, label?: string]
}>()
const partial = ref('')
const checked = ref<string[]>([])

const multi = computed(() => props.message.mode==='multi')
const custom = ref('')
const expanded = ref(false)
const editing = ref<Fact>()
const corrected = ref('')

function revise(f:Fact) {
  editing.value=f
  corrected.value=f.value
}
function exclusive(label:string) {
  return /^(没有|都没有|不适用|以上都不是|无|均无|都不做|都不提供)$/.test(label)
}
function submit() {
  const extra=custom.value.trim()
  if(selection.value.length) emit('respond',{kind:'select',indices:selection.value},extra)
  else if(extra) emit('respond',{kind:'custom'},extra)

}
const stale = computed(() => props.message.revision !== undefined && props.message.revision !== props.session.revision)
const choices = computed(() => stale.value ? [] : props.message.options ?? [])

// Review only IDs that the assistant actually displayed. A left-pane edit can retire a fact
// without changing the last message, so derive the permitted set from the live session.
const groups = computed(() => {
  const pending = props.session.facts.filter(f => f.status === 'pending')
  const byId = new Map(pending.map(f => [f.id, f] as const))
  const bySource = new Map<string, Fact[]>()
  for (const id of new Set(props.message.review)) {
    const fact = byId.get(id)
    if (!fact) continue
    const key = fact.evidence.source_id || 'fact-' + fact.id
    const list = bySource.get(key) ?? []
    list.push(fact)
    bySource.set(key, list)
  }
  return Array.from(bySource, ([key, facts]) => {
    const first = facts[0]
    const source = props.session.searches.flatMap(s => s.sources).find(s => s.id === key)
    const common: Fact[] = []
    const separate: Fact[] = []
    for (const item of facts) {
      const conflict = single.includes(item.field) && pending.some(f => f.field === item.field && f.id !== item.id)
      if (item.sensitive || conflict || !item.evidence.source_id) separate.push(item)
      else common.push(item)
    }
    return {
      key, facts, common, separate,
      source: first.source,
      external: first.source === 'poi' || first.source === 'web',
      title: source?.title || first.evidence.title,
      url: externalUrl(source?.url || first.evidence.url),
    }
  })
})
const canSkip = computed(() => groups.value.length || choices.value.length || (!stale.value && props.message.mode))
function editSelection(key: string) {
  partial.value = key
  checked.value = []
}
function marked(facts: Fact[]) {
  return facts.filter(f => checked.value.includes(f.id))
}
function review(kind: 'confirm' | 'reject', facts: Fact[], label: string) {
  if (facts.length) emit('respond', { kind, fact_ids: facts.map(f => f.id) }, label)
}
function choose(index: number) {

  const picked = new Set(multi.value && !exclusive(choices.value[index]!) ? selection.value.filter(i=>!exclusive(choices.value[i]!)) : [])
  if (!multi.value && selection.value[0]===index) { selection.value=[]; return }
  if (picked.has(index)) picked.delete(index)
  else picked.add(index)
  selection.value = [...picked].sort((a, b) => a - b)
}
</script>

<template>
  <section v-for="group in groups" :key="group.key" class="review" aria-label="待确认资料" data-testid="review">
    <header class="origin">
      <component :is="group.source === 'poi' ? MapPin : group.source === 'web' ? Globe2 : PencilLine" />
      <span>{{ sourceLabels[group.source] }}</span>
      <a v-if="group.url" :href="group.url" target="_blank" rel="noopener noreferrer">
        {{ group.title || '查看来源' }} <ExternalLink />
      </a>
      <span v-else-if="group.title" class="source-title">{{ group.title }}</span>
    </header>

    <div v-if="group.common.length" class="block">
      <p v-if="partial === group.key" class="hint">勾选正确的内容，其余项保留在待处理列表。</p>
      <component :is="partial === group.key ? 'label' : 'div'" v-for="fact in group.common" :key="fact.id"
        class="detail" :class="{ choosing: partial === group.key }">
        <input v-if="partial === group.key" v-model="checked" type="checkbox" :value="fact.id"
          data-testid="review-check">
        <span>{{ labels[fact.field] }}</span>
        <div><span v-if="fact.scope" class="scope">{{ fact.scope }}</span>{{ fact.value }}</div>
      </component>
      <div v-if="partial === group.key" class="controls">
        <button class="primary" data-testid="review-confirm" :disabled="!marked(group.common).length"
          @click="review('confirm', marked(group.common), '确认勾选的内容')">
          确认所选{{ marked(group.common).length ? ' · ' + marked(group.common).length : '' }}
        </button>
        <button class="quiet" @click="editSelection('')">取消</button>
      </div>
      <div v-else class="controls">
        <button class="primary" data-testid="review-confirm"
          @click="review('confirm', group.common, group.common.length === 1 ? '正确' : '以上内容正确')">
          <Check />
          {{ group.common.length === 1 ? '正确' : group.separate.length ? '以上 ' + group.common.length + ' 项正确' : '全部正确' }}
        </button>
        <button v-if="group.common.length > 1" class="ghost" data-testid="review-partial"
          @click="editSelection(group.key)">部分需要修改</button>
      </div>
    </div>

    <div v-for="fact in group.separate" :key="fact.id" class="block">
      <div class="detail">
        <span>{{ labels[fact.field] }}</span>
        <div><span v-if="fact.scope" class="scope">{{ fact.scope }}</span>{{ fact.value }}</div>
      </div>
      <div v-if="fact.sensitive" class="pending"><ShieldCheck />请单独核对这项内容及适用范围</div>
      <div v-if="!group.external && fact.evidence.quote && fact.evidence.quote !== fact.value" class="quote">
        {{ fact.evidence.quote }}
      </div>
      <div class="controls">
        <button class="soft" data-testid="review-confirm" @click="review('confirm', [fact], '这项正确')">
          <Check /> 正确
        </button>
        <button v-if="!group.external || group.facts.length > 1" class="quiet" data-testid="reject-item"
          @click="review('reject', [fact], '这项不正确')">不正确</button>
      </div>
    </div>
    <div class="review-tools">
      <button class="quiet" @click="revise(group.facts.find(f=>f.field==='company_address') || group.facts[0]!)">
        <PencilLine /> 编辑
      </button>
      <button v-if="group.external" class="quiet" data-testid="review-reject"
        @click="review('reject', group.facts, '不是这个品牌')">不是这个品牌</button>
    </div>
    <Modal v-if="editing && group.facts.some(f=>f.id===editing?.id)" title="编辑资料" @close="editing=undefined">
      <div v-if="group.facts.length>1" class="field-tabs">
        <button v-for="item in group.facts" :key="item.id" :class="item.id===editing.id ? 'soft' : 'quiet'"
          :aria-pressed="item.id===editing.id" @click="revise(item)">{{labels[item.field]}}</button>
      </div>
      <AddressCard v-if="editing.field==='company_address'" :session="session" :original="editing.value"
        @update="emit('update',$event)" @respond="(intent,label)=>emit('respond',intent,label)" />
      <form v-else @submit.prevent="emit('respond',{kind:'edit',fact_ids:[editing.id]},corrected)">
        <textarea v-model="corrected" rows="2" :aria-label="labels[editing.field]" />
        <button class="primary" :disabled="!corrected.trim()">确认保存</button>
      </form>
      <button class="quiet" @click="review('reject',[editing],labels[editing.field]+'不正确')">移除此项</button>
    </Modal>
  </section>

  <div v-if="canSkip" class="choice-area">
    <template v-if="choices.length">

      <div class="options">
        <button v-for="(choice,i) in choices" :key="i" data-testid="choice" @click="choose(i)" :aria-pressed="selection.includes(i)">
          <span class="tick" :style="{borderRadius:multi?'4px':'50%'}"><Check v-if="selection.includes(i)" /></span>{{choice}}
        </button>
      </div>
    </template>
    <textarea v-if="choices.length && expanded" v-model="custom" rows="2" maxlength="6000" placeholder="在这里回答或补充…" />
    <div class="controls">
      <button v-if="choices.length && !message.source_ids?.length" class="quiet" data-testid="custom" :aria-expanded="expanded" @click="expanded=!expanded">自定义回答</button>
      <button v-if="message.source_ids?.length && !stale" class="quiet" @click="emit('respond',{kind:'none'},message.source_ids.length===1?'不是这家':'都不是这家')">
        {{ message.source_ids.length === 1 ? '不是这家' : '都不是这家' }}
      </button>
      <button v-if="choices.length || message.source_ids || message.mode==='free'" class="quiet" data-testid="skip" @click="emit('respond',{kind:'skip'},'跳过')">跳过</button>
      <button v-else-if="groups.length" class="quiet" @click="emit('respond',{kind:'later'},'稍后处理')">稍后处理</button>
      <button v-if="choices.length" class="primary" data-testid="submit-choices" :disabled="!selection.length&&!custom.trim()" @click="submit">确认提交</button>
    </div>
  </div>
</template>

<style scoped>
.choice-area{padding:10px 0;display:grid;grid-template-columns:minmax(0,1fr);gap:10px}
.choice-area .controls{display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;margin:0}
.choice-area .controls .primary{margin-inline-start:auto}
.choice-area .controls .quiet{flex:0 0 auto}
.choice-area button{white-space:nowrap}
.choice-area .options{display:flex;flex-wrap:wrap;gap:8px}
.choice-area .options button{max-width:100%;overflow-wrap:anywhere;min-width:0;background:white;border:1px solid var(--border,#deddea);border-radius:11px;padding:8px 12px;white-space:normal}
@media(max-width:520px){.choice-area{column-gap:5px}.choice-area button{font-size:12px;padding:4px}}
textarea {width:100%;border:1px solid #dcd7f5;border-radius:10px;padding:10px;font:inherit;resize:vertical}
.controls{flex-wrap:wrap}

.review {
  margin-top: 13px;
  max-width: 100%;
  width: min(100%, 560px);
  border: 1px solid #e6e2fc;
  border-radius: 14px;
  background: #fdfcff;
  font-size: 14px;
  line-height: 1.65;
  overflow-wrap: anywhere;
}
.origin, .controls, .quiet, .options button, .tick { display: flex; align-items: center }
.origin {
  padding: 10px 14px;
  gap: 7px;
  border-radius: 13px 13px 0 0;
  background: #f6f4ff;
  color: #6656a8;
  font-size: 12px;
}
.origin > span:first-of-type { flex-shrink: 0; font-weight: 550 }
.origin a, .source-title { color: var(--muted); line-height: 1.5 }
.origin a:hover { color: var(--primary); text-decoration: underline }
.origin svg, .pending svg, .controls svg { width: 15px; height: 15px }
.origin a svg, .quiet svg { width: 13px; height: 13px }
.block { padding: 10px 14px 13px }
.block + .block { border-top: 1px solid #edeaf9 }
.detail {
  display: grid;
  grid-template-columns: 67px minmax(0, 1fr);
  align-items: baseline;
  padding: 5px 0;
  gap: 8px;
}
.detail > span { color: var(--muted); font-size: 13px }
.detail > div, .quote { white-space: pre-wrap }
.choosing { grid-template-columns: 17px 67px minmax(0, 1fr); cursor: pointer }
.choosing input { accent-color: var(--primary); width: 16px; height: 16px; cursor: pointer; align-self: start; margin-top: 4px }
.choosing input:focus-visible { outline: 2px solid #a798ff; outline-offset: 2px }
.choosing:has(input:checked) { color: #4a38b4 }
.pending, .hint, .quote { font-size: 12.5px; line-height: 1.55 }
.pending { gap: 5px; margin-top: 4px }
.hint, .quote { color: var(--muted) }
.quote { border-left: 2px solid #d5ccff; padding-left: 10px; margin-top: 4px }
.controls { flex-wrap: wrap; gap: 5px 8px; margin-top: 10px }
.controls button, .resume { min-height: 34px; font-size: 13px; padding: 4px 12px; border-radius: 9px; gap: 5px }
.quiet { color: var(--muted); font-size: 13px; min-height: 34px }
.controls .quiet { padding-inline: 5px }
.quiet:hover { color: var(--primary); background: var(--soft) }
.review-tools,.field-tabs{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.review-tools{border-top:1px solid #edeaf9;padding:5px 14px;justify-content:space-between}
.review-tools button{gap:5px}
.field-tabs{margin-bottom:12px}
.tools { margin-top: 7px; column-gap: 10px }
.choice-area, .resume { margin-top: 13px }
.options { margin-top: 5px }
.options button { gap: 8px; min-width: 0; max-width: 100%; text-align: left; line-height: 1.55 }
.options button[aria-pressed] { border-radius: 10px; padding: 7px 12px }
.options button[aria-pressed="true"] { color: #4c35bf; background: #eeeaff; border-color: #9c8aed }
.tick { flex: 0 0 15px; height: 15px; justify-content: center; border: 1px solid #bdb5dd; border-radius: 4px; background: white }
[aria-pressed="true"] .tick { background: var(--primary); border-color: var(--primary); color: white }
.tick svg { width: 12px; height: 12px; stroke-width: 3 }
@media (max-width: 570px) {
  .block, .origin { padding-inline: 11px }
  .detail { grid-template-columns: 58px minmax(0,1fr); gap: 6px }
  .choosing { grid-template-columns: 17px 58px minmax(0,1fr) }
  .controls button, .options button, .resume, .reject { min-height: 38px }
  .controls button:not(.quiet) { padding-inline: 10px }
  .tools { column-gap: 7px }
}
</style>