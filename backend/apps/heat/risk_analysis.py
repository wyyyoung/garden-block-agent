"""Geometry-based risk analysis helpers.

The functions in this module receive raster URLs (so the same code path can
be reused after switching to GeoScene Enterprise image services) and return
plain GeoJSON FeatureCollections. All heavy lifting - polygonising the
binary risk mask, computing zonal stats per polygon, finding local maxima
on the peak search, and computing the topK mean distance - is done here.
The frontend only renders the result and lets the user hover for details.
"""
from __future__ import annotations

import json
import math
from typing import Iterable

import numpy as np
from osgeo import gdal, ogr, osr

from .layer_catalog import get_layer_definition
from .region_analysis import (
    BEIJING_COUNTY_SHAPEFILE,
    _LOCAL_LAYER_URL,
    _inverse_transform,
    _rounded,
    resolve_local_raster_url,
)


gdal.UseExceptions()
ogr.UseExceptions()


def _chaikin_ring(ring, iterations=2):
    """Smooth a closed ring of (x, y) tuples using Chaikin's corner cutting.

    Each iteration replaces every edge (P_i, P_{i+1}) with two new points at
    Q = 0.75*P_i + 0.25*P_{i+1} and R = 0.25*P_i + 0.75*P_{i+1}, which rounds
    off corners and produces a smoother outline.
    """
    if iterations <= 0 or len(ring) < 4:
        return ring
    pts = [(float(p[0]), float(p[1])) for p in ring]
    if pts[0] != pts[-1]:
        pts = pts + [pts[0]]
    for _ in range(iterations):
        new_pts = []
        for i in range(len(pts) - 1):
            p0 = pts[i]
            p1 = pts[i + 1]
            q = (0.75 * p0[0] + 0.25 * p1[0], 0.75 * p0[1] + 0.25 * p1[1])
            r = (0.25 * p0[0] + 0.75 * p1[0], 0.25 * p0[1] + 0.75 * p1[1])
            new_pts.append(q)
            new_pts.append(r)
        new_pts.append(new_pts[0])
        pts = new_pts
    return pts


def _smooth_geometry(geometry, iterations=2):
    """Smooth a projected (multi)polygon's rings using Chaikin corner cutting."""
    if iterations <= 0:
        return geometry
    geom_type = geometry.GetGeometryType()
    if geom_type == ogr.wkbPolygon:
        smoothed = ogr.Geometry(ogr.wkbPolygon)
        for i in range(geometry.GetGeometryCount()):
            ring = geometry.GetGeometryRef(i)
            smooth_points = _chaikin_ring(
                [(ring.GetX(j), ring.GetY(j)) for j in range(ring.GetPointCount())],
                iterations,
            )
            if not smooth_points:
                continue
            linear_ring = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in smooth_points:
                linear_ring.AddPoint(x, y)
            smoothed.AddGeometry(linear_ring)
        return smoothed
    if geom_type == ogr.wkbMultiPolygon:
        smoothed = ogr.Geometry(ogr.wkbMultiPolygon)
        for i in range(geometry.GetGeometryCount()):
            smoothed.AddGeometry(_smooth_geometry(geometry.GetGeometryRef(i), iterations))
        return smoothed
    return geometry


WGS84 = osr.SpatialReference()
WGS84.ImportFromEPSG(4326)
WGS84.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)


_AREA_VALID_RANGES = {
    "heat-risk-2025": (0.0, 100.0),
}


def _layer_for(raster_url: str):
    """Best-effort layer definition lookup so we can reuse valid range info."""
    import re
    match = _LOCAL_LAYER_URL.search(raster_url)
    if not match:
        return None
    return get_layer_definition(match.group(1))


def _to_wgs84(geometry: ogr.Geometry, source_srs: osr.SpatialReference) -> ogr.Geometry:
    if not source_srs or source_srs.IsSame(WGS84):
        return geometry.Clone()
    cloned = geometry.Clone()
    transform = osr.CoordinateTransformation(source_srs, WGS84)
    cloned.Transform(transform)
    return cloned


def _wgs84_centroid(geometry: ogr.Geometry, source_srs: osr.SpatialReference) -> tuple[float, float]:
    centroid = _to_wgs84(geometry, source_srs).Centroid()
    return centroid.GetX(), centroid.GetY()


def _load_county_lookup() -> dict:
    if not BEIJING_COUNTY_SHAPEFILE.is_file():
        return {}
    source = ogr.Open(str(BEIJING_COUNTY_SHAPEFILE))
    layer = source.GetLayer(0)
    srs = layer.GetSpatialRef()
    if srs:
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return {"source": source, "layer": layer, "srs": srs}


def _lookup_district(lon: float, lat: float, lookup: dict) -> str:
    if not lookup:
        return ""
    point = ogr.Geometry(ogr.wkbPoint)
    point.SetPoint_2D(0, lon, lat)
    point.AssignSpatialReference(WGS84)
    if lookup["srs"] and not lookup["srs"].IsSame(WGS84):
        point.Transform(osr.CoordinateTransformation(WGS84, lookup["srs"]))
    layer = lookup["layer"]
    layer.ResetReading()
    layer.SetSpatialFilter(point)
    for feature in layer:
        name = feature.GetField("name")
        if name:
            return str(name)
    return ""


def _bbox_to_pixel(envelope: tuple, inv_transform) -> tuple:
    xmin, xmax, ymin, ymax = envelope
    corners = [
        gdal.ApplyGeoTransform(inv_transform, xmin, ymin),
        gdal.ApplyGeoTransform(inv_transform, xmin, ymax),
        gdal.ApplyGeoTransform(inv_transform, xmax, ymin),
        gdal.ApplyGeoTransform(inv_transform, xmax, ymax),
    ]
    xoff = max(0, math.floor(min(p[0] for p in corners)))
    yoff = max(0, math.floor(min(p[1] for p in corners)))
    xend = max(0, math.ceil(max(p[0] for p in corners)))
    yend = max(0, math.ceil(max(p[1] for p in corners)))
    return xoff, yoff, xend, yend


def _mask_pixels(geometry: ogr.Geometry, raster, band, transform) -> np.ndarray:
    """Return a boolean array marking pixels that fall inside the geometry."""
    inv = _inverse_transform(transform)
    xoff, yoff, xend, yend = _bbox_to_pixel(geometry.GetEnvelope(), inv)
    width = max(0, min(raster.RasterXSize, xend) - xoff)
    height = max(0, min(raster.RasterYSize, yend) - yoff)
    if width <= 0 or height <= 0:
        return None
    mask_driver = gdal.GetDriverByName("MEM")
    mask_dataset = mask_driver.Create("", width, height, 1, gdal.GDT_Byte)
    origin_x, origin_y = gdal.ApplyGeoTransform(transform, xoff, yoff)
    mask_dataset.SetGeoTransform((
        origin_x,
        transform[1],
        transform[2],
        origin_y,
        transform[4],
        transform[5],
    ))
    mask_dataset.SetProjection(raster.GetProjection())
    raster_srs = osr.SpatialReference(raster.GetProjection())
    raster_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    memory_driver = ogr.GetDriverByName("Memory")
    memory_source = memory_driver.CreateDataSource("poly")
    memory_layer = memory_source.CreateLayer("poly", srs=raster_srs, geom_type=geometry.GetGeometryType())
    feature = ogr.Feature(memory_layer.GetLayerDefn())
    feature.SetGeometry(geometry)
    memory_layer.CreateFeature(feature)
    gdal.RasterizeLayer(mask_dataset, [1], memory_layer, burn_values=[1])
    mask = mask_dataset.GetRasterBand(1).ReadAsArray().astype(bool)
    return mask


def _valid_pixels(values: np.ndarray, nodata, layer) -> np.ndarray:
    valid = np.isfinite(values)
    if nodata is not None:
        valid &= ~np.isclose(values, nodata)
    if layer and getattr(layer, "valid_range", None):
        lo, hi = layer.valid_range
        valid &= values >= lo
        valid &= values <= hi
    if layer and getattr(layer, "hide_zero", False):
        valid &= values > 0
    return valid


def extract_risk_polygons(
    raster_url: str,
    threshold: float,
    min_area_km2: float,
) -> dict:
    """Polygonise regions of a raster where values >= threshold.

    Returns a GeoJSON FeatureCollection. Each feature carries the following
    properties: id, areaKm2, district, mean, peak.
    """
    raster_path = resolve_local_raster_url(raster_url)
    raster = gdal.Open(str(raster_path), gdal.GA_ReadOnly)
    if raster is None:
        raise ValueError(f"无法读取栅格数据：{raster_path}")
    band = raster.GetRasterBand(1)
    transform = raster.GetGeoTransform()
    raster_srs = osr.SpatialReference(raster.GetProjection())
    raster_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    nodata = band.GetNoDataValue()
    layer = _layer_for(raster_url)

    values = band.ReadAsArray()
    valid = _valid_pixels(values, nodata, layer)
    mask = (values >= threshold) & valid

    if not mask.any():
        return {"type": "FeatureCollection", "features": [], "count": 0}

    mask_driver = gdal.GetDriverByName("MEM")
    mask_dataset = mask_driver.Create(
        "", raster.RasterXSize, raster.RasterYSize, 1, gdal.GDT_Byte
    )
    mask_dataset.SetGeoTransform(transform)
    mask_dataset.SetProjection(raster.GetProjection())
    mask_band = mask_dataset.GetRasterBand(1)
    # Use 255 for the foreground so GDAL Polygonize can reliably distinguish it
    # without depending on a nodata value being set.
    mask_band.WriteArray(np.where(mask, 255, 0).astype(np.uint8))

    polygon_source = ogr.GetDriverByName("Memory").CreateDataSource("polygons")
    polygon_layer = polygon_source.CreateLayer("polygons", srs=raster_srs, geom_type=ogr.wkbMultiPolygon)
    field = ogr.FieldDefn("DN", ogr.OFTInteger)
    polygon_layer.CreateField(field)
    # Use the raster band as the source (so we can keep the value 255 for the
    # foreground), and pass an explicit mask band so we don't re-use the same
    # band for both input and mask.
    gdal.Polygonize(mask_band, mask_band, polygon_layer, 0, ["8CONNECTED=8"], callback=None)
    polygon_layer.SetAttributeFilter("DN > 0")

    county_lookup = _load_county_lookup()
    features = []
    # transform[1] and transform[5] are pixel sizes in the raster's projected CRS
    # (e.g. metres for UTM). Area from OGR is in the same units, so we divide by
    # 1_000_000 to convert m^2 -> km^2.
    pixel_area_km2 = abs(transform[1] * transform[5]) / 1_000_000.0
    feature_index = 0
    for feature in polygon_layer:
        geometry = feature.GetGeometryRef()
        if geometry is None or geometry.IsEmpty():
            continue
        area_native = geometry.GetArea()
        area_km2 = area_native / 1_000_000.0
        if area_km2 < min_area_km2:
            continue
        mask_pixels = _mask_pixels(geometry, raster, band, transform)
        if mask_pixels is None:
            continue
        xoff, yoff, xend, yend = _bbox_to_pixel(geometry.GetEnvelope(), _inverse_transform(transform))
        width = max(0, min(raster.RasterXSize, xend) - xoff)
        height = max(0, min(raster.RasterYSize, yend) - yoff)
        if width <= 0 or height <= 0:
            continue
        block = band.ReadAsArray(xoff, yoff, width, height)
        if block is None:
            continue
        block = block.astype(np.float64, copy=False)
        selected = block[mask_pixels[: block.shape[0], : block.shape[1]]]
        selected = selected[np.isfinite(selected)]
        if selected.size == 0:
            continue
        peak_value = float(selected.max())
        mean_value = float(selected.mean())
        # Smooth the polygon outline so the 1km raster cell edges do not
        # look blocky. Chaikin corner-cutting runs in the projected CRS so
        # distances are uniform regardless of latitude.
        smoothed_geom = _smooth_geometry(geometry.Clone(), iterations=2)
        wgs_geom = _to_wgs84(smoothed_geom, raster_srs)
        lon, lat = wgs_geom.Centroid().GetX(), wgs_geom.Centroid().GetY()
        district = _lookup_district(lon, lat, county_lookup)
        features.append({
            "type": "Feature",
            "id": feature_index,
            "geometry": json.loads(wgs_geom.ExportToJson()),
            "properties": {
                "id": feature_index,
                "areaKm2": _rounded(area_km2),
                "district": district,
                "mean": _rounded(mean_value),
                "peak": _rounded(peak_value),
                "pixelCount": int(selected.size),
            },
        })
        feature_index += 1

    features.sort(key=lambda item: item["properties"]["peak"], reverse=True)
    # Reassign sequential ids after sorting.
    for index, feature in enumerate(features):
        feature["id"] = index
        feature["properties"]["id"] = index
    return {"type": "FeatureCollection", "features": features, "count": len(features)}


def _haversine_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    r = 6_371_000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = phi2 - phi1
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _local_extrema(values: np.ndarray, valid: np.ndarray, radius: int, mode: str) -> list[tuple[int, int, float]]:
    """Return the (row, col, value) of every local maximum (peaks) or minimum (valleys)."""
    rows, cols = values.shape
    radius = max(1, int(radius))
    candidates: list[tuple[int, int, float]] = []
    find_max = mode != "valleys"
    for row in range(rows):
        for col in range(cols):
            if not valid[row, col]:
                continue
            center_value = values[row, col]
            r0 = max(0, row - radius)
            r1 = min(rows, row + radius + 1)
            c0 = max(0, col - radius)
            c1 = min(cols, col + radius + 1)
            window = values[r0:r1, c0:c1]
            window_valid = valid[r0:r1, c0:c1]
            target = window[window_valid]
            if target.size == 0:
                continue
            if find_max:
                if center_value >= float(target.max()):
                    candidates.append((row, col, center_value))
            else:
                if center_value <= float(target.min()):
                    candidates.append((row, col, center_value))
    return candidates


def _non_maximum_suppression(
    candidates: Iterable[tuple[float, float, float, int, str]],
    min_spacing_m: float,
    mode: str,
    top_k: int,
) -> list:
    """Keep the strongest, spatially distinct extrema in WGS84 coordinates."""
    sorted_candidates = sorted(
        candidates,
        key=lambda item: item[2],
        reverse=mode != "valleys",
    )
    kept: list = []
    for candidate in sorted_candidates:
        lon, lat, value, _peak_index, layer_id = candidate
        too_close = False
        for survivor in kept:
            d = _haversine_m(lon, lat, survivor[0], survivor[1])
            if d < min_spacing_m:
                too_close = True
                break
        if not too_close:
            kept.append((lon, lat, value, layer_id))
            if len(kept) >= max(1, int(top_k)):
                break
    return kept


def extract_peak_points(
    raster_urls: list,
    window_radius: int,
    min_spacing_km: float,
    top_k: int,
    mode: str = "peaks",
) -> dict:
    """Find local maxima (peaks) or minima (valleys) across one or more raster layers.

    `mode` is either "peaks" (default, finds hot spots) or "valleys" (finds
    cool spots). Returns a GeoJSON FeatureCollection where each point carries
    the same set of properties, plus a `role` field ("peak" or "valley") so
    the frontend can colour them differently.
    """
    if not raster_urls:
        return {"type": "FeatureCollection", "features": [], "count": 0}
    min_spacing_m = max(0.0, float(min_spacing_km)) * 1000.0
    candidates: list = []
    layer_lookup: dict = {}
    for raster_url in raster_urls:
        raster_path = resolve_local_raster_url(raster_url)
        dataset = gdal.Open(str(raster_path), gdal.GA_ReadOnly)
        if dataset is None:
            continue
        band = dataset.GetRasterBand(1)
        transform = dataset.GetGeoTransform()
        nodata = band.GetNoDataValue()
        layer = _layer_for(raster_url)
        source_srs = osr.SpatialReference(dataset.GetProjection())
        source_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        to_wgs84 = None if source_srs.IsSame(WGS84) else osr.CoordinateTransformation(source_srs, WGS84)
        values = band.ReadAsArray().astype(np.float64, copy=False)
        valid = _valid_pixels(values, nodata, layer)
        maxima = _local_extrema(values, valid, window_radius, mode)
        for row, col, value in maxima:
            geo_x, geo_y = gdal.ApplyGeoTransform(transform, col + 0.5, row + 0.5)
            point = ogr.Geometry(ogr.wkbPoint)
            point.SetPoint_2D(0, geo_x, geo_y)
            point.AssignSpatialReference(source_srs)
            if to_wgs84 is not None:
                point.Transform(to_wgs84)
            layer_id = (layer.id if layer else raster_url)
            layer_lookup[layer_id] = {
                "id": layer_id,
                "name": layer.name if layer else layer_id,
                "unit": layer.unit if layer else "",
            }
            candidates.append((point.GetX(), point.GetY(), float(value), len(candidates), layer_id))

    if not candidates:
        return {"type": "FeatureCollection", "features": [], "count": 0}

    survivors_wgs = _non_maximum_suppression(candidates, min_spacing_m, mode, top_k)

    features = []
    for index, (lon, lat, value, layer_id) in enumerate(survivors_wgs):
        distances: list[float] = []
        for other_index, other in enumerate(survivors_wgs):
            if other_index == index:
                continue
            distances.append(_haversine_m(lon, lat, other[0], other[1]))
        distances.sort()
        k = max(1, int(top_k))
        nearest = distances[:k] if distances else [0.0]
        meta = layer_lookup.get(layer_id, {"id": layer_id, "name": layer_id, "unit": ""})
        features.append({
            "type": "Feature",
            "id": index,
            "geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": {
                "id": index,
                "role": "peak" if mode != "valleys" else "valley",
                "layerId": meta["id"],
                "layerName": meta["name"],
                "unit": meta["unit"],
                "longitude": _rounded(lon),
                "latitude": _rounded(lat),
                "value": _rounded(value),
                "topKMeanDistanceKm": _rounded(sum(nearest) / len(nearest) / 1000.0),
            },
        })

    if mode == "valleys":
        features.sort(key=lambda item: item["properties"]["value"])
    else:
        features.sort(key=lambda item: item["properties"]["value"], reverse=True)
    for index, feature in enumerate(features):
        feature["id"] = index
        feature["properties"]["id"] = index
    return {"type": "FeatureCollection", "features": features, "count": len(features)}


# --- Risk-level classification for the local heat warning --------------------
# These cut-offs follow the Chinese standard weather-warning colour levels
# (蓝 / 黄 / 橙 / 红). They assume the input layer is normalised to roughly
# 0–100 (e.g. the 城市热风险 index, which is 0–100 by construction).
RISK_LEVEL_THRESHOLDS = (
    ("red",    80.0, 100.0, "红色预警", "Ⅰ级"),
    ("orange", 60.0,  80.0, "橙色预警", "Ⅱ级"),
    ("yellow", 40.0,  60.0, "黄色预警", "Ⅲ级"),
    ("blue",   20.0,  40.0, "蓝色预警", "Ⅳ级"),
    ("gray",    0.0,  20.0, "暂无预警", "—"),
)


def _classify_risk_level(value: float) -> dict:
    for key, lower, upper, name, tier in RISK_LEVEL_THRESHOLDS:
        if lower <= value < upper:
            return {"key": key, "name": name, "tier": tier, "lower": lower, "upper": upper}
    return {"key": "gray", "name": "暂无预警", "tier": "—", "lower": 0.0, "upper": 20.0}


def extract_local_heat_warning(
    raster_url: str,
    longitude: float,
    latitude: float,
    top_k: int,
    window_radius: int,
    weight_current: float = 0.5,
    weight_peaks: float = 0.5,
    idw_power: float = 2.0,
) -> dict:
    """Compute the comprehensive travel heat risk at a virtual location.

    The result combines the raster value at the location with an inverse
    distance weighted (IDW) average of the closest top-K hot peaks. The
    final value is classified into one of the four Chinese standard
    weather-warning colour levels.
    """
    raster_path = resolve_local_raster_url(raster_url)
    dataset = gdal.Open(str(raster_path), gdal.GA_ReadOnly)
    if dataset is None:
        raise ValueError(f"无法读取栅格数据：{raster_path}")
    band = dataset.GetRasterBand(1)
    transform = dataset.GetGeoTransform()
    inv = _inverse_transform(transform)
    raster_srs = osr.SpatialReference(dataset.GetProjection())
    raster_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    nodata = band.GetNoDataValue()
    layer = _layer_for(raster_url)

    values = band.ReadAsArray().astype(np.float64, copy=False)
    valid = _valid_pixels(values, nodata, layer)

    # Project the location into the raster CRS so distances are in metres.
    if not raster_srs.IsSame(WGS84):
        loc_point = ogr.Geometry(ogr.wkbPoint)
        loc_point.SetPoint_2D(0, longitude, latitude)
        loc_point.AssignSpatialReference(WGS84)
        loc_point.Transform(osr.CoordinateTransformation(WGS84, raster_srs))
        loc_x, loc_y = loc_point.GetX(), loc_point.GetY()
    else:
        loc_x, loc_y = longitude, latitude

    # Sample the raster at the location to get the current-location risk.
    # The location is geographic (lon, lat) so we must first project it into
    # the raster CRS, then use the inverse geotransform.
    px, py = gdal.ApplyGeoTransform(inv, loc_x, loc_y)
    ix, iy = int(math.floor(px)), int(math.floor(py))
    if not (0 <= iy < values.shape[0] and 0 <= ix < values.shape[1]) or not valid[iy, ix]:
        raise ValueError("预警位置不在有效栅格范围内")
    current_risk = float(values[iy, ix])

    # Find all peaks and rank them by distance to the location.
    maxima = _local_extrema(values, valid, window_radius, "peaks")
    candidates = []
    for row, col, value in maxima:
        geo_x, geo_y = gdal.ApplyGeoTransform(transform, col + 0.5, row + 0.5)
        dx = geo_x - loc_x
        dy = geo_y - loc_y
        candidates.append({
            "row": row,
            "col": col,
            "longitude": geo_x,
            "latitude": geo_y,
            "value": float(value),
            "distanceMeters": math.sqrt(dx * dx + dy * dy),
        })

    candidates.sort(key=lambda c: c["distanceMeters"])
    top_peaks = candidates[:top_k]

    # Inverse-distance weighted average of the top peaks. Use a small
    # epsilon for distance so an exact-on-top peak does not blow up.
    if top_peaks:
        idw_num = 0.0
        idw_den = 0.0
        for peak in top_peaks:
            d = max(1.0, peak["distanceMeters"])
            w = 1.0 / (d ** idw_power)
            idw_num += peak["value"] * w
            idw_den += w
        idw_weighted = idw_num / idw_den if idw_den > 0 else 0.0
    else:
        idw_weighted = 0.0

    comprehensive = weight_current * current_risk + weight_peaks * idw_weighted
    risk_level = _classify_risk_level(comprehensive)

    # Convert peak candidates back to WGS84 for the response.
    sample_srs = raster_srs
    ct_to_wgs = osr.CoordinateTransformation(sample_srs, WGS84) if not sample_srs.IsSame(WGS84) else None
    response_peaks = []
    for peak in top_peaks:
        point = ogr.Geometry(ogr.wkbPoint)
        point.SetPoint_2D(0, peak["longitude"], peak["latitude"])
        point.AssignSpatialReference(sample_srs)
        if ct_to_wgs is not None:
            point.Transform(ct_to_wgs)
        response_peaks.append({
            "longitude": _rounded(point.GetX()),
            "latitude": _rounded(point.GetY()),
            "value": _rounded(peak["value"]),
            "distanceKm": _rounded(peak["distanceMeters"] / 1000.0),
        })

    return {
        "currentRisk": _rounded(current_risk),
        "idwWeighted": _rounded(idw_weighted),
        "comprehensiveRisk": _rounded(comprehensive),
        "riskLevel": risk_level,
        "weights": {"current": weight_current, "peaks": weight_peaks},
        "peaks": response_peaks,
        "layerId": layer.id if layer else "",
        "layerName": layer.name if layer else "",
        "unit": layer.unit if layer else "",
    }
