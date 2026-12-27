import hashlib
import json
import math
import re
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlparse
from urllib.request import Request, urlopen

import numpy as np
import requests
from django.conf import settings
from osgeo import gdal, ogr, osr

from .layer_catalog import get_layer_definition


gdal.UseExceptions()
ogr.UseExceptions()

BEIJING_COUNTY_SHAPEFILE = settings.HEAT_STATIC_DATA_ROOT / "beijing" / "北京市_县.shp"
STREET_DISTRICTS_ROOT = settings.HEAT_STATIC_DATA_ROOT / "32北京"
_street_cache: dict | None = None
_street_cache_key: tuple = ()

REMOTE_CACHE_ROOT = settings.BASE_DIR / "runtime" / "url_cache"
MAX_REMOTE_BYTES = 1024 * 1024 * 1024

QUERY_VARIABLES = (
    {"id": "lst-realtime-20260720", "label": "地表温度", "unit": "℃", "aggregation": "mean"},
    {"id": "utci-all", "label": "UTCI（热舒适）", "unit": "℃", "aggregation": "mean"},
    {"id": "heat-risk-2025", "label": "城市热风险", "unit": "指数", "aggregation": "mean"},
    {"id": "child-heat-risk-2025", "label": "儿童热风险", "unit": "指数", "aggregation": "mean"},
    {"id": "elderly-heat-risk-2025", "label": "老年人热风险", "unit": "指数", "aggregation": "mean"},
    {"id": "child-exposure-2025", "label": "儿童热暴露度", "unit": "0–1 指数", "aggregation": "mean"},
    {"id": "elderly-exposure-2025", "label": "老人热暴露度", "unit": "0–1 指数", "aggregation": "mean"},
    {"id": "population-total-2025", "label": "总人口", "unit": "人", "aggregation": "sum"},
)

POPULATION_BREAKDOWN_VARIABLES = (
    {"id": "population-f-01", "label": "女性 0~1岁", "sex": "female", "age": "01"},
    {"id": "population-f-05", "label": "女性 1~5岁", "sex": "female", "age": "05"},
    {"id": "population-f-80", "label": "女性 80~85岁", "sex": "female", "age": "80"},
    {"id": "population-f-85", "label": "女性 85~90岁", "sex": "female", "age": "85"},
    {"id": "population-f-90", "label": "女性 90岁以上", "sex": "female", "age": "90"},
    {"id": "population-m-01", "label": "男性 0~1岁", "sex": "male", "age": "01"},
    {"id": "population-m-05", "label": "男性 1~5岁", "sex": "male", "age": "05"},
    {"id": "population-m-80", "label": "男性 80~85岁", "sex": "male", "age": "80"},
    {"id": "population-m-85", "label": "男性 85~90岁", "sex": "male", "age": "85"},
    {"id": "population-m-90", "label": "男性 90岁以上", "sex": "male", "age": "90"},
)

_LOCAL_LAYER_URL = re.compile(r"/api/heat/layers/([^/]+)/source\.tif$")
_statistics_cache: dict[tuple, list[dict]] = {}


def beijing_county_geojson() -> dict:
    if not BEIJING_COUNTY_SHAPEFILE.is_file():
        raise FileNotFoundError(BEIJING_COUNTY_SHAPEFILE)

    source = ogr.Open(str(BEIJING_COUNTY_SHAPEFILE))
    layer = source.GetLayer(0)
    source_srs = layer.GetSpatialRef()
    target_srs = osr.SpatialReference()
    target_srs.ImportFromEPSG(4326)
    target_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    if source_srs:
        source_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    transform = (
        osr.CoordinateTransformation(source_srs, target_srs)
        if source_srs and not source_srs.IsSame(target_srs)
        else None
    )

    features = []
    for feature in layer:
        geometry = feature.GetGeometryRef().Clone()
        if transform:
            geometry.Transform(transform)
        features.append(
            {
                "type": "Feature",
                "id": str(feature.GetField("gb")),
                "properties": {
                    "name": feature.GetField("name"),
                    "gb": str(feature.GetField("gb")),
                },
                "geometry": json.loads(geometry.ExportToJson()),
            }
        )
    source = None
    return {"type": "FeatureCollection", "features": features}


def street_district_geojson() -> dict:
    """合并发布 32北京 下各区街道级行政区划（*_Polygon.shp，字段 NAME=街道名）。

    返回 FeatureCollection，properties 含 name（街道名）与 district（所属区）。
    """
    global _street_cache, _street_cache_key
    if not STREET_DISTRICTS_ROOT.is_dir():
        raise FileNotFoundError(STREET_DISTRICTS_ROOT)
    cache_key = tuple(
        (folder.name, folder.stat().st_mtime_ns)
        for folder in sorted(STREET_DISTRICTS_ROOT.iterdir())
        if folder.is_dir() and folder.name not in {"北京市", "北京市全部"}
    )
    if _street_cache is not None and _street_cache_key == cache_key:
        return _street_cache

    features: list[dict] = []
    for folder in sorted(STREET_DISTRICTS_ROOT.iterdir()):
        if not folder.is_dir() or folder.name in {"北京市", "北京市全部"}:
            continue
        shapefiles = sorted(folder.glob("*_Polygon.shp"))
        if not shapefiles:
            continue
        district = folder.name.replace("全部", "")
        source = ogr.Open(str(shapefiles[0]))
        if source is None:
            continue
        layer = source.GetLayer(0)
        name_field = "NAME"
        # These source DBF files contain GB18030 bytes. Some Windows GDAL builds
        # ignore their .cpg and replace Chinese characters during field decoding.
        raw = shapefiles[0].with_suffix('.dbf').read_bytes()
        header_size = int.from_bytes(raw[8:10], 'little')
        record_size = int.from_bytes(raw[10:12], 'little')
        name_size = raw[48]
        names = [raw[header_size + index * record_size + 1:header_size + index * record_size + 1 + name_size].strip().decode('gb18030', errors='replace')
                 for index in range(layer.GetFeatureCount())]
        for index, feature in enumerate(layer):
            name = names[index] if index < len(names) else str(feature.GetField(name_field) or "").strip()
            if not name:
                continue
            geometry = feature.GetGeometryRef()
            if geometry is None:
                continue
            features.append({
                "type": "Feature",
                "id": f"{district}-{name}",
                "properties": {"name": name, "district": district},
                "geometry": json.loads(geometry.ExportToJson()),
            })
        source = None

    result = {"type": "FeatureCollection", "features": features, "count": len(features)}
    _street_cache = result
    _street_cache_key = cache_key
    return result


def polygon_mask_for_grid(
    geometry: dict,
    cols: int,
    rows: int,
    geotransform: tuple,
    target_projection: str | None = None,
) -> np.ndarray:
    """把 GeoJSON 多边形栅格化到 cols×rows 网格，返回布尔掩膜（True=多边形内）。

    用于局部计算按行政区划多边形精确裁剪，而非使用外包矩形。
    """
    import json as _json
    source_geom = ogr.CreateGeometryFromJson(_json.dumps(geometry))
    if source_geom is None:
        raise ValueError("geometry 无法解析为 OGR 几何")
    if target_projection:
        target_srs = osr.SpatialReference()
        target_srs.ImportFromWkt(target_projection)
        target_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        source_srs = osr.SpatialReference()
        source_srs.ImportFromEPSG(4326)
        source_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        source_geom.AssignSpatialReference(source_srs)
        if not source_srs.IsSame(target_srs):
            source_geom.Transform(osr.CoordinateTransformation(source_srs, target_srs))

    driver = ogr.GetDriverByName("Memory")
    data_source = driver.CreateDataSource("")
    layer = data_source.CreateLayer("poly", geom_type=ogr.wkbUnknown)
    feature = ogr.Feature(layer.GetLayerDefn())
    feature.SetGeometry(source_geom)
    layer.CreateFeature(feature)
    feature = None

    mem = gdal.GetDriverByName("MEM").Create("", max(1, cols), max(1, rows), 1, gdal.GDT_Byte)
    mem.SetGeoTransform(geotransform)
    if target_projection:
        mem.SetProjection(target_projection)
    band = mem.GetRasterBand(1)
    band.Fill(0)
    gdal.RasterizeLayer(mem, [1], layer, burn_values=[1], options=["ALL_TOUCHED=FALSE"])
    mask = band.ReadAsArray().astype(bool)
    band = None
    mem = None
    data_source = None
    return mask


def _download_remote_url(url: str) -> Path:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("数据地址仅支持 HTTP/HTTPS URL")

    suffix = Path(unquote(parsed.path)).suffix or ".dat"
    cache_name = f"{hashlib.sha256(url.encode('utf-8')).hexdigest()}{suffix}"
    destination = REMOTE_CACHE_ROOT / cache_name
    if destination.is_file():
        return destination

    REMOTE_CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    request = Request(url, headers={"User-Agent": "BeijingHeatResilience/1.0"})
    temporary = destination.with_suffix(f"{destination.suffix}.tmp")
    total = 0
    with urlopen(request, timeout=60) as response, temporary.open("wb") as output:
        while chunk := response.read(1024 * 1024):
            total += len(chunk)
            if total > MAX_REMOTE_BYTES:
                raise ValueError("远程数据文件超过 1 GB 限制")
            output.write(chunk)
    temporary.replace(destination)
    return destination


def _download_image_service(url: str) -> Path:
    """Export an ImageServer's original pixel values as a cached GeoTIFF.

    The existing zonal-statistics implementation is GDAL-based. ImageServer's
    exportImage operation lets it keep that exact calculation path while the
    source pixels live in GeoScene Enterprise instead of this application's
    staticdata directory.
    """
    # 一个图层可通过 ?renderingRule=ExtractBand 指向多波段服务中的某一波段。
    # REST 操作必须是 /ImageServer/exportImage?renderingRule=...，而不能把
    # /exportImage 拼到查询参数之后。
    parsed = urlparse(url)
    service_url = parsed._replace(query="", fragment="").geturl().rstrip("/")
    service_params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    cache_name = f"{hashlib.sha256(url.rstrip('/').encode('utf-8')).hexdigest()}.tif"
    destination = REMOTE_CACHE_ROOT / cache_name
    if destination.is_file():
        return destination

    try:
        metadata_response = requests.get(
            service_url,
            params={"f": "json"},
            timeout=30,
            verify=settings.GEOSCENE_VERIFY_SSL,
        )
        metadata_response.raise_for_status()
        metadata = metadata_response.json()
    except (requests.RequestException, ValueError) as error:
        raise ValueError(f"无法读取 GeoScene ImageServer 元数据: {error}") from error

    if metadata.get("error"):
        raise ValueError(f"GeoScene ImageServer 返回错误: {metadata['error']}")
    if not metadata.get("allowCopy", False):
        raise ValueError("GeoScene ImageServer 未启用允许导出（allowCopy），无法用于基础统计")

    extent = metadata.get("fullExtent") or metadata.get("extent")
    spatial_reference = (extent or {}).get("spatialReference") or metadata.get("spatialReference") or {}
    wkid = spatial_reference.get("latestWkid") or spatial_reference.get("wkid")
    if not extent or not wkid:
        raise ValueError("GeoScene ImageServer 缺少完整范围或空间参考")

    pixel_x = abs(float(metadata.get("pixelSizeX") or 0))
    pixel_y = abs(float(metadata.get("pixelSizeY") or 0))
    if pixel_x <= 0 or pixel_y <= 0:
        raise ValueError("GeoScene ImageServer 缺少有效像元大小")
    width = max(1, math.ceil((float(extent["xmax"]) - float(extent["xmin"])) / pixel_x))
    height = max(1, math.ceil((float(extent["ymax"]) - float(extent["ymin"])) / pixel_y))
    max_width = int(metadata.get("maxImageWidth") or width)
    max_height = int(metadata.get("maxImageHeight") or height)
    if width > max_width or height > max_height:
        # 分时阴影服务是 5 米多波段栅格，完整范围远大于服务单次导出限制。
        # 统计与规划计算本身会重采样到约 55 米网格，故在此按服务上限等比例导出，
        # 保留原始 0/1 像元含义而避免整景下载失败或产生数 GB 的临时文件。
        scale = min(max_width / width, max_height / height)
        width = max(1, int(width * scale))
        height = max(1, int(height * scale))

    REMOTE_CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    params = {
        **service_params,
        "bbox": f'{extent["xmin"]},{extent["ymin"]},{extent["xmax"]},{extent["ymax"]}',
        "bboxSR": str(wkid),
        "imageSR": str(wkid),
        "size": f"{width},{height}",
        "format": "tiff",
        "interpolation": "RSP_NearestNeighbor",
        "f": "image",
    }
    temporary = destination.with_suffix(".tmp.tif")
    try:
        with requests.get(
            f"{service_url}/exportImage",
            params=params,
            stream=True,
            timeout=120,
            verify=settings.GEOSCENE_VERIFY_SSL,
        ) as response:
            response.raise_for_status()
            total = 0
            with temporary.open("wb") as output:
                for chunk in response.iter_content(1024 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_REMOTE_BYTES:
                        raise ValueError("GeoScene ImageServer 导出数据超过 1 GB 限制")
                    output.write(chunk)
        dataset = gdal.Open(str(temporary), gdal.GA_ReadOnly)
        if dataset is None:
            raise ValueError("GeoScene ImageServer 未返回有效 GeoTIFF")
        dataset = None
        temporary.replace(destination)
    except (requests.RequestException, OSError, ValueError) as error:
        temporary.unlink(missing_ok=True)
        raise ValueError(f"无法导出 GeoScene ImageServer 栅格: {error}") from error
    return destination


def resolve_raster_url(url: str) -> Path:
    parsed = urlparse(url)
    if parsed.path.rstrip("/").endswith("/MapServer"):
        raise ValueError(
            "区划基础统计需要保留原始像元值的 GeoScene ImageServer；"
            "当前 MapServer 仅用于地图渲染，请提供对应的 /ImageServer 服务地址。"
        )
    if parsed.path.rstrip("/").endswith("/ImageServer"):
        return _download_image_service(url)
    match = _LOCAL_LAYER_URL.search(parsed.path)
    if match:
        return resolve_local_raster_url(url)
    return _download_remote_url(url)


def resolve_local_raster_url(url: str) -> Path:
    """Resolve a catalog raster and reject every remote or arbitrary file URL."""
    parsed = urlparse(url)
    match = _LOCAL_LAYER_URL.fullmatch(parsed.path)
    if not match:
        raise ValueError("热分析仅支持项目本地栅格图层")
    layer = get_layer_definition(match.group(1))
    if layer is None or not layer.source_path.is_file():
        raise FileNotFoundError("本地栅格图层不存在")
    return layer.source_path


def resolve_region_url(url: str) -> Path:
    if urlparse(url).path.endswith("/api/heat/regions/beijing-counties.geojson"):
        return resolve_local_region_url(url)
    return _download_remote_url(url)


def resolve_local_region_url(url: str) -> Path:
    """Resolve the bundled Beijing county boundary and reject remote regions."""
    if not urlparse(url).path.endswith("/api/heat/regions/beijing-counties.geojson"):
        raise ValueError("区划统计仅支持项目本地北京市区县边界")
    if not BEIJING_COUNTY_SHAPEFILE.is_file():
        raise FileNotFoundError(BEIJING_COUNTY_SHAPEFILE)
    return BEIJING_COUNTY_SHAPEFILE


def _inverse_transform(transform: tuple[float, ...]) -> tuple[float, ...]:
    inverse = gdal.InvGeoTransform(transform)
    if inverse is None:
        raise ValueError("栅格仿射变换不可逆")
    if len(inverse) == 2 and isinstance(inverse[0], (bool, int)):
        return inverse[1]
    return inverse


def _rounded(value: float) -> float:
    return round(float(value), 4)


def calculate_zonal_statistics(
    raster_path: Path,
    region_path: Path,
    aggregation: str,
) -> list[dict]:
    cache_key = (
        str(raster_path),
        raster_path.stat().st_mtime_ns,
        str(region_path),
        region_path.stat().st_mtime_ns,
        aggregation,
    )
    cached = _statistics_cache.get(cache_key)
    if cached is not None:
        return cached

    raster = gdal.Open(str(raster_path), gdal.GA_ReadOnly)
    if raster is None:
        raise ValueError("无法读取栅格数据")
    band = raster.GetRasterBand(1)
    nodata = band.GetNoDataValue()
    transform = raster.GetGeoTransform()
    inverse = _inverse_transform(transform)
    raster_srs = osr.SpatialReference()
    raster_srs.ImportFromWkt(raster.GetProjection())
    raster_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)

    regions = ogr.Open(str(region_path))
    if regions is None:
        raise ValueError("无法读取区划数据")
    region_layer = regions.GetLayer(0)
    region_srs = region_layer.GetSpatialRef()
    if region_srs:
        region_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    coordinate_transform = (
        osr.CoordinateTransformation(region_srs, raster_srs)
        if region_srs and not region_srs.IsSame(raster_srs)
        else None
    )

    layer_definition = next(
        (item for item in (get_layer_definition(v["id"]) for v in QUERY_VARIABLES) if item and item.source_path == raster_path),
        None,
    )
    results = []
    memory_driver = ogr.GetDriverByName("Memory")
    mask_driver = gdal.GetDriverByName("MEM")

    for index, feature in enumerate(region_layer):
        geometry = feature.GetGeometryRef().Clone()
        if coordinate_transform:
            geometry.Transform(coordinate_transform)

        xmin, xmax, ymin, ymax = geometry.GetEnvelope()
        pixel_corners = [
            gdal.ApplyGeoTransform(inverse, xmin, ymin),
            gdal.ApplyGeoTransform(inverse, xmin, ymax),
            gdal.ApplyGeoTransform(inverse, xmax, ymin),
            gdal.ApplyGeoTransform(inverse, xmax, ymax),
        ]
        xoff = max(0, math.floor(min(point[0] for point in pixel_corners)))
        yoff = max(0, math.floor(min(point[1] for point in pixel_corners)))
        xend = min(raster.RasterXSize, math.ceil(max(point[0] for point in pixel_corners)))
        yend = min(raster.RasterYSize, math.ceil(max(point[1] for point in pixel_corners)))
        width, height = xend - xoff, yend - yoff
        if width <= 0 or height <= 0:
            continue

        values = band.ReadAsArray(xoff, yoff, width, height)
        if values is None:
            continue
        values = values.astype(np.float64, copy=False)

        mask_dataset = mask_driver.Create("", width, height, 1, gdal.GDT_Byte)
        origin_x, origin_y = gdal.ApplyGeoTransform(transform, xoff, yoff)
        mask_dataset.SetGeoTransform((origin_x, transform[1], transform[2], origin_y, transform[4], transform[5]))
        mask_dataset.SetProjection(raster.GetProjection())
        memory_source = memory_driver.CreateDataSource(f"region-{index}")
        memory_layer = memory_source.CreateLayer("region", srs=raster_srs, geom_type=geometry.GetGeometryType())
        memory_feature = ogr.Feature(memory_layer.GetLayerDefn())
        memory_feature.SetGeometry(geometry)
        memory_layer.CreateFeature(memory_feature)
        gdal.RasterizeLayer(mask_dataset, [1], memory_layer, burn_values=[1])
        mask = mask_dataset.GetRasterBand(1).ReadAsArray().astype(bool)

        valid = mask & np.isfinite(values)
        if nodata is not None:
            valid &= ~np.isclose(values, nodata)
        if layer_definition and layer_definition.valid_range:
            valid &= values >= layer_definition.valid_range[0]
            valid &= values <= layer_definition.valid_range[1]
        if layer_definition and layer_definition.hide_zero:
            valid &= values > 0
        selected = values[valid]
        if selected.size == 0:
            continue

        value = selected.sum() if aggregation == "sum" else selected.mean()
        results.append(
            {
                "code": str(feature.GetField("gb")),
                "name": feature.GetField("name"),
                "value": _rounded(value),
                "mean": _rounded(selected.mean()),
                "sum": _rounded(selected.sum()),
                "min": _rounded(selected.min()),
                "max": _rounded(selected.max()),
                "std": _rounded(selected.std()),
                "count": int(selected.size),
            }
        )

        memory_feature = None
        memory_source = None
        mask_dataset = None

    regions = None
    raster = None
    results.sort(key=lambda item: item["value"], reverse=True)
    _statistics_cache[cache_key] = results
    return results


def calculate_population_breakdown(
    raster_urls: list[str],
    region_path: Path,
) -> dict:
    """Compute zonal sums for each population raster URL."""
    grouped: dict[str, list[dict]] = {}
    for url in raster_urls:
        try:
            raster_path = resolve_local_raster_url(url)
        except (FileNotFoundError, ValueError, OSError) as error:
            grouped[url] = []
            continue
        statistics = calculate_zonal_statistics(raster_path, region_path, "sum")
        grouped[url] = statistics
    return grouped
