#!/usr/bin/env python3
"""
愛媛の空き家パトロール：note.com 自動下書き保存スクリプト（公開ボタンは絶対に押さない）
※ SSママ等既存環境とは完全に独立した専用ブラウザプロファイル（.chrome_profile）のみを使用する。

【リッチテキスト＆クリーン整形仕様（SSママ知見＋noteネイティブ対応）】
- パイプ記号（| / ｜）による擬似テーブルやMarkdown表の残骸を完全排除（安全ガード付き）
- Markdownの見出し（## / ###）、太字（**...**）、箇条書き（- ）、引用（> ）、区切り線（---）、リンクを
  noteのProseMirrorエディタがネイティブHTML（<h2>, <h3>, <strong>, <ul><li>, <blockquote>, <hr>, <a>）として
  確実に解釈・装飾する方式で流し込む。
"""

import argparse
import html
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import List, Tuple
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent.parent
PROFILE_DIR = BASE_DIR / ".chrome_profile"
DRAFTS_DIR = BASE_DIR / "drafts"
LOGS_DIR = BASE_DIR / "logs"

INLINE_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
URL_TOKEN_RE = re.compile(r"(https?://[^\s\)\]>]+)")
BOLD_TOKEN_RE = re.compile(r"\*\*([^*\n]+?)\*\*")
TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*$")


def log(msg: str):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def extract_title_and_body_from_md(md_text: str) -> Tuple[str, str]:
    lines = md_text.strip().splitlines()
    if not lines:
        raise ValueError("Markdownファイルが空です。")
    first = re.sub(r"^#+\s*", "", lines[0]).strip().replace("**", "")
    body_lines = lines[1:] if len(lines) > 1 else []
    body = "\n".join(body_lines).strip()
    # daily_YYYYMMDD.md のように「## 1. X・Threads投稿案」「## 2. note記事用本文」に分かれている場合はnote本文のみ抽出
    m_note_sec = re.search(r"##\s*2\.\s*note記事用本文[^\n]*\n+([\s\S]*)", body)
    if m_note_sec:
        body = m_note_sec.group(1).strip()
    return first, body


def sanitize_no_pipe_tables(text: str) -> str:
    """
    万が一原稿にパイプ記号（| や ｜）の表や擬似テーブルが含まれていても、
    パイプ記号を一切残さず自然な箇条書き・読点区切りへクレンジングする安全ガード。
    """
    if not text:
        return ""
    out_lines: List[str] = []
    for raw in text.splitlines():
        s = raw.strip()
        if TABLE_SEP_RE.match(s):
            continue
        if s.startswith("|") and s.endswith("|") and s.count("|") >= 2:
            cells = [c.strip() for c in s.strip("|").split("|") if c.strip() and c.strip() != "-"]
            if cells:
                out_lines.append("- " + " ／ ".join(cells))
            continue
        # 行内のパイプ記号（| / ｜）も自然な区切り（／ または ・）へ変換
        cleaned = raw.replace("|", "／").replace("｜", "・")
        out_lines.append(cleaned)
    return "\n".join(out_lines)


def render_inline_html(text: str) -> str:
    """
    行内の太字 `**...**`、Markdownリンク `[ラベル](URL)`、裸のURL `https://...` を
    リッチテキストHTML（<strong>, <a href="...">）に変換する。
    """
    # まずプレースホルダに退避しながらHTMLエスケープ
    tokens: List[str] = []

    def _stash(html_fragment: str) -> str:
        idx = len(tokens)
        tokens.append(html_fragment)
        return f"\x00TOK{idx}\x00"

    # 1. Markdownリンク [label](url) -> <a>
    def _repl_md_link(m: re.Match) -> str:
        label_raw = m.group(1).strip()
        url_raw = m.group(2).strip()
        # ラベル内の **太字** も反映
        label_escaped = html.escape(label_raw)
        label_html = BOLD_TOKEN_RE.sub(r"<strong>\1</strong>", label_escaped)
        url_escaped = html.escape(url_raw, quote=True)
        return _stash(f'<a href="{url_escaped}" target="_blank" rel="noopener noreferrer">{label_html}</a>')

    work = INLINE_MD_LINK_RE.sub(_repl_md_link, text)

    # 2. 裸のURL -> <a>
    def _repl_bare_url(m: re.Match) -> str:
        u = m.group(1).strip()
        u_esc = html.escape(u, quote=True)
        return _stash(f'<a href="{u_esc}" target="_blank" rel="noopener noreferrer">{u_esc}</a>')

    work = URL_TOKEN_RE.sub(_repl_bare_url, work)

    # 3. 残りのテキストをエスケープし、**太字** を <strong> に変換
    work = html.escape(work)
    work = BOLD_TOKEN_RE.sub(r"<strong>\1</strong>", work)
    # 孤立した ** があれば除去（生アスタリスク残存防止）
    work = work.replace("**", "")

    # 4. 退避したHTMLトークンを復元
    for idx, frag in enumerate(tokens):
        work = work.replace(f"\x00TOK{idx}\x00", frag)

    return work


def markdown_to_note_html_and_plain(md_text: str) -> Tuple[str, str]:
    """
    Markdownテキストを note の ProseMirror エディタが 100% ネイティブ装飾として受け取る
    セマンティックHTML（<h2>, <h3>, <p>, <strong>, <ul><li>, <blockquote>, <hr>, <a>）と
    プレーンテキストのペアに変換する。
    """
    cleaned = sanitize_no_pipe_tables(md_text)
    lines = cleaned.splitlines()

    html_blocks: List[str] = []
    plain_blocks: List[str] = []

    in_ul = False
    ul_items: List[str] = []
    in_quote = False
    quote_lines: List[str] = []

    def flush_ul():
        nonlocal in_ul, ul_items
        if in_ul and ul_items:
            li_html = "".join(f"<li><p>{item}</p></li>" for item in ul_items)
            html_blocks.append(f"<ul>{li_html}</ul>")
        in_ul = False
        ul_items = []

    def flush_quote():
        nonlocal in_quote, quote_lines
        if in_quote and quote_lines:
            q_inner = "<br>".join(quote_lines)
            html_blocks.append(f"<blockquote><p>{q_inner}</p></blockquote>")
        in_quote = False
        quote_lines = []

    for raw in lines:
        line = raw.rstrip("\r")
        stripped = line.strip()

        # 空行
        if not stripped:
            flush_ul()
            flush_quote()
            continue

        # 区切り線 (---)
        if re.fullmatch(r"-{3,}|\*{3,}|_{3,}", stripped):
            flush_ul()
            flush_quote()
            html_blocks.append("<hr>")
            plain_blocks.append("──────────")
            continue

        # 引用ブロック (> ...)
        if stripped.startswith(">"):
            flush_ul()
            q_content = re.sub(r"^>+\s*", "", stripped)
            in_quote = True
            quote_lines.append(render_inline_html(q_content))
            plain_blocks.append(q_content.replace("**", ""))
            continue
        else:
            flush_quote()

        # 箇条書き (- ... / * ... / ・...)
        m_bullet = re.match(r"^(?:[-*]\s+|・\s*)(.+)$", stripped)
        if m_bullet:
            item_text = m_bullet.group(1).strip()
            in_ul = True
            ul_items.append(render_inline_html(item_text))
            plain_blocks.append("・" + item_text.replace("**", ""))
            continue
        else:
            flush_ul()

        # 小見出し (### ...) -> <h3>
        if stripped.startswith("### "):
            h3_text = stripped[4:].strip().replace("**", "")
            html_blocks.append(f"<h3>{render_inline_html(h3_text)}</h3>")
            plain_blocks.append(h3_text)
            continue

        # 大見出し (## ... / # ...) -> <h2>
        if stripped.startswith("## ") or stripped.startswith("# "):
            h2_text = re.sub(r"^#{1,2}\s+", "", stripped).strip().replace("**", "")
            html_blocks.append(f"<h2>{render_inline_html(h2_text)}</h2>")
            plain_blocks.append(h2_text)
            continue

        # 番号付きリスト (1. ... -> 1） ... でnote自動番号バグを防止しつつ段落出力)
        m_num = re.match(r"^(\d+)[\.\)]\s+(.+)$", stripped)
        if m_num:
            num_line = f"**{m_num.group(1)}）** {m_num.group(2)}"
            html_blocks.append(f"<p>{render_inline_html(num_line)}</p>")
            plain_blocks.append(num_line.replace("**", ""))
            continue

        # 通常の段落
        html_blocks.append(f"<p>{render_inline_html(stripped)}</p>")
        plain_blocks.append(stripped.replace("**", ""))

    flush_ul()
    flush_quote()

    return "\n".join(html_blocks), "\n\n".join(plain_blocks)


def dismiss_interfering_dialogs(page):
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    selectors = [
        "[role='dialog'] button:has-text('破棄する')",
        "[role='dialog'] button:has-text('閉じる')",
        "[role='dialog'] button:has-text('キャンセル')",
        "[aria-modal='true'] button:has-text('破棄する')",
        "[aria-modal='true'] button:has-text('閉じる')",
        "[data-testid='modal-close-button']",
    ]
    for sel in selectors:
        try:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=400):
                btn.click()
                log(f"妨害ダイアログを解除しました: {sel}")
                page.wait_for_timeout(400)
                break
        except Exception:
            pass


def find_draft_save_button(page):
    """下書き保存ボタンを探索（公開に進むボタンとは完全に区別）"""
    selectors = [
        "button:has-text('下書き保存')",
        "button:has-text('下書きを保存')",
        "//button[contains(., '下書き')]",
        "button[data-testid='draft-save-button']",
        "button[aria-label*='下書き保存']",
    ]
    for sel in selectors:
        try:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=1500):
                return btn, sel
        except Exception:
            continue
    try:
        for b in page.locator("button").all():
            txt = (b.inner_text() or "").strip()
            if "下書き" in txt and "公開" not in txt:
                return b, f"button-text-scan('{txt}')"
    except Exception:
        pass
    return None, None


def paste_rich_markdown_into_note(page, body_md: str):
    """
    MarkdownをnoteネイティブHTML（<h2>, <h3>, <strong>, <ul><li>, <blockquote>, <hr>, <a>）へ変換し、
    ProseMirrorへ ClipboardEvent('paste') として一括注入する。
    これにより、見出し・太字・箇条書き・引用・リンクがプレーンテキストの記号のまま残らず、
    noteの標準リッチテキスト装飾として美しく反映される。
    """
    html_payload, plain_payload = markdown_to_note_html_and_plain(body_md)

    page.evaluate(
        """({ html, plain }) => {
            const pm = document.querySelector('.ProseMirror') || document.querySelector("[contenteditable='true']");
            if (!pm) throw new Error('ProseMirror editor not found');
            pm.focus();
            const dt = new DataTransfer();
            dt.setData('text/html', html);
            dt.setData('text/plain', plain);
            const evt = new ClipboardEvent('paste', {
                clipboardData: dt,
                bubbles: true,
                cancelable: true
            });
            pm.dispatchEvent(evt);
        }""",
        {"html": html_payload, "plain": plain_payload},
    )
    page.wait_for_timeout(1200)


def verify_rich_dom_elements(page) -> dict:
    """ProseMirror DOM 内に h2/h3/strong/ul/blockquote/a が正しく生成され、生の ## や ** や | が残っていないか検証する"""
    return page.evaluate(
        """() => {
            const pm = document.querySelector('.ProseMirror');
            if (!pm) return { len: 0 };
            const txt = pm.innerText || '';
            return {
                len: txt.trim().length,
                h2: pm.querySelectorAll('h2').length,
                h3: pm.querySelectorAll('h3').length,
                strong: pm.querySelectorAll('strong, b').length,
                ul: pm.querySelectorAll('ul').length,
                li: pm.querySelectorAll('li').length,
                blockquote: pm.querySelectorAll('blockquote').length,
                hr: pm.querySelectorAll('hr').length,
                a: pm.querySelectorAll('a[href]').length,
                has_raw_asterisks: txt.includes('**'),
                has_raw_hashes: /(?:^|\\n)##+\\s/.test(txt),
                has_raw_pipes: txt.includes('|') || txt.includes('｜')
            };
        }"""
    )


def _first_visible(page, selectors: list[str], timeout: int = 3000):
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=timeout):
                return loc, sel
        except Exception:
            continue
    return None, None


def load_publish_config() -> dict:
    cfg_path = BASE_DIR / "config" / "note_publish_config.json"
    default_cfg = {
        "auto_publish": True,
        "publish_mode": "paid_single",
        "paid_price": 200,
        "header_image": "assets/note/note_header.png",
        "default_hashtags": ["空き家バンク", "古民家暮らし", "地方移住", "愛媛移住", "田舎暮らし"],
        "max_hashtags": 5,
        "paywall_marker": "ここから先は有料エリア（200円）です",
    }
    if cfg_path.exists():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            default_cfg.update(loaded)
        except Exception:
            pass
    return default_cfg


def extract_hashtags_and_clean_body(body: str, fallback_tags: list[str], max_tags: int = 5) -> tuple[str, list[str]]:
    """本文末尾の #タグ 行を抽出して本文から除去し、公開画面のハッシュタグ欄用リストを返す"""
    lines = body.splitlines()
    tags = []
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and re.match(r"^(#[^\s#]+\s*)+$", lines[-1].strip()):
        tag_line = lines.pop().strip()
        tags = [t.lstrip("#") for t in re.findall(r"#([^\s#]+)", tag_line)]
    cleaned = "\n".join(lines).strip()
    final_tags = (tags or fallback_tags)[:max_tags]
    return cleaned, final_tags


def upload_header_image(page, image_path: Path) -> bool:
    """noteエディタに見出し画像（アイキャッチ）をアップロード・適用する"""
    if not image_path or not image_path.exists():
        return False
    log(f"見出し画像アップロード開始: {image_path.name}")
    try:
        btn, _ = _first_visible(
            page,
            [
                "button:has(svg[aria-label*='画像'])",
                "button.rounded-full:has(svg[aria-label*='画像'])",
                "button[data-id='ButtonIcon']:has(svg[aria-label*='画像'])",
                "button.rounded-full.h-10.w-10",
            ],
            timeout=2000,
        )
        if not btn:
            log("WARN: 見出し画像追加ボタンが見つからないためスキップします")
            return False

        btn.click()
        page.wait_for_timeout(700)

        with page.expect_file_chooser(timeout=8000) as fc_info:
            page.locator("text=画像をアップロード").first.click()
        fc_info.value.set_files(str(image_path))
        page.wait_for_timeout(1500)

        save_btn, _ = _first_visible(
            page,
            [
                ".ReactModalPortal button:has-text('保存')",
                ".CropModal__overlay button:has-text('保存')",
                "[role='dialog'] button:has-text('保存')",
                "div[class*='Modal'] button:has-text('保存')",
                "div[class*='modal'] button:has-text('保存')",
                "button:has-text('この画像を使う')",
            ],
            timeout=10000,
        )
        if save_btn:
            save_btn.click()
            page.wait_for_timeout(2500)
            log("見出し画像のセット完了")
            return True
    except Exception as e:
        log(f"WARN: 見出し画像アップロード失敗（本文のみで続行）: {e}")
    return False


def publish_from_editor(
    page,
    *,
    is_paid: bool,
    paid_price: int,
    hashtags: list[str],
    dry_run_paywall: bool = False,
) -> tuple[str | None, str]:
    """
    エディタ画面から「公開に進む」→ハッシュタグ→販売設定（200円）→有料エリア設定（有料ライン自動配置＆検証）
    →「投稿する」までを実行する。
    dry_run_paywall=True の場合は有料ライン検証スクリーンショットを撮って安全に停止する。
    """
    next_btn, sel = _first_visible(
        page,
        [
            "button:has-text('公開に進む')",
            "button:has-text('公開設定に進む')",
            "//button[contains(., '公開') and contains(., '進む')]",
        ],
        timeout=4000,
    )
    if not next_btn:
        return None, "「公開に進む」ボタンが見つかりません"
    next_btn.click()
    log(f"「公開に進む」をクリック ({sel})")
    page.wait_for_timeout(3000)

    if hashtags:
        tag_input, _ = _first_visible(
            page,
            [
                "input[placeholder='ハッシュタグを追加する']",
                "input[placeholder*='ハッシュタグ']",
                "input[placeholder*='タグ']",
                "input[aria-label*='ハッシュタグ']",
            ],
            timeout=4000,
        )
        if tag_input:
            for t in hashtags:
                tag_input.click()
                tag_input.fill(t)
                page.keyboard.press("Enter")
                page.wait_for_timeout(300)
            log(f"ハッシュタグ入力完了: {hashtags}")

    if is_paid:
        paid_opt, _ = _first_visible(
            page,
            [
                "label[for='paid']",
                "input#paid",
                "label:has(input#paid)",
                "label:has-text('有料')",
            ],
            timeout=4000,
        )
        if not paid_opt:
            return None, "販売設定の「有料」ラジオボタン(label[for='paid'])が見つかりません"
        paid_opt.click()
        page.wait_for_timeout(800)

        price_input, _ = _first_visible(
            page,
            ["input#price", "input[placeholder='300']", "input[name*='price']"],
            timeout=4000,
        )
        if not price_input:
            return None, "販売価格入力欄(input#price)が見つかりません"

        price_str = str(int(paid_price))
        page.evaluate(
            """(val) => {
                const el = document.querySelector('input#price');
                if (!el) return;
                const nativeSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                nativeSetter.call(el, val);
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
                el.dispatchEvent(new Event('blur', { bubbles: true }));
            }""",
            price_str,
        )
        page.wait_for_timeout(400)
        actual_price = re.sub(r"\D", "", price_input.input_value() or "")
        if actual_price != price_str:
            price_input.click()
            page.keyboard.press("Meta+A")
            page.keyboard.type(price_str)
            page.keyboard.press("Tab")
            page.wait_for_timeout(400)
            actual_price = re.sub(r"\D", "", price_input.input_value() or "")
        if actual_price != price_str:
            return None, f"販売価格の入力反映を確認できません (期待:{price_str}, 実際:{actual_price})"
        log(f"販売設定完了: 有料 / {price_str}円")

        pw_btn, _ = _first_visible(page, ["button:has-text('有料エリア設定')"], timeout=4000)
        if not pw_btn:
            return None, "「有料エリア設定」ボタンが見つかりません"
        pw_btn.click()
        log("「有料エリア設定」画面へ遷移")
        page.wait_for_timeout(2500)

        line_res = page.evaluate(
            """() => {
                const container = document.querySelector('.ProseMirror.paywall-setting')
                    || (document.querySelector('button.paywall-line')?.closest('.ProseMirror'));
                if (!container) return { ok: false, reason: 'paywall-setting コンテナが見つかりません' };
                const children = Array.from(container.children);
                let bannerIdx = -1;
                for (let i = 0; i < children.length; i++) {
                    const t = (children[i].innerText || '').trim();
                    if (t.includes('ここから先は有料エリア')) {
                        bannerIdx = i;
                        break;
                    }
                }
                if (bannerIdx === -1) {
                    return { ok: false, reason: '本文中に「ここから先は有料エリア」バナーが見つかりません' };
                }
                let headingIdx = -1;
                for (let i = bannerIdx + 1; i < children.length; i++) {
                    if (children[i].tagName === 'H2') {
                        headingIdx = i;
                        break;
                    }
                }
                if (headingIdx === -1) {
                    return { ok: false, reason: 'バナー以降に有料エリア冒頭のH2見出しが見つかりません' };
                }
                let closingIdx = bannerIdx;
                for (let i = bannerIdx + 1; i < headingIdx; i++) {
                    const t = (children[i].innerText || '').trim();
                    if (t && t.startsWith('※')) closingIdx = i;
                }
                let targetBtn = null;
                let targetBtnIdx = -1;
                for (let j = headingIdx - 1; j > closingIdx; j--) {
                    const b = children[j].querySelector('button');
                    if (b && ((b.innerText || '').includes('ラインをこの場所に変更') || (b.innerText || '').includes('このラインより先を有料にする'))) {
                        targetBtn = b;
                        targetBtnIdx = j;
                        break;
                    }
                }
                if (!targetBtn) {
                    return { ok: false, reason: `バナー末尾とH2見出しの間にライン変更ボタンがありません (${bannerIdx}/${closingIdx}/${headingIdx})` };
                }
                targetBtn.scrollIntoView({ block: 'center' });
                if (!(targetBtn.innerText || '').includes('このラインより先を有料にする')) {
                    targetBtn.click();
                }
                return { ok: true, bannerIdx, closingIdx, targetBtnIdx, headingIdx };
            }"""
        )
        if not line_res or not line_res.get("ok"):
            return None, f"有料ライン設定失敗: {(line_res or {}).get('reason')}"

        page.wait_for_timeout(900)

        verify_res = page.evaluate(
            """() => {
                const container = document.querySelector('.ProseMirror.paywall-setting')
                    || (document.querySelector('button.paywall-line')?.closest('.ProseMirror'));
                if (!container) return { ok: false };
                const children = Array.from(container.children);
                let bannerIdx = -1, headingIdx = -1, closingIdx = -1, activeLineIdx = -1;
                for (let i = 0; i < children.length; i++) {
                    const t = (children[i].innerText || '').trim();
                    const btn = children[i].querySelector('button.paywall-line');
                    if (t === 'このラインより先を有料にする' || btn) {
                        activeLineIdx = i;
                        if (btn) btn.scrollIntoView({ block: 'center' });
                    }
                    if (bannerIdx === -1 && t.includes('ここから先は有料エリア')) {
                        bannerIdx = i;
                    } else if (bannerIdx !== -1 && headingIdx === -1) {
                        if (children[i].tagName === 'H2') headingIdx = i;
                        else if (t && t.startsWith('※')) closingIdx = i;
                    }
                }
                if (closingIdx === -1) closingIdx = bannerIdx;
                const ok = bannerIdx !== -1 && headingIdx !== -1 && activeLineIdx !== -1
                    && closingIdx < activeLineIdx && activeLineIdx < headingIdx;
                return { ok, bannerIdx, closingIdx, activeLineIdx, headingIdx };
            }"""
        )
        page.screenshot(path=str(LOGS_DIR / "paywall_line_verified.png"), full_page=False)
        if not verify_res or not verify_res.get("ok"):
            return None, f"有料ライン位置検証失敗: {verify_res}"
        log(f"有料ライン設定・検証完了: {verify_res}")

    else:
        free_opt, _ = _first_visible(page, ["label[for='free']", "input#free", "label:has-text('無料')"], timeout=3000)
        if free_opt:
            free_opt.click()
            page.wait_for_timeout(400)

    if dry_run_paywall:
        log("DRY-RUNモード: 有料ライン検証まで完了したため「投稿する」は押さずに終了します。")
        return page.url, "dry_run_ok"

    post_btn, psel = _first_visible(
        page,
        ["button:has-text('投稿する')", "button[data-testid='publish-button']"],
        timeout=4000,
    )
    if not post_btn:
        return None, "「投稿する」ボタンが見つかりません"
    for _ in range(10):
        if not post_btn.is_disabled():
            break
        page.wait_for_timeout(400)
    if post_btn.is_disabled():
        return None, "「投稿する」ボタンが無効のままです"

    post_btn.click()
    log(f"「投稿する」をクリック ({psel})。公開完了を待機中...")
    page.wait_for_timeout(2500)

    confirm, _ = _first_visible(
        page,
        [
            "[role='dialog'] button:has-text('投稿する')",
            "[role='dialog'] button:has-text('公開する')",
            "[role='dialog'] button:has-text('OK')",
        ],
        timeout=1500,
    )
    if confirm:
        confirm.click()
        page.wait_for_timeout(2500)

    pub_url = page.url
    for _ in range(15):
        cur = page.url
        if "/n/n" in cur and "/edit" not in cur and "/publish" not in cur:
            pub_url = cur
            break
        page.wait_for_timeout(1000)
    page.screenshot(path=str(LOGS_DIR / "note_published_latest.png"), full_page=False)
    log(f"note自動公開完了: {pub_url}")
    return pub_url, "published"


def save_note_draft(
    title: str,
    body: str,
    headless: bool = True,
    screenshot_name: str = "note_draft_latest.png",
    publish: bool = False,
    dry_run_paywall: bool = False,
    paid_price: int | None = None,
    header_image: str | None = None,
) -> str:
    cfg = load_publish_config()
    eff_price = int(paid_price if paid_price is not None else cfg.get("paid_price", 200))
    is_paid = (cfg.get("publish_mode", "paid_single") == "paid_single") and eff_price > 0
    clean_body, hashtags = extract_hashtags_and_clean_body(
        body, cfg.get("default_hashtags", []), int(cfg.get("max_hashtags", 5))
    )
    img_rel = header_image or cfg.get("header_image") or ""
    img_path = (BASE_DIR / img_rel) if img_rel and not Path(img_rel).is_absolute() else Path(img_rel) if img_rel else None

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)

    clean_title = title.replace("**", "").replace("｜", " ― ").replace("|", " ― ").strip()

    log(f"note処理開始: 『{clean_title}』 (publish={publish}, paid={is_paid}/{eff_price}円, profile={PROFILE_DIR})")
    with sync_playwright() as p:
        browser = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=headless,
            channel="chrome",
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
            ],
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 1000},
        )
        try:
            page = browser.new_page()
            page.add_init_script(
                """
                Object.defineProperty(navigator, "webdriver", { get: () => undefined });
                window.navigator.chrome = { runtime: {} };
                """
            )
            page.goto("https://note.com/notes/new", wait_until="networkidle", timeout=45000)
            try:
                page.wait_for_selector("textarea, .ProseMirror, [contenteditable='true']", timeout=30000)
            except Exception:
                log("WARN: エディタ要素の初期待機タイムアウト、画面確認を続行します")
            time.sleep(2)

            if "login" in page.url:
                page.screenshot(path=str(LOGS_DIR / "note_login_required.png"), full_page=False)
                raise RuntimeError(
                    f"note未ログイン状態です (URL={page.url})。先に {BASE_DIR / 'login_note.sh'} を実行して専用プロファイルにログインしてください。"
                )

            dismiss_interfering_dialogs(page)

            if img_path and img_path.exists():
                upload_header_image(page, img_path)

            title_filled = False
            for sel in (
                "textarea[placeholder*='記事タイトル']",
                "textarea[placeholder*='タイトル']",
                "textarea.note-editor-title",
                "textarea",
            ):
                try:
                    loc = page.locator(sel).first
                    if loc.is_visible(timeout=2000):
                        loc.fill(clean_title)
                        title_filled = True
                        log(f"タイトル入力完了 ({sel})")
                        break
                except Exception:
                    continue
            if not title_filled:
                raise RuntimeError("noteタイトル欄が見つかりません。")

            time.sleep(0.5)

            body_el = None
            for sel in (".ProseMirror", "div[contenteditable='true']", "[role='textbox']"):
                try:
                    loc = page.locator(sel).first
                    if loc.is_visible(timeout=2000):
                        body_el = loc
                        body_el.click()
                        break
                except Exception:
                    continue
            if not body_el:
                raise RuntimeError("note本文エディタ (.ProseMirror) が見つかりません。")

            paste_rich_markdown_into_note(page, clean_body)
            page.wait_for_timeout(1200)

            dom_stats = verify_rich_dom_elements(page)
            log(f"エディタリッチDOM検証: {dom_stats}")
            if dom_stats.get("len", 0) < 50:
                raise RuntimeError(f"本文がエディタに反映されませんでした (stats={dom_stats})")

            dismiss_interfering_dialogs(page)

            btn, sel = find_draft_save_button(page)
            if not btn:
                page.screenshot(path=str(LOGS_DIR / "note_draft_error.png"), full_page=True)
                raise RuntimeError("下書き保存ボタンが見つかりませんでした。")

            for _ in range(10):
                try:
                    if not btn.is_disabled():
                        break
                except Exception:
                    pass
                page.wait_for_timeout(400)

            btn.click()
            log(f"「下書き保存」をクリックしました ({sel})")
            time.sleep(4)
            draft_url = page.url

            page.evaluate("window.scrollTo(0, 180)")
            page.wait_for_timeout(500)
            shot_path = LOGS_DIR / screenshot_name
            page.screenshot(path=str(shot_path), full_page=False)
            log(f"note下書き保存完了: {draft_url} (screenshot: {shot_path})")

            if publish or dry_run_paywall:
                pub_url, status = publish_from_editor(
                    page,
                    is_paid=is_paid,
                    paid_price=eff_price,
                    hashtags=hashtags,
                    dry_run_paywall=dry_run_paywall,
                )
                if not pub_url:
                    raise RuntimeError(f"note自動公開に失敗（下書きは保存済み）: {status}")
                if not dry_run_paywall:
                    print(f"PUBLISHED_URL={pub_url}", flush=True)
                return pub_url

            return draft_url
        finally:
            browser.close()


def main():
    ap = argparse.ArgumentParser(description="note下書き保存および単発有料(200円)・有料ライン自動設定による完全自動公開")
    ap.add_argument("--draft-file", "--draft-json", dest="draft_file", type=str, default=None, help="daily_*_note.json または .md のパス")
    ap.add_argument("--headless", dest="headless", action="store_true", default=True, help="ヘッドレスで実行（デフォルト: True・launchd対応）")
    ap.add_argument("--no-headless", dest="headless", action="store_false", help="通常のChromeウィンドウで実行")
    ap.add_argument("--publish", action="store_true", default=False, help="下書き保存後に単発有料設定・有料ライン自動設定を行い完全自動公開する")
    ap.add_argument("--dry-run-paywall", action="store_true", default=False, help="有料ライン自動設定・検証までテストし「投稿する」は押さずに停止する")
    ap.add_argument("--price", type=int, default=None, help="単発有料価格（デフォルト: config/note_publish_config.json の 200円）")
    ap.add_argument("--header-image", type=str, default=None, help="見出し画像パス")
    ap.add_argument("--screenshot-name", type=str, default="note_draft_latest.png", help="logs/配下に保存するスクリーンショット名")
    args = ap.parse_args()

    if args.draft_file:
        fp = Path(args.draft_file)
    else:
        candidates = sorted(DRAFTS_DIR.glob("daily_*_note.json"))
        if not candidates:
            log("保存対象の *_note.json が見つかりません。終了します。")
            return
        fp = candidates[-1]

    if not fp.exists():
        raise FileNotFoundError(f"指定ファイルが存在しません: {fp}")

    if fp.suffix.lower() == ".json":
        data = json.loads(fp.read_text(encoding="utf-8"))
        title, body = data["title"], data["body"]
    else:
        title, body = extract_title_and_body_from_md(fp.read_text(encoding="utf-8"))

    save_note_draft(
        title,
        body,
        headless=args.headless,
        screenshot_name=args.screenshot_name,
        publish=args.publish,
        dry_run_paywall=args.dry_run_paywall,
        paid_price=args.price,
        header_image=args.header_image,
    )


if __name__ == "__main__":
    main()
