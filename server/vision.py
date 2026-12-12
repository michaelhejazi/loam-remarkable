"""Vision-model handwriting transcription with confidence flagging and SHA-256 cache.

Uses Google Gemini Flash (`GEMINI_API_KEY` from `$LOAM_PLUGIN_KEYS`) first, with
OpenAI Vision (`OPENAI_API_KEY`) as fallback. Degrades gracefully when no vision key
is configured (returns `transcription=None` without failing sync).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from config import Config

SYSTEM_PROMPT = (
    "You transcribe handwritten notes written on a reMarkable e-ink tablet. "
    "Return ONLY valid JSON with keys: "
    "{\"transcription\": string, \"confident\": boolean, \"uncertain_words\": [string]}. "
    "Transcribe faithfully without inventing words or summarizing. "
    "Preserve line breaks where the writer started a new thought or bullet. "
    "Pay attention to cursive ligatures (for example, '-ing' endings that may look like '-ig'). "
    "If any word is hard to read, give your best reading, include that word in uncertain_words, "
    "and set confident to false. If the image has no handwriting, return an empty transcription and confident true."
)


def _extract_gemini_text(parsed: dict[str, Any]) -> str:
    # Interactions API: text lives in steps[type=model_output].content[].text (thought steps carry none)
    out_texts = []
    for step in parsed.get("steps") or []:
        if isinstance(step, dict) and step.get("type") == "model_output":
            for c in step.get("content") or []:
                if isinstance(c, dict) and isinstance(c.get("text"), str):
                    out_texts.append(c["text"])
    if "".join(out_texts).strip():
        return "".join(out_texts)
    for item in parsed.get("outputs") or []:
        if isinstance(item, dict):
            if isinstance(item.get("text"), str) and item["text"].strip():
                return item["text"]
            for c in item.get("content") or []:
                if isinstance(c, dict) and isinstance(c.get("text"), str) and c["text"].strip():
                    return c["text"]
    for cand in parsed.get("candidates") or []:
        parts = ((cand.get("content") or {}).get("parts") or [])
        texts = [p.get("text", "") for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
        if texts:
            return "\n".join(texts)
    return ""


def _parse_vision_json(raw: str) -> dict[str, Any]:
    txt = (raw or "").strip()
    # Strip optional markdown code fences
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", txt, re.DOTALL)
    if m:
        txt = m.group(1)
    else:
        brace = re.search(r"\{.*\}", txt, re.DOTALL)
        if brace:
            txt = brace.group(0)
    try:
        obj = json.loads(txt)
        if isinstance(obj, dict):
            trans = str(obj.get("transcription") or "").strip()
            uncertain = [str(w).strip() for w in (obj.get("uncertain_words") or []) if str(w).strip()]
            confident = bool(obj.get("confident", True))
            needs_review = (not confident) or bool(uncertain) or ("[?]" in trans) or ("[illegible]" in trans.lower())
            return {
                "transcription": trans,
                "confident": not needs_review,
                "needs_review": needs_review,
                "uncertain_words": uncertain,
            }
    except ValueError:
        pass
    # Plain-text fallback
    cleaned = raw.strip()
    needs_review = ("[?]" in cleaned) or ("[illegible]" in cleaned.lower())
    return {
        "transcription": cleaned,
        "confident": not needs_review,
        "needs_review": needs_review,
        "uncertain_words": [],
    }


class VisionTranscriber:
    def __init__(
        self,
        config: Config,
        *,
        transcribe_fn: Callable[[bytes, str], dict[str, Any]] | None = None,
        max_retries: int = 2,
        retry_delay: float = 1.0,
    ) -> None:
        self.config = config
        self._transcribe_fn = transcribe_fn
        self._max_retries = max(0, int(max_retries))
        self._retry_delay = max(0.0, float(retry_delay))
        self._lock = threading.RLock()
        self._cache: dict[str, dict[str, Any]] = self._load_cache()

    def _load_cache(self) -> dict[str, dict[str, Any]]:
        if not self.config.transcriptions_path.is_file():
            return {}
        try:
            val = json.loads(self.config.transcriptions_path.read_text(encoding="utf-8"))
            return val if isinstance(val, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_cache(self) -> None:
        self.config.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.config.transcriptions_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._cache, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.config.transcriptions_path)

    def provider_status(self) -> dict[str, Any]:
        if self._transcribe_fn is not None:
            return {"available": True, "provider": "mock", "model": "mock"}
        if self.config.read_key("GEMINI_API_KEY"):
            return {"available": True, "provider": "google", "model": self.config.vision_model}
        if self.config.read_key("OPENAI_API_KEY"):
            return {"available": True, "provider": "openai", "model": self.config.openai_vision_model}
        return {"available": False, "provider": "none", "model": None}

    def transcribe(
        self,
        image_png: bytes,
        *,
        context_text: str = "",
        kind: str = "margin_note",
        overlap_note: str = "",
    ) -> dict[str, Any]:
        """Transcribe handwritten ink PNG, returning cached result when unchanged."""
        img_hash = hashlib.sha256(image_png).hexdigest()[:24]
        ctx_hash = hashlib.sha256((context_text or "").encode("utf-8")).hexdigest()[:12]
        cache_key = f"{kind}:{img_hash}:{ctx_hash}"
        if overlap_note.strip():
            ov_hash = hashlib.sha256(overlap_note.strip().encode("utf-8")).hexdigest()[:10]
            cache_key = f"{cache_key}:ov:{ov_hash}"

        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is not None and not cached.get("error") and (cached.get("transcription") or "").strip():
                return dict(cached)

        prompt = f"Transcribe this handwritten {kind.replace('_', ' ')} from a reMarkable tablet."
        if context_text.strip():
            prompt += (
                "\n\nAdjacent book paragraph (for disambiguating proper nouns or domain terms ONLY; "
                "never invent words not written in the handwriting):\n"
                + context_text.strip()[:700]
            )
        if overlap_note.strip():
            prompt += (
                "\n\nThe top strip of this image overlaps the bottom of the previous section, which ended with:\n"
                + overlap_note.strip()[-400:]
                + "\nContinue transcribing cleanly from where that ended without repeating lines already transcribed."
            )

        if self._transcribe_fn is not None:
            def _do_call() -> dict[str, Any]:
                try:
                    raw_res = self._transcribe_fn(image_png, context_text) or {}
                except Exception as exc:
                    return {
                        "transcription": None,
                        "confident": False,
                        "needs_review": True,
                        "uncertain_words": [],
                        "provider": "mock",
                        "model": "mock",
                        "error": str(exc)[:200],
                    }
                trans = str(raw_res.get("transcription") or "").strip()
                out: dict[str, Any] = {
                    "transcription": trans or None,
                    "confident": bool(raw_res.get("confident", True)),
                    "needs_review": bool(raw_res.get("needs_review", not raw_res.get("confident", True))),
                    "uncertain_words": list(raw_res.get("uncertain_words") or []),
                    "provider": "mock",
                    "model": "mock",
                }
                if raw_res.get("error"):
                    out["error"] = str(raw_res["error"])[:200]
                    out["confident"] = False
                    out["needs_review"] = True
                return out
        else:
            gkey = self.config.read_key("GEMINI_API_KEY")
            okey = self.config.read_key("OPENAI_API_KEY")
            if gkey:
                def _do_call() -> dict[str, Any]:
                    return self._call_gemini(gkey, image_png, prompt)
            elif okey:
                def _do_call() -> dict[str, Any]:
                    return self._call_openai(okey, image_png, prompt)
            else:
                return {
                    "transcription": None,
                    "confident": True,
                    "needs_review": False,
                    "uncertain_words": [],
                    "provider": "none",
                    "model": None,
                }

        res: dict[str, Any] = {}
        for attempt in range(self._max_retries + 1):
            res = _do_call()
            if not res.get("error") and (res.get("transcription") or "").strip():
                break
            if attempt < self._max_retries and self._retry_delay > 0:
                time.sleep(self._retry_delay * (attempt + 1))

        if not (res.get("transcription") or "").strip():
            res["transcription"] = None
            res["confident"] = False
            res["needs_review"] = True
            if not res.get("error"):
                res["error"] = "Vision model returned an empty transcription"
            return res

        with self._lock:
            self._cache[cache_key] = dict(res)
            self._save_cache()
        return res

    def _call_gemini(self, api_key: str, image_png: bytes, prompt: str) -> dict[str, Any]:
        b64 = base64.b64encode(image_png).decode("ascii")
        body = {
            "model": self.config.vision_model,
            "system_instruction": SYSTEM_PROMPT,
            "input": [{
                "type": "user_input",
                "content": [
                    {"type": "image", "mime_type": "image/png", "data": b64},
                    {"type": "text", "text": prompt},
                ],
            }],
            "store": False,
        }
        req = urllib.request.Request(
            f"{self.config.gemini_url}/v1beta/interactions",
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as res:
                parsed = json.loads(res.read().decode("utf-8"))
            text = _extract_gemini_text(parsed)
            if not text.strip():
                return {
                    "transcription": None,
                    "confident": False,
                    "needs_review": True,
                    "uncertain_words": [],
                    "provider": "google",
                    "model": self.config.vision_model,
                    "error": "Vision model returned an empty response",
                }
            out = _parse_vision_json(text)
            out["provider"] = "google"
            out["model"] = self.config.vision_model
            return out
        except Exception as exc:
            return {
                "transcription": None,
                "confident": False,
                "needs_review": True,
                "uncertain_words": [],
                "provider": "google",
                "model": self.config.vision_model,
                "error": str(exc)[:200],
            }

    def _call_openai(self, api_key: str, image_png: bytes, prompt: str) -> dict[str, Any]:
        b64 = base64.b64encode(image_png).decode("ascii")
        body = {
            "model": self.config.openai_vision_model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                    ],
                },
            ],
            "max_tokens": 2048,
        }
        req = urllib.request.Request(
            f"{self.config.openai_url}/v1/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as res:
                parsed = json.loads(res.read().decode("utf-8"))
            choices = parsed.get("choices") or []
            text = (((choices[0].get("message") or {}).get("content")) if choices else "") or ""
            if not text.strip():
                return {
                    "transcription": None,
                    "confident": False,
                    "needs_review": True,
                    "uncertain_words": [],
                    "provider": "openai",
                    "model": self.config.openai_vision_model,
                    "error": "Vision model returned an empty response",
                }
            out = _parse_vision_json(text)
            out["provider"] = "openai"
            out["model"] = self.config.openai_vision_model
            return out
        except Exception as exc:
            return {
                "transcription": None,
                "confident": False,
                "needs_review": True,
                "uncertain_words": [],
                "provider": "openai",
                "model": self.config.openai_vision_model,
                "error": str(exc)[:200],
            }
