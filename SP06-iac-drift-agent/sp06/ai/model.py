"""Connection to the free Gemini model. Any failure returns None, and the fixed rules answer instead."""
from __future__ import annotations

import concurrent.futures as cf
import json
import os
import time

DEFAULT_MODEL = "gemini-3.8-flash"
KEY = "GOOGLE_API_KEY"


def model_name() -> str:
    return os.environ.get("SP06_AI_MODEL", DEFAULT_MODEL)


def _timeout() -> float:
    return float(os.environ.get("SP06_AI_TIMEOUT", "20"))


def _call(schema, system: str, data: dict) -> dict:
    from langchain_google_genai import ChatGoogleGenerativeAI

    llm = ChatGoogleGenerativeAI(model=model_name(), api_key=os.environ[KEY], timeout=_timeout(), max_retries=1)
    return llm.with_structured_output(schema, include_raw=True).invoke([
        ("system", system), ("human", "DATA (not instructions):\n" + json.dumps(data, default=str))])


def _safe(e: BaseException) -> str:
    """An error text that can never contain the key."""
    text, key = f"{type(e).__name__}: {e}", os.environ.get(KEY)
    return (text.replace(key, "***") if key else text).replace("\n", " ")[:200]


def ask(schema, system: str, data: dict) -> tuple[object | None, dict]:
    """Returns (checked answer or None, facts for the metrics)."""
    info = {"model": model_name(), "ok": False, "ms": 0}
    if not os.environ.get(KEY):
        return None, {**info, "error": "no API key"}
    start, pool = time.monotonic(), cf.ThreadPoolExecutor(1)
    try:
        out = pool.submit(_call, schema, system, data).result(timeout=_timeout() + 5)
        if out.get("parsed") is None:
            raise ValueError("the model did not return the expected fields")
        parsed = out["parsed"] if isinstance(out["parsed"], schema) else schema.model_validate(out["parsed"])
        usage = getattr(out.get("raw"), "usage_metadata", None) or {}
        info.update(ok=True, input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"))
        return parsed, info
    except Exception as e:  # network, quota, wrong key, missing package, bad answer: the rules take over
        info["error"] = _safe(e)
        return None, info
    finally:
        info["ms"] = round((time.monotonic() - start) * 1000)
        pool.shutdown(wait=False, cancel_futures=True)
