"""精细人口热暴露评估（fine-scale population heat exposure assessment）.

融合三个用户可选维度（热指标、人口指标、阴影时段）与固定的精细地表覆盖，
在统一的 ~200 米 WGS84 网格上做低计算量加权综合，输出分级栅格图与统计。
所有输入只传 URL（本地图层 URL 或后续 GeoScene Pro 影像服务 URL），
本地 URL 通过 resolve_raster_url 映射回文件，远程 URL 自动下载缓存。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import urlparse

import numpy as np
from django.conf import settings
from django.urls import reverse
from osgeo import gdal
from PIL import Image

from .layer_catalog import LAND_COVER_CLASSES, LAND_COVER_UNKNOWN_WEIGHT, get_layer_definition, layer_image_service_url
from .raster_renderer import (
    COARSE_GRID_BOUNDS,
    COARSE_GRID_RES,
    coarse_cache_path,
    ensure_coarse_cache,
)
from .region_analysis import resolve_raster_url


gdal.UseExceptions()

HEAT_VARIABLES = (
    {
        "id": "utci-all",
        "label": "UTCI（热舒适）",
        "unit": "℃",
        "heat_min": 20.0,
        "heat_max": 50.0,
    },
    {
        "id": "lst-realtime-20260720",
        "label": "近实时地表温度",
        "unit": "℃",
        "heat_min": 25.0,
        "heat_max": 50.0,
    },
)

POPULATION_VARIABLES = (
    {
        "id": "population-total-2025",
        "label": "总人口",
        "unit": "人/格",
        "cap": 1200.0,
        "member_ids": ("population-total-2025",),
    },
    {
        "id": "population-children",
        "label": "儿童人口",
        "unit": "人/格",
        "cap": 150.0,
        "member_ids": ("population-f-01", "population-f-05", "population-m-01", "population-m-05"),
    },
    {
        "id": "population-elderly",
        "label": "老年人口",
        "unit": "人/格",
        "cap": 220.0,
        "member_ids": (
            "population-f-80", "population-f-85", "population-f-90",
            "population-m-80", "population-m-85", "population-m-90",
        ),
    },
)

SHADOW_PERIODS = ("0600", "0800", "1000", "1200", "1400", "1600", "1800")

# 精细热暴露分析网格分辨率（约 55 米；最终结果栅格的分辨率）
FINE_GRID_RES = 0.0005
FINE_GRID_DTYPE = np.float32

# 保留的展示权重（用于接口兼容；实际计算采用下方非线性公式）
WEIGHTS = {"heat": 0.35, "population": 0.35, "shadow": 0.15, "land": 0.15}

# 非线性综合（相对暴露指数）：
#   R = [H · (0.3 + 0.7·P)]^0.85 · (0.6 + 0.4·S) · (0.5 + 0.5·L)
#   E = 100 · min(1, 0.75 · R / R₉₅)
# H 热胁迫 / P 人口 / S 无阴影比例 / L 地表覆盖暴露权重。
# 核心是“热 × 暴露人口”，阴影与地表覆盖仅作适度修正；再按本时段 R 的 95 分位
# 归一化，把前 5% 的高暴露区映射到 60 分，保证任何时段都有可辨识的高暴露区，
# 且不会出现“只有正午才有高暴露”的假象。
FORMULA = "R=[H·(0.3+0.7P)]^0.85·(0.6+0.4S)·(0.5+0.5L)，E=100·min(1, 0.75·R/R₉₅)"

EXPOSURE_BREAKS = (20.0, 40.0, 60.0, 80.0)
EXPOSURE_COLORS = ("#2c7bb6", "#abd9e9", "#ffffbf", "#fdae61", "#d7191c")
EXPOSURE_LABELS = ("很低（<20）", "较低（20–40）", "中（40–60）", "较高（60–80）", "高（≥80）")

_LOCAL_LAYER_URL = re.compile(r"/api/heat/layers/([^/]+)/source\.tif$")


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    value = color.lstrip("#")
    return tuple(int(value[index : index + 2], 16) for index in (0, 2, 4))


def _layer_url(layer_id: str) -> str:
    layer = get_layer_definition(layer_id)
    if layer is None:
        raise FileNotFoundError(f"图层不存在: {layer_id}")
    remote_url = layer_image_service_url(layer)
    # 阴影已完整迁移为 ImageServer。人口的 ImageServer 目前只用于地图显示，
    # 精细热暴露仍读取本地人口 TIFF，确保本次发布不改变计算数据源。
    if layer.id.startswith("shadow-") and remote_url:
        return remote_url
    if not layer.source_path.is_file():
        raise FileNotFoundError(f"图层不存在: {layer_id}")
    return reverse("heat:layer-source", kwargs={"layer_id": layer_id})


def _layer_id_from_url(url: str) -> str | None:
    match = _LOCAL_LAYER_URL.search(urlparse(url).path)
    return match.group(1) if match else None


def fine_exposure_config() -> dict:
    heat_options = [
        {"id": spec["id"], "label": spec["label"], "unit": spec["unit"], "url": _layer_url(spec["id"])}
        for spec in HEAT_VARIABLES
    ]
    population_options = []
    for spec in POPULATION_VARIABLES:
        population_options.append(
            {
                "id": spec["id"],
                "label": spec["label"],
                "unit": spec["unit"],
                "memberUrls": [_layer_url(member_id) for member_id in spec["member_ids"]],
            }
        )
    shadow_options = [
        {"id": f"shadow-{period}", "label": f"{period[:2]}:{period[2:]}", "url": _layer_url(f"shadow-{period}")}
        for period in SHADOW_PERIODS
    ]
    return {
        "heatVariables": heat_options,
        "populationVariables": population_options,
        "shadowPeriods": shadow_options,
        "landUseUrl": _layer_url("land-use-1m"),
        "cellSize": FINE_GRID_RES,
        "weights": WEIGHTS,
        "formula": FORMULA,
        "legend": [
            {"label": label, "color": color}
            for label, color in zip(EXPOSURE_LABELS, EXPOSURE_COLORS, strict=True)
        ],
    }


def _read_grid(path: Path) -> np.ndarray:
    dataset = gdal.Open(str(path), gdal.GA_ReadOnly)
    if dataset is None:
        raise FileNotFoundError(path)
    try:
        band = dataset.GetRasterBand(1)
        nodata = band.GetNoDataValue()
        array = band.ReadAsArray().astype(FINE_GRID_DTYPE, copy=False)
        if nodata is not None:
            array[array == np.float32(nodata)] = np.nan
    finally:
        dataset = None
    return array


def _warp_to_grid(source: Path, resample: int, dst_nodata: float, cache_key: str | None = None) -> np.ndarray:
    """Warp a raster onto the shared analysis grid (FINE_GRID_RES), with an optional disk cache."""
    if cache_key is not None:
        cache_path = coarse_cache_path(source, cache_key, f"grid{resample}", FINE_GRID_RES)
        if cache_path.is_file():
            return _read_grid(cache_path)

    dataset = gdal.Open(str(source), gdal.GA_ReadOnly)
    if dataset is None:
        raise FileNotFoundError(source)
    try:
        nodata = dataset.GetRasterBand(1).GetNoDataValue()
        options = {
            "format": "MEM",
            "dstSRS": "EPSG:4326",
            "outputBounds": COARSE_GRID_BOUNDS,
            "xRes": FINE_GRID_RES,
            "yRes": FINE_GRID_RES,
            "resampleAlg": resample,
            "outputType": gdal.GDT_Float32,
            "dstNodata": dst_nodata,
        }
        if nodata is not None:
            options["srcNodata"] = nodata
        warped = gdal.Warp("", dataset, **options)
        if warped is None:
            raise RuntimeError("栅格重投影失败")
        try:
            array = warped.GetRasterBand(1).ReadAsArray().astype(FINE_GRID_DTYPE, copy=False)
            array[array == np.float32(dst_nodata)] = np.nan
            if cache_key is not None:
                _write_grid_cache(cache_path, array, dst_nodata)
        finally:
            warped = None
        return array
    finally:
        dataset = None


def _write_grid_cache(cache_path: Path, array: np.ndarray, dst_nodata: float) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = cache_path.with_suffix(".tmp.tif")
    driver = gdal.GetDriverByName("GTiff")
    rows, cols = array.shape
    out_ds = driver.Create(
        str(temporary),
        cols,
        rows,
        1,
        gdal.GDT_Float32,
        options=["COMPRESS=DEFLATE", "TILED=YES"],
    )
    try:
        out_ds.SetGeoTransform((COARSE_GRID_BOUNDS[0], FINE_GRID_RES, 0.0, COARSE_GRID_BOUNDS[3], 0.0, -FINE_GRID_RES))
        out_ds.SetProjection('GEOGCS["WGS 84",DATUM["WGS_1984",SPHEROID["WGS 84",6378137,298.257223563]],PRIMEM["Greenwich",0],UNIT["degree",0.0174532925199433]]')
        band = out_ds.GetRasterBand(1)
        band.SetNoDataValue(dst_nodata)
        band.WriteArray(np.where(np.isfinite(array), array, dst_nodata).astype("float32"))
        band.FlushCache()
    finally:
        out_ds = None
    os.replace(temporary, cache_path)


def _exposure_image_path(exposure: np.ndarray, token: str) -> Path:
    path = Path(settings.HEAT_RASTER_CACHE_ROOT) / f"fine-exposure-{token}.png"
    if path.is_file():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    palette = np.asarray([_hex_to_rgb(color) for color in EXPOSURE_COLORS], dtype=np.uint8)
    # 输出图控制在 1600px 内，避免超细网格渲染过慢
    max_side = 1600
    rows, cols = exposure.shape
    if max(rows, cols) > max_side:
        scale = max_side / max(rows, cols)
        from PIL import Image as _Image
        small = _Image.fromarray(exposure.astype(FINE_GRID_DTYPE, copy=False), mode="F").resize(
            (max(1, round(cols * scale)), max(1, round(rows * scale))),
            _Image.Resampling.BILINEAR,
        )
        exposure_small = np.asarray(small, dtype=FINE_GRID_DTYPE)
    else:
        exposure_small = exposure
    rgba = np.zeros((*exposure_small.shape, 4), dtype=np.uint8)
    valid = np.isfinite(exposure_small)
    if valid.any():
        class_indexes = np.digitize(exposure_small[valid], EXPOSURE_BREAKS, right=False)
        rgba[valid, :3] = palette[class_indexes]
    rgba[valid, 3] = 210
    temporary = path.with_suffix(".tmp.png")
    Image.fromarray(rgba, mode="RGBA").save(temporary, format="PNG", optimize=True)
    temporary.replace(path)
    return path


def fine_exposure_streaming(payload: dict):
    """Yield progress dicts, finally a 'done' event with image + stats."""
    heat_id = str(payload.get("heatId") or "")
    heat_url = str(payload.get("heatUrl") or "")
    population_id = str(payload.get("populationId") or "")
    member_urls = payload.get("populationMemberUrls") or []
    shadow_id = str(payload.get("shadowId") or "")
    shadow_url = str(payload.get("shadowUrl") or "")
    land_url = str(payload.get("landUseUrl") or "")
    if not (heat_url and member_urls and shadow_url and land_url):
        yield {"stage": "error", "detail": "heatUrl / populationMemberUrls / shadowUrl / landUseUrl 均必填"}
        return

    heat_spec = next((spec for spec in HEAT_VARIABLES if spec["id"] == heat_id), None)
    population_spec = next((spec for spec in POPULATION_VARIABLES if spec["id"] == population_id), None)
    if heat_spec is None:
        yield {"stage": "error", "detail": "不支持的热指标"}
        return
    if population_spec is None:
        yield {"stage": "error", "detail": "不支持的人口指标"}
        return

    try:
        yield {"stage": "loading", "progress": 5, "detail": "解析数据 URL"}
        heat_path = resolve_raster_url(heat_url)
        shadow_path = resolve_raster_url(shadow_url)
        land_path = resolve_raster_url(land_url)
        member_paths = [resolve_raster_url(url) for url in member_urls]

        yield {"stage": "caching", "progress": 15, "detail": "读取阴影与地表覆盖粗网格缓存"}
        shadow_cache = ensure_coarse_cache(
            shadow_path,
            key=_layer_id_from_url(shadow_url) or shadow_id,
            resample="average",
            resolution=FINE_GRID_RES,
        )
        land_cache = ensure_coarse_cache(
            land_path,
            key=_layer_id_from_url(land_url) or "land-use-1m",
            resample="mode",
            resolution=FINE_GRID_RES,
        )

        yield {"stage": "computing", "progress": 35, "detail": "重采样热指标到分析网格"}
        heat = _warp_to_grid(heat_path, gdal.GRA_Bilinear, -9999.0, cache_key=f"heat-{heat_id}")
        rows, cols = heat.shape

        yield {"stage": "computing", "progress": 50, "detail": f"聚合人口指标（{len(member_paths)} 个图层）"}
        population = np.zeros((rows, cols), dtype=FINE_GRID_DTYPE)
        for index, (member_path, member_url) in enumerate(zip(member_paths, member_urls, strict=True)):
            member_layer_id = _layer_id_from_url(member_url) or f"pop-{hashlib.sha256(member_url.encode('utf-8')).hexdigest()[:12]}"
            member = _warp_to_grid(member_path, gdal.GRA_Sum, -9999.0, cache_key=member_layer_id)
            member[member < 0] = np.nan
            np.nan_to_num(member, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
            np.add(population, member, out=population)
            del member
            yield {
                "stage": "computing",
                "progress": 50 + int(15 * (index + 1) / len(member_paths)),
                "detail": f"已聚合人口图层 {index + 1}/{len(member_paths)}",
            }
        population[population == 0] = np.nan

        yield {"stage": "computing", "progress": 70, "detail": "读取阴影比例与地表覆盖"}
        shadow = _read_grid(shadow_cache)
        land = _read_grid(land_cache)

        yield {"stage": "computing", "progress": 80, "detail": "计算精细综合热暴露指数（非线性综合）"}
        # 1 米地表覆盖的暴露修正权重：建筑/交通等不透水面放大暴露，树木/水体等抑制暴露
        land_weights = np.full(land.shape, LAND_COVER_UNKNOWN_WEIGHT, dtype=FINE_GRID_DTYPE)
        for value, (_, _, weight) in LAND_COVER_CLASSES.items():
            land_weights[land == value] = weight
        land_weights[~np.isfinite(land)] = np.nan

        valid = np.isfinite(heat) & np.isfinite(population) & np.isfinite(shadow) & np.isfinite(land_weights)
        valid_count = int(valid.sum())
        if valid_count == 0:
            yield {"stage": "error", "detail": "所选数据在分析范围内无有效重叠像元"}
            return

        # 在覆盖原始数组前先完成输入统计，避免为布尔索引额外复制整张网格。
        mean_heat = float(np.sum(heat, where=valid, dtype=np.float64) / valid_count)
        mean_population = float(np.sum(population, where=valid, dtype=np.float64) / valid_count)
        mean_shadow = float(np.sum(shadow, where=valid, dtype=np.float64) / valid_count)
        land_values, land_value_counts = np.unique(land[valid], return_counts=True)
        land_counts = {
            LAND_COVER_CLASSES.get(int(value), ("未知", "#888888", 0.55))[0]: int(count)
            for value, count in zip(land_values, land_value_counts, strict=True)
        }
        land_share = sorted(
            ({"label": label, "count": count} for label, count in land_counts.items()),
            key=lambda item: item["count"],
            reverse=True,
        )[:3]
        del land_values, land_value_counts, land

        # 非线性综合保持原公式不变，但使用 float32 原位运算，将峰值内存降到原来的约三分之一。
        np.subtract(heat, np.float32(heat_spec["heat_min"]), out=heat)
        np.divide(heat, np.float32(heat_spec["heat_max"] - heat_spec["heat_min"]), out=heat)
        np.clip(heat, 0.0, 1.0, out=heat)
        np.divide(population, np.float32(population_spec["cap"]), out=population)
        np.clip(population, 0.0, 1.0, out=population)
        np.subtract(np.float32(1.0), shadow, out=shadow)  # 阴影比例越低，太阳暴露越大

        with np.errstate(invalid="ignore"):
            np.multiply(population, np.float32(0.7), out=population)
            np.add(population, np.float32(0.3), out=population)
            np.multiply(heat, population, out=heat)
            np.power(heat, np.float32(0.85), out=heat)
            np.multiply(shadow, np.float32(0.4), out=shadow)
            np.add(shadow, np.float32(0.6), out=shadow)
            np.multiply(heat, shadow, out=heat)
            np.multiply(land_weights, np.float32(0.5), out=land_weights)
            np.add(land_weights, np.float32(0.5), out=land_weights)
            np.multiply(heat, land_weights, out=heat)
        del population, shadow, land_weights

        heat[~valid] = np.nan
        raw_p95 = float(np.nanpercentile(heat, 95))
        if raw_p95 <= 0:
            raw_p95 = 1.0
        np.multiply(heat, np.float32(0.75 / raw_p95), out=heat)
        np.clip(heat, 0.0, 1.0, out=heat)
        np.multiply(heat, np.float32(100.0), out=heat)
        exposure = heat

        stats = {
            "validCells": valid_count,
            "mean": round(float(np.nanmean(exposure)), 2),
            "median": round(float(np.nanmedian(exposure)), 2),
            "p95": round(float(np.nanpercentile(exposure, 95)), 2),
            "min": round(float(np.nanmin(exposure)), 2),
            "max": round(float(np.nanmax(exposure)), 2),
            "meanHeat": round(mean_heat, 2),
            "meanPopulation": round(mean_population, 2),
            "meanShadowFraction": round(mean_shadow, 3),
            "rawP95": round(raw_p95, 5),
            "landCoverShare": land_share,
        }

        yield {"stage": "finalizing", "progress": 90, "detail": "生成分级栅格图"}
        token_source = {
            "heat": heat_id,
            "population": population_id,
            "shadow": shadow_id,
            "heatUrl": heat_url,
            "memberUrls": sorted(member_urls),
            "shadowUrl": shadow_url,
            "landUrl": land_url,
        }
        token = hashlib.sha256(json.dumps(token_source, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        image_path = _exposure_image_path(exposure, token)

        yield {
            "stage": "done",
            "progress": 100,
            "detail": "精细综合热暴露计算完成",
            "result": {
                "imagePath": reverse("heat:fine-exposure-image", kwargs={"token": token}),
                "extent": {
                    "xmin": COARSE_GRID_BOUNDS[0],
                    "ymin": COARSE_GRID_BOUNDS[1],
                    "xmax": COARSE_GRID_BOUNDS[2],
                    "ymax": COARSE_GRID_BOUNDS[3],
                    "spatialReference": 4326,
                },
                "cellSize": FINE_GRID_RES,
                "weights": WEIGHTS,
        "formula": FORMULA,
                "legend": [
                    {"label": label, "color": color}
                    for label, color in zip(EXPOSURE_LABELS, EXPOSURE_COLORS, strict=True)
                ],
                "stats": stats,
                "inputs": {
                    "heatId": heat_id,
                    "populationId": population_id,
                    "shadowId": shadow_id,
                },
            },
        }
    except (FileNotFoundError, RuntimeError, ValueError, OSError) as error:
        yield {"stage": "error", "detail": "operation failed: " + str(error)}


def prebuild_caches() -> None:
    """预构建阴影与精细土地利用的粗分辨率缓存（展示 0.002° + 分析 0.0005°）。"""
    from osgeo import gdal as _gdal

    from .layer_catalog import all_layer_definitions
    from .raster_renderer import COARSE_GRID_RES

    # 展示用缓存（图层管理器渲染）
    for layer in all_layer_definitions():
        if layer.id.startswith("shadow-"):
            print(f"[prebuild] shadow {layer.id} nearest@{COARSE_GRID_RES} ...", flush=True)
            ensure_coarse_cache(layer.source_path, key=layer.id, resample="nearest", resolution=COARSE_GRID_RES)
        elif layer.id == "land-use-1m":
            print(f"[prebuild] land-use-1m mode@{COARSE_GRID_RES} ...", flush=True)
            ensure_coarse_cache(layer.source_path, key=layer.id, resample="mode", resolution=COARSE_GRID_RES)

    # 精细分析用缓存（热暴露计算网格）
    for layer in all_layer_definitions():
        if layer.id.startswith("shadow-"):
            print(f"[prebuild] shadow {layer.id} average@{FINE_GRID_RES} ...", flush=True)
            ensure_coarse_cache(layer.source_path, key=layer.id, resample="average", resolution=FINE_GRID_RES)
        elif layer.id == "land-use-1m":
            print(f"[prebuild] land-use-1m mode@{FINE_GRID_RES} ...", flush=True)
            ensure_coarse_cache(layer.source_path, key=layer.id, resample="mode", resolution=FINE_GRID_RES)

    # 热指标与人口网格（体积小，直接预聚合）
    for spec in HEAT_VARIABLES:
        layer = get_layer_definition(spec["id"])
        if layer is not None:
            print(f"[prebuild] heat {spec['id']}@{FINE_GRID_RES} ...", flush=True)
            _warp_to_grid(layer.source_path, _gdal.GRA_Bilinear, -9999.0, cache_key=f"heat-{spec['id']}")
    for spec in POPULATION_VARIABLES:
        for member_id in spec["member_ids"]:
            layer = get_layer_definition(member_id)
            if layer is not None:
                _warp_to_grid(layer.source_path, _gdal.GRA_Sum, -9999.0, cache_key=member_id)
        print(f"[prebuild] pop {spec['id']}@{FINE_GRID_RES} ...", flush=True)
    print("[prebuild] done", flush=True)
