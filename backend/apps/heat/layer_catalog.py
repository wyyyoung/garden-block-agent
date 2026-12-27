from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from django.conf import settings


@dataclass(frozen=True)
class RasterLayerDefinition:
    id: str
    name: str
    group: str
    relative_path: str
    unit: str
    breaks: tuple[float, ...]
    colors: tuple[str, ...]
    labels: tuple[str, ...]
    valid_range: tuple[float, float] | None = None
    hide_zero: bool = False
    description: str = ""
    audiences: tuple[str, ...] = ("admin",)
    indicator_key: str | None = None
    update_frequency: str | None = None
    resampling: str = "bilinear"
    minimum_image_size: int = 0
    coarse_cache: bool = False
    # GeoScene Enterprise MapServer URL. When present, the client renders the
    # published service directly instead of asking Django to render the local TIFF.
    map_service_url: str | None = None
    # Cached MapServer URL. This is for browser display only; never use it as
    # an analysis input because the original pixels cannot be retrieved.
    tile_service_url: str | None = None
    # ImageServer URL for operations that need original numeric pixel values.
    image_service_url: str | None = None
    # 0-based band index when a layer is one time slice of a multi-band service.
    image_service_band: int | None = None

    @property
    def source_path(self) -> Path:
        return settings.HEAT_STATIC_DATA_ROOT / Path(self.relative_path)


def layer_image_service_url(layer: RasterLayerDefinition) -> str | None:
    """Return an ImageServer URL that yields this layer's single source band."""
    if not layer.image_service_url:
        return None
    if layer.image_service_band is None:
        return layer.image_service_url
    rule = json.dumps(
        {"rasterFunction": "ExtractBand", "rasterFunctionArguments": {"BandIDs": [layer.image_service_band]}},
        separators=(",", ":"),
    )
    return f"{layer.image_service_url}?{urlencode({'renderingRule': rule})}"


LST_BREAKS = (20.0, 25.0, 30.0, 35.0, 40.0)
LST_COLORS = ("#315ba7", "#59a6d9", "#8fd17f", "#f2d04f", "#f28e2b", "#c62828")
LST_LABELS = ("< 20", "20–25", "25–30", "30–35", "35–40", "≥ 40")

POP_BREAKS = (5.0, 20.0, 50.0, 100.0)
POP_COLORS = ("#edf8fb", "#b3cde3", "#8c96c6", "#8856a7", "#810f7c")
POP_LABELS = ("0–5", "5–20", "20–50", "50–100", "≥ 100")

SPECIAL_POP_COLORS = ("#f7fcfd", "#e0ecf4", "#bfd3e6", "#9ebcda", "#8c96c6", "#88419d")

RISK_BREAKS = (20.0, 40.0, 60.0, 80.0)
RISK_COLORS = ("#2c7bb6", "#abd9e9", "#ffffbf", "#fdae61", "#d7191c")
RISK_LABELS = ("低（<20）", "较低（20–40）", "中（40–60）", "较高（60–80）", "高（≥80）")

EXPOSURE_BREAKS = (0.2, 0.4, 0.6, 0.8)
EXPOSURE_COLORS = ("#ffffcc", "#c2e699", "#78c679", "#31a354", "#006837")
EXPOSURE_LABELS = ("很低（<0.2）", "较低（0.2–0.4）", "中（0.4–0.6）", "较高（0.6–0.8）", "高（≥0.8）")


CORE_LAYERS = (
    RasterLayerDefinition(
        id="lst-realtime-20260720",
        name="近实时地表温度",
        group="current",
        relative_path="Beijing_MOD11A1_LST_20260720.tif",
        unit="℃",
        breaks=LST_BREAKS,
        colors=LST_COLORS,
        labels=LST_LABELS,
        valid_range=(-60.0, 70.0),
        description="MOD11A1 单日地表温度",
        audiences=("user", "admin"),
        indicator_key="lst-realtime",
        update_frequency="每周更新",
    ),
    RasterLayerDefinition(
        id="utci-all",
        name="UTCI（热舒适）",
        group="current",
        relative_path="utci_all.tif",
        unit="℃",
        breaks=(26.0, 32.0, 38.0, 46.0),
        colors=("#67a9cf", "#d9f0a3", "#fee08b", "#f46d43", "#a50026"),
        labels=("< 26 无热应激", "26–32 中等", "32–38 强", "38–46 很强", "≥ 46 极强"),
        valid_range=(-60.0, 70.0),
        description="综合气温、风速、湿度和平均辐射温度的人体热舒适指标",
        audiences=("user", "admin"),
        indicator_key="utci",
        update_frequency="每周更新",
    ),
    RasterLayerDefinition(
        id="heat-risk-2025",
        name="城市热风险",
        group="risk",
        relative_path="Beijing_Heat_Risk_2025_1km_RiskIndex.tif",
        unit="指数",
        breaks=RISK_BREAKS,
        colors=RISK_COLORS,
        labels=RISK_LABELS,
        valid_range=(0.0, 100.0),
        description="标准化加权后的城市热风险指数",
        audiences=("user", "admin"),
        indicator_key="heat-risk",
        update_frequency="每周更新",
        resampling="nearest",
        minimum_image_size=1024,
    ),
    RasterLayerDefinition(
        id="heat-exposed-population-2025",
        name="热暴露人口",
        group="risk",
        relative_path="Beijing_Heat_Risk_2025_1km_HeatExposedPopulation.tif",
        unit="人口当量/1千米像元",
        breaks=(100.0, 500.0, 1000.0, 3000.0),
        colors=("#ffffcc", "#fed976", "#feb24c", "#fd8d3c", "#bd0026"),
        labels=("0–100", "100–500", "500–1000", "1000–3000", "≥ 3000"),
        valid_range=(0.0, 100000.0),
        hide_zero=True,
        description="热危险性加权后的总人口当量分布",
        indicator_key="population-heat-exposure",
        update_frequency="每周更新",
        resampling="nearest",
        minimum_image_size=1024,
    ),
    RasterLayerDefinition(
        id="population-total-2025",
        name="2025 总人口（100 米）",
        group="population",
        relative_path="pop_100m_beijing.tif",
        unit="人/100米像元",
        breaks=POP_BREAKS,
        colors=POP_COLORS,
        labels=POP_LABELS,
        valid_range=(0.0, 10000.0),
        hide_zero=True,
        description="北京市 100 米总人口栅格",
        indicator_key="population",
    ),
    RasterLayerDefinition(
        id="child-exposure-2025",
        name="儿童热暴露度",
        group="risk",
        relative_path="Beijing_2025_1km_Child_Exposure.tif",
        unit="0–1 指数",
        breaks=EXPOSURE_BREAKS,
        colors=EXPOSURE_COLORS,
        labels=EXPOSURE_LABELS,
        valid_range=(0.0, 1.0),
        hide_zero=True,
        description="按第95百分位归一化的儿童人口空间暴露度",
        audiences=("user", "admin"),
        indicator_key="child-exposure",
        update_frequency="每周更新",
        resampling="nearest",
        minimum_image_size=1024,
    ),
    RasterLayerDefinition(
        id="child-heat-risk-2025",
        name="儿童热风险",
        group="risk",
        relative_path="Beijing_2025_1km_Child_Heat_Risk.tif",
        unit="指数",
        breaks=RISK_BREAKS,
        colors=RISK_COLORS,
        labels=RISK_LABELS,
        valid_range=(0.0, 100.0),
        description="儿童人口暴露度加权的热风险指数",
        audiences=("user", "admin"),
        indicator_key="child-risk",
        update_frequency="每周更新",
        resampling="nearest",
        minimum_image_size=1024,
    ),
    RasterLayerDefinition(
        id="elderly-exposure-2025",
        name="老人热暴露度",
        group="risk",
        relative_path="Beijing_2025_1km_Elderly_Exposure.tif",
        unit="0–1 指数",
        breaks=EXPOSURE_BREAKS,
        colors=EXPOSURE_COLORS,
        labels=EXPOSURE_LABELS,
        valid_range=(0.0, 1.0),
        hide_zero=True,
        description="按第95百分位归一化的老年人口空间暴露度",
        audiences=("user", "admin"),
        indicator_key="elderly-exposure",
        update_frequency="每周更新",
        resampling="nearest",
        minimum_image_size=1024,
    ),
    RasterLayerDefinition(
        id="elderly-heat-risk-2025",
        name="老人热风险",
        group="risk",
        relative_path="Beijing_2025_1km_Elderly_Heat_Risk.tif",
        unit="指数",
        breaks=RISK_BREAKS,
        colors=RISK_COLORS,
        labels=RISK_LABELS,
        valid_range=(0.0, 100.0),
        description="老年人口暴露度加权的热风险指数",
        audiences=("user", "admin"),
        indicator_key="elderly-risk",
        update_frequency="每周更新",
        resampling="nearest",
        minimum_image_size=1024,
    ),
)


def _historical_lst_layers() -> list[RasterLayerDefinition]:
    layers = []
    for year in range(2015, 2026):
        layers.append(
            RasterLayerDefinition(
                id=f"lst-summer-{year}",
                name=f"{year} 夏季地表温度",
                group="history",
                relative_path=f"LST/Beijing_LST_Summer_{year}.tif",
                unit="℃",
                breaks=LST_BREAKS,
                colors=LST_COLORS,
                labels=LST_LABELS,
                valid_range=(-60.0, 70.0),
                description="",
                indicator_key="lst-summer",
            )
        )
    return layers


def _special_population_layers() -> list[RasterLayerDefinition]:
    layers = []
    age_breaks = {
        "01": (0.1, 0.25, 0.5, 1.0, 2.0),
        "05": (0.1, 0.5, 1.0, 2.0, 4.0),
        "80": (0.1, 0.25, 0.5, 1.0, 2.0),
        "85": (0.05, 0.1, 0.25, 0.5, 1.0),
        "90": (0.02, 0.05, 0.1, 0.25, 0.5),
    }
    for sex_code, sex_name in (("f", "女性"), ("m", "男性")):
        for band, population_code in enumerate(("01", "05", "80", "85", "90")):
            breaks = age_breaks[population_code]
            labels = tuple(
                [f"0–{breaks[0]:g}"]
                + [f"{left:g}–{right:g}" for left, right in zip(breaks, breaks[1:])]
                + [f"≥ {breaks[-1]:g}"]
            )
            layers.append(
                RasterLayerDefinition(
                    id=f"population-{sex_code}-{population_code}",
                    name=f"{sex_name}人口（{int(population_code)}岁）",
                    group="special-population",
                    relative_path=f"specialPop/{sex_code}_25_{population_code}.tif",
                    unit="人/100米像元",
                    breaks=breaks,
                    colors=SPECIAL_POP_COLORS,
                    labels=labels,
                    valid_range=(0.0, 10000.0),
                    hide_zero=True,
                description=f"{sex_name}{int(population_code)}岁人口的 100 米栅格估算人数",
                indicator_key="age-population",
            )
            )
    return layers


# 精细土地利用：值 -> (名称, 颜色, 暴露权重)。值 11 未使用，nodata 为 0。
LAND_COVER_CLASSES = {
    1: ("交通用地", "#ff0000", 0.90),
    2: ("树木覆盖", "#006400", 0.25),
    3: ("灌木丛", "#ffbe23", 0.45),
    4: ("草地", "#e9ffbe", 0.40),
    5: ("耕地", "#ffebaf", 0.50),
    6: ("建筑用地", "#ffaa00", 0.95),
    7: ("裸地与稀疏植被", "#b4b4b4", 0.80),
    8: ("冰雪", "#f0f0f0", 0.15),
    9: ("水体", "#0064c8", 0.20),
    10: ("湿地", "#0096a0", 0.30),
    12: ("苔藓地衣", "#fae6a0", 0.50),
}
LAND_COVER_UNKNOWN_WEIGHT = 0.55


def _shadow_layers() -> list[RasterLayerDefinition]:
    layers = []
    # 夜间没有太阳照射，00:00–04:00 与 20:00–22:00 的阴影栅格均为 0，
    # 不作为专题图层提供，面板仅保留日照时段。
    for band, period in enumerate(("0600", "0800", "1000", "1200", "1400", "1600", "1800")):
        label = f"{period[:2]}:{period[2:]}"
        layers.append(
            RasterLayerDefinition(
                id=f"shadow-{period}",
                name=f"阴影（{label}）",
                group="shadow",
                relative_path=f"shadow_rasters_beijing/Shadow_{period}.tif",
                unit="0–1",
                breaks=(0.5,),
                colors=("#e6e6e6", "#3c3c3c"),
                labels=("无阴影", "有阴影"),
                valid_range=(0.0, 1.0),
                description=f"{label} 时段的建筑/树木阴影覆盖（5 米原始分辨率，1=阴影）",
                audiences=("user", "admin"),
                indicator_key="shadow",
                resampling="nearest",
                minimum_image_size=1024,
                coarse_cache=True,
            )
        )
    return layers


def _land_use_layer() -> list[RasterLayerDefinition]:
    sorted_values = sorted(LAND_COVER_CLASSES)
    breaks = tuple(float(value + 0.5) for value in sorted_values[:-1])
    colors = tuple(LAND_COVER_CLASSES[value][1] for value in sorted_values)
    labels = tuple(LAND_COVER_CLASSES[value][0] for value in sorted_values)
    return [
        RasterLayerDefinition(
            id="land-use-1m",
            name="精细土地利用（1 米）",
            group="landuse",
            relative_path="North_Beijing.tif",
            unit="分类",
            breaks=breaks,
            colors=colors,
            labels=labels,
            valid_range=(1.0, 12.0),
            description="1 米分辨率地表覆盖分类（仅管理端）",
            indicator_key="land-use",
            resampling="nearest",
            minimum_image_size=1024,
            coarse_cache=True,
        )
    ]


def all_layer_definitions() -> tuple[RasterLayerDefinition, ...]:
    return (
        *CORE_LAYERS,
        *_historical_lst_layers(),
        *_special_population_layers(),
        *_shadow_layers(),
        *_land_use_layer(),
    )


def get_layer_definition(layer_id: str) -> RasterLayerDefinition | None:
    return next((layer for layer in all_layer_definitions() if layer.id == layer_id), None)


def legend_items(layer: RasterLayerDefinition) -> list[dict[str, Any]]:
    return [
        {"label": label, "color": color}
        for label, color in zip(layer.labels, layer.colors, strict=True)
    ]
