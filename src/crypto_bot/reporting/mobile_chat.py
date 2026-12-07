"""Authenticated Smartphone Remote Chat Bridge for Antigravity (`agy.exe`).

Provides:
  1. Live transcript viewer for THIS desktop Antigravity conversation (and recent sessions)
     by reading `~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl`.
  2. Single-flight async prompt execution via official `agy.exe --output-format stream-json`:
     - Direct target mode: `--conversation <target_id>` (connects to the selected conversation)
     - Synced mobile session mode: dedicated persistent CLI conversation that automatically
       hands off recent context from the active desktop conversation on start/sync.
  3. Clean chic matte charcoal mobile web UI (ZERO emojis), protected by the parent HTTPS
     dashboard's Basic Auth, brute-force IP lockout, and CSRF token verification.
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from crypto_bot.reporting.security_alerts import SENSITIVE_ENV_KEYS, redact_secrets

logger = logging.getLogger(__name__)

DEFAULT_DESKTOP_CONV_ID = "95618a12-0dd3-4bee-8204-c0ac8c42819c"
BRAIN_DIR = Path.home() / ".gemini" / "antigravity" / "brain"
CLI_CONV_DIR = Path.home() / ".gemini" / "antigravity-cli" / "conversations"
MOBILE_VIEW_ID = "__mobile__"


def is_cli_conversation(conv_id: str, cli_conv_dir: Path = CLI_CONV_DIR) -> bool:
    """Return True if `conv_id` exists in Antigravity CLI's local conversation store."""
    safe_id = "".join(ch for ch in conv_id if ch.isalnum() or ch in ("-", "_"))
    if not safe_id or safe_id != conv_id:
        return False
    return (cli_conv_dir / f"{safe_id}.db").exists() or (cli_conv_dir / f"{safe_id}.pb").exists()

_CACHE_MAX_ENTRIES = 64
_CACHE_LOCK = threading.Lock()
_TRANSCRIPT_CACHE: dict[tuple[Any, ...], list[dict[str, str]]] = {}
_CONV_LIST_CACHE: dict[tuple[Any, ...], list[dict[str, str]]] = {}


def _cache_get(cache: dict[tuple[Any, ...], list[dict[str, str]]], key: tuple[Any, ...]) -> list[dict[str, str]] | None:
    with _CACHE_LOCK:
        val = cache.get(key)
        if val is None:
            return None
        return [dict(item) for item in val]


def _cache_set(cache: dict[tuple[Any, ...], list[dict[str, str]]], key: tuple[Any, ...], val: list[dict[str, str]]) -> None:
    copied = [dict(item) for item in val]
    with _CACHE_LOCK:
        if key in cache:
            cache.pop(key, None)
        elif len(cache) >= _CACHE_MAX_ENTRIES:
            oldest_key = next(iter(cache))
            cache.pop(oldest_key, None)
        cache[key] = copied


def find_agy_executable() -> str | None:
    """Locate the official Antigravity CLI (`agy.exe` / `agy`)."""
    found = shutil.which("agy")
    if found:
        return found
    win_default = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
    if win_default.exists():
        return str(win_default)
    return None


_SMALL_TRANSCRIPT_BYTES = 2_000_000


def _parse_turn_line(raw: str, line_no: int = -1) -> dict[str, Any] | None:
    if not raw.strip():
        return None
    if '"USER_INPUT"' not in raw and '"PLANNER_RESPONSE"' not in raw:
        return None
    try:
        obj = json.loads(raw)
    except Exception:
        return None
    stype = str(obj.get("type", ""))
    src = str(obj.get("source", ""))
    content = str(obj.get("content") or "")
    needs_full = "content" in (obj.get("truncated_fields") or [])

    if stype == "USER_INPUT" and src == "USER_EXPLICIT":
        text = content.strip()
        if not needs_full and (not text or text.startswith("<SYSTEM_MESSAGE>")):
            return None
        role = "user"
    elif stype == "PLANNER_RESPONSE":
        text = content.strip()
        if not needs_full and not text:
            return None
        role = "assistant"
    else:
        return None

    return {
        "line_no": line_no,
        "role": role,
        "type": stype,
        "text": text,
        "ts": str(obj.get("created_at") or ""),
        "step": str(obj.get("step_index") or ""),
        "needs_full": needs_full,
    }


def _read_tail_text_lines(path: Path, file_size: int, chunk_bytes: int) -> tuple[int, list[str]]:
    offset = max(0, file_size - chunk_bytes)
    with path.open("rb") as fh:
        fh.seek(offset)
        buf = fh.read()
    if offset > 0:
        nl_idx = buf.find(b"\n")
        buf = buf[nl_idx + 1 :] if nl_idx != -1 else b""
    return offset, buf.decode("utf-8", errors="replace").splitlines()


def _resolve_full_by_line_numbers(full_p: Path, candidates: list[dict[str, Any]]) -> None:
    needed_lines = {int(c["line_no"]) for c in candidates if c["needs_full"] and int(c["line_no"]) >= 0}
    if not needed_lines or not full_p.exists():
        return
    max_line = max(needed_lines)
    by_line: dict[int, str] = {}
    try:
        with full_p.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, raw in enumerate(fh):
                if idx > max_line:
                    break
                if idx not in needed_lines:
                    continue
                try:
                    full_obj = json.loads(raw)
                    by_line[idx] = str(full_obj.get("content") or "")
                except Exception:
                    continue
    except Exception as exc:
        logger.warning("Failed single-pass full transcript scan %s: %s", full_p, exc)
        return
    for c in candidates:
        ln = int(c["line_no"])
        if ln in by_line and by_line[ln]:
            c["text"] = by_line[ln].strip()


def _resolve_full_from_tail(full_p: Path, candidates: list[dict[str, Any]]) -> None:
    needed_keys: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for c in candidates:
        if c["needs_full"] and c["step"]:
            needed_keys.setdefault((str(c["step"]), str(c["type"])), []).append(c)
    if not needed_keys or not full_p.exists():
        return
    try:
        full_size = full_p.stat().st_size
    except OSError:
        return

    resolved: dict[tuple[str, str], str] = {}
    for chunk_bytes in (2_097_152, 8_388_608, full_size):
        try:
            offset, lines = _read_tail_text_lines(full_p, full_size, chunk_bytes)
        except Exception:
            break
        for raw in lines:
            if '"USER_INPUT"' not in raw and '"PLANNER_RESPONSE"' not in raw:
                continue
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            key = (str(obj.get("step_index") or ""), str(obj.get("type") or ""))
            if key in needed_keys and key not in resolved:
                resolved[key] = str(obj.get("content") or "")
        if len(resolved) >= len(needed_keys) or offset == 0:
            break

    if len(resolved) < len(needed_keys) and full_size > 8_388_608:
        try:
            with full_p.open("r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    if '"USER_INPUT"' not in raw and '"PLANNER_RESPONSE"' not in raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except Exception:
                        continue
                    key = (str(obj.get("step_index") or ""), str(obj.get("type") or ""))
                    if key in needed_keys and key not in resolved:
                        resolved[key] = str(obj.get("content") or "")
                        if len(resolved) >= len(needed_keys):
                            break
        except Exception as exc:
            logger.warning("Failed fallback full transcript scan %s: %s", full_p, exc)

    for key, targets in needed_keys.items():
        val = resolved.get(key)
        if val:
            cleaned = val.strip()
            for t in targets:
                t["text"] = cleaned


def read_conversation_transcript(
    conv_id: str,
    max_messages: int = 30,
    brain_dir: Path = BRAIN_DIR,
    *,
    resolve_full: bool = True,
) -> list[dict[str, str]]:
    """Parse user & agent chat turns from an Antigravity `transcript.jsonl`."""
    safe_id = "".join(ch for ch in conv_id if ch.isalnum() or ch in ("-", "_"))
    if not safe_id or max_messages <= 0:
        return []
    log_dir = brain_dir / safe_id / ".system_generated" / "logs"
    compact_p = log_dir / "transcript.jsonl"
    full_p = log_dir / "transcript_full.jsonl"
    try:
        cst = compact_p.stat()
    except OSError:
        return []

    compact_sig = (cst.st_mtime_ns, cst.st_size)
    full_sig = (0, 0)
    if resolve_full:
        try:
            fst = full_p.stat()
            full_sig = (fst.st_mtime_ns, fst.st_size)
        except OSError:
            full_sig = (0, 0)

    cache_key = (str(brain_dir), safe_id, int(max_messages), bool(resolve_full), compact_sig, full_sig)
    cached = _cache_get(_TRANSCRIPT_CACHE, cache_key)
    if cached is not None:
        return cached

    candidates: list[dict[str, Any]] = []
    compact_size = cst.st_size
    keep_limit = max_messages + 4

    try:
        if compact_size <= _SMALL_TRANSCRIPT_BYTES:
            with compact_p.open("r", encoding="utf-8", errors="replace") as fh:
                for line_no, raw in enumerate(fh):
                    turn = _parse_turn_line(raw, line_no=line_no)
                    if turn is not None:
                        candidates.append(turn)
            candidates = candidates[-keep_limit:]
            if resolve_full and any(c["needs_full"] for c in candidates):
                _resolve_full_by_line_numbers(full_p, candidates)
        else:
            chunk_plan = (65_536, 524_288, 2_097_152, 8_388_608) if (not resolve_full and max_messages <= 6) else (524_288, 2_097_152, 8_388_608)
            for chunk_bytes in chunk_plan:
                offset, lines = _read_tail_text_lines(compact_p, compact_size, chunk_bytes)
                parsed: list[dict[str, Any]] = []
                for raw in lines:
                    turn = _parse_turn_line(raw, line_no=-1)
                    if turn is not None:
                        parsed.append(turn)
                candidates = parsed[-keep_limit:]
                if len(parsed) >= max_messages or offset == 0:
                    break
            else:
                parsed_all: list[dict[str, Any]] = []
                with compact_p.open("r", encoding="utf-8", errors="replace") as fh:
                    for line_no, raw in enumerate(fh):
                        turn = _parse_turn_line(raw, line_no=line_no)
                        if turn is not None:
                            parsed_all.append(turn)
                candidates = parsed_all[-keep_limit:]

            if resolve_full and any(c["needs_full"] for c in candidates):
                if any(int(c["line_no"]) >= 0 for c in candidates):
                    _resolve_full_by_line_numbers(full_p, candidates)
                else:
                    _resolve_full_from_tail(full_p, candidates)
    except Exception as exc:
        logger.warning("Failed reading transcript %s: %s", compact_p, exc)
        return []

    messages: list[dict[str, str]] = []
    for c in candidates:
        text = str(c["text"] or "").strip()
        if not text:
            continue
        if c["role"] == "user" and text.startswith("<SYSTEM_MESSAGE>"):
            continue
        max_len = 6000 if c["role"] == "user" else 8000
        messages.append({
            "role": str(c["role"]),
            "text": redact_secrets(text)[:max_len],
            "ts": str(c["ts"]),
            "step": str(c["step"]),
        })

    result = messages[-max_messages:]
    _cache_set(_TRANSCRIPT_CACHE, cache_key, result)
    return [dict(m) for m in result]


def list_recent_conversations(
    limit: int = 8,
    brain_dir: Path = BRAIN_DIR,
    pinned_id: str = DEFAULT_DESKTOP_CONV_ID,
) -> list[dict[str, str]]:
    """List recent Antigravity conversations that have readable transcripts."""
    if not brain_dir.exists() or limit <= 0:
        return []
    found: list[tuple[int, int, str]] = []
    for child in brain_dir.iterdir():
        if not child.is_dir():
            continue
        tp = child / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            st = tp.stat()
            found.append((st.st_mtime_ns, st.st_size, child.name))
        except OSError:
            continue
    found.sort(key=lambda x: (x[2] == pinned_id, x[0]), reverse=True)
    top = found[:limit]

    cache_key = (str(brain_dir), int(limit), str(pinned_id), tuple((cid, mns, sz) for mns, sz, cid in top))
    cached = _cache_get(_CONV_LIST_CACHE, cache_key)
    if cached is not None:
        return cached

    out: list[dict[str, str]] = []
    for mtime_ns, _sz, cid in top:
        msgs = read_conversation_transcript(cid, max_messages=6, brain_dir=brain_dir, resolve_full=False)
        title = ""
        for m in reversed(msgs):
            if m["role"] == "user":
                title = m["text"].replace("\n", " ")[:48]
                break
        if not title:
            title = cid[:12]
        dt_str = datetime.fromtimestamp(mtime_ns / 1e9).strftime("%m/%d %H:%M")
        tag = " [現行デスクトップ]" if cid == pinned_id else ""
        out.append({
            "id": cid,
            "label": f"{dt_str} {title}{tag}",
            "updated": dt_str,
        })
    _cache_set(_CONV_LIST_CACHE, cache_key, out)
    return [dict(item) for item in out]


class MobileChatManager:
    """Thread-safe single-flight runner for smartphone <-> Antigravity (`agy.exe`) chat."""

    def __init__(
        self,
        root_dir: Path,
        desktop_conv_id: str | None = None,
        brain_dir: Path = BRAIN_DIR,
        cli_conv_dir: Path = CLI_CONV_DIR,
    ) -> None:
        self.root_dir = root_dir
        self._fixed_desktop_conv_id = desktop_conv_id
        self.brain_dir = brain_dir
        self.cli_conv_dir = cli_conv_dir
        self.state_path = root_dir / "artifacts" / "mobile_chat_state.json"
        self.history_path = root_dir / "artifacts" / "mobile_chat_history.jsonl"

        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._persisted = self._load_state()
        init_desk_id = self._resolve_desktop_conv_id()
        self._job: dict[str, Any] = {
            "running": False,
            "job_id": "",
            "prompt": "",
            "mode": "mobile_sync",
            "target_conv_id": init_desk_id,
            "started_ts": 0.0,
            "finished_ts": 0.0,
            "stream_text": "",
            "status_note": "待機中",
            "error": "",
            "last_result_conv_id": "",
        }

    def _resolve_desktop_conv_id(self) -> str:
        if self._fixed_desktop_conv_id:
            return self._fixed_desktop_conv_id
        if self.brain_dir.exists():
            mobile_id = str(self._persisted.get("mobile_conv_id") or "").strip()
            latest_mtime = -1
            latest_cid = ""
            for child in self.brain_dir.iterdir():
                if not child.is_dir():
                    continue
                if mobile_id and child.name == mobile_id:
                    continue
                tp = child / ".system_generated" / "logs" / "transcript.jsonl"
                try:
                    mns = tp.stat().st_mtime_ns
                except OSError:
                    continue
                if mns > latest_mtime:
                    latest_mtime = mns
                    latest_cid = child.name
            if latest_cid:
                return latest_cid
        return DEFAULT_DESKTOP_CONV_ID

    @property
    def desktop_conv_id(self) -> str:
        return self._resolve_desktop_conv_id()

    def _load_state(self) -> dict[str, Any]:
        default = {
            "mobile_conv_id": "",
            "default_mode": "mobile_sync",
            "default_perm": "accept-edits",
            "active_view_conv_id": self._fixed_desktop_conv_id or DEFAULT_DESKTOP_CONV_ID,
            "synced_desktop_step": "",
            "synced_desktop_conv_id": "",
        }
        if self.state_path.exists():
            try:
                loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                default.update(loaded)
            except Exception:
                pass
        return default

    def _save_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps(self._persisted, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:
            logger.warning("Failed saving mobile chat state: %s", exc)

    def _append_history(self, record: dict[str, Any]) -> None:
        try:
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            with self.history_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as exc:
            logger.warning("Failed appending mobile chat history: %s", exc)

    def read_mobile_history(self, limit: int = 30, *, conv_id: str | None = None) -> list[dict[str, Any]]:
        if not self.history_path.exists():
            return []
        rows: list[dict[str, Any]] = []
        try:
            for line in self.history_path.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if not str(row.get("response") or "").strip() and not str(row.get("error") or "").strip():
                    continue
                if conv_id is not None and str(row.get("conv_id") or "") != conv_id:
                    continue
                rows.append(row)
        except Exception:
            return []
        return rows[-limit:]

    def _build_handoff_prefix(self, source_conv_id: str | None = None) -> str:
        src_id = (source_conv_id or self.desktop_conv_id).strip()
        msgs = read_conversation_transcript(src_id, max_messages=6, brain_dir=self.brain_dir)
        lines = [
            f"[スマートフォン遠隔チャットからの接続 / ワークスペース: {self.root_dir}]",
            "以下は直前のデスクトップ会話の最新要約です。同じ文脈を引き継いで、簡潔かつ専門用語に平易な日本語の補足説明を添えて回答してください（絵文字は禁止）。",
        ]
        for m in msgs[-4:]:
            role_jp = "ユーザー" if m["role"] == "user" else "エージェント"
            lines.append(f"- {role_jp}: {m['text'][:450].replace(chr(10), ' ')}")
        lines.append("\n--- ユーザーからの新しい指示 ---")
        return "\n".join(lines) + "\n"

    def start_prompt(
        self,
        prompt: str,
        mode: str = "mobile_sync",
        perm_mode: str = "accept-edits",
        target_conv_id: str | None = None,
    ) -> tuple[bool, str]:
        clean_prompt = prompt.strip()
        if not clean_prompt:
            return False, "メッセージが空です。"
        if len(clean_prompt) > 4000:
            return False, "メッセージは4,000文字以内で送信してください。"

        agy_bin = find_agy_executable()
        if not agy_bin:
            return False, "Antigravity CLI (agy.exe) が見つかりません。"

        mode_norm = "mobile_sync" if mode == "mobile_sync" else "direct"
        perm_norm = perm_mode if perm_mode in ("accept-edits", "auto", "plan") else "accept-edits"

        with self._lock:
            if self._job["running"]:
                return False, "現在ほかの応答を処理中です。完了または停止後に送信してください。"

            raw_target = (target_conv_id or "").strip()
            if not raw_target or raw_target == MOBILE_VIEW_ID:
                mode_norm = "mobile_sync"
                chosen_conv = self.desktop_conv_id
            else:
                chosen_conv = raw_target
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", chosen_conv):
                    return False, "会話IDの形式が不正です。"

            fallback_from_ide = False
            if mode_norm == "direct" and not is_cli_conversation(chosen_conv, self.cli_conv_dir):
                mode_norm = "mobile_sync"
                fallback_from_ide = True

            if mode_norm == "direct":
                use_conv_id = chosen_conv
                final_prompt = clean_prompt
                status_note = "Antigravity CLI へ接続中..."
            else:
                use_conv_id = str(self._persisted.get("mobile_conv_id") or "").strip()
                if use_conv_id and self.cli_conv_dir.exists() and not is_cli_conversation(use_conv_id, self.cli_conv_dir):
                    use_conv_id = ""
                    self._persisted["mobile_conv_id"] = ""
                    self._persisted["synced_desktop_conv_id"] = ""
                handoff_src = chosen_conv
                need_handoff = (not use_conv_id) or (
                    fallback_from_ide and handoff_src != str(self._persisted.get("synced_desktop_conv_id") or "")
                )
                if need_handoff:
                    final_prompt = self._build_handoff_prefix(source_conv_id=handoff_src) + clean_prompt
                    self._persisted["synced_desktop_conv_id"] = handoff_src
                else:
                    final_prompt = clean_prompt
                status_note = (
                    "IDE会話の文脈を引き継いでスマホ専用チャットへ接続中..."
                    if fallback_from_ide
                    else "Antigravity CLI へ接続中..."
                )

            job_id = f"job-{int(time.time() * 1000)}"
            self._persisted["default_mode"] = mode_norm
            self._persisted["default_perm"] = perm_norm
            self._save_state()

            self._job = {
                "running": True,
                "job_id": job_id,
                "prompt": clean_prompt,
                "mode": mode_norm,
                "target_conv_id": use_conv_id or "(新規モバイル会話)",
                "started_ts": time.time(),
                "finished_ts": 0.0,
                "stream_text": "",
                "status_note": status_note,
                "error": "",
                "last_result_conv_id": "",
            }

        th = threading.Thread(
            target=self._run_worker,
            args=(agy_bin, final_prompt, clean_prompt, mode_norm, perm_norm, use_conv_id),
            daemon=True,
        )
        th.start()
        return True, job_id

    def _run_worker(
        self,
        agy_bin: str,
        final_prompt: str,
        display_prompt: str,
        mode_norm: str,
        perm_norm: str,
        use_conv_id: str,
    ) -> None:
        log_path = self.root_dir / "logs" / "mobile_chat_agy.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            agy_bin,
            "--output-format", "stream-json",
            "--print-timeout", "10m0s",
            "--log-file", str(log_path),
            "--mode", perm_norm,
        ]
        run_cwd = self.root_dir
        if use_conv_id:
            cmd.extend(["--conversation", use_conv_id])
        cmd.extend(["-p", final_prompt])

        stream_chunks: list[str] = []
        stderr_chunks: list[str] = []
        final_response = ""
        result_conv_id = use_conv_id
        result_status = ""
        err_msg = ""

        try:
            from crypto_bot.reporting.security_alerts import is_sensitive_env_key

            env = {k: v for k, v in os.environ.items() if not is_sensitive_env_key(k)}
            env["PYTHONIOENCODING"] = "utf-8"
            popen_kwargs: dict[str, Any] = {
                "cwd": str(run_cwd),
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "env": env,
            }
            if os.name == "nt":
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = 0  # SW_HIDE
                popen_kwargs["startupinfo"] = si
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            proc = subprocess.Popen(cmd, **popen_kwargs)
            with self._lock:
                self._proc = proc
                self._job["status_note"] = f"推論・ツール実行中 ({perm_norm})..."

            # Drain stderr asynchronously so the pipe buffer never deadlocks during long tool runs!
            def _drain_stderr() -> None:
                if proc.stderr is None:
                    return
                for sline in proc.stderr:
                    stderr_chunks.append(sline)

            err_th = threading.Thread(target=_drain_stderr, daemon=True)
            err_th.start()

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                etype = ev.get("event")
                if etype == "init":
                    cid = str(ev.get("conversation_id") or "")
                    if cid:
                        result_conv_id = cid
                    with self._lock:
                        self._job["status_note"] = f"セッション接続完了 ({result_conv_id[:8]})"
                elif etype == "step_update":
                    su = ev.get("step_update") or {}
                    st = str(su.get("step_type") or "")
                    delta = str(su.get("text_delta") or "")
                    if delta:
                        stream_chunks.append(delta)
                    with self._lock:
                        if delta:
                            self._job["stream_text"] = "".join(stream_chunks)
                        if st:
                            self._job["status_note"] = f"処理中: {st}"
                elif etype == "result":
                    res = ev.get("result") or {}
                    cid = str(res.get("conversation_id") or result_conv_id)
                    if cid:
                        result_conv_id = cid
                    final_response = str(res.get("response") or "".join(stream_chunks))
                    result_status = str(res.get("status") or "")
                    if result_status and result_status != "SUCCESS":
                        err_msg = f"CLI終了ステータス: {result_status}"

            err_th.join(timeout=5)
            stderr_txt = "".join(stderr_chunks).strip()
            rc = proc.wait(timeout=15)
            if rc != 0 and not final_response:
                err_msg = (stderr_txt or f"終了コード {rc}")[:800]
                if mode_norm == "direct":
                    err_msg += " （デスクトップ側が応答中の場合は、上の送信モードを『スマホ専用継続チャット』へ切り替えると競合せず送信できます）"
            elif not final_response and not "".join(stream_chunks).strip() and not err_msg:
                err_msg = (
                    f"応答が空で終了しました (rc={rc}, status={result_status or 'NONE'}, "
                    f"stderr={stderr_txt[:240] or 'なし'})"
                )
        except Exception as exc:
            err_msg = f"実行エラー: {exc}"
        finally:
            now_ts = time.time()
            response_text = (final_response or "".join(stream_chunks)).strip()
            with self._lock:
                self._proc = None
                self._job["running"] = False
                self._job["finished_ts"] = now_ts
                self._job["last_result_conv_id"] = result_conv_id
                if response_text:
                    self._job["stream_text"] = response_text
                self._job["error"] = err_msg
                self._job["status_note"] = "完了" if not err_msg else "エラー終了"
                if mode_norm == "mobile_sync" and result_conv_id and not err_msg:
                    self._persisted["mobile_conv_id"] = result_conv_id
                    self._save_state()

            self._append_history({
                "ts_utc": datetime.now(timezone.utc).isoformat(),
                "mode": mode_norm,
                "conv_id": result_conv_id,
                "prompt": display_prompt,
                "response": response_text,
                "error": err_msg,
            })

    def cancel_active(self) -> bool:
        with self._lock:
            proc = self._proc
            if proc is None:
                return False
            try:
                proc.terminate()
                self._job["status_note"] = "ユーザー操作により中断しました"
                return True
            except Exception:
                return False

    def reset_mobile_session(self) -> None:
        with self._lock:
            self._persisted["mobile_conv_id"] = ""
            self._persisted["synced_desktop_conv_id"] = ""
            self._save_state()
            self._job["error"] = ""
            self._job["stream_text"] = ""
            self._job["status_note"] = "待機中"

    def get_state_payload(self, view_conv_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            job_copy = dict(self._job)
            persisted = dict(self._persisted)

        desk_id = self._resolve_desktop_conv_id()
        mob_conv_id = str(persisted.get("mobile_conv_id") or "").strip()
        cid = (view_conv_id or desk_id).strip()
        if cid == MOBILE_VIEW_ID:
            mob_rows = self.read_mobile_history(limit=20, conv_id=mob_conv_id) if mob_conv_id else []
            mob_msgs: list[dict[str, str]] = []
            for row in mob_rows:
                ts_val = str(row.get("ts_utc") or "")
                prompt_val = str(row.get("prompt") or "").strip()
                resp_val = str(row.get("response") or "").strip()
                err_val = str(row.get("error") or "").strip()
                if prompt_val:
                    mob_msgs.append({"role": "user", "text": redact_secrets(prompt_val)[:6000], "ts": ts_val, "step": ""})
                if resp_val:
                    mob_msgs.append({"role": "assistant", "text": redact_secrets(resp_val)[:8000], "ts": ts_val, "step": ""})
                elif err_val:
                    mob_msgs.append({"role": "assistant", "text": "[エラー] " + redact_secrets(err_val)[:4000], "ts": ts_val, "step": ""})
            transcript = mob_msgs[-30:]
            mobile_hist = mob_rows
        else:
            transcript = read_conversation_transcript(cid, max_messages=30, brain_dir=self.brain_dir)
            mobile_hist = self.read_mobile_history(limit=20, conv_id=mob_conv_id) if mob_conv_id else []

        elapsed = (
            round((time.time() - job_copy["started_ts"]), 1)
            if job_copy["running"] and job_copy["started_ts"] > 0
            else round(max(0.0, job_copy["finished_ts"] - job_copy["started_ts"]), 1)
            if job_copy["finished_ts"] > 0
            else 0.0
        )
        job_copy["elapsed_sec"] = elapsed

        return {
            "desktop_conv_id": desk_id,
            "view_conv_id": cid,
            "mobile_conv_id": mob_conv_id,
            "default_mode": persisted.get("default_mode", "mobile_sync"),
            "default_perm": persisted.get("default_perm", "accept-edits"),
            "agy_available": find_agy_executable() is not None,
            "job": job_copy,
            "transcript": transcript,
            "mobile_history": mobile_hist,
            "conversations": list_recent_conversations(limit=8, brain_dir=self.brain_dir, pinned_id=desk_id),
        }


def render_mobile_chat_html(
    nav_html: str,
    csrf_token: str,
    state_payload: dict[str, Any],
) -> bytes:
    """Render mobile-optimized authenticated remote chat page (chic matte charcoal, ZERO emojis)."""
    csrf_esc = html.escape(csrf_token)
    desk_id = html.escape(str(state_payload["desktop_conv_id"]))
    mob_id = html.escape(str(state_payload.get("mobile_conv_id") or "未作成（初回送信時に自動作成・文脈引き継ぎ）"))
    agy_ok = "利用可能 (agy.exe 認証済み)" if state_payload.get("agy_available") else "未検出"
    default_mode = str(state_payload.get("default_mode") or "mobile_sync")
    default_perm = str(state_payload.get("default_perm") or "accept-edits")

    sel_mob_view = " selected" if state_payload.get("view_conv_id") == MOBILE_VIEW_ID else ""
    conv_opts = [
        f'<option value="{MOBILE_VIEW_ID}"{sel_mob_view}>スマホ専用継続チャット（遠隔送受信履歴）</option>'
    ]
    for c in state_payload.get("conversations", []):
        sel = " selected" if c["id"] == state_payload["view_conv_id"] else ""
        conv_opts.append(f'<option value="{html.escape(c["id"])}"{sel}>{html.escape(c["label"])}</option>')
    conv_opts_html = "".join(conv_opts)

    sel_direct = " selected" if default_mode == "direct" else ""
    sel_mobile = " selected" if default_mode == "mobile_sync" else ""
    sel_pedit = " selected" if default_perm == "accept-edits" else ""
    sel_pauto = " selected" if default_perm == "auto" else ""
    sel_pplan = " selected" if default_perm == "plan" else ""

    page = f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1"/>
<title>CryptoBot Remote Chat — スマホ遠隔接続</title>
<style>
  :root {{
    --bg:#0e1013; --panel:#15181d; --panel2:#1b1f26; --bd:#262b33;
    --fg:#d8dce2; --muted:#8b949e; --hi:#f0f2f5; --ok:#8ab59d; --warn:#c9a679; --bad:#c78585;
  }}
  * {{ box-sizing:border-box; }}
  body {{
    margin:0; padding:24px 20px 40px; background:var(--bg); color:var(--fg);
    font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Hiragino Sans","Noto Sans JP",sans-serif;
    line-height:1.6; max-width:1140px; width:100%; margin-left:auto; margin-right:auto;
  }}
  h1 {{ font-size:19px; font-weight:600; color:var(--hi); margin:0 0 8px; letter-spacing:0.02em; }}
  .sub {{ font-size:12px; color:var(--muted); margin-bottom:12px; }}
  .card {{
    background:var(--panel); border:1px solid var(--bd); border-radius:8px;
    padding:14px; margin-bottom:14px;
  }}
  .row {{ display:flex; gap:8px; flex-wrap:wrap; align-items:center; }}
  .lbl {{ font-size:11.5px; color:var(--muted); display:block; margin-bottom:4px; }}
  select, textarea, input {{
    background:var(--panel2); color:var(--hi); border:1px solid var(--bd);
    border-radius:6px; font-size:13px; padding:8px 10px; font-family:inherit;
  }}
  select {{ max-width:100%; }}
  textarea {{ width:100%; min-height:76px; resize:vertical; line-height:1.5; }}
  .btn {{
    background:#232832; color:var(--hi); border:1px solid #454d59; border-radius:6px;
    padding:8px 14px; font-size:12.5px; font-weight:500; cursor:pointer;
  }}
  .btn:hover {{ background:#2c323f; }}
  .btn.primary {{ background:#22312a; border-color:#4b705d; color:#d9ece2; }}
  .btn.danger {{ background:#322123; border-color:#74464b; color:#f0d4d6; }}
  .btn.chip {{ font-size:11.5px; padding:5px 10px; background:var(--panel2); border-color:var(--bd); color:var(--fg); }}
  .status-bar {{
    display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap;
    gap:8px; font-size:12px; color:var(--muted); padding:8px 10px;
    background:var(--panel2); border:1px solid var(--bd); border-radius:6px; margin-bottom:10px;
  }}
  .badge {{ font-size:11px; padding:2px 8px; border-radius:4px; border:1px solid var(--bd); }}
  .badge.ok {{ color:var(--ok); border-color:#355243; }}
  .badge.run {{ color:var(--warn); border-color:#5d4c32; }}
  .badge.err {{ color:var(--bad); border-color:#5e373a; }}
  .chat-box {{
    max-height:54vh; overflow-y:auto; display:flex; flex-direction:column; gap:10px;
    padding-right:4px;
  }}
  .msg {{
    padding:10px 12px; border-radius:7px; border:1px solid var(--bd);
    font-size:13px; white-space:pre-wrap; word-break:break-word;
  }}
  .msg.user {{ background:#1b222c; border-color:#303b4a; align-self:flex-end; width:92%; }}
  .msg.assistant {{ background:var(--panel2); border-color:var(--bd); align-self:flex-start; width:96%; }}
  .msg.stream {{ border-color:#5d4c32; background:#1c1a16; }}
  .msg-meta {{ font-size:10.5px; color:var(--muted); margin-bottom:4px; display:flex; justify-content:space-between; }}
  .grid2 {{ display:grid; grid-template-columns:1fr 1fr; gap:10px; }}
  @media (max-width:640px) {{ .grid2 {{ grid-template-columns:1fr; }} }}
  code {{ background:#101318; padding:1px 5px; border-radius:4px; font-size:12px; }}
</style>
</head>
<body>
  <h1>スマホ遠隔チャット接続（Antigravity HTTPS Bridge）</h1>
  <div class="sub">
    暗号化通信（HTTPS）・Basic認証・CSRF（不正送信防止トークン）保護下で、出先のスマホから自宅PCの Antigravity エージェントへ直接指示・確認ができます。
  </div>
  {nav_html}

  <div class="card">
    <div class="status-bar">
      <div>CLI状態: <strong style="color:var(--hi);">{agy_ok}</strong> / 現行ID: <code>{desk_id[:8]}</code></div>
      <div id="jobBadge" class="badge ok">待機中</div>
    </div>
    <div class="grid2" style="margin-bottom:10px;">
      <div>
        <label class="lbl" for="viewConv">表示する会話ログ（リアルタイム同期）</label>
        <select id="viewConv" style="width:100%;">{conv_opts_html}</select>
      </div>
      <div>
        <label class="lbl" for="sendMode">送信先モード</label>
        <select id="sendMode" style="width:100%;">
          <option value="mobile_sync"{sel_mobile}>スマホ専用継続チャット（推奨・文脈自動引継）</option>
          <option value="direct"{sel_direct}>CLI会話へ直接接続（IDE会話時は自動で文脈引継）</option>
        </select>
      </div>
    </div>
    <div class="row" style="justify-content:space-between;margin-bottom:8px;">
      <div class="row">
        <label class="lbl" for="permMode" style="margin:0;">実行権限:</label>
        <select id="permMode">
          <option value="accept-edits"{sel_pedit}>ファイル編集許可 (accept-edits・推奨)</option>
          <option value="auto"{sel_pauto}>自動実行 (auto・コマンド含む)</option>
          <option value="plan"{sel_pplan}>閲覧・計画のみ (plan・読み取り専用)</option>
        </select>
      </div>
      <div class="row">
        <button class="btn" type="button" onclick="refreshState(true)">ログ最新化</button>
        <button class="btn" type="button" onclick="resetMobile()">モバイル文脈再同期</button>
      </div>
    </div>
    <div style="font-size:11px;color:var(--muted);">
      モバイル専用会話ID: <code id="mobId">{mob_id}</code>
    </div>
  </div>

  <div class="card">
    <div class="lbl">会話ログ（最新30件）</div>
    <div id="chatLog" class="chat-box">
      <div class="msg assistant">読み込み中...</div>
    </div>
  </div>

  <div class="card">
    <div class="lbl">ワンタップ定型指示（外出先チェック用）</div>
    <div class="row" style="margin-bottom:10px;">
      <button class="btn chip" type="button" onclick="fillPrompt('本番の残高・建玉状態と直近ログを確認して簡潔に報告して')">本番残高・建玉確認</button>
      <button class="btn chip" type="button" onclick="fillPrompt('全定期タスクと直近サイクルログにエラーや異常がないか点検して')">全タスク異常点検</button>
      <button class="btn chip" type="button" onclick="fillPrompt('本番・テストネット・国内東証ETFの最新状況をまとめて教えて')">全体ステータス要約</button>
    </div>
    <form id="chatForm" onsubmit="return sendPrompt(event);">
      <div class="row" style="margin-bottom:8px;">
        <label class="lbl" for="chatPin" style="margin:0;">実行PIN（2段階認証・.env の CHAT_UNLOCK_PIN）:</label>
        <input id="chatPin" type="password" autocomplete="off" placeholder="8文字PINを入力" style="max-width:200px;"/>
      </div>
      <textarea id="promptInput" placeholder="自宅PCのAntigravityへ送る指示を入力（例: 現在のポジション状況を確認して）"></textarea>
      <div class="row" style="margin-top:8px;justify-content:space-between;">
        <div id="sendMsg" style="font-size:12px;color:var(--muted);"></div>
        <div class="row">
          <button id="cancelBtn" class="btn danger" type="button" onclick="cancelJob()" style="display:none;">処理中断</button>
          <button id="sendBtn" class="btn primary" type="submit">送信</button>
        </div>
      </div>
    </form>
  </div>

<script>
const CSRF = "{csrf_esc}";
let lastRenderedKey = "";
let autoScroll = true;
let isRefreshing = false;
let lastSubmittedJobId = "";

function esc(s) {{
  return String(s || "").replace(/[&<>"]/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}})[c]);
}}

function fillPrompt(txt) {{
  const el = document.getElementById("promptInput");
  el.value = txt;
  el.focus();
}}

async function refreshState(forceScroll) {{
  if (isRefreshing) return;
  isRefreshing = true;
  const viewId = document.getElementById("viewConv").value;
  try {{
    const r = await fetch("/api/chat/state?conv=" + encodeURIComponent(viewId), {{ cache: "no-store" }});
    if (!r.ok) return;
    const d = await r.json();
    const job = d.job || {{}};
    const badge = document.getElementById("jobBadge");
    const cancelBtn = document.getElementById("cancelBtn");
    const sendBtn = document.getElementById("sendBtn");

    if (job.running) {{
      badge.className = "badge run";
      badge.textContent = (job.status_note || "処理中") + " (" + (job.elapsed_sec || 0) + "s)";
      cancelBtn.style.display = "inline-block";
      sendBtn.disabled = true;
    }} else if (job.error) {{
      badge.className = "badge err";
      badge.textContent = "エラー (" + (job.elapsed_sec || 0) + "s)";
      cancelBtn.style.display = "none";
      sendBtn.disabled = false;
    }} else {{
      badge.className = "badge ok";
      badge.textContent = job.status_note || "待機中";
      cancelBtn.style.display = "none";
      sendBtn.disabled = false;
    }}

    document.getElementById("mobId").textContent = d.mobile_conv_id || "未作成（初回送信時に自動作成・文脈引き継ぎ）";

    const items = [];
    const tr = d.transcript || [];
    for (const m of tr) {{
      items.push({{ role: m.role, text: m.text, meta: (m.role === "user" ? "ユーザー" : "Antigravity") + (m.ts ? " / " + m.ts.slice(0,19).replace("T"," ") : "") }});
    }}
    if (job.running) {{
      items.push({{ role: "user", text: job.prompt, meta: "送信済み (" + job.mode + ")" }});
      items.push({{ role: "stream", text: job.stream_text || "応答を生成中...", meta: "リアルタイム受信中 (" + (job.elapsed_sec || 0) + "s)" }});
    }} else if (job.job_id && job.job_id === lastSubmittedJobId && viewId !== "{MOBILE_VIEW_ID}") {{
      if (job.stream_text) {{
        items.push({{ role: "user", text: job.prompt, meta: "送信済み (" + job.mode + ")" }});
        items.push({{ role: "assistant", text: job.stream_text, meta: "Antigravity応答 (直前送信)" }});
      }} else if (job.error) {{
        items.push({{ role: "stream", text: "[エラー] " + job.error, meta: "直前の送信エラー" }});
      }}
    }}

    const key = JSON.stringify(items);
    if (key !== lastRenderedKey) {{
      lastRenderedKey = key;
      const box = document.getElementById("chatLog");
      if (items.length === 0) {{
        box.innerHTML = '<div class="msg assistant">表示できる会話履歴がまだありません。</div>';
      }} else {{
        box.innerHTML = items.map(it =>
          '<div class="msg ' + (it.role === "user" ? "user" : it.role === "stream" ? "assistant stream" : "assistant") + '">' +
          '<div class="msg-meta"><span>' + esc(it.meta) + '</span></div>' +
          '<div>' + esc(it.text) + '</div></div>'
        ).join("");
      }}
      if (forceScroll || autoScroll) box.scrollTop = box.scrollHeight;
    }}
  }} catch (e) {{}}
  finally {{
    isRefreshing = false;
  }}
}}

async function sendPrompt(ev) {{
  ev.preventDefault();
  const inp = document.getElementById("promptInput");
  const msg = inp.value.trim();
  if (!msg) return false;
  const pinVal = document.getElementById("chatPin").value.trim();
  try {{ if (pinVal) sessionStorage.setItem("cbot_chat_pin", pinVal); }} catch (e) {{}}
  const body = new URLSearchParams({{
    csrf_token: CSRF,
    chat_pin: pinVal,
    prompt: msg,
    mode: document.getElementById("sendMode").value,
    perm_mode: document.getElementById("permMode").value,
    target_conv_id: document.getElementById("viewConv").value
  }});
  document.getElementById("sendMsg").textContent = "送信中...";
  try {{
    const r = await fetch("/api/chat/send", {{ method: "POST", body }});
    const d = await r.json();
    if (r.ok && d.ok) {{
      inp.value = "";
      lastSubmittedJobId = d.job_id || "";
      document.getElementById("sendMsg").textContent = "受付完了（応答を待機中）";
      refreshState(true);
    }} else {{
      document.getElementById("sendMsg").textContent = d.error || "送信に失敗しました";
    }}
  }} catch (e) {{
    document.getElementById("sendMsg").textContent = "通信エラー: " + e;
  }}
  return false;
}}

async function cancelJob() {{
  const body = new URLSearchParams({{ csrf_token: CSRF }});
  await fetch("/api/chat/cancel", {{ method: "POST", body }});
  refreshState(false);
}}

async function resetMobile() {{
  const body = new URLSearchParams({{ csrf_token: CSRF }});
  await fetch("/api/chat/reset", {{ method: "POST", body }});
  lastSubmittedJobId = "";
  document.getElementById("sendMsg").textContent = "次回送信時に最新デスクトップ文脈を自動再同期します";
  refreshState(false);
}}

try {{
  const savedPin = sessionStorage.getItem("cbot_chat_pin");
  if (savedPin) document.getElementById("chatPin").value = savedPin;
}} catch (e) {{}}
document.getElementById("viewConv").addEventListener("change", () => {{ lastSubmittedJobId = ""; refreshState(true); }});
refreshState(true);
setInterval(() => refreshState(false), 3000);
</script>
</body>
</html>"""
    return page.encode("utf-8")
