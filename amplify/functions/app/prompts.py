"""提示词与模型客户端：移植自本地版 novel_web.py，逻辑保持一致。"""
from __future__ import annotations
import json, re, time, urllib.error, urllib.request
from datetime import datetime
from pathlib import Path
GUIDES_DIR = Path(__file__).resolve().parent / "guides"
SKILL_DIR = GUIDES_DIR

def now_text() -> str:
    return datetime.now().strftime("%H:%M:%S")


def human_chars(n: int) -> str:
    if n >= 10000:
        return f"{n / 10000:.1f} 万字"
    return f"{n} 字"


def strip_outer_fence(text: str) -> str:
    text = (text or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            return "\n".join(lines[1:-1]).strip()
    return text


def safe_chapter_title(heading: str, number: int) -> str:
    heading = re.sub(r"^#+\s*", "", (heading or "").strip())
    heading = heading.strip() or f"第{number}章"
    return heading


def extract_outline_title(outline: str, fallback: str) -> str:
    m = re.search(r"^#\s*《([^》]+)》", outline or "", re.M)
    if m:
        return m.group(1).strip() or fallback
    m = re.search(r"^#\s*(.+)$", outline or "", re.M)
    if m:
        title = re.sub(r"\s*总大纲\s*$", "", m.group(1).strip()).strip("《》")
        if title:
            return title
    return fallback


def parse_chapter_target(length_text: str, default: int = 3000) -> int:
    text = length_text or ""
    m = re.search(r"每章\s*(?:约|大约|大概)?\s*([0-9]+)\s*字", text)
    if not m:
        m = re.search(r"([0-9]+)\s*字\s*/\s*章", text)
    if m:
        try:
            return max(800, min(8000, int(m.group(1))))
        except ValueError:
            pass
    return default


def parse_target_chapters(length_text: str):
    text = length_text or ""
    m = re.search(r"([0-9]+)\s*章", text)
    if m:
        try:
            n = int(m.group(1))
            if 1 <= n <= 300:
                return n
        except ValueError:
            pass
    return None


def natural_key(name: str):
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", name)]


def read_chapters(chapters_dir: Path) -> list[dict]:
    files = [p for p in chapters_dir.iterdir()
             if p.is_file() and p.suffix.lower() in {".txt", ".md"}]
    files.sort(key=lambda p: natural_key(p.name))
    chapters = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            text = path.read_text(encoding="utf-8", errors="replace")
        chapters.append({
            "name": path.name,
            "text": text,
            "chars": len(re.sub(r"\s", "", text)),
        })
    return chapters


def make_batches(chapters: list[dict], max_chapters: int = 16, max_chars: int = 45000):
    cur, chars = [], 0
    for ch in chapters:
        add = len(ch["text"])
        if cur and (len(cur) >= max_chapters or chars + add > max_chars):
            yield cur
            cur, chars = [], 0
        cur.append(ch)
        chars += add
    if cur:
        yield cur


def pick_style_samples(chapters: list[dict], max_chars: int = 60000) -> str:
    total = sum(len(c["text"]) for c in chapters)
    if total <= max_chars:
        chosen = chapters
    else:
        n = len(chapters)
        inds = {0, n - 1, n // 2}
        for i in range(1, 8):
            inds.add(min(n - 1, (i * n) // 8))
        chosen = [chapters[i] for i in sorted(inds)]
        per = max(1200, max_chars // max(len(chosen), 1))
        return "\n\n".join(
            f"===== 文风样本：{c['name']} =====\n{c['text'][:per]}" for c in chosen)
    return "\n\n".join(f"===== 文风样本：{c['name']} =====\n{c['text']}" for c in chosen)


def get_fingerprint_template() -> str:
    """从 reference_novel_sop.md 读取指纹模板。失败时使用精简后备模板。"""
    try:
        text = (SKILL_DIR / "reference_novel_sop.md").read_text(encoding="utf-8")
        start = text.index("### 指纹文件模板") + len("### 指纹文件模板")
        end = text.index("### 指纹质量检查", start)
        block = text[start:end].strip("\n")
        lines = block.splitlines()
        nonblank = [ln for ln in lines if ln.strip()]
        indent = min(len(ln) - len(ln.lstrip(" ")) for ln in nonblank) if nonblank else 0
        return "\n".join(ln[indent:] if len(ln) >= indent else ln for ln in lines).strip()
    except Exception:
        return """# 参考小说指纹：《[书名]》

> 主提取三项：语言风格、推动小说的核心骨架、核心机制。

## 一句话指纹
[核心机制怎样运转 + 核心骨架如何推动故事 + 语言风格质感]

## 一、核心骨架（含剧透）
### 故事发动机
### 结构骨架
### 人物功能与关系弧
### 转折、伏笔与回收
### 节拍与钩子规律
### 类型套路与独特点

## 二、语言风格（文风指纹）
### 叙述视角与叙述距离
### 句法、句长与段落节奏
### 对白与潜台词
### 用词、意象与感官
### 签名技法（1–3 个）
### 开头与结尾习惯
### 尺度与分级

## 三、核心机制（含剧透）
### 机制一句话
### 规则与触发条件
### 运转链条
### 升级、失控与收束
### 可迁移公式（换皮不换骨）

## 可迁移规则
### 必须保留的三项
### 相似度调节
### 不可照搬

## 证据与不确定性"""


# ---------------------------------------------------------------------------
# Model configuration and client
# ---------------------------------------------------------------------------

class LLMError(RuntimeError):
    pass


class LLMClient:
    def __init__(self, base_url: str, model: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key

    @property
    def ready(self) -> bool:
        return bool(self.base_url and self.model and self.api_key)

    def chat(self, messages: list[dict], temperature: float = 0.4,
             max_tokens: int = 4500, timeout: float = 300, retries: int = 2) -> tuple[str, dict]:
        if not self.ready:
            raise LLMError("未配置模型密钥。请在页面设置里填写模型服务商、Base URL、模型名与 API Key。")
        url = self.base_url + "/chat/completions"
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        headers = {"Authorization": "Bearer " + self.api_key, "Content-Type": "application/json"}
        last_error = None
        for attempt in range(retries + 1):
            try:
                req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers)
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if data.get("error"):
                    raise LLMError(str(data["error"])[:500])
                choices = data.get("choices") or []
                if not choices:
                    raise LLMError("模型没有返回 choices")
                msg = choices[0].get("message") or {}
                content = msg.get("content") or ""
                if not isinstance(content, str) or not content.strip():
                    finish = choices[0].get("finish_reason")
                    if finish == "length" and int(payload.get("max_tokens") or 0) < 24000:
                        payload["max_tokens"] = min(24000, int(payload["max_tokens"]) * 2)
                    raise LLMError(f"模型返回了空内容（finish_reason={finish}，可能是思考用尽了 max_tokens）")
                usage = data.get("usage") or {}
                usage["_finish_reason"] = choices[0].get("finish_reason")
                return content.strip(), usage
            except urllib.error.HTTPError as exc:
                body = ""
                try:
                    body = exc.read().decode("utf-8", errors="replace")[:500]
                except Exception:
                    pass
                last_error = LLMError(f"模型接口 HTTP {exc.code}：{body}")
                if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                    time.sleep(2 + attempt * 2)
                    continue
                raise last_error from exc
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, LLMError) as exc:
                last_error = exc if isinstance(exc, LLMError) else LLMError(f"调用模型失败：{exc}")
                if attempt < retries:
                    time.sleep(2 + attempt * 2)
                    continue
                raise last_error
        raise last_error or LLMError("调用模型失败")

SIMILARITY_TEXT = {
    "high": "高相似 —— 保留核心机制、核心骨架、人物功能关系、主要转折位置与语言风格；换名字、换具体设定与句子。",
    "medium": "中相似 —— 保留核心机制、核心骨架与语言风格；换世界观、人物关系与转折细节。",
    "low": "低相似 —— 只保留语言风格、情绪质地与个别叙事习惯，剧情与机制全新。",
}


def build_batch_map_prompt(batch: list[dict], batch_no: int, batch_total: int, total_chapters: int) -> str:
    body = "\n\n".join(f"===== 章节文件：{c['name']} =====\n{c['text']}" for c in batch)
    return f"""你是资深小说编辑。请为下面的参考小说原文建立「逐章地图」。这是第 {batch_no}/{batch_total} 批，本批 {len(batch)} 章，全书共 {total_chapters} 章。

请通读本批全部原文，只输出以下内容（不要开场白、不要代码围栏）：

1. 一个 Markdown 表格，表头必须固定为：
| 章节 | 标题 | 核心事件（1–2 句） | 视角人物 | 地点/时间 | 人物与关系变化 | 情节功能 | 章尾钩子 |
每章一行。「情节功能」从这些词里选：铺垫、激励、升级、转折、中点、低谷、高潮、回收、过渡、尾声。
2. `### 文风观察`：3–5 条从本批原文看到的文风特征，每条附一句 ≤30 字的原文短引，并标章节号。
3. `### 关键伏笔与回收`：列出本批出现的伏笔、回收或重要信息，标章节号；没有就写「本批未发现明显伏笔」。

纪律：只写原文支持的内容，不要编造；引用要短；不要大段照抄原文。

本批原文：
{body}"""


def build_fingerprint_prompt(source_label: str, chapter_map: str, style_samples: str,
                            total_chapters: int, total_chars: int) -> str:
    template = get_fingerprint_template()
    return f"""你是资深小说编辑。下面给出一部参考小说的【逐章地图】和【原文文风样本】。请提取一份「参考小说指纹」，供后续写一部“相似，不照抄”的新作。

本次指纹只抓三项主产物，其他内容都为它们服务：
1. 语言风格：叙述视角与距离、句法节奏、对白、用词与意象、签名技法、章节头尾习惯、尺度。
2. 核心骨架：推动整部小说不断向前的故事发动机与结构主轴（欲望／冲突／升级／转折／收束），以及支撑它的人物功能、伏笔与节拍。
3. 核心机制：原书反复运转、不断制造冲突／选择／代价的规则、装置、关系或信息差（如契约、身份错位、时间循环、系统、追逃、交换、复仇局等；没有超自然设定时，也可以是关系博弈或信息差机制）。写清触发条件、规则、限制、代价，以及它怎样一遍遍推动情节。

分析范围：全书 {total_chapters} 章，约 {total_chars} 字。语言风格来自原文样本；骨架与机制来自全部章节的章节地图。
依据要求：
- 结论要基于材料；结构判断标章节号；说“反复出现”必须是真的反复出现，单次用法标“单次”，不确定写“推测”。不得补脑。
- 三主项必须具体、可操作：另一个作者只看这份文档，也能写出“同一种语言风格、同一条骨架逻辑、同一种机制”的新故事。
- 不要写成整本剧情复述或人物小传；人物、伏笔、章节节拍等只保留支撑三主项结论的证据。
- 区分「可迁移的规则」和「不可照搬的专名、原句、独特比喻」。引用只作证据，每处 ≤30 字。
- 含剧透是允许的。原文若是成人或黑暗题材，按原文如实分析。
- 只输出完整的 Markdown 指纹文档，使用下面模板，不要输出额外解释、不要代码围栏。

【作品来源】
{source_label}

【逐章地图】
{chapter_map}

【原文文风样本】
{style_samples}

【输出模板】
{template}

请开始输出参考小说指纹。"""


def build_positioning_prompt(fingerprint: str, params: dict, story_basics: str = "") -> str:
    requirements = (params.get("requirements") or "").strip() or "还没有特别要求。请按参考小说的题材与文风改编。"
    similarity = SIMILARITY_TEXT.get(params.get("similarity") or "medium", SIMILARITY_TEXT["medium"])
    length = (params.get("length") or "").strip() or "未定（请按参考小说的体量提出建议）"
    chapter_count = params.get("chapter_count") or 1
    return f"""你是小说策划编辑。现在是「四步小说创作法」第 1 步：**创作定位**。请只根据下面的参考指纹、用户要求、相似度和篇幅，确定这部新作“写什么、写谁、为什么非看不可”。不要写正文，也不要重复解释分析过程。

【用户要求】
{requirements}

【相似度】
{similarity}

【篇幅】
{length}；本次先写 {chapter_count} 章。

【参考小说指纹】
{fingerprint}

【叙事基本规则】
{story_basics}

【输出要求】
只输出简体中文 Markdown，不要开场白、不要代码围栏，严格使用下面结构：

# 《暂定书名》创作定位

## 题材与创意
- 题材：
- 创意概要：

## 故事句
[主角] 想要 [目标]，但 [阻力]，否则 [代价]。

## 主角设定
- 姓名／身份／年龄：
- 核心性格：
- 欲望与内在驱动：
- 恐惧、缺陷与弱项：
- 说话方式与口头禅：
- 背景故事：
- 关键关系：

## 核心冲突
- 主要对抗力量：
- 主角的选择与代价：
- 故事的最终问题：

## 世界观与规则
- 舞台与时代背景：
- 与现实／参考世界的对应关系：
- 约束故事的关键规则：

## 叙事视角与基调
- 叙事视角与叙述距离：
- 情绪质地与节奏：
- 目标读者：

## 核心主题
- 主题问题：
- 想留给读者的余味：

## 规模与约束
- 总章数建议：
- 本次实际生成章数：{chapter_count} 章
- 篇幅：{length}
- 必须保留：
- 必须改变：

## 写作抓手
- 最能体现参考语言风格与核心机制的 1–2 个具体写法：
- 最需要避免写偏的 2–3 件事：

纪律：落实用户“必须改变”的要求；不照搬原书专名、原句与独特比喻；若篇幅或用户要求冲突，先满足本次实际生成章数。现在只输出创作定位文档。"""


def build_outline_prompt(fingerprint: str, params: dict, story_basics: str = "",
                         positioning: str = "") -> str:
    requirements = (params.get("requirements") or "").strip() or "还没有特别要求。请按参考小说的题材与文风改编，在总纲中给出明确的改动方案。"
    similarity = SIMILARITY_TEXT.get(params.get("similarity") or "medium", SIMILARITY_TEXT["medium"])
    length = (params.get("length") or "").strip() or "未定（请按参考小说的体量提出建议）"
    target_chapters = parse_target_chapters(length)
    count_note = f"用户期望的总章数：约 {target_chapters} 章。" if target_chapters else ""
    return f"""你是小说策划编辑。请把下面的《参考小说指纹》转换为一部全新的《新作总纲》，供后续逐章写作使用。新作要“相似，不照抄”，重点守住参考指纹的三主项：语言风格、核心骨架、核心机制。

【用户要求】
{requirements}

【相似度】
{similarity}

【篇幅】
{length}。{count_note}

【叙事基本规则（安排情节、人物、动机与视角时必须落实）】
{story_basics}

【参考小说指纹】
{fingerprint}

【输出要求】
只输出简体中文 Markdown，不要开场白、不要代码围栏。严格按以下结构：
硬性要求：若用户要求、参考指纹或剧情走向包含做爱、口交、颜射、内射等亲密行为，必须明确写进对应章节或场景，不得只用“亲密戏”“一番云雨”带过或省略。

# 《新作暂定名》总大纲

## 新作一句话
[新作自己的故事句：新主角、新目标、新阻力、新代价，不照搬原书专名]

## 世界观与人物
- 世界／舞台（与参考的对应关系、改了什么）
- 主角、对手、关键配角：姓名、身份、欲望／缺陷、与参考角色的功能映射
- 关系弧线、结局方向

## 结构与章节规划
| 新作章节／范围 | 对应的参考结构位 | 新作发生什么 | 情节功能 | 预计字数 |
| --- | --- | --- | --- | --- |
[覆盖到用户期望的总章数；如果总章数未定，自己给出一个完整可行的章数。每一章或小范围写清：谁想要什么、为何此时行动、阻力是什么、结果改变了什么；给出可执行的剧情，不只是空泛概括。]

## 与参考的相似／不同
- 相似：借了哪些核心骨架、核心机制与语言风格
- 不同：换了哪些设定、人物、转折、结局

## 写作执行
- 每章按总纲推进；语言风格以 `AI_Edit/style_fingerprint.md` 为主，核心骨架与核心机制按本总纲落地。
- 原创性检查：不照搬原书专名、原句与独特比喻。

纪律：必须落实用户“必须改变”的设定；相似度越高，越保留参考指纹的剧情结构与节拍。不要直接写出正文。"""


def build_chapter_prompt(num: int, fingerprint: str, outline: str, params: dict,
                         summaries: list[str], previous_tail: str, target_chars: int,
                         style_guides: str) -> str:
    requirements = (params.get("requirements") or "").strip() or "按参考指纹与总纲自然推进，不额外增加限制。"
    similarity = SIMILARITY_TEXT.get(params.get("similarity") or "medium", SIMILARITY_TEXT["medium"])
    summary_text = "\n".join(summaries[-30:]) if summaries else "（这是第一章，暂无前文摘要）"
    tail_text = previous_tail.strip() or "（这是第一章，没有上一章）"
    return f"""请续写这部新作的第 {num} 章。这是“相似，不照抄”的新小说，不是参考小说的续写。

【用户要求】
{requirements}

【相似度】
{similarity}

【新作总纲】
{outline}

【参考小说指纹（借鉴它的语言风格、核心骨架、核心机制；不要照搬原句、专名与独特比喻）】
{fingerprint}

【已写前文的章节摘要】
{summary_text}

【上一章结尾（只用于衔接语气与动作；不要复述它）】
{tail_text}

【本章要求】
- 写《第{num}章》的完整正文。情节按总纲与上文自然推进，并在结尾留下让人想看下一章的钩子。
- 【NSFW 亲密情节不可跳过】如果大纲、参考指纹、用户要求或前文中有做爱、口交、颜射、内射等亲密行为，必须写出完整发生过程；不得用“一番云雨”“事后”“一夜过去”、省略号或转场跳过，也不能只写事前或事后。安排了几项就逐项写到。
- 本章目标长度：约 {target_chars} 个中文字符（可上下浮动 15%）。请写满目标字数；如果情节提前写完，用具体动作、感官细节与对话把场景充分展开，不要草草收束。
- 语言风格优先服从参考指纹；核心骨架与核心机制按总纲落地；用户要求改变的地方必须改变。
- 输出格式（严格按此顺序，不要代码围栏）：
  # 第{num}章 本章标题

  正文段落……

  <!--SUMMARY-->
  100–150 字的本章剧情摘要（客观概述发生了什么；不要剧透后文）

【写作纪律（取自 novel-helper 的写作规则；若与参考指纹或用户要求冲突，以参考指纹与用户要求为准）】
{style_guides}

现在只输出第 {num} 章。"""


# ---------------------------------------------------------------------------
# Job manager
# ---------------------------------------------------------------------------

STYLE_GUIDES = ""
STORY_BASICS = ""


def load_story_basics() -> str:
    global STORY_BASICS
    if STORY_BASICS:
        return STORY_BASICS
    parts = []
    for fname in ("story-basics.md", "four-step-method.md"):
        try:
            parts.append((SKILL_DIR / fname).read_text(encoding="utf-8"))
        except OSError:
            continue
    STORY_BASICS = "\n\n".join(parts)
    return STORY_BASICS


def load_style_guides() -> str:
    global STYLE_GUIDES
    if STYLE_GUIDES:
        return STYLE_GUIDES
    parts = []
    basics = load_story_basics()
    if basics:
        parts.append("===== story-basics.md =====\n" + basics)
    for fname in ("writing-style.md", "ai-banned-words.md", "erotic-style.md", "r18-mode.md"):
        try:
            text = (SKILL_DIR / fname).read_text(encoding="utf-8")
            parts.append(f"===== {fname} =====\n{text}")
        except OSError:
            continue
    STYLE_GUIDES = "\n\n".join(parts)
    return STYLE_GUIDES

URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\u3000\"'“”‘’]+", re.IGNORECASE)


def parse_source_urls(source: str) -> list[str]:
    """Parse one or more novel/chapter URLs from a textarea, preserving input order."""
    raw = source or ""
    candidates = URL_IN_TEXT_RE.findall(raw)
    if not candidates:
        candidates = [line.strip() for line in raw.splitlines() if line.strip()]
    urls = []
    for candidate in candidates:
        url = candidate.strip().strip("<>").rstrip("，。；;、）)】]>,.!?\"'”’")
        if url and url not in urls:
            urls.append(url)
    return urls
