"""云端任务引擎：状态机分步执行，每步一个 Lambda 调用，完成后自续链。

存储抽象 Store：AwsStore（DynamoDB+S3+KMS）/ LocalStore（本地文件，供测试）。
用户 API Key 与抓取 Cookie 只以 KMS 密文存在任务记录里，任务 done/error 后删除；
明文不落盘、不进日志、不进公开任务视图。
"""
from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import prompts
from fetch_url import fetch_urls_text
from split_text import chapters_from_text, decode_bytes

MAX_CHAPTERS = 300
MAX_REF_CHAPTERS = 800
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_ACTIVE_JOBS = 2
MAX_JOBS_PER_DAY = 20
TEXT_SUFFIXES = {".md", ".markdown", ".txt", ".json", ".yaml", ".yml"}


def now_ts() -> float:
    return time.time()


def _is_private_host(host: str) -> bool:
    host = (host or "").lower().strip("[]")
    if host in {"localhost", "metadata.google.internal"} or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
    except ValueError:
        return False


def validate_base_url(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    parsed = urlparse(base)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc:
        raise ValueError("Base URL 必须是完整的 https:// 地址，如 https://api.deepseek.com/v1")
    if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1"}:
        raise ValueError("Base URL 必须使用 https（避免 API Key 明文传输）")
    if _is_private_host(parsed.hostname or "") and parsed.hostname not in {"localhost", "127.0.0.1"}:
        raise ValueError("Base URL 不能指向内网地址")
    return base


def validate_fetch_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"URL 不合法：{url}")
    if _is_private_host(parsed.hostname or ""):
        raise ValueError("不能抓取内网/本机地址")


def sanitize(text: str, secrets: dict | None) -> str:
    out = str(text or "")
    for value in (secrets or {}).values():
        if value and len(str(value)) >= 6:
            out = out.replace(str(value), "***")
    return out


class LocalStore:
    """本地文件存储：任务 JSON + 项目文件目录 + 独立 secrets 文件（仅测试用）。"""

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.jobs_file = self.root / "jobs.json"
        self.secrets_file = self.root / "secrets.json"

    def _load(self, path):
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        return {}

    def _save(self, path, data):
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def get_job(self, job_id):
        return self._load(self.jobs_file).get(job_id)

    def put_job(self, job):
        jobs = self._load(self.jobs_file)
        jobs[job["id"]] = job
        self._save(self.jobs_file, jobs)

    def delete_job(self, job_id):
        jobs = self._load(self.jobs_file)
        jobs.pop(job_id, None)
        self._save(self.jobs_file, jobs)
        self.delete_secrets(job_id)

    def list_jobs(self, owner):
        return [j for j in self._load(self.jobs_file).values() if j.get("owner") == owner]

    def put_secrets(self, job_id, secrets):
        data = self._load(self.secrets_file)
        data[job_id] = secrets
        self._save(self.secrets_file, data)

    def get_secrets(self, job_id):
        return self._load(self.secrets_file).get(job_id) or {}

    def delete_secrets(self, job_id):
        data = self._load(self.secrets_file)
        if job_id in data:
            data.pop(job_id)
            self._save(self.secrets_file, data)

    def _file_path(self, owner, project, rel):
        return self.root / "projects" / owner / project / rel

    def put_file(self, owner, project, rel, text):
        path = self._file_path(owner, project, rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return len(text.encode("utf-8"))

    def get_file(self, owner, project, rel):
        path = self._file_path(owner, project, rel)
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8", errors="replace")

    def get_upload(self, key):
        path = self.root / key
        if not path.is_file():
            return None
        return path.read_bytes()

    def put_upload(self, key, blob: bytes):
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(blob)

    def presign_upload(self, key):
        return f"local://{key}"

    def delete_project_files(self, owner, project):
        import shutil
        path = self.root / "projects" / owner / project
        if path.exists():
            shutil.rmtree(path)


class AwsStore:
    def __init__(self):
        import boto3
        self.table_name = os.environ["TABLE_NAME"]
        self.bucket = os.environ["BUCKET_NAME"]
        self.kms_key_id = os.environ["KMS_KEY_ID"]
        self.ddb = boto3.client("dynamodb")
        self.s3 = boto3.client("s3")
        self.kms = boto3.client("kms")

    def get_job(self, job_id):
        resp = self.ddb.get_item(
            TableName=self.table_name,
            Key={"pk": {"S": f"JOB#{job_id}"}, "sk": {"S": "META"}},
            ConsistentRead=True)
        item = resp.get("Item")
        if not item:
            return None
        return json.loads(item["data"]["S"])

    def put_job(self, job):
        self.ddb.put_item(
            TableName=self.table_name,
            Item={
                "pk": {"S": f"JOB#{job['id']}"},
                "sk": {"S": "META"},
                "owner": {"S": job["owner"]},
                "created_ts": {"N": str(job.get("created_ts") or now_ts())},
                "data": {"S": json.dumps(job, ensure_ascii=False)},
            })

    def delete_job(self, job_id):
        self.ddb.delete_item(
            TableName=self.table_name,
            Key={"pk": {"S": f"JOB#{job_id}"}, "sk": {"S": "META"}})

    def list_jobs(self, owner):
        resp = self.ddb.query(
            TableName=self.table_name, IndexName="owner-index",
            KeyConditionExpression="owner = :o",
            ExpressionAttributeValues={":o": {"S": owner}},
            ScanIndexForward=False, Limit=100)
        return [json.loads(item["data"]["S"]) for item in resp.get("Items", [])]

    def encrypt_secrets(self, secrets: dict) -> str:
        resp = self.kms.encrypt(
            KeyId=self.kms_key_id,
            Plaintext=json.dumps(secrets).encode("utf-8"))
        return base64.b64encode(resp["CiphertextBlob"]).decode("ascii")

    def decrypt_secrets(self, cipher_b64: str) -> dict:
        if not cipher_b64:
            return {}
        resp = self.kms.decrypt(CiphertextBlob=base64.b64decode(cipher_b64))
        return json.loads(resp["Plaintext"].decode("utf-8"))

    def _key(self, owner, project, rel):
        return f"projects/{owner}/{project}/{rel}"

    def put_file(self, owner, project, rel, text):
        body = text.encode("utf-8")
        self.s3.put_object(Bucket=self.bucket, Key=self._key(owner, project, rel),
                           Body=body, ContentType="text/plain; charset=utf-8")
        return len(body)

    def get_file(self, owner, project, rel):
        try:
            resp = self.s3.get_object(Bucket=self.bucket, Key=self._key(owner, project, rel))
        except self.s3.exceptions.NoSuchKey:
            return None
        return resp["Body"].read().decode("utf-8", errors="replace")

    def get_upload(self, key):
        try:
            head = self.s3.head_object(Bucket=self.bucket, Key=key)
        except Exception:
            return None
        if head.get("ContentLength", 0) > MAX_UPLOAD_BYTES:
            raise ValueError("上传文件超过 20MB 上限")
        resp = self.s3.get_object(Bucket=self.bucket, Key=key)
        return resp["Body"].read()

    def presign_upload(self, key):
        return self.s3.generate_presigned_url(
            "put_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=900)

    def delete_project_files(self, owner, project):
        prefix = f"projects/{owner}/{project}/"
        token = None
        while True:
            kwargs = {"Bucket": self.bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            resp = self.s3.list_objects_v2(**kwargs)
            objects = [{"Key": o["Key"]} for o in resp.get("Contents", [])]
            if objects:
                self.s3.delete_objects(Bucket=self.bucket, Delete={"Objects": objects})
            if not resp.get("IsTruncated"):
                break
            token = resp.get("NextContinuationToken")


def make_store():
    if os.environ.get("TABLE_NAME"):
        return AwsStore()
    return LocalStore(os.environ.get("LOCAL_STORE_DIR", "/tmp/novel-local-store"))


def normalize_params(payload: dict) -> tuple[dict, dict]:
    """返回 (params, secrets)。secrets 不进 params。"""
    if not isinstance(payload, dict):
        raise ValueError("请求内容必须是 JSON 对象")
    source_type = str(payload.get("source_type") or "url").lower()
    if source_type not in {"url", "upload", "text"}:
        raise ValueError("source_type 必须是 url、upload 或 text")
    source = str(payload.get("source") or "").strip()
    source_text = str(payload.get("source_text") or "")
    source_urls = []
    if source_type == "url":
        source_urls = prompts.parse_source_urls(source)
        if not source_urls:
            raise ValueError("请填写至少一条参考小说 URL")
        for url in source_urls:
            validate_fetch_url(url)
        source = "\n".join(source_urls)
    elif source_type == "upload":
        if not source.startswith("uploads/"):
            raise ValueError("上传文件标识不合法")
    else:
        if len(source_text.strip()) < 200:
            raise ValueError("粘贴的参考文本太短（至少 200 字）")
        if len(source_text) > 5_000_000:
            raise ValueError("粘贴文本超过 500 万字上限，请改用文件上传")
    goal = str(payload.get("goal") or "write").lower()
    if goal not in {"fingerprint", "write"}:
        raise ValueError("goal 必须是 fingerprint 或 write")
    similarity = str(payload.get("similarity") or "medium").lower()
    if similarity not in prompts.SIMILARITY_TEXT:
        similarity = "medium"
    try:
        chapter_count = max(1, min(MAX_CHAPTERS, int(payload.get("chapter_count") or 1)))
    except (TypeError, ValueError):
        chapter_count = 1
    opts_in = payload.get("options") or {}
    if not isinstance(opts_in, dict):
        opts_in = {}
    model_in = payload.get("model") or {}
    if not isinstance(model_in, dict):
        model_in = {}
    base_url = validate_base_url(str(model_in.get("base_url") or ""))
    model_name = str(model_in.get("model") or "").strip()
    api_key = str(model_in.get("api_key") or "").strip()
    if not model_name:
        raise ValueError("请在设置里填写模型名")
    if not api_key:
        raise ValueError("请在设置里填写 API Key")
    params = {
        "source_type": source_type,
        "source": source,
        "source_name": str(payload.get("source_name") or "").strip()[:200],
        "source_urls": source_urls,
        "goal": goal,
        "requirements": str(payload.get("requirements") or "").strip()[:4000],
        "similarity": similarity,
        "length": str(payload.get("length") or "").strip()[:200],
        "chapter_count": chapter_count,
        "auto_confirm": bool(payload.get("auto_confirm", True)),
        "global_prompt": str(payload.get("global_prompt") or "").strip()[:8000],
        "model": {
            "provider": str(model_in.get("provider") or "custom").strip()[:50],
            "base_url": base_url,
            "model": model_name[:200],
        },
        "options": {
            "mode": str(opts_in.get("mode") or "auto"),
            "limit": str(opts_in.get("limit") or "").strip(),
            "xpath": str(opts_in.get("xpath") or "").strip(),
            "encoding": str(opts_in.get("encoding") or "").strip(),
            "linkPattern": str(opts_in.get("linkPattern") or "").strip(),
        },
    }
    secrets = {"api_key": api_key, "cookie": str(opts_in.get("cookie") or "")}
    if source_type == "text":
        params["_source_text"] = source_text
    return params, secrets


def test_connection(model_in: dict) -> dict:
    base_url = validate_base_url(str((model_in or {}).get("base_url") or ""))
    model_name = str((model_in or {}).get("model") or "").strip()
    api_key = str((model_in or {}).get("api_key") or "").strip()
    if not model_name or not api_key:
        raise ValueError("请填写模型名和 API Key")
    headers = {"Authorization": "Bearer " + api_key, "Content-Type": "application/json"}
    try:
        req = urllib.request.Request(base_url + "/models", headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        ids = [str(m.get("id")) for m in (data.get("data") or []) if isinstance(m, dict)]
        return {"ok": True, "via": "models", "model_listed": model_name in ids,
                "models_sample": ids[:20]}
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise ValueError(f"API Key 无效或无权限（HTTP {exc.code}）") from exc
    except Exception:
        pass
    client = prompts.LLMClient(base_url, model_name, api_key)
    text, _ = client.chat(
        [{"role": "user", "content": "只回复两个字：正常"}],
        temperature=0, max_tokens=16, timeout=60, retries=0)
    return {"ok": True, "via": "chat", "reply": text[:50]}


class Engine:
    def __init__(self, store, llm_factory=None):
        self.store = store
        self.llm_factory = llm_factory or (
            lambda base, model, key: prompts.LLMClient(base, model, key))
        self.story_basics = prompts.load_story_basics()
        self.style_guides = prompts.load_style_guides()

    def _save_secrets(self, job, secrets):
        if isinstance(self.store, AwsStore):
            job["secrets_cipher"] = self.store.encrypt_secrets(secrets)
        else:
            self.store.put_secrets(job["id"], secrets)

    def _load_secrets(self, job):
        if isinstance(self.store, AwsStore):
            return self.store.decrypt_secrets(job.get("secrets_cipher") or "")
        return self.store.get_secrets(job["id"])

    def _clear_secrets(self, job):
        job.pop("secrets_cipher", None)
        if not isinstance(self.store, AwsStore):
            self.store.delete_secrets(job["id"])

    def create_job(self, owner: str, payload: dict) -> dict:
        params, secrets = normalize_params(payload)
        if params["source_type"] == "upload" and not params["source"].startswith(f"uploads/{owner}/"):
            raise ValueError("上传文件不属于当前用户")
        existing = self.store.list_jobs(owner)
        active = [j for j in existing if j.get("status") in {"queued", "running", "awaiting"}]
        if len(active) >= MAX_ACTIVE_JOBS:
            raise ValueError(f"同时最多 {MAX_ACTIVE_JOBS} 个进行中的任务，请等当前任务完成")
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        todays = [j for j in existing
                  if datetime.fromtimestamp(j.get("created_ts") or 0, timezone.utc).strftime("%Y-%m-%d") == today]
        if len(todays) >= MAX_JOBS_PER_DAY:
            raise ValueError(f"今日任务已达上限 {MAX_JOBS_PER_DAY} 个（成本护栏）")
        job_id = uuid.uuid4().hex[:12]
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        project = f"novel-{stamp}-{job_id[:4]}"
        steps = [
            {"key": "source", "label": "获取并拆分参考小说", "status": "pending", "detail": ""},
            {"key": "chapter_map", "label": "通读全部章节 · 生成逐章地图", "status": "pending", "detail": ""},
            {"key": "fingerprint", "label": "提取参考指纹（语言风格＋核心骨架＋核心机制）", "status": "pending", "detail": ""},
        ]
        if params["goal"] == "write":
            steps.extend([
                {"key": "outline", "label": "生成新作总纲", "status": "pending", "detail": ""},
                {"key": "writing", "label": "写新作正文", "status": "pending", "detail": ""},
            ])
        source_text = params.pop("_source_text", "")
        job = {
            "id": job_id, "owner": owner, "project_name": project,
            "params": params, "status": "queued", "stage": "source",
            "progress": 0, "message": "任务已创建，排队中…",
            "steps": steps, "logs": [], "files": [], "title": None,
            "awaiting": None, "error": None,
            "created_ts": now_ts(), "updated_ts": now_ts(),
            "written": 0, "summaries": [], "chapter_meta": [],
            "ref_total": 0, "ref_chars": 0, "batch_total": 0, "batch_idx": 0,
            "source_label": "",
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }
        if source_text:
            self.store.put_file(owner, project,
                                "AI_Edit/reference/downloads/pasted.txt", source_text)
            self._add_file(job, "AI_Edit/reference/downloads/pasted.txt",
                           len(source_text.encode()))
        self._save_secrets(job, secrets)
        self._log(job, "任务已创建：" + params["source_type"] + " → "
                  + ("提取指纹" if params["goal"] == "fingerprint" else "仿写新作"))
        self.store.put_job(job)
        return job

    def _log(self, job, message):
        job["logs"] = (job.get("logs") or [])[-249:] + [f"{prompts.now_text()}  {message}"]

    def _step(self, job, key, status, detail=None):
        for step in job["steps"]:
            if step["key"] == key:
                step["status"] = status
                if detail is not None:
                    step["detail"] = detail
                break

    def _add_file(self, job, rel, size=0):
        files = job.setdefault("files", [])
        for item in files:
            if item["path"] == rel:
                item["size_bytes"] = size
                return
        files.append({"path": rel, "size_bytes": size})

    def _put(self, job, rel, text):
        size = self.store.put_file(job["owner"], job["project_name"], rel, text)
        self._add_file(job, rel, size)
        return size

    def _get(self, job, rel):
        return self.store.get_file(job["owner"], job["project_name"], rel)

    def _chat(self, job, secrets, messages, **kwargs):
        global_prompt = (job["params"].get("global_prompt") or "").strip()
        if global_prompt:
            messages = [{"role": "system",
                         "content": "【全局 Prompt（用户设置，对所有阶段生效；与下方系统指令冲突时以本条为准）】\n"
                                    + global_prompt}] + messages
        model = job["params"]["model"]
        client = self.llm_factory(model["base_url"], model["model"],
                                  secrets.get("api_key") or "")
        text, usage = client.chat(messages, **kwargs)
        u = job.setdefault("usage",
                           {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            u[k] = int(u.get(k, 0)) + int((usage or {}).get(k) or 0)
        return text, usage or {}

    def _finish(self, job):
        job["status"] = "done"
        job["stage"] = "done"
        job["progress"] = 100
        job["awaiting"] = None
        if job["params"]["goal"] == "fingerprint":
            job["message"] = "参考指纹已生成。"
        else:
            job["message"] = f"生成完成：已写 {job['written']} 章。"
        self._log(job, "任务完成。")
        self._clear_secrets(job)

    def _fail(self, job, exc, secrets):
        message = sanitize(str(exc), secrets)
        job["status"] = "error"
        job["stage"] = "error"
        job["error"] = message
        job["message"] = "生成失败：" + message
        for step in job["steps"]:
            if step["status"] == "active":
                step["status"] = "error"
        self._log(job, f"失败：{message}")
        self._clear_secrets(job)

    def run_step(self, job_id: str) -> bool:
        job = self.store.get_job(job_id)
        if not job or job["status"] in {"done", "error", "awaiting"}:
            return False
        secrets = {}
        try:
            secrets = self._load_secrets(job)
            if not secrets.get("api_key"):
                raise ValueError("任务的 API Key 已清除或过期，请重新创建任务")
            job["status"] = "running"
            handler = {
                "source": self._stage_source,
                "map": self._stage_map,
                "fingerprint": self._stage_fingerprint,
                "outline": self._stage_outline,
                "writing": self._stage_writing,
            }.get(job["stage"])
            if handler is None:
                raise ValueError(f"未知任务阶段：{job['stage']}")
            handler(job, secrets)
        except Exception as exc:  # noqa: BLE001
            self._fail(job, exc, secrets)
        job["updated_ts"] = now_ts()
        self.store.put_job(job)
        return job["status"] == "running"

    def _stage_source(self, job, secrets):
        params = job["params"]
        self._step(job, "source", "active", "准备读取来源…")
        job["message"] = "开始处理来源…"
        job["progress"] = 1
        opts = params.get("options") or {}
        if params["source_type"] == "url":
            urls = params.get("source_urls") or prompts.parse_source_urls(params["source"])
            for url in urls:
                validate_fetch_url(url)
                self._log(job, "下载：" + url)
            text = fetch_urls_text(
                urls, mode=opts.get("mode") or "auto",
                encoding=opts.get("encoding") or None, timeout=60, delay=0.2,
                limit=int(opts["limit"]) if str(opts.get("limit") or "").isdigit() else 0,
                content_xpath=opts.get("xpath") or None,
                link_pattern=opts.get("linkPattern") or None,
                cookie=secrets.get("cookie") or None,
                log=lambda msg: self._log(job, msg))
            source_label = (urlparse(urls[0]).netloc + urlparse(urls[0]).path
                            if len(urls) == 1
                            else f"{len(urls)} 个 URL（{urlparse(urls[0]).netloc} 等）")
            self._put(job, "AI_Edit/reference/downloads/novel.txt", text)
        elif params["source_type"] == "upload":
            blob = self.store.get_upload(params["source"])
            if blob is None:
                raise ValueError("找不到上传文件（可能已过期），请重新上传")
            if len(blob) > MAX_UPLOAD_BYTES:
                raise ValueError("上传文件超过 20MB 上限")
            text = decode_bytes(blob, opts.get("encoding") or None)
            source_label = params.get("source_name") or "上传文件"
            self._put(job, "AI_Edit/reference/downloads/novel.txt", text)
        else:
            text = self._get(job, "AI_Edit/reference/downloads/pasted.txt") or ""
            source_label = "粘贴文本"
        chapters = chapters_from_text(text)
        if not chapters:
            self._step(job, "source", "error", "没有读到章节")
            raise ValueError("拆分后没有找到任何章节。请检查原稿标题格式（章标题独占一行），或换一个来源。")
        if len(chapters) > MAX_REF_CHAPTERS:
            raise ValueError(f"参考小说 {len(chapters)} 章，超过云端上限 {MAX_REF_CHAPTERS} 章")
        for ch in chapters:
            self._put(job, f"AI_Edit/reference/chapters/{ch['name']}", ch["text"])
        self._put(job, "AI_Edit/reference/ref_chapters.json",
                  json.dumps(chapters, ensure_ascii=False))
        job["source_label"] = source_label
        job["ref_total"] = len(chapters)
        job["ref_chars"] = sum(c["chars"] for c in chapters)
        batches = list(prompts.make_batches(chapters))
        job["batch_total"] = len(batches)
        job["batch_idx"] = 0
        self._step(job, "source", "done",
                   f"{len(chapters)} 章 · {prompts.human_chars(job['ref_chars'])}")
        self._log(job, f"已载入 {len(chapters)} 章，约 {job['ref_chars']} 字。")
        job["progress"] = 8
        job["message"] = "正在通读全部章节，生成章节地图…"
        job["stage"] = "map"

    def _ref_chapters(self, job):
        raw = self._get(job, "AI_Edit/reference/ref_chapters.json")
        return json.loads(raw) if raw else []

    def _stage_map(self, job, secrets):
        chapters = self._ref_chapters(job)
        batches = list(prompts.make_batches(chapters))
        idx = job["batch_idx"]
        if idx >= len(batches):
            job["stage"] = "fingerprint"
            return
        batch = batches[idx]
        detail = f"第 {idx + 1}/{len(batches)} 批 · {batch[0]['name']} → {batch[-1]['name']}"
        self._step(job, "chapter_map", "active", detail)
        self._log(job, f"章节卡批次 {idx + 1}/{len(batches)}：{batch[0]['name']} → {batch[-1]['name']}")
        prompt = prompts.build_batch_map_prompt(batch, idx + 1, len(batches), len(chapters))
        text, _ = self._chat(
            job, secrets,
            [{"role": "system", "content": "你是严谨的中文小说编辑，只依据给定原文工作。"},
             {"role": "user", "content": prompt}],
            temperature=0.28, max_tokens=8000, timeout=600)
        self._put(job, f"AI_Edit/reference/map_sections/{idx + 1:03d}.md",
                  prompts.strip_outer_fence(text))
        job["batch_idx"] = idx + 1
        job["progress"] = 8 + round(37 * (idx + 1) / len(batches))
        if job["batch_idx"] >= len(batches):
            sections = [self._get(job, f"AI_Edit/reference/map_sections/{i + 1:03d}.md") or ""
                        for i in range(len(batches))]
            chapter_map = (
                "# 参考小说逐章地图\n\n"
                f"> 来源：{job['source_label']}\n"
                f"> 分析范围：共 {job['ref_total']} 章，约 {job['ref_chars']} 字，全文\n"
                f"> 建立：{datetime.now().strftime('%Y-%m-%d %H:%M')}\n\n"
                + "\n\n".join(f"<!-- 批次 {i} -->\n{s}" for i, s in enumerate(sections, 1)))
            self._put(job, "AI_Edit/reference/chapter_map.md", chapter_map)
            self._step(job, "chapter_map", "done", f"{job['ref_total']} 章 · {len(batches)} 批")
            self._log(job, "章节地图完成。")
            job["stage"] = "fingerprint"
            job["progress"] = 46
            job["message"] = "正在提取参考指纹（语言风格＋核心骨架＋核心机制）…"

    def _stage_fingerprint(self, job, secrets):
        self._step(job, "fingerprint", "active", "读取地图与文风样本…")
        chapters = self._ref_chapters(job)
        chapter_map = self._get(job, "AI_Edit/reference/chapter_map.md") or ""
        style_samples = prompts.pick_style_samples(chapters)
        prompt = prompts.build_fingerprint_prompt(
            job["source_label"], chapter_map, style_samples,
            job["ref_total"], job["ref_chars"])
        text, _ = self._chat(
            job, secrets,
            [{"role": "system",
              "content": "你是严谨的中文小说编辑与文风分析师，擅长从原文提取清晰可复用的写作指纹。"},
             {"role": "user", "content": prompt}],
            temperature=0.35, max_tokens=12000, timeout=600)
        fingerprint = prompts.strip_outer_fence(text)
        self._put(job, "AI_Edit/reference/fingerprint.md", fingerprint.rstrip() + "\n")
        self._put(job, "AI_Edit/style_fingerprint.md",
                  extract_style_doc(fingerprint, job["source_label"]))
        self._step(job, "fingerprint", "done", f"{len(fingerprint)} 字符")
        job["progress"] = 60
        job["message"] = "参考指纹已生成。"
        self._log(job, "参考指纹已写入 AI_Edit/reference/fingerprint.md。")
        if job["params"]["goal"] == "fingerprint":
            self._write_readme(job, "（参考指纹阶段）", "(尚未建立新作)")
            self._finish(job)
            return
        job["stage"] = "outline"
        if not job["params"].get("auto_confirm", True):
            job["status"] = "awaiting"
            job["awaiting"] = "fingerprint"
            job["message"] = "参考指纹已生成，请确认后继续。"
            self._log(job, "等待用户确认：fingerprint")

    def _stage_outline(self, job, secrets):
        self._step(job, "outline", "active", "正在规划新作总纲…")
        job["progress"] = 62
        job["message"] = "正在生成新作总纲…"
        fingerprint = self._get(job, "AI_Edit/reference/fingerprint.md") or ""
        prompt = prompts.build_outline_prompt(fingerprint, job["params"], self.story_basics)
        text, _ = self._chat(
            job, secrets,
            [{"role": "system",
              "content": "你是善于把参考作品变成原创新作的小说策划编辑。只输出简体中文。"},
             {"role": "user", "content": prompt}],
            temperature=0.55, max_tokens=12000, timeout=600)
        outline = prompts.strip_outer_fence(text)
        title = prompts.extract_outline_title(outline, job["project_name"])
        job["title"] = title
        self._put(job, "AI_Edit/总大纲.md", outline.rstrip() + "\n")
        for aux in ("大纲.md", "潜在想法.md"):
            if self._get(job, "AI_Edit/" + aux) is None:
                self._put(job, "AI_Edit/" + aux, "")
        world = extract_world_section(outline)
        if world:
            self._put(job, "AI_Edit/世界观.md", world.rstrip() + "\n")
        self._write_readme(job, title, "（生成中）")
        self._step(job, "outline", "done", f"《{title}》")
        self._log(job, f"新作总纲已生成：《{title}》。")
        job["progress"] = 72
        job["message"] = "新作总纲已生成。"
        job["stage"] = "writing"
        if not job["params"].get("auto_confirm", True):
            job["status"] = "awaiting"
            job["awaiting"] = "outline"
            job["message"] = "新作总纲已生成，请确认后继续。"
            self._log(job, "等待用户确认：outline")

    def _stage_writing(self, job, secrets):
        params = job["params"]
        total = params["chapter_count"]
        num = job["written"] + 1
        if num > total:
            self._finish(job)
            return
        target_chars = prompts.parse_chapter_target(params.get("length") or "")
        self._step(job, "writing", "active",
                   f"正在写第 {num} 章（约 {target_chars} 字）… 第 {num}/{total} 章")
        job["progress"] = max(job["progress"], 74 + round(23 * (num - 1) / max(total, 1)))
        job["message"] = f"正在写第 {num}/{total} 章…"
        self._log(job, f"开始写第 {num} 章（目标约 {target_chars} 字）…")
        fingerprint = self._get(job, "AI_Edit/reference/fingerprint.md") or ""
        outline = self._get(job, "AI_Edit/总大纲.md") or ""
        summaries = [f"第{m['number']}章：{m['summary']}" for m in job["chapter_meta"]]
        prev_tail = ""
        if job["written"] > 0:
            prev = self._get(job, f"AI_Edit/content/ch{job['written']}.txt") or ""
            prev_tail = prev[-1600:]
        prompt = prompts.build_chapter_prompt(
            num, fingerprint, outline, params, summaries, prev_tail,
            target_chars, self.style_guides)
        raw, usage = self._chat(
            job, secrets,
            [{"role": "system",
              "content": "你是 novel-helper 的简体中文小说作者。严格遵守参考文风、总纲与用户要求，只输出正文和指定摘要。"},
             {"role": "user", "content": prompt}],
            temperature=0.82,
            max_tokens=max(16000, min(20000, target_chars * 4 + 4000)), timeout=780)
        if usage.get("_finish_reason") == "length":
            self._log(job, "注意：模型本章达到 max_tokens 上限，可能略有截断。")
        heading, short_title, body, summary = parse_chapter_response(raw, num)
        doc_text = f"# {heading}\n\n{body.strip()}\n"
        self._put(job, f"AI_Edit/content/ch{num}.txt", doc_text)
        char_count = len(re.sub(r"\s", "", body))
        if not summary:
            summary = "（模型未返回本章摘要）"
        summaries_doc = self._get(job, "AI_Edit/大纲.md") or ""
        self._put(job, "AI_Edit/大纲.md",
                  summaries_doc + f"\n## {heading}\n\n{summary.strip()}\n")
        job["chapter_meta"].append({
            "number": num, "heading": heading, "short_title": short_title,
            "summary": summary.strip(), "chars": char_count,
            "file": f"AI_Edit/content/ch{num}.txt",
        })
        job["written"] = num
        self._log(job, f"第 {num} 章完成：《{heading}》，正文约 {char_count} 字。")
        self._step(job, "writing", "active" if num < total else "done",
                   f"已写 {num}/{total} 章" + ("；正在继续…" if num < total else ""))
        job["progress"] = max(job["progress"], 74 + round(23 * num / max(total, 1)))
        self._write_readme(job, job.get("title") or "新作", f"已写 {num} 章")
        if num >= total:
            self._finish(job)

    def _write_readme(self, job, title, progress_text):
        existing = self._get(job, "README.md")
        if existing and progress_text == "（生成中）":
            return
        chars = sum(m.get("chars", 0) for m in job.get("chapter_meta", []))
        body = (
            f"# 《{title}》\n\n"
            "由 Novel Helper 参考拆书与仿写工作台（云端版）生成的新作。\n\n"
            "## 目前状态\n"
            f"- 完成章节：{job.get('written', 0)} / {job['params'].get('chapter_count', '待定')}\n"
            f"- 字数：约 {chars} 字\n"
            f"- 进行中：{progress_text}\n\n"
            "## 目录结构\n"
            "- `AI_Edit/reference/`：参考小说的拆章、逐章地图与参考指纹\n"
            "- `AI_Edit/总大纲.md`：新作策划\n"
            "- `AI_Edit/style_fingerprint.md`：写作用文风指纹\n"
            "- `AI_Edit/content/`：新作正文\n"
            "- `AI_Edit/大纲.md`：每章摘要\n\n"
            "## 设定摘要\n"
            "见 `AI_Edit/世界观.md` 与 `AI_Edit/总大纲.md`。\n\n"
            "---\n"
            f"参考来源：{job.get('source_label') or job['params'].get('source_type')}\n"
        )
        self._put(job, "README.md", body)

    def confirm(self, job_id, owner):
        job = self.store.get_job(job_id)
        if not job or job["owner"] != owner or job["status"] != "awaiting":
            return None
        job["status"] = "running"
        job["awaiting"] = None
        job["message"] = "已确认，继续生成…"
        self._log(job, "用户已确认，继续。")
        job["updated_ts"] = now_ts()
        self.store.put_job(job)
        return job

    def continue_writing(self, job_id, owner, payload=None):
        job = self.store.get_job(job_id)
        if not job or job["owner"] != owner:
            return None
        if job["status"] != "done" or job["params"]["goal"] != "write":
            raise ValueError("当前任务不能继续写下一章")
        model_in = (payload or {}).get("model") or {}
        if model_in.get("api_key"):
            job["params"]["model"] = {
                "provider": str(model_in.get("provider") or "custom")[:50],
                "base_url": validate_base_url(str(model_in.get("base_url") or "")),
                "model": str(model_in.get("model") or "").strip()[:200],
            }
            if (payload or {}).get("global_prompt") is not None:
                job["params"]["global_prompt"] = str(payload["global_prompt"]).strip()[:8000]
            self._save_secrets(job, {"api_key": str(model_in["api_key"]).strip(),
                                     "cookie": ""})
        elif not self._load_secrets(job).get("api_key"):
            raise ValueError("API Key 已在任务完成时清除，请在设置里确认 API Key 后再点继续写下一章")
        job["params"]["chapter_count"] = min(MAX_CHAPTERS, job["written"] + 1)
        job["status"] = "running"
        job["stage"] = "writing"
        job["progress"] = min(job["progress"], 80)
        job["message"] = "正在写下一章…"
        job["error"] = None
        self._step(job, "writing", "active", "准备写下一章…")
        job["updated_ts"] = now_ts()
        self.store.put_job(job)
        return job

    def clear_job(self, job_id, owner):
        job = self.store.get_job(job_id)
        if not job or job["owner"] != owner:
            return None
        if job["status"] in {"queued", "running", "awaiting"}:
            raise ValueError("任务还在进行中或等待确认，请完成后再清除。")
        self.store.delete_project_files(owner, job["project_name"])
        self.store.delete_job(job_id)
        return {"ok": True, "job_id": job_id, "removed": True}

    def public_job(self, job):
        docs = []
        fingerprint = self._get(job, "AI_Edit/reference/fingerprint.md")
        if fingerprint:
            docs.append({"key": "fingerprint", "label": "参考指纹", "text": fingerprint})
        outline = self._get(job, "AI_Edit/总大纲.md")
        if outline:
            docs.append({"key": "outline", "label": "新作总纲", "text": outline})
        for meta in job.get("chapter_meta", [])[-3:]:
            text = self._get(job, meta["file"]) or ""
            docs.append({"key": f"chapter-{meta['number']}",
                         "label": f"第{meta['number']}章 {meta.get('short_title', '')}".strip(),
                         "text": text})
        awaiting_label = ""
        if job.get("awaiting") == "fingerprint":
            awaiting_label = "确认参考指纹，继续生成总纲"
        elif job.get("awaiting") == "outline":
            awaiting_label = "确认总纲，开始写正文"
        return {
            "id": job["id"], "status": job["status"], "progress": job["progress"],
            "message": job.get("message", ""), "awaiting": job.get("awaiting"),
            "awaiting_label": awaiting_label, "steps": job["steps"],
            "logs": (job.get("logs") or [])[-25:], "documents": docs,
            "files": [f["path"] for f in job.get("files", [])],
            "project_dir": job["project_name"], "project_name": job["project_name"],
            "title": job.get("title"), "goal": job["params"]["goal"],
            "chapter_count": job.get("written", 0),
            "target_chapters": job["params"].get("chapter_count"),
            "error": job.get("error"),
            "elapsed": round(now_ts() - (job.get("created_ts") or now_ts()), 1),
            "usage": job.get("usage"),
            "model": job["params"].get("model"),
        }

    def list_projects(self, owner):
        jobs = self.store.list_jobs(owner)
        projects, seen = [], set()
        total_bytes = total_files = 0
        for job in sorted(jobs, key=lambda j: j.get("updated_ts") or 0, reverse=True):
            name = job["project_name"]
            if name in seen:
                continue
            seen.add(name)
            files = job.get("files", [])
            size = sum(f.get("size_bytes", 0) for f in files)
            projects.append({
                "name": name, "project_dir": name,
                "title": job.get("title") or name, "status": job.get("status"),
                "size_bytes": size, "file_count": len(files),
                "chapter_count": job.get("written", 0),
                "modified_ts": job.get("updated_ts") or job.get("created_ts") or 0,
                "job_id": job["id"],
            })
            total_bytes += size
            total_files += len(files)
        return {"projects": projects, "total_bytes": total_bytes,
                "total_files": total_files}

    def _job_by_project(self, owner, name):
        for job in self.store.list_jobs(owner):
            if job["project_name"] == name:
                return job
        return None

    def get_project(self, owner, name):
        job = self._job_by_project(owner, name)
        if not job:
            return None
        files = [f for f in job.get("files", [])
                 if Path(f["path"]).suffix.lower() in TEXT_SUFFIXES
                 and not f["path"].endswith("ref_chapters.json")
                 and "/map_sections/" not in f["path"]]
        return {
            "name": name, "project_dir": name, "title": job.get("title") or name,
            "status": job.get("status"),
            "size_bytes": sum(f.get("size_bytes", 0) for f in job.get("files", [])),
            "file_count": len(job.get("files", [])),
            "chapter_count": job.get("written", 0),
            "modified_ts": job.get("updated_ts") or 0,
            "files": [{"path": f["path"], "size_bytes": f.get("size_bytes", 0),
                       "modified_ts": job.get("updated_ts") or 0} for f in files],
        }

    def read_project_file(self, owner, name, rel):
        job = self._job_by_project(owner, name)
        if not job:
            return None
        rel = (rel or "").replace("\\", "/").strip()
        if not rel or ".." in rel.split("/"):
            raise ValueError("文件路径不合法")
        if Path(rel).suffix.lower() not in TEXT_SUFFIXES:
            raise ValueError("只支持查看文本文件（.md / .txt / .json）。")
        text = self.store.get_file(owner, name, rel)
        if text is None:
            return None
        truncated = len(text.encode("utf-8")) > 2 * 1024 * 1024
        return {"project": name, "path": rel, "name": Path(rel).name,
                "text": text[:2 * 1024 * 1024],
                "size_bytes": len(text.encode("utf-8")), "truncated": truncated}

    def project_download(self, owner, name):
        job = self._job_by_project(owner, name)
        if not job:
            return None
        metas = sorted(job.get("chapter_meta", []), key=lambda m: m["number"])
        if not metas:
            raise ValueError("这个项目还没有可下载的章节正文。")
        title = job.get("title") or name
        safe_title = re.sub(r'[\\/:*?"<>|\r\n]+', " ", title).strip(" .") or name
        chunks = []
        for meta in metas:
            text = self.store.get_file(owner, name, meta["file"]) or ""
            text = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
            lines = text.splitlines()
            if lines and lines[0].lstrip().startswith("#"):
                lines[0] = re.sub(r"^#+\s*", "", lines[0].lstrip()).strip()
            chunks.append("\n".join(lines).strip())
        book = f"《{title}》\n\n" + "\n\n\n".join(chunks) + "\n"
        return {"filename": f"《{safe_title}》.txt", "text": book,
                "chapter_count": len(metas)}

    def delete_project(self, owner, name):
        job = self._job_by_project(owner, name)
        if not job:
            return None
        if job["status"] in {"queued", "running", "awaiting"}:
            raise ValueError("这个项目还有任务在生成或等待确认，请完成后再删除。")
        self.store.delete_project_files(owner, name)
        self.store.delete_job(job["id"])
        return {"ok": True, "name": name, "removed": True}

    def clear_all_projects(self, owner):
        jobs = self.store.list_jobs(owner)
        if any(j["status"] in {"queued", "running", "awaiting"} for j in jobs):
            raise ValueError("有任务正在生成或等待确认，请完成后再清除全部。")
        for job in jobs:
            self.store.delete_project_files(owner, job["project_name"])
            self.store.delete_job(job["id"])
        return {"ok": True, "removed": len(jobs)}


def extract_style_doc(fingerprint: str, source_label: str) -> str:
    text = (fingerprint or "").strip()
    m = re.search(r"^##\s*(?:[一二三123]、\s*)?(?:语言风格|文风指纹).*$", text, re.M)
    if m:
        rest = text[m.end():]
        following = re.search(r"^##\s+", rest, re.M)
        body = (m.group(0) + "\n" + rest[:following.start()]).strip() if following \
            else (m.group(0) + "\n" + rest).strip()
    else:
        body = text
    header = (
        "# 文风指纹：参考小说\n\n"
        f"> 来源：{source_label}\n"
        "> 由参考小说指纹中「语言风格」部分提取，供新作写作使用。\n"
        "> 与 writing-style.md 的一般规则冲突时，优先本文件。\n\n"
    )
    return header + body + "\n"


def extract_world_section(outline: str) -> str:
    m = re.search(r"^##\s*世界观与人物[^\n]*\n(.*?)(?=^##\s|\Z)", outline or "", re.M | re.S)
    if m and m.group(1).strip():
        return "# 世界观与人物\n\n" + m.group(1).strip() + "\n"
    return ""


def parse_chapter_response(raw: str, num: int):
    text = prompts.strip_outer_fence(raw).strip()
    parts = re.split(r"<!--\s*SUMMARY\s*-->", text, maxsplit=1, flags=re.IGNORECASE)
    head = parts[0].strip()
    summary = parts[1].strip() if len(parts) > 1 else ""
    if not summary:
        m = re.search(r"(?:【本章摘要】|###?\s*本章摘要)[\s:：]*\n?(.*)$", head, re.S)
        if m:
            summary = m.group(1).strip()
            head = head[:m.start()].strip()
    lines = head.splitlines()
    heading = ""
    if lines and lines[0].lstrip().startswith("#"):
        heading = lines[0].lstrip("#").strip()
        lines = lines[1:]
    body = "\n".join(lines).strip()
    if not heading:
        first = body.splitlines()[0].strip() if body else ""
        if re.match(r"^\s*第[0-9零〇一二两三四五六七八九十百千万]+\s*[章回节]", first):
            heading = first
            body = "\n".join(body.splitlines()[1:]).strip()
        else:
            heading = f"第{num}章"
    heading = prompts.safe_chapter_title(heading, num)
    short_title = re.sub(
        r"^\s*第[0-9零〇一二两三四五六七八九十百千万]+\s*[章回节]\s*", "", heading).strip()
    short_title = re.sub(r"^[：:、.\s]+", "", short_title).strip() or heading
    return heading, short_title, body, summary
