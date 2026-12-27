"""Native-pixel land budgets and deterministic, non-overlapping garden scenarios.

Areas use the original categorical raster and EPSG:6933 equal-area cell footprints.
Only previews are reduced in resolution. Planning is a land-cover screening scenario;
ownership, structural load, road safety and hydrology require separate site surveys.
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
from pathlib import Path

import numpy as np
from django.conf import settings
from django.urls import reverse
from osgeo import gdal, ogr, osr
from PIL import Image

from .layer_catalog import LAND_COVER_CLASSES, get_layer_definition

VERSION = 'native-area-v3.1-colors'
TILE = 512
MODEL_RES = 0.0005
RULES = (
    {'id':'add_trees','label':'新增乔木','desc':'交通用地、灌木、草地或裸地按有向额度转为树木覆盖','sourceClasses':[1,3,4,7,12],'targetClass':2,'displayClass':2,'mode':'conversion','shade':0.8,'eti':0.9},
    {'id':'add_grass','label':'增加草地','desc':'灌木、裸地或苔藓地衣转为草地','sourceClasses':[3,7,12],'targetClass':4,'displayClass':4,'mode':'conversion','eti':0.7},
    {'id':'add_water','label':'增加水体','desc':'草地或裸地转为水体；需另行核查水源与地形','sourceClasses':[4,7],'targetClass':9,'displayClass':9,'mode':'conversion','eti':1.0},
    {'id':'green_roof','label':'绿色屋顶','desc':'建筑覆盖范围内实施屋顶绿化，保留建筑属性','sourceClasses':[6],'targetClass':6,'displayClass':101,'mode':'enhancement','eti':0.6,'albedo':0.3},
    {'id':'cool_roof','label':'高反射屋顶','desc':'建筑覆盖范围内更换高反射屋面','sourceClasses':[6],'targetClass':6,'displayClass':102,'mode':'enhancement','albedo':0.6},
    {'id':'cool_pavement','label':'高反射铺装','desc':'交通用地实施高反射铺装，保留交通属性','sourceClasses':[1],'targetClass':1,'displayClass':103,'mode':'enhancement','albedo':0.5},
    {'id':'permeable_pavement','label':'透水铺装','desc':'交通用地实施透水铺装，需另核交通与承载条件','sourceClasses':[1],'targetClass':1,'displayClass':104,'mode':'enhancement','eti':0.35},
    {'id':'shade_structure','label':'遮阳棚/廊架','desc':'交通用地配置遮阳设施，保留交通属性','sourceClasses':[1],'targetClass':1,'displayClass':105,'mode':'enhancement','shade':0.7},
    {'id':'depave_green','label':'拆硬增绿','desc':'交通硬化地表转为草地；不默认拆除建筑','sourceClasses':[1],'targetClass':4,'displayClass':4,'mode':'conversion','eti':0.7},
)
RULE_BY_ID = {r['id']:r for r in RULES}
EXTRA_CLASSES = {
    101:('建筑·绿色屋顶','#41c99b',6), 102:('建筑·高反射屋顶','#81d7f5',6),
    103:('交通·高反射铺装','#bd9ae8',1), 104:('交通·透水铺装','#299caa',1),
    105:('交通·遮阳设施','#e28fae',1),
}
# Scenario assumptions, not engineering standards. Change the versioned JSON to calibrate.
POLICY_PATH = Path(__file__).with_name('garden_conversion_rules.json')
def policy():
    value=json.loads(POLICY_PATH.read_text(encoding='utf-8'))
    for group in ('sourceRatios','pairRatios','strategyRatios'):
        if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) or not 0<=v<=1 for v in value[group].values()):
            raise ValueError('转换比例配置必须在 0–1 之间')
    from .knowledge_store import effective_policy
    return effective_policy(value)

def capacity_limits(source,rule,area,config):
    return (area*config['sourceRatios'].get(str(source),0),
            area*config['pairRatios'].get(f"{source}>{rule['targetClass']}",0),
            area*config['strategyRatios'].get(f"{rule['id']}:{source}",1))

def remaining_capacity(rule,source,profile,items):
    area=next((c['areaM2'] for c in profile['classes'] if c['code']==source),0)
    source_cap,pair_cap,strategy_cap=capacity_limits(source,rule,area,profile.get('conversionPolicy') or policy())
    source_used=sum(i['areaM2'] for i in items if i['sourceClass']==source)
    pair_used=sum(i['areaM2'] for i in items if i['sourceClass']==source and RULE_BY_ID[i['id']]['targetClass']==rule['targetClass'])
    own_used=sum(i['areaM2'] for i in items if i['sourceClass']==source and i['id']==rule['id'])
    return max(0,min(source_cap-source_used,pair_cap-pair_used,strategy_cap-own_used))

_LOCK = threading.RLock()


def _cache():
    path = Path(settings.HEAT_RASTER_CACHE_ROOT)
    path.mkdir(parents=True,exist_ok=True)
    return path


def _hash(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()[:16]


def _srs(code):
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(code)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def validate_roi(bbox, geometry=None):
    if not isinstance(bbox,(list,tuple)) or len(bbox)!=4:
        raise ValueError('bbox 必须为 [west,south,east,north]')
    bbox = tuple(float(v) for v in bbox)
    w,s,e,n = bbox
    if not all(math.isfinite(v) for v in bbox) or not (-180<=w<e<=180 and -90<=s<n<=90):
        raise ValueError('规划区范围无效')
    if geometry is None:
        geometry = {'type':'Polygon','coordinates':[[[w,s],[e,s],[e,n],[w,n],[w,s]]]}
    if not isinstance(geometry,dict) or geometry.get('type') not in {'Polygon','MultiPolygon'}:
        raise ValueError('规划区必须为 Polygon 或 MultiPolygon')
    geom = ogr.CreateGeometryFromJson(json.dumps(geometry))
    if geom is None or geom.IsEmpty() or not geom.IsValid():
        raise ValueError('规划区几何为空或无效')
    gw,ge,gs,gn = geom.GetEnvelope()
    if gw<w-1e-6 or ge>e+1e-6 or gs<s-1e-6 or gn>n+1e-6:
        raise ValueError('规划区边界与 bbox 不一致，请重新选择区域')
    return bbox,geometry


def _open_roi(bbox,geometry):
    bbox,geometry = validate_roi(bbox,geometry)
    layer = get_layer_definition('land-use-1m')
    if layer is None or not layer.source_path.is_file():
        raise FileNotFoundError('1m 土地利用数据缺失')
    ds = gdal.Open(str(layer.source_path),gdal.GA_ReadOnly)
    gt = ds.GetGeoTransform()
    src = osr.SpatialReference(wkt=ds.GetProjection())
    src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    if not src.IsSame(_srs(4326)) or gt[2]!=0 or gt[4]!=0 or gt[1]<=0 or gt[5]>=0:
        raise ValueError('当前原始地类预算要求北向上的 WGS84 分类栅格')
    inv = gdal.InvGeoTransform(gt)
    w,s,e,n=bbox
    x0,y0=gdal.ApplyGeoTransform(inv,w,n)
    x1,y1=gdal.ApplyGeoTransform(inv,e,s)
    c0=max(0,int(math.floor(x0))); c1=min(ds.RasterXSize,int(math.ceil(x1)))
    r0=max(0,int(math.floor(y0))); r1=min(ds.RasterYSize,int(math.ceil(y1)))
    if c0>=c1 or r0>=r1:
        raise ValueError('选区与土地利用数据没有交集')
    out_gt=(gt[0]+c0*gt[1],gt[1],0,gt[3]+r0*gt[5],0,gt[5])
    st=layer.source_path.stat()
    token=_hash([VERSION,str(layer.source_path),st.st_size,st.st_mtime_ns,bbox,geometry,policy()])
    return ds,(c0,r0,c1-c0,r1-r0),out_gt,token,bbox,geometry


def _row_areas(gt,rows):
    """Ellipsoidal equal-area quadrilateral, one area per native latitude row."""
    transform=osr.CoordinateTransformation(_srs(4326),_srs(6933))
    edges=[gt[3]+i*gt[5] for i in range(rows+1)]
    left=transform.TransformPoints([(gt[0],lat) for lat in edges])
    right=transform.TransformPoint(gt[0]+gt[1],gt[3])
    dx=abs(right[0]-left[0][0])
    return np.abs(np.diff([p[1] for p in left]))*dx


def _region_mask(geometry,cols,rows,gt,projection):
    target=osr.SpatialReference(wkt=projection)
    target.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    polygon=ogr.CreateGeometryFromJson(json.dumps(geometry))
    polygon.AssignSpatialReference(_srs(4326))
    polygon.TransformTo(target)
    source=ogr.GetDriverByName('Memory').CreateDataSource('')
    layer=source.CreateLayer('region',srs=target,geom_type=ogr.wkbUnknown)
    feature=ogr.Feature(layer.GetLayerDefn()); feature.SetGeometry(polygon); layer.CreateFeature(feature); feature=None
    raster=gdal.GetDriverByName('MEM').Create('',cols,rows,1,gdal.GDT_Byte)
    raster.SetGeoTransform(gt); raster.SetProjection(projection)
    band=raster.GetRasterBand(1); band.Fill(0)
    gdal.RasterizeLayer(raster,[1],layer,burn_values=[1],options=['ALL_TOUCHED=FALSE'])
    mask=band.ReadAsArray().astype(bool)
    band=None; raster=None; layer=None; source=None
    return mask


def _tiles(ds,window,gt,geometry):
    c0,r0,width,height=window
    band=ds.GetRasterBand(1)
    known=np.array(sorted(LAND_COVER_CLASSES),dtype=np.uint8)
    for y in range(0,height,TILE):
        for x in range(0,width,TILE):
            h=min(TILE,height-y); w=min(TILE,width-x)
            block=band.ReadAsArray(c0+x,r0+y,w,h).astype(np.uint8)
            bgt=(gt[0]+x*gt[1],gt[1],0,gt[3]+y*gt[5],0,gt[5])
            mask=_region_mask(geometry,w,h,bgt,ds.GetProjection())
            valid=mask & np.isin(block,known)
            block[~valid]=0
            yield x,y,block,valid,bgt


def class_info(code):
    code=int(code)
    if code in EXTRA_CLASSES:
        label,color,parent=EXTRA_CLASSES[code]
    else:
        label,color,_=LAND_COVER_CLASSES.get(code,('未分类','#999999',0))
        parent=code
    return {'code':code,'label':label,'color':color,'parentClass':parent}


def _stats(areas,total):
    return [{**class_info(code),'areaM2':round(float(area),3),'share':float(area)/total if total else 0} for code,area in sorted(areas.items()) if area>0]


def _image_from_array(arr,token):
    path=_cache()/f'macro-landuse-{token}.png'
    rgba=np.zeros((*arr.shape,4),dtype=np.uint8)
    for code in np.unique(arr):
        if code==0: continue
        color=class_info(code)['color'].lstrip('#')
        rgba[arr==code]=[int(color[i:i+2],16) for i in (0,2,4)]+[255]
    tmp=path.with_suffix('.tmp.png')
    Image.fromarray(rgba,'RGBA').save(tmp)
    tmp.replace(path)
    return reverse('heat:macro-planning-landuse-image',kwargs={'token':token})


def _preview(ds,window,gt,geometry):
    c0,r0,w,h=window
    scale=min(1,1400/max(w,h))
    ow=max(1,int(round(w*scale))); oh=max(1,int(round(h*scale)))
    arr=ds.GetRasterBand(1).ReadAsArray(c0,r0,w,h,ow,oh).astype(np.uint8)
    pgt=(gt[0],gt[1]*w/ow,0,gt[3],0,gt[5]*h/oh)
    mask=_region_mask(geometry,ow,oh,pgt,ds.GetProjection())
    arr[~mask | ~np.isin(arr,list(LAND_COVER_CLASSES)+list(EXTRA_CLASSES))]=0
    return arr


def landuse_profile(bbox,geometry=None):
    with _LOCK:
        ds,window,gt,token,bbox,geometry=_open_roi(bbox,geometry)
        cache=_cache()/f'garden-profile-{token}.json'
        if cache.is_file():
            result=json.loads(cache.read_text(encoding='utf-8'))
            if (_cache()/f'macro-landuse-{token}.png').is_file():
                ds=None
                return result
        row_areas=_row_areas(gt,window[3])
        areas={}; counts={}; tiles=[]
        for x,y,block,valid,bgt in _tiles(ds,window,gt,geometry):
            if not valid.any(): continue
            weights=np.broadcast_to(row_areas[y:y+block.shape[0],None],block.shape)
            hist={}
            for code in np.unique(block[valid]):
                selected=block==code
                area=float(weights[selected].sum())
                areas[int(code)]=areas.get(int(code),0)+area
                counts[int(code)]=counts.get(int(code),0)+int(selected.sum())
                hist[int(code)]=area
            tiles.append({'x':x,'y':y,'areas':hist})
        total=sum(areas.values())
        if total<=0: raise ValueError('选区内没有已知地类的有效原始像元，不能规划')
        image=_image_from_array(_preview(ds,window,gt,geometry),token)
        w=window[2]; h=window[3]
        extent={'xmin':gt[0],'ymin':gt[3]+h*gt[5],'xmax':gt[0]+w*gt[1],'ymax':gt[3],'spatialReference':4326}
        geom=ogr.CreateGeometryFromJson(json.dumps(geometry)); geom.AssignSpatialReference(_srs(4326)); geom.TransformTo(_srs(6933))
        selected_area=float(geom.GetArea())
        rules=[]
        for rule in RULES:
            eligible=sum(min(capacity_limits(code,rule,areas.get(code,0),policy())) for code in rule['sourceClasses'])
            rules.append({**rule,'targetLabel':class_info(rule['displayClass'])['label'],'availableAreaM2':eligible,'available':eligible>=float(row_areas.max()),'sources':[{**class_info(c),'areaM2':areas.get(c,0),'maxAreaM2':min(capacity_limits(c,rule,areas.get(c,0),policy())),'conversionRatio':policy()['pairRatios'].get(f"{c}>{rule['targetClass']}",0)} for c in rule['sourceClasses']]})
        result={'conversionPolicy':policy(),'profileToken':token,'totalAreaM2':total,'selectionAreaM2':selected_area,'dataCoverage':min(1,total/max(selected_area,1)),'pixelCount':sum(counts.values()),'pixelAreaRangeM2':[float(row_areas.min()),float(row_areas.max())],'areaMethod':'原始分类像元中心落入选区；EPSG:6933 椭球等积面积，未按降采样地类计数','classes':_stats(areas,total),'rules':rules,'imagePath':image,'extent':extent,'tiles':tiles,'window':list(window),'geotransform':list(gt),'constraints':['同一原始像元每轮只能分配一次；新生成地类不能再次充当源地类','共同目标地类累加面积，不重复占地；相同源地类共享原始面积预算','屋顶和铺装为原用途上的改造覆盖层，不把建筑改称林地','默认不转用耕地、湿地、水体、冰雪或拆除建筑；地类匹配不代表工程许可']}
        cache.write_text(json.dumps(result,ensure_ascii=False),encoding='utf-8')
        ds=None
        return result


def public_profile(profile):
    return {k:v for k,v in profile.items() if k not in {'tiles','window','geotransform'}}


def validate_plan(items,profile):
    if not isinstance(items,list) or not items: raise ValueError('请至少选择一项有正面积的规划策略')
    available={int(c['code']):float(c['areaM2']) for c in profile['classes']}
    used={}; keys=set(); selections=[]
    for item in items:
        if not isinstance(item,dict): raise ValueError('策略参数必须为对象')
        rule=RULE_BY_ID.get(str(item.get('id','')))
        if not rule: raise ValueError('未知规划策略')
        source_value=item.get('sourceClass',-1)
        if isinstance(source_value,bool) or not isinstance(source_value,(int,float)) or not math.isfinite(source_value) or int(source_value)!=source_value:
            raise ValueError('源地类代码必须是整数')
        source=int(source_value); area=float(item.get('areaM2',float('nan')))
        if source not in rule['sourceClasses']: raise ValueError(f"{rule['label']} 不支持这个源地类")
        if not math.isfinite(area) or area<=0: raise ValueError('规划面积必须是有限的正数（平方米）')
        if area<profile['pixelAreaRangeM2'][1]: raise ValueError('规划面积小于一个原始像元，请增加面积')
        key=(rule['id'],source)
        if key in keys: raise ValueError('相同策略和源地类不能重复提交')
        keys.add(key)
        limit=remaining_capacity(rule,source,profile,selections)
        if area>limit+0.01:
            raise ValueError(f"{rule['label']}超出有向转换或共享源地类额度：{area:.2f} > {limit:.2f} m²")
        used[source]=used.get(source,0)+area
        if used[source]>available.get(source,0)+0.01:
            raise ValueError(f"{class_info(source)['label']}分配面积超出可用面积：{used[source]:.2f} > {available.get(source,0):.2f} m²")
        selections.append({'id':rule['id'],'label':rule['label'],'sourceClass':source,'targetClass':rule['targetClass'],'displayClass':rule['displayClass'],'areaM2':area,'mode':rule['mode']})
    from .knowledge_store import validate_conditions
    validate_conditions(selections)
    return sorted(selections,key=lambda s:(s['id'],s['sourceClass']))


def constrain_suggestions(items,profile,reserved=None):
    """LLM output is advisory; deterministic land budgets are authoritative."""
    remaining={int(c['code']):float(c['areaM2']) for c in profile['classes']}
    for item in reserved or []:
        source=int(item.get('sourceClass',-1)); area=max(0,float(item.get('areaM2',0)))
        remaining[source]=max(0,remaining.get(source,0)-area)
    result=[]; seen=set(); warnings=[]
    for item in items:
        rule=RULE_BY_ID.get(str(item.get('id','')))
        if not rule or rule['id'] in seen: continue
        sources=[c for c in rule['sourceClasses'] if remaining_capacity(rule,c,profile,list(reserved or [])+result)>=profile['pixelAreaRangeM2'][1]]
        if not sources:
            warnings.append(f"{rule['label']}：没有剩余可用源地类，已剔除")
            continue
        try: requested_source=int(item.get('sourceClass',-1))
        except (ValueError,TypeError): requested_source=-1
        source=requested_source if requested_source in sources else max(sources,key=lambda c:remaining[c])
        if 'areaM2' not in item:
            warnings.append(f"{rule['label']}：模型未返回平方米面积，已剔除")
            continue
        try:
            area=float(item['areaM2'])
        except (ValueError,TypeError): continue
        if not math.isfinite(area) or area<=0: continue
        limit=remaining_capacity(rule,source,profile,list(reserved or [])+result)
        if area>limit: warnings.append(f"{rule['label']}：按剩余源地类面积裁减")
        area=math.floor(min(area,limit))
        if area<profile['pixelAreaRangeM2'][1]: continue
        result.append({'id':rule['id'],'label':rule['label'],'sourceClass':source,'targetClass':rule['targetClass'],'targetLabel':class_info(rule['displayClass'])['label'],'areaM2':area,'reason':str(item.get('reason') or item.get('note') or ''),'note':str(item.get('note') or item.get('reason') or '')})
        remaining[source]-=area; seen.add(rule['id'])
    return result,warnings


def _warp_local(path,bounds,shape,resample,nodata=-9999):
    ds=gdal.Warp('',str(path),format='MEM',dstSRS='EPSG:4326',outputBounds=bounds,width=shape[1],height=shape[0],resampleAlg=resample,outputType=gdal.GDT_Float32,dstNodata=nodata)
    if ds is None: raise RuntimeError('局部栅格对齐失败')
    arr=ds.GetRasterBand(1).ReadAsArray().astype(np.float64)
    arr[np.isclose(arr,nodata)]=np.nan
    ds=None
    return arr


def _model_grid(profile):
    e=profile['extent']; res=MODEL_RES
    west=math.floor(e['xmin']/res)*res; north=math.ceil(e['ymax']/res)*res
    cols=max(1,int(math.ceil((e['xmax']-west)/res-1e-8)))
    rows=max(1,int(math.ceil((north-e['ymin'])/res-1e-8)))
    return (west,north-rows*res,west+cols*res,north),(rows,cols),(west,res,0,north,0,-res)


def build_native_layout(bbox,geometry,items,profile=None):
    """Allocate source-proportional distributed pixels once; aggregate the same pixels
    into model cells, so land-use images, budgets and cooling use one allocation.
    """
    with _LOCK:
        profile=profile or landuse_profile(bbox,geometry)
        selections=validate_plan(items,profile)
        heat_layer=get_layer_definition('lst-realtime-20260720')
        heat_signature=None
        if heat_layer and heat_layer.source_path.is_file():
            stat=heat_layer.source_path.stat()
            heat_signature=[str(heat_layer.source_path),stat.st_size,stat.st_mtime_ns]
        token=_hash([VERSION,profile['profileToken'],selections,heat_signature])
        meta=_cache()/f'garden-plan-{token}.json'
        array_path=_cache()/f'garden-plan-{token}.npz'
        plan_path=_cache()/f'garden-plan-{token}.tif'
        if meta.is_file() and array_path.is_file() and plan_path.is_file():
            with np.load(array_path) as arrays:
                grids={key:arrays[key] for key in arrays.files}
            return json.loads(meta.read_text(encoding='utf-8')),grids
        ds,window,gt,_,bbox,geometry=_open_roi(bbox,geometry)
        bounds,shape,mgt=_model_grid(profile)
        cls_codes=sorted(LAND_COVER_CLASSES)
        class_grid=np.zeros((len(cls_codes),*shape),dtype=np.float64)
        allocation_grid=np.zeros((len(selections),*shape),dtype=np.float64)
        row_areas=_row_areas(gt,window[3])
        heat=_warp_local(heat_layer.source_path,bounds,shape,gdal.GRA_Bilinear) if heat_layer and heat_layer.source_path.is_file() else np.zeros(shape)
        heat[~_region_mask(geometry,shape[1],shape[0],mgt,_srs(4326).ExportToWkt())]=np.nan
        # Every occupied tile receives a source-area-proportional quota; no hot-tile exhaustion.
        tiles=sorted(profile['tiles'],key=lambda t:(t['y'],t['x']))
        source_left={c['code']:c['areaM2'] for c in profile['classes']}
        rng=np.random.default_rng(int(token,16))
        remaining=[s['areaM2'] for s in selections]
        actual=[0.0]*len(selections); pixels=[0]*len(selections)
        out=gdal.GetDriverByName('GTiff').Create(str(plan_path),window[2],window[3],1,gdal.GDT_Byte,options=['TILED=YES','COMPRESS=DEFLATE','SPARSE_OK=YES','BIGTIFF=IF_SAFER'])
        out.SetGeoTransform(gt); out.SetProjection(ds.GetProjection()); out.GetRasterBand(1).SetNoDataValue(0)
        after_areas={int(c['code']):float(c['areaM2']) for c in profile['classes']}
        band=ds.GetRasterBand(1)
        for tile in tiles:
            x=tile['x']; y=tile['y']; h=min(TILE,window[3]-y); w=min(TILE,window[2]-x)
            block=band.ReadAsArray(window[0]+x,window[1]+y,w,h).astype(np.uint8)
            bgt=(gt[0]+x*gt[1],gt[1],0,gt[3]+y*gt[5],0,gt[5])
            valid=_region_mask(geometry,w,h,bgt,ds.GetProjection()) & np.isin(block,cls_codes)
            block[~valid]=0
            weights=np.broadcast_to(row_areas[y:y+h,None],block.shape)
            rr=np.clip(((mgt[3]-(bgt[3]+(np.arange(h)+0.5)*gt[5]))/MODEL_RES).astype(int),0,shape[0]-1)
            cc=np.clip((((bgt[0]+(np.arange(w)+0.5)*gt[1])-mgt[0])/MODEL_RES).astype(int),0,shape[1]-1)
            cells=np.broadcast_to(rr[:,None]*shape[1]+cc[None,:],block.shape)
            for idx,code in enumerate(cls_codes):
                mask=block==code
                if mask.any(): class_grid[idx]+=np.bincount(cells[mask],weights=weights[mask],minlength=shape[0]*shape[1]).reshape(shape)
            planned=block.copy(); occupied=np.zeros(block.shape,dtype=bool)
            for idx,selection in enumerate(selections):
                if remaining[idx]<float(row_areas.min()): continue
                eligible=(block==selection['sourceClass']) & ~occupied
                indices=np.flatnonzero(eligible)
                if not indices.size: continue
                source=selection['sourceClass']
                tile_area=float(weights[block==source].sum())
                quota=min(remaining[idx],remaining[idx]*tile_area/max(source_left[source],tile_area))
                # Spread 60% systematically through a serpentine spatial ordering; 40% seeded random.
                yy,xx=np.unravel_index(indices,block.shape)
                spatial=(yy//16)*(w*16)+(np.where((yy//16)%2==0,xx,w-1-xx))*16+yy%16
                indices=indices[np.argsort(spatial,kind='stable')]
                count=min(len(indices),int(math.ceil(quota/float(row_areas[y:y+h].min()))))
                # Spread 60% systematically through a serpentine spatial ordering; 40% seeded random.
                yy,xx=np.unravel_index(indices,block.shape)
                spatial=(yy//16)*(w*16)+(np.where((yy//16)%2==0,xx,w-1-xx))*16+yy%16
                indices=indices[np.argsort(spatial,kind='stable')]
                count=min(len(indices),int(math.ceil(quota/float(row_areas[y:y+h].min()))))
                uniform_count=int(round(count*0.6))
                positions=np.floor((np.arange(uniform_count)+0.5)*len(indices)/max(uniform_count,1)).astype(int)
                uniform=indices[positions]
                pool=np.setdiff1d(indices,uniform,assume_unique=True)
                random=rng.choice(pool,count-uniform_count,replace=False)
                chosen=np.concatenate((uniform,random))
                cumulative=np.cumsum(weights.flat[chosen])
                chosen=chosen[:int(np.searchsorted(cumulative,quota+1e-8,side='right'))]
                # Fill a residual pixel only if it fits, including at the final tile.
                area=float(weights.flat[chosen].sum())
                extras=np.setdiff1d(pool,random,assume_unique=True)
                if extras.size and area+float(weights.flat[extras[0]])<=quota+1e-8:
                    chosen=np.append(chosen,extras[0]); area=float(weights.flat[chosen].sum())
                take=len(chosen)
                if take==0: continue
                occupied.flat[chosen]=True; planned.flat[chosen]=selection['displayClass']
                actual[idx]+=area; pixels[idx]+=take; remaining[idx]-=area
                allocation_grid[idx]+=np.bincount(cells.flat[chosen],weights=weights.flat[chosen],minlength=shape[0]*shape[1]).reshape(shape)
                source=selection['sourceClass']; target=selection['displayClass']
                after_areas[source]-=area; after_areas[target]=after_areas.get(target,0)+area
            for code in source_left:
                source_left[code]=max(0,source_left[code]-float(weights[block==code].sum()))
            out.GetRasterBand(1).WriteArray(planned,x,y)
        out.FlushCache(); out=None
        if any(r>profile['pixelAreaRangeM2'][1]+0.02 for r in remaining):
            raise RuntimeError('原始像元分配未达到请求面积，请重新统计选区')
        planned_ds=gdal.Open(str(plan_path))
        preview=_preview(planned_ds,(0,0,window[2],window[3]),gt,geometry)
        after_image=_image_from_array(preview,token)
        planned_ds=None
        band=None
        ds=None
        allocations=[{**s,'requestedAreaM2':s['areaM2'],'areaM2':actual[i],'pixelCount':pixels[i],'sourceLabel':class_info(s['sourceClass'])['label'],'targetLabel':class_info(s['displayClass'])['label']} for i,s in enumerate(selections)]
        total=profile['totalAreaM2']
        result={'token':token,'beforeImagePath':profile['imagePath'],'afterImagePath':after_image,'extent':profile['extent'],'totalAreaM2':total,'allocatedAreaM2':sum(actual),'allocations':allocations,'beforeClasses':profile['classes'],'afterClasses':_stats(after_areas,total),'legend':[class_info(c) for c in sorted(set(after_areas)|set(int(c['code']) for c in profile['classes'])) if after_areas.get(c,0)>0 or any(r['code']==c for r in profile['classes'])],'method':'全局按各处源地类面积分配额度；每处约60%空间均匀取样＋40%固定种子随机取样，像元取整有微小误差。相同方案可复现；同一像元不重复分配。这是分散情景布局，并非工程最优解。','areaMethod':profile['areaMethod'],'engineeringNote':'仅为地类和面积约束下的情景布局，未核验产权、荷载、管线、水源及道路安全条件。','modelExtent':{'xmin':bounds[0],'ymin':bounds[1],'xmax':bounds[2],'ymax':bounds[3],'spatialReference':4326}}
        grids={'classes':class_grid,'allocations':allocation_grid,'classCodes':np.array(cls_codes),'bounds':np.array(bounds),'heat':heat}
        np.savez_compressed(array_path,**grids)
        meta.write_text(json.dumps(result,ensure_ascii=False),encoding='utf-8')
        return result,grids

