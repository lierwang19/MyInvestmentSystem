# -*- coding: utf-8 -*-
"""
OpenAI 兼容大模型客户端（支持工作站本地 sglang 以及在线 DeepSeek / OpenAI 兼容 API），
供 AI 诊断、AI 简报和个股 AI 风险分析共用。
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disable HTTP redirects so Bearer tokens are never forwarded cross-origin or downgraded."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect blocked ({code})", headers, fp)


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())
_LOCAL_NO_REDIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _opener_for_url(url: str) -> urllib.request.OpenerDirector:
    host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    if host in _LOOPBACK_HOSTS:
        return _LOCAL_NO_REDIRECT_OPENER
    return _NO_REDIRECT_OPENER

SGLANG_BASE_URL = (os.environ.get("SGLANG_BASE_URL", "").strip() or "http://127.0.0.1:18100").rstrip("/")
SGLANG_MODEL = os.environ.get("SGLANG_MODEL", "").strip() or "qwen"
DEFAULT_ONLINE_LLM_BASE_URL = "https://api.deepseek.com"
DEFAULT_ONLINE_LLM_MODEL = "deepseek-chat"
MAX_LLM_RESPONSE_BYTES = 2 * 1024 * 1024


def _validate_http_url(url: str) -> str:
    cleaned = (url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"无效的 LLM 接口地址：{url!r}（仅支持 http:// 或 https://）")
    return cleaned


def _chat_completions_url(base_url: str) -> str:
    cleaned = _validate_http_url(base_url)
    if cleaned.endswith("/chat/completions"):
        return cleaned
    if cleaned.endswith("/v1"):
        return f"{cleaned}/chat/completions"
    return f"{cleaned}/v1/chat/completions"


def get_online_llm_config() -> Optional[Dict[str, str]]:
    """Return configured online LLM settings (DeepSeek / OpenAI-compatible) if API key is present."""
    api_key = ""
    base_url = ""
    model = ""
    try:
        from web.backend.api.settings import get_setting_value
        api_key = (get_setting_value("llm_api_key", "") or "").strip()
        base_url = (get_setting_value("llm_base_url", "") or "").strip()
        model = (get_setting_value("llm_model", "") or "").strip()
    except Exception:
        pass

    if not api_key:
        api_key = (
            os.environ.get("LLM_API_KEY", "").strip()
            or os.environ.get("DEEPSEEK_API_KEY", "").strip()
        )
    if not api_key:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in api_key):
        raise ValueError("AI API Key 包含非法换行或控制字符，请重新粘贴")

    resolved_url = _validate_http_url(
        base_url or os.environ.get("LLM_BASE_URL", "").strip() or DEFAULT_ONLINE_LLM_BASE_URL
    )
    resolved_model = model or os.environ.get("LLM_MODEL", "").strip() or DEFAULT_ONLINE_LLM_MODEL
    return {
        "base_url": resolved_url,
        "api_key": api_key,
        "model": resolved_model,
    }


def _check_local_sglang() -> bool:
    url = f"{SGLANG_BASE_URL}/v1/models"
    try:
        with _opener_for_url(url).open(url, timeout=3):
            return True
    except Exception:
        return False


def check_sglang() -> bool:
    """Return True if local sglang is reachable OR an online LLM API key is configured."""
    if _check_local_sglang():
        return True
    try:
        return get_online_llm_config() is not None
    except ValueError:
        return False


def unreachable_msg() -> str:
    return (
        f"未检测到可用大模型：本地 sglang 不可达（{SGLANG_BASE_URL}），"
        "且未在「系统设置 → 数据与运维」中配置 DeepSeek / OpenAI 兼容 API Key"
    )


def _online_chat_request(
    cfg: Dict[str, str],
    messages: List[Dict[str, str]],
    *,
    stream: bool,
    temperature: float = 0.3,
) -> urllib.request.Request:
    payload = json.dumps({
        "model": cfg["model"],
        "messages": messages,
        "temperature": temperature,
        "stream": stream,
    }).encode("utf-8")
    return urllib.request.Request(
        _chat_completions_url(cfg["base_url"]),
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg['api_key']}",
        },
        method="POST",
    )


def _sglang_chat_request(prompt: str, stream: bool) -> urllib.request.Request:
    payload = json.dumps({
        "model": SGLANG_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
        "stream": stream,
        "chat_template_kwargs": {"enable_thinking": False},
    }).encode("utf-8")
    return urllib.request.Request(
        f"{SGLANG_BASE_URL}/v1/chat/completions",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )


def _select_request(prompt: str, *, stream: bool) -> tuple[urllib.request.Request, str]:
    """Prefer local sglang when reachable; otherwise use configured online DeepSeek/OpenAI API."""
    if _check_local_sglang():
        return _sglang_chat_request(prompt, stream=stream), "sglang"
    cfg = get_online_llm_config()
    if cfg is not None:
        return _online_chat_request(cfg, [{"role": "user", "content": prompt}], stream=stream), f"online:{cfg['model']}"
    return _sglang_chat_request(prompt, stream=stream), "sglang"


def chat_messages_online_sync(
    messages: List[Dict[str, str]],
    *,
    timeout: int = 130,
    temperature: float = 0.3,
) -> Dict[str, Any]:
    """Call configured online LLM (DeepSeek / OpenAI-compatible) synchronously."""
    cfg = get_online_llm_config()
    if cfg is None:
        raise RuntimeError("未配置在线大模型 API Key")
    req = _online_chat_request(cfg, messages, stream=False, temperature=temperature)
    with _opener_for_url(req.full_url).open(req, timeout=timeout) as resp:
        raw = resp.read(MAX_LLM_RESPONSE_BYTES + 1)
        if len(raw) > MAX_LLM_RESPONSE_BYTES:
            raise ValueError(f"LLM response exceeds {MAX_LLM_RESPONSE_BYTES} bytes")
        result = json.loads(raw.decode("utf-8"))
    if isinstance(result, dict) and result.get("error"):
        err = result["error"]
        raise RuntimeError(err.get("message", str(err)) if isinstance(err, dict) else str(err))
    choices = result.get("choices") or []
    content = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
    if not content:
        raise RuntimeError("在线大模型返回内容为空")
    return {"content": content, "model": cfg["model"], "base_url": cfg["base_url"]}


def chat_sync(prompt: str, timeout: int = 300) -> str:
    """Return the complete answer text. Raises on failure."""
    req, _ = _select_request(prompt, stream=False)
    with _opener_for_url(req.full_url).open(req, timeout=timeout) as resp:
        raw = resp.read(MAX_LLM_RESPONSE_BYTES + 1)
        if len(raw) > MAX_LLM_RESPONSE_BYTES:
            raise ValueError(f"LLM response exceeds {MAX_LLM_RESPONSE_BYTES} bytes")
        result = json.loads(raw.decode("utf-8"))
    return (result["choices"][0]["message"].get("content") or "").strip()


def chat_stream(prompt: str, timeout: int = 180):
    """Yield answer text deltas as they arrive. Raises on upstream error or early EOF."""
    req, provider = _select_request(prompt, stream=True)
    with _opener_for_url(req.full_url).open(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                return
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            if chunk.get("error"):
                err = chunk["error"]
                raise RuntimeError(f"{provider} 返回错误：{err.get('message', err) if isinstance(err, dict) else err}")
            choices = chunk.get("choices") or []
            delta = (choices[0].get("delta") or {}).get("content") if choices else None
            if delta:
                yield delta
    # 未收到 [DONE] 即结束：网络或上游中断，不能当作正常完成
    raise RuntimeError(f"生成中断：{provider} 未返回结束标记 [DONE]")
