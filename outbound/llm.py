"""Free text generation: Gemini API free tier first, GitHub Models as fallback."""
from __future__ import annotations

import os
import time

import requests


class LLMUnavailable(RuntimeError):
    pass


def _gemini(prompt: str, model: str, max_tokens: int) -> str:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise LLMUnavailable("GEMINI_API_KEY not set")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.7,
            "maxOutputTokens": max_tokens,
            # keep "thinking" off so the small free budget goes to the answer
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    r = requests.post(url, json=body, headers={"x-goog-api-key": key}, timeout=60)
    if r.status_code == 400 and "thinking" in r.text.lower():
        body["generationConfig"].pop("thinkingConfig", None)
        r = requests.post(url, json=body, headers={"x-goog-api-key": key}, timeout=60)
    if r.status_code != 200:
        raise LLMUnavailable(f"Gemini {r.status_code}: {r.text[:200]}")
    data = r.json()
    try:
        parts = data["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts).strip()
    except (KeyError, IndexError):
        raise LLMUnavailable(f"Gemini returned no text: {str(data)[:200]}")


def _github_models(prompt: str, model: str, max_tokens: int) -> str:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise LLMUnavailable("GITHUB_TOKEN not set")
    r = requests.post(
        "https://models.github.ai/inference/chat/completions",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        json={"model": model, "messages": [{"role": "user", "content": prompt}],
              "max_tokens": max_tokens, "temperature": 0.7},
        timeout=60,
    )
    if r.status_code != 200:
        raise LLMUnavailable(f"GitHub Models {r.status_code}: {r.text[:200]}")
    return r.json()["choices"][0]["message"]["content"].strip()


def generate(prompt: str, cfg: dict, max_tokens: int = 300) -> str:
    """Try Gemini, then GitHub Models. Retries once on rate limits."""
    llm = cfg.get("llm", {})
    errors = []
    for fn, model in ((_gemini, llm.get("gemini_model", "gemini-2.5-flash")),
                      (_github_models, llm.get("github_model", "openai/gpt-4.1-mini"))):
        for attempt in range(2):
            try:
                return fn(prompt, model, max_tokens)
            except LLMUnavailable as e:
                errors.append(str(e))
                if " 429" in str(e) and attempt == 0:
                    time.sleep(20)
                    continue
                break
            except requests.RequestException as e:
                errors.append(f"{fn.__name__}: {e}")
                break
    raise LLMUnavailable(" | ".join(errors))
