"""本地 mock 测试：假模型跑通状态机。运行：python3 tests/test_local.py"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "amplify" / "functions" / "app"))

from core import Engine, LocalStore, test_connection  # noqa: E402
import fetch_url  # noqa: E402
from split_text import chapters_from_text  # noqa: E402

SECRET = "sk-test-SECRET-123456"
CALLS = []


class FakeLLM:
    def __init__(self, base_url, model, api_key):
        self.base_url, self.model, self.api_key = base_url, model, api_key

    def chat(self, messages, **kwargs):
        CALLS.append({"base_url": self.base_url, "model": self.model,
                      "api_key": self.api_key, "messages": messages})
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        user = messages[-1]["content"]
        assert "全局测试指令" in system, "全局 Prompt 未注入 system"
        if "小说作者" in system:
            import re
            num = re.search(r"第 (\d+) 章", user).group(1)
            text = f"# 第{num}章 测试标题{num}\n\n这是第{num}章正文。阿青推开门。\n\n<!--SUMMARY-->\n第{num}章摘要：阿青行动。"
        elif "表头必须固定" in user:
            text = "| 章节 | 标题 |\n|---|---|\n| 1 | 开端 |\n### 文风观察\n- 短句\n### 关键伏笔与回收\n- 玉佩"
        elif "新作总纲" in user or "总大纲" in user and "结构与章节规划" in user:
            text = "# 《新作测试》总大纲\n\n## 新作一句话\n测试。\n\n## 世界观与人物\n- 主角阿青\n\n## 结构与章节规划\n| 第1章 | 开端 |"
        elif "输出模板" in user:
            text = "# 参考小说指纹：《测试书》\n\n## 一句话指纹\n测试。\n\n## 二、语言风格（文风指纹）\n短句冷峻。"
        else:
            text = "未识别的假模型请求"
        return text, {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30,
                      "_finish_reason": "stop"}


def make_engine(tmp):
    return Engine(LocalStore(tmp), llm_factory=lambda b, m, k: FakeLLM(b, m, k))


def payload(**over):
    base = {
        "source_type": "text",
        "source_text": "第一章 开端\n" + "阿青走进雨里。" * 60 + "\n第二章 转折\n" + "玉佩发光。" * 60,
        "goal": "write", "requirements": "换成民国背景", "similarity": "medium",
        "length": "约 2 章，每章 1000 字", "chapter_count": 2, "auto_confirm": True,
        "global_prompt": "全局测试指令：所有对话用短句。",
        "model": {"provider": "custom", "base_url": "https://example.com/v1",
                  "model": "fake-model", "api_key": SECRET},
        "options": {},
    }
    base.update(over)
    return base


def run_until_stop(eng, job_id, limit=50):
    for _ in range(limit):
        if not eng.run_step(job_id):
            break
    return eng.store.get_job(job_id)


def test_full_flow():
    with tempfile.TemporaryDirectory() as tmp:
        eng = make_engine(tmp)
        job = eng.create_job("user1", payload())
        job = run_until_stop(eng, job["id"])
        assert job["status"] == "done", job
        assert job["written"] == 2
        assert job["title"] == "新作测试"
        pub = eng.public_job(job)
        assert pub["chapter_count"] == 2
        assert any(d["key"] == "fingerprint" for d in pub["documents"])
        assert any(d["key"] == "chapter-2" for d in pub["documents"])
        book = eng.project_download("user1", job["project_name"])
        assert "第1章" in book["text"] and "第2章" in book["text"]
        # 密钥：透传给模型、不进 job 记录/日志/公开视图、完成后清除
        assert all(c["api_key"] == SECRET for c in CALLS)
        assert all(c["base_url"] == "https://example.com/v1" and c["model"] == "fake-model"
                   for c in CALLS)
        assert SECRET not in json.dumps(job, ensure_ascii=False)
        assert SECRET not in json.dumps(pub, ensure_ascii=False)
        assert eng.store.get_secrets(job["id"]) == {}
        # 继续下一章：需重新带 key
        try:
            eng.continue_writing(job["id"], "user1", {})
            raise AssertionError("无 key 应报错")
        except ValueError as exc:
            assert "API Key" in str(exc)
        job = eng.continue_writing(job["id"], "user1",
                                   {"model": payload()["model"],
                                    "global_prompt": "全局测试指令：所有对话用短句。"})
        job = run_until_stop(eng, job["id"])
        assert job["status"] == "done" and job["written"] == 3
        print("full flow ok")


def test_awaiting():
    with tempfile.TemporaryDirectory() as tmp:
        eng = make_engine(tmp)
        job = eng.create_job("user1", payload(auto_confirm=False))
        job = run_until_stop(eng, job["id"])
        assert job["status"] == "awaiting" and job["awaiting"] == "fingerprint", job["status"]
        job = eng.confirm(job["id"], "user1")
        job = run_until_stop(eng, job["id"])
        assert job["status"] == "awaiting" and job["awaiting"] == "outline"
        eng.confirm(job["id"], "user1")
        job = run_until_stop(eng, job["id"])
        assert job["status"] == "done" and job["written"] == 2
        print("awaiting ok")


def test_fingerprint_only_and_projects():
    with tempfile.TemporaryDirectory() as tmp:
        eng = make_engine(tmp)
        job = eng.create_job("user1", payload(goal="fingerprint", chapter_count=1))
        job = run_until_stop(eng, job["id"])
        assert job["status"] == "done"
        listing = eng.list_projects("user1")
        assert len(listing["projects"]) == 1
        detail = eng.get_project("user1", job["project_name"])
        assert any(f["path"].endswith("fingerprint.md") for f in detail["files"])
        assert not any("ref_chapters.json" in f["path"] for f in detail["files"])
        doc = eng.read_project_file("user1", job["project_name"],
                                    "AI_Edit/reference/fingerprint.md")
        assert "指纹" in doc["text"]
        # 越权与路径逃逸
        assert eng.get_project("other", job["project_name"]) is None
        try:
            eng.read_project_file("user1", job["project_name"], "../jobs.json")
            raise AssertionError("路径逃逸应报错")
        except ValueError:
            pass
        eng.delete_project("user1", job["project_name"])
        assert eng.list_projects("user1")["projects"] == []
        print("fingerprint/projects ok")


def test_split_and_fetch_parse():
    chapters = chapters_from_text("序章 引子\n" + "文。" * 50 + "\n第一章 开始\n" + "正文。" * 50)
    assert len(chapters) == 2
    html = """<html><body><div class="nav"><a href="/1">第一章 甲</a>
    <a href="/2">第二章 乙</a></div>
    <div id="content"><p>第一章 甲</p><p>""" + "正文内容。" * 40 + """</p></div></body></html>"""
    root = fetch_url.parse_html(html)
    links = fetch_url.find_chapter_links(root, "https://example.com/book/")
    assert [t for t, _ in links] == ["第一章 甲", "第二章 乙"], links
    text = fetch_url.extract_main_text(root, '//*[@id="content"]')
    assert "正文内容" in text
    print("split/fetch parse ok")


def test_validation():
    with tempfile.TemporaryDirectory() as tmp:
        eng = make_engine(tmp)
        for bad in [
            payload(model={"base_url": "http://example.com/v1", "model": "m", "api_key": "k"}),
            payload(model={"base_url": "https://example.com/v1", "model": "", "api_key": "k"}),
            payload(source_type="url", source="http://127.0.0.1:8765/book"),
            payload(chapter_count=9999),  # 应被 clamp 到 300 而非报错
        ]:
            try:
                job = eng.create_job("user1", bad)
                assert job["params"]["chapter_count"] == 300
            except ValueError:
                pass
        try:
            test_connection({"base_url": "https://example.com/v1", "model": "", "api_key": ""})
            raise AssertionError("空模型应报错")
        except ValueError:
            pass
        print("validation ok")


if __name__ == "__main__":
    test_full_flow()
    test_awaiting()
    test_fingerprint_only_and_projects()
    test_split_and_fetch_parse()
    test_validation()
    print("ALL TESTS PASSED")
