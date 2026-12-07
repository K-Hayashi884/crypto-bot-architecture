"""OpenAI-compatible client for GLM-5.3-Flash served via Project Maya on Colab G4."""
from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import Any

import requests

from crypto_bot.colab_glm.config import load_config

_THINK_RE = re.compile(r"<think>(.*?)</think>", flags=re.S | re.I)
_LLM_POST_SEMAPHORE = threading.Semaphore(1)


def strip_thinking_tags(text: str) -> tuple[str, str]:
    """Split `<think>...</think>` blocks from final assistant content."""
    raw = str(text or "")
    thoughts = [m.strip() for m in _THINK_RE.findall(raw) if m.strip()]
    cleaned = _THINK_RE.sub("", raw).strip()
    return cleaned, "\n\n".join(thoughts)


class GlmClient:
    """Thin resilient client for the local tunneled GLM-5.3-Flash endpoint."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:18100/v1",
        api_key: str = "sk-local",
        model: str = "glm-5.3-flash-uncensored-2.51bpw",
        timeout_sec: int = 600,
    ) -> None:
        self.base_url = str(base_url).rstrip("/")
        self.api_key = str(api_key or "sk-local")
        self.model = str(model or "glm-5.3-flash-uncensored-2.51bpw")
        self.timeout_sec = max(10, int(timeout_sec))

    def probe_models(self, timeout_sec: float = 3.0) -> tuple[bool, list[str], str]:
        """Check whether `/v1/models` returns HTTP 200."""
        url = f"{self.base_url}/models"
        try:
            resp = requests.get(
                url,
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=timeout_sec,
            )
            if resp.status_code != 200:
                return False, [], f"HTTP {resp.status_code}"
            data = resp.json() if resp.content else {}
            models = [str(m.get("id")) for m in (data.get("data") or []) if isinstance(m, dict) and m.get("id")]
            return True, models, ""
        except Exception as exc:
            return False, [], f"{type(exc).__name__}: {exc}"

    def chat(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.3,
        max_tokens: int = 16384,
        enable_thinking: bool | None = None,
    ) -> dict[str, Any]:
        """Send a chat completion request to `/v1/chat/completions`.

        Retries once on transient network errors, and also retries once with
        `enable_thinking=False` if thinking tokens exhaust `max_tokens` leaving
        assistant `content` empty.
        """
        url = f"{self.base_url}/chat/completions"
        messages: list[dict[str, str]] = []
        if system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt.strip()})
        messages.append({"role": "user", "content": user_prompt})

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        last_err = ""
        force_no_think = enable_thinking
        for attempt in range(2):
            payload: dict[str, Any] = {
                "model": self.model,
                "messages": messages,
                "temperature": float(temperature),
                "max_tokens": int(max_tokens),
                "stream": False,
            }
            if force_no_think is not None:
                payload["chat_template_kwargs"] = {"enable_thinking": bool(force_no_think)}

            t0 = time.monotonic()
            try:
                with _LLM_POST_SEMAPHORE:
                    resp = requests.post(url, json=payload, headers=headers, timeout=self.timeout_sec)
                elapsed = max(0.001, time.monotonic() - t0)
                if resp.status_code != 200:
                    last_err = f"HTTP {resp.status_code}: {resp.text[:300]}"
                    if attempt == 0 and resp.status_code >= 500:
                        time.sleep(4.0)
                        continue
                    return {
                        "ok": False,
                        "content": "",
                        "thinking": "",
                        "model": self.model,
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "elapsed_sec": round(elapsed, 2),
                        "tok_per_sec": 0.0,
                        "error": last_err,
                    }

                body = resp.json()
                choices = body.get("choices") or []
                first_choice = choices[0] if choices and isinstance(choices[0], dict) else {}
                finish_reason = str(first_choice.get("finish_reason") or "")
                msg = first_choice.get("message") or {}
                raw_content = str(msg.get("content") or "")
                cleaned, thinking = strip_thinking_tags(raw_content)
                reasoning_extra = str(msg.get("reasoning_content") or "").strip()
                if reasoning_extra and not thinking:
                    thinking = reasoning_extra

                usage = body.get("usage") or {}
                p_tok = int(usage.get("prompt_tokens") or 0)
                c_tok = int(usage.get("completion_tokens") or 0)
                tok_s = round(c_tok / elapsed, 1) if c_tok > 0 else 0.0

                if not cleaned.strip():
                    last_err = f"Empty completion content (finish_reason={finish_reason}, completion_tokens={c_tok})"
                    if attempt == 0 and force_no_think is not False:
                        force_no_think = False
                        continue
                    return {
                        "ok": False,
                        "content": "",
                        "thinking": thinking,
                        "model": str(body.get("model") or self.model),
                        "prompt_tokens": p_tok,
                        "completion_tokens": c_tok,
                        "elapsed_sec": round(elapsed, 2),
                        "tok_per_sec": tok_s,
                        "error": last_err,
                    }

                return {
                    "ok": True,
                    "content": cleaned,
                    "thinking": thinking,
                    "model": str(body.get("model") or self.model),
                    "prompt_tokens": p_tok,
                    "completion_tokens": c_tok,
                    "elapsed_sec": round(elapsed, 2),
                    "tok_per_sec": tok_s,
                    "error": "",
                }
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                if attempt == 0:
                    time.sleep(4.0)
                    continue
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                break

        return {
            "ok": False,
            "content": "",
            "thinking": "",
            "model": self.model,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "elapsed_sec": 0.0,
            "tok_per_sec": 0.0,
            "error": last_err or "Unknown GLM error",
        }


def invoke_glm_model(
    prompt: str,
    *,
    root_dir: Path | None = None,
    system_prompt: str = "",
    base_url: str | None = None,
    model: str | None = None,
    timeout_sec: int = 600,
    temperature: float = 0.25,
    max_tokens: int = 8192,
) -> tuple[bool, str, str]:
    """Invoke GLM-5.3-Flash and return `(ok, response_text, error)` matching `invoke_agy_model`."""
    cfg = load_config(root_dir) if root_dir is not None else {}
    resolved_url = str(base_url or cfg.get("base_url") or "http://127.0.0.1:18100/v1")
    tier = str(cfg.get("quant_tier") or "2.51")
    resolved_model = str(model or f"glm-5.3-flash-uncensored-{tier}bpw")
    api_key = str(cfg.get("api_key") or "sk-local")
    eff_sys = system_prompt.strip() or (
        "Keep internal reasoning concise (under 1500 tokens) so the final Python code block fits cleanly."
    )

    client = GlmClient(
        base_url=resolved_url,
        api_key=api_key,
        model=resolved_model,
        timeout_sec=timeout_sec,
    )
    res = client.chat(
        system_prompt=eff_sys,
        user_prompt=prompt,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    return bool(res.get("ok")), str(res.get("content") or ""), str(res.get("error") or "")
