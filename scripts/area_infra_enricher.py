#!/usr/bin/env python3
"""
愛媛の空き家パトロール：Google Maps API 周辺生活インフラ取得モジュール
- 地区名（愛媛県 + 市町名 + 地区名）を正規化し、ローカルキャッシュ `data/area_geo_cache.json`（TTL 180日）を優先参照。
- キャッシュ未命中時のみ Geocoding API → Places API (New) searchNearby → Routes API (TRAFFIC_UNAWARE) を呼び出す。
- 1バッチ実行あたりの新規API照会上限ストッパー（MAX_NEW_AREAS_PER_RUN = 20）を実装。
- Routes API 未有効化・エラー時はハバーサイン直線距離×1.3・時速35km換算へ自動フォールバック。
- APIキー未設定・エラー時も例外で落とさず安全にスキップする。
"""

import json
import math
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

import certifi

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = BASE_DIR / ".env"
AREA_CACHE_PATH = BASE_DIR / "data" / "area_geo_cache.json"

CACHE_TTL_DAYS = 180
MAX_NEW_AREAS_PER_RUN = 20
SSL_CTX = ssl.create_default_context(cafile=certifi.where())

# 地区名が地名ではなくカテゴリ名・非公開表現である場合のスキップ判定
NON_GEOGRAPHIC_AREA_WORDS = {
    "", "-", "ー", "不明", "非公開", "詳細非公開", "市内", "町内", "全域",
    "まち暮らし", "海暮らし", "山暮らし", "島暮らし", "里山暮らし",
}

PLACE_CATEGORIES = [
    ("supermarket", "最寄りスーパー", ["supermarket"], [3000.0, 10000.0, 20000.0]),
    ("convenience_store", "最寄りコンビニ", ["convenience_store"], [3000.0, 10000.0, 20000.0]),
    ("primary_school", "最寄り小学校", ["primary_school"], [3000.0, 10000.0, 20000.0]),
    ("medical", "最寄り医療機関", ["hospital", "doctor"], [3000.0, 10000.0, 20000.0]),
    ("station", "最寄り駅", ["train_station"], [3000.0, 10000.0]),
]

COMMON_EXCLUDE_KEYWORDS = ("駐車場", "駐輪場", "跡", "閉業", "ATM")
CATEGORY_EXCLUDE_KEYWORDS = {
    "primary_school": ("学童", "放課後", "児童クラブ", "PTA", "分校跡", "跡地", "閉校", "体育館", "プール"),
}


def load_env_file(env_path: Path = ENV_PATH) -> dict[str, str]:
    vals: dict[str, str] = {}
    if not env_path.exists():
        return vals
    for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        vals[k.strip()] = v.strip().strip('"').strip("'")
    return vals


def get_maps_api_key() -> str:
    key = (os.environ.get("GOOGLE_MAPS_API_KEY") or "").strip()
    if key:
        return key
    return load_env_file().get("GOOGLE_MAPS_API_KEY", "").strip()


def normalize_area_name(muni: str, raw_area: str) -> Optional[str]:
    """
    「愛媛県 + 市町名 + 地区名」の検索キーを正規化して返す。
    地区名が空欄・非公開・カテゴリ名のみの場合は None を返し安全にスキップさせる。
    """
    muni_c = (muni or "").strip()
    area = (raw_area or "").replace("\u3000", " ").strip()
    if not muni_c or not area:
        return None
    if area in NON_GEOGRAPHIC_AREA_WORDS or area == muni_c or area == f"{muni_c}内":
        return None

    # 「伯方地区 伯方町木浦」「大洲地域  東大洲」「内子エリア 内子町内子2439番地」などを整理
    area = re.sub(r"\s+", " ", area)
    # 先頭の「〇〇地区」「〇〇地域」「〇〇エリア」等の括弧・プレフィックスを除去（後ろに具体地名がある場合）
    m_pref = re.match(r"^(?:[^\s]+(?:地区|地域|エリア)(?:（[^）]*）)?)\s+(.+)$", area)
    if m_pref and m_pref.group(1).strip():
        area = m_pref.group(1).strip()

    # 番地数字の末尾詳細（個人情報・表記揺れ防止のため町・大字レベルに丸める）
    area = re.sub(r"[0-9０-９\-ー－]+番地?.*$", "", area).strip()
    # 市町名が重複していれば除去
    if area.startswith(muni_c):
        area = area[len(muni_c):].strip()
    if area.startswith("愛媛県"):
        area = area[len("愛媛県"):].strip()

    if not area or area in NON_GEOGRAPHIC_AREA_WORDS:
        return None

    return f"愛媛県{muni_c}{area}"


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _http_json(url: str, payload: Optional[dict] = None, headers: Optional[dict] = None, timeout: int = 15) -> dict:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
        return json.loads(resp.read().decode("utf-8"))


class AreaInfraEnricher:
    def __init__(
        self,
        cache_path: Path = AREA_CACHE_PATH,
        ttl_days: int = CACHE_TTL_DAYS,
        max_new_areas: int = MAX_NEW_AREAS_PER_RUN,
        api_key: Optional[str] = None,
    ):
        self.cache_path = cache_path
        self.ttl_days = ttl_days
        self.max_new_areas = max_new_areas
        self.api_key = api_key if api_key is not None else get_maps_api_key()
        self.cache = self._load_cache()
        self.new_areas_fetched = 0
        self.stats = {
            "cache_hits": 0,
            "skipped": 0,
            "limit_stopped": 0,
            "geocoding_calls": 0,
            "places_calls": 0,
            "routes_calls": 0,
            "routes_fallbacks": 0,
            "errors": 0,
        }

    def total_api_calls(self) -> int:
        return self.stats["geocoding_calls"] + self.stats["places_calls"] + self.stats["routes_calls"]

    def _load_cache(self) -> dict:
        if self.cache_path.exists():
            try:
                return json.loads(self.cache_path.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def _save_cache(self):
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(self.cache, ensure_ascii=False, indent=2), encoding="utf-8")

    def _is_cache_valid(self, entry: dict) -> bool:
        fetched = entry.get("fetched_at")
        if not fetched:
            return False
        try:
            dt = date.fromisoformat(fetched[:10])
            return (date.today() - dt) <= timedelta(days=self.ttl_days)
        except Exception:
            return False

    def _geocode(self, address: str) -> Optional[tuple[float, float]]:
        params = urllib.parse.urlencode({
            "address": address,
            "language": "ja",
            "region": "jp",
            "key": self.api_key,
        })
        url = f"https://maps.googleapis.com/maps/api/geocode/json?{params}"
        self.stats["geocoding_calls"] += 1
        res = _http_json(url)
        if res.get("status") != "OK" or not res.get("results"):
            return None
        loc = res["results"][0]["geometry"]["location"]
        return float(loc["lat"]), float(loc["lng"])

    def _search_nearby(
        self,
        lat: float,
        lng: float,
        included_types: list[str],
        radii: list[float],
        cat_key: str = "",
    ) -> Optional[dict]:
        url = "https://places.googleapis.com/v1/places:searchNearby"
        headers = {
            "X-Goog-Api-Key": self.api_key,
            "X-Goog-FieldMask": "places.displayName,places.location",
        }
        excl_words = COMMON_EXCLUDE_KEYWORDS + CATEGORY_EXCLUDE_KEYWORDS.get(cat_key, ())
        fallback_candidate = None

        for radius in radii:
            payload = {
                "includedTypes": included_types,
                "maxResultCount": 5,
                "rankPreference": "DISTANCE",
                "languageCode": "ja",
                "locationRestriction": {
                    "circle": {
                        "center": {"latitude": lat, "longitude": lng},
                        "radius": radius,
                    }
                },
            }
            self.stats["places_calls"] += 1
            try:
                res = _http_json(url, payload=payload, headers=headers)
            except Exception:
                self.stats["errors"] += 1
                return None
            places = res.get("places") or []
            for p_item in places:
                name = (p_item.get("displayName") or {}).get("text") or ""
                loc = p_item.get("location") or {}
                if not (name and "latitude" in loc and "longitude" in loc):
                    continue
                cand = {
                    "name": name,
                    "lat": float(loc["latitude"]),
                    "lng": float(loc["longitude"]),
                }
                if fallback_candidate is None:
                    fallback_candidate = cand
                if any(w in name for w in excl_words):
                    continue
                return cand
        return fallback_candidate

    def _search_ic_fallback(self, lat: float, lng: float, muni: str) -> Optional[dict]:
        """半径10km以内に駅がない場合、最寄りの高速ICをPlaces searchTextで1回だけ補完検索する"""
        url = "https://places.googleapis.com/v1/places:searchText"
        headers = {
            "X-Goog-Api-Key": self.api_key,
            "X-Goog-FieldMask": "places.displayName,places.location",
        }
        payload = {
            "textQuery": f"愛媛県 {muni} インターチェンジ IC",
            "languageCode": "ja",
            "maxResultCount": 1,
            "locationBias": {
                "circle": {
                    "center": {"latitude": lat, "longitude": lng},
                    "radius": 20000.0,
                }
            },
        }
        self.stats["places_calls"] += 1
        try:
            res = _http_json(url, payload=payload, headers=headers)
        except Exception:
            self.stats["errors"] += 1
            return None
        places = res.get("places") or []
        if not places:
            return None
        p0 = places[0]
        name = (p0.get("displayName") or {}).get("text") or ""
        loc = p0.get("location") or {}
        if name and ("IC" in name or "インター" in name or "スマート" in name) and "latitude" in loc:
            dist_km = haversine_km(lat, lng, float(loc["latitude"]), float(loc["longitude"]))
            if dist_km <= 25.0:
                return {
                    "name": name,
                    "lat": float(loc["latitude"]),
                    "lng": float(loc["longitude"]),
                }
        return None

    def _compute_drive_route(self, lat1: float, lng1: float, lat2: float, lng2: float) -> tuple[float, int, bool]:
        """
        Routes API (TRAFFIC_UNAWARE) で車移動距離(km)と所要時間(分)を取得。
        未有効化・エラー時はハバーサイン×1.3・時速35km換算へフォールバック。
        戻り値: (distance_km, duration_min, is_fallback)
        """
        url = "https://routes.googleapis.com/directions/v2:computeRoutes"
        headers = {
            "X-Goog-Api-Key": self.api_key,
            "X-Goog-FieldMask": "routes.distanceMeters,routes.duration",
        }
        payload = {
            "origin": {"location": {"latLng": {"latitude": lat1, "longitude": lng1}}},
            "destination": {"location": {"latLng": {"latitude": lat2, "longitude": lng2}}},
            "travelMode": "DRIVE",
            "routingPreference": "TRAFFIC_UNAWARE",
            "languageCode": "ja",
        }
        self.stats["routes_calls"] += 1
        try:
            res = _http_json(url, payload=payload, headers=headers)
            routes = res.get("routes") or []
            if routes:
                r0 = routes[0]
                dist_m = float(r0.get("distanceMeters") or 0)
                dur_s = float(str(r0.get("duration") or "0s").rstrip("s"))
                if dist_m > 0 and dur_s > 0:
                    return round(dist_m / 1000.0, 1), max(1, int(round(dur_s / 60.0))), False
        except Exception:
            pass

        # フォールバック計算（直線距離×1.3倍・平均時速35km）
        self.stats["routes_fallbacks"] += 1
        straight_km = haversine_km(lat1, lng1, lat2, lng2)
        est_km = round(max(0.2, straight_km * 1.3), 1)
        est_min = max(1, int(round((est_km / 35.0) * 60.0)))
        return est_km, est_min, True

    def get_area_infra(self, muni: str, raw_area: str) -> dict:
        area_key = normalize_area_name(muni, raw_area)
        if not area_key:
            self.stats["skipped"] += 1
            return {
                "status": "skipped",
                "area_key": "",
                "reason": "地区情報非公開のためマップ計測対象外",
                "facilities": {},
            }

        # 1. キャッシュ確認（180日以内ならAPIコール0回）
        cached = self.cache.get(area_key)
        if cached and self._is_cache_valid(cached):
            self.stats["cache_hits"] += 1
            return cached

        maps_search_url = f"https://www.google.com/maps/search/?api=1&query={urllib.parse.quote(area_key)}"

        # 2. APIキー未設定ガード
        if not self.api_key:
            self.stats["skipped"] += 1
            return {
                "status": "no_api_key",
                "area_key": area_key,
                "maps_url": maps_search_url,
                "facilities": {},
            }

        # 3. バッチ上限ストッパー
        if self.new_areas_fetched >= self.max_new_areas:
            self.stats["limit_stopped"] += 1
            return {
                "status": "limit_reached",
                "area_key": area_key,
                "maps_url": maps_search_url,
                "facilities": {},
            }

        self.new_areas_fetched += 1
        try:
            coords = self._geocode(area_key)
        except Exception:
            self.stats["errors"] += 1
            coords = None

        if not coords:
            return {
                "status": "geocode_failed",
                "area_key": area_key,
                "maps_url": maps_search_url,
                "facilities": {},
            }

        lat, lng = coords
        facilities: dict[str, dict] = {}
        for cat_key, label, types, radii in PLACE_CATEGORIES:
            place = self._search_nearby(lat, lng, types, radii, cat_key=cat_key)
            eff_label = label
            if not place and cat_key == "station":
                place = self._search_ic_fallback(lat, lng, muni)
                if place:
                    eff_label = "最寄り高速IC"
            if place:
                dist_km, dur_min, is_fb = self._compute_drive_route(lat, lng, place["lat"], place["lng"])
                facilities[cat_key] = {
                    "label": eff_label,
                    "name": place["name"],
                    "distance_km": dist_km,
                    "duration_min": dur_min,
                    "is_fallback_route": is_fb,
                }

        entry = {
            "status": "ok",
            "area_key": area_key,
            "lat": round(lat, 6),
            "lng": round(lng, 6),
            "maps_url": maps_search_url,
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "facilities": facilities,
        }
        self.cache[area_key] = entry
        self._save_cache()
        return entry


def format_infra_markdown(infra: dict) -> list[str]:
    """取得済みインフラ辞書をnote用Markdown箇条書きブロックへ整形する"""
    if not infra or infra.get("status") != "ok":
        return []
    facilities = infra.get("facilities") or {}
    if not facilities:
        return []

    lines = ["**📍 暮らしの距離感（地区中心からの目安／Google Maps調べ）**"]
    order = ["supermarket", "convenience_store", "primary_school", "medical", "station"]
    for k in order:
        item = facilities.get(k)
        if not item:
            continue
        lines.append(
            f"- {item['label']}：{item['name']}（車で約{item['duration_min']}分／約{item['distance_km']}km）"
        )
    lines.append("（※取得できた項目のみ表示。番地非公開のため地区中心からの目安です）")
    return lines
