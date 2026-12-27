"""Small independent API for the garden street prescription workflow."""
import json
import math
import os
from functools import lru_cache
from pathlib import Path

import requests
from django.conf import settings
from django.http import FileResponse, HttpResponse, JsonResponse
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST
from osgeo import ogr, gdal, osr
import numpy as np

from .amap_services import AmapError, mcp_context, web_context
from .garden_landuse import landuse_profile, public_profile, validate_plan
from .macro_planning import macro_planning_analyze_streaming, macro_planning_config, macro_planning_recommend_llm
from .region_analysis import street_district_geojson
from .layer_catalog import get_layer_definition


def _gcj(lon, lat):
    """WGS84 to GCJ-02 for Chinese basemap display and AMap queries."""
    if not (72.004 <= lon <= 137.8347 and 0.8293 <= lat <= 55.8271):
        return [lon, lat]
    x, y = lon - 105.0, lat - 35.0
    p = math.pi
    dlat = -100 + 2*x + 3*y + .2*y*y + .1*x*y + .2*math.sqrt(abs(x))
    dlat += (20*math.sin(6*x*p) + 20*math.sin(2*x*p))*2/3
    dlat += (20*math.sin(y*p) + 40*math.sin(y/3*p))*2/3
    dlat += (160*math.sin(y/12*p) + 320*math.sin(y*p/30))*2/3
    dlon = 300 + x + 2*y + .1*x*x + .1*x*y + .1*math.sqrt(abs(x))
    dlon += (20*math.sin(6*x*p) + 20*math.sin(2*x*p))*2/3
    dlon += (20*math.sin(x*p) + 40*math.sin(x/3*p))*2/3
    dlon += (150*math.sin(x/12*p) + 300*math.sin(x/30*p))*2/3
    rad = lat/180*p
    magic = 1 - 0.00669342162296594323*math.sin(rad)**2
    sqrt_magic = math.sqrt(magic)
    dlat = dlat*180/((6378245*(1-0.00669342162296594323))/(magic*sqrt_magic)*p)
    dlon = dlon*180/(6378245/sqrt_magic*math.cos(rad)*p)
    return [lon+dlon, lat+dlat]


def _transform_coords(value):
    if len(value) >= 2 and isinstance(value[0], (float, int)):
        return _gcj(value[0], value[1])
    return [_transform_coords(part) for part in value]


def _bounds(value):
    if len(value) >= 2 and isinstance(value[0], (float, int)):
        yield value[0], value[1]
    else:
        for part in value:
            yield from _bounds(part)


@lru_cache(maxsize=1)
def _streets():
    records = []
    grouped = {}
    for feature in street_district_geojson()['features']:
        key = (feature['properties']['district'], feature['properties']['name'])
        grouped.setdefault(key, []).append(feature['geometry'])
    for index, ((district, name), parts) in enumerate(sorted(grouped.items())):
        if len(parts) == 1:
            geometry = parts[0]
        else:
            polygons = []
            for part in parts:
                polygons.extend([part['coordinates']] if part['type'] == 'Polygon' else part['coordinates'])
            geometry = {'type': 'MultiPolygon', 'coordinates': polygons}
        points = list(_bounds(geometry['coordinates']))
        if not points:
            continue
        bbox = [min(p[0] for p in points), min(p[1] for p in points),
                max(p[0] for p in points), max(p[1] for p in points)]
        records.append({'id': str(index), 'name': name,
                        'district': district, 'bbox': bbox,
                        'geometry': geometry,
                        'mapGeometry': {'type': geometry['type'], 'coordinates': _transform_coords(geometry['coordinates'])}})
    return records


def _record(street_id):
    match = next((row for row in _streets() if row['id'] == str(street_id)), None)
    if match is None:
        raise ValueError('街道不存在')
    return match


def _body(request):
    try:
        return json.loads(request.body or b'{}')
    except (ValueError, UnicodeError) as exc:
        raise ValueError('请求 JSON 无效') from exc


def _error(exc, status=400):
    return JsonResponse({'detail': str(exc)}, status=status)


@require_GET
def streets(_request):
    return JsonResponse({'streets': [{k: v for k, v in row.items() if k != 'geometry'} for row in _streets()]}, json_dumps_params={'ensure_ascii': False})


@require_GET
@ensure_csrf_cookie
def client_config(_request):
    return JsonResponse({'jsApiKey': os.getenv('AMAP_JSAPI_KEY', '').strip(),
                         'serviceHost': '/_AMapService'})


@require_POST
def profile(request):
    try:
        row = _record(_body(request).get('streetId'))
        result = public_profile(landuse_profile(row['bbox'], row['geometry']))
        extent = result['extent']
        result['mapBounds'] = [*_gcj(extent['xmin'], extent['ymin']), *_gcj(extent['xmax'], extent['ymax'])]
        result['street'] = {k: row[k] for k in ('id', 'name', 'district')}
        result['modelAvailable'] = result['dataCoverage'] >= 0.6
        if not result['modelAvailable']:
            result['availabilityNote'] = '该街道有效土地利用数据覆盖不足 60%，暂不生成降温处方'
        return JsonResponse(result, json_dumps_params={'ensure_ascii': False})
    except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
        return _error(exc)


@require_POST
def prescription(request):
    try:
        body = _body(request)
        row = _record(body.get('streetId'))
        profile_data = landuse_profile(row['bbox'], row['geometry'])
        if profile_data['dataCoverage'] < 0.6:
            raise ValueError('该街道土地利用数据覆盖不足，不能生成处方')
        interior = ogr.CreateGeometryFromJson(json.dumps(row['geometry'])).PointOnSurface()
        center = _gcj(interior.GetX(), interior.GetY())
        spatial = {'web': None, 'mcp': None, 'errors': []}
        try:
            spatial['web'] = web_context(*center)
        except AmapError as exc:
            spatial['errors'].append(str(exc))
        categories = ['学校', '公园'] if any(r['id'] == 'add_trees' and r['available'] for r in profile_data['rules']) else ['社区服务中心', '公园']
        try:
            spatial['mcp'] = mcp_context(*center, categories)
        except AmapError as exc:
            spatial['errors'].append(str(exc))
        if not spatial['web'] and not spatial['mcp']:
            raise AmapError('高德 Web 服务和 MCP 均不可用，暂不能生成含高德空间依据的处方')
        result = macro_planning_recommend_llm(
            row['bbox'], '/api/heat/layers/shadow-1200/source.tif', [], row['geometry'],
            row['name'], profile_data['profileToken'], spatial,
        )
        result.pop('raw', None)
        result['spatial'] = spatial
        result['street'] = {k: row[k] for k in ('id', 'name', 'district')}
        result['methodNote'] = 'POI 仅表示周边地点；面积依据原始地类，降温为未做现场校准的情景模拟。'
        return JsonResponse(result, json_dumps_params={'ensure_ascii': False})
    except (AmapError, ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
        return _error(exc, 503 if isinstance(exc, AmapError) else 400)


@require_POST
def simulate(request):
    try:
        body = _body(request)
        row = _record(body.get('streetId'))
        profile_data = landuse_profile(row['bbox'], row['geometry'])
        if profile_data['dataCoverage'] < 0.6:
            raise ValueError('该街道土地利用数据覆盖不足，不能模拟')
        selections = validate_plan(body.get('measures'), profile_data)
        payload = {'bbox': row['bbox'], 'geometry': row['geometry'],
                   'measures': selections, 'profileToken': profile_data['profileToken'],
                   'shadowUrl': '/api/heat/layers/shadow-1200/source.tif'}
        events = list(macro_planning_analyze_streaming(payload))
        problem = next((event['detail'] for event in events if event['stage'] == 'error'), None)
        if problem:
            raise ValueError(problem)
        result = next((event['result'] for event in reversed(events) if event.get('result')), None)
        if not result:
            raise RuntimeError('模拟未返回结果')
        plan = result['landusePlan']
        plan['changeOverlay'] = _landuse_change_overlay(plan, profile_data)
        return JsonResponse(result, json_dumps_params={'ensure_ascii': False})
    except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
        return _error(exc)


def _image(path):
    if not path.is_file():
        return _error('结果图片不存在', 404)
    return FileResponse(path.open('rb'), content_type='image/png')


def _landuse_change_overlay(plan, profile):
    from .garden_landuse import _cache, class_info
    from PIL import Image
    root = _cache()
    token = plan['token']
    png = root / f'landuse-change-{token}.png'
    if not png.is_file():
        original = gdal.Open(str(settings.HEAT_STATIC_DATA_ROOT / 'North_Beijing.tif'))
        planned = gdal.Open(str(root / f'garden-plan-{token}.tif'))
        left, top, width, height = profile['window']
        # Compare native categorical pixels before creating the display overview.
        diff = gdal.GetDriverByName('MEM').Create('', width, height, 1, gdal.GDT_Byte)
        for y in range(0, height, 512):
            h = min(512, height-y)
            before = original.GetRasterBand(1).ReadAsArray(left, top+y, width, h)
            after = planned.GetRasterBand(1).ReadAsArray(0, y, width, h)
            changed = (before != after) & (before > 0) & (after > 0)
            diff.GetRasterBand(1).WriteArray(np.where(changed, after, 0).astype(np.uint8), 0, y)
        scale = min(1, 2048 / max(width, height))
        arr = diff.GetRasterBand(1).ReadAsArray(
            buf_xsize=max(1, round(width*scale)), buf_ysize=max(1, round(height*scale)))
        rgba = np.zeros((*arr.shape, 4), dtype=np.uint8)
        for code in np.unique(arr):
            if not code:
                continue
            color = class_info(int(code))['color'].lstrip('#')
            rgba[arr == code] = [int(color[i:i+2], 16) for i in (0, 2, 4)] + [255]
        Image.fromarray(rgba, 'RGBA').save(png)
    e = plan['extent']
    return {'image': f'/api/heat/landuse-change/{token}.png',
            'bounds': [*_gcj(e['xmin'], e['ymin']), *_gcj(e['xmax'], e['ymax'])]}


@require_GET
def landuse_change_image(_request, token):
    if len(token) != 16 or any(c not in '0123456789abcdef' for c in token):
        return _error('图片标识无效')
    return _image(Path(settings.HEAT_RASTER_CACHE_ROOT) / f'landuse-change-{token}.png')


@require_GET
def macro_image(_request, token):
    if not token.replace('-', '').isalnum():
        return _error('图片标识无效')
    root = Path(settings.HEAT_RASTER_CACHE_ROOT)
    for prefix in ('macro-delta-', 'macro-temp-'):
        path = root / f'{prefix}{token}.png'
        if path.is_file():
            return _image(path)
    return _error('结果图片不存在', 404)


@require_GET
def landuse_image(_request, token):
    return _image(Path(settings.HEAT_RASTER_CACHE_ROOT) / f'macro-landuse-{token}.png')


@require_GET
def layer_source(_request, layer_id):
    layer = get_layer_definition(layer_id)
    if not layer or not layer.source_path.is_file():
        return _error('图层不存在', 404)
    return FileResponse(layer.source_path.open('rb'), content_type='image/tiff')


@require_GET
def amap_js_proxy(request, resource):
    """The documented _AMapService proxy; jscode never enters browser code."""
    if not resource.startswith(('v3/', 'v4/', 'v5/')) or '..' in resource:
        return _error('不支持的高德服务路径', 404)
    code = os.getenv('AMAP_JSAPI_SECURITY_KEY', '').strip()
    if not code:
        return _error('未配置高德 JS API 安全密钥', 503)
    host = 'https://webapi.amap.com/' if resource.startswith('v4/map/styles') else 'https://restapi.amap.com/'
    params = {key: values[-1] for key, values in request.GET.lists() if key != 'jscode'}
    params['jscode'] = code
    try:
        upstream = requests.get(host + resource, params=params, timeout=15)
        return HttpResponse(upstream.content, status=upstream.status_code,
                            content_type=upstream.headers.get('content-type', 'application/json'))
    except requests.RequestException:
        return _error('高德 JS API 代理暂不可用', 502)


CLIMATE = {
    'lst-realtime-20260720': ('2026-07-20', '地表温度'),
    'utci-all': ('未标注', '热舒适 UTCI'),
    'heat-risk-2025': ('2025', '热风险'),
}


def _climate_layer(layer_id):
    layer = get_layer_definition(layer_id) if layer_id in CLIMATE else None
    if not layer or not layer.source_path.is_file():
        raise ValueError('气候图层暂无数据')
    return layer


@require_GET
def climate_catalog(_request):
    from .raster_renderer import raster_extent_wgs84
    items = []
    for key, (date, name) in CLIMATE.items():
        try:
            layer = _climate_layer(key)
            e = raster_extent_wgs84(layer)
            sw, ne = _gcj(e['xmin'], e['ymin']), _gcj(e['xmax'], e['ymax'])
            items.append({'id': key, 'name': name, 'date': date, 'unit': layer.unit,
                          'bounds': [*sw, *ne], 'image': f'/api/heat/climate/{key}/image.png',
                          'legend': list(zip(layer.labels, layer.colors))})
        except (ValueError, RuntimeError):
            continue
    return JsonResponse({'layers': items})


@require_GET
def climate_image(_request, layer_id):
    from .raster_renderer import render_layer_png
    try:
        return _image(render_layer_png(_climate_layer(layer_id)))
    except (ValueError, RuntimeError, OSError) as exc:
        return _error(exc, 404)


@require_POST
def climate_query(request):
    try:
        body = _body(request)
        layer = _climate_layer(body.get('layerId'))
        ds = gdal.Open(str(layer.source_path))
        source = osr.SpatialReference()
        source.ImportFromWkt(ds.GetProjection())
        source.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        wgs = osr.SpatialReference()
        wgs.ImportFromEPSG(4326)
        wgs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        transform = osr.CoordinateTransformation(wgs, source)
        band = ds.GetRasterBand(1)
        nodata = band.GetNoDataValue()
        def valid(a):
            mask = np.isfinite(a)
            if nodata is not None:
                mask &= a != nodata
            if layer.valid_range:
                mask &= (a >= layer.valid_range[0]) & (a <= layer.valid_range[1])
            return mask
        if 'point' in body:
            lon, lat = map(float, body['point'])
            # Invert the display coordinate offset by successive approximation.
            x, y = lon, lat
            for _ in range(4):
                gx, gy = _gcj(x, y)
                x += lon-gx
                y += lat-gy
            x, y, _ = transform.TransformPoint(x, y)
            inv = gdal.InvGeoTransform(ds.GetGeoTransform())
            col, row = gdal.ApplyGeoTransform(inv, x, y)
            col, row = math.floor(col), math.floor(row)
            a = band.ReadAsArray(col, row, 1, 1) if 0 <= col < ds.RasterXSize and 0 <= row < ds.RasterYSize else None
        else:
            street = _record(body.get('streetId'))
            geom = ogr.CreateGeometryFromJson(json.dumps(street['geometry']))
            geom.Transform(transform)
            envelope = geom.GetEnvelope()
            inv = gdal.InvGeoTransform(ds.GetGeoTransform())
            corners = [gdal.ApplyGeoTransform(inv, x, y) for x in envelope[:2] for y in envelope[2:]]
            left = max(0, math.floor(min(p[0] for p in corners)))
            top = max(0, math.floor(min(p[1] for p in corners)))
            right = min(ds.RasterXSize, math.ceil(max(p[0] for p in corners)))
            bottom = min(ds.RasterYSize, math.ceil(max(p[1] for p in corners)))
            a = None
            if right > left and bottom > top:
                width, height = right-left, bottom-top
                scale = max(1, math.ceil(max(width, height)/1024))
                w, h = math.ceil(width/scale), math.ceil(height/scale)
                a = band.ReadAsArray(left, top, width, height, buf_xsize=w, buf_ysize=h)
                gt = ds.GetGeoTransform()
                ox, oy = gdal.ApplyGeoTransform(gt, left, top)
                mem = gdal.GetDriverByName('MEM').Create('', w, h, 1, gdal.GDT_Byte)
                mem.SetProjection(ds.GetProjection())
                mem.SetGeoTransform((ox, gt[1]*width/w, gt[2]*height/h, oy, gt[4]*width/w, gt[5]*height/h))
                ogr_ds = ogr.GetDriverByName('Memory').CreateDataSource('')
                lyr = ogr_ds.CreateLayer('selection', source)
                feature = ogr.Feature(lyr.GetLayerDefn())
                feature.SetGeometry(geom)
                lyr.CreateFeature(feature)
                gdal.RasterizeLayer(mem, [1], lyr, burn_values=[1])
                mask = mem.ReadAsArray().astype(bool)
        values = a[valid(a)] if a is not None else np.array([])
        if a is not None and 'point' not in body:
            values = a[valid(a) & mask]
        return JsonResponse({'count': int(values.size), 'mean': float(values.mean()) if values.size else None,
                             'min': float(values.min()) if values.size else None,
                             'max': float(values.max()) if values.size else None})
    except (ValueError, TypeError, KeyError, RuntimeError, OSError) as exc:
        return _error(exc)


@require_POST
def weather_query(request):
    from .amap_services import _web_get
    try:
        body = _body(request)
        if body.get('point'):
            lon, lat = map(float, body['point'])
        elif body.get('streetId'):
            street = _record(body['streetId'])
            interior = ogr.CreateGeometryFromJson(json.dumps(street['geometry'])).PointOnSurface()
            lon, lat = _gcj(interior.GetX(), interior.GetY())
        else:
            lon, lat = 116.405, 39.93
        if not math.isfinite(lon) or not math.isfinite(lat) or not (-180 <= lon <= 180 and -90 <= lat <= 90):
            raise ValueError('查询坐标无效')
        regeo = _web_get('/v3/geocode/regeo', {'location': f'{lon:.6f},{lat:.6f}', 'extensions': 'base'}).get('regeocode', {})
        code = regeo.get('addressComponent', {}).get('adcode')
        if not code:
            raise ValueError('未取得该位置的天气区域')
        live = _web_get('/v3/weather/weatherInfo', {'city': code, 'extensions': 'base'}).get('lives', [])
        forecast = _web_get('/v3/weather/weatherInfo', {'city': code, 'extensions': 'all'}).get('forecasts', [])
        if not live:
            raise ValueError('该区域暂无实况天气')
        return JsonResponse({'live': live[0], 'forecast': forecast[0] if forecast else None,
                             'address': regeo.get('formatted_address', ''), 'point': [lon, lat]})
    except (ValueError, TypeError, KeyError, RuntimeError, OSError) as exc:
        return _error('天气查询暂不可用，请稍后重试' if isinstance(exc, AmapError) else exc, 503)


@require_GET
def knowledge_graph(request):
    from .knowledge_store import bound_graph
    try:
        graph = bound_graph()
        if not graph:
            return JsonResponse({'nodes': [], 'edges': [], 'sources': []})
        result = {key: graph[key] for key in ('name', 'nodes', 'edges', 'sources', 'documents')}
        source_root = Path(settings.HEAT_KNOWLEDGE_ROOT) / '_sources'
        result['documents'] = [
            {**doc, 'available': len(doc['id']) == 64 and all(c in '0123456789abcdef' for c in doc['id'])
             and any((source_root / doc['id'] / ('original.' + ext)).is_file()
                     for ext in ('pdf', 'docx', 'doc', 'txt', 'md', 'json'))}
            for doc in graph['documents']
        ]
        return JsonResponse(result,
                            json_dumps_params={'ensure_ascii': False})
    except (ValueError, OSError) as exc:
        return _error(exc)


@require_GET
def land_highlight(_request, token, code):
    import io
    from PIL import Image
    from .garden_landuse import class_info
    if not token.isalnum() or len(token) > 64:
        return _error('图像标识无效')
    path = Path(settings.HEAT_RASTER_CACHE_ROOT) / f'macro-landuse-{token}.png'
    if not path.is_file():
        return _error('图像不存在', 404)
    try:
        color = class_info(code)['color'].lstrip('#')
        rgb = np.array([int(color[i:i+2], 16) for i in (0, 2, 4)])
        with Image.open(path) as image:
            rgba = np.array(image.convert('RGBA'))
        selected = np.all(rgba[:, :, :3] == rgb, axis=2) & (rgba[:, :, 3] > 0)
        rgba[~selected, 3] = 0
        output = io.BytesIO()
        Image.fromarray(rgba, 'RGBA').save(output, format='PNG')
        return HttpResponse(output.getvalue(), content_type='image/png')
    except (ValueError, KeyError, OSError) as exc:
        return _error(exc)


@require_POST
def knowledge_upload(request):
    from . import knowledge_jobs as jobs
    try:
        upload = request.FILES.get('file')
        if not upload:
            raise ValueError('请选择知识文件')
        return JsonResponse(jobs.submit_file(upload), status=202)
    except (ValueError, OSError) as exc:
        return _error(exc)


@require_GET
def knowledge_job(_request, job_id):
    from . import knowledge_jobs as jobs
    try:
        return JsonResponse(jobs.job_get(job_id))
    except (ValueError, OSError) as exc:
        return _error(exc, 404)


@require_POST
def knowledge_apply(request, job_id):
    from . import knowledge_store as store
    from filelock import FileLock, Timeout
    try:
        # Accept the completed job ID, or the graph ID returned by a JSON import.
        try:
            from . import knowledge_jobs as jobs
            job = jobs.job_get(job_id)
            if job.get('status') != 'done' or not job.get('graphId'):
                raise ValueError('知识提取尚未完成')
            incoming_id = job['graphId']
        except store.KnowledgeError:
            incoming_id = _body(request).get('graphId')
        incoming = store.load(incoming_id)
        with FileLock(str(store.root() / '_merge.lock'), timeout=10):
            current = store.bound_graph()
            if not current:
                store.bind(incoming_id)
            elif current['graphId'] != incoming_id:
                for group in ('documents', 'sources', 'nodes', 'edges', 'rules'):
                    existing = {item['id']: item for item in current[group]}
                    for item in incoming[group]:
                        if item['id'] not in existing:
                            current[group].append(item)
                            existing[item['id']] = item
                        elif group in ('nodes', 'edges'):
                            old = existing[item['id']]
                            old['sourceIds'] = sorted(set(old.get('sourceIds', []) + item.get('sourceIds', [])))
                        elif existing[item['id']] != item:
                            raise ValueError('知识条目标识冲突，请检查来源文件')
                store.save(current['graphId'], current, current['revision'])
        return JsonResponse({'status': 'applied'})
    except (ValueError, OSError, Timeout) as exc:
        return _error(exc)


@require_GET
def knowledge_document(_request, document_id):
    from . import knowledge_store as store
    try:
        graph = store.bound_graph()
        if not graph or not any(d['id'] == document_id for d in graph['documents']):
            return _error('文件不存在', 404)
        if len(document_id) != 64 or any(c not in '0123456789abcdef' for c in document_id):
            return _error('原文件未随图谱提供', 404)
        directory = store.folder('_sources') / document_id
        for extension in ('pdf', 'docx', 'doc', 'txt', 'md', 'json'):
            path = directory / ('original.' + extension)
            if path.is_file():
                return FileResponse(path.open('rb'), as_attachment=True, filename=path.name,
                                    content_type='application/octet-stream')
        return _error('原文件未随图谱提供', 404)
    except (ValueError, OSError) as exc:
        return _error(exc, 404)

