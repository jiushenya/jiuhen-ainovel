"""拆章：移植自本地版 split_chapters.py（云端只支持 txt/md/粘贴文本，不含 docx）。"""
from __future__ import annotations

import re

_CN_NUM = "0-9０-９零〇一二两兩三四五六七八九十百千万萬壹贰貳叁參肆伍陆陸柒捌玖拾佰仟"
_MD_PREFIX = re.compile(r"^#{1,6}\s*")
_HEADING_PATTERNS = (
    re.compile(rf"^第\s*[{_CN_NUM}]+\s*[章回节節卷部篇集折].*$"),
    re.compile(rf"^Chapter\s+[{_CN_NUM}]+.*$", re.IGNORECASE),
    re.compile(r"^(?:序章|序言|序幕|楔子|引子|前言|尾声|尾聲|终章|終章|终曲|後記|后记|後序|番外篇?|外传|外傳)(?:[\s:：、.\-—].*)?$"),
)


def is_chapter_heading(text: str) -> bool:
    line = _MD_PREFIX.sub("", text.strip()).strip()
    if not line or len(line) > 60:
        return False
    if not any(pattern.match(line) for pattern in _HEADING_PATTERNS):
        return False
    if len(line) > 40 and any(mark in line for mark in "。！？!?"):
        return False
    return True


def _safe_title(title: str) -> str:
    safe = re.sub(r'[<>:"/\\|?*\n\r]', "", title).strip().rstrip(".")
    return safe[:80] or "未命名"


def chapters_from_text(text: str) -> list[dict]:
    """把整本小说文本拆成 [{name, text, chars}]，与本地版 read_chapters 结构一致。"""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    heading_indices = [i for i, line in enumerate(lines) if is_chapter_heading(line)]
    raw: list[tuple[int, str, list[str]]] = []
    if heading_indices:
        chapter_num = 0
        for pos, start in enumerate(heading_indices):
            end = heading_indices[pos + 1] if pos + 1 < len(heading_indices) else len(lines)
            title = _MD_PREFIX.sub("", lines[start].strip()).strip()
            body = lines[start + 1:end]
            while body and not body[0].strip():
                body.pop(0)
            chapter_num += 1
            raw.append((chapter_num, title, body))
        if heading_indices[0] > 0:
            pre = [line for line in lines[:heading_indices[0]] if line.strip()]
            if pre:
                raw.insert(0, (0, "前言", pre))
    if not raw:
        return []
    chapters = []
    for num, title, body_lines in raw:
        body = title + "\n\n" + "\n".join(body_lines)
        chapters.append({
            "name": f"Chapter {num} {_safe_title(title)}.txt",
            "text": body,
            "chars": len(re.sub(r"\s", "", body)),
        })
    return chapters


def decode_bytes(blob: bytes, encoding: str | None = None) -> str:
    candidates = [encoding] if encoding else []
    candidates.extend(["utf-8-sig", "gb18030"])
    last = None
    for enc in candidates:
        try:
            return blob.decode(enc)
        except (UnicodeDecodeError, LookupError) as exc:
            last = exc
    raise UnicodeError("无法解码文本（可在 URL 进阶选项里指定编码，如 utf-8 或 gb18030）") from last
