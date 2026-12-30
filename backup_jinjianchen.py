#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
微信公众号「金渐成」（主号）&「天机奇谈」（小号）GitHub Pages 自动备份 & 纯阅读网页生成器
优化内容：
  1. 彻底清理微信嵌套段落、空段落(&nbsp;/零宽空格)与多余连续空行，消除大段留白（对已有缓存立刻生效，无需重抓）
  2. 手机端顶部工具栏精简合并主题切换按钮，解决右侧「夜间」溢出和标题顶部裁切问题
  3. 支持同页双目录独立切换（主号/小号分栏 Tab），并拆分为轻量壳页 index.html + data/*.json 按需加载
  4. 识别微信私密文章（private SPA 页）并支持增量合集同步与无变化跳过重写，减少无效请求与空提交
"""

import datetime
import hashlib
import html
from html.parser import HTMLParser
import json
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request

SITE_TITLE = "金渐成 · 纯阅读目录"
DATA_DIR = "data"
OUTPUT_HTML = "index.html"

SOURCES = [
    {
        "id": "main",
        "account": "金渐成",
        "tab_label": "金渐成",
        "badge": "主号",
        "cache_file": "jinjianchen_cache.json",
        "data_file": f"{DATA_DIR}/main.json",
        "id_prefix": "",
        "albums": [
            {
                "name": "历史文章",
                "biz": "MzYzOTU1NTUzNw==",
                "album_id": "4319967935826853894",
                "is_reverse": "0",
            },
        ],
    },
    {
        "id": "alt",
        "account": "天机奇谈",
        "tab_label": "天机奇谈",
        "badge": "小号",
        "cache_file": "tianjiqitan_cache.json",
        "data_file": f"{DATA_DIR}/alt.json",
        "id_prefix": "alt:",
        "albums": [
            {
                "name": "日常随笔",
                "biz": "Mzg2OTkwNzE4MA==",
                "album_id": "3715248304800841730",
                # 该合集在微信默认按发布时间正序，传 is_reverse=1 改为最新在前以支持增量同步
                "is_reverse": "1",
            },
        ],
    },
]

ALBUM_PAGE_DELAY = (0.8, 1.6)
ARTICLE_FETCH_DELAY = (2.0, 4.2)
MAX_EMPTY_RETRIES = 2

_env_max = os.environ.get("MAX_ARTICLES_PER_RUN", "30").strip()
MAX_ARTICLES_PER_RUN = int(_env_max) if _env_max.isdigit() and int(_env_max) > 0 else None
FULL_SYNC = os.environ.get("FULL_SYNC", "").strip().lower() in ("1", "true", "yes")
RECHECK_UNAVAILABLE = os.environ.get("RECHECK_UNAVAILABLE", "").strip().lower() in ("1", "true", "yes")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


def http_get(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def format_ts(ts_val) -> str:
    try:
        ts = int(ts_val)
        bj_tz = datetime.timezone(datetime.timedelta(hours=8))
        return datetime.datetime.fromtimestamp(ts, tz=bj_tz).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def format_month(date_str: str) -> str:
    m = re.match(r"^(\d{4})-(\d{2})", date_str or "")
    if m:
        return f"{m.group(1)}年{int(m.group(2))}月"
    return "更早文章"


def js_unescape(s: str) -> str:
    if not s:
        return ""
    s = s.replace("\\x26amp;", "&").replace("\\x26quot;", '"').replace("\\x26lt;", "<").replace("\\x26gt;", ">")
    s = s.replace("\\x26#39;", "'").replace("\\x26nbsp;", " ").replace("\\x0a", "\n").replace("\\n", "\n")
    s = s.replace("\\/", "/")
    s = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), s)
    return html.unescape(s).strip()


_READING_INLINE_TAGS = {"strong", "b", "em", "i", "code"}
_READING_BLOCK_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "ul", "ol", "li", "pre"}
_SECTION_DIVIDER_RE = re.compile(r"^(?:[\.。…·•\-—~～\*]{2,}|\.\s*\.\s*\.|…\s*…)(?:\s*[\.。…·•\-—~～\*]+)*$")


class ReadingHTMLNormalizer(HTMLParser):
    """将微信各类编辑器混杂的 <span>/<br>/<p>/<img> 统一规整为干净一致的 <p> 段落结构。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks = []
        self.block_stack = []
        self.inline_stack = []
        self.para_parts = []
        self.para_has_text = False

    def _reopen_inlines(self):
        for tag in self.inline_stack:
            self.para_parts.append(f"<{tag}>")

    def flush_para(self):
        if self.para_has_text:
            for tag in reversed(self.inline_stack):
                self.para_parts.append(f"</{tag}>")
            inner = "".join(self.para_parts)
            for _ in range(3):
                inner = re.sub(r"<(strong|b|em|i|code)>\s*</\1>", "", inner, flags=re.I)
            inner = inner.strip()
            plain = html.unescape(re.sub(r"<[^>]+>", "", inner)).strip()
            if plain:
                if _SECTION_DIVIDER_RE.match(plain):
                    self.blocks.append(f'<p class="section-divider">{inner}</p>')
                else:
                    self.blocks.append(f"<p>{inner}</p>")
        self.para_parts = []
        self.para_has_text = False
        self._reopen_inlines()

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_dict = dict(attrs)
        if tag == "img":
            src = attr_dict.get("src") or attr_dict.get("data-src") or ""
            if src and not src.startswith("data:"):
                safe_src = html.escape(src, quote=True)
                img_html = (
                    f'<img src="{safe_src}" referrerpolicy="no-referrer" loading="lazy" alt="文章插图">'
                )
                if self.block_stack:
                    self.blocks.append(img_html)
                else:
                    self.flush_para()
                    self.blocks.append(f'<p class="img-wrap">{img_html}</p>')
            return
        if tag == "hr":
            if not self.block_stack:
                self.flush_para()
            self.blocks.append("<hr>")
            return
        if tag in ("p", "br"):
            if not self.block_stack:
                self.flush_para()
            elif tag == "br" and self.block_stack[-1] != "pre":
                if not self.blocks or self.blocks[-1] != "<br>":
                    self.blocks.append("<br>")
            return
        if tag in _READING_BLOCK_TAGS:
            if not self.block_stack:
                self.flush_para()
                self.inline_stack.clear()
                self.para_parts = []
            self.block_stack.append(tag)
            self.blocks.append(f"<{tag}>")
            return
        if tag in _READING_INLINE_TAGS:
            if self.block_stack:
                self.blocks.append(f"<{tag}>")
            else:
                self.inline_stack.append(tag)
                self.para_parts.append(f"<{tag}>")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "p":
            if not self.block_stack:
                self.flush_para()
            return
        if tag in _READING_BLOCK_TAGS:
            if tag in self.block_stack:
                while self.block_stack:
                    top = self.block_stack.pop()
                    if self.blocks and self.blocks[-1] == "<br>":
                        self.blocks.pop()
                    self.blocks.append(f"</{top}>")
                    if top == tag:
                        break
            return
        if tag in _READING_INLINE_TAGS:
            if self.block_stack:
                self.blocks.append(f"</{tag}>")
            elif tag in self.inline_stack:
                while self.inline_stack:
                    top = self.inline_stack.pop()
                    self.para_parts.append(f"</{top}>")
                    if top == tag:
                        break

    def handle_data(self, data):
        if not data:
            return
        cleaned = data.replace("\u200b", "").replace("\ufeff", "").replace("\xa0", " ")
        if self.block_stack:
            if "pre" in self.block_stack:
                self.blocks.append(html.escape(cleaned))
            else:
                self.blocks.append(html.escape(re.sub(r"[ \t\r\n]+", " ", cleaned)))
            return
        cleaned = re.sub(r"[ \t\r\n]+", " ", cleaned)
        if not self.para_has_text:
            cleaned = cleaned.lstrip()
        if not cleaned:
            return
        if cleaned.strip():
            self.para_has_text = True
        self.para_parts.append(html.escape(cleaned))

    def get_result(self) -> str:
        self.flush_para()
        return "".join(self.blocks)


def clean_reading_html(raw_html: str) -> str:
    """将微信正文统一规整为干净一致的 <p> 段落结构，消除无段距、空段落、&nbsp;、零宽空格和多余空行。"""
    if not raw_html:
        return ""
    normalizer = ReadingHTMLNormalizer()
    normalizer.feed(raw_html)
    normalizer.close()
    return normalizer.get_result().strip()


def fetch_album_index(
    album: dict,
    known_ids: set = None,
    full_sync: bool = False,
    id_prefix: str = "",
    account_name: str = "",
) -> list:
    articles = []
    seen_keys = set()
    known_ids = known_ids or set()
    begin_msgid = ""
    begin_itemidx = ""
    page = 1
    is_reverse = str(album.get("is_reverse", "0"))

    mode_label = "全量" if (full_sync or not known_ids) else "增量"
    acct_tag = f"「{account_name}」" if account_name else ""
    print(f"\n[1/3] 正在{mode_label}同步{acct_tag}合集「{album['name']}」目录...", flush=True)
    while True:
        params = {
            "action": "getalbum",
            "__biz": album["biz"],
            "album_id": album["album_id"],
            "count": "20",
            "is_reverse": is_reverse,
            "f": "json",
        }
        if begin_msgid:
            params["begin_msgid"] = str(begin_msgid)
            params["begin_itemidx"] = str(begin_itemidx or "1")

        url = "https://mp.weixin.qq.com/mp/appmsgalbum?" + urllib.parse.urlencode(params)
        try:
            raw = http_get(url)
            data = json.loads(raw)
        except Exception as e:
            print(f"  第 {page} 页拉取失败：{e}", flush=True)
            break

        resp = data.get("getalbum_resp", {})
        items = resp.get("article_list", [])
        if isinstance(items, dict):
            items = [items]
        if not items:
            break

        added = 0
        new_in_cache = 0
        page_times = []
        for item in items:
            msgid = str(item.get("msgid", ""))
            itemidx = str(item.get("itemidx", "1"))
            raw_key = f"{msgid}_{itemidx}" if msgid else item.get("url", "")
            key = f"{id_prefix}{raw_key}" if raw_key else ""
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            if key not in known_ids:
                new_in_cache += 1
            create_time = int(item.get("create_time", 0) or 0)
            if create_time > 0:
                page_times.append(create_time)
            art_url = html.unescape(item.get("url", "")).replace("http://", "https://", 1)
            articles.append(
                {
                    "id": key,
                    "album": album["name"],
                    "title": html.unescape(item.get("title", "无标题")).strip(),
                    "url": art_url,
                    "create_time": create_time,
                    "date": format_ts(create_time),
                    "msgid": msgid,
                    "itemidx": itemidx,
                }
            )
            added += 1

        print(
            f"  已加载第 {page} 页，累计读取 {len(articles)} 篇（本页 {added} 篇，其中未缓存 {new_in_cache} 篇）",
            flush=True,
        )

        is_descending = len(page_times) < 2 or page_times[0] >= page_times[-1]
        if not full_sync and known_ids and new_in_cache == 0 and is_descending:
            print("  本页文章均已存在于缓存，增量同步提前结束。", flush=True)
            break

        continue_flag = str(resp.get("continue_flag", "0"))
        if continue_flag != "1" or added == 0:
            break

        last = items[-1]
        begin_msgid = str(last.get("msgid", ""))
        begin_itemidx = str(last.get("itemidx", "1"))
        page += 1
        time.sleep(random.uniform(*ALBUM_PAGE_DELAY))

    return articles


class WeChatContentExtractor(HTMLParser):
    ALLOWED_TAGS = {
        "p", "br", "h1", "h2", "h3", "h4", "h5", "h6",
        "blockquote", "ul", "ol", "li", "strong", "b", "em", "i",
        "hr", "img", "pre", "code", "section", "div", "span",
    }
    VOID_TAGS = {"br", "hr", "img"}
    SKIP_TAGS = {"script", "style", "iframe", "svg", "noscript"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_content = False
        self.content_depth = 0
        self.skip_depth = 0
        self.html_parts = []
        self.text_parts = []
        self.tag_stack = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_dict = dict(attrs)

        if not self.in_content:
            if attr_dict.get("id") in ("js_content", "js_share_content"):
                self.in_content = True
                self.content_depth = 1
            return

        if tag not in self.VOID_TAGS:
            self.content_depth += 1

        if self.skip_depth > 0:
            if tag not in self.VOID_TAGS:
                self.skip_depth += 1
            return

        if tag in self.SKIP_TAGS:
            if tag not in self.VOID_TAGS:
                self.skip_depth = 1
            return

        if tag not in self.ALLOWED_TAGS:
            return

        if tag == "img":
            src = attr_dict.get("data-src") or attr_dict.get("src") or ""
            if src and not src.startswith("data:"):
                safe_src = html.escape(src, quote=True)
                self.html_parts.append(
                    f'<img src="{safe_src}" referrerpolicy="no-referrer" loading="lazy" alt="文章插图">'
                )
            return

        if tag in self.VOID_TAGS:
            self.html_parts.append(f"<{tag}>")
        elif tag in ("section", "div", "span"):
            # section/div/span 不直接输出空壳标签；section/div 结束时补 <br>，交由 clean_reading_html 统一转成 <p>
            self.tag_stack.append((tag, ""))
        else:
            self.tag_stack.append((tag, tag))
            self.html_parts.append(f"<{tag}>")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if not self.in_content:
            return

        if tag not in self.VOID_TAGS:
            self.content_depth -= 1

        if self.content_depth <= 0:
            self.in_content = False
            while self.tag_stack:
                _, out_tag = self.tag_stack.pop()
                if out_tag:
                    self.html_parts.append(f"</{out_tag}>")
            return

        if self.skip_depth > 0:
            if tag not in self.VOID_TAGS:
                self.skip_depth -= 1
            return

        if self.tag_stack and self.tag_stack[-1][0] == tag:
            _, out_tag = self.tag_stack.pop()
            if out_tag:
                self.html_parts.append(f"</{out_tag}>")
            elif tag in ("section", "div"):
                self.html_parts.append("<br>")
            if tag in ("p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "section", "div"):
                self.text_parts.append("\n")

    def handle_data(self, data):
        if not self.in_content or self.skip_depth > 0 or not data:
            return
        self.html_parts.append(html.escape(data))
        self.text_parts.append(data)

    def get_result(self):
        raw_html = clean_reading_html("".join(self.html_parts))
        plain_text = re.sub(r"\n{3,}", "\n\n", "".join(self.text_parts)).strip()
        return raw_html, plain_text


def extract_image_post_fallback(page_html: str):
    parts_html = []
    parts_text = []

    pic_urls = re.findall(r"cdn_url:\s*JsDecode\(['\"]([^'\"]+)['\"]\)", page_html)
    if not pic_urls:
        pic_urls = re.findall(r'"cdn_url"\s*:\s*"(https?://mmbiz\.qpic\.cn/[^"]+)"', page_html)
    seen_pics = set()
    for u in pic_urls:
        clean_u = js_unescape(u)
        if clean_u and clean_u not in seen_pics:
            seen_pics.add(clean_u)
            safe_u = html.escape(clean_u, quote=True)
            parts_html.append(f'<img src="{safe_u}" referrerpolicy="no-referrer" loading="lazy" alt="文章插图">')

    text_candidates = []
    for pat in [
        r"content_noencode:\s*JsDecode\(['\"](.+?)['\"]\)",
        r"var\s+msg_desc\s*=\s*['\"](.+?)['\"]",
        r'<meta\s+name="description"\s+content="([^"]+)"',
        r'<meta\s+property="og:description"\s+content="([^"]+)"',
    ]:
        m = re.search(pat, page_html, re.S)
        if m:
            txt = js_unescape(m.group(1))
            if txt and len(txt) > 2:
                text_candidates.append(txt)
                break

    if text_candidates:
        txt = text_candidates[0]
        parts_text.append(txt)
        for para in txt.split("\n"):
            p = para.strip()
            if p:
                parts_html.append(f"<p>{html.escape(p)}</p>")

    if parts_html:
        return clean_reading_html("".join(parts_html)), "\n\n".join(parts_text).strip()
    return "", ""


def fetch_article_body(url: str):
    try:
        page_html = http_get(url)
    except urllib.error.HTTPError as e:
        return f"http_{e.code}", "", ""
    except Exception as e:
        return f"error:{e}", "", ""

    captcha_markers = (
        "环境异常", "wappoc_appmsgcaptcha", "secitptpage",
        "访问过于频繁", "Verify to continue", "weui-msg__title\">验证"
    )
    if any(k in page_html for k in captcha_markers):
        return "captcha", "", ""

    private_markers = (
        "assets/private.", "assets/private-legacy.",
        "该内容已被作者设为私密", "此内容仅自己可见",
    )
    if any(k in page_html for k in private_markers):
        return "private", "", ""

    deleted_markers = (
        "该内容已被发布者删除", "此内容已被作者删除", "该文章已被删除",
        "此内容因违规无法查看", "此内容暂时无法查看",
        "已停止访问该网页", "该内容因涉嫌违反", "此内容发送失败无法查看"
    )
    if any(k in page_html for k in deleted_markers):
        return "deleted", "", ""

    parser = WeChatContentExtractor()
    parser.feed(page_html)
    content_html, plain_text = parser.get_result()
    if content_html:
        return "ok", content_html, plain_text

    fb_html, fb_text = extract_image_post_fallback(page_html)
    if fb_html:
        return "ok", fb_html, fb_text

    if "付费阅读" in page_html or "付费内容" in page_html:
        return "paid", "", ""

    return "empty", "", ""


def load_cache(cache_file: str, account_name: str) -> dict:
    if os.path.exists(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"account": account_name, "articles": {}}


def save_cache(cache_file: str, cache: dict) -> bool:
    serialized = json.dumps(cache, ensure_ascii=False, indent=2)
    if os.path.exists(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                if f.read() == serialized:
                    return False
        except Exception:
            pass
    with open(cache_file, "w", encoding="utf-8") as f:
        f.write(serialized)
    return True


def write_source_data(source: dict, cache: dict) -> dict:
    """将单个公众号的有效正文写入独立 data/<id>.json，无变动时保留原更新时间并跳过重写。"""
    valid_articles = [
        a for a in cache["articles"].values()
        if a.get("status") == "ok" and (a.get("content_html") or "").strip()
    ]
    valid_articles.sort(key=lambda x: x.get("create_time", 0), reverse=True)

    articles_payload = [
        {
            "id": a["id"],
            "sourceId": source["id"],
            "account": source["account"],
            "album": a.get("album", source["albums"][0]["name"]),
            "title": a.get("title", "无标题"),
            "date": a.get("date", ""),
            "month": format_month(a.get("date", "")),
            "ts": a.get("create_time", 0),
            "url": a.get("url", ""),
            # 渲染前实时清洗已有缓存中的嵌套空段落和多余空行
            "html": clean_reading_html(a.get("content_html", "")),
        }
        for a in valid_articles
    ]

    data_file = source["data_file"]
    os.makedirs(os.path.dirname(data_file) or ".", exist_ok=True)

    existing_doc = None
    existing_raw = ""
    if os.path.exists(data_file):
        try:
            with open(data_file, "r", encoding="utf-8") as f:
                existing_raw = f.read()
            existing_doc = json.loads(existing_raw)
        except Exception:
            existing_doc = None

    bj_tz = datetime.timezone(datetime.timedelta(hours=8))
    now_str = datetime.datetime.now(bj_tz).strftime("%Y-%m-%d %H:%M")

    if (
        isinstance(existing_doc, dict)
        and existing_doc.get("sourceId") == source["id"]
        and existing_doc.get("account") == source["account"]
        and existing_doc.get("articles") == articles_payload
        and existing_doc.get("updatedAt")
    ):
        updated_at = existing_doc["updatedAt"]
        serialized = existing_raw
        print(
            f"  [{source['account']}] {data_file} 内容无变化（共 {len(articles_payload)} 篇），跳过重写。",
            flush=True,
        )
    else:
        updated_at = now_str
        doc = {
            "sourceId": source["id"],
            "account": source["account"],
            "updatedAt": updated_at,
            "articles": articles_payload,
        }
        serialized = json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
        with open(data_file, "w", encoding="utf-8") as f:
            f.write(serialized)
        skipped = len(cache["articles"]) - len(articles_payload)
        print(
            f"  [{source['account']}] 已生成 {data_file}：收录 {len(articles_payload)} 篇完整正文"
            f"（过滤 {skipped} 篇已删/私密/无正文条目）",
            flush=True,
        )

    file_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:10]
    return {
        "id": source["id"],
        "account": source["account"],
        "tabLabel": source["tab_label"],
        "badge": source["badge"],
        "dataUrl": data_file,
        "count": len(articles_payload),
        "updatedAt": updated_at,
        "hash": file_hash,
    }


def generate_reader_html(sources_manifest: list) -> bool:
    manifest_json = json.dumps(sources_manifest, ensure_ascii=False).replace("</", "<\\/")
    default_src = sources_manifest[0]

    tabs_html = "\n        ".join(
        f'<button class="source-tab{" active" if idx == 0 else ""}" '
        f'type="button" role="tab" aria-selected="{"true" if idx == 0 else "false"}" '
        f'data-source="{html.escape(s["id"])}">'
        f'<span class="source-tab-name">{html.escape(s["tabLabel"])}</span>'
        f'<span class="source-tab-tag">{html.escape(s["badge"])}</span>'
        f'<span class="source-tab-count">{s["count"]}</span>'
        f'</button>'
        for idx, s in enumerate(sources_manifest)
    )

    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='14' fill='%239a5b13'/%3E%3Ctext x='50%25' y='54%25' dominant-baseline='middle' text-anchor='middle' fill='%23faf6ec' font-size='34' font-family='sans-serif' font-weight='700'%3E%E9%87%91%3C/text%3E%3C/svg%3E">
<title>{html.escape(SITE_TITLE)}</title>
<style>
  :root {{
    --bg: #ffffff; --sidebar-bg: #f7f7f8; --surface: #ffffff;
    --card-hover: #eceef1; --card-active: #e6eefc; --text: #1c1e21;
    --muted: #6b7280; --border: #e5e7eb; --accent: #2563eb; --star: #f59e0b;
    --tab-track: #eaedf2; --tab-active-bg: #ffffff; --tab-shadow: 0 1px 3px rgba(0,0,0,0.08);
    --main-soft: rgba(37, 99, 235, 0.10); --alt-accent: #0f766e; --alt-soft: rgba(15, 118, 110, 0.11);
    --font-size: 17px; --line-height: 1.82;
    --reader-font: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  }}
  [data-theme="sepia"] {{
    --bg: #f7f1e3; --sidebar-bg: #efe7d4; --surface: #faf6ec;
    --card-hover: #e6dcc4; --card-active: #ded0b1; --text: #362d22;
    --muted: #7a6b57; --border: #dfd3b9; --accent: #9a5b13;
    --tab-track: #e4dac4; --tab-active-bg: #faf6ec; --tab-shadow: 0 1px 3px rgba(54,45,34,0.10);
    --main-soft: rgba(154, 91, 19, 0.12); --alt-accent: #2f6f4e; --alt-soft: rgba(47, 111, 78, 0.13);
  }}
  [data-theme="dark"] {{
    --bg: #141619; --sidebar-bg: #1b1e23; --surface: #20242a;
    --card-hover: #262b33; --card-active: #1e2d44; --text: #e2e5ea;
    --muted: #939aa4; --border: #2c313a; --accent: #60a5fa;
    --tab-track: #12151a; --tab-active-bg: #262b34; --tab-shadow: 0 1px 4px rgba(0,0,0,0.35);
    --main-soft: rgba(96, 165, 250, 0.16); --alt-accent: #34d399; --alt-soft: rgba(52, 211, 153, 0.15);
  }}
  [data-font="serif"] {{
    --reader-font: "Songti SC", "STSong", "Noto Serif SC", "SimSun", Georgia, serif;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif;
    background: var(--bg); color: var(--text); display: flex; height: 100dvh; overflow: hidden;
  }}
  .sidebar {{
    width: 340px; min-width: 280px; background: var(--sidebar-bg);
    border-right: 1px solid var(--border); display: flex; flex-direction: column;
    transition: transform 0.22s ease, margin-left 0.22s ease; z-index: 30;
    padding-top: env(safe-area-inset-top);
  }}
  .sidebar.collapsed {{ margin-left: -340px; }}
  .sidebar-header {{ padding: 14px 14px 12px; border-bottom: 1px solid var(--border); }}
  .brand-row {{ display: flex; justify-content: space-between; align-items: baseline; gap: 8px; margin-bottom: 10px; }}
  .brand {{ font-size: 17px; font-weight: 700; white-space: nowrap; }}
  .progress-pill {{ font-size: 11px; color: var(--muted); background: var(--bg); border: 1px solid var(--border); padding: 2px 8px; border-radius: 999px; white-space: nowrap; }}
  .source-tabs {{
    display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 4px;
    background: var(--tab-track); padding: 3px; border-radius: 10px; margin-bottom: 8px;
  }}
  .source-tab {{
    border: 1px solid transparent; background: transparent; color: var(--muted);
    padding: 7px 6px; border-radius: 8px; cursor: pointer; font-size: 13px; font-weight: 500;
    display: flex; align-items: center; justify-content: center; gap: 4px; min-width: 0;
    transition: background 0.16s ease, color 0.16s ease, box-shadow 0.16s ease;
  }}
  .source-tab:hover {{ color: var(--text); }}
  .source-tab.active {{
    background: var(--tab-active-bg); color: var(--text); font-weight: 600;
    border-color: var(--border); box-shadow: var(--tab-shadow);
  }}
  .source-tab[data-source="alt"].active {{ color: var(--alt-accent); }}
  .source-tab[data-source="main"].active {{ color: var(--accent); }}
  .source-tab-name {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
  .source-tab-tag {{
    font-size: 10px; padding: 1px 4px; border-radius: 4px; flex-shrink: 0;
    background: var(--main-soft); color: var(--accent); font-weight: 600;
  }}
  .source-tab[data-source="alt"] .source-tab-tag {{ background: var(--alt-soft); color: var(--alt-accent); }}
  .source-tab-count {{ font-size: 11px; opacity: 0.72; flex-shrink: 0; }}
  .meta-line {{ font-size: 12px; color: var(--muted); margin-bottom: 9px; }}
  .search-input {{ width: 100%; padding: 8px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--text); font-size: 14px; outline: none; }}
  .search-input:focus {{ border-color: var(--accent); }}
  .filter-row {{ display: flex; gap: 6px; margin-top: 9px; flex-wrap: wrap; }}
  .chip {{ border: 1px solid var(--border); background: var(--surface); color: var(--muted); padding: 4px 10px; border-radius: 999px; font-size: 12px; cursor: pointer; }}
  .chip.active {{ background: var(--accent); color: #fff; border-color: var(--accent); }}
  .chip.cross-active {{ background: var(--alt-accent); color: #fff; border-color: var(--alt-accent); }}
  .toc-list {{ flex: 1; overflow-y: auto; padding: 6px 8px 28px; -webkit-overflow-scrolling: touch; }}
  .month-header {{ position: sticky; top: 0; background: var(--sidebar-bg); color: var(--muted); font-size: 12px; font-weight: 600; padding: 8px 8px 4px; z-index: 2; }}
  .toc-item {{ padding: 10px 11px; border-radius: 8px; cursor: pointer; margin-bottom: 3px; }}
  .toc-item:hover {{ background: var(--card-hover); }}
  .toc-item.active {{ background: var(--card-active); }}
  .toc-item.read .toc-title-text {{ opacity: 0.62; }}
  .toc-title {{ font-size: 14px; font-weight: 500; line-height: 1.45; margin-bottom: 4px; display: flex; justify-content: space-between; gap: 6px; }}
  .toc-sub {{ font-size: 12px; color: var(--muted); display: flex; justify-content: space-between; align-items: center; gap: 6px; }}
  .toc-meta-right {{ display: flex; align-items: center; gap: 5px; min-width: 0; }}
  .toc-source-pill {{ font-size: 10px; padding: 1px 5px; border-radius: 4px; font-weight: 600; flex-shrink: 0; }}
  .toc-source-pill.is-main {{ background: var(--main-soft); color: var(--accent); }}
  .toc-source-pill.is-alt {{ background: var(--alt-soft); color: var(--alt-accent); }}
  .toc-state {{ padding: 24px 16px; color: var(--muted); font-size: 13px; text-align: center; line-height: 1.6; }}
  .toc-state .btn {{ margin-top: 10px; }}
  .star-badge {{ color: var(--star); font-size: 13px; flex-shrink: 0; }}
  main.main {{ flex: 1; display: flex; flex-direction: column; min-width: 0; padding-top: env(safe-area-inset-top); }}
  .read-progress {{ height: 2.5px; background: var(--accent); width: 0%; flex-shrink: 0; }}
  .topbar {{
    min-height: 48px; border-bottom: 1px solid var(--border); display: flex;
    align-items: center; justify-content: space-between; padding: 6px 12px; gap: 6px;
    flex-shrink: 0; background: var(--bg);
  }}
  .topbar-group {{ display: flex; align-items: center; gap: 6px; }}
  .btn {{
    border: 1px solid var(--border); background: transparent; color: var(--text);
    padding: 5px 9px; border-radius: 6px; font-size: 13px; cursor: pointer; white-space: nowrap;
  }}
  .btn.starred {{ color: var(--star); border-color: var(--star); }}
  .reader-scroll {{
    flex: 1; overflow-y: auto; padding: 24px 18px 80px; -webkit-overflow-scrolling: touch;
  }}
  .article-wrap {{ max-width: 680px; margin: 0 auto; }}
  .article-title {{
    font-family: var(--reader-font); font-size: 25px; line-height: 1.38;
    margin: 4px 0 10px 0; font-weight: 700;
  }}
  .article-meta {{
    font-size: 13px; color: var(--muted); margin-bottom: 20px; padding-bottom: 12px;
    border-bottom: 1px solid var(--border); display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px;
  }}
  .source-badge {{
    font-size: 12px; font-weight: 600; padding: 2px 8px; border-radius: 999px;
    white-space: nowrap; flex: 0 0 auto; display: inline-flex; align-items: center;
  }}
  .source-badge.is-main {{ background: var(--main-soft); color: var(--accent); }}
  .source-badge.is-alt {{ background: var(--alt-soft); color: var(--alt-accent); }}
  .article-meta a {{ color: var(--accent); text-decoration: none; }}
  .article-body {{
    font-family: var(--reader-font); font-size: var(--font-size); line-height: var(--line-height);
    letter-spacing: 0.02em; word-break: break-word; overflow-wrap: anywhere;
  }}
  /* 全站统一的舒适段间距与版式节奏 */
  .article-body p {{ margin: 0 0 1.05em 0; }}
  .article-body p:last-child {{ margin-bottom: 0; }}
  .article-body p:empty {{ display: none; }}
  .article-body p.section-divider {{
    text-align: center; color: var(--muted); letter-spacing: 0.35em;
    margin: 1.6em 0; opacity: 0.78; user-select: none;
  }}
  .article-body p.img-wrap {{ margin: 1.3em 0; text-align: center; }}
  .article-body strong, .article-body b {{ font-weight: 600; }}
  .article-body br + br {{ display: none; }}
  .article-body h1, .article-body h2, .article-body h3 {{ margin: 1.4em 0 0.6em; line-height: 1.4; }}
  .article-body blockquote {{
    margin: 1.1em 0; padding: 10px 14px; border-left: 3px solid var(--accent);
    background: var(--sidebar-bg); color: var(--muted); border-radius: 0 6px 6px 0;
  }}
  .article-body img {{ max-width: 100%; height: auto; border-radius: 8px; margin: 0 auto; display: block; }}
  .nav-footer {{
    margin-top: 36px; padding-top: 16px; border-top: 1px solid var(--border);
    display: flex; justify-content: space-between; gap: 12px;
  }}
  .backdrop {{ display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.35); z-index: 25; }}
  .backdrop.show {{ display: block; }}
  @media (max-width: 768px) {{
    .sidebar {{ position: fixed; top: 0; left: 0; height: 100dvh; width: 86vw; max-width: 340px; box-shadow: 2px 0 20px rgba(0,0,0,0.22); }}
    .sidebar.collapsed {{ margin-left: 0; transform: translateX(-105%); }}
    .reader-scroll {{ padding: 20px 16px 76px; }}
    .article-title {{ font-size: 23px; }}
  }}
</style>
</head>
<body data-theme="sepia" data-font="sans">
  <div class="backdrop" id="backdrop"></div>
  <aside class="sidebar" id="sidebar">
    <div class="sidebar-header">
      <div class="brand-row">
        <div class="brand">{html.escape(SITE_TITLE)}</div>
        <span class="progress-pill" id="readCounter">已读 0 / {default_src['count']}</span>
      </div>
      <div class="source-tabs" id="sourceTabs" role="tablist" aria-label="公众号目录切换">
        {tabs_html}
      </div>
      <div class="meta-line" id="metaLine">{html.escape(default_src['badge'])}「{html.escape(default_src['account'])}」· 共 {default_src['count']} 篇 · 更新于 {html.escape(default_src['updatedAt'])}</div>
      <input id="searchInput" class="search-input" type="search" placeholder="在「{html.escape(default_src['account'])}」中搜索标题或正文..." />
      <div class="filter-row">
        <button class="chip active" data-filter="all">全部</button>
        <button class="chip" data-filter="unread">未读</button>
        <button class="chip" data-filter="starred">★ 收藏</button>
        <button class="chip" id="sortBtn">最新 ↓</button>
        <button class="chip" id="crossSearchBtn" title="同时在主号与小号目录中筛选与搜索">跨号</button>
      </div>
    </div>
    <div class="toc-list" id="tocList"><div class="toc-state">正在加载目录...</div></div>
  </aside>
  <main class="main">
    <div class="read-progress" id="readProgress"></div>
    <header class="topbar">
      <div class="topbar-group">
        <button class="btn" id="toggleSidebarBtn">☰ 目录</button>
        <button class="btn" id="starBtn">☆ 收藏</button>
      </div>
      <div class="topbar-group">
        <button class="btn" id="fontFamilyBtn">宋体</button>
        <button class="btn" id="fontDec">A-</button>
        <button class="btn" id="fontInc">A+</button>
        <button class="btn" id="themeCycleBtn">护眼</button>
      </div>
    </header>
    <div class="reader-scroll" id="readerScroll">
      <article class="article-wrap" id="articleContainer"><div class="toc-state">正在加载文章...</div></article>
    </div>
  </main>
<script>
const SOURCES = {manifest_json};
const SOURCE_MAP = Object.fromEntries(SOURCES.map(s => [s.id, s]));
const READ_KEY = "jinjianchen_read_ids_v1", STAR_KEY = "jinjianchen_star_ids_v1", LAST_KEY = "jinjianchen_last_id_v1";
const LAST_MAP_KEY = "jinjianchen_last_id_map_v1", ACTIVE_SOURCE_KEY = "jinjianchen_active_source_v1";
const THEME_KEY = "jinjianchen_theme_v1", FONT_KEY = "jinjianchen_font_v1", FAMILY_KEY = "jinjianchen_family_v1";
const THEMES = [
  {{ id: "sepia", label: "护眼" }},
  {{ id: "light", label: "浅色" }},
  {{ id: "dark",  label: "夜间" }}
];

function safeJsonParse(raw, fallback) {{
  try {{ return raw ? JSON.parse(raw) : fallback; }} catch (_) {{ return fallback; }}
}}
function parseHashState() {{
  const raw = (typeof location !== "undefined" && location.hash ? location.hash.slice(1) : "").trim();
  if (!raw) return {{ sourceId: null, articleId: null }};
  if (SOURCE_MAP[raw]) return {{ sourceId: raw, articleId: null }};
  const params = new URLSearchParams(raw);
  const s = params.get("source");
  const id = params.get("id");
  return {{ sourceId: s && SOURCE_MAP[s] ? s : null, articleId: id || null }};
}}

let readSet = new Set(safeJsonParse(localStorage.getItem(READ_KEY), []));
let starSet = new Set(safeJsonParse(localStorage.getItem(STAR_KEY), []));
let lastIdMap = safeJsonParse(localStorage.getItem(LAST_MAP_KEY), {{}});
if (!lastIdMap.main && localStorage.getItem(LAST_KEY)) {{
  lastIdMap.main = localStorage.getItem(LAST_KEY);
}}

const hashInit = parseHashState();
let activeSourceId = hashInit.sourceId || localStorage.getItem(ACTIVE_SOURCE_KEY) || SOURCES[0].id;
if (!SOURCE_MAP[activeSourceId]) activeSourceId = SOURCES[0].id;

let filterMode = "all", sortDesc = true, searchQuery = "", crossSearch = false, filteredList = [];
let fontSize = parseInt(localStorage.getItem(FONT_KEY) || "17", 10);
let isSerif = localStorage.getItem(FAMILY_KEY) === "serif";
let themeIdx = Math.max(0, THEMES.findIndex(t => t.id === (localStorage.getItem(THEME_KEY) || "sepia")));
let currentId = null;

const sourceArticles = {{}};
const loadingPromises = {{}};

function applyTheme() {{
  const t = THEMES[themeIdx];
  document.body.setAttribute("data-theme", t.id);
  document.getElementById("themeCycleBtn").textContent = t.label;
  localStorage.setItem(THEME_KEY, t.id);
}}
applyTheme();
document.body.setAttribute("data-font", isSerif ? "serif" : "sans");
document.getElementById("fontFamilyBtn").textContent = isSerif ? "黑体" : "宋体";
document.documentElement.style.setProperty("--font-size", fontSize + "px");
if (window.innerWidth <= 768) document.getElementById("sidebar").classList.add("collapsed");

function toggleSidebar(forceClose) {{
  const sb = document.getElementById("sidebar"), bd = document.getElementById("backdrop");
  if (forceClose === true) {{ sb.classList.add("collapsed"); bd.classList.remove("show"); }}
  else {{ sb.classList.toggle("collapsed"); if (window.innerWidth <= 768) bd.classList.toggle("show", !sb.classList.contains("collapsed")); }}
}}
function escapeHtml(s) {{
  return String(s).replace(/[&<>"']/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
}}
function decodeBasicEntities(s) {{
  return s
    .replace(/&nbsp;/gi, " ")
    .replace(/&amp;/gi, "&")
    .replace(/&lt;/gi, "<")
    .replace(/&gt;/gi, ">")
    .replace(/&quot;/gi, '"')
    .replace(/&#0*39;|&#x0*27;/gi, "'");
}}
function getSearchText(a) {{
  if (a._searchText === undefined) {{
    const bodyText = decodeBasicEntities((a.html || "").replace(/<[^>]+>/g, " "));
    a._searchText = (a.title + " " + a.date + " " + (a.account || "") + " " + (a.album || "") + " " + bodyText).toLowerCase();
  }}
  return a._searchText;
}}
function getActiveArticles() {{
  if (crossSearch) {{
    return SOURCES.flatMap(s => sourceArticles[s.id] || []);
  }}
  return sourceArticles[activeSourceId] || [];
}}
function findArticleById(id) {{
  if (!id) return null;
  for (const s of SOURCES) {{
    const list = sourceArticles[s.id];
    if (list) {{
      const hit = list.find(x => x.id === id);
      if (hit) return hit;
    }}
  }}
  return null;
}}
function updateSourceHeaderUI() {{
  const src = SOURCE_MAP[activeSourceId];
  document.querySelectorAll(".source-tab").forEach(btn => {{
    const isAct = btn.dataset.source === activeSourceId;
    btn.classList.toggle("active", isAct);
    btn.setAttribute("aria-selected", isAct ? "true" : "false");
  }});
  const meta = document.getElementById("metaLine");
  const input = document.getElementById("searchInput");
  const crossBtn = document.getElementById("crossSearchBtn");
  crossBtn.classList.toggle("cross-active", crossSearch);
  if (crossSearch) {{
    const total = SOURCES.reduce((acc, s) => acc + s.count, 0);
    meta.textContent = `跨号模式（主号 + 小号）· 共 ${{total}} 篇完整文章`;
    input.placeholder = "在全部公众号中搜索标题或正文...";
  }} else {{
    meta.textContent = `${{src.badge}}「${{src.account}}」· 共 ${{src.count}} 篇 · 更新于 ${{src.updatedAt}}`;
    input.placeholder = `在「${{src.account}}」中搜索标题或正文...`;
  }}
}}
function updateStarBtn() {{
  const starBtn = document.getElementById("starBtn");
  const isStarred = !!(currentId && starSet.has(currentId));
  starBtn.textContent = isStarred ? "★ 已收藏" : "☆ 收藏";
  starBtn.classList.toggle("starred", isStarred);
}}
function loadSourceData(sourceId) {{
  if (sourceArticles[sourceId]) return Promise.resolve(sourceArticles[sourceId]);
  if (loadingPromises[sourceId]) return loadingPromises[sourceId];
  const src = SOURCE_MAP[sourceId];
  const url = `${{src.dataUrl}}?v=${{encodeURIComponent(src.hash)}}`;
  loadingPromises[sourceId] = fetch(url)
    .then(resp => {{
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      return resp.json();
    }})
    .then(data => {{
      const list = Array.isArray(data.articles) ? data.articles : [];
      sourceArticles[sourceId] = list;
      delete loadingPromises[sourceId];
      return list;
    }})
    .catch(err => {{
      delete loadingPromises[sourceId];
      throw err;
    }});
  return loadingPromises[sourceId];
}}
function ensureAllSourcesLoaded() {{
  return Promise.all(SOURCES.map(s => loadSourceData(s.id)));
}}
function applyFilter(resetTocScroll) {{
  const pool = getActiveArticles();
  const terms = searchQuery.trim().toLowerCase().split(/\\s+/).filter(Boolean);
  filteredList = pool.filter(a => {{
    if (filterMode === "unread" && readSet.has(a.id)) return false;
    if (filterMode === "starred" && !starSet.has(a.id)) return false;
    if (terms.length) {{
      const text = getSearchText(a);
      if (!terms.every(t => text.includes(t))) return false;
    }}
    return true;
  }});
  filteredList.sort((a, b) => sortDesc ? (b.ts - a.ts) : (a.ts - b.ts));
  renderTOC(resetTocScroll);
}}
function renderTOC(resetTocScroll) {{
  const pool = getActiveArticles();
  const validRead = pool.filter(a => readSet.has(a.id)).length;
  const totalCount = crossSearch
    ? SOURCES.reduce((acc, s) => acc + s.count, 0)
    : SOURCE_MAP[activeSourceId].count;
  document.getElementById("readCounter").textContent = `已读 ${{validRead}} / ${{totalCount}}`;
  const box = document.getElementById("tocList");
  const prevScroll = resetTocScroll ? 0 : box.scrollTop;
  if (!filteredList.length) {{
    if (searchQuery.trim() && !crossSearch) {{
      box.innerHTML = `<div class="toc-state">当前目录没有匹配「${{escapeHtml(searchQuery.trim())}}」的文章<div><button class="btn" id="searchAllHintBtn">在全部公众号中搜索</button></div></div>`;
      const hintBtn = document.getElementById("searchAllHintBtn");
      if (hintBtn) hintBtn.addEventListener("click", () => toggleCrossSearch(true));
    }} else {{
      box.innerHTML = '<div class="toc-state">没有匹配的文章</div>';
    }}
    return;
  }}
  let lastMonth = "", htmlOut = "";
  filteredList.forEach(a => {{
    if (a.month !== lastMonth) {{ lastMonth = a.month; htmlOut += `<div class="month-header">${{escapeHtml(a.month)}}</div>`; }}
    const active = a.id === currentId ? "active" : "", read = readSet.has(a.id) ? "read" : "";
    const star = starSet.has(a.id) ? '<span class="star-badge">★</span>' : "";
    const srcMeta = SOURCE_MAP[a.sourceId] || SOURCE_MAP[activeSourceId];
    const sourcePill = crossSearch
      ? `<span class="toc-source-pill ${{a.sourceId === "alt" ? "is-alt" : "is-main"}}">${{escapeHtml(srcMeta.badge)}}</span>`
      : "";
    htmlOut += `<div class="toc-item ${{active}} ${{read}}" data-id="${{escapeHtml(a.id)}}">
      <div class="toc-title"><span class="toc-title-text">${{escapeHtml(a.title)}}</span>${{star}}</div>
      <div class="toc-sub"><span>${{escapeHtml((a.date || "未知日期").slice(0, 10))}}</span><span class="toc-meta-right">${{sourcePill}}<span>${{escapeHtml(a.album)}}</span></span></div>
    </div>`;
  }});
  box.innerHTML = htmlOut;
  box.scrollTop = prevScroll;
  box.querySelectorAll(".toc-item").forEach(el => el.addEventListener("click", () => {{
    openArticle(el.dataset.id); if (window.innerWidth <= 768) toggleSidebar(true);
  }}));
}}
function openArticle(id) {{
  const a = findArticleById(id); if (!a) return;
  currentId = id;
  lastIdMap[a.sourceId] = id;
  localStorage.setItem(LAST_MAP_KEY, JSON.stringify(lastIdMap));
  if (a.sourceId === "main") localStorage.setItem(LAST_KEY, id);
  readSet.add(id);
  localStorage.setItem(READ_KEY, JSON.stringify([...readSet]));
  updateStarBtn();
  const srcMeta = SOURCE_MAP[a.sourceId] || SOURCE_MAP[activeSourceId];
  const badgeCls = a.sourceId === "alt" ? "is-alt" : "is-main";
  document.getElementById("articleContainer").innerHTML = `
    <h1 class="article-title">${{escapeHtml(a.title)}}</h1>
    <div class="article-meta">
      <span class="source-badge ${{badgeCls}}">${{escapeHtml(srcMeta.badge)}} · ${{escapeHtml(a.account || srcMeta.account)}}</span>
      <span>合集：${{escapeHtml(a.album)}}</span>
      <span>发布时间：${{escapeHtml(a.date || "未知")}}</span>
      <a href="${{escapeHtml(a.url)}}" target="_blank" rel="noopener">微信原文 ↗</a>
    </div>
    <div class="article-body">${{a.html}}</div>
    <div class="nav-footer"><button class="btn" onclick="stepArticle(-1)">← 上一篇</button><button class="btn" onclick="stepArticle(1)">下一篇 →</button></div>`;
  document.getElementById("readerScroll").scrollTop = 0;
  document.getElementById("readProgress").style.width = "0%";
  renderTOC();
}}
function stepArticle(d) {{
  const idx = filteredList.findIndex(x => x.id === currentId);
  if (idx !== -1 && filteredList[idx + d]) openArticle(filteredList[idx + d].id);
}}
function syncUrlHash(sourceId) {{
  try {{
    if (typeof history !== "undefined" && history.replaceState && typeof location !== "undefined" && /^https?:$/.test(location.protocol)) {{
      history.replaceState(null, "", "#" + sourceId);
    }}
  }} catch (_) {{}}
}}
async function switchSource(sourceId, opts) {{
  if (!SOURCE_MAP[sourceId]) return;
  const options = opts || {{}};
  activeSourceId = sourceId;
  localStorage.setItem(ACTIVE_SOURCE_KEY, sourceId);
  if (!options.keepCrossSearch && crossSearch) crossSearch = false;
  syncUrlHash(sourceId);
  updateSourceHeaderUI();

  if (!sourceArticles[sourceId]) {{
    document.getElementById("tocList").innerHTML = '<div class="toc-state">正在加载目录...</div>';
  }}
  try {{
    const list = await loadSourceData(sourceId);
    if (activeSourceId !== sourceId) return;
    applyFilter(true);
    let targetId = options.openArticleId || lastIdMap[sourceId] || (list[0] ? list[0].id : null);
    if (targetId && !list.some(x => x.id === targetId)) targetId = list[0] ? list[0].id : null;
    if (targetId) {{
      openArticle(targetId);
    }} else {{
      currentId = null;
      updateStarBtn();
      document.getElementById("articleContainer").innerHTML = '<div class="toc-state">当前目录暂无可阅读文章</div>';
    }}
  }} catch (err) {{
    if (activeSourceId !== sourceId) return;
    const tip = typeof location !== "undefined" && location.protocol === "file:"
      ? "本地直接双击 HTML 受浏览器安全限制无法加载 data/*.json，请通过网站链接或本地 HTTP 服务访问。"
      : `目录加载失败（${{escapeHtml(err.message || err)}}）`;
    document.getElementById("tocList").innerHTML = `<div class="toc-state">${{tip}}<div><button class="btn" id="retryLoadBtn">重试加载</button></div></div>`;
    const retryBtn = document.getElementById("retryLoadBtn");
    if (retryBtn) retryBtn.addEventListener("click", () => switchSource(sourceId, options));
  }}
}}
async function toggleCrossSearch(forceState) {{
  const next = typeof forceState === "boolean" ? forceState : !crossSearch;
  crossSearch = next;
  updateSourceHeaderUI();
  if (crossSearch) {{
    const needFetch = SOURCES.some(s => !sourceArticles[s.id]);
    if (needFetch) {{
      document.getElementById("tocList").innerHTML = '<div class="toc-state">正在加载全部公众号目录...</div>';
    }}
    try {{
      await ensureAllSourcesLoaded();
      applyFilter(true);
    }} catch (err) {{
      document.getElementById("tocList").innerHTML = `<div class="toc-state">加载全部目录失败（${{escapeHtml(err.message || err)}}）</div>`;
    }}
  }} else {{
    applyFilter(true);
  }}
}}

document.querySelectorAll(".source-tab").forEach(btn => btn.addEventListener("click", () => {{
  const sid = btn.dataset.source;
  if (sid !== activeSourceId || crossSearch) switchSource(sid);
}}));
document.getElementById("crossSearchBtn").addEventListener("click", () => toggleCrossSearch());
document.getElementById("searchInput").addEventListener("input", e => {{ searchQuery = e.target.value; applyFilter(); }});
document.querySelectorAll(".chip[data-filter]").forEach(btn => btn.addEventListener("click", () => {{ document.querySelectorAll(".chip[data-filter]").forEach(b => b.classList.remove("active")); btn.classList.add("active"); filterMode = btn.dataset.filter; applyFilter(true); }}));
document.getElementById("sortBtn").addEventListener("click", e => {{ sortDesc = !sortDesc; e.target.textContent = sortDesc ? "最新 ↓" : "最早 ↑"; applyFilter(true); }});
document.getElementById("toggleSidebarBtn").addEventListener("click", () => toggleSidebar());
document.getElementById("backdrop").addEventListener("click", () => toggleSidebar(true));
document.getElementById("starBtn").addEventListener("click", () => {{ if (!currentId) return; if (starSet.has(currentId)) starSet.delete(currentId); else starSet.add(currentId); localStorage.setItem(STAR_KEY, JSON.stringify([...starSet])); updateStarBtn(); applyFilter(); }});
document.getElementById("fontFamilyBtn").addEventListener("click", e => {{ isSerif = !isSerif; localStorage.setItem(FAMILY_KEY, isSerif ? "serif" : "sans"); document.body.setAttribute("data-font", isSerif ? "serif" : "sans"); e.target.textContent = isSerif ? "黑体" : "宋体"; }});
document.getElementById("fontDec").addEventListener("click", () => {{ fontSize = Math.max(14, fontSize - 1); localStorage.setItem(FONT_KEY, String(fontSize)); document.documentElement.style.setProperty("--font-size", fontSize + "px"); }});
document.getElementById("fontInc").addEventListener("click", () => {{ fontSize = Math.min(24, fontSize + 1); localStorage.setItem(FONT_KEY, String(fontSize)); document.documentElement.style.setProperty("--font-size", fontSize + "px"); }});
document.getElementById("themeCycleBtn").addEventListener("click", () => {{ themeIdx = (themeIdx + 1) % THEMES.length; applyTheme(); }});
document.getElementById("readerScroll").addEventListener("scroll", e => {{ const el = e.target, max = el.scrollHeight - el.clientHeight; document.getElementById("readProgress").style.width = (max > 0 ? Math.min(100, (el.scrollTop / max) * 100) : 0) + "%"; }});
document.addEventListener("keydown", e => {{ if (document.activeElement.tagName === "INPUT") return; if (e.key === "ArrowLeft") stepArticle(-1); if (e.key === "ArrowRight") stepArticle(1); }});
let wasMobile = window.innerWidth <= 768;
window.addEventListener("resize", () => {{
  const isMobile = window.innerWidth <= 768;
  if (isMobile !== wasMobile) {{
    wasMobile = isMobile;
    if (isMobile) toggleSidebar(true);
    else document.getElementById("backdrop").classList.remove("show");
  }}
}});
window.addEventListener("hashchange", () => {{
  const h = parseHashState();
  if (h.sourceId && h.sourceId !== activeSourceId) switchSource(h.sourceId, {{ openArticleId: h.articleId }});
}});

switchSource(activeSourceId, {{ openArticleId: hashInit.articleId }});
</script>
</body>
</html>"""

    if os.path.exists(OUTPUT_HTML):
        try:
            with open(OUTPUT_HTML, "r", encoding="utf-8") as f:
                if f.read() == html_doc:
                    print(f"\n[3/3] {OUTPUT_HTML} 内容无变化，跳过重写。", flush=True)
                    return False
        except Exception:
            pass

    with open(OUTPUT_HTML, "w", encoding="utf-8") as f:
        f.write(html_doc)
    total_ok = sum(s["count"] for s in sources_manifest)
    summary = "，".join(f"{s['account']} {s['count']} 篇" for s in sources_manifest)
    print(f"\n[3/3] 已生成轻量阅读页 {OUTPUT_HTML}：共收录 {total_ok} 篇（{summary}）", flush=True)
    return True


def should_fetch_article(art: dict) -> bool:
    st = art.get("status")
    if st in ("ok", "deleted", "paid"):
        return False
    if st == "private":
        return RECHECK_UNAVAILABLE
    if st == "empty":
        if RECHECK_UNAVAILABLE:
            return True
        # 历史缓存中无 fail_count 的旧 empty 条目多为微信私密页，默认视为已探测完毕
        return int(art.get("fail_count", MAX_EMPTY_RETRIES)) < MAX_EMPTY_RETRIES
    if st and st != "pending":
        if RECHECK_UNAVAILABLE:
            return True
        return int(art.get("fail_count", 0)) < MAX_EMPTY_RETRIES + 1
    return True


def sync_source(source: dict) -> dict:
    account = source["account"]
    cache_file = source["cache_file"]
    id_prefix = source.get("id_prefix", "")
    cache = load_cache(cache_file, account)
    art_map = cache["articles"]

    print(f"\n========== 同步来源：{account}（{source['badge']}） ==========", flush=True)
    new_in_index = 0
    for album in source["albums"]:
        items = fetch_album_index(
            album,
            known_ids=set(art_map.keys()),
            full_sync=FULL_SYNC,
            id_prefix=id_prefix,
            account_name=account,
        )
        for item in items:
            aid = item["id"]
            if aid not in art_map:
                item["status"] = "pending"
                item["content_html"] = ""
                item["plain_text"] = ""
                item["fail_count"] = 0
                art_map[aid] = item
                new_in_index += 1
            else:
                art_map[aid]["title"] = item["title"]
                art_map[aid]["url"] = item["url"]

    save_cache(cache_file, cache)
    ok_before = sum(1 for a in art_map.values() if a.get("status") == "ok")
    print(
        f"目录同步完成（{account}）：缓存共 {len(art_map)} 篇"
        f"（已抓正文 {ok_before} 篇，本次新增目录 {new_in_index} 篇）。",
        flush=True,
    )

    pending = [a for a in art_map.values() if should_fetch_article(a)]
    pending.sort(key=lambda x: x.get("create_time", 0), reverse=True)
    if MAX_ARTICLES_PER_RUN is not None:
        pending = pending[:MAX_ARTICLES_PER_RUN]

    print(
        f"\n[2/3] 本轮待抓取正文（{account}）：{len(pending)} 篇"
        "（已成功、已删除、付费及私密/多次空内容条目自动跳过）",
        flush=True,
    )
    fetched_now = 0
    for idx, art in enumerate(pending, 1):
        print(f"  ({idx}/{len(pending)}) {art['date']} | {art['title']}", flush=True)
        status, content_html, plain_text = fetch_article_body(art["url"])
        if status == "captcha":
            print("\n⚠️ 触发微信人机验证限流，已安全暂停并保存当前进度！", flush=True)
            break

        art["status"] = status
        art["content_html"] = content_html
        art["plain_text"] = plain_text
        if status == "ok":
            art.pop("fail_count", None)
            fetched_now += 1
        elif status in ("deleted", "paid", "private"):
            art.pop("fail_count", None)
            print(f"     -> 状态：{status}（已标记跳过，不再重复抓取）", flush=True)
        else:
            art["fail_count"] = int(art.get("fail_count", 0)) + 1
            print(f"     -> 状态：{status}（累计失败 {art['fail_count']} 次，不会录入阅读目录）", flush=True)

        if idx % 5 == 0:
            save_cache(cache_file, cache)
        time.sleep(random.uniform(*ARTICLE_FETCH_DELAY))

    save_cache(cache_file, cache)
    print(f"本轮成功新增正文备份（{account}）：{fetched_now} 篇。", flush=True)
    return cache


def main():
    sources_manifest = []
    for source in SOURCES:
        cache = sync_source(source)
        sources_manifest.append(write_source_data(source, cache))

    generate_reader_html(sources_manifest)


if __name__ == "__main__":
    main()
