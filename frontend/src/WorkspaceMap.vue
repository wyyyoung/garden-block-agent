<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { Street } from './api'
export type ClimateLayer = { id: string; name: string; date: string; unit: string; bounds: number[]; image: string; legend: string[][] }
const props = defineProps<{ streets: Street[]; selectedId: string; layer: ClimateLayer | null; queryPoints: boolean }>()
const emit = defineEmits<{ select: [id: string]; point: [point: number[]]; ready: []; error: [message: string] }>()
const host = ref<HTMLDivElement | null>(null)
let map: any
let overlay: any
const polygons: { id: string; polygon: any }[] = []
let disposed = false
function draw() {
  if (!map || polygons.length) return
  const A = window.AMap
  for (const street of props.streets) {
    const paths = street.mapGeometry.type === 'Polygon' ? [street.mapGeometry.coordinates] : street.mapGeometry.coordinates
    for (const path of paths) {
      const polygon = new A.Polygon({ path, strokeColor: '#39a9cd', strokeWeight: 1, strokeOpacity: .65, fillColor: '#1ba9a0', fillOpacity: .06, zIndex: 20 })
      polygon.on('click', (e: any) => { if (props.queryPoints && e.lnglat) emit('point', [e.lnglat.lng, e.lnglat.lat]); else emit('select', street.id) })
      polygons.push({ id: street.id, polygon })
    }
  }
  map.add(polygons.map(p => p.polygon))
  highlight()
}
function highlight() {
  if (!map) return
  for (const p of polygons) p.polygon.setOptions(p.id === props.selectedId
    ? { strokeColor: '#3ff5ca', strokeWeight: 3, fillColor: '#14d7b4', fillOpacity: .24, zIndex: 35 }
    : { strokeColor: '#39a9cd', strokeWeight: 1, fillColor: '#1ba9a0', fillOpacity: .06, zIndex: 20 })
}
function locate() {
  const matching = polygons.filter(p => p.id === props.selectedId)
  if (map && matching.length) map.setFitView(matching.map(p => p.polygon), false, [80, 80, 80, 360])
}
function showLayer() {
  if (!map) return
  if (overlay) { map.remove(overlay); overlay = null }
  if (!props.layer) return
  const A = window.AMap
  const b = props.layer.bounds
  overlay = new A.ImageLayer({ url: props.layer.image, bounds: new A.Bounds([b[0], b[1]], [b[2], b[3]]), opacity: .72, zIndex: 10 })
  map.add(overlay)
}
watch(() => props.streets, draw)
watch(() => props.selectedId, () => { highlight(); locate() })
watch(() => props.layer, showLayer)
onMounted(async () => {
  try {
    const response = await fetch('/api/heat/client-config/')
    if (!response.ok) throw new Error('地图配置加载失败')
    const config = await response.json()
    ;(window as any)._AMapSecurityConfig = { serviceHost: location.origin + config.serviceHost }
    await new Promise<void>((resolve, reject) => {
      const script = document.createElement('script')
      script.src = 'https://webapi.amap.com/maps?v=2.0&key=' + encodeURIComponent(config.jsApiKey)
      script.onload = () => resolve()
      script.onerror = () => reject(new Error('地图加载失败'))
      document.head.appendChild(script)
    })
    if (disposed) return
    map = new window.AMap.Map(host.value, { zoom: 10, center: [116.405, 39.93], mapStyle: 'amap://styles/dark', viewMode: '2D' })
    map.on('click', (e: any) => { if (props.queryPoints) emit('point', [e.lnglat.lng, e.lnglat.lat]) })
    draw(); showLayer(); emit('ready')
  } catch (e) { emit('error', e instanceof Error ? e.message : '地图加载失败') }
})
onBeforeUnmount(() => { disposed = true; map?.destroy() })
defineExpose({ locate, zoom: (delta: number) => map?.setZoom(map.getZoom() + delta) })
</script>
<template><div ref="host" class="map-canvas"></div></template>
