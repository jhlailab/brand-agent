<script setup lang="ts">
import {computed,ref} from 'vue'
import {api,errorText,localTime,type Session,type Search,type ReplyIntent} from './api'
const props=defineProps<{session:Session;original?:string;placeIds?:string[]}>()
const emit=defineEmits<{update:[session:Session];respond:[intent:ReplyIntent,label:string]}>()
const query=ref(props.session.name)
const manual=ref(props.original||'')
const typed=ref(false)
const selected=ref('')
const loading=ref(false)
const notice=ref('')
const lookup=ref<Search>()
const results=computed(()=> {
  const latest=[...props.session.searches].reverse().find(s=>s.kind==='poi')
  const candidates=props.original ? (lookup.value?[lookup.value]:props.session.searches) : (latest?[latest]:[])
  return candidates.flatMap(s=>s.sources.filter(f=>f.kind==='poi'&&f.address&&f.poi_id&&
    (props.original || !props.placeIds || props.placeIds.includes(f.id))))
})
async function search(){
  if(!query.value.trim()||loading.value)return
  loading.value=true
  selected.value=''
  notice.value=''
  try{
    const response=await api<{session:Session,result:Search}>('/sessions/'+props.session.id+'/places',{name:query.value.trim()})
    typed.value=false
    lookup.value=response.result
    emit('update',response.session)
    if(!results.value.length)notice.value=response.result.status==='empty'||response.result.status==='success'?'没查到完整地址，请换个关键词或直接填写。':'暂时查不到地图资料，请稍后重试或直接填写。'
  }catch(e){notice.value=errorText(e)}
  finally{loading.value=false}
}
function save(){
  if(typed.value) emit('respond',{kind:'address'},manual.value.trim())
  else if(selected.value) emit('respond',{kind:'address',fact_ids:[selected.value]},results.value.find(r=>r.id===selected.value)?.address||'')
}
</script>
<template>
  <div class="places">
    <strong>{{original ? "原地址 · "+original : "核对经营地址"}}</strong>
    <p>高德地图 · 请核对门店和检索日期，以当前经营地点为准。</p>
    <form v-if="original" class="row" @submit.prevent="search">
      <input v-model="query" data-testid="place-query" placeholder="门店名、地址或城市加关键词" maxlength="100">
      <button class="soft" :disabled="loading||!query.trim()">{{loading?'查询中…':'搜索'}}</button>
    </form>
    <p v-if="notice" role="status">{{notice}}</p>
    <p v-if="!typed && !results.length && !original">这次没有可核对的地址。可以在聊天里告诉我新的门店或地点。</p>
    <section v-if="!typed">
      <label v-for="r in results" :key="r.id">
        <input v-model="selected" type="radio" :value="r.id" data-testid="place">
        <span>{{r.title}}<br>{{r.address}}<small>高德地图 · {{localTime(r.at)}}</small></span>
      </label>
    </section>
    <textarea v-else v-model="manual" maxlength="200" placeholder="填写当前实际经营地址" />
    <div class="row">
      <button class="primary" data-testid="confirm-address" :disabled="loading || !(typed?manual.trim():selected)" @click="save">确认地址</button>
      <button class="quiet" @click="typed=!typed">{{typed?'返回候选':'自己填写'}}</button>
      <button v-if="!original" class="quiet" @click="emit('respond',{kind:'skip'},'跳过')">跳过</button>
    </div>
  </div>
</template>
<style scoped>
.places{display:grid;min-width:0;gap:12px;padding:14px;overflow-wrap:anywhere;border:1px solid #ded9fb;border-radius:14px;margin:10px 0;background:#fdfcff;font-size:14px}
form input,textarea{width:100%;min-width:0;background:white;font:inherit;border:1px solid #dad7eb;padding:10px;border-radius:9px}
section{max-height:266px;overflow:auto}
label{display:flex;align-items:flex-start;gap:9px;line-height:1.55;padding:10px;cursor:pointer;border-bottom:1px solid #eceaf8}
label:has(:checked){background:#efebff}
small,p{display:block;color:var(--muted);font-size:12px}
button{white-space:nowrap}input{accent-color:var(--primary)}
</style>
