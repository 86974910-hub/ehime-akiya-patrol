#!/usr/bin/env python3
"""
愛媛の空き家パトロール：
1. 価格・全角数字・行政サイト由来ノイズの正規化
2. 自社DB（data/ehime_akiya_db.csv）を用いた市町別相場比較（無料・ローカル計算）
3. Gemini API（軽量Flash系）＋ローカルキャッシュ（data/property_ai_cache.json）による
   「パトロール隊の現実チェック（行間翻訳）」自動生成（API未設定時は高精度ルールベースへ自動フォールバック）
4. 日次・週次note下書き共通の物件カードMarkdownフォーマッター
"""

import csv
import hashlib
import json
import os
import re
import ssl
import statistics
import unicodedata
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Optional

import certifi

from area_infra_enricher import AreaInfraEnricher, format_infra_markdown, load_env_file

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "data" / "ehime_akiya_db.csv"
AI_CACHE_PATH = BASE_DIR / "data" / "property_ai_cache.json"

MAX_NEW_AI_CALLS_PER_RUN = 20
GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_FALLBACK_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.8-flash",
)
SSL_CTX = ssl.create_default_context(cafile=certifi.where())

TOYO = {"四国中央市", "新居浜市", "西条市", "今治市", "上島町"}
CHUYO = {"松山市", "伊予市", "東温市", "久万高原町", "松前町", "砥部町"}
NANYO = {"大洲市", "八幡浜市", "西予市", "宇和島市", "内子町", "伊方町", "松野町", "鬼北町", "愛南町"}


def get_region(muni: str) -> str:
    if muni in TOYO:
        return "東予"
    if muni in CHUYO:
        return "中予"
    if muni in NANYO:
        return "南予"
    return "その他"


def normalize_digits_and_symbols(text: str) -> str:
    """全角数字・全角カンマ・全角ピリオド・全角スペース等を半角へ正規化する"""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text)
    s = s.replace("\u3000", " ")
    # 「昭和 55 年」「12 年間」「約 2m」「680 万円」などの不要な空白を詰める
    s = re.sub(r"([昭和平成令和大正明治約築])\s+(\d)", r"\1\2", s)
    s = re.sub(r"(\d)\s+(年|年間|万円|円|m|㎡|台|LDK|DK|K|R)", r"\1\2", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def clean_description_noise(text: str) -> str:
    """行政サイト由来の記号ゴミ（/ ・の連続、|、不要空白）をクリーンアップする"""
    if not text:
        return ""
    s = normalize_digits_and_symbols(text)
    s = s.replace("|", "／").replace("｜", "・")
    # 「 / ・」「 / 」のノイズ整理
    s = re.sub(r"\s*/\s*・\s*", "。", s)
    s = re.sub(r"\s*/\s*", "／", s)
    s = re.sub(r"。\s*・\s*", "。", s)
    s = re.sub(r"\s+・\s*", "。", s)
    s = re.sub(r"^・+", "", s)
    s = re.sub(r"。{2,}", "。", s)
    s = re.sub(r"／{2,}", "／", s)
    return s.strip(" ／・")


def infer_kind(raw_kind: str, raw_price: str) -> str:
    k = normalize_digits_and_symbols(raw_kind or "")
    p = normalize_digits_and_symbols(raw_price or "")
    if "賃貸" in k or "賃貸" in p or "月額" in p or "/月" in p or "家賃" in p:
        return "賃貸"
    if "売却" in k or "売買" in k or "売却" in p or "売買" in p:
        return "売買"
    # 価格帯からの推定（10万円未満で「万円」でない場合は賃貸の可能性もあるが、デフォルト売買）
    return "売買"


def parse_price_man(raw_price: str) -> Optional[float]:
    """価格文字列から「万円」単位の数値を抽出（例: 売却：５００，０００円 → 50.0, 3,500万円 → 3500.0）"""
    if not raw_price:
        return None
    s = normalize_digits_and_symbols(raw_price)
    if any(w in s for w in ("相談", "未定", "交渉", "応談")) and not re.search(r"\d", s):
        return None

    m_man = re.search(r"(\d+(?:,\d+)*(?:\.\d+)?)\s*万円", s)
    if m_man:
        val = float(m_man.group(1).replace(",", ""))
        return val

    m_yen = re.search(r"(\d+(?:,\d+)*)\s*円", s)
    if m_yen:
        yen = float(m_yen.group(1).replace(",", ""))
        return yen / 10000.0

    return None


def _fmt_num(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return f"{int(round(val)):,}"
    return f"{val:,.2f}".rstrip("0").rstrip(".")


def normalize_price_display(raw_price: str, kind: str = "") -> str:
    """
    価格表記を全角→半角正規化し、見出し途中で崩れない読みやすい日本語表記へ変換する。
    例:
      売却：５００，０００円 -> 50万円
      3,500,000円 -> 350万円
      ７５４.８万円 -> 754.8万円
      賃貸：45,000円 -> 月額45,000円（または 4.5万円）
    """
    if not raw_price:
        return "価格要相談"
    s = normalize_digits_and_symbols(raw_price)
    eff_kind = kind or infer_kind("", s)

    # 先頭の「売却:」「売買:」「賃貸:」プレフィックスを除去
    s_body = re.sub(r"^(?:売却|売買|賃貸)\s*[:：]\s*", "", s).strip()
    if not s_body or s_body == "-":
        return "価格要相談"

    man = parse_price_man(s_body)
    if man is None:
        return s_body

    if eff_kind == "賃貸":
        yen = int(round(man * 10000))
        if yen < 100000:
            return f"月額{yen:,}円"
        return f"月額{_fmt_num(man)}万円"

    # 売買
    if man >= 1.0:
        return f"{_fmt_num(man)}万円"
    yen = int(round(man * 10000))
    return f"{yen:,}円"


class MarketComparator:
    """自社DB（data/ehime_akiya_db.csv）から市町×種別の中央値と件数をローカル計算する"""

    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = db_path
        self.prices_by_key: dict[tuple[str, str], list[float]] = {}
        self.db_index: dict[tuple[str, str], dict] = {}
        self._load()

    def _load(self):
        if not self.db_path.exists():
            return
        with open(self.db_path, encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                muni = (r.get("自治体名") or "").strip()
                pid = (r.get("物件ID") or "").strip()
                if muni and pid:
                    self.db_index[(muni, pid)] = r
                kind = infer_kind(r.get("種別", ""), r.get("価格", ""))
                man = parse_price_man(r.get("価格", ""))
                if muni and man is not None and man > 0:
                    self.prices_by_key.setdefault((muni, kind), []).append(man)

    def lookup_db_row(self, muni: str, pid: str) -> dict:
        return self.db_index.get((muni, pid), {})

    def compare(self, muni: str, kind: str, raw_price: str) -> str:
        prices = self.prices_by_key.get((muni, kind), [])
        n = len(prices)
        if n < 3:
            return f"同市町の{kind}掲載数が少ない希少枠（現在{n}件）"

        med = statistics.median(prices)
        med_str = f"{_fmt_num(med)}万円" if kind == "売買" or med >= 10 else f"{int(round(med * 10000)):,}円"
        target = parse_price_man(raw_price)
        if target is None or target <= 0:
            return f"{muni}の{kind}中央値は{med_str}（母数{n}件）"

        ratio = target / med if med > 0 else 1.0
        if ratio <= 0.55:
            band = "大幅割安帯"
        elif ratio <= 0.85:
            band = "割安帯"
        elif ratio <= 1.20:
            band = "相場並み"
        else:
            band = "やや高め（状態・広さ重視帯）"
        return f"{muni}の{kind}中央値 {med_str}（{n}件）と比較して{band}"


def _get_gemini_api_key() -> str:
    for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = (os.environ.get(k) or "").strip()
        if val:
            return val
    env = load_env_file()
    for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        if env.get(k):
            return env[k].strip()
    return ""


def _rule_based_reality_check(
    muni: str,
    area: str,
    kind: str,
    norm_price: str,
    clean_desc: str,
    built: str = "",
    land_area: str = "",
    bldg_area: str = "",
) -> dict:
    """
    Gemini API未設定・エラー時の誠実なローカル行間翻訳フォールバック。
    公式説明文にある事実のみから「注意点」と「向いている人」を簡潔に整理する。
    """
    if len(clean_desc) < 15:
        return {
            "caution": "公式ページ上の詳細情報が少ないため、自治体窓口への詳細資料請求や現地確認が必須です。",
            "best_for": "まずはエリアや価格帯を優先して候補を広く集め、窓口へ直接問い合わせて条件を詰められる方。",
            "source": "short_default",
        }

    cautions = []
    fits = []

    if re.search(r"再建築不可", clean_desc):
        cautions.append("再建築不可となる可能性が高く、将来的な建て替え前提での検討は難しいため事前確認が必須です")
    if re.search(r"解体.*高額|鉄筋コンクリート|RC造", clean_desc):
        cautions.append("鉄筋コンクリート造（RC造）は解体時に高額な費用がかかる見込みのため、撤去リスクも含めた予算設計が必要です")
    if re.search(r"(\d+)年間?未使用|(\d+)年利用していない|空き家期間", clean_desc):
        m_u = re.search(r"(\d+)年(?:間)?(?:未使用|利用していない)", clean_desc)
        span = f"{m_u.group(1)}年間の" if m_u else "長期の"
        cautions.append(f"{span}未使用期間があるため、給排水・電気など設備や内装の改修費を厚めに見積もっておく必要があります")
    if re.search(r"道路より.*低|高低差|進入路.*狭|幅員.*狭|乗り入れ.*制限|資材搬入", clean_desc):
        cautions.append("道路との高低差や進入路の狭さにより、普通車の乗り入れや改修時の資材搬入に制限が出る点に要注意です")
    if re.search(r"土砂災害|津波|浸水|ハザード", clean_desc):
        cautions.append("土砂災害警戒区域等の指定があるため、ハザードマップと避難経路を必ず確認してください")
    if re.search(r"大規模.*(?:修繕|補修)|大幅.*(?:修繕|補修)", clean_desc):
        cautions.append("大規模な修繕が必要とされており、物件価格とは別にまとまったリフォーム予算が必要です")
    elif re.search(r"多少.*(?:修繕|補修)|補修.*必要|修繕必要", clean_desc):
        cautions.append("多少の補修が必要（入居者負担）のため、水回りや屋根の状態を現地で確かめておくと安心です")
    if re.search(r"駐車場[:：]?\s*無|駐車場.*なし", clean_desc):
        cautions.append("敷地内駐車場がないため、近隣の月極駐車場や停め場所の確保可否を事前に確認する必要があります")

    if not cautions:
        cautions.append("公式ページ上の記載だけでは前面道路の幅や日当たり・周辺環境まで判断しにくいため、現地確認をおすすめします")

    # 向いている人
    if re.search(r"山間部|自然豊か", clean_desc) and re.search(r"鉄筋コンクリート|RC造|再建築不可", clean_desc):
        fits.append("初期購入費を極力抑えつつ、軽自動車前提で静かな山間部の拠点・DIYベースを気長に楽しみたい方")
    elif re.search(r"修繕[:：]?不要|補修不要|リフォーム済|改装済", clean_desc):
        fits.append("大きな改修の手間や追加費用を抑え、購入後スムーズに愛媛での暮らしを始めたい方")
    elif re.search(r"畑|農地|菜園|庭有|庭あり|暖炉", clean_desc):
        fits.append("家庭菜園や庭でのアウトドアなど、郊外・田舎ならではの広い敷地を活かした暮らしをしたい方")
    elif re.search(r"島|海|港|伯方|大三島|上島", f"{area} {clean_desc}"):
        fits.append("瀬戸内の島しょ部・海辺エリアで、静かな二拠点生活や移住拠点を探している方")
    else:
        fits.append(f"{muni}エリアで予算を抑えながら、自分のペースで改修や暮らしづくりを進めたい方")

    return {
        "caution": "。".join(cautions[:2]) + "。",
        "best_for": fits[0] + "。",
        "source": "rule_fallback",
    }


class PropertyRealityChecker:
    def __init__(
        self,
        cache_path: Path = AI_CACHE_PATH,
        max_new_calls: int = MAX_NEW_AI_CALLS_PER_RUN,
        api_key: Optional[str] = None,
    ):
        self.cache_path = cache_path
        self.max_new_calls = max_new_calls
        self.api_key = api_key if api_key is not None else _get_gemini_api_key()
        self.cache = self._load_cache()
        self.new_calls = 0
        self.stats = {
            "cache_hits": 0,
            "gemini_calls": 0,
            "rule_fallbacks": 0,
            "short_defaults": 0,
            "limit_stopped": 0,
        }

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

    def _call_gemini(self, prompt: str) -> Optional[dict]:
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": 1024,
                "responseMimeType": "application/json",
            },
        }
        body_bytes = json.dumps(payload).encode("utf-8")
        for model_name in GEMINI_FALLBACK_MODELS:
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model_name}:generateContent?key={self.api_key}"
            )
            req = urllib.request.Request(
                url,
                data=body_bytes,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            self.stats["gemini_calls"] += 1
            try:
                with urllib.request.urlopen(req, timeout=25, context=SSL_CTX) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                txt = data["candidates"][0]["content"]["parts"][0]["text"]
                parsed = json.loads(txt)
                caution = (parsed.get("caution") or "").strip()
                best_for = (parsed.get("best_for") or "").strip()
                if caution and best_for:
                    return {"caution": caution, "best_for": best_for, "source": model_name}
            except Exception as e:
                self.stats["last_error"] = str(e)
                continue
        return None

    def analyze(
        self,
        muni: str,
        pid: str,
        area: str,
        kind: str,
        norm_price: str,
        raw_desc: str,
        built: str = "",
        land_area: str = "",
        bldg_area: str = "",
    ) -> dict:
        clean_desc = clean_description_noise(raw_desc)
        desc_hash = hashlib.sha256(
            f"{clean_desc}|{built}|{land_area}|{bldg_area}|{norm_price}".encode("utf-8")
        ).hexdigest()[:12]
        cache_key = f"{muni}:{pid}:{desc_hash}"

        cached = self.cache.get(cache_key)
        if cached and cached.get("caution") and cached.get("best_for"):
            self.stats["cache_hits"] += 1
            return cached

        # 説明文が極端に短い場合はAPIを叩かず簡潔定型文
        if len(clean_desc) < 15:
            self.stats["short_defaults"] += 1
            res = _rule_based_reality_check(muni, area, kind, norm_price, clean_desc, built, land_area, bldg_area)
            entry = {**res, "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
            self.cache[cache_key] = entry
            self._save_cache()
            return entry

        result = None
        if self.api_key and self.new_calls < self.max_new_calls:
            self.new_calls += 1
            prompt = (
                "あなたは愛媛県の空き家バンクを毎日巡回する誠実な地元リサーチャーです。\n"
                "以下の公式情報だけをもとに、行政の硬い表現の行間を移住検討者向けに分かりやすく整理してください。\n"
                "【厳守】誇張・根拠のない推測での断定・不動産仲介的な投資助言は一切禁止。公式情報の事実のみをベースにすること。\n"
                "JSON形式で {\"caution\": \"...\", \"best_for\": \"...\"} のみ出力してください。\n"
                "- caution（注意点）: 現地確認や予算見積りで必ず押さえておくべきハードル（2〜3行以内・110文字程度まで）\n"
                "- best_for（向いている人）: この条件が逆にメリットになる暮らし方・移住者像（1〜2行以内・70文字程度まで）\n\n"
                f"自治体・地区: {muni} {area}\n"
                f"種別・価格: {kind} {norm_price}\n"
                f"築年・面積: 築{built or '不明'} / 土地{land_area or '不明'} / 建物{bldg_area or '不明'}\n"
                f"公式説明文: {clean_desc}\n"
            )
            result = self._call_gemini(prompt)
        elif self.api_key and self.new_calls >= self.max_new_calls:
            self.stats["limit_stopped"] += 1

        if not result:
            self.stats["rule_fallbacks"] += 1
            result = _rule_based_reality_check(muni, area, kind, norm_price, clean_desc, built, land_area, bldg_area)

        entry = {**result, "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        self.cache[cache_key] = entry
        self._save_cache()
        return entry


def build_overview_line(layout: str, built: str, land_area: str, bldg_area: str) -> str:
    parts = []
    if layout and layout not in ("-", "公式ページ参照"):
        parts.append(normalize_digits_and_symbols(layout))
    if built:
        parts.append(f"築年：{normalize_digits_and_symbols(built)}")
    if land_area:
        parts.append(f"土地：{normalize_digits_and_symbols(land_area)}")
    if bldg_area:
        parts.append(f"建物：{normalize_digits_and_symbols(bldg_area)}")
    return " ／ ".join(parts) if parts else "公式ページ参照"


def render_property_card(
    change_row: dict,
    comparator: MarketComparator,
    infra_enricher: AreaInfraEnricher,
    reality_checker: PropertyRealityChecker,
    today_str: str = "",
) -> list[str]:
    """
    新・物件カードフォーマット（note Markdown）を1物件分生成する。
    「【地元民の本音メモ（追記欄）】」は完全廃止し、
    「📍 暮らしの距離感」と「🔍 パトロール隊の現実チェック」を自動出力する。
    """
    muni = (change_row.get("自治体名") or "").strip()
    region = get_region(muni)
    pid = (change_row.get("物件ID") or "番号なし").strip()
    raw_area = (change_row.get("地区名") or "").strip()
    area_disp = normalize_digits_and_symbols(raw_area) if raw_area else f"{muni}内"
    ctype = (change_row.get("変動種別") or "新着").strip()
    url = (change_row.get("詳細URL") or "").strip()
    first_date = (change_row.get("初回取得日") or change_row.get("検知日") or today_str).strip()
    elapsed = (change_row.get("経過日数") or "").strip()
    det_date = (change_row.get("検知日") or today_str).strip()

    db_row = comparator.lookup_db_row(muni, pid)
    raw_kind = db_row.get("種別") or ""
    raw_price = change_row.get("新価格") if ctype != "募集終了" else change_row.get("旧価格")
    if not raw_price or raw_price == "-":
        raw_price = db_row.get("価格") or ""
    kind = infer_kind(raw_kind, raw_price)
    norm_price = normalize_price_display(raw_price, kind)

    layout = (change_row.get("間取り") or db_row.get("間取り") or "").strip()
    built = (db_row.get("築年数") or "").strip()
    land_area = (db_row.get("土地面積") or "").strip()
    bldg_area = (db_row.get("建物面積") or "").strip()
    overview = build_overview_line(layout, built, land_area, bldg_area)
    raw_desc = (change_row.get("特記事項") or db_row.get("特記事項") or "").strip()

    # 1. 自社DB相場比較
    market_note = comparator.compare(muni, kind, raw_price)

    # 2. タイトル＆基本スペック
    if ctype == "新着":
        heading = f"### 【{muni}・{area_disp}】物件番号 {pid}（新着・{kind}：{norm_price}）"
        price_line = f"- **募集価格**：{kind} **{norm_price}**（初回確認日：{first_date}／{market_note}）"
    elif ctype in ("値下げ", "価格改定"):
        old_p = normalize_price_display(change_row.get("旧価格") or "", kind)
        diff_p = normalize_digits_and_symbols(change_row.get("価格差") or "価格改定")
        heading = f"### 【{muni}・{area_disp}】物件番号 {pid}（{ctype}・{kind}：{norm_price}）"
        price_line = (
            f"- **募集価格**：{kind} {old_p} → **{norm_price}**（変動幅：{diff_p}／"
            f"初回確認日：{first_date}・経過{elapsed}／{market_note}）"
        )
    else:
        heading = f"### 【{muni}・{area_disp}】物件番号 {pid}（募集終了・掲載 {elapsed or '-'}）"
        price_line = (
            f"- **最終確認価格**：{kind} **{norm_price}**（初回確認日：{first_date}から"
            f"**{elapsed or '-'}**で募集終了／検知日：{det_date}／{market_note}）"
        )

    lines = [
        heading,
        "",
        f"- **エリア**：{muni}（{region}エリア）{area_disp}",
        price_line,
        f"- **間取り・概要**：{overview}",
        f"- **公式ページ**：[自治体空き家バンクの詳細ページを見る]({url})",
        "",
    ]

    # 3. Google Maps 暮らしの距離感（新着・値下げ物件に付与。募集終了はスキップしてAPI節約）
    if ctype != "募集終了":
        infra = infra_enricher.get_area_infra(muni, raw_area)
        infra_lines = format_infra_markdown(infra)
        if infra_lines:
            lines.extend(infra_lines)
            lines.append("")

    # 4. パトロール隊の現実チェック（公式情報より自動整理）
    check = reality_checker.analyze(
        muni=muni,
        pid=pid,
        area=area_disp,
        kind=kind,
        norm_price=norm_price,
        raw_desc=raw_desc,
        built=built,
        land_area=land_area,
        bldg_area=bldg_area,
    )
    lines.extend([
        "**🔍 パトロール隊の現実チェック（公式情報より自動整理）**",
        f"- **注意点**：{check['caution']}",
        f"- **向いている人**：{check['best_for']}",
        "- *※番地非公開のため、実際の前面道路の幅・車の進入しやすさ・日当たりなどが気になる場合は「現地代理下見（通常1万円／note会員8,000円）」でスマホ動画レポートをお届けできます。*",
        "",
    ])
    return lines
