export type Geometry = { type: 'Polygon' | 'MultiPolygon'; coordinates: number[][][] | number[][][][] }
export type Street = { id: string; name: string; district: string; bbox: number[]; mapGeometry: Geometry }
export type Measure = { id: string; label: string; sourceClass: number; areaM2: number; reason?: string }
export type Rule = { id: string; label: string; available: boolean; sources: Array<{ code: number; label: string; maxAreaM2: number }> }
export type Profile = { totalAreaM2: number; dataCoverage: number; pixelCount: number; modelAvailable: boolean; availabilityNote?: string; imagePath: string; profileToken: string; mapBounds: number[]; classes: Array<{ code: number; label: string; areaM2: number; share: number; color: string }>; rules: Rule[] }
export type Poi = { id?: string; name?: string; address?: string; distance?: string; source: string }
export type Prescription = { suggestions: Measure[]; summary: string; warnings?: string[]; knowledge?: { usedEdgeIds?: string[]; usedNodeIds?: string[]; sources: Array<{ id: string; quote?: string; title?: string }> } | null; spatial: { web?: { address: string; groups: Record<string, Poi[]>; calls: string[] } | null; mcp?: { pois: Poi[]; calls: string[] } | null; errors: string[] }; methodNote: string }
export type Simulation = { baseImagePath: string; planImagePath: string; imagePath: string; stats: { coolingAreaM2: number; meanCooling: number; maxCooling: number; warmingAreaM2: number }; landusePlan: { beforeImagePath: string; afterImagePath: string; allocatedAreaM2: number }; modelNote: string }

const base = '/api/heat'
async function parse<T>(response: Response): Promise<T> {
  if (response.ok) return response.json() as Promise<T>
  const body = await response.json().catch(() => ({})) as { detail?: string }
  throw new Error(body.detail || `服务错误 ${response.status}`)
}
export async function get<T>(path: string): Promise<T> { return parse<T>(await fetch(`${base}${path}`)) }
export async function post<T>(path: string, body: unknown): Promise<T> {
  const token = document.cookie.split('; ').find(x => x.startsWith('csrftoken='))?.split('=')[1] || ''
  return parse<T>(await fetch(`${base}${path}`, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json', 'X-CSRFToken': decodeURIComponent(token) }, body: JSON.stringify(body) }))
}
