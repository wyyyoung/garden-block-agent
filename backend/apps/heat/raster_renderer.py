import hashlib
import json
import os
import threading
from pathlib import Path

import numpy as np
from django.conf import settings
from osgeo import gdal, osr
from PIL import Image

from .layer_catalog import RasterLayerDefinition


gdal.UseExceptions()
RENDER_VERSION = "2"
TRANSPARENT_NODATA = -9999.0
WEB_MERCATOR_HALF_WORLD = 20037508.342789244
RASTER_TILE_SIZE = 256
# 与 UTCI 图例一致：蓝、浅绿、黄、橙、深红。
RELATIVE_COLORS = ("#67a9cf", "#d9f0a3", "#fee08b", "#f46d43", "#a50026")

# 大栅格（阴影 / 精细土地利用）统一降到该 WGS84 网格后缓存，供展示与分析共用。
COARSE_GRID_BOUNDS = (115.41, 39.38, 117.51, 41.06)  # xmin, ymin, xmax, ymax
COARSE_GRID_RES = 0.002  # 约 200 米
_COARSE_RESAMPLE = {
    "average": gdal.GRA_Average,
    "mode": gdal.GRA_Mode,
    "nearest": gdal.GRA_NearestNeighbour,
}


def _coarse_cache_root() -> Path:
    root = Path(settings.HEAT_RASTER_CACHE_ROOT) / "fine_exposure"
    root.mkdir(parents=True, exist_ok=True)
    return root


def coarse_cache_path(source: Path, key: str, resample: str, resolution: float = COARSE_GRID_RES) -> Path:
    mtime_ns = source.stat().st_mtime_ns if source.is_file() else 0
    label = f"{resolution:.6f}".rstrip("0").rstrip(".")
    return _coarse_cache_root() / f"{key}_{resample}_{label}_{mtime_ns}.tif"


def ensure_coarse_cache(source: Path, key: str, resample: str, resolution: float = COARSE_GRID_RES) -> Path:
    """Build (once) a coarse WGS84 cache of a huge raster, then return its path.

    average -> 连续值均值（如阴影覆盖比例）；mode -> 众数分类（如土地利用主导类型）；
    nearest -> 原始值最近邻（用于阴影二值展示）。resolution 为输出网格的度。
    """
    if resample not in _COARSE_RESAMPLE:
        raise ValueError(f"不支持的粗缓存重采样方式: {resample}")
    cache_path = coarse_cache_path(source, key, resample, resolution)
    if cache_path.is_file():
        return cache_path

    # A finer cache created by an analysis workflow is an equivalent source for
    # a coarser display cache and avoids reopening very large 1 m rasters.
    cache_source = source
    prefix = f"{key}_{resample}_"
    suffix = f"_{source.stat().st_mtime_ns}.tif"
    matching_caches: list[tuple[float, Path]] = []
    for path in _coarse_cache_root().glob(f"{prefix}*{suffix}"):
        if path == cache_path or path.stat().st_size <= 0:
            continue
        try:
            cached_resolution = float(path.name[len(prefix):-len(suffix)])
        except ValueError:
            continue
        if cached_resolution <= resolution:
            matching_caches.append((cached_resolution, path))
    matching_caches.sort(key=lambda item: item[0], reverse=True)
    if matching_caches:
        cache_source = matching_caches[0][1]

    dataset = gdal.Open(str(cache_source), gdal.GA_ReadOnly)
    if dataset is None:
        raise FileNotFoundError(source)
    try:
        nodata = dataset.GetRasterBand(1).GetNoDataValue()
        options = {
            "format": "GTiff",
            "dstSRS": "EPSG:4326",
            "outputBounds": COARSE_GRID_BOUNDS,
            "xRes": resolution,
            "yRes": resolution,
            "resampleAlg": _COARSE_RESAMPLE[resample],
            "multithread": True,
            "creationOptions": ["COMPRESS=DEFLATE", "TILED=YES"],
        }
        if resample == "average":
            options["outputType"] = gdal.GDT_Float32
            options["dstNodata"] = -9999.0
        elif resample == "mode":
            options["outputType"] = gdal.GDT_Byte
            options["dstNodata"] = 0
        else:
            options["outputType"] = gdal.GDT_Byte
            options["dstNodata"] = 255
        if nodata is not None:
            options["srcNodata"] = nodata

        temporary = cache_path.with_name(f"{cache_path.stem}.{os.getpid()}.tmp.tif")
        warped = gdal.Warp(str(temporary), dataset, **options)
        if warped is None:
            raise RuntimeError("粗分辨率缓存构建失败")
        warped = None
        os.replace(temporary, cache_path)
    finally:
        dataset = None
    return cache_path


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    value = color.lstrip("#")
    return tuple(int(value[index : index + 2], 16) for index in (0, 2, 4))


def raster_cache_token(layer: RasterLayerDefinition, render_mode: str = "absolute") -> str:
    source = layer.source_path
    signature = json.dumps(
        {
            "version": RENDER_VERSION,
            "mtime": source.stat().st_mtime_ns,
            "size": source.stat().st_size,
            "maxImageSize": settings.HEAT_RASTER_MAX_IMAGE_SIZE,
            "breaks": layer.breaks,
            "colors": layer.colors,
            "validRange": layer.valid_range,
            "hideZero": layer.hide_zero,
            "resampling": layer.resampling,
            "minimumImageSize": layer.minimum_image_size,
            "renderMode": render_mode,
        },
        sort_keys=True,
    )
    return hashlib.sha256(signature.encode("utf-8")).hexdigest()[:12]


def _cache_path(layer: RasterLayerDefinition, render_mode: str) -> Path:
    return settings.HEAT_RASTER_CACHE_ROOT / f"{layer.id}-{render_mode}-{raster_cache_token(layer, render_mode)}.png"


def _tile_cache_path(layer: RasterLayerDefinition, zoom: int, column: int, row: int) -> Path:
    return (
        Path(settings.HEAT_RASTER_CACHE_ROOT)
        / "tiles"
        / layer.id
        / raster_cache_token(layer)
        / str(zoom)
        / str(column)
        / f"{row}.png"
    )


def _web_mercator_tile_bounds(zoom: int, column: int, row: int) -> tuple[float, float, float, float]:
    tiles_per_axis = 1 << zoom
    if zoom < 0 or zoom > 22 or column < 0 or row < 0 or column >= tiles_per_axis or row >= tiles_per_axis:
        raise ValueError("无效的栅格瓦片坐标")
    span = WEB_MERCATOR_HALF_WORLD * 2.0 / tiles_per_axis
    xmin = -WEB_MERCATOR_HALF_WORLD + column * span
    xmax = xmin + span
    ymax = WEB_MERCATOR_HALF_WORLD - row * span
    ymin = ymax - span
    return xmin, ymin, xmax, ymax


def render_layer_tile_png(layer: RasterLayerDefinition, zoom: int, column: int, row: int) -> Path:
    """Render one XYZ tile directly from the original raster.

    Shadow tiles therefore retain their native 5 m cells around zoom level 15,
    instead of being drawn from the 200 m whole-city preview cache.
    """
    if not layer.source_path.is_file():
        raise FileNotFoundError(layer.source_path)
    bounds = _web_mercator_tile_bounds(zoom, column, row)
    cache_path = _tile_cache_path(layer, zoom, column, row)
    if cache_path.is_file():
        return cache_path

    dataset = gdal.Open(str(layer.source_path), gdal.GA_ReadOnly)
    if dataset is None:
        raise FileNotFoundError(layer.source_path)
    source_nodata = dataset.GetRasterBand(1).GetNoDataValue()
    options = {
        "format": "MEM",
        "dstSRS": "EPSG:3857",
        "outputBounds": bounds,
        "width": RASTER_TILE_SIZE,
        "height": RASTER_TILE_SIZE,
        "resampleAlg": gdal.GRA_NearestNeighbour if layer.resampling == "nearest" else gdal.GRA_Bilinear,
        "outputType": gdal.GDT_Float32,
        "dstNodata": TRANSPARENT_NODATA,
        "multithread": True,
    }
    if source_nodata is not None:
        options["srcNodata"] = source_nodata

    warped = gdal.Warp("", dataset, **options)
    if warped is None:
        dataset = None
        raise RuntimeError("栅格瓦片生成失败")
    array = warped.GetRasterBand(1).ReadAsArray().astype(np.float32, copy=False)
    valid = np.isfinite(array) & ~np.isclose(array, TRANSPARENT_NODATA)
    if source_nodata is not None:
        valid &= ~np.isclose(array, source_nodata)
    if layer.valid_range:
        valid &= array >= layer.valid_range[0]
        valid &= array <= layer.valid_range[1]
    if layer.hide_zero:
        valid &= array > 0

    class_indexes = np.digitize(array, layer.breaks, right=False)
    palette = np.asarray([_hex_to_rgb(color) for color in layer.colors], dtype=np.uint8)
    rgba = np.zeros((RASTER_TILE_SIZE, RASTER_TILE_SIZE, 4), dtype=np.uint8)
    rgba[valid, :3] = palette[class_indexes[valid]]
    rgba[valid, 3] = 255

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = cache_path.with_name(
        f"{cache_path.stem}.{os.getpid()}.{threading.get_ident()}.tmp.png"
    )
    Image.fromarray(rgba, mode="RGBA").save(temporary_path, format="PNG", optimize=True)
    try:
        os.replace(temporary_path, cache_path)
    except FileNotFoundError:
        # Another request for the same tile may have completed first.
        if not cache_path.is_file():
            raise
    warped = None
    dataset = None
    return cache_path


def _output_size(width: int, height: int, minimum_size: int = 0) -> tuple[int, int]:
    max_size = settings.HEAT_RASTER_MAX_IMAGE_SIZE
    longest_side = max(width, height)
    target_side = min(max_size, max(longest_side, minimum_size))
    scale = target_side / longest_side
    return max(1, round(width * scale)), max(1, round(height * scale))


def _source_valid_values(layer: RasterLayerDefinition) -> np.ndarray:
    dataset = gdal.Open(str(layer.source_path), gdal.GA_ReadOnly)
    band = dataset.GetRasterBand(1)
    array = band.ReadAsArray().astype(np.float64, copy=False)
    nodata = band.GetNoDataValue()
    valid = np.isfinite(array)
    if nodata is not None:
        valid &= ~np.isclose(array, nodata)
    if layer.valid_range:
        valid &= array >= layer.valid_range[0]
        valid &= array <= layer.valid_range[1]
    if layer.hide_zero:
        valid &= array > 0
    values = array[valid]
    dataset = None
    if values.size == 0:
        raise ValueError("栅格中没有可用于相对分级的有效值")
    return values


def relative_classification(layer: RasterLayerDefinition) -> dict:
    values = _source_valid_values(layer)
    mean = float(values.mean())
    standard_deviation = float(values.std())
    if standard_deviation <= 0:
        standard_deviation = 1.0
    breaks = (
        mean - 1.5 * standard_deviation,
        mean - 0.5 * standard_deviation,
        mean + 0.5 * standard_deviation,
        mean + 1.5 * standard_deviation,
    )
    formatted = tuple(f"{value:.1f}" for value in breaks)
    labels = (
        f"低（< {formatted[0]}）",
        f"较低（{formatted[0]}–{formatted[1]}）",
        f"中（{formatted[1]}–{formatted[2]}）",
        f"较高（{formatted[2]}–{formatted[3]}）",
        f"高（≥ {formatted[3]}）",
    )
    return {
        "mean": round(mean, 3),
        "standardDeviation": round(standard_deviation, 3),
        "breaks": breaks,
        "legend": [
            {"label": label, "color": color}
            for label, color in zip(labels, RELATIVE_COLORS, strict=True)
        ],
    }


def render_layer_png(layer: RasterLayerDefinition, render_mode: str = "absolute") -> Path:
    source = layer.source_path
    if not source.is_file():
        raise FileNotFoundError(source)

    if render_mode not in {"absolute", "relative"}:
        raise ValueError("不支持的栅格渲染模式")

    cache_path = _cache_path(layer, render_mode)
    if cache_path.is_file():
        return cache_path

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    # 超大栅格（阴影 / 精细土地利用）先从粗分辨率缓存渲染，避免每次整幅解压
    render_source = source
    if layer.coarse_cache:
        render_source = ensure_coarse_cache(
            source,
            key=layer.id,
            resample="nearest" if layer.id.startswith("shadow-") else "mode",
        )
    dataset = gdal.Open(str(render_source), gdal.GA_ReadOnly)
    output_width, output_height = _output_size(
        dataset.RasterXSize,
        dataset.RasterYSize,
        layer.minimum_image_size,
    )
    source_nodata = dataset.GetRasterBand(1).GetNoDataValue()

    warp_options = {
        "format": "MEM",
        "dstSRS": "EPSG:4326",
        "width": output_width,
        "height": output_height,
        "resampleAlg": (
            gdal.GRA_NearestNeighbour
            if layer.resampling == "nearest"
            else gdal.GRA_Bilinear
        ),
        "outputType": gdal.GDT_Float32,
        "dstNodata": TRANSPARENT_NODATA,
        "multithread": True,
    }
    if source_nodata is not None:
        warp_options["srcNodata"] = source_nodata

    warped = gdal.Warp("", dataset, **warp_options)
    array = warped.GetRasterBand(1).ReadAsArray().astype(np.float32, copy=False)
    valid = np.isfinite(array) & ~np.isclose(array, TRANSPARENT_NODATA)
    if source_nodata is not None:
        valid &= ~np.isclose(array, source_nodata)
    if layer.valid_range:
        valid &= array >= layer.valid_range[0]
        valid &= array <= layer.valid_range[1]
    if layer.hide_zero:
        valid &= array > 0

    if render_mode == "relative":
        classification = relative_classification(layer)
        breaks = classification["breaks"]
        colors = RELATIVE_COLORS
    else:
        breaks = layer.breaks
        colors = layer.colors

    class_indexes = np.digitize(array, breaks, right=False)
    rgba = np.zeros((*array.shape, 4), dtype=np.uint8)
    palette = np.asarray([_hex_to_rgb(color) for color in colors], dtype=np.uint8)
    rgba[valid, :3] = palette[class_indexes[valid]]
    # The map layer already controls opacity. Keeping the PNG itself opaque avoids
    # applying transparency twice and makes classified rasters easier to read.
    rgba[valid, 3] = 255

    temporary_path = cache_path.with_suffix(".tmp.png")
    Image.fromarray(rgba, mode="RGBA").save(temporary_path, format="PNG", optimize=True)
    temporary_path.replace(cache_path)
    warped = None
    dataset = None
    return cache_path


def raster_extent_wgs84(layer: RasterLayerDefinition) -> dict[str, float | int]:
    dataset = gdal.Open(str(layer.source_path), gdal.GA_ReadOnly)
    transform = dataset.GetGeoTransform()
    source_projection = dataset.GetProjection()

    def pixel_to_map(column: int, row: int) -> tuple[float, float]:
        return (
            transform[0] + column * transform[1] + row * transform[2],
            transform[3] + column * transform[4] + row * transform[5],
        )

    corners = [
        pixel_to_map(0, 0),
        pixel_to_map(dataset.RasterXSize, 0),
        pixel_to_map(0, dataset.RasterYSize),
        pixel_to_map(dataset.RasterXSize, dataset.RasterYSize),
    ]

    if source_projection:
        source_srs = osr.SpatialReference()
        source_srs.ImportFromWkt(source_projection)
        target_srs = osr.SpatialReference()
        target_srs.ImportFromEPSG(4326)
        source_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        target_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        coordinate_transform = osr.CoordinateTransformation(source_srs, target_srs)
        corners = [coordinate_transform.TransformPoint(x, y)[:2] for x, y in corners]

    dataset = None
    x_values = [point[0] for point in corners]
    y_values = [point[1] for point in corners]
    return {
        "xmin": min(x_values),
        "ymin": min(y_values),
        "xmax": max(x_values),
        "ymax": max(y_values),
        "spatialReference": 4326,
    }
