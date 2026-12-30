<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  Check, CircleCheck, Info, Plus, PencilLine, Trash2, ExternalLink, X, Clock3, ShieldCheck,
  Building2, Shapes, MapPin, PackageOpen, Sparkles, AlignLeft, Wallet, Users, Target, ChevronDown,
} from 'lucide-vue-next'
import {
  fields, labels, limits, single, sourceLabels, localTime, externalUrl, ApiError, errorText,
  type Fact, type Field, type Operation, type Session, type Patch,
} from './api'
import Modal from './Modal.vue'

const props = defineProps<{ session: Session; changed: Field[]; patch: Patch }>()
const icons = [Building2, Shapes, MapPin, PackageOpen, Sparkles, AlignLeft, Wallet, Users, Target]
const prompts: Record<Field, string> = {
  name: '公司或品牌的对外名称',
  industry: '输入行业名称，支持自定义',
  company_address: '输入实际经营地址',
  main_products: '输入一项具体产品或服务',
  brand_features: '每次记录一个实际特点，建议 30 字以内',
  feature_details: '说明适用范围、条件或做法',
  average_order_value: '每笔订单的平均金额或实际计费方式',
  target_customers: '输入常见客户群体或使用场景',
  brand_positioning: '用一句话介绍你的品牌',
}
const rows = computed(() => fields.map((field, i) => {
  const facts = props.session.facts.filter(fact => fact.field === field)
  const confirmed = facts.some(f => f.status === 'confirmed')
  const noAddress = field === 'company_address' && props.session.no_address
  return {
    field, icon: icons[i], facts, confirmed, required: i < 5,
    noAddress, empty: !facts.length && !noAddress,
    canAdd: !single.includes(field) || !confirmed,
    issue: props.session.export.missing_required.includes(field),
  }
}).sort((a, b) => Number(a.empty) - Number(b.empty)))
const showEmpty = ref(false)
const emptyRows = computed(() => rows.value.filter(r => r.empty))
const emptyRequired = computed(() => emptyRows.value.filter(r => r.required).length)
const count = computed(() => rows.value.filter(r => r.confirmed).length)
const requiredCount = computed(() => rows.value.filter(r => r.required && !r.issue).length)
const sources = computed(() => new Map(props.session.searches.flatMap(s => s.sources.map(f => [f.id, f] as const))))
const groups = computed(() => {
  const grouped = new Map<string, Fact[]>()
  for (const row of rows.value) {
    if (single.includes(row.field) && row.facts.filter(f => f.status === 'pending').length !== 1) continue
    for (const fact of row.facts) {
      const id = fact.evidence.source_id
      if (!id || fact.sensitive || fact.status !== 'pending' || !['poi', 'web'].includes(fact.source)) continue
      grouped.set(id, [...(grouped.get(id) ?? []), fact])
    }
  }
  return [...grouped].filter(([, facts]) => facts.length > 1)
})
const popup = ref<'edit' | 'source' | 'confirm' | 'remove' | 'noAddress' | ''>('')
const picked = ref<Fact>()
const pendingCount = computed(() => props.session.facts.filter(f => f.status === 'pending').length)
const panel = ref<HTMLElement>()
function locatePending() {
  const first = panel.value?.querySelector('.source-group, .field:has(.pending)')
  first?.scrollIntoView({ block: 'start' })
}
const field = ref<Field>('name')
const value = ref('')
const scope = ref('')
const unchanged = computed(() => picked.value && picked.value.value === value.value.trim()
  && (picked.value.scope || '') === scope.value.trim())
const revision = ref(0)
const busy = ref(false)
const warning = ref('')
const source = computed(() => sources.value.get(picked.value?.evidence.source_id ?? ''))
const evidence = computed(() => picked.value?.evidence)
const original = computed(() => props.session.messages.find(m => m.id === evidence.value?.message_id))
const dependencies = computed(() => props.session.facts.filter(f => evidence.value?.depends_on?.includes(f.id)))
const pending = computed(() => picked.value?.status === 'pending')
const title = computed(() => {
  if (popup.value === 'edit') return (picked.value ? '编辑' : '添加') + labels[field.value]
  if (popup.value === 'source') return '资料来源'
  if (popup.value === 'noAddress') return '标记为无实体地址'
  if (popup.value === 'remove') return pending.value ? '拒绝这条候选' : '删除这条资料'
  return '确认' + labels[field.value]
})
function open(kind: typeof popup.value, key: Field, fact?: Fact) {
  if (busy.value) return
  warning.value = ''
  field.value = key
  revision.value = props.session.revision
  picked.value = fact
  value.value = fact?.value ?? ''
  scope.value = fact?.scope ?? ''
  popup.value = kind
}
watch(() => props.session.revision, current => {
  if (popup.value && !busy.value && current !== revision.value) {
    warning.value = '档案已更新，请关闭后查看最新资料再操作。'
  }
})
async function commit(ops: Operation[], expected: number) {
  if (busy.value) return
  busy.value = true
  warning.value = ''
  try {
    await props.patch(ops, expected)
    popup.value = ''
  } catch (e) {
    warning.value = e instanceof ApiError && e.status === 409
      ? '档案版本已变化。请核对最新资料后再提交。' : errorText(e)
  } finally {
    busy.value = false
  }
}
function submit() {
  const item = picked.value
  let ops: Operation[]
  if (popup.value === 'noAddress') ops = [{ op: 'no_address' }]
  else if (popup.value === 'edit') {
    if (!value.value.trim() || unchanged.value) return
    const action = item ? { op: 'edit' as const, id: item.id } : { op: 'add' as const, field: field.value }
    ops = [{ ...action, value: value.value.trim(), scope: scope.value.trim() || null }]
  } else if (item) {
    ops = [{ op: popup.value === 'remove' ? pending.value ? 'reject' : 'delete' : 'confirm', id: item.id }]
  } else return
  commit(ops, revision.value)
}
</script>

<template>
  <section class="pane profile" data-testid="profile" aria-label="品牌资料">
    <header class="pane-head">
      <div class="row">
        <h2>品牌资料</h2>
        <div class="row">
          <button v-if="pendingCount" class="pending pending-link" @click="locatePending">{{ pendingCount }} 项待确认</button>
          <span class="confirmed-progress">已确认 <b>{{ count }}</b> / 9</span>
        </div>
      </div>
      <div class="row progress-row">
        <div class="progress" role="progressbar" aria-label="必填完成" :aria-valuenow="requiredCount"
          aria-valuemin="0" aria-valuemax="5"><i v-for="i in 5" :key="i" :class="{ filled: i <= requiredCount }" /></div>
        <span>必填完成 {{ requiredCount }}/5</span>
      </div>
    </header>
    <div ref="panel" class="profile-scroll scroll">
      <div v-if="warning && !popup" class="warn row" role="alert">
        <span>{{ warning }}</span><button aria-label="关闭" class="icon" @click="warning = ''"><X /></button>
      </div>
      <div v-for="[id, facts] in groups" :key="id" class="source-group">
        <strong>{{ sourceLabels[facts[0]!.source] }} · {{ sources.get(id)?.title || facts[0]!.evidence.title || '待确认资料' }}</strong>
        <button v-for="f in facts" :key="f.id" @click="open('source', f.field, f)">
          <span>{{ labels[f.field] }}</span>{{ f.scope ? f.scope + ' · ' : '' }}{{ f.value }}
        </button>
        <button class="soft" data-testid="confirm-group" :disabled="busy"
          @click="commit(facts.map(f => ({ op: 'confirm' as const, id: f.id })), session.revision)">
          <Check />这些都正确
        </button>
      </div>
      <template v-for="r in rows" :key="r.field">
        <button v-if="r.field === emptyRows[0]?.field" class="empty-toggle" data-testid="toggle-empty"
          :aria-expanded="showEmpty" :aria-controls="emptyRows.map(item => 'field-' + item.field).join(' ')"
          @click="showEmpty = !showEmpty">
          未填写 {{ emptyRows.length }} 项
          <span v-if="emptyRequired">其中 {{ emptyRequired }} 项必填</span>
          <ChevronDown />
        </button>
        <article v-show="!r.empty || showEmpty" :id="'field-' + r.field" class="field" :data-field="r.field"
          :class="{ changed: changed.includes(r.field) }">
          <div class="field-label">
            <component :is="r.icon" />{{ labels[r.field] }}<span v-if="r.required" aria-label="必填">*</span>
          </div>
          <div class="field-content">
            <div v-for="f in r.facts" :key="f.id" class="fact">
              <div class="fact-line">
                <button class="fact-value" :aria-label="'编辑' + f.value" @click="open('edit', r.field, f)">
                  <span v-if="f.scope" class="scope">{{ f.scope }}</span>{{ f.value }}
                </button>
                <div class="actions">
                  <button v-if="f.status === 'pending'" data-testid="confirm" class="icon accept" title="确认"
                    :aria-label="'确认' + f.value" @click="open('confirm', r.field, f)"><Check /></button>
                  <button class="icon" data-testid="edit" title="编辑" :aria-label="'编辑' + labels[r.field]"
                    @click="open('edit', r.field, f)"><PencilLine /></button>
                  <button class="icon remove" data-testid="delete" :title="f.status === 'pending' ? '拒绝' : '删除'"
                    :aria-label="(f.status === 'pending' ? '拒绝' : '删除') + f.value"
                    @click="open('remove', r.field, f)"><component :is="f.status === 'pending' ? X : Trash2" /></button>
                </div>
              </div>
              <div class="meta">
                <span v-if="f.status === 'confirmed'" class="ok"><CircleCheck />已确认</span>
                <span v-else class="pending"><Clock3 />{{ f.sensitive ? '需单独确认' : '待确认' }}</span>
                <button title="查看资料来源" @click="open('source', r.field, f)">{{ sourceLabels[f.source] }}<Info /></button>
              </div>
            </div>
            <div v-if="r.noAddress" class="note">暂无实体地址，GEO 要求经营地址</div>
            <div v-if="r.canAdd" class="field-add">
              <button data-testid="add" :aria-label="'添加' + labels[r.field]" :title="'添加' + labels[r.field]"
                @click="open('edit', r.field)">
                <span v-if="r.empty">未填写</span>
                <span v-else>添加{{ r.field === 'company_address' ? '真实地址' : '' }}</span><Plus />
              </button>
            </div>
            <div v-if="r.confirmed && r.issue" class="note">{{ session.export.issues.find(s => s.includes(labels[r.field])) }}</div>
          </div>
        </article>
      </template>
    </div>

    <Modal v-if="popup" :key="popup" :title="title" :busy="busy" @close="popup = ''; warning = ''">
      <form v-if="popup === 'edit'" id="edit" class="form" @submit.prevent="submit">
        <label>{{ labels[field] }}
          <textarea v-model="value" autofocus data-testid="fact-value" :rows="field === 'feature_details' ? 5 : 2"
            :placeholder="prompts[field]" :maxlength="limits[field]" required />
        </label>
        <label v-if="!['name', 'industry', 'company_address', 'average_order_value'].includes(field)">
          适用业务（选填）
          <input v-model="scope" data-testid="fact-scope" placeholder="仅适用于某项业务时填写" maxlength="100">
        </label>
        <p v-if="unchanged && pending" class="muted">要保留当前内容，请关闭后点击条目右侧的确认按钮。</p>
        <p v-else class="muted">保存后即为已确认资料，可用于 GEO 导出。</p>
        <button v-if="field === 'company_address' && !session.no_address" class="link"
          type="button" @click="popup = 'noAddress'">我没有实体经营地址</button>
      </form>
      <div v-else-if="popup === 'noAddress'" class="form">
        <p>将清空经营地址和关联的门店资料，档案保留为草稿。后续可以重新添加真实地址。</p>
      </div>
      <div v-else-if="picked" class="form">
        <p v-if="picked.sensitive && popup === 'confirm'" class="note"><ShieldCheck />请核对内容和适用范围，确认后可用于 GEO。</p>
        <p v-if="popup === 'remove'" class="muted">此操作会同时移除依赖这条信息的归纳内容。</p>
        <p><span class="scope">{{ labels[field] }}</span>{{ picked.scope ? picked.scope + ' · ' : '' }}{{ picked.value }}</p>
        <template v-if="popup !== 'remove'">
          <p class="muted">{{ sourceLabels[picked.source] }} · {{ localTime(source?.at || picked.updated_at) }}</p>
          <a v-if="externalUrl(source?.url || evidence?.url)" class="link" :href="externalUrl(source?.url || evidence?.url)"
            target="_blank" rel="noopener noreferrer">{{ source?.title || evidence?.title || '查看原始页面' }} <ExternalLink /></a>
          <strong v-else-if="source?.title">{{ source.title }}</strong>
          <p v-if="source?.subject" class="muted">检索主体 · {{ source.subject }}</p>
          <p v-if="source?.has_body === false" class="note">仅获取搜索摘要，未取得网页正文，请打开原文核实。</p>
          <blockquote v-if="original?.text || evidence?.quote">{{ original?.text || evidence?.quote }}</blockquote>
          <p v-if="source?.content && source.content !== evidence?.quote" class="source-detail">{{ source.content }}</p>
          <dl v-if="dependencies.length" class="facts-list">
            <template v-for="f in dependencies" :key="f.id">
              <dt>{{ labels[f.field] }}</dt><dd>{{ f.value }}</dd>
            </template>
          </dl>
        </template>
      </div>
      <p v-if="warning" class="warn" role="alert">{{ warning }}</p>
      <template #footer>
        <button class="ghost" :disabled="busy" @click="popup = ''; warning = ''">{{ popup === 'source' ? '关闭' : '取消' }}</button>
        <button v-if="popup !== 'source'" :class="popup === 'remove' ? 'danger' : 'primary'" data-testid="commit"
          :disabled="busy || revision !== session.revision || (popup === 'edit' && (!value.trim() || unchanged))" @click="submit">
          {{ busy ? '正在保存…' : popup === 'edit' ? '保存' :
            popup === 'remove' ? pending ? '拒绝' : '删除' : '确认' }}
        </button>
      </template>
    </Modal>
  </section>
</template>

<style scoped>
.empty-toggle {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  margin: 8px 0 14px;
  padding: 11px 13px;
  border-radius: 10px;
  background: #f7f7fb;
  color: var(--ink);
  font-size: 13px;
  font-weight: 550;
}
.empty-toggle span { color: var(--muted); font-size: 12px; font-weight: 400 }
.empty-toggle svg { margin-left: auto; color: var(--quiet) }
.empty-toggle:hover { background: var(--soft); color: var(--primary) }
.empty-toggle[aria-expanded="true"] svg { transform: rotate(180deg) }
.empty-toggle + .field { border-top: 0; padding-top: 0 }
</style>
