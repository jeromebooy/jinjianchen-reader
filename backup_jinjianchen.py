#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
微信公众号「金渐成」GitHub Pages 自动备份 & 纯阅读网页生成器（排版精修版）
优化内容：
  1. 彻底清理微信嵌套段落、空段落(&nbsp;/零宽空格)与多余连续空行，消除大段留白（对已有缓存立刻生效，无需重抓）
  2. 手机端顶部工具栏精简合并主题切换按钮，解决右侧「夜间」溢出和标题顶部裁切问题
  3. 仅展示有完整正文的文章，支持按月分组、星标收藏、宋体/黑体、字号调节、全文搜索与阅读进度条
  4. 识别微信私密文章（private SPA 页）并支持增量合集同步与无变化跳过重写，减少无效请求与空提交
"""

import datetime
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

ACCOUNT_NAME = "金渐成"
CACHE_FILE = "jinjianchen_cache.json"
OUTPUT_HTML = "index.html"

ALBUMS = [
    {
        "name": "历史文章",
        "biz": "MzYzOTU1NTUzNw==",
        "album_id": "4319967935826853894",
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


def clean_reading_html(raw_html: str) -> str:
    """强力清理微信正文中嵌套段落、空段落、&nbsp;、零宽空格和多余换行，彻底消除大块留白。"""
    if not raw_html:
        return ""
    s = raw_html
    # 去除零宽空格、BOM 和不间断空格占位
    s = s.replace("\u200b", "").replace("\ufeff", "").replace("\xa0", " ").replace("&nbsp;", " ")
    # 移除空的 <span> / <strong> / <b> / <em>
    for _ in range(3):
        s = re.sub(r"<(span|strong|b|em|i)>\s*</\1>", "", s, flags=re.I)
    # 展开嵌套的 <p><p>...</p></p>
    for _ in range(4):
        s = re.sub(r"<p>\s*<p>", "<p>", s, flags=re.I)
        s = re.sub(r"</p>\s*</p>", "</p>", s, flags=re.I)
    # 去除段落开头和结尾多余的 <br>
    s = re.sub(r"<p>(?:\s|<br\s*/?>)+", "<p>", s, flags=re.I)
    s = re.sub(r"(?:\s|<br\s*/?>)+</p>", "</p>", s, flags=re.I)
    # 删除只包含空白、<br> 或空内联标签的空段落
    for _ in range(3):
        s = re.sub(r"<p>(?:\s|<br\s*/?>|</?(?:span|strong|b|em|i)>)*</p>", "", s, flags=re.I)
    # 合并连续多个 <br> 为单个
    s = re.sub(r"(?:<br\s*/?>\s*){2,}", "<br>", s, flags=re.I)
    # 去除独立游离的 <br> 夹在 </p> 和 <p> 之间
    s = re.sub(r"</p>(?:\s|<br\s*/?>)+<p>", "</p><p>", s, flags=re.I)
    return s.strip()


def fetch_album_index(album: dict, known_ids: set = None, full_sync: bool = False) -> list:
    articles = []
    seen_keys = set()
    known_ids = known_ids or set()
    begin_msgid = ""
    begin_itemidx = ""
    page = 1

    mode_label = "全量" if (full_sync or not known_ids) else "增量"
    print(f"\n[1/3] 正在{mode_label}同步合集「{album['name']}」目录...", flush=True)
    while True:
        params = {
            "action": "getalbum",
            "__biz": album["biz"],
            "album_id": album["album_id"],
            "count": "20",
            "is_reverse": "0",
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
        for item in items:
            msgid = str(item.get("msgid", ""))
            itemidx = str(item.get("itemidx", "1"))
            key = f"{msgid}_{itemidx}" if msgid else item.get("url", "")
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            if key not in known_ids:
                new_in_cache += 1
            art_url = html.unescape(item.get("url", "")).replace("http://", "https://", 1)
            articles.append(
                {
                    "id": key,
                    "album": album["name"],
                    "title": html.unescape(item.get("title", "无标题")).strip(),
                    "url": art_url,
                    "create_time": int(item.get("create_time", 0) or 0),
                    "date": format_ts(item.get("create_time", 0)),
                    "msgid": msgid,
                    "itemidx": itemidx,
                }
            )
            added += 1

        print(
            f"  已加载第 {page} 页，累计读取 {len(articles)} 篇（本页 {added} 篇，其中未缓存 {new_in_cache} 篇）",
            flush=True,
        )

        if not full_sync and known_ids and new_in_cache == 0:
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
        elif tag in ("section", "div"):
            # 不再把 section/div 强行转成嵌套 p，避免制造多层空段落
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


def load_cache() -> dict:
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"account": ACCOUNT_NAME, "articles": {}}


def save_cache(cache: dict) -> bool:
    serialized = json.dumps(cache, ensure_ascii=False, indent=2)
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                if f.read() == serialized:
                    return False
        except Exception:
            pass
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        f.write(serialized)
    return True


def generate_reader_html(cache: dict) -> bool:
    valid_articles = [
        a for a in cache["articles"].values()
        if a.get("status") == "ok" and (a.get("content_html") or "").strip()
    ]
    valid_articles.sort(key=lambda x: x.get("create_time", 0), reverse=True)

    payload = [
        {
            "id": a["id"],
            "album": a.get("album", "历史文章"),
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

    json_data = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")

    def render_doc(generated_at: str) -> str:
        return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>{html.escape(ACCOUNT_NAME)} · 纯阅读目录</title>
<style>
  :root {{
    --bg: #ffffff; --sidebar-bg: #f7f7f8; --surface: #ffffff;
    --card-hover: #eceef1; --card-active: #e6eefc; --text: #1c1e21;
    --muted: #6b7280; --border: #e5e7eb; --accent: #2563eb; --star: #f59e0b;
    --font-size: 17px; --line-height: 1.78;
    --reader-font: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  }}
  [data-theme="sepia"] {{
    --bg: #f7f1e3; --sidebar-bg: #efe7d4; --surface: #faf6ec;
    --card-hover: #e6dcc4; --card-active: #ded0b1; --text: #362d22;
    --muted: #7a6b57; --border: #dfd3b9; --accent: #9a5b13;
  }}
  [data-theme="dark"] {{
    --bg: #141619; --sidebar-bg: #1b1e23; --surface: #20242a;
    --card-hover: #262b33; --card-active: #1e2d44; --text: #e2e5ea;
    --muted: #939aa4; --border: #2c313a; --accent: #60a5fa;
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
    width: 330px; min-width: 280px; background: var(--sidebar-bg);
    border-right: 1px solid var(--border); display: flex; flex-direction: column;
    transition: transform 0.22s ease, margin-left 0.22s ease; z-index: 30;
    padding-top: env(safe-area-inset-top);
  }}
  .sidebar.collapsed {{ margin-left: -330px; }}
  .sidebar-header {{ padding: 14px 14px 12px; border-bottom: 1px solid var(--border); }}
  .brand-row {{ display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 4px; }}
  .brand {{ font-size: 18px; font-weight: 700; }}
  .progress-pill {{ font-size: 11px; color: var(--muted); background: var(--bg); border: 1px solid var(--border); padding: 2px 8px; border-radius: 999px; }}
  .meta-line {{ font-size: 12px; color: var(--muted); margin-bottom: 10px; }}
  .search-input {{ width: 100%; padding: 8px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--text); font-size: 14px; outline: none; }}
  .filter-row {{ display: flex; gap: 6px; margin-top: 9px; flex-wrap: wrap; }}
  .chip {{ border: 1px solid var(--border); background: var(--surface); color: var(--muted); padding: 4px 10px; border-radius: 999px; font-size: 12px; cursor: pointer; }}
  .chip.active {{ background: var(--accent); color: #fff; border-color: var(--accent); }}
  .toc-list {{ flex: 1; overflow-y: auto; padding: 6px 8px 28px; -webkit-overflow-scrolling: touch; }}
  .month-header {{ position: sticky; top: 0; background: var(--sidebar-bg); color: var(--muted); font-size: 12px; font-weight: 600; padding: 8px 8px 4px; z-index: 2; }}
  .toc-item {{ padding: 10px 11px; border-radius: 8px; cursor: pointer; margin-bottom: 3px; }}
  .toc-item:hover {{ background: var(--card-hover); }}
  .toc-item.active {{ background: var(--card-active); }}
  .toc-item.read .toc-title-text {{ opacity: 0.62; }}
  .toc-title {{ font-size: 14px; font-weight: 500; line-height: 1.45; margin-bottom: 4px; display: flex; justify-content: space-between; gap: 6px; }}
  .toc-sub {{ font-size: 12px; color: var(--muted); display: flex; justify-content: space-between; }}
  .star-badge {{ color: var(--star); font-size: 13px; flex-shrink: 0; }}
  .main {{ flex: 1; display: flex; flex-direction: column; min-width: 0; padding-top: env(safe-area-inset-top); }}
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
    border-bottom: 1px solid var(--border); display: flex; flex-wrap: wrap; gap: 10px 14px;
  }}
  .article-meta a {{ color: var(--accent); text-decoration: none; }}
  .article-body {{
    font-family: var(--reader-font); font-size: var(--font-size); line-height: var(--line-height);
    letter-spacing: 0.02em; word-break: break-word;
  }}
  /* 紧凑舒适的段落间距，消除多余空隙 */
  .article-body p {{ margin: 0 0 0.85em 0; }}
  .article-body p:empty {{ display: none; }}
  .article-body br + br {{ display: none; }}
  .article-body h1, .article-body h2, .article-body h3 {{ margin: 1.3em 0 0.5em; line-height: 1.4; }}
  .article-body blockquote {{
    margin: 1em 0; padding: 10px 14px; border-left: 3px solid var(--accent);
    background: var(--sidebar-bg); color: var(--muted); border-radius: 0 6px 6px 0;
  }}
  .article-body img {{ max-width: 100%; height: auto; border-radius: 8px; margin: 12px auto; display: block; }}
  .nav-footer {{
    margin-top: 36px; padding-top: 16px; border-top: 1px solid var(--border);
    display: flex; justify-content: space-between; gap: 12px;
  }}
  .backdrop {{ display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.35); z-index: 25; }}
  .backdrop.show {{ display: block; }}
  @media (max-width: 768px) {{
    .sidebar {{ position: fixed; top: 0; left: 0; height: 100dvh; width: 84vw; max-width: 330px; box-shadow: 2px 0 20px rgba(0,0,0,0.22); }}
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
        <div class="brand">{html.escape(ACCOUNT_NAME)} · 纯阅读目录</div>
        <span class="progress-pill" id="readCounter">已读 0 / {len(payload)}</span>
      </div>
      <div class="meta-line">共收录 {len(payload)} 篇完整文章 · 更新于 {generated_at}</div>
      <input id="searchInput" class="search-input" type="search" placeholder="搜索文章标题或正文关键词..." />
      <div class="filter-row">
        <button class="chip active" data-filter="all">全部</button>
        <button class="chip" data-filter="unread">未读</button>
        <button class="chip" data-filter="starred">★ 收藏</button>
        <button class="chip" id="sortBtn">最新 ↓</button>
      </div>
    </div>
    <div class="toc-list" id="tocList"></div>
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
      <article class="article-wrap" id="articleContainer"></article>
    </div>
  </main>
<script>
const ARTICLES = {json_data};
const READ_KEY = "jinjianchen_read_ids_v1", STAR_KEY = "jinjianchen_star_ids_v1", LAST_KEY = "jinjianchen_last_id_v1";
const THEME_KEY = "jinjianchen_theme_v1", FONT_KEY = "jinjianchen_font_v1", FAMILY_KEY = "jinjianchen_family_v1";
const THEMES = [
  {{ id: "sepia", label: "护眼" }},
  {{ id: "light", label: "浅色" }},
  {{ id: "dark",  label: "夜间" }}
];

let readSet = new Set(JSON.parse(localStorage.getItem(READ_KEY) || "[]"));
let starSet = new Set(JSON.parse(localStorage.getItem(STAR_KEY) || "[]"));
let filterMode = "all", sortDesc = true, searchQuery = "", filteredList = [];
let fontSize = parseInt(localStorage.getItem(FONT_KEY) || "17", 10);
let isSerif = localStorage.getItem(FAMILY_KEY) === "serif";
let themeIdx = Math.max(0, THEMES.findIndex(t => t.id === (localStorage.getItem(THEME_KEY) || "sepia")));
let currentId = localStorage.getItem(LAST_KEY) || (ARTICLES[0] ? ARTICLES[0].id : null);
if (currentId && !ARTICLES.some(x => x.id === currentId)) currentId = ARTICLES[0] ? ARTICLES[0].id : null;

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
    a._searchText = (a.title + " " + a.date + " " + bodyText).toLowerCase();
  }}
  return a._searchText;
}}
function updateStarBtn() {{
  const starBtn = document.getElementById("starBtn");
  const isStarred = !!(currentId && starSet.has(currentId));
  starBtn.textContent = isStarred ? "★ 已收藏" : "☆ 收藏";
  starBtn.classList.toggle("starred", isStarred);
}}
function applyFilter() {{
  const terms = searchQuery.trim().toLowerCase().split(/\\s+/).filter(Boolean);
  filteredList = ARTICLES.filter(a => {{
    if (filterMode === "unread" && readSet.has(a.id)) return false;
    if (filterMode === "starred" && !starSet.has(a.id)) return false;
    if (terms.length) {{
      const text = getSearchText(a);
      if (!terms.every(t => text.includes(t))) return false;
    }}
    return true;
  }});
  filteredList.sort((a, b) => sortDesc ? (b.ts - a.ts) : (a.ts - b.ts));
  renderTOC();
}}
function renderTOC() {{
  const validRead = [...readSet].filter(id => ARTICLES.some(a => a.id === id)).length;
  document.getElementById("readCounter").textContent = `已读 ${{validRead}} / ${{ARTICLES.length}}`;
  const box = document.getElementById("tocList");
  const prevScroll = box.scrollTop;
  if (!filteredList.length) {{ box.innerHTML = '<div style="padding:18px;color:var(--muted);font-size:13px;">没有匹配的文章</div>'; return; }}
  let lastMonth = "", htmlOut = "";
  filteredList.forEach(a => {{
    if (a.month !== lastMonth) {{ lastMonth = a.month; htmlOut += `<div class="month-header">${{escapeHtml(a.month)}}</div>`; }}
    const active = a.id === currentId ? "active" : "", read = readSet.has(a.id) ? "read" : "";
    const star = starSet.has(a.id) ? '<span class="star-badge">★</span>' : "";
    htmlOut += `<div class="toc-item ${{active}} ${{read}}" data-id="${{escapeHtml(a.id)}}">
      <div class="toc-title"><span class="toc-title-text">${{escapeHtml(a.title)}}</span>${{star}}</div>
      <div class="toc-sub"><span>${{escapeHtml((a.date || "未知日期").slice(0, 10))}}</span><span>${{escapeHtml(a.album)}}</span></div>
    </div>`;
  }});
  box.innerHTML = htmlOut;
  box.scrollTop = prevScroll;
  box.querySelectorAll(".toc-item").forEach(el => el.addEventListener("click", () => {{
    openArticle(el.dataset.id); if (window.innerWidth <= 768) toggleSidebar(true);
  }}));
}}
function openArticle(id) {{
  const a = ARTICLES.find(x => x.id === id); if (!a) return;
  currentId = id; localStorage.setItem(LAST_KEY, id); readSet.add(id); localStorage.setItem(READ_KEY, JSON.stringify([...readSet]));
  updateStarBtn();
  document.getElementById("articleContainer").innerHTML = `
    <h1 class="article-title">${{escapeHtml(a.title)}}</h1>
    <div class="article-meta"><span>公众号：{html.escape(ACCOUNT_NAME)}</span><span>合集：${{escapeHtml(a.album)}}</span><span>发布时间：${{escapeHtml(a.date || "未知")}}</span><a href="${{escapeHtml(a.url)}}" target="_blank" rel="noopener">微信原文 ↗</a></div>
    <div class="article-body">${{a.html}}</div>
    <div class="nav-footer"><button class="btn" onclick="stepArticle(-1)">← 上一篇</button><button class="btn" onclick="stepArticle(1)">下一篇 →</button></div>`;
  document.getElementById("readerScroll").scrollTop = 0; document.getElementById("readProgress").style.width = "0%"; renderTOC();
}}
function stepArticle(d) {{ const idx = filteredList.findIndex(x => x.id === currentId); if (idx !== -1 && filteredList[idx + d]) openArticle(filteredList[idx + d].id); }}
function escapeHtml(s) {{ return String(s).replace(/[&<>"']/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c])); }}

document.getElementById("searchInput").addEventListener("input", e => {{ searchQuery = e.target.value; applyFilter(); }});
document.querySelectorAll(".chip[data-filter]").forEach(btn => btn.addEventListener("click", () => {{ document.querySelectorAll(".chip[data-filter]").forEach(b => b.classList.remove("active")); btn.classList.add("active"); filterMode = btn.dataset.filter; applyFilter(); }}));
document.getElementById("sortBtn").addEventListener("click", e => {{ sortDesc = !sortDesc; e.target.textContent = sortDesc ? "最新 ↓" : "最早 ↑"; applyFilter(); }});
document.getElementById("toggleSidebarBtn").addEventListener("click", () => toggleSidebar());
document.getElementById("backdrop").addEventListener("click", () => toggleSidebar(true));
document.getElementById("starBtn").addEventListener("click", () => {{ if (!currentId) return; if (starSet.has(currentId)) starSet.delete(currentId); else starSet.add(currentId); localStorage.setItem(STAR_KEY, JSON.stringify([...starSet])); updateStarBtn(); applyFilter(); }});
document.getElementById("fontFamilyBtn").addEventListener("click", e => {{ isSerif = !isSerif; localStorage.setItem(FAMILY_KEY, isSerif ? "serif" : "sans"); document.body.setAttribute("data-font", isSerif ? "serif" : "sans"); e.target.textContent = isSerif ? "黑体" : "宋体"; }});
document.getElementById("fontDec").addEventListener("click", () => {{ fontSize = Math.max(14, fontSize - 1); localStorage.setItem(FONT_KEY, String(fontSize)); document.documentElement.style.setProperty("--font-size", fontSize + "px"); }});
document.getElementById("fontInc").addEventListener("click", () => {{ fontSize = Math.min(24, fontSize + 1); localStorage.setItem(FONT_KEY, String(fontSize)); document.documentElement.style.setProperty("--font-size", fontSize + "px"); }});
document.getElementById("themeCycleBtn").addEventListener("click", () => {{ themeIdx = (themeIdx + 1) % THEMES.length; applyTheme(); }});
document.getElementById("readerScroll").addEventListener("scroll", e => {{ const el = e.target, max = el.scrollHeight - el.clientHeight; document.getElementById("readProgress").style.width = (max > 0 ? Math.min(100, (el.scrollTop / max) * 100) : 0) + "%"; }});
document.addEventListener("keydown", e => {{ if (document.activeElement.tagName === "INPUT") return; if (e.key === "ArrowLeft") stepArticle(-1); if (e.key === "ArrowRight") stepArticle(1); }});
applyFilter(); if (currentId) openArticle(currentId);
</script>
</body>
</html>"""

    existing_html = ""
    prev_generated_at = ""
    if os.path.exists(OUTPUT_HTML):
        try:
            with open(OUTPUT_HTML, "r", encoding="utf-8") as f:
                existing_html = f.read()
            m_ts = re.search(r"更新于 (\d{4}-\d{2}-\d{2} \d{2}:\d{2})</div>", existing_html)
            if m_ts:
                prev_generated_at = m_ts.group(1)
        except Exception:
            pass

    if existing_html and prev_generated_at and render_doc(prev_generated_at) == existing_html:
        print(f"\n[3/3] {OUTPUT_HTML} 内容无变化（共 {len(payload)} 篇），跳过重写。", flush=True)
        return False

    bj_tz = datetime.timezone(datetime.timedelta(hours=8))
    generated_at = datetime.datetime.now(bj_tz).strftime("%Y-%m-%d %H:%M")
    html_doc = render_doc(generated_at)
    with open(OUTPUT_HTML, "w", encoding="utf-8") as f:
        f.write(html_doc)
    skipped = len(cache["articles"]) - len(payload)
    print(f"\n[3/3] 已生成 {OUTPUT_HTML}：共收录 {len(payload)} 篇有正文文章（已自动过滤 {skipped} 篇已删/私密/无正文条目）", flush=True)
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


def main():
    cache = load_cache()
    art_map = cache["articles"]

    new_in_index = 0
    for album in ALBUMS:
        items = fetch_album_index(album, known_ids=set(art_map.keys()), full_sync=FULL_SYNC)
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

    save_cache(cache)
    ok_before = sum(1 for a in art_map.values() if a.get("status") == "ok")
    print(f"目录同步完成：缓存共 {len(art_map)} 篇（已抓正文 {ok_before} 篇，本次新增目录 {new_in_index} 篇）。", flush=True)

    pending = [a for a in art_map.values() if should_fetch_article(a)]
    pending.sort(key=lambda x: x.get("create_time", 0), reverse=True)
    if MAX_ARTICLES_PER_RUN is not None:
        pending = pending[:MAX_ARTICLES_PER_RUN]

    print(f"\n[2/3] 本轮待抓取正文：{len(pending)} 篇（已成功、已删除、付费及私密/多次空内容条目自动跳过）", flush=True)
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
            save_cache(cache)
        time.sleep(random.uniform(*ARTICLE_FETCH_DELAY))

    save_cache(cache)
    print(f"本轮成功新增正文备份：{fetched_now} 篇。", flush=True)
    generate_reader_html(cache)


if __name__ == "__main__":
    main()
