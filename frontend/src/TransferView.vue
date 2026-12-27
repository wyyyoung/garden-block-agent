<script setup lang="ts">
import { computed } from 'vue'
type Allocation = { sourceLabel: string; targetLabel: string; areaM2: number }
const props = defineProps<{ allocations: Allocation[] }>()
const rows = computed(() => [...new Set(props.allocations.map(a => a.sourceLabel))])
const cols = computed(() => [...new Set(props.allocations.map(a => a.targetLabel))])
const value = (s: string, t: string) => props.allocations.filter(a => a.sourceLabel === s && a.targetLabel === t).reduce((n, a) => n + a.areaM2, 0)
const total = computed(() => Math.max(1, props.allocations.reduce((n, a) => n + a.areaM2, 0)))
const fmt = (n: number) => Math.round(n).toLocaleString('zh-CN')
</script>
<template>
  <div>
    <h3>土地转移类型图</h3>
    <div v-for="(a, i) in allocations" :key="i" class="flow-row">
      <div><span>{{ a.sourceLabel }} → {{ a.targetLabel }}</span><b>{{ fmt(a.areaM2) }} m²</b></div>
      <i :style="{ width: a.areaM2 / total * 100 + '%' }"></i>
    </div>
    <h3>土地转移矩阵</h3>
    <div class="table-scroll"><table><thead><tr><th>源地类 / 目标</th><th v-for="c in cols" :key="c">{{ c }}</th></tr></thead>
      <tbody><tr v-for="r in rows" :key="r"><th>{{ r }}</th><td v-for="c in cols" :key="c">{{ value(r,c) ? fmt(value(r,c)) + ' m²' : '—' }}</td></tr></tbody>
    </table></div>
  </div>
</template>
