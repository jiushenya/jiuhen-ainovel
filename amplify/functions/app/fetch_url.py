"""URL 抓取：移植自本地版 fetch_novel_url.py，改用标准库 html.parser（无 lxml）。

差异：只返回合并后的纯文本（不落盘）；不支持 docx 直链；正文 XPath 只支持
//tag、//*[@id="x"]、//tag[@id="x"]、//tag[@class="x"] 这类简单形式。
"""
from __future__ import annotations

import gzip
import html as html_module
import re
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse

from split_text import is_chapter_heading

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
BLOCK_TAGS = {
    "p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
    "section", "article", "blockquote", "pre", "table", "ul", "ol", "dl",
    "dt", "dd", "figure", "figcaption", "main", "header", "footer", "aside", "nav",
}
SKIP_TAGS = {"script", "style", "noscript", "svg", "template"}
VOID_TAGS = {"br", "hr", "img", "input", "meta", "link", "area", "base", "col", "embed", "source", "track", "wbr"}
NOISE_LINE_RE = re.compile(
    r"^(上一章|下一章|上一页|下一页|返回目录|返回书页|加入书签|推荐本书|查看目录|"
    r"章节目录|最新更新|最新章节|手机阅读|加入书架|投推荐票|章节报错|报错|字体|"
    r"字号|字体大小|背景色)\s*[←→<>:：]*$"
)
NEXT_PAGE_TEXTS = {"下一页", "下页", "下一页>", "下一页»", "下一頁", "下頁", "下一頁»"}


class FetchError(Exception):
    pass


class Node:
    __slots__ = ("tag", "attrs", "children", "text_parts")

    def __init__(self, tag, attrs):
        self.tag = tag
        self.attrs = dict(attrs)
        self.children = []
        self.text_parts = []  # (顺序) 文本与子节点交错保存为 str 或 Node

    def get(self, name, default=None):
        return self.attrs.get(name, default)

    def iter(self, tag=None):
        for child in self.children:
            if tag is None or child.tag == tag:
                yield child
            yield from child.iter(tag)

    def text_content(self):
        parts = []
        for item in self.text_parts:
            parts.append(item if isinstance(item, str) else item.text_content())
        return "".join(parts)


class _DomBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("document", [])
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = Node(tag.lower(), attrs)
        parent = self.stack[-1]
        parent.children.append(node)
        parent.text_parts.append(node)
        if tag.lower() not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() not in VOID_TAGS and len(self.stack) > 1:
            self.stack.pop()

    def handle_endtag(self, tag):
        tag = tag.lower()
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].text_parts.append(data)


def parse_html(text: str) -> Node:
    if not text.strip():
        raise FetchError("页面内容为空")
    builder = _DomBuilder()
    builder.feed(text)
    builder.close()
    return builder.root


def normalize_space(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def _decode_body(blob: bytes, content_type: str, encoding: str | None = None) -> str:
    candidates = []
    if encoding:
        candidates.append(encoding)
    m = re.search(r"charset\s*=\s*[\"']?([\w-]+)", content_type or "", re.IGNORECASE)
    if m:
        candidates.append(m.group(1))
    m = re.search(rb"charset\s*=\s*[\"']?\s*([A-Za-z0-9_-]+)", blob[:6000], re.IGNORECASE)
    if m:
        candidates.append(m.group(1).decode("ascii", errors="ignore"))
    candidates.extend(["utf-8-sig", "gb18030"])
    seen = set()
    for enc in candidates:
        key = enc.lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            return blob.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return blob.decode("utf-8", errors="replace")


def http_get(url: str, timeout: float, headers: dict) -> tuple[bytes, dict, str]:
    if urlparse(url).scheme not in {"http", "https"}:
        raise FetchError(f"只支持 http/https URL：{url}")
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            blob = resp.read()
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            final_url = resp.geturl()
            if "gzip" in hdrs.get("content-encoding", "").lower():
                blob = gzip.decompress(blob)
            return blob, hdrs, final_url
    except urllib.error.HTTPError as exc:
        raise FetchError(f"HTTP {exc.code}：{url}") from exc
    except urllib.error.URLError as exc:
        raise FetchError(f"无法访问：{url}（{exc.reason}）") from exc
    except TimeoutError as exc:
        raise FetchError(f"请求超时：{url}") from exc


def element_to_text(element: Node) -> str:
    parts = []

    def walk(node):
        if node.tag in SKIP_TAGS:
            return
        is_block = node.tag in BLOCK_TAGS
        if is_block:
            parts.append("\n")
        for item in node.text_parts:
            if isinstance(item, str):
                parts.append(item)
            else:
                walk(item)
        if is_block:
            parts.append("\n")

    walk(element)
    raw = html_module.unescape("".join(parts)).replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for line in raw.split("\n"):
        line = re.sub(r"[ \t\u3000]+", " ", line).strip()
        if line and not NOISE_LINE_RE.match(line):
            lines.append(line)
    return "\n".join(lines).strip()


_XPATH_RE = re.compile(
    r"^//(?P<tag>[a-zA-Z][\w-]*|\*)(?:\[@(?P<attr>id|class)\s*=\s*[\"'](?P<val>[^\"']+)[\"']\])?$"
)


def _xpath_select(root: Node, xpath: str) -> list[Node]:
    m = _XPATH_RE.match(xpath.strip())
    if not m:
        raise FetchError(
            "云端版正文 XPath 只支持 //tag、//*[@id=\"x\"]、//tag[@class=\"x\"] 简单形式："
            + xpath)
    tag, attr, val = m.group("tag").lower(), m.group("attr"), m.group("val")
    out = []
    for node in root.iter():
        if tag != "*" and node.tag != tag:
            continue
        if attr == "id" and node.get("id") != val:
            continue
        if attr == "class" and val not in (node.get("class") or "").split():
            continue
        out.append(node)
    return out


def extract_main_text(root: Node, content_xpath: str | None = None) -> str:
    if content_xpath:
        nodes = _xpath_select(root, content_xpath)
        if not nodes:
            raise FetchError(f"正文 XPath 没选中任何节点：{content_xpath}")
        return element_to_text(nodes[0])
    candidates = []
    body = next(root.iter("body"), None)
    if body is not None:
        candidates.append(body)
    for tag in ("article", "main", "div", "section", "td", "pre"):
        candidates.extend(root.iter(tag))
    best, best_score = None, 0.0
    for el in candidates:
        raw = el.text_content() or ""
        n = len(re.sub(r"\s", "", raw))
        if n < 30:
            continue
        link_chars = len(re.sub(r"\s", "", "".join(a.text_content() for a in el.iter("a"))))
        density = min(link_chars / max(n, 1), 0.95)
        score = n * (1.0 - density)
        label = (el.get("id") or "") + " " + (el.get("class") or "")
        if el.tag in {"article", "main"}:
            score *= 1.2
        if re.search(r"content|chapter|book|text|read|article|正文|章节|内容|阅读", label, re.IGNORECASE):
            score *= 1.25
        if re.search(r"nav|menu|footer|header|comment|recommend|sidebar|pagination", label, re.IGNORECASE):
            score *= 0.5
        if el.tag == "body":
            score *= 0.9
        if score > best_score:
            best_score, best = score, el
    if best is None:
        raise FetchError("找不到足够长的正文区块，可用正文 XPath 指定正文节点")
    text = element_to_text(best)
    if len(re.sub(r"\s", "", text)) < 30:
        raise FetchError("提取到的正文太短，可用正文 XPath 指定正文节点")
    return text


def _chinese_to_int(text: str):
    digits = {"零": 0, "〇": 0, "一": 1, "壹": 1, "二": 2, "贰": 2, "貳": 2,
              "两": 2, "兩": 2, "三": 3, "叁": 3, "參": 3, "四": 4, "肆": 4,
              "五": 5, "伍": 5, "六": 6, "陆": 6, "陸": 6, "七": 7, "柒": 7,
              "八": 8, "捌": 8, "九": 9, "玖": 9}
    units = {"十": 10, "拾": 10, "百": 100, "佰": 100, "千": 1000, "仟": 1000}
    total = current = 0
    for ch in text:
        if ch in digits:
            current = digits[ch]
        elif ch in units:
            total += (current if current else 1) * units[ch]
            current = 0
        elif ch == "万":
            total = (total + current) * 10000
            current = 0
        else:
            return None
    return total + current


def chapter_sort_key(title: str):
    s = title.strip()
    m = re.search(r"第\s*([0-9０-９零〇一二两兩三四五六七八九十百千万萬壹贰貳叁參肆伍陆陸柒捌玖拾佰仟]+)\s*[章回节節]", s)
    if not m:
        m = re.search(r"第\s*([0-9０-９零〇一二两兩三四五六七八九十百千万萬]+)\s*[卷部篇集折]", s)
    if m:
        num = m.group(1).translate(str.maketrans("０１２３４５６７８９", "0123456789"))
        return int(num) if num.isdigit() else _chinese_to_int(num)
    m = re.search(r"Chapter\s+(\d+)", s, re.IGNORECASE)
    if m:
        return int(m.group(1))
    if any(word in s for word in ("序章", "序言", "序幕", "楔子", "引子", "前言")):
        return 0
    if "番外" in s:
        return 10 ** 9 - 5
    if any(word in s for word in ("尾声", "尾聲", "终章", "終章", "终曲", "后记", "後記")):
        return 10 ** 9 - 10
    return None


def _md_strip(text: str) -> str:
    return re.sub(r"^#{1,6}\s*", "", text.strip()).strip()


def _strip_leading_title(text: str, title: str) -> str:
    lines = text.splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines:
        first = _md_strip(lines[0].strip())
        if first == title or (len(first) <= 60 and first[:1] == "第" and any(c in first for c in "章回节節")):
            lines = lines[1:]
    while lines and not lines[0].strip():
        lines.pop(0)
    return "\n".join(lines).strip()


def find_chapter_links(root: Node, base_url: str, link_pattern: str | None = None):
    base_host = urlparse(base_url).netloc.lower()
    raw, seen = [], set()
    regex = re.compile(link_pattern, re.IGNORECASE) if link_pattern else None
    for a in root.iter("a"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "#")):
            continue
        title = normalize_space(a.text_content() or "")
        if not title or len(title) > 80:
            continue
        full = urljoin(base_url, href)
        full_no_frag = urldefrag(full)[0]
        if regex:
            if not (regex.search(title) or regex.search(full)):
                continue
        elif not is_chapter_heading(_md_strip(title)):
            continue
        if urlparse(full_no_frag).scheme not in {"http", "https"}:
            continue
        if full_no_frag in seen:
            continue
        seen.add(full_no_frag)
        raw.append((title, full_no_frag, urlparse(full_no_frag).netloc.lower() == base_host))
    same_host = [item for item in raw if item[2]]
    if same_host:
        raw = same_host
    links = [(title, url) for title, url, _ in raw]
    if not links:
        return []
    keys = [chapter_sort_key(title) for title, _ in links]
    if all(k is not None for k in keys) and len(set(keys)) == len(keys):
        links = [x for _, x in sorted(zip(keys, links), key=lambda pair: pair[0])]
    return links


def find_next_page(root: Node, base_url: str):
    for a in root.iter("a"):
        title = normalize_space(a.text_content() or "")
        if title in NEXT_PAGE_TEXTS or title.startswith("下一页"):
            href = urljoin(base_url, (a.get("href") or "").strip())
            if href.startswith(("http://", "https://")) and urldefrag(href)[0] != urldefrag(base_url)[0]:
                return href
    return None


def _make_headers(cookie: str | None = None) -> dict:
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
    }
    if cookie:
        headers["Cookie"] = cookie
    return headers


def _crawl_toc(toc_url, root, opts, headers, log) -> str:
    links = find_chapter_links(root, toc_url, opts.get("link_pattern"))
    if not links:
        raise FetchError("目录页里没有识别到章节链接；可用章节链接正则指定")
    limit = int(opts.get("limit") or 0)
    if limit > 0:
        links = links[:limit]
    if len(links) > 800:
        raise FetchError(f"目录页有 {len(links)} 章，超过云端单任务上限 800 章；可用「只取前几章」限制")
    total = len(links)
    log(f"识别到 {total} 个章节链接，开始逐章抓取…")
    chapter_urls = {url for _, url in links}
    blocks, failures = [], []
    for idx, (title, url) in enumerate(links, 1):
        try:
            blob, hdrs, final_url = http_get(url, opts["timeout"], headers)
            root2 = parse_html(_decode_body(blob, hdrs.get("content-type", ""), opts.get("encoding")))
            body = extract_main_text(root2, opts.get("content_xpath"))
            pages, current_url, current_root = 0, final_url, root2
            while pages < 10:
                next_url = find_next_page(current_root, current_url)
                if not next_url or next_url in chapter_urls:
                    break
                blob2, hdrs2, current_url = http_get(next_url, opts["timeout"], headers)
                current_root = parse_html(_decode_body(blob2, hdrs2.get("content-type", ""), opts.get("encoding")))
                body += "\n" + extract_main_text(current_root, opts.get("content_xpath"))
                pages += 1
            blocks.append(f"{_md_strip(title)}\n\n{_strip_leading_title(body, title)}")
        except Exception as exc:  # noqa: BLE001
            failures.append((title, url, str(exc)))
        if idx % 50 == 0:
            log(f"已抓取 {idx}/{total} 章")
        if opts.get("delay", 0.2) > 0 and idx < total:
            time.sleep(opts["delay"])
    if not blocks:
        raise FetchError("所有章节都抓取失败：" + "; ".join(f"{t}: {e}" for t, _, e in failures[:3]))
    if failures:
        log(f"警告：{len(failures)} 章抓取失败，已跳过")
    return "\n\n".join(blocks) + "\n"


def fetch_url_text(url: str, mode="auto", encoding=None, timeout=30, delay=0.2,
                   limit=0, content_xpath=None, link_pattern=None, cookie=None,
                   log=lambda msg: None) -> str:
    headers = _make_headers(cookie)
    blob, hdrs, final_url = http_get(url, timeout, headers)
    ctype = hdrs.get("content-type", "")
    suffix = Path(urlparse(final_url).path).suffix.lower()
    if suffix == ".docx" or "officedocument.wordprocessingml.document" in ctype.lower():
        raise FetchError("云端版不支持 docx 直链，请下载后转成 txt 再上传，或用本地版")
    if "html" not in ctype.lower() and (
        suffix in {".txt", ".md", ".markdown"} or ctype.lower().startswith("text/plain")
    ):
        return _decode_body(blob, ctype, encoding)
    root = parse_html(_decode_body(blob, ctype, encoding))
    effective = mode
    if mode == "auto":
        links = find_chapter_links(root, final_url, link_pattern)
        same_doc = all(urldefrag(u)[0] == urldefrag(final_url)[0] for _, u in links)
        effective = "toc" if len(links) >= 2 and not same_doc else "single"
        log(f"自动判断页面模式：{effective}（识别到 {len(links)} 个章节链接）")
    if effective == "toc":
        return _crawl_toc(final_url, root, {
            "encoding": encoding, "timeout": timeout, "delay": delay, "limit": limit,
            "content_xpath": content_xpath, "link_pattern": link_pattern,
        }, headers, log)
    return extract_main_text(root, content_xpath) + "\n"


def fetch_urls_text(urls, mode="auto", encoding=None, timeout=30, delay=0.2,
                    limit=0, content_xpath=None, link_pattern=None, cookie=None,
                    log=lambda msg: None) -> str:
    cleaned = []
    for url in urls or []:
        value = str(url or "").strip()
        if value and value not in cleaned:
            cleaned.append(value)
    if not cleaned:
        raise FetchError("请至少提供一个 URL")
    if len(cleaned) == 1:
        return fetch_url_text(cleaned[0], mode, encoding, timeout, delay, limit,
                              content_xpath, link_pattern, cookie, log)
    per_url_mode = "single" if mode == "auto" else mode
    sections, failures = [], []
    for index, url in enumerate(cleaned, 1):
        try:
            text = fetch_url_text(url, per_url_mode, encoding, timeout, delay, limit,
                                  content_xpath, link_pattern, cookie, log).strip()
            if not text:
                raise FetchError("抓取到的内容为空")
            if not any(is_chapter_heading(line) for line in text.splitlines()):
                text = f"第 {len(sections) + 1} 章\n\n{text}"
            sections.append(text)
        except Exception as exc:  # noqa: BLE001
            failures.append((index, url, str(exc)))
        if delay > 0 and index < len(cleaned):
            time.sleep(delay)
    if failures:
        detail = "；".join(f"{i}. {u}：{r}" for i, u, r in failures[:5])
        raise FetchError(f"{len(failures)}/{len(cleaned)} 条 URL 抓取失败：{detail}")
    return "\n\n".join(sections) + "\n"
