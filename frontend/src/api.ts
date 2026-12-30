export const labels = {
  name: '公司名称', industry: '所属行业', company_address: '公司地址',
  main_products: '主营产品', brand_features: '品牌特点', feature_details: '特点详情',
  average_order_value: '客单价', target_customers: '客户类型', brand_positioning: '品牌定位',
}
export type Field = keyof typeof labels
export const fields = Object.keys(labels) as Field[]
export const single: Field[] = ['name', 'industry', 'company_address', 'average_order_value']
export const limits = {
  name: 100, industry: 100, company_address: 200, main_products: 500, brand_features: 1000,
  feature_details: 3000, average_order_value: 100, target_customers: 500, brand_positioning: 200,
}
export interface Fact {
  id: string
  field: Field
  value: string
  scope: string | null
  status: 'pending' | 'confirmed'
  source: 'user' | 'manual' | 'web' | 'poi' | 'derived'
  sensitive: boolean
  evidence: {
    message_id?: string
    quote?: string
    source_id?: string
    title?: string
    url?: string
    depends_on?: string[]
  }
  updated_at: string
}
export interface Operation {
  op: 'add' | 'edit' | 'delete' | 'confirm' | 'reject' | 'no_address'
  id?: string
  field?: Field
  value?: string
  scope?: string | null
}
export type Patch = (operations: Operation[], revision: number) => Promise<void>
export interface Message {
  request_id?: string
  superseded?: boolean
  reply_to?:string

  review_items?: {id:string;value:string;scope?:string}[]
  id: string
  role: 'user' | 'assistant'
  text: string
  options?: string[]
  mode?: 'address' | 'single' | 'multi' | 'free'
  revision?: number
  review?: string[]
  place_ids?: string[]
  source_ids?: string[]
  reviewed?: {scope?:string; value:string}[]
  selected?: string[]
  supplement?: string

  action?:string

  at: string
}
export interface ReplyAction {
  message_id: string
  expected_revision: number
  kind: 'confirm' | 'reject' | 'select' | 'skip' | 'none' | 'custom' | 'later' | 'private' | 'na' | 'edit' | 'address'
  fact_ids?: string[]
  indices?: number[]
}
export type ReplyIntent = Omit<ReplyAction, 'message_id' | 'expected_revision'>
export interface Source {
  id: string
  kind: 'poi' | 'web'
  title: string
  url: string
  content: string
  has_body?: boolean
  snippet?: string
  subject: string
  at: string
  poi_id?: string
  address?: string
  city?: string
  category?: string
}
export interface Search {
  kind: 'poi' | 'web'
  query: string
  city?: string
  provider: string
  status: 'success' | 'empty' | 'unavailable' | 'error'
  message: string
  sources: Source[]
}
export interface ExportData {
  payload: Record<Field, string>
  compatible: boolean
  missing_required: Field[]
  issues: string[]
}
export interface Summary {
  id: string
  name: string
  updated_at: string
  compatible: boolean
}
interface Usage { model: number, web: number, poi: number }
export interface Config {
  model: string
  model_ready: boolean
  web: string
  web_ready: boolean
  poi_ready: boolean
}
export interface Session {
  active_run?: string
  last_run?: {id:string;state:'failed'|'cancelled'|'waiting'|'completed'}
  paused?: boolean
  id: string
  name: string
  updated_at: string
  revision: number
  no_address: boolean
  facts: Fact[]
  messages: Message[]
  searches: Search[]
  usage: Usage
  export: ExportData
}
export const sourceLabels = {
  user: '你的原话', manual: '手动填写', web: '网页', poi: '高德地图', derived: '助手归纳',
}
export function localTime(iso: string) {
  const date = new Date(iso)
  return isNaN(date.getTime()) ? '' : date.toLocaleString('zh-CN', {
    month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
  })
}
export function externalUrl(url?: string) {
  if (!url) return
  try {
    const target = new URL(url)
    if (['https:', 'http:'].includes(target.protocol)) return target.href
  } catch { /* 链接无效时仅展示来源文字 */ }
}

export class ApiError extends Error {
  constructor(message: string, public status: number) {
    super(message)
  }
}
export function errorText(error: unknown) {
  if (error instanceof ApiError) return error.message
  return '连接暂时不可用，已接收的消息会保留。连接恢复后可以继续聊天。'
}
async function request(path: string, body?: unknown, method = body === undefined ? 'GET' : 'POST', signal?: AbortSignal) {
  const response = await fetch('/api' + path, {
    method, signal, cache: 'no-store',
    ...(body === undefined ? {} : { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
  })
  if (!response.ok) {
    const result = await response.json().catch(() => null)
    throw new ApiError(typeof result?.detail === 'string' ? result.detail : '请求失败，请检查输入后再试。', response.status)
  }
  return response
}
export async function api<T>(path: string, body?: unknown, method?: string): Promise<T> {
  const response = await request(path, body, method)
  return await response.json()
}
export type StreamEvent =
  | { type: 'assistant.reset' | 'initial.ready' | 'run.started', data: Record<string,unknown> }
  | { type: 'status' | 'error', data: { message: string } }
  | { type: 'search.completed', data: { search: Search } }
  | { type: 'profile.updated', data: { session: Session, changed_fields: Field[] } }
  | { type: 'assistant.delta', data: { text: string } }
  | { type: 'turn.completed', data: { session: Session } }

export async function stream(id: string, text: string, signal: AbortSignal,
  receive: (event: StreamEvent) => void, action: ReplyAction | undefined, runId: string,
  resume: boolean, revision?: number) {
  const path = '/sessions/' + id
  const body = { text, action, initial: !text && !action && revision === undefined,
    request_id: runId, edit_revision: revision }
  let cursor = 0
  for (let attempt=0; attempt<4; attempt++) {
    try {
      const reconnect = resume || attempt>0
      const response = reconnect
        ? await request(path+'/runs/'+runId+'?after='+cursor, undefined,'GET',signal)
        : await request(path+'/messages',body,'POST',signal)
      await readEvents(response, (event,n) => {
        if (n <= cursor) return
        receive(event)
        cursor = n
      })
      return
    } catch (e) {
      if (signal.aborted || attempt===3 || e instanceof ApiError) throw e
      receive({type:'status',data:{message:'正在恢复本轮回复…'}})
      await new Promise(resolve=>setTimeout(resolve, 450 * (attempt+1)))
    }
  }
}

async function readEvents(response: Response, receive: (event: StreamEvent,n:number)=>void) {
  const reader = response.body!.pipeThrough(new TextDecoderStream()).getReader()
  let buffer = ''
  let completed = false
  try {
    for (;;) {
      const { value = '', done } = await reader.read()
      buffer += value
      const events = buffer.split(/\r?\n\r?\n/)
      buffer = events.pop() ?? ''
      for (const raw of events) {
        const lines = raw.split(/\r?\n/)
        const type = lines.find(s => s.startsWith('event:'))?.slice(6).trim()
        const data = lines.filter(s => s.startsWith('data:')).map(s => s.slice(5)).join('\n')
        if (!type || !data) continue
        const serial = Number(lines.find(s => s.startsWith('id:'))?.slice(3))
        if (!Number.isSafeInteger(serial) || serial<=0) throw new Error('事件序号无效')
        receive({ type, data: JSON.parse(data) } as StreamEvent,serial)
        if (type === 'turn.completed' || type === 'error') completed = true
      }
      if (done) break
    }
    if (!completed) throw new Error('incomplete')
  } finally {
    reader.releaseLock()
  }
}
