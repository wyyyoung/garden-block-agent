<script setup lang="ts">
import { computed, ref } from 'vue'
import KnowledgeGraph3D from './KnowledgeGraph3D.vue'
export type GraphNode = { id: string; label: string; sourceIds: string[]; strategyId?: string; landClass?: number; type?: string }
export type GraphEdge = { id: string; source: string; target: string; predicate?: string; label?: string; sourceIds: string[] }
export type Graph = { name: string; nodes: GraphNode[]; edges: GraphEdge[]; sources: { id: string; page?: number; quote: string }[]; documents?: { id: string; title: string; available?: boolean }[] }
const props = defineProps<{ graph: Graph; highlightedIds?: string[] }>()
const active = ref('')
const edgeId = ref('')
const detail = ref(false)
const documents = ref(false)
const node = computed(() => props.graph.nodes.find(n => n.id === active.value))
const edge = computed(() => props.graph.edges.find(e => e.id === edgeId.value))
const edges = computed(() => props.graph.edges.filter(e => e.id === edgeId.value || (!edgeId.value && (e.source === active.value || e.target === active.value))))
const sourceIds = computed(() => new Set([...(node.value?.sourceIds || []), ...edges.value.flatMap(e => e.sourceIds)]))
const sources = computed(() => props.graph.sources.filter(s => sourceIds.value.has(s.id)))
const label = (id: string) => props.graph.nodes.find(n => n.id === id)?.label || id
const graphRef = ref<InstanceType<typeof KnowledgeGraph3D> | null>(null)
function chooseNode(id: string) { active.value = id; edgeId.value = ''; detail.value = true }
function chooseEdge(id: string) { edgeId.value = id; active.value = ''; detail.value = true }
</script>
<template>
  <div v-if="graph.nodes.length" class="network-workspace">
    <div class="network-canvas">
      <KnowledgeGraph3D ref="graphRef" :graph="graph" :selected-id="active" :highlight-ids="[...(highlightedIds || []), ...edges.map(e => e.id), ...(active ? [active] : [])]" @node-click="chooseNode" @edge-click="chooseEdge" />
      <div class="network-tools"><button @click="graphRef?.resetView()">复位视图</button></div>
      <div class="document-dock">
        <button class="document-toggle" :aria-expanded="documents" @click="documents = !documents">知识文件 · {{ graph.documents?.length || 0 }} {{ documents ? '▾' : '▴' }}</button>
        <div v-if="documents" class="document-list">
          <article v-for="doc in graph.documents || []" :key="doc.id">
            <strong>{{ doc.title }}</strong>
            <a v-if="doc.available" :href="'/api/heat/knowledge/documents/' + doc.id + '/'">下载原文件</a>
            <span v-else>原文件未随图谱提供</span>
          </article>
        </div>
      </div>
    </div>
    <aside v-if="detail" class="network-detail">
      <button class="network-close" @click="detail = false" aria-label="关闭详情">×</button>
      <h3>{{ node?.label || (edge ? label(edge.source) + ' → ' + label(edge.target) : '') }}</h3>
      <h4>关联关系</h4>
      <button v-for="e in edges" :key="e.id" class="relation" @click="chooseEdge(e.id)">{{ label(e.source) }} → {{ e.label || '关联' }} → {{ label(e.target) }}</button>
      <h4>证据原文</h4>
      <article v-for="s in sources" :key="s.id" class="evidence-quote"><b v-if="s.page">第 {{ s.page }} 页</b><p>{{ s.quote }}</p></article>
      <p v-if="!sources.length">暂无关联证据</p>
    </aside>
  </div>
  <p v-else>暂无知识图谱</p>
</template>
