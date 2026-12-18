"""API Lambda：API Gateway HTTP API + Cognito JWT authorizer 后面的 REST 接口。

路径与本地版一致，新增 POST /api/test-connection、POST /api/upload-url。
"""
from __future__ import annotations

import json
import os
import re
import uuid
from urllib.parse import parse_qs, quote, unquote

from core import Engine, make_store, test_connection

_engine = None


def engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = Engine(make_store())
    return _engine


def _invoke_worker(job_id: str):
    fn = os.environ.get("WORKER_FUNCTION_NAME")
    if not fn:
        return
    import boto3
    boto3.client("lambda").invoke(
        FunctionName=fn, InvocationType="Event",
        Payload=json.dumps({"job_id": job_id}).encode("utf-8"))


def _resp(status, body, content_type="application/json; charset=utf-8", download=None):
    if isinstance(body, (dict, list)):
        body = json.dumps(body, ensure_ascii=False)
    headers = {"Content-Type": content_type, "Cache-Control": "no-store"}
    if download:
        headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(download)
    return {"statusCode": status, "headers": headers, "body": body}


def _owner(event) -> str:
    claims = ((event.get("requestContext") or {}).get("authorizer") or {}).get("jwt", {}).get("claims") or {}
    owner = claims.get("sub") or ""
    if not owner and os.environ.get("ALLOW_ANON_DEV") == "1":
        return "dev-user"
    if not owner:
        raise PermissionError("未登录")
    return owner


def handler(event, context=None):
    eng = engine()
    method = (event.get("requestContext") or {}).get("http", {}).get("method") \
        or event.get("httpMethod") or "GET"
    path = event.get("rawPath") or event.get("path") or "/"
    query = parse_qs(event.get("rawQueryString") or "")
    try:
        owner = _owner(event)
        payload = {}
        if event.get("body"):
            payload = json.loads(event["body"])
            if not isinstance(payload, dict):
                raise ValueError("请求内容必须是 JSON 对象")

        if method == "GET" and path == "/api/health":
            return _resp(200, {"ok": True, "app": "novel-helper-cloud",
                               "version": "2.0", "model_ready": True,
                               "model": "由页面设置决定"})
        if method == "POST" and path == "/api/test-connection":
            return _resp(200, test_connection(payload.get("model") or {}))
        if method == "POST" and path == "/api/upload-url":
            filename = re.sub(r"[^\w.\-]", "_", str(payload.get("filename") or "novel.txt"))[:100]
            if not filename.lower().endswith((".txt", ".md", ".markdown")):
                raise ValueError("只支持上传 .txt / .md 文件（docx 请先转成 txt）")
            key = f"uploads/{owner}/{uuid.uuid4().hex[:12]}-{filename}"
            return _resp(200, {"upload_url": eng.store.presign_upload(key), "key": key})
        if method == "POST" and path == "/api/jobs":
            job = eng.create_job(owner, payload)
            _invoke_worker(job["id"])
            return _resp(201, eng.public_job(job))
        if method == "GET" and path == "/api/projects":
            return _resp(200, eng.list_projects(owner))
        if method == "POST" and path == "/api/projects/clear":
            if payload.get("confirm") is not True:
                raise ValueError("请提供 confirm=true 确认清除。")
            return _resp(200, eng.clear_all_projects(owner))

        m = re.match(r"^/api/jobs/([^/]+)$", path)
        if method == "GET" and m:
            job = eng.store.get_job(m.group(1))
            if not job or job["owner"] != owner:
                return _resp(404, {"error": "找不到这个任务"})
            return _resp(200, eng.public_job(job))
        m = re.match(r"^/api/jobs/([^/]+)/(confirm|next-chapter|clear)$", path)
        if method == "POST" and m:
            job_id, action = m.group(1), m.group(2)
            if action == "confirm":
                job = eng.confirm(job_id, owner)
                if not job:
                    return _resp(409, {"error": "当前没有等待确认的任务"})
                _invoke_worker(job_id)
                return _resp(200, {"ok": True, "job": eng.public_job(job)})
            if action == "next-chapter":
                job = eng.continue_writing(job_id, owner, payload)
                if not job:
                    return _resp(404, {"error": "找不到任务"})
                _invoke_worker(job_id)
                return _resp(200, {"ok": True, "job": eng.public_job(job)})
            if payload.get("confirm") is not True:
                raise ValueError("请提供 confirm=true 确认清除。")
            result = eng.clear_job(job_id, owner)
            if result is None:
                return _resp(404, {"error": "找不到任务"})
            return _resp(200, result)
        m = re.match(r"^/api/jobs/([^/]+)/doc$", path)
        if method == "GET" and m:
            job = eng.store.get_job(m.group(1))
            if not job or job["owner"] != owner:
                return _resp(404, {"error": "找不到任务"})
            key = (query.get("key") or [""])[0]
            docs = {d["key"]: d for d in eng.public_job(job)["documents"]}
            doc = docs.get(key)
            if not doc:
                return _resp(404, {"error": "找不到文档"})
            return _resp(200, doc["text"] + "\n", "text/markdown; charset=utf-8",
                         download=doc["label"].replace("/", "-") + ".md")

        m = re.match(r"^/api/projects/([^/]+)$", path)
        if method == "GET" and m:
            project = eng.get_project(owner, unquote(m.group(1)))
            if project is None:
                return _resp(404, {"error": "找不到这个项目"})
            return _resp(200, project)
        m = re.match(r"^/api/projects/([^/]+)/(file|download|delete)$", path)
        if m:
            name, action = unquote(m.group(1)), m.group(2)
            if method == "GET" and action == "file":
                doc = eng.read_project_file(owner, name, (query.get("path") or [""])[0])
                if doc is None:
                    return _resp(404, {"error": "找不到这个文件"})
                return _resp(200, doc)
            if method == "GET" and action == "download":
                book = eng.project_download(owner, name)
                if book is None:
                    return _resp(404, {"error": "找不到这个项目"})
                return _resp(200, "\ufeff" + book["text"],
                             "text/plain; charset=utf-8", download=book["filename"])
            if method == "POST" and action == "delete":
                if payload.get("confirm") is not True:
                    raise ValueError("请提供 confirm=true 确认删除。")
                result = eng.delete_project(owner, name)
                if result is None:
                    return _resp(404, {"error": "找不到这个项目"})
                return _resp(200, result)
        return _resp(404, {"error": "not found"})
    except PermissionError as exc:
        return _resp(401, {"error": str(exc)})
    except ValueError as exc:
        return _resp(400, {"error": str(exc)})
    except Exception as exc:  # noqa: BLE001 - 不回传堆栈，避免泄露内部信息
        print(f"api error: {type(exc).__name__}: {exc}")
        return _resp(500, {"error": "服务器内部错误，请稍后重试"})
