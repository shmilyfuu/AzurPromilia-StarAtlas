"""Offline POI database, coordinate projection, route loader, native game icon resolver, and atomic tri-state progress store."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import gzip
import json
import math
import os
from pathlib import Path
import re
import shutil
import threading
import time
import uuid
from typing import Any

import numpy as np

import logging
from . import diagnostics
from .app_meta import resource_root, state_dir

log = logging.getLogger(__name__)

STATE_DIR = state_dir()
PROJECT_ROOT = STATE_DIR.parent
RAW_APBM_DIR = resource_root() / "raw_apbm"
NATIVE_ATLAS_DIR = resource_root() / "native_atlas"

AREA_KEY_TO_ID = {
    "xysg": 100000,
    "fls": 101000,
    "xll": 200000,
}
AREA_ID_TO_KEY = {v: k for k, v in AREA_KEY_TO_ID.items()}

# 100% verified 1-to-1 portrait mapping for all 27 world bosses in Azur Promilia
BOSS_PORTRAIT_ICONS: dict[str, str] = {
    "羊面悍狼": "game/mapnode_310054.png",
    "巨刺凶鸟": "game/mapnode_320007.png",
    "星鳐": "game/mapnode_320008.png",
    "炎晶甲": "game/mapnode_320009.png",
    "菜鸡": "game/mapnode_320010.png",
    "晶晶萤": "game/mapnode_320011.png",
    "蓝羽西格尼": "game/mapnode_320012.png",
    "音霸蛙": "game/mapnode_320014.png",
    "火岩卫": "game/mapnode_320015.png",
    "利牙虎": "game/mapnode_320016.png",
    "猎燃狂鲨": "game/mapnode_320017.png",
    "雷冠牦": "game/mapnode_320018.png",
    "菇噜噜": "game/mapnode_320019.png",
    "雷雷云": "game/mapnode_320020.png",
    "环影猴": "game/mapnode_320023.png",
    "铁鬃霸主": "game/mapnode_400062.png",
    "怯影之翼": "game/mapnode_400064.png",
    "森彩灵蝶": "game/mapnode_400065.png",
    "角斗蜥": "game/mapnode_400069.png",
    "钻山蜥": "game/mapnode_400074.png",
    "幻域兽·柯瑞夏": "game/mapnode_400079.png",
    "幻域兽·阿玛尔蒂亚": "game/mapnode_400085.png",
    "炎鬃霸主": "game/mapnode_400092.png",
    "森境鹿": "game/mapnode_500209.png",
    "蓝晶刺": "game/mapnode_500715.png",
    "暗夜守望者": "game/mapnode_500816.png",
    "黄羽阿尔比": "game/mapnode_500933.png",
}

# High-value user-facing filter groups (clean Chinese labels, authentic game icons)
FILTER_GROUPS: list[dict[str, Any]] = [
    {
        "id": "kibo_puzzle",
        "label": "奇波解谜",
        "color": "#3CC896",
        "icon": "game/mapnode_playable_02.png",
        "default_on": True,
        "auto_verify_supported": True,
        "categories": ["kibo_puzzle"],
    },
    {
        "id": "chest",
        "label": "宝箱",
        "color": "#E5B85C",
        "icon": "game/mapnode_box.png",
        "default_on": True,
        "auto_verify_supported": True,
        "categories": ["chest"],
    },
    {
        "id": "astraxiom",
        "label": "星律",
        "color": "#5EC2F2",
        "icon": "game/mapnode_oculus.png",
        "default_on": True,
        "auto_verify_supported": True,
        "categories": ["astraxiom"],
    },
    {
        "id": "wumi",
        "label": "乌咪",
        "color": "#F29F58",
        "icon": "game/mapnode_wumi.png",
        "default_on": True,
        "auto_verify_supported": True,
        "categories": ["wumi"],
    },
    {
        "id": "egg",
        "label": "奇波蛋",
        "color": "#F08CAE",
        "icon": "game/mapnode_kiboegg.png",
        "default_on": True,
        "auto_verify_supported": False,
        "categories": ["egg", "refresh_egg"],
    },
    {
        "id": "boss",
        "label": "首领",
        "color": "#E86A58",
        "icon": "game/mapnode_boss_02.png",
        "default_on": True,
        "auto_verify_supported": False,
        "categories": ["boss"],
    },
    {
        "id": "challenge",
        "label": "机关挑战",
        "color": "#63A8F0",
        "icon": "game/mapnode_playable_01.png",
        "default_on": True,
        "auto_verify_supported": True,
        "categories": ["challenge", "exploration_challenge", "puzzle_thunder", "playable"],
    },
    {
        "id": "capturable_kibo",
        "label": "可抓奇波",
        "color": "#58D1B2",
        "icon": "kibo.png",
        "default_on": False,
        "auto_verify_supported": False,
        "categories": ["capturable_kibo", "kibo_spawn"],
    },
    {
        "id": "explore_misc",
        "label": "调查与修复",
        "color": "#9DB4C8",
        "icon": "game/build_hud_repair.png",
        "default_on": False,
        "auto_verify_supported": False,
        "categories": [
            "sparkle_investigation",
            "repair_building",
            "reading",
            "viewpoint",
            "photo_spot",
        ],
    },
    {
        "id": "daily_chest",
        "label": "刷新宝箱",
        "color": "#38D9F5",
        "icon": "game/mapnode_firstchest.png",
        "default_on": False,
        "auto_verify_supported": False,
        "categories": ["daily_chest"],
    },
    {
        "id": "sidequest",
        "label": "支线委托",
        "color": "#82B1FF",
        "icon": "sidequest.png",
        "default_on": False,
        "auto_verify_supported": False,
        "categories": ["sidequest", "commission"],
    },
    {
        "id": "collect",
        "label": "采集物",
        "color": "#88C478",
        "icon": "game/mapnode_picking.png",
        "default_on": False,
        "auto_verify_supported": False,
        "categories": ["collect", "mining_yard"],
    },
    {
        "id": "teleport",
        "label": "星脉节点",
        "color": "#DCE7F2",
        "icon": "game/mapnode_csd.png",
        "default_on": False,
        "auto_verify_supported": False,
        "categories": ["teleport"],
    },
]

CATEGORY_TO_GROUP: dict[str, str] = {}
GROUP_META: dict[str, dict[str, Any]] = {}
for _g in FILTER_GROUPS:
    GROUP_META[_g["id"]] = _g
    for _c in _g["categories"]:
        CATEGORY_TO_GROUP[_c] = _g["id"]


@dataclass(frozen=True, slots=True)
class MapProjection:
    width: int
    height: int
    scene_width: float
    scene_height: float
    offset_x: float
    offset_z: float
    rotation_deg: float

    @property
    def scale(self) -> float:
        return self.width / self.scene_width

    def world_to_pixel(self, world_x: float, world_z: float) -> tuple[float, float]:
        dx, dz = world_x - self.offset_x, world_z - self.offset_z
        angle = math.radians(self.rotation_deg)
        c, s = math.cos(angle), math.sin(angle)
        return (
            self.width / 2.0 + self.scale * (c * dx + s * dz),
            self.height / 2.0 - self.scale * (c * dz - s * dx),
        )

    def pixel_to_world(self, px: float, py: float) -> tuple[float, float]:
        rx = (px - self.width / 2.0) / self.scale
        rz = (self.height / 2.0 - py) / self.scale
        angle = math.radians(self.rotation_deg)
        c, s = math.cos(angle), math.sin(angle)
        return self.offset_x + c * rx - s * rz, self.offset_z + s * rx + c * rz


@dataclass(frozen=True, slots=True)
class AreaAtlas:
    area_id: int
    area_key: str
    name: str
    scene_id: int
    is_home: bool
    projection: MapProjection
    native_ref_path: Path
    hd_d2_path: Path | None
    hd_d8_path: Path | None
    boundary_z7: list[tuple[float, float]] = field(default_factory=list)
    subregions: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class PoiEntry:
    id: str
    area_id: int
    category: str
    category_label: str
    group_id: str
    name: str
    world_x: float
    world_y: float
    world_z: float
    native_px: float
    native_py: float
    z7_px: float
    z7_py: float
    tier: str       # "boss_god" | "boss" | "gold" | "silver" | "normal"
    subtitle: str
    icon_rel: str


def _clean_poi_name(category: str, raw_name: str, cat_label: str) -> str:
    """Strip unpacker internal IDs ('玩法 10231', '观景点 · GJ11028', '采集物 2200088', '1') for pure native labels."""
    name = raw_name.strip()
    if not name or name.isdigit():
        return cat_label if (cat_label and not cat_label.isdigit()) else "探索点"
    if category == "refresh_egg" or name == "奇波蛋刷新候选":
        return "奇波蛋"
    if category == "daily_chest" or name == "宝箱刷新候选":
        return "宝箱（刷新点）"
    name = name.replace("-测试玩法", "")
    # Strip trailing '· GJ11028' or numeric IDs like '玩法 10136' / '采集物 1300314'
    name = re.sub(r"\s*[·\-]\s*[A-Za-z]{1,4}\d{3,}$", "", name).strip()
    if re.match(r"^([^\d]+?)\s*\d{2,}$", name):
        prefix = re.sub(r"\s*\d{2,}$", "", name).strip()
        if prefix in ("玩法", "实体", "点位", "机关", "交互点"):
            return cat_label if (cat_label and not cat_label.isdigit()) else "机关挑战"
        return prefix
    return name


def _resolve_icon_and_tier(category: str, group_id: str, name: str, raw_pt: dict[str, Any]) -> tuple[str, str]:
    """Map every POI to authentic unpacked Azur Promilia client icons whenever available."""
    if category == "boss":
        tier = "boss_god" if "幻域兽" in name else "boss"
        if name in BOSS_PORTRAIT_ICONS:
            return BOSS_PORTRAIT_ICONS[name], tier
        entries = ((raw_pt.get("capture") or {}).get("entries")) or []
        pet_id = entries[0].get("petId") if (entries and isinstance(entries[0], dict)) else None
        if pet_id and (RAW_APBM_DIR / f"maps/poi/icons/game/mapnode_{pet_id}.png").is_file():
            return f"game/mapnode_{pet_id}.png", tier
        return ("game/mapnode_godboss_02.png" if tier == "boss_god" else "game/mapnode_boss_02.png"), tier

    if category == "chest":
        if "金" in name or "华丽" in name or "珍贵" in name:
            return "game/mapnode_box.png", "gold"
        if "银" in name or "精致" in name:
            return "game/mapnode_box.png", "silver"
        return "game/mapnode_box.png", "normal"

    if category == "daily_chest":
        return "game/mapnode_firstchest.png", "normal"
    if category == "astraxiom":
        return "game/mapnode_oculus.png", "gold"
    if category == "wumi":
        return "game/mapnode_wumi.png", "normal"
    if category in ("egg", "refresh_egg"):
        return "game/mapnode_kiboegg.png", "normal"
    if category == "kibo_puzzle":
        return "game/mapnode_playable_02.png", "normal"
    if category in ("challenge", "exploration_challenge", "puzzle_thunder", "playable"):
        return "game/mapnode_playable_01.png", "normal"
    if category == "teleport":
        return "game/mapnode_csd.png", "normal"
    if category == "repair_building":
        return "game/build_hud_repair.png", "normal"
    if category == "reading":
        return "reading.png", "normal"
    if category in ("viewpoint", "photo_spot"):
        return "viewpoint.png", "normal"
    if category == "mining_yard":
        return "game/mapnode_collection02.png", "normal"
    if category == "collect":
        if "星辉矿" in name or "晶" in name:
            return "game/mapnode_ore05.png", "normal"
        if "矿" in name:
            return "game/mapnode_ore03.png", "normal"
        if "石" in name or "岩" in name:
            return "game/mapnode_stone03.png", "normal"
        if "树" in name or "木" in name:
            return "game/mapnode_wood03.png", "normal"
        return "game/mapnode_picking.png", "normal"

    meta = GROUP_META.get(group_id)
    return (meta["icon"] if meta else "check.png"), "normal"


def _extract_subtitle(raw_pt: dict[str, Any]) -> str:
    parts: list[str] = []
    cap = raw_pt.get("capture")
    if isinstance(cap, dict):
        entries = cap.get("entries") or []
        if entries and isinstance(entries[0], dict):
            prob_str = entries[0].get("probabilityPercent")
            if prob_str:
                parts.append(str(prob_str))
    pool = raw_pt.get("randomPool")
    if isinstance(pool, dict):
        cand = pool.get("candidateCount")
        sel = pool.get("selectedCount")
        if cand and sel:
            parts.append(f"候选池 {cand} 选 {sel}")
    if raw_pt.get("category") == "refresh_egg":
        parts.append("动态刷新点")
    return " · ".join(parts)


def _keep_sidequest_starts(pois: list[PoiEntry]) -> list[PoiEntry]:
    steps_by_task: dict[tuple[int, str], list[tuple[str, int]]] = {}
    for index, poi in enumerate(pois):
        if poi.group_id != "sidequest":
            continue
        parts = poi.id.split(":", 2)
        if len(parts) == 3 and parts[0] == "task" and parts[1]:
            steps_by_task.setdefault((poi.area_id, parts[1]), []).append((parts[2], index))

    discard = set()
    for steps in steps_by_task.values():
        try:
            _, start = min(steps, key=lambda step: int(step[0]))
        except ValueError:
            _, start = min(steps)  # Textual step labels use lexical order within this task.
        discard.update(index for _, index in steps if index != start)
    return [poi for index, poi in enumerate(pois) if index not in discard]


POI_SIZE_MIN = 50
POI_SIZE_MAX = 200
POI_SIZE_STEP = 10
POI_SIZE_DEFAULT = 100


def normalize_poi_size(value: Any) -> int:
    try:
        number = float(value)
        if not math.isfinite(number):
            return POI_SIZE_DEFAULT
        return max(POI_SIZE_MIN, min(POI_SIZE_MAX, round(number / POI_SIZE_STEP) * POI_SIZE_STEP))
    except (TypeError, ValueError, OverflowError):
        return POI_SIZE_DEFAULT


class MapDatabase:
    """Loads offline map atlases, POIs and routes, and manages thread-safe atomic user progress."""

    def __init__(self, *, state_file: Path | None = None) -> None:
        self._lock = threading.RLock()
        self.areas: dict[int, AreaAtlas] = {}
        self.pois_by_area: dict[int, list[PoiEntry]] = {}
        self.poi_by_id: dict[str, PoiEntry] = {}
        self.auto_verify_pois_by_area: dict[int, list[PoiEntry]] = {}
        self.routes_by_area: dict[int, list[dict[str, Any]]] = {}
        self.route_library_version = int(time.time() * 1000)

        if state_file is not None:
            self.state_file = Path(state_file)
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
        else:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            self.state_file = STATE_DIR / "user_progress.json"

        self.done_map: dict[str, dict[str, Any]] = {}
        self.verified_undone: dict[str, float] = {}
        self.auto_history: list[dict[str, Any]] = []
        self.active_groups: set[str] = {g["id"] for g in FILTER_GROUPS if g["default_on"]}
        self.overlay_enabled = True
        self.overlay_bigmap_enabled = True
        self.overlay_minimap_pois_enabled = False
        self.bigmap_poi_size = POI_SIZE_DEFAULT
        self.minimap_poi_size = POI_SIZE_DEFAULT
        self.overlay_minimap_gps_enabled = True
        self.overlay_bigmap_routes_enabled: bool = False
        self.overlay_minimap_routes_enabled: bool = False
        self.visible_route_ids: list[str] = []
        self.hide_done: bool = False
        self.auto_verify_kibo_puzzle: bool = True
        self.auto_verify_chest_wumi: bool = True
        self.auto_verify_astraxiom: bool = False
        self.debug_verbose_log = False
        self.debug_attach_crops = False
        self.auto_check_update = True
        self.install_id = ""
        self.search_query: str = ""
        self._state_version: int = 1
        self._visible_cache: dict[int, tuple[int, list[dict[str, Any]], np.ndarray, np.ndarray]] = {}
        self._stats_cache: dict[int | None, tuple[int, dict[str, Any]]] = {}

        self._load_areas()
        self._load_pois()
        self._load_refresh_chest_candidates()
        self._load_routes()
        self.visible_route_ids = sorted({r["id"] for routes in self.routes_by_area.values() for r in routes})
        self.user_routes_dir = self.state_file.parent / "routes"
        self._load_user_routes()
        self._load_or_init_progress()
        diagnostics.sync_settings(self)

    @property
    def state_version(self) -> int:
        return self._state_version

    def _load_areas(self) -> None:
        gb_path = RAW_APBM_DIR / "assets" / "game_boundary.json"
        boundaries: dict[str, list[tuple[float, float]]] = {}
        if gb_path.exists():
            gb_data = json.loads(gb_path.read_text(encoding="utf-8"))
            for rk, pts in gb_data.get("regions", {}).items():
                boundaries[rk] = [(float(x), float(y)) for x, y in pts]

        subregions_map: dict[int, list[dict[str, Any]]] = {}
        reg_exp_path = RAW_APBM_DIR / "maps" / "poi" / "region-exploration-data.js"
        if reg_exp_path.exists():
            txt = reg_exp_path.read_text(encoding="utf-8")
            jtxt = txt[txt.find("{") : txt.rfind("}") + 1]
            rdata = json.loads(jtxt)
            for tc_key, regs in rdata.get("maps", {}).items():
                aid = int(tc_key.split("-")[1])
                parsed_regs = []
                for r in regs:
                    outline_z7 = [[float(pt[0]), 8192.0 - float(pt[1])] for pt in r.get("outline", [])]
                    parsed_regs.append({
                        "id": r.get("id"),
                        "name": r.get("name", ""),
                        "outline_z7": outline_z7,
                    })
                subregions_map[aid] = parsed_regs

        for map_json in sorted(NATIVE_ATLAS_DIR.glob("*/map.json")):
            d = json.loads(map_json.read_text(encoding="utf-8"))
            aid = int(d["area_id"])
            akey = AREA_ID_TO_KEY.get(aid, str(aid))
            proj = MapProjection(
                int(d["width"]),
                int(d["height"]),
                float(d["scene_size"][0]),
                float(d["scene_size"][1]),
                float(d["map_offset"][0]),
                float(d["map_offset"][1]),
                float(d["map_rotation"]),
            )
            d2_p = RAW_APBM_DIR / "maps" / "cache" / f"{akey}_z7_d2.png"
            d8_p = RAW_APBM_DIR / "maps" / "cache" / f"{akey}_z7_d8.png"
            self.areas[aid] = AreaAtlas(
                area_id=aid,
                area_key=akey,
                name=d["name"],
                scene_id=int(d["scene_id"]),
                is_home=bool(d.get("is_home", False)),
                projection=proj,
                native_ref_path=map_json.parent / "reference.jpg",
                hd_d2_path=d2_p if d2_p.exists() else None,
                hd_d8_path=d8_p if d8_p.exists() else None,
                boundary_z7=boundaries.get(akey, []),
                subregions=subregions_map.get(aid, []),
            )

    def _load_pois(self) -> None:
        poi_dir = RAW_APBM_DIR / "maps" / "poi"
        for aid in (100000, 101000, 200000):
            js_path = poi_dir / f"tc-{aid}.js"
            if not js_path.exists() or aid not in self.areas:
                continue
            txt = js_path.read_text(encoding="utf-8")
            m = re.search(r'receive\(\s*"[^"]+"\s*,\s*"([^"]+)"\s*\)', txt)
            if not m:
                continue
            payload = json.loads(gzip.decompress(base64.b64decode(m.group(1))).decode("utf-8"))
            proj = self.areas[aid].projection
            area_list: list[PoiEntry] = []
            auto_list: list[PoiEntry] = []

            for pt in payload.get("points", []):
                cat = str(pt.get("category") or "")
                gid = CATEGORY_TO_GROUP.get(cat)
                if not gid:
                    continue
                xyz = pt.get("xyz")
                if not xyz or len(xyz) < 3:
                    continue
                wx, wy, wz = float(xyz[0]), float(xyz[1]), float(xyz[2])
                npx, npy = proj.world_to_pixel(wx, wz)
                if aid == 200000:
                    z7x, z7y = 3072.0 + npx, 3072.0 + npy
                else:
                    z7x, z7y = npx, npy

                pid = str(pt["id"])
                raw_name = str(pt.get("displayName") or pt.get("categoryLabel") or cat).strip()
                cat_label = str(pt.get("categoryLabel") or GROUP_META[gid]["label"]).strip()
                name = _clean_poi_name(cat, raw_name, cat_label)
                icon_rel, tier = _resolve_icon_and_tier(cat, gid, name, pt)
                subtitle = _extract_subtitle(pt)

                entry = PoiEntry(
                    id=pid,
                    area_id=aid,
                    category=cat,
                    category_label=cat_label,
                    group_id=gid,
                    name=name,
                    world_x=wx,
                    world_y=wy,
                    world_z=wz,
                    native_px=npx,
                    native_py=npy,
                    z7_px=z7x,
                    z7_py=z7y,
                    tier=tier,
                    subtitle=subtitle,
                    icon_rel=icon_rel,
                )
                area_list.append(entry)
                if cat in (
                    "kibo_puzzle",
                    "astraxiom",
                    "chest",
                    "wumi",
                    "challenge",
                    "exploration_challenge",
                    "puzzle_thunder",
                    "playable",
                ):
                    auto_list.append(entry)

            area_list = _keep_sidequest_starts(area_list)
            self.pois_by_area[aid] = area_list
            self.poi_by_id.update((poi.id, poi) for poi in area_list)
            self.auto_verify_pois_by_area[aid] = auto_list

    def _load_refresh_chest_candidates(self) -> None:
        path = RAW_APBM_DIR / "assets" / "refresh_chest_candidates.json"
        if not path.is_file():
            return
        for point in json.loads(path.read_text(encoding="utf-8"))["points"]:
            aid = int(point["area_id"])
            if aid not in self.areas:
                continue
            proj = self.areas[aid].projection
            px, py = map(float, point["native_xy"])
            pid = str(point["id"])
            if pid in self.poi_by_id or not (0 <= px <= proj.width and 0 <= py <= proj.height):
                raise ValueError(f"Invalid refresh chest candidate: {pid}")
            wx, wz = proj.pixel_to_world(px, py)
            offset = 3072.0 if aid == 200000 else 0.0
            entry = PoiEntry(
                id=pid, area_id=aid, category="daily_chest",
                category_label="刷新宝箱", group_id="daily_chest",
                name="宝箱（刷新点）", world_x=wx, world_y=0.0, world_z=wz,
                native_px=px, native_py=py, z7_px=px + offset, z7_py=py + offset,
                tier="normal", subtitle=str(point["note"]),
                icon_rel="game/mapnode_firstchest.png",
            )
            self.pois_by_area.setdefault(aid, []).append(entry)
            self.poi_by_id[pid] = entry

    def _route_from_document(self, doc: dict[str, Any], route_id: str, *, user: bool) -> tuple[int, dict[str, Any]]:
        if not isinstance(doc, dict):
            raise ValueError("路线文件格式无效")
        if user and (doc.get("kind") != "route" or doc.get("version") != 2):
            raise ValueError("请选择第 2 版 .apbroute.json 路线文件")
        aid = AREA_KEY_TO_ID.get(str(doc.get("region", "")))
        if aid not in self.areas:
            raise ValueError("路线所属区域无效")
        name = str(doc.get("name") or "").strip()
        if not name or len(name) > 120:
            raise ValueError("路线名称须为 1～120 个字符")
        raw_strokes = doc.get("strokes")
        if not isinstance(raw_strokes, list) or not raw_strokes or len(raw_strokes) > 512:
            raise ValueError("路线须包含 1～512 条路径")
        offset = 3072.0 if aid == 200000 else 0.0
        proj = self.areas[aid].projection
        strokes = []
        point_count = 0
        for idx, st in enumerate(raw_strokes):
            if not isinstance(st, dict) or not isinstance(st.get("points"), list):
                raise ValueError("路径格式无效")
            color = str(st.get("color", "#E5B85C"))
            if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
                raise ValueError("路线颜色无效")
            points = []
            for p in st["points"]:
                if not isinstance(p, (list, tuple)) or len(p) != 2 or any(type(v) not in (float, int) for v in p):
                    raise ValueError("路线坐标无效")
                x, y = map(float, p)
                if not (math.isfinite(x) and math.isfinite(y)):
                    raise ValueError("路线坐标无效")
                if user and not (0 <= x - offset <= proj.width and 0 <= y - offset <= proj.height):
                    raise ValueError("路线坐标超出所属地图")
                if not points or points[-1] != [x, y]:
                    points.append([x, y])
            point_count += len(points)
            if len(points) < 2 or point_count > 50000:
                raise ValueError("每条路径至少需要两个不同点，整套路线最多 50000 点")
            strokes.append({
                "id": str(st.get("id") or f"{route_id}-{idx + 1}")[:160],
                "color": color,
                "label": str(st.get("label") or (idx + 1))[:120],
                "points_native": [[x - offset, y - offset] for x, y in points],
                "points_z7": points,
            })
        return aid, {
            "id": route_id, "name": name, "author": str(doc.get("author") or "")[:240],
            "source": str(doc.get("source") or "")[:2048],
            "description": str(doc.get("description") or "")[:4096],
            "user_created": user, "revision": self.route_library_version, "strokes": strokes,
        }

    def _load_routes(self) -> None:
        rt_dir = RAW_APBM_DIR / "assets" / "routes"
        for fn in sorted(rt_dir.glob("*.apbroute.json")):
            doc = json.loads(fn.read_text(encoding="utf-8"))
            aid, route = self._route_from_document(doc, fn.stem, user=False)
            self.routes_by_area.setdefault(aid, []).append(route)

    def _load_user_routes(self) -> None:
        for fn in sorted(self.user_routes_dir.glob("user-*.apbroute.json")):
            try:
                doc = json.loads(fn.read_text(encoding="utf-8"))
                aid, route = self._route_from_document(doc, fn.stem, user=True)
                self.routes_by_area.setdefault(aid, []).append(route)
            except (OSError, ValueError, TypeError, OverflowError) as exc:
                log.warning("用户路线读取失败 %s: %s", fn.name, exc)

    def route_catalog(self) -> dict[str, Any]:
        with self._lock:
            return {"route_version": self.route_library_version,
                    "routes_by_area": {aid: list(routes) for aid, routes in self.routes_by_area.items()}}

    def _route_document(self, aid: int, route: dict[str, Any]) -> dict[str, Any]:
        return {
            "app": "APbetterMap", "kind": "route", "version": 2,
            "region": AREA_ID_TO_KEY[aid], "name": route["name"],
            "author": route.get("author", ""), "source": route.get("source", ""),
            "description": route.get("description", ""),
            "strokes": [{"id": st["id"], "color": st["color"], "label": st["label"],
                         "points": st["points_z7"]} for st in route["strokes"]],
        }

    def export_route(self, area_id: int, route_id: str) -> dict[str, Any]:
        with self._lock:
            route = next((r for r in self.routes_by_area.get(area_id, []) if r["id"] == route_id), None)
            if route is None:
                raise KeyError("路线不存在")
            return self._route_document(area_id, route)

    def import_route(self, doc: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self._lock:
            rid = "user-" + uuid.uuid4().hex + ".apbroute"
            aid, route = self._route_from_document(doc, rid, user=True)
            names = {r["name"] for r in self.routes_by_area.get(aid, [])}
            original_name = route["name"]
            suffix = 2
            while route["name"] in names:
                tail = f"（{suffix}）"
                route["name"] = original_name[:120 - len(tail)] + tail
                suffix += 1
            self._write_user_route(aid, route)
            self.route_library_version += 1
            route["revision"] = self.route_library_version
            self.routes_by_area[aid] = [*self.routes_by_area.get(aid, []), route]
            return aid, route

    def _write_user_route(self, aid: int, route: dict[str, Any]) -> None:
        self.user_routes_dir.mkdir(parents=True, exist_ok=True)
        dest = self.user_routes_dir / (route["id"] + ".json")
        tmp = dest.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self._route_document(aid, route), ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)

    def _editable_route(self, area_id: int, route_id: str, revision: int) -> dict[str, Any]:
        route = next((r for r in self.routes_by_area.get(area_id, []) if r["id"] == route_id), None)
        if route is None:
            raise KeyError("路线不存在")
        if not route["user_created"]:
            raise PermissionError("内置路线可导出后重新导入编辑")
        if route["revision"] != revision:
            raise RuntimeError("路线已在其他页面修改，请重新选择")
        return route

    def edit_route(self, area_id: int, route_id: str, revision: int, doc: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            old = self._editable_route(area_id, route_id, revision)
            aid, route = self._route_from_document(
                {**doc, "author": old["author"], "source": old["source"], "description": old["description"]},
                route_id, user=True,
            )
            if aid != area_id:
                raise ValueError("路线所属区域不可变更")
            if any(r["id"] != route_id and r["name"] == route["name"] for r in self.routes_by_area[aid]):
                raise ValueError("路线名称已存在")
            self._write_user_route(aid, route)
            self.route_library_version += 1
            route["revision"] = self.route_library_version
            self.routes_by_area[aid] = [route if r["id"] == route_id else r for r in self.routes_by_area[aid]]
            return route

    def delete_route(self, area_id: int, route_id: str, revision: int) -> None:
        with self._lock:
            self._editable_route(area_id, route_id, revision)
            dest = self.user_routes_dir / (route_id + ".json")
            tombstone = dest.with_suffix(".deleting")
            old_routes = self.routes_by_area[area_id]
            old_selection = self.visible_route_ids
            os.replace(dest, tombstone)
            try:
                self.routes_by_area[area_id] = [r for r in old_routes if r["id"] != route_id]
                self.visible_route_ids = [rid for rid in old_selection if rid != route_id]
                self._save_progress_unlocked(strict=True)
            except Exception:
                self.routes_by_area[area_id] = old_routes
                self.visible_route_ids = old_selection
                os.replace(tombstone, dest)
                raise
            self.route_library_version += 1
            try:
                tombstone.unlink(missing_ok=True)
            except OSError:
                log.warning("已删除路线的临时文件清理失败 %s", tombstone.name)

    def _load_or_init_progress(self) -> None:
        backup = self.state_file.with_suffix(".bak")
        settings = {}
        for candidate in (self.state_file, backup):
            if candidate.exists():
                try:
                    saved = json.loads(candidate.read_text(encoding="utf-8"))
                    self.done_map = saved.get("done_map", {})
                    self.verified_undone = {k: float(v) for k, v in saved.get("verified_undone", {}).items()}
                    self.auto_history = saved.get("auto_history", [])
                    if "active_groups" in saved:
                        self.active_groups = set(saved["active_groups"])
                    for key in ("overlay_enabled", "overlay_bigmap_enabled", "overlay_minimap_pois_enabled", "overlay_minimap_gps_enabled"):
                        setattr(self, key, bool(saved.get(key, getattr(self, key))))
                    self.bigmap_poi_size = normalize_poi_size(saved.get("bigmap_poi_size", POI_SIZE_DEFAULT))
                    self.minimap_poi_size = normalize_poi_size(saved.get("minimap_poi_size", POI_SIZE_DEFAULT))
                    self.debug_verbose_log = saved.get("debug_verbose_log") is True
                    self.debug_attach_crops = saved.get("debug_attach_crops") is True
                    self.search_query = str(saved.get("search_query", ""))
                    legacy_routes = bool(saved.get("show_routes", False))
                    self.overlay_bigmap_routes_enabled = bool(saved.get("overlay_bigmap_routes_enabled", legacy_routes and self.overlay_bigmap_enabled))
                    self.overlay_minimap_routes_enabled = bool(saved.get("overlay_minimap_routes_enabled", legacy_routes))
                    if isinstance(saved.get("visible_route_ids"), list):
                        self.visible_route_ids = self._normalize_visible_route_ids(saved["visible_route_ids"])
                    self.hide_done = bool(saved.get("hide_done", False))
                    self.auto_verify_kibo_puzzle = bool(saved.get("auto_verify_kibo_puzzle", True))
                    self.auto_verify_chest_wumi = bool(saved.get("auto_verify_chest_wumi", True))
                    self.auto_verify_astraxiom = bool(saved.get("auto_verify_astraxiom", False))
                    self.auto_check_update = saved.get("auto_check_update", True) is True
                    stored_id = saved.get("install_id")
                    if isinstance(stored_id, str) and re.fullmatch(r"[0-9a-f]{32}", stored_id):
                        self.install_id = stored_id
                        if "auto_check_update" in saved:
                            return
                    settings = saved
                    break
                except Exception:
                    if candidate == self.state_file:
                        try:
                            shutil.copy2(candidate, candidate.with_suffix(".corrupt.bak"))
                        except Exception:
                            pass

        self.install_id = self.install_id or uuid.uuid4().hex
        settings.update(install_id=self.install_id, auto_check_update=self.auto_check_update)
        try:
            self._write_progress(settings, make_backup=candidate != backup)
        except OSError:
            self.install_id = ""
            log.info("匿名更新编号未能保存，本次跳过更新检查")

    def _save_progress_unlocked(self, *, strict: bool = False) -> None:
        payload = {
            "done_map": self.done_map,
            "verified_undone": self.verified_undone,
            "auto_history": self.auto_history[-200:],
            "install_id": self.install_id,
            **self.get_filter_state(),
        }
        try:
            self._write_progress(payload)
        except OSError:
            if strict:
                raise
        self._state_version += 1
        self._stats_cache.clear()

    def _write_progress(self, payload, *, make_backup=True) -> None:
        serialized = json.dumps(payload, ensure_ascii=False, indent=2)
        tmp = self.state_file.with_name(f"{self.state_file.stem}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(serialized, encoding="utf-8")
            if make_backup and self.state_file.exists():
                try:
                    shutil.copy2(self.state_file, self.state_file.with_suffix(".bak"))
                except Exception:
                    pass
            tmp.replace(self.state_file)
        except Exception:
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass
            raise

    def clear_all_progress(self) -> int:
        """Reset point progress and return the number of records removed, including undo history."""
        with self._lock:
            previous = self.done_map, self.verified_undone, self.auto_history
            self.done_map, self.verified_undone, self.auto_history = {}, {}, []
            try:
                self._save_progress_unlocked(strict=True)
            except Exception:
                self.done_map, self.verified_undone, self.auto_history = previous
                raise
            log.info("已重置探索进度")
            return sum(map(len, previous))

    def is_done(self, poi_id: str) -> bool:
        with self._lock:
            return poi_id in self.done_map

    def mark_done(self, poi_id: str, *, source: str = "manual", distance_m: float | None = None) -> dict[str, Any] | None:
        with self._lock:
            if poi_id in self.done_map:
                return None
            poi = self.poi_by_id.get(poi_id)
            now = time.time()
            rec = {
                "poi_id": poi_id,
                "source": source,
                "ts": now,
                "name": poi.name if poi else poi_id,
                "category_label": poi.category_label if poi else "点位",
                "area_id": poi.area_id if poi else 0,
                "distance_m": round(distance_m, 1) if distance_m is not None else None,
            }
            self.done_map[poi_id] = rec
            self.verified_undone.pop(poi_id, None)
            if source == "auto_minimap":
                self.auto_history.append(rec)
                log.info("自动核销成功")
            self._save_progress_unlocked()
            return rec

    def unmark_done(self, poi_id: str) -> bool:
        with self._lock:
            if poi_id not in self.done_map:
                return False
            self.done_map.pop(poi_id, None)
            self.auto_history = [h for h in self.auto_history if h.get("poi_id") != poi_id]
            self._save_progress_unlocked()
            return True

    def toggle_done(self, poi_id: str) -> bool:
        with self._lock:
            if poi_id in self.done_map:
                self.unmark_done(poi_id)
                return False
            self.mark_done(poi_id, source="manual")
            return True

    def undo_last_auto(self) -> dict[str, Any] | None:
        with self._lock:
            while self.auto_history:
                last = self.auto_history.pop()
                pid = last.get("poi_id", "")
                if pid in self.done_map:
                    self.done_map.pop(pid, None)
                    self._save_progress_unlocked()
                    log.info("已撤销自动核销")
                    return last
            return None

    def mark_verified_undone(self, poi_id: str) -> bool:
        with self._lock:
            if poi_id in self.done_map:
                return False
            is_new = poi_id not in self.verified_undone
            self.verified_undone[poi_id] = time.time()
            if is_new:
                self._save_progress_unlocked()
            return is_new

    def _normalize_visible_route_ids(self, route_ids: list[str]) -> list[str]:
        known = {r["id"] for routes in self.routes_by_area.values() for r in routes}
        return sorted({rid for rid in route_ids if isinstance(rid, str) and rid in known})

    @property
    def bigmap_projection_enabled(self) -> bool:
        return self.overlay_bigmap_enabled or self.overlay_bigmap_routes_enabled or self.overlay_minimap_gps_enabled

    def get_visible_routes(self, area_id: int, *, minimap: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            enabled = self.overlay_minimap_routes_enabled if minimap else self.overlay_bigmap_routes_enabled
            if not self.overlay_enabled or not enabled:
                return []
            selected = set(self.visible_route_ids)
            return [route for route in self.routes_by_area.get(area_id, []) if route["id"] in selected]

    def get_filter_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "overlay_enabled": self.overlay_enabled,
                "overlay_bigmap_enabled": self.overlay_bigmap_enabled,
                "overlay_minimap_pois_enabled": self.overlay_minimap_pois_enabled,
                "bigmap_poi_size": self.bigmap_poi_size,
                "minimap_poi_size": self.minimap_poi_size,
                "overlay_minimap_gps_enabled": self.overlay_minimap_gps_enabled,
                "debug_verbose_log": self.debug_verbose_log,
                "debug_attach_crops": self.debug_attach_crops,
                "auto_check_update": self.auto_check_update,
                "search_query": self.search_query,
                "active_groups": sorted(self.active_groups),
                "overlay_bigmap_routes_enabled": self.overlay_bigmap_routes_enabled,
                "overlay_minimap_routes_enabled": self.overlay_minimap_routes_enabled,
                "visible_route_ids": list(self.visible_route_ids),
                "hide_done": self.hide_done,
                "auto_verify_kibo_puzzle": self.auto_verify_kibo_puzzle,
                "auto_verify_chest_wumi": self.auto_verify_chest_wumi,
                "auto_verify_astraxiom": self.auto_verify_astraxiom,
            }

    def update_filters(
        self,
        *,
        overlay_enabled: bool | None = None,
        overlay_bigmap_enabled: bool | None = None,
        overlay_minimap_pois_enabled: bool | None = None,
        bigmap_poi_size: int | None = None,
        minimap_poi_size: int | None = None,
        overlay_minimap_gps_enabled: bool | None = None,
        active_groups: list[str] | None = None,
        overlay_bigmap_routes_enabled: bool | None = None,
        overlay_minimap_routes_enabled: bool | None = None,
        visible_route_ids: list[str] | None = None,
        hide_done: bool | None = None,
        auto_verify_kibo_puzzle: bool | None = None,
        auto_verify_chest_wumi: bool | None = None,
        auto_verify_astraxiom: bool | None = None,
        debug_verbose_log: bool | None = None,
        debug_attach_crops: bool | None = None,
        auto_check_update: bool | None = None,
        search_query: str | None = None,
    ) -> None:
        with self._lock:
            previous = self.get_filter_state()
            changed = False
            for key, value in (("overlay_enabled", overlay_enabled),
                               ("auto_check_update", auto_check_update),
                               ("debug_verbose_log", debug_verbose_log),
                               ("debug_attach_crops", debug_attach_crops),
                               ("overlay_bigmap_enabled", overlay_bigmap_enabled),
                               ("overlay_minimap_pois_enabled", overlay_minimap_pois_enabled),
                               ("overlay_minimap_gps_enabled", overlay_minimap_gps_enabled),
                               ("overlay_bigmap_routes_enabled", overlay_bigmap_routes_enabled),
                               ("overlay_minimap_routes_enabled", overlay_minimap_routes_enabled)):
                if value is not None and bool(value) != getattr(self, key):
                    setattr(self, key, bool(value))
                    changed = True
            for key, value in (("bigmap_poi_size", bigmap_poi_size), ("minimap_poi_size", minimap_poi_size)):
                if value is not None:
                    size = normalize_poi_size(value)
                    if size != getattr(self, key):
                        setattr(self, key, size)
                        changed = True
            if active_groups is not None and set(active_groups) != self.active_groups:
                self.active_groups = set(active_groups)
                changed = True
            if visible_route_ids is not None:
                normalized = self._normalize_visible_route_ids(visible_route_ids)
                if normalized != self.visible_route_ids:
                    self.visible_route_ids = normalized
                    changed = True
            if hide_done is not None and bool(hide_done) != self.hide_done:
                self.hide_done = bool(hide_done)
                changed = True
            if auto_verify_kibo_puzzle is not None and bool(auto_verify_kibo_puzzle) != self.auto_verify_kibo_puzzle:
                self.auto_verify_kibo_puzzle = bool(auto_verify_kibo_puzzle)
                changed = True
            if auto_verify_chest_wumi is not None and bool(auto_verify_chest_wumi) != self.auto_verify_chest_wumi:
                self.auto_verify_chest_wumi = bool(auto_verify_chest_wumi)
                changed = True
            if auto_verify_astraxiom is not None and bool(auto_verify_astraxiom) != self.auto_verify_astraxiom:
                self.auto_verify_astraxiom = bool(auto_verify_astraxiom)
                changed = True
            if search_query is not None and search_query.strip() != self.search_query:
                self.search_query = search_query.strip()
                changed = True
            if changed:
                try:
                    self._save_progress_unlocked(strict=True)
                except OSError:
                    self.active_groups = set(previous.pop("active_groups"))
                    for key, value in previous.items():
                        setattr(self, key, value)
                    raise
            if changed or debug_verbose_log is not None:
                diagnostics.sync_settings(self, verbose_changed=debug_verbose_log is not None)

    def set_group_enabled(self, group_id: str, enabled: bool) -> None:
        with self._lock:
            groups = self.active_groups | {group_id} if enabled else self.active_groups - {group_id}
            self.update_filters(active_groups=sorted(groups))

    def query_visible_pois_indexed(self, area_id: int) -> tuple[int, list[dict[str, Any]], np.ndarray, np.ndarray]:
        """Zero-allocation cached POI list + vectorized native_px/native_py float32 arrays for 120+ FPS rendering."""
        with self._lock:
            cached = self._visible_cache.get(area_id)
            if cached is not None and cached[0] == self._state_version:
                return cached
            items = self._build_visible_pois_unlocked(area_id)
            if items:
                npx_arr = np.array([it["npx"] for it in items], dtype=np.float32)
                npy_arr = np.array([it["npy"] for it in items], dtype=np.float32)
            else:
                npx_arr = np.empty(0, dtype=np.float32)
                npy_arr = np.empty(0, dtype=np.float32)
            entry = (self._state_version, items, npx_arr, npy_arr)
            self._visible_cache[area_id] = entry
            return entry

    def query_visible_pois(self, area_id: int) -> list[dict[str, Any]]:
        return self.query_visible_pois_indexed(area_id)[1]

    def _build_visible_pois_unlocked(self, area_id: int) -> list[dict[str, Any]]:
        pois = self.pois_by_area.get(area_id, [])
        q = self.search_query.lower()
        groups = self.active_groups
        hide_done = self.hide_done
        done_map = self.done_map
        ver_undone = self.verified_undone

        out: list[dict[str, Any]] = []
        for p in pois:
            if q:
                if q not in p.name.lower() and q not in p.category_label.lower() and q not in p.subtitle.lower():
                    continue
            elif p.group_id not in groups:
                continue

            done_rec = done_map.get(p.id)
            if hide_done and done_rec is not None:
                continue

            status = "undone"
            done_source = None
            if done_rec is not None:
                status = "done"
                done_source = done_rec.get("source", "manual")
            elif p.id in ver_undone:
                status = "verified_undone"

            out.append({
                "id": p.id,
                "group_id": p.group_id,
                "category": p.category,
                "category_label": p.category_label,
                "name": p.name,
                "wx": round(p.world_x, 2),
                "wy": round(p.world_y, 2),
                "wz": round(p.world_z, 2),
                "npx": round(p.native_px, 2),
                "npy": round(p.native_py, 2),
                "z7x": round(p.z7_px, 2),
                "z7y": round(p.z7_py, 2),
                "tier": p.tier,
                "subtitle": p.subtitle,
                "icon": p.icon_rel,
                "status": status,
                "done_source": done_source,
            })
        return out

    def stats_summary(self, area_id: int | None = None) -> dict[str, Any]:
        with self._lock:
            key = area_id if (area_id and area_id in self.pois_by_area) else None
            cached = self._stats_cache.get(key)
            if cached is not None and cached[0] == self._state_version:
                return cached[1]

            target_areas = [key] if key is not None else list(self.pois_by_area.keys())
            group_counts: dict[str, dict[str, int]] = {g["id"]: {"total": 0, "done": 0} for g in FILTER_GROUPS}
            for aid in target_areas:
                for p in self.pois_by_area.get(aid, []):
                    gc = group_counts.get(p.group_id)
                    if gc is not None:
                        gc["total"] += 1
                        if p.id in self.done_map:
                            gc["done"] += 1
            res = {
                "group_counts": group_counts,
                "total_done": (len(self.done_map) if key is None
                               else sum(count["done"] for count in group_counts.values())),
                # The automatic-verification feed and its undo action span all areas.
                "total_auto_done": sum(1 for r in self.done_map.values() if r.get("source") == "auto_minimap"),
                "total_verified_undone": len(self.verified_undone),
                "recent_auto": list(reversed(self.auto_history[-25:])),
            }
            self._stats_cache[key] = (self._state_version, res)
            return res
