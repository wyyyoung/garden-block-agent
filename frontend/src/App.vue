<script setup lang="ts">
import { computed, defineAsyncComponent, ref, watch } from 'vue'
import { Trees, MapPin, Layers, Thermometer, Network, Sparkles, BarChart3, Search, Plus, Minus, PanelLeftClose, Maximize2, X } from 'lucide-vue-next'
import WorkspaceMap, { type ClimateLayer } from './WorkspaceMap.vue'
import Charts from './Charts.vue'
import type { Graph } from './GraphView.vue'
const GraphView = defineAsyncComponent(() => import('./GraphView.vue'))
import TransferView from './TransferView.vue'
import { get, post, type Street, type Profile, type Prescription, type Simulation, type Measure } from './api'

const tabs = [
  { id: 'street', name: '街道选择', icon: MapPin }, { id: 'land', name: '土地利用', icon: Layers },
  { id: 'climate', name: '气候查询', icon: Thermometer }, { id: 'graph', name: '知识图谱', icon: Network },
  { id: 'plan', name: '降温处方', icon: Sparkles }, { id: 'simulation', name: '情景模拟', icon: BarChart3 },
] as const
type Tab = typeof tabs[number]['id']
const tab = ref<Tab>('street')
const streets = ref<Street[]>([])
const selectedId = ref('')
const selected = computed(() => streets.value.find(s => s.id === selectedId.value))
const search = ref('')
const filtered = computed(() => streets.value.filter(s => (s.district + s.name).includes(search.value.trim())))
const profile = ref<Profile | null>(null)
const prescription = ref<Prescription | null>(null)
type Sim = Simulation & { landusePlan: Simulation['landusePlan'] & { changeOverlay?: { image: string; bounds: number[] }; allocations?: Array<{ sourceClass: number; sourceLabel: string; targetLabel: string; areaM2: number; label: string }> } }
const simulation = ref<Sim | null>(null)
const measures = ref<Measure[]>([])
const activeClass = ref<number | null>(null)
const layers = ref<ClimateLayer[]>([])
const layerId = ref('')
const layer = computed(() => {
  if (tab.value === 'simulation' && simulation.value?.landusePlan.changeOverlay) {
    const change = simulation.value.landusePlan.changeOverlay
    return { id: 'landuse-change', name: '变化地类', unit: '', date: '', bounds: change.bounds, image: change.image, legend: [] }
  }
  if (tab.value === 'land' && profile.value) {
    const p = profile.value
    return { id: 'land', name: '土地利用', unit: '', date: '', bounds: p.mapBounds, legend: [],
      image: activeClass.value === null ? p.imagePath : '/api/heat/land-highlight/' + p.profileToken + '/' + activeClass.value + '.png' }
  }
  return null
})
async function mapPoint(point: number[]) {
  if (tab.value === 'climate') { await queryClimate(point); return }
}
type Sample = { count: number; mean: number | null; min: number | null; max: number | null }
const sample = ref<Sample | null>(null)
const sampleTitle = ref('')
const graph = ref<Graph | null>(null)
const relatedOnly = ref(false)
const prescriptionHighlights = computed(() => {
  if (!relatedOnly.value) return []
  const cited = prescription.value?.knowledge
  return [...(cited?.usedEdgeIds?.length ? cited.usedEdgeIds : relatedGraph.value?.edges.map(e => e.id) || []), ...(cited?.usedNodeIds || [])]
})
const uploadInput = ref<HTMLInputElement | null>(null)
const uploadStatus = ref('')
const uploading = ref(false)
type KnowledgeJob = { jobId: string | null; graphId: string | null; status: string; stage: string; progress: number; error?: string }
async function knowledgeRequest<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch('/api/heat/knowledge/' + path, init)
  const data = await response.json()
  if (!response.ok) throw new Error(data.detail || '知识文件处理失败')
  return data as T
}
function csrf() {
  return decodeURIComponent(document.cookie.split('; ').find(x => x.startsWith('csrftoken='))?.split('=')[1] || '')
}
async function uploadKnowledge(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file || uploading.value) return
  uploading.value = true; uploadStatus.value = '正在上传'
  try {
    const form = new FormData(); form.append('file', file)
    let job = await knowledgeRequest<KnowledgeJob>('files/', { method: 'POST', headers: { 'X-CSRFToken': csrf() }, body: form })
    while (job.status === 'queued' || job.status === 'running') {
      uploadStatus.value = job.stage + ' ' + job.progress + '%'
      await new Promise(resolve => setTimeout(resolve, 1500))
      job = await knowledgeRequest<KnowledgeJob>('jobs/' + job.jobId + '/')
    }
    if (job.status !== 'done' || !job.graphId) throw new Error(job.error || '知识提取未完成')
    await knowledgeRequest('jobs/' + (job.jobId || 'import') + '/apply/', {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf() },
      body: JSON.stringify({ graphId: job.graphId }),
    })
    graph.value = await get<Graph>('/knowledge/')
    relatedOnly.value = false
    uploadStatus.value = '图谱已更新'
  } catch (e) { uploadStatus.value = message(e) }
  finally { uploading.value = false; input.value = '' }
}
const relatedGraph = computed<Graph | null>(() => {
  const g = graph.value
  if (!g || !relatedOnly.value) return g
  const ids = new Set(g.nodes.filter(n => measures.value.some(m => m.id === n.strategyId || m.sourceClass === n.landClass)).map(n => n.id))
  const cited = new Set(prescription.value?.knowledge?.usedEdgeIds || [])
  const edges = g.edges.filter(e => cited.size ? cited.has(e.id) : ids.has(e.source) || ids.has(e.target))
  for (const e of edges) { ids.add(e.source); ids.add(e.target) }
  return { ...g, nodes: g.nodes.filter(n => ids.has(n.id)), edges }
})
const modal = ref<'graph' | 'transfer' | 'compare' | 'image' | null>(null)
const image = ref('')
const collapsed = ref(false)
const busy = ref('')
const error = ref('')
const mapError = ref('')
const map = ref<InstanceType<typeof WorkspaceMap> | null>(null)
let generation = 0
let sampleRequest = 0
const area = (n: number | undefined) => Math.round(n || 0).toLocaleString('zh-CN')
const currentTab = computed(() => tabs.find(t => t.id === tab.value)!)
async function selectStreet(id: string) {
  if (id === selectedId.value) return
  const request = ++generation
  ++sampleRequest
  selectedId.value = id; profile.value = null; prescription.value = null; simulation.value = null
  measures.value = []; sample.value = null; activeClass.value = null; error.value = ''
  busy.value = '正在读取街道数据'
  try { const p = await post<Profile>('/profile/', { streetId: id }); if (request === generation) profile.value = p }
  catch (e) { if (request === generation) error.value = message(e) }
  finally { if (request === generation) busy.value = '' }
  if (request === generation && tab.value === 'climate') await queryClimate()
}
function message(e: unknown) {
  const detail = e instanceof Error ? e.message : '请求失败'
  return /高德|MCP|Web 服务|JS API/i.test(detail) ? '空间数据暂不可用，请稍后重试' : detail
}
async function openTab(id: Tab) {
  tab.value = id; collapsed.value = false; error.value = ''
  if (id === 'graph') {
    relatedOnly.value = false
    try { if (!graph.value) graph.value = await get<Graph>('/knowledge/') }
    catch (e) { error.value = message(e) }
  }
  if (id === 'climate') {
    await queryClimate()
  }
}
type Weather = { address: string; live: { city: string; weather: string; temperature: string; humidity: string; winddirection: string; windpower: string; reporttime: string }; forecast: { reporttime: string; casts: Array<{ date: string; dayweather: string; nightweather: string; daytemp: string; nighttemp: string }> } | null }
const weather = ref<Weather | null>(null)
const weatherLoading = ref(false)
async function queryClimate(point?: number[]) {
  const request = ++sampleRequest
  weather.value = null
  weatherLoading.value = true
  error.value = ''
  try {
    const data = await post<Weather>('/weather/', point ? { point } : selectedId.value ? { streetId: selectedId.value } : {})
    if (request === sampleRequest) weather.value = data
  } catch (e) { if (request === sampleRequest) error.value = message(e) }
  finally { if (request === sampleRequest) weatherLoading.value = false }
}
watch(layerId, () => { if (tab.value === 'climate') void queryClimate() })
async function generate() {
  if (!selectedId.value || busy.value) return
  const request = generation
  busy.value = '正在生成降温处方'; error.value = ''; simulation.value = null
  try {
    const p = await post<Prescription>('/prescription/', { streetId: selectedId.value })
    if (request === generation) { prescription.value = p; measures.value = p.suggestions.map(m => ({ ...m })) }
  } catch (e) { if (request === generation) error.value = message(e) }
  finally { if (request === generation) busy.value = '' }
}
async function simulate() {
  if (!measures.value.length || busy.value) return
  const request = generation
  busy.value = '正在计算模拟结果'; error.value = ''
  try {
    const s = await post<Sim>('/simulate/', { streetId: selectedId.value, measures: measures.value })
    if (request === generation) { simulation.value = s; tab.value = 'simulation' }
  } catch (e) { if (request === generation) error.value = message(e) }
  finally { if (request === generation) busy.value = '' }
}
function preview(src: string) { image.value = src; modal.value = 'image' }
const transfers = computed(() => simulation.value?.landusePlan.allocations || [])
const allowed = computed(() => profile.value?.rules.filter(r => r.available) || [])
window.addEventListener('keydown', e => { if (e.key === 'Escape') modal.value = null })
get<{ streets: Street[] }>('/streets/').then(r => { streets.value = r.streets }).catch(e => { mapError.value = message(e) })
</script>

<template>
  <div class="shell">
    <header class="topbar"><div class="brand"><Trees :size="23" /></div><strong>花园街区，梦中情居</strong><span class="divider"></span><span class="current">{{ currentTab.name }}</span></header>
    <main class="workspace">
      <WorkspaceMap ref="map" :streets="streets" :selected-id="selectedId" :layer="layer" :query-points="tab === 'climate'" @select="selectStreet" @point="mapPoint" @error="mapError = $event" />
      <nav class="rail" aria-label="工作台功能">
        <button v-for="t in tabs" :key="t.id" :class="{ active: tab === t.id }" @click="openTab(t.id)"><component :is="t.icon" :size="21" /><span>{{ t.name }}</span></button>
      </nav>
      <section v-if="tab === 'graph'" class="graph-stage">
        <header class="graph-header"><Network :size="20" /><h2>知识图谱</h2><label v-if="measures.length"><input v-model="relatedOnly" type="checkbox" /> 当前处方关联</label>
          <span v-if="uploadStatus" class="upload-status">{{ uploadStatus }}</span>
          <input ref="uploadInput" type="file" accept=".pdf,.docx,.doc,.txt,.md,.json" hidden @change="uploadKnowledge" />
          <button class="upload-button" :disabled="uploading" @click="uploadInput?.click()">上传知识文件</button>
        </header>
        <GraphView v-if="relatedGraph" :key="String(relatedOnly)" :graph="relatedGraph" :highlighted-ids="prescriptionHighlights" />
        <p v-else>{{ error || '正在加载图谱…' }}</p>
      </section>
      <section v-else class="panel" :class="{ collapsed }">
        <header class="panel-head"><component :is="currentTab.icon" :size="19" /><h2>{{ currentTab.name }}</h2><button class="icon" :aria-label="collapsed ? '展开面板' : '收起面板'" @click="collapsed = !collapsed"><PanelLeftClose :size="18" /></button></header>
        <div v-if="!collapsed" class="panel-body">
          <template v-if="tab === 'street'">
            <label class="search"><Search :size="17" /><input v-model="search" placeholder="搜索区县或街道" /></label>
            <div v-if="selected" class="highlight"><strong>{{ selected.name }}</strong><span>{{ selected.district }}</span><p v-if="profile">有效地类 {{ area(profile.totalAreaM2) }} m²</p></div>
            <div class="street-list"><button v-for="s in filtered" :key="s.id" :class="{ chosen: selectedId === s.id }" @click="selectStreet(s.id)"><span>{{ s.name }}</span><small>{{ s.district }}</small></button><p v-if="!filtered.length">没有匹配街道</p></div>
          </template>
          <template v-if="tab === 'land'">
            <p v-if="!selected">请先选择街道</p>
            <template v-if="profile"><h3>{{ selected?.name }} · 地类面积</h3><Charts :classes="profile.classes" :active="activeClass" @select="activeClass = activeClass === $event ? null : $event" />
              <p v-if="activeClass !== null">{{ profile.classes.find(c => c.code === activeClass)?.label }} · {{ area(profile.classes.find(c => c.code === activeClass)?.areaM2) }} m²</p>
              <button class="image-button" @click="preview(profile.imagePath)"><img :src="profile.imagePath" alt="土地利用图" /><span>查看土地利用图</span></button>
            </template>
          </template>
          <template v-if="tab === 'climate'">
            <p>点击地图查询所在区县天气</p>
            <p v-if="weatherLoading" class="status">正在查询天气…</p>
            <template v-if="weather">
              <div class="highlight"><strong>{{ weather.live.city }} · {{ weather.live.weather }}</strong><h2>{{ weather.live.temperature }} ℃</h2><p>{{ weather.address }}</p><p>发布于 {{ weather.live.reporttime }}</p></div>
              <div class="stats"><div><span>湿度</span><strong>{{ weather.live.humidity }}%</strong></div><div><span>风向 / 风力</span><strong>{{ weather.live.winddirection }} / {{ weather.live.windpower }}级</strong></div></div>
              <h3 v-if="weather.forecast">四天天气预报</h3>
              <article v-for="day in weather.forecast?.casts || []" :key="day.date" class="measure"><strong>{{ day.date }}</strong><p>{{ day.dayweather }} / {{ day.nightweather }}</p><p>{{ day.nighttemp }} – {{ day.daytemp }} ℃</p></article>
              <p v-if="weather.forecast">预报发布于 {{ weather.forecast.reporttime }}</p>
            </template>
            <button class="secondary" :disabled="weatherLoading" @click="queryClimate()">刷新天气</button>
          </template>
          <template v-if="tab === 'plan'">
            <p v-if="!selected">请先选择街道</p>
            <button class="primary" :disabled="!profile?.modelAvailable || !!busy" @click="generate">生成降温处方</button>
            <template v-if="prescription"><p>{{ prescription.summary }}</p>
              <article v-for="(m, i) in measures" :key="m.id + '-' + m.sourceClass" class="measure"><strong>{{ i + 1 }} · {{ m.label }}</strong><p>{{ m.reason }}</p><label>改造面积 <input v-model.number="m.areaM2" type="number" min="1" /> m²</label></article>
              <button class="secondary" @click="openTab('graph')">查看知识图谱</button><button class="primary" :disabled="!!busy" @click="simulate">执行情景模拟</button>
            </template>
          </template>
          <template v-if="tab === 'simulation'">
            <button v-if="!simulation" class="secondary" @click="openTab('plan')">前往降温处方</button>
            <template v-if="simulation"><div class="stats"><div><span>改造面积</span><strong>{{ area(simulation.landusePlan.allocatedAreaM2) }} m²</strong></div><div><span>平均降温</span><strong>{{ simulation.stats.meanCooling.toFixed(2) }} ℃</strong></div><div><span>最大降温</span><strong>{{ simulation.stats.maxCooling.toFixed(2) }} ℃</strong></div><div><span>降温面积</span><strong>{{ area(simulation.stats.coolingAreaM2) }} m²</strong></div></div>
              <button class="secondary" @click="modal = 'compare'">改造前后对照</button><button class="secondary" @click="modal = 'transfer'">土地转移类型与矩阵</button>
              <button class="image-button" @click="preview(simulation.imagePath)"><img :src="simulation.imagePath" alt="温差图" /><span>模拟温差</span></button>
            </template>
            <button v-else-if="profile" class="secondary" @click="modal = 'transfer'">查看允许转换关系</button>
          </template>
          <p v-if="busy" class="status">{{ busy }}…</p><p v-if="error" class="error">{{ error }}</p>
          <p v-if="profile && !profile.modelAvailable" class="status">{{ profile.availabilityNote }}</p>
        </div>
      </section>
      <div v-if="tab !== 'graph'" class="map-controls"><button @click="map?.zoom(1)" aria-label="放大"><Plus :size="19" /></button><button @click="map?.zoom(-1)" aria-label="缩小"><Minus :size="19" /></button></div>
      <div v-if="mapError" class="map-error">{{ mapError }}</div>
    </main>
    <div v-if="modal" class="backdrop" @click.self="modal = null">
      <section class="dialog" role="dialog" aria-modal="true">
        <header><h2>{{ modal === 'graph' ? '知识图谱' : modal === 'transfer' ? '土地转移类型与矩阵' : modal === 'compare' ? '改造前后对照' : '图像详情' }}</h2><button class="icon" @click="modal = null" aria-label="关闭"><X :size="20" /></button></header>
        <div class="dialog-body">
          <template v-if="modal === 'graph' && graph">
            <label v-if="measures.length" class="graph-filter"><input v-model="relatedOnly" type="checkbox" /> 仅显示当前处方关联知识</label>
            <GraphView v-if="relatedGraph" :key="String(relatedOnly)" :graph="relatedGraph" :highlighted-ids="prescriptionHighlights" />
          </template>
          <template v-if="modal === 'transfer'">
            <TransferView v-if="simulation" :allocations="transfers" />
            <template v-else><p>允许转换关系</p><div v-for="r in allowed" :key="r.id" class="transfer-row"><span>{{ r.label }}</span><span>{{ r.sources.map(s => s.label).join('、') }}</span></div></template>
          </template>
          <div v-if="modal === 'compare' && simulation" class="compare">
            <figure v-for="item in [{name:'改造前地类',src:simulation.landusePlan.beforeImagePath},{name:'改造后地类',src:simulation.landusePlan.afterImagePath},{name:'改造前温度',src:simulation.baseImagePath},{name:'改造后温度',src:simulation.planImagePath}]" :key="item.name"><img :src="item.src" :alt="item.name" /><figcaption>{{ item.name }}</figcaption></figure>
          </div>
          <img v-if="modal === 'image'" class="large-image" :src="image" alt="图像详情" />
        </div>
      </section>
    </div>
  </div>
</template>
