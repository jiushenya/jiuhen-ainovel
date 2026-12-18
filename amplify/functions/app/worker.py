"""Worker Lambda：每步执行一个阶段/一章，完成后异步 invoke 自己继续。

关掉网页不影响：链条在云端自续，直到全部章节写完（done）或出错/等待确认停止。
"""
from __future__ import annotations

import json
import os

from core import Engine, make_store

_engine = None


def engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = Engine(make_store())
    return _engine


def handler(event, context=None):
    job_id = (event or {}).get("job_id") or ""
    if not job_id:
        return {"ok": False, "error": "missing job_id"}
    eng = engine()
    # 时间预算内尽量多跑几步（每步至少一次模型调用，通常一步就接近上限）
    for _ in range(20):
        if context is not None and context.get_remaining_time_in_millis() < 120_000:
            break
        if not eng.run_step(job_id):
            return {"ok": True, "job_id": job_id, "continued": False}
    # 仍在 running：自续链
    fn = os.environ.get("WORKER_FUNCTION_NAME") or (
        context.function_name if context is not None else "")
    if fn:
        import boto3
        boto3.client("lambda").invoke(
            FunctionName=fn, InvocationType="Event",
            Payload=json.dumps({"job_id": job_id}).encode("utf-8"))
    return {"ok": True, "job_id": job_id, "continued": True}
