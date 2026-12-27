<script setup lang="ts">
import { computed } from 'vue'
import type { Profile } from './api'
const props = defineProps<{ classes: Profile['classes']; active: number | null }>()
const emit = defineEmits<{ select: [code: number] }>()
const segments = computed(() => {
  let offset = 0
  return props.classes.map(c => { const start = offset; offset += c.share * 100; return { ...c, start, end: offset } })
})
const gradient = computed(() => segments.value.map(c => c.color + ' ' + c.start + '% ' + c.end + '%').join(','))
const total = computed(() => props.classes.reduce((s, c) => s + c.areaM2, 0))
const max = computed(() => Math.max(1, ...props.classes.map(c => c.areaM2)))
</script>
<template>
  <div v-if="classes.length" class="charts">
    <div class="donut" :style="{ background: 'conic-gradient(' + gradient + ')' }"><div><strong>{{ (total / 1000000).toFixed(2) }}</strong><span>平方公里</span></div></div>
    <div class="chart-list">
      <button v-for="c in classes" :key="c.code" class="chart-row" :class="{ chosen: active === c.code }" @click="emit('select', c.code)">
        <i :style="{ background: c.color }"></i><span>{{ c.label }}</span><b>{{ (c.share * 100).toFixed(1) }}%</b>
        <em><i :style="{ width: c.areaM2 / max * 100 + '%', background: c.color }"></i></em>
      </button>
    </div>
  </div>
</template>
