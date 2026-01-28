import os, json, re
from typing import List, Dict, Tuple, Optional

import pandas as pd
import gradio as gr

LOG_FILE = os.getenv("LOG_FILE", "/app/data/transcripts.jsonl")

REFRESH_SEC = float(os.getenv("REFRESH_SEC", "1.0"))
MAX_ROWS_TABLE = int(os.getenv("MAX_ROWS_TABLE", "250"))
CONVO_PREVIEW_ROWS = int(os.getenv("CONVO_PREVIEW_ROWS", "30"))
LLM_PREVIEW_ROWS = int(os.getenv("LLM_PREVIEW_ROWS", "120"))
MAX_CALLS_IN_DROPDOWN = int(os.getenv("MAX_CALLS_IN_DROPDOWN", "30"))

TECH_INFO_MD = """
### Tech overview
- **Audio input**: WebSocket stream with Twilio, supports **μ-law (G.711)** or **PCM16**, mono, **8 kHz**.
- **Server & exposure**: **WebSockets** server + **ngrok** tunnel for public access
- **Speech-to-text (ASR)**: **Whisper (large)** via **FastAPI + Uvicorn** microservice
- **Language model (LLM)**: configured model for **Correction** and **Intent** extraction
- **Audio Emotion Classification**: chunk/cumulative emotion as chunks progress
- **Pipeline orchestration**: **Haystack** with prompt builders and JSON extractors
"""

INCLUDE_EVENTS = {
    "transcript_chunk",
    "transcript_full",
    "ngrok_ready",
    "server_starting",
    "ws_connected",
    "audio_journal_open",
    "audio_client_connected",
    "audio_client_start",
    "result_ready",
}

LLM_PROMPT_EVENTS = {"llm_corr_prompt", "llm_intent_prompt"}
LLM_REPLY_EVENTS = {"llm_corr_raw_reply", "llm_intent_raw_reply"}
LLM_ALL_EVENTS = LLM_PROMPT_EVENTS | LLM_REPLY_EVENTS


def _patch_gradio_client_schema_bool_bug() -> None:
    try:
        import gradio_client.utils as gcu  # type: ignore
    except Exception:
        return

    if getattr(gcu, "__patched_schema_bool__", False):
        return

    orig_get_type = getattr(gcu, "get_type", None)
    orig_inner = getattr(gcu, "_json_schema_to_python_type", None)
    if not callable(orig_get_type) or not callable(orig_inner):
        return

    def get_type_patched(schema):  # noqa: ANN001
        if schema is True:
            return "any"
        if schema is False:
            return "never"
        if not isinstance(schema, dict):
            return "any"
        return orig_get_type(schema)

    def inner_patched(schema, defs=None):  # noqa: ANN001
        if schema is True:
            return "any"
        if schema is False:
            return "never"
        if not isinstance(schema, dict):
            return "any"

        ap = schema.get("additionalProperties", None)
        if isinstance(ap, bool):
            schema = dict(schema)
            schema["additionalProperties"] = {} if ap else {"type": "null"}

        return orig_inner(schema, defs)

    gcu.get_type = get_type_patched  # type: ignore
    gcu._json_schema_to_python_type = inner_patched  # type: ignore
    gcu.__patched_schema_bool__ = True  # type: ignore


_patch_gradio_client_schema_bool_bug()


def _read_jsonl(path: str) -> List[Dict]:
    if not os.path.exists(path):
        return []
    out: List[Dict] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        return []
    return out


def _read_jsonl_for_events(path: str, allow: set[str]) -> List[Dict]:
    return [r for r in _read_jsonl(path) if (r.get("event") or "") in allow]


def _safe_read_dashboard_rows(path: str) -> List[Dict]:
    return [r for r in _read_jsonl(path) if (r.get("event") or "") in INCLUDE_EVENTS]


def _read_latency_jsonl(path: str) -> List[Dict]:
    rows = _read_jsonl(path)
    out: List[Dict] = []
    for r in rows:
        ev = str(r.get("event") or "")
        if ev == "latency" or ev.startswith("latency_"):
            out.append(r)
    return out


def _tz(series):
    return pd.to_datetime(series, unit="s", utc=True, errors="coerce").dt.tz_convert("Europe/Athens")


def _fmt_mmssxx(s: float) -> str:
    m = int(s // 60)
    secs = s - 60 * m
    return f"{m:02d}:{secs:05.2f}"


def _format_time(s: float) -> str:
    return _fmt_mmssxx(float(s or 0.0))


def _norm_sid(x) -> str:
    return str(x).strip() if x is not None else ""


def _row_call_sid(r: Dict) -> str:
    return _norm_sid(r.get("callSid") or r.get("callSID") or r.get("call_id") or "")


def _row_account_sid(r: Dict) -> str:
    return _norm_sid(r.get("accountSid") or r.get("accountSID") or r.get("account_id") or "")


def _row_stream_sid(r: Dict) -> str:
    return _norm_sid(r.get("streamSid") or r.get("streamSID") or r.get("stream_id") or "")


def _filter_by_call(rows: List[Dict], call_sid: str) -> List[Dict]:
    if not call_sid or call_sid == "ALL":
        return rows
    return [r for r in rows if _row_call_sid(r) == call_sid]


def _build_call_index(rows: List[Dict]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=["callSid", "accountSid", "streamSid", "first_ts", "last_ts", "tracks", "count"])

    buckets: Dict[str, Dict] = {}
    for r in rows:
        c = _row_call_sid(r)
        if not c:
            continue

        ts = r.get("ts")
        try:
            tsf = float(ts) if ts is not None else None
        except Exception:
            tsf = None

        b = buckets.setdefault(
            c,
            {
                "callSid": c,
                "accountSid": "",
                "streamSid": "",
                "first_ts": None,
                "last_ts": None,
                "tracks": set(),
                "count": 0,
            },
        )

        a = _row_account_sid(r)
        s = _row_stream_sid(r)
        if a and not b["accountSid"]:
            b["accountSid"] = a
        if s and not b["streamSid"]:
            b["streamSid"] = s

        tr = (r.get("track") or "")
        if tr:
            b["tracks"].add(str(tr))

        if tsf is not None:
            if b["first_ts"] is None or tsf < b["first_ts"]:
                b["first_ts"] = tsf
            if b["last_ts"] is None or tsf > b["last_ts"]:
                b["last_ts"] = tsf

        b["count"] += 1

    norm = []
    for b in buckets.values():
        norm.append(
            {
                "callSid": b["callSid"],
                "accountSid": b["accountSid"],
                "streamSid": b["streamSid"],
                "first_ts": b["first_ts"] if b["first_ts"] is not None else 0.0,
                "last_ts": b["last_ts"] if b["last_ts"] is not None else 0.0,
                "tracks": ", ".join(sorted(b["tracks"])) if b["tracks"] else "",
                "count": int(b["count"]),
            }
        )

    df = pd.DataFrame(norm)
    if df.empty:
        return df

    df = df.sort_values("last_ts", ascending=False)
    ts_first = _tz(df["first_ts"])
    ts_last = _tz(df["last_ts"])
    df["first_seen"] = ts_first.dt.strftime("%Y-%m-%d %H:%M:%S %Z")
    df["last_seen"] = ts_last.dt.strftime("%Y-%m-%d %H:%M:%S %Z")
    return df


def _call_dropdown_choices(rows: List[Dict]) -> List[Tuple[str, str]]:
    df = _build_call_index(rows)
    if df.empty:
        return [("All calls", "ALL")]

    df = df.head(MAX_CALLS_IN_DROPDOWN)
    choices: List[Tuple[str, str]] = [("All calls", "ALL")]
    for _, r in df.iterrows():
        cs = str(r["callSid"])
        lab = f"{cs} · last {r.get('last_seen','')} · tracks {r.get('tracks','')}"
        choices.append((lab, cs))
    return choices


_LINE_RX_CACHE: Dict[str, re.Pattern] = {}


def _extract_corrected_from_correction_block(correction_block: str, start_sec: float, end_sec: float) -> str:
    if not correction_block:
        return ""
    s = _fmt_mmssxx(float(start_sec or 0.0))
    e = _fmt_mmssxx(float(end_sec or start_sec or 0.0))
    key = f"{s}-{e}"
    rx = _LINE_RX_CACHE.get(key)
    if rx is None:
        rx = re.compile(rf"^\[{re.escape(s)}[–-]{re.escape(e)}\]\s*[^:]+:\s*(.*)$", re.MULTILINE)
        _LINE_RX_CACHE[key] = rx
    m = rx.search(correction_block)
    return m.group(1).strip() if m else ""


def _best_corrected_text_for_row(r: Dict) -> str:
    ev = r.get("event") or ""
    s = float(r.get("start_sec") or 0.0)
    e = float(r.get("end_sec") or s)

    if ev == "transcript_chunk":
        cl = (r.get("corrected_line") or "").strip()
        if cl:
            return cl

    corr_block = r.get("correction") or ""
    if corr_block:
        t = _extract_corrected_from_correction_block(corr_block, s, e)
        if t:
            return t

    return (r.get("chunk_text") or r.get("text") or "").strip()


def _format_table(rows: List[Dict], track_filter: Optional[str]) -> pd.DataFrame:
    cols = [
        "ts",
        "event",
        "track",
        "speaker",
        "start_sec",
        "end_sec",
        "chunk_text",
        "text",
        "corrected_line",
        "correction",
        "full_text",
        "intent",
        "intent_label",
        "caller_intent",
        "callee_intent",
        "caller_label",
        "callee_label",
        "emotion_label",
        "emotion_score",
        "accountSid",
        "callSid",
        "streamSid",
    ]

    norm = []
    for r in rows:
        base = {k: r.get(k) for k in cols}

        if not (base.get("corrected_line") or "").strip():
            s = float(r.get("start_sec") or 0.0)
            e = float(r.get("end_sec") or s)
            corr_block = r.get("correction") or ""
            extracted = _extract_corrected_from_correction_block(corr_block, s, e) if corr_block else ""
            spk = (r.get("speaker") or r.get("track") or "speaker").strip()
            if extracted:
                base["corrected_line"] = f"[{_fmt_mmssxx(s)}–{_fmt_mmssxx(e)}] {spk}: {extracted}"
            else:
                raw = (r.get("chunk_text") or r.get("text") or "").strip()
                if raw:
                    base["corrected_line"] = f"[{_fmt_mmssxx(s)}–{_fmt_mmssxx(e)}] {spk}: {raw}"

        try:
            s_val = float(r.get("start_sec") or 0.0)
            e_val = float(r.get("end_sec") or s_val)
        except Exception:
            s_val, e_val = 0.0, 0.0

        start_mmss = _fmt_mmssxx(s_val)
        end_mmss = _fmt_mmssxx(e_val)
        spk = (r.get("speaker") or r.get("track") or "").strip()

        best = _best_corrected_text_for_row(r)
        if best.startswith("[") and "]" in best and ":" in best:
            window_line = best
        else:
            window_line = f"[{start_mmss}–{end_mmss}] {spk}: {best}".strip(": ")

        base["start_mmss"] = start_mmss
        base["end_mmss"] = end_mmss
        base["window_line"] = window_line

        norm.append(base)

    df = pd.DataFrame(norm)

    df["chunk"] = ""
    if "chunk_text" in df.columns:
        df["chunk"] = df["chunk_text"].fillna("")
    if "text" in df.columns:
        df.loc[df["chunk"] == "", "chunk"] = df["text"].fillna("")
    drop_cols = [c for c in ["chunk_text", "text"] if c in df.columns]
    if drop_cols:
        df = df.drop(columns=drop_cols)

    for c in ("correction", "full_text", "corrected_line", "window_line", "start_mmss", "end_mmss"):
        if c not in df.columns:
            df[c] = ""
        df[c] = df[c].fillna("")

    if "ts" in df.columns:
        ts = _tz(df["ts"])
        df["ts_readable"] = ts.dt.strftime("%Y-%m-%d %H:%M:%S %Z")
        df = df.drop(columns=["ts"])

    if track_filter and track_filter.lower() in {"inbound", "outbound"} and "track" in df.columns:
        df = df[df["track"].astype(str).str.lower() == track_filter.lower()]

    preferred = [
        "ts_readable",
        "event",
        "callSid",
        "streamSid",
        "track",
        "speaker",
        "start_mmss",
        "end_mmss",
        "start_sec",
        "end_sec",
        "window_line",
        "corrected_line",
        "chunk",
        "intent",
        "intent_label",
        "caller_intent",
        "caller_label",
        "callee_intent",
        "callee_label",
        "emotion_label",
        "emotion_score",
        "accountSid",
    ]
    df = df[[c for c in preferred if c in df.columns] + [c for c in df.columns if c not in preferred]]

    if len(df) > MAX_ROWS_TABLE:
        df = df.tail(MAX_ROWS_TABLE)

    return df.fillna("")


def _conversation_preview(rows: List[Dict], n: int = CONVO_PREVIEW_ROWS, track_filter: Optional[str] = None) -> str:
    utter = []
    for r in rows:
        if r.get("event") not in {"transcript_chunk", "result_ready"}:
            continue

        tr = (r.get("track") or "").lower()
        if track_filter and track_filter.lower() in {"inbound", "outbound"} and tr != track_filter.lower():
            continue

        s = float(r.get("start_sec") or 0.0)
        spk = (r.get("speaker") or r.get("track") or "speaker").strip()
        txt = _best_corrected_text_for_row(r).strip()

        if txt.startswith("[") and "]" in txt and ":" in txt:
            try:
                txt = txt.split(":", 1)[1].strip()
            except Exception:
                pass

        if not txt or txt.strip().lower() in {"no audio", "silence"}:
            continue

        lab = (r.get("intent_label") or "").strip()
        if not lab:
            if tr == "inbound":
                lab = (r.get("caller_label") or "").strip()
            elif tr == "outbound":
                lab = (r.get("callee_label") or "").strip()

        utter.append((s, spk, txt, lab))

    utter = sorted(utter, key=lambda x: x[0])
    if len(utter) > n:
        utter = utter[-n:]

    lines = []
    prev = None
    for s, spk, txt, lab in utter:
        key = (round(s, 2), spk, txt)
        if key == prev:
            continue
        prev = key
        tstr = _format_time(s)
        lines.append(f"{tstr} · {spk} · {lab} · {txt}" if lab else f"{tstr} · {spk} · {txt}")

    if not lines:
        return "_(no recent utterances)_"
    return "\n".join(f"- {ln}" for ln in lines)


def _latest_sids(rows: List[Dict]) -> Tuple[str, str, str]:
    account, call, stream = "", "", ""
    for r in reversed(rows):
        a = _row_account_sid(r)
        c = _row_call_sid(r)
        s = _row_stream_sid(r)
        if a and not account:
            account = a
        if c and not call:
            call = c
        if s and not stream:
            stream = s
        if account and call and stream:
            break
    return account, call, stream


def _latest_corrected_window_per_track(rows: List[Dict]) -> Tuple[str, str]:
    inbound_line = ""
    outbound_line = ""
    for r in reversed(rows):
        if r.get("event") not in {"result_ready", "transcript_chunk"}:
            continue
        tr = (r.get("track") or "").lower()
        s = float(r.get("start_sec") or 0.0)
        e = float(r.get("end_sec") or s)
        spk = (r.get("speaker") or r.get("track") or "").strip()

        best = _best_corrected_text_for_row(r).strip()
        if not best:
            continue

        display = (
            best
            if (best.startswith("[") and "]" in best and ":" in best)
            else f"[{_fmt_mmssxx(s)}–{_fmt_mmssxx(e)}] {spk}: {best}".strip(": ")
        )

        if tr == "inbound" and not inbound_line:
            inbound_line = display
        elif tr == "outbound" and not outbound_line:
            outbound_line = display
        if inbound_line and outbound_line:
            break
    return inbound_line, outbound_line


def _latest_intents_and_emotion(rows: List[Dict], track_filter: Optional[str]) -> Dict[str, str]:
    last_inbound_intent = ""
    last_inbound_label = ""
    last_outbound_intent = ""
    last_outbound_label = ""
    last_caller_intent = ""
    last_caller_label = ""
    last_callee_intent = ""
    last_callee_label = ""
    last_emotion_label = ""
    last_emotion_score = ""

    for r in reversed(rows):
        tr = (r.get("track") or "").lower()
        if track_filter and track_filter.lower() in {"inbound", "outbound"} and tr != track_filter.lower():
            continue

        if r.get("event") in {"transcript_chunk", "result_ready"}:
            if tr == "inbound":
                if not last_inbound_intent:
                    last_inbound_intent = (r.get("intent") or "").strip()
                if not last_inbound_label:
                    last_inbound_label = (r.get("intent_label") or "").strip()
            elif tr == "outbound":
                if not last_outbound_intent:
                    last_outbound_intent = (r.get("intent") or "").strip()
                if not last_outbound_label:
                    last_outbound_label = (r.get("intent_label") or "").strip()

            if not last_caller_intent:
                last_caller_intent = (r.get("caller_intent") or "").strip()
            if not last_caller_label:
                last_caller_label = (r.get("caller_label") or "").strip()
            if not last_callee_intent:
                last_callee_intent = (r.get("callee_intent") or "").strip()
            if not last_callee_label:
                last_callee_label = (r.get("callee_label") or "").strip()

        if (("emotion_label" in r) or ("emotion_score" in r)) and not last_emotion_label:
            last_emotion_label = (r.get("emotion_label") or "").strip()
            sc = r.get("emotion_score")
            last_emotion_score = (f"{float(sc):.3f}" if isinstance(sc, (int, float)) else "")

        if last_inbound_intent and last_outbound_intent and last_emotion_label:
            break

    return {
        "inbound_intent": last_inbound_intent,
        "inbound_label": last_inbound_label,
        "outbound_intent": last_outbound_intent,
        "outbound_label": last_outbound_label,
        "caller_intent": last_caller_intent,
        "caller_label": last_caller_label,
        "callee_intent": last_callee_intent,
        "callee_label": last_callee_label,
        "emotion_label": last_emotion_label,
        "emotion_score": last_emotion_score,
    }


def _has_llm_events(path: str) -> bool:
    return bool(_read_jsonl_for_events(path, LLM_ALL_EVENTS))


def _format_llm_table(path: str, track_filter: Optional[str], call_sid: str) -> pd.DataFrame:
    rows = _read_jsonl_for_events(path, LLM_ALL_EVENTS)
    if call_sid and call_sid != "ALL":
        rows = _filter_by_call(rows, call_sid)
    if not rows:
        return pd.DataFrame()

    norm = []
    for r in rows:
        ev = r.get("event") or ""
        kind = "prompt" if ev in LLM_PROMPT_EVENTS else "reply"
        model = "correction" if "corr" in ev else "intent"
        track = (r.get("track") or "")
        if track_filter and track_filter.lower() in {"inbound", "outbound"} and (track or "").lower() != track_filter.lower():
            continue

        ts = r.get("ts")
        speaker = r.get("speaker") or ""
        start_sec = r.get("start_sec")
        end_sec = r.get("end_sec")

        text_full = r.get("prompt") if kind == "prompt" else r.get("reply")
        text_prev = r.get("prompt_preview") if kind == "prompt" else r.get("preview")
        text_len = r.get("prompt_len") if kind == "prompt" else r.get("reply_len")

        norm.append(
            {
                "ts": ts,
                "callSid": _row_call_sid(r),
                "model": model,
                "kind": kind,
                "track": track,
                "speaker": speaker,
                "start_sec": start_sec,
                "end_sec": end_sec,
                "text_len": int(text_len or (len(text_full) if text_full else 0)),
                "preview": (text_prev or (text_full[:LLM_PREVIEW_ROWS] if text_full else "")),
                "text": text_full or "",
            }
        )

    if not norm:
        return pd.DataFrame()

    df = pd.DataFrame(norm)
    if "ts" in df.columns:
        ts = _tz(df["ts"])
        df["ts_readable"] = ts.dt.strftime("%Y-%m-%d %H:%M:%S %Z")
        df = df.drop(columns=["ts"])

    df = df.sort_values("ts_readable", ascending=False)

    cols = ["ts_readable", "callSid", "model", "kind", "track", "speaker", "start_sec", "end_sec", "text_len", "preview", "text"]
    df = df[[c for c in cols if c in df.columns] + [c for c in df.columns if c not in cols]]

    if len(df) > 200:
        df = df.head(200)
    return df.fillna("")


def _latest_llm_texts(path: str, call_sid: str) -> Tuple[str, str, str, str]:
    corr_prompt = corr_reply = intent_prompt = intent_reply = ""
    rows = _read_jsonl_for_events(path, LLM_ALL_EVENTS)
    if call_sid and call_sid != "ALL":
        rows = _filter_by_call(rows, call_sid)

    for r in reversed(rows):
        ev = r.get("event") or ""
        if not corr_prompt and ev == "llm_corr_prompt":
            corr_prompt = r.get("prompt") or r.get("prompt_preview") or ""
        if not corr_reply and ev == "llm_corr_raw_reply":
            corr_reply = r.get("reply") or r.get("preview") or ""
        if not intent_prompt and ev == "llm_intent_prompt":
            intent_prompt = r.get("prompt") or r.get("prompt_preview") or ""
        if not intent_reply and ev == "llm_intent_raw_reply":
            intent_reply = r.get("reply") or r.get("preview") or ""
        if corr_prompt and corr_reply and intent_prompt and intent_reply:
            break
    return corr_prompt, corr_reply, intent_prompt, intent_reply


_PHASE_RULES: List[Tuple[str, str]] = [
    (r"^(media|latency_media|decode_frame|emit_chunks)", "ingest/frame"),
    (r"^whisper_(resample|bandpass|normalize|vad|tokenize)", "whisper/pre"),
    (r"^whisper_(generate|attempt|decode|tx|rx|metrics)$", "whisper/decode"),
    (r"^(guard_|hallucination|merge_|llm_guard|detect\.)", "guard"),
    (r"^(llm_corr|corr_prompt|extract_corr|pick_corr)", "llm/correction"),
    (r"^(llm_intent|intent_prompt|extract_intent|pick_int|intent_vars)", "llm/intent"),
    (r"^(emotion_|latency_emotion|emotion\.)", "emotion"),
    (r"^(asr_http|emotion_http|result_forward|asr_only|forward_http)", "network"),
    (r".*", "other"),
]
_PHASE_RES = [(re.compile(p, re.IGNORECASE), lab) for p, lab in _PHASE_RULES]


def _classify_phase(step: str) -> str:
    s = step or ""
    for rx, lab in _PHASE_RES:
        if rx.search(s):
            return lab
    return "other"


def _extract_duration_ms(obj: Dict) -> Optional[float]:
    for k in ("ms", "duration_ms", "elapsed_ms", "took_ms"):
        v = obj.get(k)
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, str):
            try:
                return float(v)
            except Exception:
                pass
    return None


def _format_latency_tables(rows_latency: List[Dict], track_filter: Optional[str]):
    if not rows_latency:
        empty = pd.DataFrame()
        return empty, empty, empty, empty

    norm = []
    for r in rows_latency:
        ev = str(r.get("event") or "")
        tr = (r.get("track") or "")
        dur = _extract_duration_ms(r)
        ts = r.get("ts")
        step = str(r.get("step") or "")
        if dur is None:
            for kk, vv in r.items():
                if isinstance(vv, (int, float)) and kk.endswith("_ms"):
                    dur = float(vv)
                    break
        if dur is None:
            continue
        phase = _classify_phase(step if step else ev)
        norm.append({"ts": ts, "callSid": _row_call_sid(r), "event": ev, "step": step or ev, "phase": phase, "track": tr, "ms": float(dur)})

    if not norm:
        empty = pd.DataFrame()
        return empty, empty, empty, empty

    df = pd.DataFrame(norm)
    if track_filter and track_filter.lower() in {"inbound", "outbound"}:
        df = df[df["track"].astype(str).str.lower() == track_filter.lower()]

    recent = df.copy()
    if "ts" in recent.columns:
        ts = _tz(recent["ts"])
        recent["ts_readable"] = ts.dt.strftime("%Y-%m-%d %H:%M:%S %Z")
        recent = recent.drop(columns=["ts"])
    recent = recent.sort_values(by="ts_readable" if "ts_readable" in recent.columns else "ms", ascending=False)
    if len(recent) > 300:
        recent = recent.head(300)

    offenders = df.copy()
    if "ts" in offenders.columns:
        ts = _tz(offenders["ts"])
        offenders["ts_readable"] = ts.dt.strftime("%Y-%m-%d %H:%M:%S %Z")
        offenders = offenders.drop(columns=["ts"])
    offenders = offenders.sort_values(by="ms", ascending=False)
    if len(offenders) > 100:
        offenders = offenders.head(100)

    grp_phase = df.groupby(["phase", "track"])["ms"] if df["track"].fillna("").astype(str).str.len().sum() > 0 else df.groupby(["phase"])["ms"]
    phase_summary = grp_phase.agg(
        count="count",
        mean_ms="mean",
        p50_ms=lambda s: s.quantile(0.50),
        p95_ms=lambda s: s.quantile(0.95),
        max_ms="max",
    ).reset_index().sort_values(["phase", "max_ms"], ascending=[True, False])

    grp_step = df.groupby(["step", "track"])["ms"] if df["track"].fillna("").astype(str).str.len().sum() > 0 else df.groupby(["step"])["ms"]
    step_summary = grp_step.agg(
        count="count",
        mean_ms="mean",
        p50_ms=lambda s: s.quantile(0.50),
        p95_ms=lambda s: s.quantile(0.95),
        max_ms="max",
    ).reset_index().sort_values(["step", "max_ms"], ascending=[True, False])

    for frame in (phase_summary, step_summary, recent, offenders):
        for c in ("mean_ms", "p50_ms", "p95_ms", "max_ms", "ms"):
            if c in frame.columns:
                frame[c] = frame[c].map(lambda x: round(float(x), 2))

    return phase_summary, step_summary, recent, offenders


def calls_snapshot() -> Tuple[List[Tuple[str, str]], str]:
    rows = _safe_read_dashboard_rows(LOG_FILE)
    choices = _call_dropdown_choices(rows)
    return choices, "ALL"


def snapshot(call_sid: str, track_filter: str = "all"):
    all_rows = _safe_read_dashboard_rows(LOG_FILE)
    rows = _filter_by_call(all_rows, call_sid)

    if rows:
        account_sid, call_sid_latest, stream_sid = _latest_sids(rows)
    else:
        account_sid, call_sid_latest, stream_sid = _latest_sids(all_rows)

    inbound_window, outbound_window = _latest_corrected_window_per_track(rows)

    fields = _latest_intents_and_emotion(rows, None if track_filter == "all" else track_filter)
    table_df = _format_table(rows, None if track_filter == "all" else track_filter)
    convo_md = _conversation_preview(rows, CONVO_PREVIEW_ROWS, None if track_filter == "all" else track_filter)

    inbound_intent = fields["inbound_intent"] or fields["caller_intent"]
    inbound_label = fields["inbound_label"] or fields["caller_label"]
    outbound_intent = fields["outbound_intent"] or fields["callee_intent"]
    outbound_label = fields["outbound_label"] or fields["callee_label"]

    return (
        account_sid,
        call_sid_latest or call_sid,
        stream_sid,
        inbound_window,
        outbound_window,
        inbound_intent,
        inbound_label,
        outbound_intent,
        outbound_label,
        fields["emotion_label"],
        fields["emotion_score"],
        convo_md,
        table_df,
    )


def latency_snapshot(call_sid: str, track_filter: str = "all"):
    rows = _read_latency_jsonl(LOG_FILE)
    if call_sid and call_sid != "ALL":
        rows = _filter_by_call(rows, call_sid)
    return _format_latency_tables(rows, None if track_filter == "all" else track_filter)


def llm_debug_snapshot(call_sid: str, track_filter: str = "all"):
    df = _format_llm_table(LOG_FILE, None if track_filter == "all" else track_filter, call_sid)
    corr_prompt, corr_reply, intent_prompt, intent_reply = _latest_llm_texts(LOG_FILE, call_sid)
    return df, corr_prompt, corr_reply, intent_prompt, intent_reply


def export_csv(call_sid: str, track_filter: str = "all") -> str:
    rows = _filter_by_call(_safe_read_dashboard_rows(LOG_FILE), call_sid)
    df = _format_table(rows, None if track_filter == "all" else track_filter)
    out = "transcripts_export.csv"
    df.to_csv(out, index=False, encoding="utf-8-sig")
    return out


def export_latency_csv(call_sid: str, track_filter: str = "all") -> List[str]:
    rows = _read_latency_jsonl(LOG_FILE)
    if call_sid and call_sid != "ALL":
        rows = _filter_by_call(rows, call_sid)
    phase_df, step_df, recent_df, offenders_df = _format_latency_tables(rows, None if track_filter == "all" else track_filter)

    paths = []
    if not phase_df.empty:
        p1 = "latency_phase_summary.csv"
        phase_df.to_csv(p1, index=False, encoding="utf-8-sig")
        paths.append(p1)
    if not step_df.empty:
        p2 = "latency_step_summary.csv"
        step_df.to_csv(p2, index=False, encoding="utf-8-sig")
        paths.append(p2)
    if not recent_df.empty:
        p3 = "latency_samples.csv"
        recent_df.to_csv(p3, index=False, encoding="utf-8-sig")
        paths.append(p3)
    if not offenders_df.empty:
        p4 = "latency_top_offenders.csv"
        offenders_df.to_csv(p4, index=False, encoding="utf-8-sig")
        paths.append(p4)
    return paths or ["latency_empty.txt"]


def export_llm_csv(call_sid: str, track_filter: str = "all") -> str:
    df = _format_llm_table(LOG_FILE, None if track_filter == "all" else track_filter, call_sid)
    out = "llm_io_export.csv"
    if not df.empty:
        df.to_csv(out, index=False, encoding="utf-8-sig")
    else:
        with open(out, "w", encoding="utf-8") as f:
            f.write("no LLM I/O captured\n")
    return out


SHOW_LLM_TAB = _has_llm_events(LOG_FILE)

with gr.Blocks(
    title="Live Transcript Dashboard",
    css="""
.contain * textarea {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono","Courier New", monospace;
}
""",
) as demo:
    gr.Markdown("# 🎧 Live Transcript, Intent & Emotion")

    with gr.Accordion("Tech info", open=False):
        gr.Markdown(TECH_INFO_MD)

    with gr.Row():
        call_dd = gr.Dropdown(label="Call selection", choices=[("All calls", "ALL")], value="ALL", interactive=True)
        track_dd = gr.Dropdown(
            label="Track filter",
            choices=[("All tracks", "all"), ("Inbound", "inbound"), ("Outbound", "outbound")],
            value="all",
            interactive=True,
        )
        refresh_btn = gr.Button("Refresh now", variant="secondary")

    with gr.Row():
        account_box = gr.Textbox(label="Account SID", value="", interactive=False)
        call_box = gr.Textbox(label="Call SID", value="", interactive=False)
        stream_box = gr.Textbox(label="Stream SID", value="", interactive=False)

    with gr.Row():
        emo_label_box = gr.Textbox(label="Latest emotion label", value="", interactive=False)
        emo_score_box = gr.Textbox(label="Latest emotion score", value="", interactive=False)

    with gr.Row():
        inbound_intent_box = gr.Textbox(label="Inbound intent", value="", interactive=False)
        inbound_label_box = gr.Textbox(label="Inbound intent label", value="", interactive=False)

    with gr.Row():
        outbound_intent_box = gr.Textbox(label="Outbound intent", value="", interactive=False)
        outbound_label_box = gr.Textbox(label="Outbound intent label", value="", interactive=False)

    with gr.Accordion("Latest per-track windows", open=True):
        with gr.Row():
            inbound_window_box = gr.Textbox(label="Inbound latest window", lines=2, interactive=False)
            outbound_window_box = gr.Textbox(label="Outbound latest window", lines=2, interactive=False)

    gr.Markdown("### Conversation (recent)")
    convo_md = gr.Markdown()

    gr.Markdown("### Event table")
    table = gr.Dataframe(value=pd.DataFrame(), interactive=False, wrap=True)

    with gr.Row():
        export_btn = gr.Button("Export table CSV", variant="primary")
        export_file = gr.File(label="Download")

    with gr.Tabs():
        with gr.Tab("Latency"):
            with gr.Row():
                export_lat_btn = gr.Button("Export latency CSVs", variant="secondary")
                export_lat_files = gr.Files(label="Download latency CSVs")

            gr.Markdown("**Latency by phase**")
            phase_df = gr.Dataframe(value=pd.DataFrame(), interactive=False, wrap=True)

            gr.Markdown("**Latency by step**")
            step_df = gr.Dataframe(value=pd.DataFrame(), interactive=False, wrap=True)

            gr.Markdown("**Recent latency samples**")
            recent_df = gr.Dataframe(value=pd.DataFrame(), interactive=False, wrap=True)

            gr.Markdown("**Top offenders**")
            offenders_df = gr.Dataframe(value=pd.DataFrame(), interactive=False, wrap=True)

        if SHOW_LLM_TAB:
            with gr.Tab("LLM Debug"):
                llm_df = gr.Dataframe(value=pd.DataFrame(), interactive=False, wrap=True)

                with gr.Accordion("Latest correction prompt/reply", open=False):
                    corr_prompt_box = gr.Textbox(label="Correction prompt", lines=10, interactive=False)
                    corr_reply_box = gr.Textbox(label="Correction raw reply", lines=10, interactive=False)

                with gr.Accordion("Latest intent prompt/reply", open=False):
                    intent_prompt_box = gr.Textbox(label="Intent prompt", lines=10, interactive=False)
                    intent_reply_box = gr.Textbox(label="Intent raw reply", lines=10, interactive=False)
        else:
            llm_df = gr.Dataframe(visible=False)
            corr_prompt_box = gr.Textbox(visible=False)
            corr_reply_box = gr.Textbox(visible=False)
            intent_prompt_box = gr.Textbox(visible=False)
            intent_reply_box = gr.Textbox(visible=False)

    def _calls_dd_update(current_value: str):
        choices, default_val = calls_snapshot()
        valid_values = {v for _, v in choices}
        selected = current_value if current_value in valid_values else default_val
        return gr.update(choices=choices, value=selected)

    main_outputs = [
        account_box,
        call_box,
        stream_box,
        inbound_window_box,
        outbound_window_box,
        inbound_intent_box,
        inbound_label_box,
        outbound_intent_box,
        outbound_label_box,
        emo_label_box,
        emo_score_box,
        convo_md,
        table,
    ]

    demo.load(fn=lambda: _calls_dd_update("ALL"), inputs=[], outputs=[call_dd], queue=False)
    demo.load(fn=snapshot, inputs=[call_dd, track_dd], outputs=main_outputs, queue=False)
    demo.load(fn=latency_snapshot, inputs=[call_dd, track_dd], outputs=[phase_df, step_df, recent_df, offenders_df], queue=False)
    if SHOW_LLM_TAB:
        demo.load(
            fn=llm_debug_snapshot,
            inputs=[call_dd, track_dd],
            outputs=[llm_df, corr_prompt_box, corr_reply_box, intent_prompt_box, intent_reply_box],
            queue=False,
        )

    call_dd.change(fn=snapshot, inputs=[call_dd, track_dd], outputs=main_outputs, queue=False).then(
        fn=latency_snapshot, inputs=[call_dd, track_dd], outputs=[phase_df, step_df, recent_df, offenders_df], queue=False
    )
    track_dd.change(fn=snapshot, inputs=[call_dd, track_dd], outputs=main_outputs, queue=False).then(
        fn=latency_snapshot, inputs=[call_dd, track_dd], outputs=[phase_df, step_df, recent_df, offenders_df], queue=False
    )

    if SHOW_LLM_TAB:
        call_dd.change(
            fn=llm_debug_snapshot,
            inputs=[call_dd, track_dd],
            outputs=[llm_df, corr_prompt_box, corr_reply_box, intent_prompt_box, intent_reply_box],
            queue=False,
        )
        track_dd.change(
            fn=llm_debug_snapshot,
            inputs=[call_dd, track_dd],
            outputs=[llm_df, corr_prompt_box, corr_reply_box, intent_prompt_box, intent_reply_box],
            queue=False,
        )

    refresh_btn.click(fn=_calls_dd_update, inputs=[call_dd], outputs=[call_dd], queue=False).then(
        fn=snapshot, inputs=[call_dd, track_dd], outputs=main_outputs, queue=False
    ).then(
        fn=latency_snapshot, inputs=[call_dd, track_dd], outputs=[phase_df, step_df, recent_df, offenders_df], queue=False
    )
    if SHOW_LLM_TAB:
        refresh_btn.click(
            fn=llm_debug_snapshot,
            inputs=[call_dd, track_dd],
            outputs=[llm_df, corr_prompt_box, corr_reply_box, intent_prompt_box, intent_reply_box],
            queue=False,
        )

    def _tick(call_sid: str, track_filter: str):
        selected = call_sid or "ALL"
        main = snapshot(selected, track_filter)
        lat = latency_snapshot(selected, track_filter)
        if SHOW_LLM_TAB:
            llm = llm_debug_snapshot(selected, track_filter)
        else:
            llm = (pd.DataFrame(), "", "", "", "")
        return (*main, *lat, *llm)

    tick_outputs = main_outputs + [phase_df, step_df, recent_df, offenders_df] + [
        llm_df,
        corr_prompt_box,
        corr_reply_box,
        intent_prompt_box,
        intent_reply_box,
    ]

    timer = gr.Timer(value=REFRESH_SEC)
    timer.tick(fn=_tick, inputs=[call_dd, track_dd], outputs=tick_outputs, queue=True, concurrency_limit=1)

    export_btn.click(fn=export_csv, inputs=[call_dd, track_dd], outputs=[export_file], queue=False)
    export_lat_btn.click(fn=export_latency_csv, inputs=[call_dd, track_dd], outputs=[export_lat_files], queue=False)
    if SHOW_LLM_TAB:
        export_llm_btn = gr.Button("Export LLM I/O CSV", variant="secondary")
        export_llm_file = gr.File(label="Download LLM CSV")
        export_llm_btn.click(fn=export_llm_csv, inputs=[call_dd, track_dd], outputs=[export_llm_file], queue=False)


if __name__ == "__main__":
    demo.queue().launch(
        server_name=os.getenv("GRADIO_HOST", "0.0.0.0"),
        server_port=int(os.getenv("GRADIO_PORT", "7860")),
        share=False,
        show_api=False,
        max_threads=int(os.getenv("GRADIO_MAX_THREADS", "16")),
    )
