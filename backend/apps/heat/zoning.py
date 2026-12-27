"""综合热风险统计与分区（点分析 + 区划意见统计）.

- 点分析：复用“热点中心提取”的科学默认参数，提取高温热点与低温冷点，
  可选做核密度分析（KDE），结果以点要素 + KDE 栅格图返回。
- 区划意见统计（LLM）：精细分析针对单个网格统计热环境/阴影/土地利用指标
  后生成 ≤300 字建议；区划分析对全部区县统计指标后生成逐区县 ~100 字评价。
LLM 使用 OpenAI 兼容 Chat Completions 接口，密钥配置见 backend/.env。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path

import numpy as np
import requests
from django.conf import settings
from django.urls import reverse
from osgeo import gdal
from PIL import Image

from .fine_exposure import FINE_GRID_RES
from .layer_catalog import LAND_COVER_CLASSES, get_layer_definition, layer_image_service_url
from .raster_renderer import COARSE_GRID_BOUNDS, ensure_coarse_cache
from .region_analysis import (
    BEIJING_COUNTY_SHAPEFILE,
    calculate_zonal_statistics,
    resolve_raster_url,
)
from .risk_analysis import extract_peak_points


gdal.UseExceptions()

# ---------------------------------------------------------------------------
# LLM 配置：项目根目录 .env 或系统环境变量
#   LLM_API_KEY=sk-...
#   LLM_BASE_URL=https://ws-*.cn-beijing.maas.aliyuncs.com/compatible-mode/v1
#   LLM_MODEL=qwen3.8-flash
# ---------------------------------------------------------------------------
_ENV_LOADED = False


def _load_env_file() -> None:
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    _ENV_LOADED = True
    candidates = [
        # HOT/.env 是管理端高级分析的主配置，优先于历史 backend/.env。
        Path(settings.PROJECT_DIR) / ".env",
        Path(settings.PROJECT_DIR) / ".env.local",
        Path(settings.BASE_DIR) / ".env",
    ]
    for env_path in candidates:
        if not env_path.is_file():
            continue
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env_file()
# 花园城市与避暑导航共用根目录 .env 中的阿里云 Qwen 配置。
# 密钥只由服务端读取，不进入前端产物。
LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.getenv(
    "LLM_BASE_URL",
    "https://ws-v6a2j2td9n31wnuw.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
).rstrip("/")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen3.8-flash").strip() or "qwen3.8-flash"

THERMAL_VARIABLES = (
    {"id": "lst-realtime-20260720", "label": "近实时地表温度", "unit": "℃"},
    {"id": "utci-all", "label": "UTCI（热舒适）", "unit": "℃"},
    {"id": "heat-risk-2025", "label": "城市热风险", "unit": "指数"},
    {"id": "child-heat-risk-2025", "label": "儿童热风险", "unit": "指数"},
    {"id": "elderly-heat-risk-2025", "label": "老年人热风险", "unit": "指数"},
    {"id": "child-exposure-2025", "label": "儿童热暴露度", "unit": "0-1"},
    {"id": "elderly-exposure-2025", "label": "老人热暴露度", "unit": "0-1"},
)

DISTRICT_PLANNING_TYPES = (
    {"id": "district_thermal_assessment", "label": "区划热环境评估"},
    {"id": "exposure_risk_advice", "label": "热暴露/热风险优化建议"},
)

FINE_PLANNING_TYPES = (
    {"id": "cold_heat_source", "label": "冷热源优化建议"},
    {"id": "land_use_allocation", "label": "土地利用分配建议"},
    {"id": "land_use_layout", "label": "土地利用布局建议"},
)

SHADOW_PERIODS = ("0600", "0800", "1000", "1200", "1400", "1600", "1800")

# 北京市最小外包矩形（WGS84），核密度结果裁剪到该范围内
BEIJING_BOUNDS = {"xmin": 115.417, "ymin": 39.441, "xmax": 117.513, "ymax": 41.059}

# 点分析默认参数（与基础统计“热点中心提取”一致）
POINT_DEFAULTS = {"window_radius": 3, "min_spacing_km": 0.0, "top_k": 5}


def _layer_url(layer_id: str) -> str:
    layer = get_layer_definition(layer_id)
    if layer is None:
        raise FileNotFoundError(f"图层不存在: {layer_id}")
    remote_url = layer_image_service_url(layer)
    # 仅阴影计算已迁移到 ImageServer；其他图层发布服务暂只影响地图显示。
    if layer.id.startswith("shadow-") and remote_url:
        return remote_url
    if not layer.source_path.is_file():
        raise FileNotFoundError(f"图层不存在: {layer_id}")
    return reverse("heat:layer-source", kwargs={"layer_id": layer_id})


def zoning_config() -> dict:
    thermal = [
        {"id": spec["id"], "label": spec["label"], "unit": spec["unit"], "url": _layer_url(spec["id"])}
        for spec in THERMAL_VARIABLES
    ]
    shadows = [
        {"id": f"shadow-{period}", "label": f"{period[:2]}:{period[2:]}", "url": _layer_url(f"shadow-{period}")}
        for period in SHADOW_PERIODS
    ]
    return {
        "thermalVariables": thermal,
        "shadowPeriods": shadows,
        "finePlanningTypes": FINE_PLANNING_TYPES,
        "districtPlanningTypes": DISTRICT_PLANNING_TYPES,
        "pointDefaults": POINT_DEFAULTS,
        "landUseUrl": _layer_url("land-use-1m"),
    }


def _extract_message_content(data: dict) -> tuple[str, str]:
    try:
        message = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return "", ""
    return str(message.get("content") or "").strip(), str(message.get("reasoning_content") or "").strip()


def _llm_chat(system: str, user: str, max_tokens: int = 1200, temperature: float = 0.6, disable_thinking: bool = False) -> str:
    if not LLM_API_KEY or not LLM_MODEL:
        raise ValueError(
            "未配置 LLM：请在 HOT/.env 设置 LLM_API_KEY，"
            "并设置 LLM_MODEL（可选 LLM_BASE_URL）"
        )

    def _post(body: dict):
        return requests.post(
            f"{LLM_BASE_URL}/chat/completions",
            headers={"Authorization": f"Bearer {LLM_API_KEY}", "Content-Type": "application/json"},
            json=body,
            timeout=180,
        )

    body = {
        "model": LLM_MODEL,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if disable_thinking:
        body["thinking"] = {"type": "disabled"}
    try:
        response = _post(body)
    except requests.exceptions.RequestException as exc:
        raise RuntimeError("处方模型响应超时或连接失败，请稍后重试") from exc
    if response.status_code != 200:
        raise RuntimeError(f"LLM 请求失败（HTTP {response.status_code}）：{response.text[:300]}")
    data = response.json()
    content, reasoning = _extract_message_content(data)
    if content:
        return content

    # HTTP 200 但 content 为空：尝试关闭思考模式重试一次
    body["thinking"] = {"type": "disabled"}
    try:
        response = _post(body)
    except requests.exceptions.RequestException as exc:
        raise RuntimeError(f"LLM 返回空内容且重试失败：{exc}") from exc
    if response.status_code != 200:
        raise RuntimeError(
            f"LLM 返回空内容，关闭思考模式重试失败（HTTP {response.status_code}）：{response.text[:300]}"
        )
    data = response.json()
    content, _ = _extract_message_content(data)
    if not content:
        raise RuntimeError(
            "LLM 返回空内容（HTTP 200，重试后仍为空）。请检查模型名是否正确、账户额度与限流状态。"
            "原始响应：" + json.dumps(data, ensure_ascii=False)[:600]
        )
    return content


def _bbox_mean(url: str, bbox: tuple[float, float, float, float], geometry: dict | None = None) -> float | None:
    """计算 bbox 范围内栅格均值（重投影到 bbox 小网格后取均值）。

    geometry 为 GeoJSON 多边形时，仅统计多边形内像元（精确裁剪）。
    """
    path = resolve_raster_url(url)
    west, south, east, north = bbox
    ds = gdal.Open(str(path), gdal.GA_ReadOnly)
    if ds is None:
        return None
    try:
        warped = gdal.Warp(
            "",
            ds,
            format="MEM",
            dstSRS="EPSG:4326",
            outputBounds=(west, south, east, north),
            xRes=FINE_GRID_RES,
            yRes=FINE_GRID_RES,
            resampleAlg=gdal.GRA_Average,
            outputType=gdal.GDT_Float32,
            dstNodata=-9999.0,
        )
        if warped is None:
            return None
        try:
            arr = warped.GetRasterBand(1).ReadAsArray().astype("float64")
            if geometry is not None:
                from .region_analysis import polygon_mask_for_grid
                mask = polygon_mask_for_grid(geometry, arr.shape[1], arr.shape[0], warped.GetGeoTransform())
                arr[~mask] = np.nan
        finally:
            warped = None
        values = arr[(arr != -9999.0) & np.isfinite(arr)]
        return float(values.mean()) if values.size else None
    finally:
        ds = None


def _count_patches(mask: np.ndarray) -> int:
    """4-连通斑块计数（纯 numpy 洪泛，避免 scipy DLL 依赖）。"""
    rows, cols = mask.shape
    visited = np.zeros_like(mask, dtype=bool)
    count = 0
    stack: list[tuple[int, int]] = []
    for r in range(rows):
        for c in range(cols):
            if not mask[r, c] or visited[r, c]:
                continue
            count += 1
            stack.append((r, c))
            visited[r, c] = True
            while stack:
                cr, cc = stack.pop()
                for dr, dc in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nr, nc = cr + dr, cc + dc
                    if 0 <= nr < rows and 0 <= nc < cols and mask[nr, nc] and not visited[nr, nc]:
                        visited[nr, nc] = True
                        stack.append((nr, nc))
    return count


def _land_use_stats(bbox: tuple[float, float, float, float], geometry: dict | None = None) -> dict:
    """基于 1 米精细地类（55 米缓存）统计：类型比例、香农熵、斑块密度。"""
    land_layer = get_layer_definition("land-use-1m")
    if land_layer is None or not land_layer.source_path.is_file():
        raise FileNotFoundError("精细土地利用图层不存在")
    cache_path = ensure_coarse_cache(land_layer.source_path, "land-use-1m", "mode", FINE_GRID_RES)
    ds = gdal.Open(str(cache_path), gdal.GA_ReadOnly)
    if ds is None:
        raise RuntimeError("无法打开土地利用粗缓存")
    try:
        transform = ds.GetGeoTransform()
        cols, rows = ds.RasterXSize, ds.RasterYSize
        inv = gdal.InvGeoTransform(transform)
        west, south, east, north = bbox
        x0, y0 = gdal.ApplyGeoTransform(inv, west, north)
        x1, y1 = gdal.ApplyGeoTransform(inv, east, south)
        col_min = max(0, int(math.floor(min(x0, x1))))
        col_max = min(cols, int(math.ceil(max(x0, x1))))
        row_min = max(0, int(math.floor(min(y0, y1))))
        row_max = min(rows, int(math.ceil(max(y0, y1))))
        if col_min >= col_max or row_min >= row_max:
            return {"proportions": {}, "shannonEntropy": 0.0, "patchDensityPerKm2": 0.0, "patchCount": 0, "totalAreaM2": 0.0}
        band = ds.GetRasterBand(1)
        arr = band.ReadAsArray(col_min, row_min, col_max - col_min, row_max - row_min).astype("int16")
        if geometry is not None:
            from .region_analysis import polygon_mask_for_grid
            window_transform = (
                transform[0] + col_min * transform[1],
                transform[1],
                transform[2],
                transform[3] + row_min * transform[5],
                transform[4],
                transform[5],
            )
            mask = polygon_mask_for_grid(geometry, arr.shape[1], arr.shape[0], window_transform)
            arr[~mask] = 0
    finally:
        ds = None

    cell_area_m2 = abs(transform[1]) * 111320.0 * abs(transform[5]) * 111320.0
    total_cells = int((arr > 0).sum())
    total_area_m2 = total_cells * cell_area_m2
    proportions: dict[str, float] = {}
    patch_count = 0
    for value in np.unique(arr):
        if value <= 0:
            continue
        mask = arr == value
        count = int(mask.sum())
        label = LAND_COVER_CLASSES.get(int(value), ("未知", "#888888", 0.55))[0]
        proportions[label] = round(count / total_cells, 4) if total_cells else 0.0
        patch_count += _count_patches(mask)
    shannon = 0.0
    for _, proportion in proportions.items():
        if proportion > 0:
            shannon -= proportion * math.log(proportion)
    # PD = (斑块数量 / 景观总面积) * 10000 * 100（面积单位平方米）
    patch_density = (patch_count / total_area_m2 * 10000.0 * 100.0) if total_area_m2 > 0 else 0.0
    return {
        "proportions": proportions,
        "shannonEntropy": round(shannon, 4),
        "patchCount": patch_count,
        "totalAreaM2": total_area_m2,
        "patchDensityPerKm2": round(patch_density, 4),
    }


def point_analysis_streaming(payload: dict):
    """点分析：高温热点 + 低温冷点（可选核密度）。"""
    try:
        raster_url = str(payload.get("rasterUrl") or _layer_url("heat-risk-2025"))
        analyze_hotspot = bool(payload.get("analyzeHotspot", True))
        analyze_coldspot = bool(payload.get("analyzeColdspot", True))
        run_kde = bool(payload.get("runKde", False))
        kde_cell_m = float(payload.get("kdeCellSizeM", 500))
        kde_radius_m = float(payload.get("kdeRadiusM", 3000))
        window_radius = int(payload.get("windowRadius", POINT_DEFAULTS["window_radius"]))
        min_spacing_km = float(payload.get("minSpacingKm", POINT_DEFAULTS["min_spacing_km"]))
        top_k = int(payload.get("topK", POINT_DEFAULTS["top_k"]))
    except (TypeError, ValueError):
        yield {"stage": "error", "detail": "点分析参数格式错误"}
        return

    yield {"stage": "loading", "progress": 10, "detail": "读取热风险栅格并提取热点"}
    hotspots = {"type": "FeatureCollection", "features": [], "count": 0}
    coldspots = {"type": "FeatureCollection", "features": [], "count": 0}
    if analyze_hotspot:
        hotspots = extract_peak_points([raster_url], window_radius, min_spacing_km, top_k, "peaks")
    if analyze_coldspot:
        coldspots = extract_peak_points([raster_url], window_radius, min_spacing_km, top_k, "valleys")

    result: dict = {
        "hotspots": hotspots,
        "coldspots": coldspots,
        "stats": {"hotCount": hotspots.get("count", 0), "coldCount": coldspots.get("count", 0)},
    }
    yield {
        "stage": "computing",
        "progress": 55,
        "detail": f"热点 {hotspots.get('count', 0)} 个 / 冷点 {coldspots.get('count', 0)} 个",
    }

    if run_kde:
        yield {"stage": "computing", "progress": 70, "detail": "计算核密度栅格"}
        # 热点/冷点互斥：核密度只针对所选类型，热点红系 / 冷点蓝系
        color_mode = "hot" if analyze_hotspot else "cold"
        source_collection = hotspots if analyze_hotspot else coldspots
        points = []
        for feature in source_collection.get("features", []):
            lon, lat = feature["geometry"]["coordinates"]
            points.append((lon, lat))
        if points:
            image_path, extent = _render_kde(points, kde_cell_m, kde_radius_m, color_mode)
            result["kdeImagePath"] = reverse("heat:zoning-image", kwargs={"token": image_path.stem.replace("zoning-kde-", "")})
            result["kdeExtent"] = extent
            result["kdeStats"] = {"cellSizeM": kde_cell_m, "searchRadiusM": kde_radius_m, "mode": color_mode}

    yield {"stage": "done", "progress": 100, "detail": f"点分析完成（热点 {result['stats']['hotCount']} / 冷点 {result['stats']['coldCount']}）", "result": result}


_KDE_PALETTES = {
    "hot": np.asarray(
        [[255, 255, 255], [255, 236, 160], [255, 190, 90], [250, 120, 50], [220, 40, 40], [140, 10, 20]],
        dtype="float64",
    ),
    "cold": np.asarray(
        [[255, 255, 255], [200, 230, 255], [130, 185, 255], [70, 130, 235], [30, 80, 200], [12, 30, 140]],
        dtype="float64",
    ),
}


def _render_kde(points: list[tuple[float, float]], cell_m: float, radius_m: float, color_mode: str = "hot") -> tuple[Path, dict]:
    """核密度渲染：热点红色系 / 冷点蓝色系，并裁剪到北京市外包矩形。"""
    if color_mode not in _KDE_PALETTES:
        color_mode = "hot"
    lons = [p[0] for p in points]
    lats = [p[1] for p in points]
    mid_lat = sum(lats) / len(lats)
    deg_per_m_lon = 1.0 / (111320.0 * math.cos(math.radians(mid_lat)))
    deg_per_m_lat = 1.0 / 111320.0
    radius_deg_lon = radius_m * deg_per_m_lon
    radius_deg_lat = radius_m * deg_per_m_lat
    cell_lon = cell_m * deg_per_m_lon
    cell_lat = cell_m * deg_per_m_lat
    # 初始范围 = 点范围外扩搜索半径，再裁剪到北京市外包矩形
    xmin = max(BEIJING_BOUNDS["xmin"], min(lons) - radius_deg_lon)
    xmax = min(BEIJING_BOUNDS["xmax"], max(lons) + radius_deg_lon)
    ymin = max(BEIJING_BOUNDS["ymin"], min(lats) - radius_deg_lat)
    ymax = min(BEIJING_BOUNDS["ymax"], max(lats) + radius_deg_lat)
    if xmax <= xmin or ymax <= ymin:
        xmin, ymin = BEIJING_BOUNDS["xmin"], BEIJING_BOUNDS["ymin"]
        xmax, ymax = BEIJING_BOUNDS["xmax"], BEIJING_BOUNDS["ymax"]
    cols = max(1, int(math.ceil((xmax - xmin) / cell_lon)))
    rows = max(1, int(math.ceil((ymax - ymin) / cell_lat)))
    density = np.zeros((rows, cols), dtype="float64")
    sigma_lon = radius_deg_lon / 3.0
    sigma_lat = radius_deg_lat / 3.0
    xs = xmin + (np.arange(cols) + 0.5) * cell_lon
    ys = ymin + (np.arange(rows) + 0.5) * cell_lat
    for lon, lat in points:
        gx = np.exp(-((xs - lon) ** 2) / (2 * sigma_lon ** 2))
        gy = np.exp(-((ys - lat) ** 2) / (2 * sigma_lat ** 2))
        density += np.outer(gy, gx)
    if density.max() > 0:
        density = density / density.max()
    token = hashlib.sha256(
        json.dumps({"pts": points, "cell": cell_m, "radius": radius_m, "mode": color_mode}, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    path = Path(settings.HEAT_RASTER_CACHE_ROOT) / f"zoning-kde-{token}.png"
    if not path.is_file():
        palette = _KDE_PALETTES[color_mode]
        positions = np.linspace(0, 1, len(palette))
        rgba = np.zeros((*density.shape, 4), dtype=np.uint8)
        flat = density.ravel()
        for channel in range(3):
            rgba[..., channel] = np.interp(flat, positions, palette[:, channel]).reshape(density.shape).astype(np.uint8)
        rgba[..., 3] = np.where(density > 0, 210, 0).astype(np.uint8)
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.fromarray(rgba, mode="RGBA").save(path.with_suffix(".tmp.png"), format="PNG")
        path.with_suffix(".tmp.png").replace(path)
    extent = {"xmin": xmin, "ymin": ymin, "xmax": xmax, "ymax": ymax, "spatialReference": 4326}
    return path, extent


def fine_analysis_streaming(payload: dict):
    """精细分析：网格参数统计 + LLM 优化建议。"""
    try:
        bbox = [float(v) for v in payload.get("bbox", [])]
        if len(bbox) != 4:
            yield {"stage": "error", "detail": "bbox 必须为 [west, south, east, north]"}
            return
        geometry = payload.get("geometry")
        if geometry is not None and not (isinstance(geometry, dict) and geometry.get("type") in {"Polygon", "MultiPolygon"}):
            yield {"stage": "error", "detail": "geometry 必须是 GeoJSON Polygon / MultiPolygon"}
            return
        region_name = str(payload.get("regionName") or "")
        variable_entries = payload.get("variables") or []
        if not isinstance(variable_entries, list) or not variable_entries:
            yield {"stage": "error", "detail": "请至少选择一个统计参数"}
            return
        shadow_url = str(payload.get("shadowUrl") or "")
        include_land_use = bool(payload.get("includeLandUse", False))
        include_shannon = bool(payload.get("includeShannon", False))
        include_patch_density = bool(payload.get("includePatchDensity", False))
        planning_type = str(payload.get("planningType") or "")
        if planning_type not in {item["id"] for item in FINE_PLANNING_TYPES}:
            yield {"stage": "error", "detail": "无效的规划类型"}
            return
        if planning_type in {"land_use_allocation", "land_use_layout"} and not (include_land_use or include_shannon or include_patch_density):
            yield {"stage": "error", "detail": "选择土地利用相关规划类型前，请先勾选土地利用统计参数"}
            return
    except (TypeError, ValueError):
        yield {"stage": "error", "detail": "精细分析参数格式错误"}
        return

    yield {"stage": "computing", "progress": 20, "detail": f"统计 {len(variable_entries)} 个热环境/阴影参数"}
    stats_lines = []
    for entry in variable_entries:
        url = str(entry.get("url") or "")
        label = str(entry.get("label") or url)
        mean = _bbox_mean(url, tuple(bbox), geometry) if url else None
        stats_lines.append(f"- {label}: {mean:.2f}" if mean is not None else f"- {label}: 无数据")
        yield {"stage": "computing", "progress": 20 + int(25 * (len(stats_lines) / len(variable_entries))), "detail": f"已统计 {len(stats_lines)}/{len(variable_entries)} 个参数"}
    if shadow_url:
        shadow_mean = _bbox_mean(shadow_url, tuple(bbox), geometry)
        stats_lines.append(f"- 阴影覆盖比例: {shadow_mean:.3f}" if shadow_mean is not None else "- 阴影覆盖比例: 无数据")

    land_stats: dict = {}
    if include_land_use or include_shannon or include_patch_density:
        yield {"stage": "computing", "progress": 55, "detail": "统计精细土地利用指标"}
        land_stats = _land_use_stats(tuple(bbox), geometry)
        if include_land_use:
            proportions_text = "、".join(f"{label} {prop*100:.1f}%" for label, prop in land_stats["proportions"].items())
            stats_lines.append(f"- 土地利用类型比例: {proportions_text}")
        if include_shannon:
            stats_lines.append(f"- 土地利用香农熵: {land_stats['shannonEntropy']:.4f}")
        if include_patch_density:
            stats_lines.append(f"- 土地利用斑块密度 PD: {land_stats['patchDensityPerKm2']:.4f}（斑块 {land_stats['patchCount']} 个，总面积 {land_stats['totalAreaM2']:.0f} m²）")

    center_lon = (bbox[0] + bbox[2]) / 2
    center_lat = (bbox[1] + bbox[3]) / 2
    planning_label = next((item["label"] for item in FINE_PLANNING_TYPES if item["id"] == planning_type), planning_type)

    yield {"stage": "llm", "progress": 75, "detail": "正在调用 LLM 生成优化建议"}
    system_prompt = "你是城市热环境与规划领域的专家，回答凝练、具体、可落地，使用中文。"
    region_desc = f"街道：{region_name}，" if region_name else ""
    user_prompt = (
        f"{region_desc}区域中心坐标：({center_lon:.5f}, {center_lat:.5f})\n"
        f"该区域统计参数如下：\n" + "\n".join(stats_lines) + "\n"
        f"请基于以上数据，按规划模式《{planning_label}》给出 300 字以内的凝练优化建议。"
    )
    try:
        suggestion = _llm_chat(system_prompt, user_prompt, max_tokens=700)
    except (RuntimeError, ValueError) as error:
        yield {"stage": "error", "detail": str(error)}
        return

    yield {
        "stage": "done",
        "progress": 100,
        "detail": "精细分析完成",
        "result": {
            "mode": "fine",
            "bbox": bbox,
            "center": [center_lon, center_lat],
            "planningType": planning_type,
            "planningLabel": planning_label,
            "statsLines": stats_lines,
            "landStats": land_stats,
            "suggestion": suggestion,
        },
    }


def district_analysis_streaming(payload: dict):
    """区划分析：全部区县参数统计 + LLM 逐区评价。"""
    try:
        variable_entries = payload.get("variables") or []
        if not isinstance(variable_entries, list) or not variable_entries:
            yield {"stage": "error", "detail": "请至少选择一个统计参数"}
            return
        shadow_url = str(payload.get("shadowUrl") or "")
        planning_type = str(payload.get("planningType") or "")
        if planning_type not in {item["id"] for item in DISTRICT_PLANNING_TYPES}:
            yield {"stage": "error", "detail": "无效的规划模式"}
            return
    except (TypeError, ValueError):
        yield {"stage": "error", "detail": "区划分析参数格式错误"}
        return
    if not BEIJING_COUNTY_SHAPEFILE.is_file():
        yield {"stage": "error", "detail": "区划数据缺失"}
        return

    planning_label = next((item["label"] for item in DISTRICT_PLANNING_TYPES if item["id"] == planning_type), planning_type)
    total_steps = len(variable_entries) + (1 if shadow_url else 0)
    step = 0
    # 阴影使用粗分辨率平均缓存参与区划统计
    shadow_path = None
    if shadow_url:
        try:
            shadow_layer_path = resolve_raster_url(shadow_url)
            shadow_path = ensure_coarse_cache(shadow_layer_path, "shadow-zonal", "average", FINE_GRID_RES)
        except (FileNotFoundError, RuntimeError, ValueError):
            shadow_path = None

    # 按区县汇总：district_stats[name] = ["参数: 值", ...]
    district_stats: dict[str, list[str]] = {}
    for entry in variable_entries:
        step += 1
        url = str(entry.get("url") or "")
        label = str(entry.get("label") or url)
        try:
            raster_path = resolve_raster_url(url)
        except (FileNotFoundError, RuntimeError, ValueError) as error:
            yield {"stage": "error", "detail": str(error)}
            return
        stats = calculate_zonal_statistics(raster_path, BEIJING_COUNTY_SHAPEFILE, "mean")
        for item in stats:
            district_stats.setdefault(str(item["name"]), []).append(f"{label}: {item['value']:.3f}")
        yield {"stage": "computing", "progress": 10 + int(70 * step / max(1, total_steps)), "detail": f"已统计 {step}/{total_steps} 个参数"}
    if shadow_path is not None:
        step += 1
        stats = calculate_zonal_statistics(shadow_path, BEIJING_COUNTY_SHAPEFILE, "mean")
        for item in stats:
            district_stats.setdefault(str(item["name"]), []).append(f"阴影覆盖比例: {item['value']:.3f}")
        yield {"stage": "computing", "progress": 10 + int(70 * step / max(1, total_steps)), "detail": "阴影统计完成"}

    district_names = sorted(district_stats.keys())
    if not district_names:
        yield {"stage": "error", "detail": "未获得任何区县统计结果"}
        return

    yield {"stage": "llm", "progress": 80, "detail": f"调用 LLM 分批生成 {len(district_names)} 个区县评价"}
    system_prompt = "你是城市热环境与规划领域的专家，回答凝练、具体，使用中文。必须覆盖输入列表中的全部区县，一个区县一行，不得遗漏。"
    chunk_size = 8
    evaluations: list[str] = []
    chunk_count = (len(district_names) + chunk_size - 1) // chunk_size
    for chunk_index in range(chunk_count):
        chunk = district_names[chunk_index * chunk_size:(chunk_index + 1) * chunk_size]
        lines = []
        for name in chunk:
            for stat_line in district_stats[name]:
                lines.append(f"{name} | {stat_line}")
        user_prompt = (
            f"以下是北京市 {len(chunk)} 个区县的多项统计参数（格式：区县 | 参数 | 数值）：\n"
            + "\n".join(lines)
            + f"\n请按规划模式《{planning_label}》，对列出的每个区县给出 100 字左右的评价，"
              "严格按区县分行输出，格式：区县：评价；必须覆盖列出的全部区县，一个都不能少。"
        )
        try:
            chunk_text = _llm_chat(system_prompt, user_prompt, max_tokens=2600)
        except (RuntimeError, ValueError) as error:
            yield {"stage": "error", "detail": str(error)}
            return
        evaluations.append(chunk_text.strip())
        yield {"stage": "llm", "progress": 80 + int(15 * (chunk_index + 1) / chunk_count), "detail": f"已完成 {chunk_index + 1}/{chunk_count} 批区县评价"}

    evaluation = "\n\n".join(evaluations)
    yield {
        "stage": "done",
        "progress": 100,
        "detail": f"区划分析完成（{len(district_names)} 个区县）",
        "result": {
            "mode": "district",
            "planningType": planning_type,
            "planningLabel": planning_label,
            "evaluation": evaluation,
            "districtNames": district_names,
            "districtCount": len(district_names),
            "chunkCount": chunk_count,
            "rowCount": sum(len(values) for values in district_stats.values()),
        },
    }
