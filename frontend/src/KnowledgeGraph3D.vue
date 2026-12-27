<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import ForceGraph3D from '3d-force-graph'
import * as THREE from 'three'
import type { Graph as KnowledgeGraph } from './GraphView.vue'

const props=withDefaults(defineProps<{graph:KnowledgeGraph;compact?:boolean;selectedId?:string;highlightIds?:string[]}>(),{compact:false,selectedId:'',highlightIds:()=>[]})
const emit=defineEmits<{nodeClick:[id:string];edgeClick:[id:string]}>()
const host=ref<HTMLDivElement|null>(null)
let instance:any=null,observer:ResizeObserver|null=null,starField:THREE.Points|null=null,disposed=false

const palette={
 coreGarden:['#7b5cff','#3c7cff'],coreCooling:['#14d8e6','#7c63ff'],
 strategy:['#19d4a5','#42f0c6'],effect:['#20bfff','#6d7cff'],land:['#23d2d6','#34e49a'],
 concept:['#7a8cff','#36c7ff'],condition:['#ff75cf','#9a75ff'],document:['#8899c8','#55d3e8'],
}
const cache=new Map<string,THREE.CanvasTexture>()
const isHighlighted=(id:string)=>props.highlightIds.includes(id)
const linkColor=(link:any)=>isHighlighted(link.id)?'#f0a800':'rgba(69,103,130,.42)'
const linkWidth=(link:any)=>isHighlighted(link.id)?4.2:link.label==='协同提升'?1.8:.72
const linkParticles=(link:any)=>isHighlighted(link.id)?5:link.label==='协同提升'?4:1
const linkParticleColor=(link:any)=>isHighlighted(link.id)?'#ffc62f':'#21a9c8'
const linkParticleWidth=(link:any)=>isHighlighted(link.id)?2.3:1.25

function gradientTexture(a:string,b:string){
 const key=a+b;if(cache.has(key))return cache.get(key)!
 const canvas=document.createElement('canvas');canvas.width=256;canvas.height=128
 const ctx=canvas.getContext('2d')!,gradient=ctx.createRadialGradient(78,34,5,126,68,124)
 gradient.addColorStop(0,'#ffffff');gradient.addColorStop(.12,a);gradient.addColorStop(.68,b);gradient.addColorStop(1,'#08152f')
 ctx.fillStyle=gradient;ctx.fillRect(0,0,256,128)
 const texture=new THREE.CanvasTexture(canvas);texture.colorSpace=THREE.SRGBColorSpace;cache.set(key,texture);return texture
}
function glowSprite(color:string,size:number){
 const canvas=document.createElement('canvas');canvas.width=128;canvas.height=128
 const ctx=canvas.getContext('2d')!,g=ctx.createRadialGradient(64,64,4,64,64,62)
 g.addColorStop(0,'rgba(255,255,255,.78)');g.addColorStop(.16,color+'cc');g.addColorStop(.5,color+'48');g.addColorStop(1,color+'00')
 ctx.fillStyle=g;ctx.fillRect(0,0,128,128)
 const material=new THREE.SpriteMaterial({map:new THREE.CanvasTexture(canvas),transparent:true,depthWrite:false,blending:THREE.AdditiveBlending})
 const sprite=new THREE.Sprite(material);sprite.scale.set(size,size,1);return sprite
}
function labelSprite(text:string,core:boolean){
 const ratio=Math.max(2.7,Math.min(6,Array.from(text).length*.68)),canvas=document.createElement('canvas')
 canvas.width=core?512:420;canvas.height=core?112:88
 const ctx=canvas.getContext('2d')!,font=core?42:31
 ctx.font=`600 ${font}px "Microsoft YaHei", sans-serif`;ctx.textAlign='center';ctx.textBaseline='middle'
 ctx.shadowColor='rgba(5,14,28,.95)';ctx.shadowBlur=core?10:7;ctx.fillStyle='#e2f4ff';ctx.fillText(text,canvas.width/2,canvas.height/2)
 const material=new THREE.SpriteMaterial({map:new THREE.CanvasTexture(canvas),transparent:true,depthWrite:false})
 const sprite=new THREE.Sprite(material),height=core?22:14;sprite.scale.set(height*ratio,height,1);sprite.position.y=core?24:14;return sprite
}
function nodeObject(node:any){
 const isGarden=node.label==='花园城市规划',isCooling=node.label==='降温避暑',core=isGarden||isCooling
 const pair=isGarden?palette.coreGarden:isCooling?palette.coreCooling:(palette as any)[node.type]??palette.concept
 const selected=props.selectedId===node.id,highlighted=props.highlightIds.includes(node.id)
 const radius=core?15:selected?9:Math.min(8,4.6+Math.sqrt(node.degree||1)*.75)
 const group=new THREE.Group(),sphere=new THREE.Mesh(new THREE.SphereGeometry(radius,core?48:28,core?48:28),new THREE.MeshPhysicalMaterial({map:gradientTexture(pair[0],pair[1]),roughness:.2,metalness:.12,clearcoat:1,clearcoatRoughness:.12,emissive:new THREE.Color(pair[1]),emissiveIntensity:core ? 0.5 : (selected || highlighted ? 0.42 : 0.23)}))
 group.add(glowSprite(pair[0],radius*(core?4.7:3.6)));group.add(sphere)
 if(core||selected||node.degree>=2||!props.compact)group.add(labelSprite(node.label,core))
 if(core){for(const [scale,opacity] of [[1.45,.52],[1.75,.25]] as const){const ring=new THREE.Mesh(new THREE.TorusGeometry(radius*scale,.34,12,72),new THREE.MeshBasicMaterial({color:pair[0],transparent:true,opacity,blending:THREE.AdditiveBlending,depthWrite:false}));ring.rotation.x=Math.PI/2.35;ring.rotation.z=isGarden ? 0.35 : -0.3;group.add(ring)}}
 return group
}
function buildData(){
 const degree=new Map(props.graph.nodes.map(n=>[n.id,0]));for(const e of props.graph.edges){degree.set(e.source,(degree.get(e.source)??0)+1);degree.set(e.target,(degree.get(e.target)??0)+1)}
 const nodes=props.graph.nodes.map(n=>({...n,degree:degree.get(n.id)??0,...(n.label==='花园城市规划'?{fx:-68,fy:0,fz:0}:n.label==='降温避暑'?{fx:68,fy:0,fz:0}:{})}))
 return {nodes,links:props.graph.edges.map(e=>({...e}))}
}
function addStars(){
 if(!instance)return;const count=props.compact?260:520,positions=new Float32Array(count*3)
 for(let i=0;i<count;i++){positions[i*3]=(Math.random()-.5)*1100;positions[i*3+1]=(Math.random()-.5)*750;positions[i*3+2]=(Math.random()-.5)*900}
 const geometry=new THREE.BufferGeometry();geometry.setAttribute('position',new THREE.BufferAttribute(positions,3))
 starField=new THREE.Points(geometry,new THREE.PointsMaterial({color:'#69a9c8',size:1.05,transparent:true,opacity:.2,depthWrite:false}));instance.scene().add(starField)
}
function focusNode(node:any){
 if(!instance)return
 const children=props.graph.edges.filter(edge=>edge.source===node.id).map(edge=>edge.target)
 const relatedIds=children.length?children:props.graph.edges.flatMap(edge=>edge.source===node.id?[edge.target]:edge.target===node.id?[edge.source]:[])
 const ids=new Set([node.id,...relatedIds]),liveNodes=(instance.graphData().nodes as any[]).filter(item=>ids.has(item.id)&&Number.isFinite(item.x)&&Number.isFinite(item.y)&&Number.isFinite(item.z))
 if(!liveNodes.length)return
 const center=liveNodes.reduce((sum,item)=>({x:sum.x+item.x,y:sum.y+item.y,z:sum.z+item.z}),{x:0,y:0,z:0});center.x/=liveNodes.length;center.y/=liveNodes.length;center.z/=liveNodes.length
 const radius=Math.max(30,...liveNodes.map(item=>Math.hypot(item.x-center.x,item.y-center.y,item.z-center.z)+18))
 const camera=instance.camera(),offset=new THREE.Vector3(camera.position.x-center.x,camera.position.y-center.y,camera.position.z-center.z)
 if(offset.length()<1)offset.set(0,0,1);offset.normalize()
 const fov=THREE.MathUtils.degToRad(camera.fov||50),distance=Math.max(children.length?190:225,radius/Math.sin(fov/2)*1.18)
 const controls=instance.controls();controls.autoRotate=false
 instance.cameraPosition({x:center.x+offset.x*distance,y:center.y+offset.y*distance,z:center.z+offset.z*distance},center,1800)
}
function render(){
 if(!host.value||disposed)return
 if(!instance){
  instance=new ForceGraph3D(host.value,{controlType:'orbit'});instance.showNavInfo(false).backgroundColor('rgba(0,0,0,0)').nodeThreeObject(nodeObject).nodeThreeObjectExtend(false).linkColor(linkColor).linkOpacity(.78).linkWidth(linkWidth).linkDirectionalParticles(linkParticles).linkDirectionalParticleColor(linkParticleColor).linkDirectionalParticleWidth(linkParticleWidth).linkDirectionalParticleSpeed(.003).onNodeClick((node:any)=>{if(props.selectedId===node.id)focusNode(node);emit('nodeClick',node.id)}).onLinkClick((link:any)=>emit('edgeClick',link.id)).onNodeHover((node:any)=>{host.value!.style.cursor=node?'pointer':'grab'})
  instance.scene().fog=new THREE.FogExp2('#0a1423',.0008);instance.renderer().setPixelRatio(Math.min(devicePixelRatio,1.8));addStars()
  const controls=instance.controls();controls.enableDamping=true;controls.dampingFactor=.08;controls.autoRotate=props.compact;controls.autoRotateSpeed=.32
  instance.d3Force('charge')?.strength(-105);instance.d3Force('link')?.distance((link:any)=>link.label==='协同提升'?145:72)
 }
 instance.nodeThreeObject(nodeObject).graphData(buildData())
  resize();if(lastGraphKey!==props.graph){lastGraphKey=props.graph;setTimeout(()=>instance?.zoomToFit(700,props.compact?28:70),120)}
}
function resize(){if(!instance||!host.value)return;instance.width(host.value.clientWidth).height(host.value.clientHeight)}
function resetView(){instance?.zoomToFit(700,props.compact?28:70)}
defineExpose({resetView})

let lastGraphKey: KnowledgeGraph | null = null
onMounted(async()=>{await nextTick();render();observer=new ResizeObserver(resize);observer.observe(host.value!)})
watch(()=>props.graph,render,{deep:true})
watch(()=>props.selectedId,id=>{if(!instance||!id)return;instance.nodeThreeObject(nodeObject);const node=(instance.graphData().nodes as any[]).find(item=>item.id===id);if(node)focusNode(node)})
watch(()=>props.highlightIds,()=>{
 if(!instance)return
 instance.nodeThreeObject(nodeObject).linkColor(linkColor).linkWidth(linkWidth).linkDirectionalParticles(linkParticles).linkDirectionalParticleColor(linkParticleColor).linkDirectionalParticleWidth(linkParticleWidth)
},{deep:true})
onBeforeUnmount(()=>{disposed=true;observer?.disconnect();instance?._destructor?.();cache.forEach(t=>t.dispose());if(starField){starField.geometry.dispose();(starField.material as THREE.Material).dispose()}instance=null})
</script>

<template><div ref="host" class="knowledge-graph-3d" :class="{compact}" aria-label="可旋转三维知识图谱"></div></template>

<style scoped>
.knowledge-graph-3d{position:absolute;inset:0;overflow:hidden;background:radial-gradient(circle at 47% 45%,#203650,transparent 45%),radial-gradient(circle at 64% 55%,#123b3b,transparent 40%),#0a1423;cursor:grab}.knowledge-graph-3d:active{cursor:grabbing}
</style>
