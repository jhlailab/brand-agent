<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  Info, Plus, PencilLine, Trash2, ExternalLink, X,
  Building2, Shapes, MapPin, PackageOpen, Sparkles, AlignLeft, Wallet, Users, Target,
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
const editing=ref(false)
const expanded = ref<Set<Field>>(new Set())
function toggleField(key: Field) {
  if (expanded.value.has(key)) expanded.value.delete(key)
  else expanded.value.add(key)
}
watch(() => props.session.id, () => expanded.value.clear())
const rows = computed(() => fields.map((field, i) => {
  const facts = props.session.facts.filter(fact => fact.field === field && fact.status === "confirmed")
  const confirmed = facts.some(f => f.status === 'confirmed')
  const noAddress = field === 'company_address' && props.session.no_address
  return {
    field, icon: icons[i], facts, confirmed, required: i < 5,
    visible: editing.value || expanded.value.has(field) ? facts : facts.slice(0, 4),
    noAddress, empty: !facts.length && !noAddress,
    canAdd: !single.includes(field) || !confirmed,
    issue: props.session.export.missing_required.includes(field),
  }
}).sort((a, b) => Number(a.empty) - Number(b.empty)))
const sources = computed(() => new Map(props.session.searches.flatMap(s => s.sources.map(f => [f.id, f] as const))))
const popup = ref<'edit' | 'source' | 'remove' | 'noAddress' | ''>('')
const picked = ref<Fact>()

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
const title = computed(() => {
  if (popup.value === 'edit') return (picked.value ? '编辑' : '添加') + labels[field.value]
  if (popup.value === 'source') return '资料来源'
  if (popup.value === 'noAddress') return '标记为无实体地址'
  if (popup.value === 'remove') return '删除这条资料'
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
    ops = [{ op: 'delete', id: item.id }]
  } else return
  commit(ops, revision.value)
}
</script>

<template>
  <section class="pane profile" data-testid="profile" aria-label="品牌资料">
    <header class="pane-head">
      <div class="row">
        <h2>品牌资料</h2>
        <button class="soft" data-testid="toggle-edit" :aria-pressed="editing" @click="editing=!editing"><PencilLine v-if="!editing"/>{{ editing?'完成编辑':'编辑' }}</button>
      </div>
    </header>
    <div class="profile-scroll scroll">
      <div v-if="warning && !popup" class="warn row" role="alert">
        <span>{{ warning }}</span><button aria-label="关闭" class="icon" @click="warning = ''"><X /></button>
      </div>
      <template v-for="r in rows" :key="r.field">
        <article v-if="editing || r.facts.length || r.noAddress" :id="'field-' + r.field" class="field" :data-field="r.field"
          :class="{ changed: changed.includes(r.field) }">
          <div class="field-label">
            <component :is="r.icon" />{{ labels[r.field] }}
          </div>
          <div class="field-content" :class="{ compact: !editing && r.facts.length>1 }">
            <p v-if="r.noAddress" class="muted">无实体经营地址</p>
            <div v-for="(f,i) in r.visible" :key="f.id" class="fact">
              <div v-if="!editing && f.scope && f.scope!==r.visible[i-1]?.scope" class="business">{{f.scope}}</div>
              <div class="fact-line">
                <span v-if="!editing" class="preview-value">{{f.value}}</span>
                <button v-else class="fact-value" :aria-label="'编辑' + f.value" @click="open('edit', r.field, f)">
                  <span v-if="f.scope" class="scope">{{ f.scope }}</span>{{ f.value }}
                </button>
                <div v-if="editing" class="actions">
                  <button class="icon" data-testid="edit" title="编辑" :aria-label="'编辑' + labels[r.field]"
                    @click="open('edit', r.field, f)"><PencilLine /></button>
                  <button class="icon remove" data-testid="delete" :title="'删除'"
                    :aria-label="('删除') + f.value"
                    @click="open('remove', r.field, f)"><component :is="Trash2" /></button>
                </div>
              </div>
              <div v-if="f.source==='web' || f.source==='poi'" class="meta">
                <button title="查看资料来源" @click="open('source', r.field, f)">{{ sourceLabels[f.source] }}<Info /></button>
              </div>
            </div>

            <button v-if="!editing && r.facts.length>4" class="expand-field" :aria-expanded="expanded.has(r.field)"
              @click="toggleField(r.field)">{{expanded.has(r.field)?'收起':'展开其余 '+(r.facts.length-4)+' 条'}}</button>
            <div v-if="editing && r.canAdd" class="field-add">
              <button data-testid="add" :aria-label="'添加' + labels[r.field]" :title="'添加' + labels[r.field]"
                @click="open('edit', r.field)">
                <span>添加{{ r.field === 'company_address' ? '真实地址' : '' }}</span><Plus />
              </button>
            </div>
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
        <p v-else class="muted">保存后即为已确认资料，可用于 GEO 导出。</p>
        <button v-if="field === 'company_address' && !session.no_address" class="link"
          type="button" @click="popup = 'noAddress'">我没有实体经营地址</button>
      </form>
      <div v-else-if="popup === 'noAddress'" class="form">
        <p>将清空经营地址和关联的门店资料，档案保留为草稿。后续可以重新添加真实地址。</p>
      </div>
      <div v-else-if="picked" class="form">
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
            popup === 'remove' ? '删除' : '确认' }}
        </button>
      </template>
    </Modal>
  </section>
</template>

<style scoped>
.preview-value{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.75;color:var(--text);min-width:0;font-size:15px}
.business{font-size:13px;font-weight:600;color:var(--primary);margin:7px 0 3px}
.fact:first-child .business{margin-top:0}
.profile .compact .fact+.fact{margin-top:0}
.compact .fact-line{position:relative;padding-left:13px}
.compact .fact-line:before{content:"";position:absolute;left:0;top:11px;width:5px;height:5px;border-radius:50%;background:#aca1ea}
.expand-field{color:var(--primary);font-size:13px;margin:6px 0 0;padding:4px 0}
.profile .field-content .fact-line{min-height:28px}
.profile .field-content .fact{padding:3px 0}
.profile .pane-head{min-height:62px}
.pane-head .row{justify-content:space-between}
.pane-head .soft{display:flex;align-items:center;gap:6px}
.pane-head .soft svg{width:15px;height:15px}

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