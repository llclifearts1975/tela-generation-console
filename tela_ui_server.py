#!/usr/bin/env python3
"""tela生成UI: 画像1枚+プロンプト+実行キー -> 進捗バー -> mp4 DL。
Windows PC常駐用。Python標準ライブラリのみ。既存ComfyUIには触れない
(キュー確認のGETのみ。生成中なら開始を断る)。
"""
import hashlib, hmac, json, math, os, re, secrets, shutil, subprocess, sys
import threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
import urllib.request

BASE = Path(__file__).resolve().parent
JOBS_DIR = BASE / "jobs"; JOBS_DIR.mkdir(exist_ok=True)
PROJECTS_DIR = BASE / "projects"; PROJECTS_DIR.mkdir(exist_ok=True)  # v38: 再起動でも消えない
# v62: 詳細設定（汎用マルチLoRAプリセット）。初期プリセットは空。
LORA_PRESETS_FILE = BASE / "lora_presets.json"
_lora_lock = threading.Lock()
_lora_compat_cache = {}

def _lora_compat(name, path=None):
    """ファイル名ヒント＋safetensorsヘッダのメタデータで対象を判定。
    戻り値: (compat, reason) compat=fl2va/ref2va/image/other/unknown。
    判定できないものは unknown（選択可能のまま）。"""
    low = name.lower()
    meta = ""
    if path is not None:
        try:
            st = path.stat()
            key = (str(path), st.st_size, int(st.st_mtime))
            if key in _lora_compat_cache:
                return _lora_compat_cache[key]
            with open(path, "rb") as f:
                head = f.read(8)
                if len(head) == 8:
                    n = int.from_bytes(head, "little")
                    if 0 < n <= 64 * 1024 * 1024:
                        hdr = json.loads(f.read(n).decode("utf-8", "replace"))
                        meta = json.dumps(hdr.get("__metadata__") or {},
                                          ensure_ascii=False).lower()
            result = _lora_compat_hint(low, meta)
            _lora_compat_cache[key] = result
            return result
        except Exception:
            pass
    return _lora_compat_hint(low, meta)

def _lora_compat_hint(low, meta):
    hay = low + " " + meta
    if "p-h3-image" in hay or "ph3-image" in hay:
        return "image", "画像用"
    if "ref2va" in hay or "ref2v" in hay:
        return "ref2va", "Ref2VA用"
    if "fl2va" in hay or "fl2v" in hay:
        return "fl2va", "FL2VA用"
    for tag in ("wan2", "wan_2", "ltx", "sdxl", "sd1.5", "sd15", "flux"):
        if tag in low:
            return "other", "他モデル用"
    return "unknown", "不明"

def list_lora_files():
    """models/loras 内の .safetensors 一覧（互換判定付き）。"""
    d = Path(MODELS) / "loras"
    out = []
    try:
        files = sorted(d.glob("*.safetensors"),
                       key=lambda x: x.name.casefold()) if d.is_dir() else []
    except OSError:
        files = []
    for f in files:
        compat, reason = _lora_compat(f.name, f)
        out.append({"name": f.name, "compat": compat, "reason": reason})
    return out

def clean_lora_entries(raw):
    """LoRA指定を正規化。ファイル名は loras 直下の .safetensors のみ許可。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except Exception:
            raw = []
    out = []
    for e in (raw or [])[:8]:
        if not isinstance(e, dict):
            continue
        name = str(e.get("file") or "").strip()
        if (not name.lower().endswith(".safetensors") or "/" in name
                or "\\" in name or ":" in name or name in (".", "..")):
            continue
        try:
            strength = float(e.get("strength", 1.0))
        except (TypeError, ValueError):
            strength = 1.0
        strength = round(max(-2.0, min(2.0, strength)), 2)
        out.append({"file": name, "strength": strength,
                    "enabled": bool(e.get("enabled", True))})
    return out

def load_lora_presets():
    try:
        data = json.loads(LORA_PRESETS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k)[:80]: clean_lora_entries(v)
                    for k, v in data.items()}
    except Exception:
        pass
    return {}

def save_lora_presets(presets):
    tmp = LORA_PRESETS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(presets, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    tmp.replace(LORA_PRESETS_FILE)
TELA_EXE = os.environ.get("TELA_EXE", r"D:\tela\bin\tela.exe")
MODELS = os.environ.get("TELA_MODELS", r"D:\ComfyUI_windows_portable\ComfyUI\models")

# v63: ffmpeg/ffprobe 自動探索。
# 優先順位: 環境変数 TELA_FFMPEG/TELA_FFPROBE → 従来の既定パス
# (D:\H3-Creator-Studio\bin) → PATH → 同梱候補 (telaフォルダ配下・
# スクリプト隣) → ComfyUI同梱 imageio-ffmpeg → 一般的な配置場所。
# 既定パスが無い環境 (配布先) でも初回エラーにならないようにする。
def _find_ff_tool(name):
    env = os.environ.get("TELA_" + name.upper())
    if env and Path(env).exists():
        return env
    exe = name + (".exe" if os.name == "nt" else "")
    tela_dir = Path(TELA_EXE).resolve().parent.parent  # D:\tela
    candidates = [
        Path(r"D:\H3-Creator-Studio\bin") / exe,
        tela_dir / "bin" / exe,
        tela_dir / "tools" / "ffmpeg" / "bin" / exe,
        tela_dir / "ffmpeg" / "bin" / exe,
        BASE / exe,
        BASE / "ffmpeg" / "bin" / exe,
        Path(r"C:\ffmpeg\bin") / exe,
        Path(r"C:\Program Files\ffmpeg\bin") / exe,
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / exe,
        Path(os.environ.get("USERPROFILE", "")) / "scoop" / "shims" / exe,
        Path(r"C:\ProgramData\chocolatey\bin") / exe,
    ]
    for c in candidates:
        try:
            if c.exists():
                return str(c)
        except Exception:
            pass
    found = shutil.which(name)
    if found:
        return found
    # ComfyUI portable 同梱の imageio-ffmpeg (ffmpegのみ、ffprobeは無い)
    if name == "ffmpeg":
        for root in (Path(r"D:\ComfyUI_windows_portable"),
                     Path(MODELS).resolve().parent.parent.parent
                     if MODELS else Path(".")):
            try:
                hits = sorted(root.glob(
                    "python_embeded/Lib/site-packages/imageio_ffmpeg/"
                    "binaries/ffmpeg*.exe"))
                if hits:
                    return str(hits[0])
            except Exception:
                pass
    return env or str(Path(r"D:\H3-Creator-Studio\bin") / exe)

FFMPEG = _find_ff_tool("ffmpeg")
FFPROBE = _find_ff_tool("ffprobe")
FFMPEG_OK = Path(FFMPEG).exists()
FFPROBE_OK = Path(FFPROBE).exists()
if not FFMPEG_OK:
    print("[Tela] ffmpeg が見つかりません。動画の結合・延長・QCに必要です。"
          "ffmpeg をインストールして PATH に入れるか、環境変数 "
          "TELA_FFMPEG に ffmpeg.exe のフルパスを設定してください "
          "(例: set TELA_FFMPEG=C:\\ffmpeg\\bin\\ffmpeg.exe)。", flush=True)
if not FFPROBE_OK:
    print("[Tela] ffprobe が見つかりません (ffmpegと同じフォルダに置くか "
          "環境変数 TELA_FFPROBE で指定してください)。尺・解像度の取得が"
          "一部省略されます。", flush=True)
BIND = os.environ.get("TELA_UI_BIND", "127.0.0.1")
PORT = int(os.environ.get("TELA_UI_PORT", "8766"))
APP_ID = "tela-generation-console"  # ランチャーが別アプリと区別するための識別子
ACTUAL_BIND = None  # 実際にバインドしたアドレス（起動時に確定）
ACTUAL_PORT = None  # 実際にバインドしたポート（起動時に確定）
MOCK = os.environ.get("TELA_UI_MOCK") == "1"
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_EXE = os.environ.get("OLLAMA_EXE", str(
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"))
OLLAMA_DEFAULT_MODEL = os.environ.get("OLLAMA_MODEL", "jaahas/qwen3.5-uncensored:9b")
# アップスケール: Real-CUGAN (nihui版 ncnn-vulkan, MIT) アニメ向け
REALCUGAN = os.environ.get("TELA_REALCUGAN",
    r"D:\tela\tools\realcugan\realcugan-ncnn-vulkan-20220728-windows\realcugan-ncnn-vulkan.exe")

# ===== v59: モデル自動ダウンロード + マルチGPU選択 =====
# 必要モデル7点（合計約66GB）。入手元は公式配布リポジトリのresolve直リンク。
# Comfy-Org/MiniMax-H3（MiniMax H3 Community License）と
# lightx2v/Minimax-h3-Turbo。ダウンロードは利用者の明示操作でのみ開始し、
# .partへレジューム保存→サイズ+SHA256検証→正式名へ置換する。
_HF = "https://huggingface.co/"
MODEL_FILES = [
    {"label": "FL2VA本体（通常/IN・OUT）",
     "rel": "diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors",
     "url": _HF + "Comfy-Org/MiniMax-H3/resolve/main/diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors",
     "size": 20970379616,
     "sha256": "e889202c41dafb67b10d67b97f0d8541508036a6090af23425a5c2615d03c47a"},
    {"label": "Ref2VA本体（人物強化/V2V）",
     "rel": "diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors",
     "url": _HF + "Comfy-Org/MiniMax-H3/resolve/main/diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors",
     "size": 20970379616,
     "sha256": "9255f52b6677845ad238f20dfaafa94727053694127ab7f255c048f0f9365779"},
    {"label": "テキストエンコーダー Qwen3-VL 32B",
     "rel": "text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
     "url": _HF + "Comfy-Org/MiniMax-H3/resolve/main/text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
     "size": 15687142551,
     "sha256": "35a88d51044231fe332301d7a62aa81e3f2cba62febeb446e2c1e3e0ef76f2c6"},
    {"label": "映像VAE",
     "rel": "vae/minimax_h3_video_vae_fp16.safetensors",
     "url": _HF + "Comfy-Org/MiniMax-H3/resolve/main/vae/minimax_h3_video_vae_fp16.safetensors",
     "size": 5207808496,
     "sha256": "7c1f131492e7eddacaac9069a61b81bdd39de5cc96561e677c5eab1cdce5e522"},
    {"label": "音声VAE",
     "rel": "vae/minimax_h3_audio_vae_fp32.safetensors",
     "url": _HF + "Comfy-Org/MiniMax-H3/resolve/main/vae/minimax_h3_audio_vae_fp32.safetensors",
     "size": 605254808,
     "sha256": "8e505d95dd1561d47abd43d4238fd40d9bb1ae9e147ed0a4cba778d76ae4db48"},
    {"label": "FL2V Turbo LoRA（8step）",
     "rel": "loras/minimax_h3_fl2v_turbo_8step_v1.0_768p_comfyui_bf16.safetensors",
     "url": _HF + "lightx2v/Minimax-h3-Turbo/resolve/main/minimax_h3_fl2v_turbo_8step_v1.0_768p_comfyui_bf16.safetensors",
     "size": 1956193000,
     "sha256": "08cfe946033af7d27719b964b6e0a0e50c32138daabbd6ce4137e23df6bf9980"},
    {"label": "Ref2V Turbo LoRA（4step）",
     "rel": "loras/minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors",
     "url": _HF + "Comfy-Org/MiniMax-H3/resolve/main/loras/minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors",
     "size": 1956193000,
     "sha256": "5b9ab5ade15d0775676d01a907268a69a1468dc6033b3b0d3ded5502f3ebb84c"},
]
_dl = {"running": False, "cancel": False, "file": None, "done_bytes": 0,
       "total_bytes": 0, "file_done": 0, "file_total": 0,
       "error": None, "finished": None, "speed_bps": 0}
_dl_lock = threading.Lock()
_mock_missing = {MODEL_FILES[1]["rel"], MODEL_FILES[5]["rel"]}
_mock_done = set()

def model_files_status():
    """必要モデルの有無（サイズ一致で判定。SHA検証はDL完了時のみ）。"""
    files, missing = [], 0
    for m in MODEL_FILES:
        if MOCK:
            ok = m["rel"] not in _mock_missing or m["rel"] in _mock_done
            have = m["size"] if ok else 0
        else:
            f = Path(MODELS) / m["rel"]
            have = f.stat().st_size if f.exists() else 0
            ok = have == m["size"]
        if not ok:
            missing += m["size"] - (have if have < m["size"] else 0)
        files.append({"label": m["label"], "rel": m["rel"],
                      "size": m["size"], "have": have, "ok": ok})
    with _dl_lock:
        dl = dict(_dl)
    return {"models_dir": MODELS, "files": files,
            "missing_bytes": missing, "all_ok": missing == 0,
            "download": dl}

def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

def _download_worker():
    try:
        todo = [m for m in MODEL_FILES
                if not next(f["ok"] for f in model_files_status()["files"]
                            if f["rel"] == m["rel"])]
        with _dl_lock:
            _dl.update(total_bytes=sum(m["size"] for m in todo),
                       done_bytes=0, error=None, finished=None)
        if not MOCK and todo:
            root = Path(MODELS); root.mkdir(parents=True, exist_ok=True)
            need = sum(m["size"] for m in todo)
            free = shutil.disk_usage(root).free
            if free < need:
                raise RuntimeError(
                    f"空き容量不足: 必要{need/1e9:.1f}GB / 空き{free/1e9:.1f}GB")
        for m in todo:
            with _dl_lock:
                if _dl["cancel"]:
                    raise RuntimeError("キャンセルされたにゃん")
                _dl.update(file=m["label"], file_done=0,
                           file_total=m["size"])
            if MOCK:
                for i in range(1, 11):
                    with _dl_lock:
                        if _dl["cancel"]:
                            raise RuntimeError("キャンセルされたにゃん")
                        _dl["file_done"] = m["size"] * i // 10
                        _dl["speed_bps"] = 800_000_000
                    time.sleep(0.15)
                _mock_done.add(m["rel"])
            else:
                dest = Path(MODELS) / m["rel"]
                dest.parent.mkdir(parents=True, exist_ok=True)
                part = Path(str(dest) + ".part")
                offset = part.stat().st_size if part.exists() else 0
                if offset >= m["size"]:
                    offset = 0; part.unlink(missing_ok=True)
                headers = {"User-Agent": "TelaGenerationConsole/1.0"}
                if offset:
                    headers["Range"] = f"bytes={offset}-"
                req = urllib.request.Request(m["url"], headers=headers)
                t0, got0 = time.time(), offset
                with urllib.request.urlopen(req, timeout=60) as r:
                    if offset and r.status != 206:
                        offset = 0  # レジューム不可なら最初から
                    mode = "ab" if offset else "wb"
                    done = offset
                    with open(part, mode) as f:
                        while True:
                            with _dl_lock:
                                if _dl["cancel"]:
                                    raise RuntimeError("キャンセルされたにゃん")
                            chunk = r.read(1024 * 1024)
                            if not chunk:
                                break
                            f.write(chunk); done += len(chunk)
                            with _dl_lock:
                                _dl["file_done"] = done
                                el = max(time.time() - t0, 0.1)
                                _dl["speed_bps"] = int((done - got0) / el)
                if part.stat().st_size != m["size"]:
                    raise RuntimeError(
                        f"{m['label']}: サイズ不一致 "
                        f"{part.stat().st_size} != {m['size']}")
                if _sha256_file(part) != m["sha256"]:
                    part.unlink(missing_ok=True)
                    raise RuntimeError(f"{m['label']}: SHA256不一致。再実行してにゃん")
                part.replace(dest)
            with _dl_lock:
                _dl["done_bytes"] += m["size"]
                _dl["file_done"] = m["size"]
        with _dl_lock:
            _dl.update(finished="done", file=None)
    except Exception as e:
        with _dl_lock:
            _dl.update(error=str(e), finished="error", file=None)
    finally:
        with _dl_lock:
            _dl["running"] = False; _dl["cancel"] = False

def start_model_download():
    with _dl_lock:
        if _dl["running"]:
            return False
        _dl.update(running=True, cancel=False, error=None, finished=None)
    threading.Thread(target=_download_worker, daemon=True).start()
    return True

def gpu_devices():
    """nvidia-smiで全GPU列挙。[{index,name,vram_total_gb,...}]。取れなければ空。"""
    if MOCK:
        return [{"index": 0, "name": "NVIDIA GeForce RTX 4070 Ti",
                 "vram_total_gb": 12.3},
                {"index": 1, "name": "NVIDIA GeForce RTX 3060",
                 "vram_total_gb": 12.0}]
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,name,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5).stdout.strip()
        devs = []
        for line in out.splitlines():
            f = [x.strip() for x in line.split(",")]
            devs.append({"index": int(f[0]), "name": f[1],
                         "vram_total_gb": round(float(f[2]) / 1024, 1)})
        return devs
    except Exception:
        return []

def clean_gpu_device(raw):
    """GPU選択を検証。未指定/不正/存在しない番号はNone（自動=0番相当）。"""
    try:
        idx = int(raw)
    except (TypeError, ValueError):
        return None
    if idx < 0 or idx > 15:
        return None
    devs = gpu_devices()
    if devs and idx not in [d["index"] for d in devs]:
        return None
    return idx

def load_key():
    k = os.environ.get("TELA_UI_KEY", "").strip()
    if k: return k
    f = BASE / "key.txt"
    if f.exists() and f.read_text().strip(): return f.read_text().strip()
    k = secrets.token_urlsafe(12)
    f.write_text(k)
    return k
KEY = load_key()
BOOT_ID = uuid.uuid4().hex  # 起動ごとに変わる。ブラウザ側の履歴クリア判定用

jobs = {}
queue_ids = []  # FIFO待ち行列（実行中は含まない）
MAX_QUEUE = 20
lock = threading.Lock()
queue_cond = threading.Condition(lock)
running = {"id": None}
running_procs = {}  # job_id -> Popen（生成中でも削除できるよう保持）
deleted_jobs = set()  # 削除済みジョブ（表示・メタ復活を防ぐ）
expanding = {"count": 0}  # Ollamaプロンプト変換中（他タブ分も含む）

def _save_meta(job):
    if job.get("id") in deleted_jobs:
        return
    try:
        d = JOBS_DIR / job["id"]; d.mkdir(exist_ok=True)
        meta = {k: job.get(k) for k in
                ("id", "status", "prompt", "size", "frames", "seed", "seconds",
                 "first_frame", "last_frame", "refs", "created", "error",
                 "mode", "guide_video", "char_descs", "keep_audio",
                 "voice_audio", "sfx_audio", "camera",
                 "save_dir", "upscale_scale", "upscale_src", "out_ext",
                 "saved_path", "log", "project_id", "user_prompt", "idea",
                 "storyboard", "ollama_model", "vram_budget", "dialogue", "gpu_device",
                 "qc_feedback", "extend_from", "chain_id", "chain_index",
                 "seam_qc", "concat_segments", "extend_info", "identity_chain",
                 "loras", "lora_preset", "smooth_derope", "derope_info",
                 "external_source", "elapsed", "started")}
        (d / "meta.json").write_text(json.dumps(meta, ensure_ascii=False),
                                     encoding="utf-8")
    except Exception:
        pass


def _job_deleted(job):
    return job.get("id") in deleted_jobs or job.get("cancel_requested")

def _kill_proc_tree(proc):
    """生成プロセスを止める（Windowsは子プロセスごと）。"""
    try:
        if proc is None or proc.poll() is not None:
            return
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, timeout=15)
        else:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass

# ===== v38: 絵コンテモード + プロジェクト保存レポート =====
# プロジェクトは jobs と違い再起動で消さない。同じ動画をまた作れるよう
# プロンプト/シネマ指定/IN・OUT/参照/絵コンテ画像/シード/秒数/モデル/
# 設定/生成結果を projects/<id>/ に保存し、report.md を出す。

def _sha256(data):
    return hashlib.sha256(data).hexdigest()

def _clean_cuts(raw):
    """絵コンテのカット列を検証して正規化する（最大12カット）。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return []
    if not isinstance(raw, list):
        return []
    cuts = []
    for c in raw[:12]:
        if not isinstance(c, dict):
            continue
        desc = str(c.get("desc", "")).strip()[:1000]
        line = str(c.get("dialogue") or c.get("line") or "").strip()[:500]
        dur = _clean_seconds(c.get("dur")) if c.get("dur") not in (None, "") else None
        if dur is not None and dur <= 0:
            dur = None
        dlg_start = (_clean_seconds(c.get("dialogue_start"))
                     if c.get("dialogue_start") not in (None, "") else None)
        if dlg_start is not None and dlg_start < 0:
            dlg_start = None
        cuts.append({"desc": desc, "line": line, "dur": dur,
                     "has_image": bool(c.get("has_image") or c.get("image")),
                     "image": c.get("image") if isinstance(c.get("image"), str) else None,
                     "speaker": str(c.get("speaker", "")).strip()[:80],
                     "voice": str(c.get("voice", "")).strip()[:160],
                     "dialogue": line,
                     "dialogue_start": dlg_start})
    return [c for c in cuts if c["desc"] or c["has_image"] or c["dialogue"]]

def storyboard_ranges(cuts, seconds):
    """各カットの開始-終了秒。dur指定があれば尊重し、残りを均等割りする。"""
    total = float(seconds) if seconds else 5.2
    fixed = sum(c["dur"] for c in cuts if c.get("dur"))
    free = [c for c in cuts if not c.get("dur")]
    each = max(0.5, (total - fixed) / len(free)) if free else 0
    ranges, t = [], 0.0
    for i, c in enumerate(cuts):
        d = c.get("dur") or each
        end = total if i == len(cuts) - 1 else min(total, t + d)
        ranges.append((round(t, 2), round(end, 2)))
        t = end
    return ranges

def storyboard_block(cuts, seconds, speaker_map=None, include_dialogue=True):
    """絵コンテ説明を時間区間付きの確定ブロックにする（説明文は原文保持）。
    各カットのセリフは公式形式でそのカットの行へ確定挿入する。"""
    if not cuts:
        return ""
    ranges = storyboard_ranges(cuts, seconds)
    if speaker_map is None:
        speaker_map = dialogue_speaker_map(cut_dialogue_lines(cuts, seconds))
    lines = ["STORYBOARD SEQUENCE (follow these cuts in exactly this order; "
             "each cut fills its whole time range; cut cleanly at each boundary):"]
    img_idx = 0
    for i, (c, (a, b)) in enumerate(zip(cuts, ranges), 1):
        img_note = ""
        if c.get("has_image"):
            img_idx += 1
            img_note = (f" [storyboard image {img_idx}: match this cut's "
                        "composition, subject, colors and lighting to that image]")
        desc = c["desc"] or "The character faces the camera and speaks."
        line = f"Cut {i} ({a:g}-{b:g}s): {desc}{img_note}"
        if include_dialogue and str(c.get("dialogue") or c.get("line") or "").strip():
            sent = dialogue_sentence(
                {"speaker": c.get("speaker"), "voice": c.get("voice"),
                 "text": c.get("dialogue") or c.get("line")}, speaker_map)
            off = c.get("dialogue_start")
            if off:
                sent = f"At {a + off:g}s, " + sent
            line = line.rstrip()
            if line and not line.endswith((".", "!", "?", "。", "！", "？")):
                line += "."
            line += " " + sent
        lines.append(line)
    lines.append("Keep the same character identity, outfit, props and world "
                 "across all cuts; only the framing/action changes per cut.")
    if include_dialogue and any(c.get("dialogue") or c.get("line") for c in cuts):
        lines.append("Speech rules: speak only the exact Japanese dialogue "
                     "lines written above, in their own cuts; cuts without a "
                     "dialogue line have no speech (sound effects / ambience only).")
    return "\n".join(lines)

def storyboard_prompt(cuts, seconds, camera, dialogue=None, sfx_audio=True):
    """Ollama無しでも使える、説明文・絵コンテ・シネマ指定からのプロンプト変換。
    セリフ（全体＋各カット）は公式形式で該当カットへ確定挿入する。"""
    block = storyboard_block(cuts, seconds, include_dialogue=False)
    text = ("One video built from the storyboard below. "
            "Graceful continuous motion within each cut.\n\n" + block)
    if camera and camera_terms(camera):
        text = apply_camera_directive(text, camera, seconds)
    combined = list(dialogue or []) + cut_dialogue_lines(cuts, seconds)
    if combined:
        text = apply_dialogue(text, combined, seconds, sfx_audio=sfx_audio,
                              storyboard_boundary=False)
    return text


# ===== v43: セリフ欄（公式形式の確定挿入。Ollamaへ本文を渡さない） =====

def _clean_dialogue(raw):
    """セリフ行列を検証して正規化する（最大12行）。
    各行: speaker（話者）/ voice（声の説明）/ start（開始秒・任意）/
    text（日本語セリフ・複数行可）。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    lines = []
    for d in raw[:12]:
        if not isinstance(d, dict):
            continue
        text = str(d.get("text", "")).strip()[:500]
        if not text:
            continue
        start = (_clean_seconds(d.get("start"))
                 if d.get("start") not in (None, "") else None)
        if start is not None and start < 0:
            start = None
        entry = {"speaker": str(d.get("speaker", "")).strip()[:80],
                 "voice": str(d.get("voice", "")).strip()[:160],
                 "start": start, "text": text}
        if d.get("cut"):
            entry["cut"] = d["cut"]
        lines.append(entry)
    return lines

def _dialogue_key(line):
    return (str(line.get("speaker", "")).strip().lower() or "main character")

def dialogue_speaker_map(lines):
    """話者の初出順に S1, S2, ... を割り振る（同一話者は同じID）。"""
    smap = {}
    for line in lines or []:
        k = _dialogue_key(line)
        if k not in smap:
            smap[k] = f"S{len(smap) + 1}"
    return smap

def dialogue_sentence(line, speaker_map=None):
    """公式形式: The {話者} with {声の説明} (S1) says: <d>[Japanese] セリフ</d>"""
    speaker = str(line.get("speaker", "")).strip().rstrip(".。") or "main character"
    speaker = re.sub(r"^(?i:the)\s+", "", speaker)
    voice = str(line.get("voice", "")).strip().rstrip(".。")
    if voice and "voice" not in voice.lower() and "声" not in voice:
        voice += " voice"
    sid = (speaker_map or {}).get(_dialogue_key(line), "S1")
    text = str(line.get("text", "")).strip()
    text = re.sub(r"</?d>", "", text)  # タグ破壊だけ防ぐ。本文は改変しない
    who = f"The {speaker}" + (f" with {voice}" if voice else "")
    return f"{who} ({sid}) says: <d>[Japanese] {text}</d>."

def cut_dialogue_lines(cuts, seconds):
    """絵コンテ各カットのセリフを、絶対開始秒付きのセリフ行へ変換する。"""
    if not cuts:
        return []
    ranges = storyboard_ranges(cuts, seconds)
    out = []
    for i, (c, (a, b)) in enumerate(zip(cuts, ranges), 1):
        if not str(c.get("dialogue") or c.get("line") or "").strip():
            continue
        off = c.get("dialogue_start") or 0
        out.append({"speaker": c.get("speaker", ""), "voice": c.get("voice", ""),
                    "start": round(min(max(a + off, a), max(a, b - 0.1)), 2),
                    "text": c.get("dialogue") or c.get("line") or "", "cut": i})
    return out

def strip_dialogue(text):
    """既存の <d> セリフ文を外す（再挿入の重複防止・Ollamaの創作セリフ除去）。"""
    out = re.sub(r"(?:At \d+(?:\.\d+)?s,\s*)?The [^\n<>]*?\(S\d+\) says:\s*"
                 r"<d>.*?</d>\s*\.?", "", text or "", flags=re.S)
    out = re.sub(r"[^\n<>]*?<d>.*?</d>\s*\.?", "", out, flags=re.S)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()

_DIALOGUE_BOUNDARIES = ("\noverall_soundscape:", "\nnon_diegetic_music:",
                        "\nCAMERA:", "\nCINEMA EXECUTION", "\nEFFECTS:",
                        "\nSTABILITY GUARD", "\nAUDIO:")

def _segment_spans(text, storyboard_boundary=True):
    """時間区間ヘッダ（0-3s: / Cut 1 (0-2.6s): / [0s-3s]）の範囲一覧。"""
    heads = []
    for m in re.finditer(r"(Cut \d+ \()?(\d+(?:\.\d+)?)\s*-\s*"
                         r"(\d+(?:\.\d+)?)s(\)|\])?\s*:", text):
        line_start = text.rfind("\n", 0, m.start()) + 1
        if text[line_start:m.start()].strip().upper().startswith(
                ("EFFECTS", "CAMERA", "CINEMA", "STABILITY")):
            continue
        heads.append({"start": m.start(), "header_end": m.end(),
                      "a": float(m.group(2)), "b": float(m.group(3)),
                      "kind": "cut" if m.group(1) else "seg"})
    for m in re.finditer(r"\[(\d+(?:\.\d+)?)s\s*-\s*(\d+(?:\.\d+)?)s\]", text):
        heads.append({"start": m.start(), "header_end": m.end(),
                      "a": float(m.group(1)), "b": float(m.group(2)),
                      "kind": "seg"})
    heads.sort(key=lambda h: h["start"])
    bounds = list(_DIALOGUE_BOUNDARIES)
    if storyboard_boundary:
        bounds.append("\nSTORYBOARD SEQUENCE")
    for i, h in enumerate(heads):
        end = heads[i + 1]["start"] if i + 1 < len(heads) else len(text)
        for bnd in bounds:
            j = text.find(bnd, h["start"])
            if j != -1:
                end = min(end, j)
        if h["kind"] == "cut":
            # 絵コンテのカットは1行。行末へ入れて後続の注意書きと混ぜない
            nl = text.find("\n", h["start"])
            if nl != -1:
                end = min(end, nl)
        h["end"] = end
    return heads

def apply_dialogue(prompt_text, lines, seconds=None, speaker_map=None,
                   sfx_audio=True, storyboard_boundary=True):
    """セリフを公式形式で該当時間区間／カットへ確定挿入する。
    既存 <d> 文は先に外すので何度適用しても重複しない。
    overall_soundscape にはセリフ本文を重複させない（行ごと差し替え）。"""
    lines = _clean_dialogue(lines)
    if not lines:
        return prompt_text
    if speaker_map is None:
        speaker_map = dialogue_speaker_map(lines)
    text = strip_dialogue(prompt_text)
    spans = _segment_spans(text, storyboard_boundary)
    inserts = []  # (位置, 順序, 文字列)
    for idx, line in enumerate(lines):
        sent = dialogue_sentence(line, speaker_map)
        start = line.get("start")
        pos = None
        if start is not None:
            cands = [h for h in spans if h["a"] <= start < h["b"]
                     or (start == h["b"] and h is spans[-1])]
            if cands:
                # 該当カット優先、次に狭い区間
                cands.sort(key=lambda h: (h["kind"] != "cut", h["b"] - h["a"]))
                # 区間開始付近のセリフは区間の頭へ入れる（末尾だと発話が
                # 区間終わりへ寄る実測があったため）。途中開始は区間末尾。
                if start - cands[0]["a"] <= 0.51 and cands[0]["kind"] != "cut":
                    pos = cands[0]["header_end"]
                else:
                    pos = cands[0]["end"]
                # カット開始ちょうどのセリフはカット区間自体が時刻を示す
                if not (line.get("cut") and cands[0]["kind"] == "cut"
                        and abs(cands[0]["a"] - start) < 0.01):
                    sent = f"At {start:g}s, " + sent
        if pos is None:
            # 開始秒なし／該当区間なし: soundscape 等の境界の直前へ段落で入れる
            pos = len(text)
            for bnd in _DIALOGUE_BOUNDARIES:
                j = text.find(bnd)
                if j != -1:
                    pos = min(pos, j)
            if storyboard_boundary:
                j = text.find("\nSTORYBOARD SEQUENCE")
                if j != -1:
                    pos = min(pos, j)
            if start is not None:
                sent = f"At {start:g}s, " + sent
            inserts.append((pos, start or 0, idx, "\n\n" + sent + "\n"))
        else:
            inserts.append((pos, start or 0, idx, " " + sent))
    # 同じ位置では開始秒順に並ぶよう、後ろから入れる
    for pos, _st, idx, chunk in sorted(inserts, reverse=True):
        head = text[:pos].rstrip()
        tail = text[pos:]
        if chunk.startswith(" ") and head and not head.endswith(
                (".", "!", "?", "。", "！", "？", ":")):
            chunk = ". " + chunk.lstrip()
        if chunk.rstrip().endswith(".") and tail.startswith(". "):
            tail = tail[1:]
        sep = tail[:len(tail) - len(tail.lstrip("\n"))]
        if sep and not chunk.endswith("\n"):
            chunk += sep
        text = head + chunk + tail[len(sep):]
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if "overall_soundscape:" in text:
        text = re.sub(r"(?m)^overall_soundscape:.*$",
                      "overall_soundscape: " +
                      audio_soundscape(True, sfx_audio, has_dialogue=True),
                      text, count=1)
    return text

def _project_dir(pid):
    if not pid or not re.fullmatch(r"[a-f0-9]{32}", str(pid)):
        return None
    return PROJECTS_DIR / pid

def load_project(pid):
    d = _project_dir(pid)
    if not d or not (d / "project.json").exists():
        return None
    try:
        return json.loads((d / "project.json").read_text(encoding="utf-8"))
    except Exception:
        return None

def _fmt_ts(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except Exception:
        return str(ts)

def build_project_report(proj):
    st = proj.get("state") or {}
    lines = [f"# Tela プロジェクトレポート: {proj.get('name') or '(無題)'}", "",
             f"- プロジェクトID: `{proj.get('id')}`",
             f"- 作成: {_fmt_ts(proj.get('created'))} / 更新: {_fmt_ts(proj.get('updated'))}",
             "", "## 再現手順",
             "1. Tela Generation Console でこのプロジェクトを読み込む",
             "2. 設定・プロンプト・シネマ指定・絵コンテ・画像が復元される",
             "3. 同じシードのまま「生成する」を押す（同一条件で再生成）",
             "", "## 設定",
             f"- モード: {st.get('mode')} / サイズ: {st.get('size')} / 秒数: {st.get('seconds')} / シード: {st.get('seed')}",
             f"- 音声: {'ON' if st.get('voice_audio') or st.get('dialogue') else 'OFF'} / 効果音: {'ON' if st.get('sfx_audio') else 'OFF'}",
             f"- シネマモード: {'ON' if st.get('cinema_mode') else 'OFF'}",
             "- VRAM予算: 8GB固定",
             f"- 変換モデル(Ollama): {st.get('ollama_model') or '(未指定)'}",
             f"- 保存先フォルダ: {st.get('save_dir') or '(なし)'}",
             "", "## 日本語指示（idea）", "", st.get("idea") or "(なし)",
             "", "## ユーザープロンプト（シネマ指定適用前）", "",
             "```text", st.get("prompt") or "(なし)", "```",
             "", "## シネマ指定", "",
             "```json", json.dumps(st.get("camera") or {}, ensure_ascii=False, indent=1), "```"]
    dlg = st.get("dialogue") or []
    if dlg:
        lines += ["", "## セリフ（日本語・公式形式で確定挿入）", "",
                  "| 話者 | 声の説明 | 開始秒 | セリフ |", "|---|---|---|---|"]
        for d in dlg:
            txt = str(d.get("text", "")).replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {d.get('speaker') or 'main character'} | "
                         f"{d.get('voice') or '-'} | "
                         f"{d.get('start') if d.get('start') is not None else '自動'} | {txt} |")
    cuts = (st.get("storyboard") or {}).get("cuts") or []
    if cuts:
        lines += ["", "## 絵コンテ", "",
                  "| # | 秒数 | 画像 | 説明 | セリフ |", "|---|---|---|---|---|"]
        for i, c in enumerate(cuts, 1):
            desc = str(c.get("desc", "")).replace("|", "\\|").replace("\n", " ")
            line = str(c.get("line", "")).replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {i} | {c.get('dur') or '自動'} | {c.get('image') or '-'} | {desc} | {line or '-'} |")
    ext = st.get("extend") or {}
    if ext:
        lines += ["", "## 延長（続きを生成）", "",
                  f"- 繰り返し回数: {ext.get('repeat')} / 自動結合: "
                  f"{'ON' if ext.get('auto_concat') else 'OFF'} / "
                  f"シード方針: {ext.get('seed_mode') or 'increment'}",
                  f"- チェーンID: `{ext.get('chain_id') or '(なし)'}`"]
        segs = ext.get("segments") or []
        if segs:
            lines += ["", "| 区間 | ジョブ | プロンプト | セリフ |",
                      "|---|---|---|---|"]
            for i, sg in enumerate(segs, 1):
                pr = str(sg.get("prompt", "")).replace("|", "\\|").replace("\n", " ")[:200]
                dlg = sg.get("dialogue") or []
                if isinstance(dlg, list):
                    dlg_txt = " / ".join(
                        str(d.get("text", "")) for d in dlg
                        if isinstance(d, dict) and d.get("text"))
                else:
                    dlg_txt = str(dlg)
                dlg_txt = dlg_txt.replace("|", "\\|").replace("\n", " ")
                lines.append(f"| [{i}] | `{sg.get('job_id')}` | {pr} | "
                             f"{dlg_txt or '-'} |")
    assets = proj.get("assets") or {}
    if assets:
        lines += ["", "## 画像素材（SHA256）", ""]
        def _asset_line(role, name):
            meta = (proj.get("asset_meta") or {}).get(name) or {}
            lines.append(f"- {role}: `{name}` ({meta.get('bytes', '?')} bytes, sha256 `{meta.get('sha256', '?')}`)")
        for role in ("in_frame", "out_frame"):
            if assets.get(role):
                _asset_line(role, assets[role])
        for i, name in enumerate(assets.get("refs") or [], 1):
            _asset_line(f"参照{i}", name)
        for i, name in enumerate(assets.get("storyboard") or [], 1):
            if name:
                _asset_line(f"絵コンテ{i}", name)
    results = proj.get("results") or []
    lines += ["", "## 生成結果", ""]
    if not results:
        lines.append("(まだ生成結果なし)")
    for r in results:
        lines += [f"### ジョブ `{r.get('job_id')}` — {r.get('status')}",
                  f"- 投入: {_fmt_ts(r.get('created'))} / 経過: {r.get('elapsed')}秒 / サイズ: {r.get('size_bytes')} bytes",
                  f"- 出力: {r.get('saved_path') or r.get('output') or '(未完成)'}",
                  f"- 設定: {r.get('size')} / {r.get('seconds')}秒 / seed {r.get('seed')} / mode {r.get('mode')}",
                  (f"- 継ぎ目QC: {(r.get('seam_qc') or {}).get('grade')} "
                   f"{(r.get('seam_qc') or {}).get('score')}/100"
                   if r.get("seam_qc") else "- 継ぎ目QC: なし（先頭区間）"),
                  (f"- QCフィードバック再生成: 元ジョブ `{r['qc_feedback'].get('from_job')}` "
                   f"QCスコア {r['qc_feedback'].get('score')} / 修正方向: "
                   f"{'、'.join(r['qc_feedback'].get('fixes') or []) or 'なし'}"
                   if r.get("qc_feedback") else "- QCフィードバック再生成: なし"),
                  "", "最終プロンプト（シネマ指定適用後）:", "",
                  "```text", r.get("final_prompt") or "(なし)", "```", ""]
    lines += ["## 注意",
              "- 同一シード・同一設定でも、モデル/エンジン版数が変わると結果は完全一致しない場合がある",
              "- 画像素材のSHA256が一致していれば、入力素材は同一と確認できる", ""]
    return "\n".join(lines)

def save_project_files(proj):
    d = _project_dir(proj["id"]); d.mkdir(parents=True, exist_ok=True)
    proj["updated"] = time.time()
    (d / "project.json").write_text(
        json.dumps(proj, ensure_ascii=False, indent=1), encoding="utf-8")
    (d / "report.md").write_text(build_project_report(proj), encoding="utf-8")

def update_project_result(job):
    """ジョブ状態をプロジェクトへ記録し、レポートを更新する。"""
    pid = job.get("project_id")
    if not pid:
        return
    try:
        proj = load_project(pid)
        if not proj:
            return
        entry = {"job_id": job["id"], "status": job.get("status"),
                 "created": job.get("created"), "elapsed": job.get("elapsed"),
                 "size_bytes": job.get("size_bytes"),
                 "saved_path": job.get("saved_path"),
                 "output": f"jobs/{job['id']}/output{job.get('out_ext') or '.mp4'}",
                 "size": job.get("size"), "seconds": job.get("seconds"),
                 "seed": job.get("seed"), "mode": job.get("mode"),
                 "qc_feedback": job.get("qc_feedback"),
                 "extend_from": job.get("extend_from"),
                 "chain_id": job.get("chain_id"),
                 "chain_index": job.get("chain_index"),
                 "seam_qc": job.get("seam_qc"),
                 "concat_segments": job.get("concat_segments"),
                 "external_source": job.get("external_source"),
                 "final_prompt": job.get("prompt"), "error": job.get("error")}
        results = [r for r in (proj.get("results") or [])
                   if r.get("job_id") != job["id"]]
        results.append(entry)
        proj["results"] = results[-20:]
        save_project_files(proj)
    except Exception:
        pass

# 再起動時は投入ジョブをクリアする（履歴・キュー・ジョブフォルダを残さない）。
# 保存先フォルダへコピー済みの完成ファイルは消さない。
for _d in list(JOBS_DIR.iterdir()) if JOBS_DIR.exists() else []:
    if _d.is_dir() and re.fullmatch(r"[a-f0-9]{32}", _d.name):
        shutil.rmtree(_d, ignore_errors=True)

KNOTS = "1.0,0.976744,0.947368,0.909091,0.857143,0.782609,0.666667,0.461538,0.0"

def comfy_ports():
    return [int(p) for p in os.environ.get("TELA_COMFY_PORTS", "8188,8189").split(",") if p.strip().isdigit()]

def comfy_busy():
    """ComfyUIキューの実行中/待ちポート。届かない場合は不明として通す。"""
    for port in comfy_ports():
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/queue", timeout=3) as r:
                q = json.loads(r.read())
            if q.get("queue_running") or q.get("queue_pending"):
                return port
        except Exception:
            pass
    return None

def _vram_used_mib():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used",
                              "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5).stdout.strip()
        return int(float(out.splitlines()[0].strip()))
    except Exception:
        return None

def free_comfy_models(job):
    """キュー空のComfyUIに残ったモデルを解放し、tela用VRAMを空ける。
    2026-12-20実測: キュー空でも8188/8189常駐モデルでVRAM 9.8GiB使用、
    tela preflight OOM (exit 1)。/free解放で9905->1334MiB。"""
    if MOCK:
        return
    before = _vram_used_mib()
    freed = []
    for port in comfy_ports():
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/queue", timeout=3) as r:
                q = json.loads(r.read())
            if q.get("queue_running") or q.get("queue_pending"):
                continue  # 生成中は触らない
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/free",
                data=json.dumps({"unload_models": True, "free_memory": True}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=10) as r:
                r.read()
            freed.append(port)
        except Exception:
            pass
    if freed:
        # 解放反映待ち（最大15秒、4GiB未満で十分）
        for _ in range(15):
            used = _vram_used_mib()
            if used is None or used < 4096:
                break
            time.sleep(1)
        after = _vram_used_mib()
        job["log"].append(
            f"ComfyUIモデル解放 {freed}: VRAM {before}MiB -> {after}MiB")

def tela_pids():
    """実行中のtela.exeのPID一覧（UI外の生成検知用）。取れなければ空。"""
    if MOCK:
        return []
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq tela.exe", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, timeout=10).stdout
        pids = []
        for line in out.splitlines():
            parts = [p.strip().strip('"') for p in line.split('","')]
            if len(parts) >= 2 and parts[0].lower() == "tela.exe" and parts[1].isdigit():
                pids.append(int(parts[1]))
        return pids
    except Exception:
        return []

_status_cache = {"at": 0.0, "value": None}

_sys_cache = {"at": 0.0, "value": None}
_cpu_prev = {"t": None, "idle": 0, "total": 0}

def _cpu_ram():
    """CPU使用率%とRAM (used_gb,total_gb,%)。Windowsはctypes、Linuxは/proc。"""
    cpu = None; ram = None
    if os.name == "nt":
        try:
            import ctypes
            class FT(ctypes.Structure):
                _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]
            idle, kern, user = FT(), FT(), FT()
            ctypes.windll.kernel32.GetSystemTimes(
                ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
            val = lambda f: (f.hi << 32) | f.lo
            i, tot = val(idle), val(kern) + val(user)
            if _cpu_prev["t"] is not None and tot > _cpu_prev["total"]:
                d_tot = tot - _cpu_prev["total"]
                d_idle = i - _cpu_prev["idle"]
                cpu = max(0.0, min(100.0, (1 - d_idle / d_tot) * 100))
            _cpu_prev.update(t=time.time(), idle=i, total=tot)
        except Exception:
            pass
        try:
            import ctypes
            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_uint32),
                            ("dwMemoryLoad", ctypes.c_uint32),
                            ("ullTotalPhys", ctypes.c_uint64),
                            ("ullAvailPhys", ctypes.c_uint64),
                            ("ullTotalPageFile", ctypes.c_uint64),
                            ("ullAvailPageFile", ctypes.c_uint64),
                            ("ullTotalVirtual", ctypes.c_uint64),
                            ("ullAvailVirtual", ctypes.c_uint64),
                            ("ullAvailExtendedVirtual", ctypes.c_uint64)]
            ms = MS(); ms.dwLength = ctypes.sizeof(MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
            total = ms.ullTotalPhys / 1e9
            used = (ms.ullTotalPhys - ms.ullAvailPhys) / 1e9
            ram = {"used_gb": round(used, 1), "total_gb": round(total, 1),
                   "percent": round(used / total * 100) if total else None}
        except Exception:
            pass
    else:
        try:
            parts = [int(x) for x in
                     open("/proc/stat").readline().split()[1:]]
            idle = parts[3] + parts[4]; tot = sum(parts)
            if _cpu_prev["t"] is not None and tot > _cpu_prev["total"]:
                cpu = max(0.0, min(100.0,
                    (1 - (idle - _cpu_prev["idle"]) / (tot - _cpu_prev["total"])) * 100))
            _cpu_prev.update(t=time.time(), idle=idle, total=tot)
        except Exception:
            pass
        try:
            info = {}
            for line in open("/proc/meminfo"):
                k, _, v = line.partition(":")
                info[k] = int(v.split()[0]) * 1024
            total = info["MemTotal"] / 1e9
            used = (info["MemTotal"] - info.get("MemAvailable", 0)) / 1e9
            ram = {"used_gb": round(used, 1), "total_gb": round(total, 1),
                   "percent": round(used / total * 100) if total else None}
        except Exception:
            pass
    return (round(cpu) if cpu is not None else None), ram

def system_metrics():
    """GPU/CPU/RAM実測（1秒キャッシュ）。取れない項目はNone。外部送信なし。"""
    now = time.time()
    if _sys_cache["value"] is not None and now - _sys_cache["at"] < 1:
        return _sys_cache["value"]
    gpu = None; gpus = []
    if MOCK:
        t = now % 60
        gpus = [{"index": 0, "name": "NVIDIA GeForce RTX 4070 Ti",
                 "percent": round(55 + 40 * math.sin(t / 6)),
                 "vram_used_gb": 9.4, "vram_total_gb": 12.3,
                 "vram_percent": 76, "temp": 52},
                {"index": 1, "name": "NVIDIA GeForce RTX 3060",
                 "percent": round(20 + 15 * math.sin(t / 7 + 2)),
                 "vram_used_gb": 3.1, "vram_total_gb": 12.0,
                 "vram_percent": 26, "temp": 44}]
        gpu = gpus[0]
        cpu = round(35 + 25 * math.sin(t / 9 + 1))
        ram = {"used_gb": 21.5, "total_gb": 64.0, "percent": 34}
    else:
        try:
            out = subprocess.run(
                ["nvidia-smi",
                 "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=5).stdout.strip()
            for line in out.splitlines():
                f = [x.strip() for x in line.split(",")]
                used, total = float(f[3]) / 1024, float(f[4]) / 1024
                gpus.append({"index": int(f[0]), "name": f[1],
                             "percent": round(float(f[2])),
                             "vram_used_gb": round(used, 1),
                             "vram_total_gb": round(total, 1),
                             "vram_percent": round(used / total * 100) if total else None,
                             "temp": round(float(f[5]))})
            gpu = gpus[0] if gpus else None
        except Exception:
            gpu = None; gpus = []
        cpu, ram = _cpu_ram()
    value = {"gpu": gpu, "gpus": gpus, "cpu_percent": cpu, "ram": ram}
    _sys_cache.update(at=now, value=value)
    return value

def validate_save_dir(raw):
    """保存先指定: Windows絶対パス/UNCのみ許可。空なら空文字。不正はValueError。"""
    sdir = str(raw or "").strip().strip('"')
    if not sdir:
        return ""
    if len(sdir) > 240 or any(c in sdir for c in '\n\r"<>|?*'):
        raise ValueError("保存先フォルダのパスが不正だにゃん")
    if not (re.match(r"^[A-Za-z]:[\\/]", sdir) or sdir.startswith("\\\\")):
        raise ValueError("保存先は D:\\tela\\outputs のような絶対パスで指定してにゃん")
    parts = [x for x in re.split(r"[\\/]+", sdir) if x]
    if ".." in parts:
        raise ValueError("保存先に .. は使えないにゃん")
    return sdir.replace("/", "\\").rstrip("\\")

def copy_to_save_dir(job, out_path):
    """完了ファイルを保存先へ一意名でコピー。失敗してもジョブは失敗させない。"""
    sdir = job.get("save_dir") or ""
    if not sdir:
        return
    try:
        dest_dir = Path(sdir); dest_dir.mkdir(parents=True, exist_ok=True)
        stem = f"tela_{job['id'][:8]}"
        dest = dest_dir / (stem + out_path.suffix)
        n = 2
        while dest.exists():
            dest = dest_dir / f"{stem}_{n}{out_path.suffix}"; n += 1
        shutil.copy2(out_path, dest)
        job["saved_path"] = str(dest)
        job["log"].append(f"保存先へコピーしたにゃん: {dest}")
    except Exception as e:
        job["log"].append(f"保存先コピー失敗（ジョブ自体は完了）: {e}")



# v65: 所要時間表示 + 推定進捗の実測寄せ。
# 実測目安 (1024x576, 4070 Ti級): 5秒約140秒 / 8秒約210秒 / 10秒約290秒 / 15秒約740秒。
# 旧式 60+frames*0.65 は8秒で185秒と短く、95%上限に張り付く時間が長かった。
_EST_ANCHORS = [(24, 75.0), (120, 140.0), (192, 210.0), (240, 290.0), (360, 740.0), (720, 2400.0)]
def estimate_seconds(job):
    """フレーム数と解像度から推定所要秒。あくまで目安（条件で変動）。"""
    frames = max(1, int(job.get("frames") or 124))
    a = _EST_ANCHORS
    if frames <= a[0][0]:
        est = a[0][1] * frames / a[0][0]
    elif frames >= a[-1][0]:
        est = a[-1][1] * frames / a[-1][0]
    else:
        est = a[-1][1]
        for (f0, t0), (f1, t1) in zip(a, a[1:]):
            if f0 <= frames <= f1:
                est = t0 + (t1 - t0) * (frames - f0) / (f1 - f0)
                break
    m = re.match(r"^(\d+)x(\d+)$", str(job.get("size") or ""))
    if m:
        px = int(m.group(1)) * int(m.group(2))
        base = 1024 * 576
        if px > 0:
            est *= max(0.5, min(3.0, px / base)) ** 0.7
    return round(est)

def progress_view(job, now=None):
    """(percent, elapsed, estimate, overtime)。推定内は90%まで線形、
    超過後は97%へ漸近させ「仕上げ中」と正直に出す（95%固定で止めない）。"""
    now = now or time.time()
    started = job.get("started")
    if not started:
        return (job.get("percent") or 0), None, estimate_seconds(job), False
    el = max(0.0, now - started)
    est = estimate_seconds(job)
    real = job.get("percent") or 0  # telaログ由来（最大89/90）
    if el <= est:
        pct = max(real, el / est * 90)
        return round(min(90, pct)), round(el, 1), est, False
    over = el - est
    pct = 90 + 7 * (1 - math.exp(-over / max(30.0, est * 0.5)))
    return round(max(real, pct)), round(el, 1), est, True

def busy_status():
    """生成中マーク用: このUIのジョブ／ComfyUI／UI外tela／変換中をまとめる。2秒キャッシュ。"""
    now = time.time()
    if _status_cache["value"] is not None and now - _status_cache["at"] < 2:
        return _status_cache["value"]
    job = jobs.get(running["id"]) if running["id"] else None
    job_info = None
    if job:
        pct, el, est, overtime = progress_view(job, now)
        job_info = {"id": job["id"], "stage": job.get("stage"),
                    "percent": pct, "elapsed": el,
                    "estimate": est, "overtime": overtime,
                    "seconds": job.get("seconds"), "size": job.get("size"),
                    "mode": job.get("mode", "normal"),
                    "prompt": (job.get("prompt") or "")[:80]}
    comfy_port = None if MOCK else comfy_busy()
    own_pid = job.get("pid") if job else None
    external = [p for p in tela_pids() if p != own_pid]
    sources = []
    if job_info: sources.append("このUI")
    if comfy_port: sources.append(f"ComfyUI {comfy_port}")
    if external: sources.append("別のtela")
    with lock:
        queue_info = []
        for i, qid in enumerate(queue_ids):
            q = jobs.get(qid) or {}
            queue_info.append({"id": qid, "position": i + 1,
                               "seconds": q.get("seconds"), "size": q.get("size"),
                               "prompt": (q.get("prompt") or "")[:80],
                               "created": q.get("created")})
    value = {"busy": bool(sources), "sources": sources, "job": job_info,
             "comfy_port": comfy_port, "external_tela": bool(external),
             "expanding": expanding["count"] > 0,
             "queue": queue_info, "queue_count": len(queue_info),
             "max_queue": MAX_QUEUE, "boot_id": BOOT_ID, "system": system_metrics()}
    _status_cache.update(at=now, value=value)
    return value

def ollama_json(path, payload=None, timeout=10):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(OLLAMA_URL + path, data=data,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")

def ollama_models():
    return [m.get("name") for m in ollama_json("/api/tags", timeout=5).get("models", [])
            if m.get("name")]

def ensure_ollama():
    """Ollama未起動ならPC上で切り離し起動して待つ。"""
    try:
        return ollama_models()
    except Exception:
        pass
    if os.path.exists(OLLAMA_EXE):
        env = dict(os.environ, OLLAMA_HOST="127.0.0.1:11434")
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | \
                getattr(subprocess, "DETACHED_PROCESS", 0)
        log = open(BASE / "ollama.log", "ab")
        subprocess.Popen([OLLAMA_EXE, "serve"], env=env, stdout=log,
                         stderr=subprocess.STDOUT, creationflags=flags,
                         close_fds=True)
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            return ollama_models()
        except Exception:
            time.sleep(2)
    raise RuntimeError("Ollamaに接続できないにゃん。PCでOllamaを起動してから再試行してにゃん")

def unload_ollama(job=None):
    """tela生成前にLLMをVRAMから降ろす（VRAM競合防止）。失敗しても生成は続ける。"""
    try:
        loaded = ollama_json("/api/ps", timeout=5).get("models", [])
        for m in loaded:
            name = m.get("name") or m.get("model")
            if name:
                ollama_json("/api/generate",
                            {"model": name, "prompt": "", "keep_alive": 0}, timeout=30)
                if job is not None:
                    job["log"].append(f"Ollamaモデル解放: {name}")
    except Exception:
        pass

# v66: Anima画像生成モード（任意機能・ComfyUI API経由）。
# ライセンス: Animaモデル自体は CircleStone Labs Non-Commercial License
# （非商用）。生成画像は商用利用可。公式 https://huggingface.co/circlestone-labs/Anima
# 8GB VRAM配慮: 既定は単体モデル（Turbo/Aesthetic、重み約5.6GB）。
# 中間マージは anima-mid-merged.safetensors（単一ファイル）があればそれを使い、
# 無い場合のみ ModelMergeSimple で両モデル同時ロード（VRAM約9.3GB実測・警告付き）。
ANIMA_DIR = BASE / "anima_outputs"; ANIMA_DIR.mkdir(exist_ok=True)
ANIMA_FILES = {
    "turbo": ("diffusion_models", "anima-turbo-v1.1.safetensors", 4182230656),
    "aesthetic": ("diffusion_models", "anima-aesthetic-v1.1.safetensors", 4182230656),
    "merged": ("diffusion_models", "anima-mid-merged.safetensors", None),
    "clip": ("text_encoders", "qwen_3_06b_base.safetensors", 1192135096),
    "vae": ("vae", "qwen_image_vae.safetensors", 253806246),
}
ANIMA_PRESETS = {  # model -> (steps, cfg)
    "turbo": (10, 1.0), "aesthetic": (30, 4.0), "mid": (16, 2.0),
    "animagine": (28, 5.0)}
# NSFW特化（商用可）: Animagine XL 4.0 Opt。CreativeML Open RAIL++-M、
# 商用・改変・配布可（公式モデルカード明記）。
# https://huggingface.co/cagliostrolab/animagine-xl-4.0
ANIMAGINE_FILE = "animagine-xl-4.0-opt.safetensors"
# 動画NSFW特化LoRA（商用可をCivitAI公式APIで確認済み 2026-12-27）。
# 2dan1m: allowCommercialUse に Image/Sell 含む、クレジット不要。
# https://civitai.com/api/v1/models/2860624
NSFW_VIDEO_LORA = {"file": "2d_nsfw_minimax_h3_v1.safetensors",
                   "strength": 0.9, "enabled": True}
_anima_jobs = {}
_anima_lock = threading.Lock()
_anima_queue_ids = []  # 画像FIFO待ち行列（実行中は含まない）
_anima_queue_cond = threading.Condition(_anima_lock)
_anima_running = {"id": None}
ANIMA_HISTORY = BASE / "anima_history.json"

def _anima_save_history():
    try:
        with _anima_lock:
            items = sorted(_anima_jobs.values(),
                           key=lambda j: j.get("created") or 0, reverse=True)[:60]
            data = [{k: j.get(k) for k in
                     ("id", "status", "params", "error", "elapsed",
                      "saved_path", "out_path", "created", "stage")}
                    for j in items if j.get("status") in ("done", "error")]
        ANIMA_HISTORY.write_text(json.dumps(data, ensure_ascii=False),
                                 encoding="utf-8")
    except Exception:
        pass

def _anima_load_history():
    try:
        data = json.loads(ANIMA_HISTORY.read_text(encoding="utf-8"))
        for j in data:
            if isinstance(j, dict) and j.get("id"):
                j.setdefault("log", []); j.setdefault("save_dir", "")
                _anima_jobs[j["id"]] = j
    except Exception:
        pass
_anima_load_history()

def anima_job_view(job):
    p = job.get("params") or {}
    # 実測ベース推定（2026-12-28）: Animagine 1216x832/28step I2Iは10〜18秒。
    # Anima系はモデル切替・再読込で100秒超になることがあり、旧推定
    # （約16秒）だと推定超過＝「デコード/保存」表示が長く出て
    # デコードでループしているように見えた。切替分を推定に含める。
    mp = p.get("width", 1216) * p.get("height", 832) / 1e6
    steps = p.get("steps", 10)
    if p.get("model") == "animagine":
        est = max(6.0, mp * steps * 0.55 + 6)
    elif p.get("model") == "mid":
        est = max(10.0, mp * steps * 0.95 + 30)
    else:
        est = max(10.0, mp * steps * 0.95 + 40)
    elapsed = job.get("elapsed")
    if job.get("status") == "running" and job.get("started"):
        elapsed = round(time.time() - job["started"], 1)
    if job.get("status") == "done":
        pct = 100
    elif job.get("status") == "running":
        e = elapsed or 0
        # 推定超過後も95%で固まって見えないよう、ゆっくり進める
        pct = (min(95, int(e * 100 / est)) if e <= est
               else min(99, 95 + int((e - est) / 20)))
    else:
        pct = 0
    return {"id": job.get("id"), "status": job.get("status"),
            "error": job.get("error"), "elapsed": elapsed,
            "saved_path": job.get("saved_path"), "params": p,
            "created": job.get("created"), "stage": job.get("stage"),
            "queue_position": (_anima_queue_ids.index(job["id"]) + 1
                               if job.get("id") in _anima_queue_ids else 0),
            "percent": pct, "estimate": round(est, 1),
            "overtime": bool(job.get("status") == "running"
                             and (elapsed or 0) > est)}

def anima_models_dirs():
    dirs = []
    for raw in (os.environ.get("TELA_ANIMA_MODELS"),
                _anima_runtime.get("models_dir"), MODELS,
                r"D:\ComfyUI_ph3_portable\ComfyUI\models",
                r"D:\ComfyUI_windows_portable\ComfyUI\models"):
        if raw and raw not in dirs:
            dirs.append(raw)
    return dirs

def anima_file_path(kind):
    sub, name, _ = ANIMA_FILES[kind]
    for d in anima_models_dirs():
        p = Path(d) / sub / name
        if p.is_file():
            return p
    return None

def anima_comfy_base():
    url = os.environ.get("TELA_ANIMA_COMFY_URL", "").rstrip("/")
    if url:
        return url
    if _anima_runtime.get("comfy_url"):
        return _anima_runtime["comfy_url"]
    port = os.environ.get("TELA_ANIMA_COMFY_PORT", "8189")
    return f"http://127.0.0.1:{port}"

def anima_status():
    files = {}
    for kind, (sub, name, size) in ANIMA_FILES.items():
        p = anima_file_path(kind)
        files[kind] = {"name": name, "subdir": sub, "expected_size": size,
                       "found": bool(p), "path": str(p) if p else None,
                       "size": p.stat().st_size if p else None}
    comfy_ok = False
    try:
        with urllib.request.urlopen(anima_comfy_base() + "/system_stats",
                                    timeout=3) as r:
            comfy_ok = r.status == 200
    except Exception:
        pass
    if MOCK:
        if anima_setup_status()["finished"] == "done" or \
                os.environ.get("TELA_MOCK_COMFY_OK") == "1":
            comfy_ok = True
        for kind in _anima_mock_done:
            if kind in files:
                files[kind].update(found=True, size=files[kind]["expected_size"],
                                   path="(mock)")
    ready = comfy_ok and all(files[k]["found"] for k in
                             ("turbo", "aesthetic", "clip", "vae"))
    return {"files": files, "comfy_url": anima_comfy_base(),
            "comfy_ok": comfy_ok, "ready": ready,
            "models_dirs": anima_models_dirs(),
            "merged_ready": files["merged"]["found"],
            "download": anima_download_status(),
            "setup": anima_setup_status(),
            "setup_dir": str(SETUP_DIR),
            "hf_url": "https://huggingface.co/circlestone-labs/Anima"}

# v66追加: Animaモデル一式DL。重みはTelaに同梱・再配布せず、利用者の
# 明示操作（ライセンス同意チェック＋ボタン）で公式Hugging Faceから直接取得。
# 既存H3モデルDL基盤と同じ .part→サイズ＋SHA256検証→正式名置換。
# ただし失敗時は .part を残さない（レジュームなし）。
ANIMA_DL_FILES = [
    {"kind": "turbo", "label": "Anima Turbo v1.1",
     "rel": "diffusion_models/anima-turbo-v1.1.safetensors",
     "url": _HF + "circlestone-labs/Anima/resolve/main/split_files/diffusion_models/anima-turbo-v1.1.safetensors",
     "size": 4182230656,
     "sha256": "fba11953276b57edf59d1dc4f1857ac05aa079c56f982b4d7c20298d57d3f7eb"},
    {"kind": "aesthetic", "label": "Anima Aesthetic v1.1",
     "rel": "diffusion_models/anima-aesthetic-v1.1.safetensors",
     "url": _HF + "circlestone-labs/Anima/resolve/main/split_files/diffusion_models/anima-aesthetic-v1.1.safetensors",
     "size": 4182230656,
     "sha256": "3c1868387a3a1ff504bbb87c33678321965ead381fcf87afbd0264daa600c082"},
    {"kind": "clip", "label": "テキストエンコーダー Qwen3 0.6B",
     "rel": "text_encoders/qwen_3_06b_base.safetensors",
     "url": _HF + "circlestone-labs/Anima/resolve/main/split_files/text_encoders/qwen_3_06b_base.safetensors",
     "size": 1192135096,
     "sha256": "cd2a512003e2f9f3cd3c32a9c3573f820bb28c940f73c57b1ddaa983d9223eba"},
    {"kind": "vae", "label": "VAE Qwen-Image",
     "rel": "vae/qwen_image_vae.safetensors",
     "url": _HF + "circlestone-labs/Anima/resolve/main/split_files/vae/qwen_image_vae.safetensors",
     "size": 253806246,
     "sha256": "a70580f0213e67967ee9c95f05bb400e8fb08307e017a924bf3441223e023d1f"},
]
_anima_dl = {"running": False, "file": None, "done_bytes": 0,
             "total_bytes": 0, "file_done": 0, "file_total": 0,
             "skipped": [], "error": None, "finished": None, "speed_bps": 0}
_anima_dl_lock = threading.Lock()
_anima_mock_done = set()

def anima_download_status():
    with _anima_dl_lock:
        return dict(_anima_dl)

def anima_download_root():
    """DL配置先。環境変数指定が最優先。無ければ実在する探索先
    （ph3優先＝8189の実体）→MODELS。"""
    env = os.environ.get("TELA_ANIMA_MODELS")
    if env:
        return Path(env)
    if _anima_runtime.get("models_dir"):
        return Path(_anima_runtime["models_dir"])
    for raw in (r"D:\ComfyUI_ph3_portable\ComfyUI\models", MODELS,
                r"D:\ComfyUI_windows_portable\ComfyUI\models"):
        if raw and Path(raw).is_dir():
            return Path(raw)
    return Path(MODELS)

def _anima_existing_ok(m):
    """探索先のどこかにサイズ＋SHA256一致の既存ファイルがあればTrue。"""
    if MOCK:
        return m["kind"] in _anima_mock_done
    p = anima_file_path(m["kind"])
    return bool(p and p.stat().st_size == m["size"]
                and _sha256_file(p) == m["sha256"])

def _anima_download_worker():
    part = None
    try:
        todo, skipped = [], []
        for m in ANIMA_DL_FILES:
            (skipped if _anima_existing_ok(m) else todo).append(m)
        with _anima_dl_lock:
            _anima_dl.update(total_bytes=sum(m["size"] for m in todo),
                             done_bytes=0, skipped=[m["label"] for m in skipped],
                             error=None, finished=None)
        if not MOCK and todo:
            root = anima_download_root()
            root.mkdir(parents=True, exist_ok=True)
            need = sum(m["size"] for m in todo)
            free = shutil.disk_usage(root).free
            if free < need:
                raise RuntimeError(
                    f"空き容量不足: 必要{need/1e9:.1f}GB / 空き{free/1e9:.1f}GB")
        for m in todo:
            with _anima_dl_lock:
                _anima_dl.update(file=m["label"], file_done=0,
                                 file_total=m["size"], speed_bps=0)
            if MOCK:
                for i in range(1, 11):
                    with _anima_dl_lock:
                        _anima_dl["file_done"] = m["size"] * i // 10
                        _anima_dl["speed_bps"] = 800_000_000
                    time.sleep(0.15)
                _anima_mock_done.add(m["kind"])
            else:
                dest = anima_download_root() / m["rel"]
                dest.parent.mkdir(parents=True, exist_ok=True)
                part = Path(str(dest) + ".part")
                part.unlink(missing_ok=True)
                req = urllib.request.Request(
                    m["url"], headers={"User-Agent": "TelaGenerationConsole/1.0"})
                t0, done = time.time(), 0
                with urllib.request.urlopen(req, timeout=60) as r, \
                        open(part, "wb") as f:
                    while True:
                        chunk = r.read(1024 * 1024)
                        if not chunk:
                            break
                        f.write(chunk); done += len(chunk)
                        with _anima_dl_lock:
                            _anima_dl["file_done"] = done
                            _anima_dl["speed_bps"] = int(
                                done / max(time.time() - t0, 0.1))
                if part.stat().st_size != m["size"]:
                    raise RuntimeError(
                        f"{m['label']}: サイズ不一致 "
                        f"{part.stat().st_size} != {m['size']}")
                if _sha256_file(part) != m["sha256"]:
                    raise RuntimeError(f"{m['label']}: SHA256不一致。再実行してにゃん")
                part.replace(dest); part = None
            with _anima_dl_lock:
                _anima_dl["done_bytes"] += m["size"]
                _anima_dl["file_done"] = m["size"]
        with _anima_dl_lock:
            _anima_dl.update(finished="done", file=None)
    except Exception as e:
        if part is not None:
            part.unlink(missing_ok=True)
        with _anima_dl_lock:
            _anima_dl.update(error=str(e), finished="error", file=None)
    finally:
        with _anima_dl_lock:
            _anima_dl["running"] = False

def start_anima_download():
    with _anima_dl_lock:
        if _anima_dl["running"]:
            return False
        _anima_dl.update(running=True, error=None, finished=None,
                         file=None, done_bytes=0, total_bytes=0,
                         file_done=0, file_total=0, skipped=[])
    threading.Thread(target=_anima_download_worker, daemon=True).start()
    return True

# v67: かんたんセットアップ。ComfyUIもAnima重みもTelaに同梱・再配布せず、
# 利用者の明示操作（ライセンス同意チェック＋ボタン）で公式配布元から直接取得。
# ComfyUI: GPLv3、公式 https://github.com/Comfy-Org/ComfyUI
# ポータブル版はバージョン固定＋サイズ＋SHA256検証（GitHub API実測 2026-12-24）。
COMFY_PORTABLE = {
    "version": "v0.50.0",
    "file": "ComfyUI_windows_portable_nvidia.7z",
    "url": ("https://github.com/Comfy-Org/ComfyUI/releases/download/"
            "v0.50.0/ComfyUI_windows_portable_nvidia.7z"),
    "size": 1970315900,
    "sha256": "ee186ed7678eba4ce4afde6c1d4c0ff8eff708043fa7bf926c2bdb28e7b59f1d",
    "extracted_gb": 4.5,  # 展開後おおよそ（空き容量チェック用）
}
SETUP_DIR = BASE / "comfyui_setup"
_RUNTIME_FILE = BASE / "anima_runtime.json"
_anima_runtime = {"comfy_url": None, "models_dir": None}
try:
    _saved = json.loads(_RUNTIME_FILE.read_text(encoding="utf-8"))
    for _k in _anima_runtime:
        if isinstance(_saved.get(_k), str) and _saved[_k]:
            _anima_runtime[_k] = _saved[_k]
except Exception:
    pass

def _save_anima_runtime():
    try:
        _RUNTIME_FILE.write_text(
            json.dumps(_anima_runtime, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass

_anima_setup = {"running": False, "stage": None, "pct": 0, "speed_bps": 0,
                "message": None, "error": None, "finished": None,
                "skipped_comfy": False, "comfy_url": None}
_anima_setup_lock = threading.Lock()

def anima_setup_status():
    with _anima_setup_lock:
        return dict(_anima_setup)

def _setup_update(**kw):
    with _anima_setup_lock:
        _anima_setup.update(kw)

def _comfy_probe(url, timeout=2):
    try:
        with urllib.request.urlopen(url + "/system_stats", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False

def _detect_existing_comfy():
    """既存ComfyUIを探す。環境変数指定→保存済み→8189/8188/8190の順。"""
    cands = []
    env_url = os.environ.get("TELA_ANIMA_COMFY_URL", "").rstrip("/")
    if env_url:
        cands.append(env_url)
    if _anima_runtime["comfy_url"]:
        cands.append(_anima_runtime["comfy_url"])
    port = os.environ.get("TELA_ANIMA_COMFY_PORT", "8189")
    for p in (port, "8189", "8188", "8190"):
        u = f"http://127.0.0.1:{p}"
        if u not in cands:
            cands.append(u)
    for u in cands:
        if _comfy_probe(u):
            return u
    return None

def _free_port(start=8189):
    import socket
    for p in range(start, start + 50):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise RuntimeError("空きポートが見つからないにゃん（8189〜8238）")

def _setup_download(url, dest, size, sha256, stage_label):
    part = Path(str(dest) + ".part")
    part.unlink(missing_ok=True)
    req = urllib.request.Request(
        url, headers={"User-Agent": "TelaGenerationConsole/1.0"})
    t0, done = time.time(), 0
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:
            while True:
                chunk = r.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk); done += len(chunk)
                _setup_update(
                    stage=stage_label,
                    pct=min(99, done * 100 // size) if size else 0,
                    speed_bps=int(done / max(time.time() - t0, 0.1)))
        if part.stat().st_size != size:
            raise RuntimeError(f"サイズ不一致 {part.stat().st_size} != {size}")
        if _sha256_file(part) != sha256:
            raise RuntimeError("SHA256不一致。再実行してにゃん")
        part.replace(dest)
    except Exception:
        part.unlink(missing_ok=True)
        raise

def _extract_7z(archive, dest_dir):
    """Windows標準tar.exe（libarchive）優先。無ければ7-Zip公式の
    7zr.exe（LGPL、単体展開ツール）を取得して使う。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    tar = shutil.which("tar") or r"C:\Windows\System32\tar.exe"
    if Path(tar).is_file():
        r = subprocess.run([tar, "-xf", str(archive), "-C", str(dest_dir)],
                           capture_output=True, text=True, timeout=1800)
        if r.returncode == 0:
            return "tar.exe"
    seven = shutil.which("7z") or shutil.which("7zr")
    for cand in (r"C:\Program Files\7-Zip\7z.exe",
                 r"C:\Program Files (x86)\7-Zip\7z.exe"):
        if not seven and Path(cand).is_file():
            seven = cand
    if not seven:
        seven = str(SETUP_DIR / "7zr.exe")
        if not Path(seven).is_file():
            req = urllib.request.Request(
                "https://www.7-zip.org/a/7zr.exe",
                headers={"User-Agent": "TelaGenerationConsole/1.0"})
            with urllib.request.urlopen(req, timeout=60) as resp, \
                    open(seven, "wb") as f:
                shutil.copyfileobj(resp, f)
    r = subprocess.run([seven, "x", "-y", f"-o{dest_dir}", str(archive)],
                       capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        raise RuntimeError(f"展開に失敗したにゃん: {(r.stderr or r.stdout)[:300]}")
    return "7-Zip"

def _launch_setup_comfy(portable_root):
    py = portable_root / "python_embeded" / "python.exe"
    main = portable_root / "ComfyUI" / "main.py"
    if not py.is_file() or not main.is_file():
        raise RuntimeError(f"展開結果が想定と違うにゃん: {portable_root}")
    port = _free_port(8189)
    log = open(SETUP_DIR / "comfyui_setup.log", "ab")
    kw = {"cwd": str(portable_root), "stdout": log, "stderr": log}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    subprocess.Popen(
        [str(py), "-s", str(main), "--listen", "127.0.0.1",
         "--port", str(port)], **kw)
    url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 300
    while time.time() < deadline:
        if _comfy_probe(url, timeout=3):
            return url
        time.sleep(3)
    raise RuntimeError(
        f"ComfyUIが5分以内に起動しなかったにゃん。ログ: {SETUP_DIR / 'comfyui_setup.log'}")

def _anima_setup_worker():
    try:
        if MOCK:
            existing = os.environ.get("TELA_MOCK_COMFY_OK") == "1"
            _setup_update(stage="既存ComfyUIを確認中", pct=5)
            time.sleep(0.3)
            if existing:
                _setup_update(skipped_comfy=True,
                              message="既存のComfyUIを使うにゃん（DLスキップ）")
            else:
                for stage, pct in (("ComfyUIをダウンロード中", 40),
                                   ("ComfyUIを展開中", 60),
                                   ("ComfyUIを起動中", 75)):
                    _setup_update(stage=stage, pct=pct,
                                  speed_bps=800_000_000)
                    time.sleep(0.3)
            _setup_update(stage="Animaモデルをダウンロード中", pct=90)
            # モデルDLは既存ワーカーを同期実行（モック進捗込み）
            _anima_download_worker()
            if anima_download_status()["finished"] != "done":
                raise RuntimeError(anima_download_status()["error"] or "モデルDL失敗")
            _setup_update(stage="完了", pct=100, finished="done",
                          comfy_url=anima_comfy_base(),
                          message="生成できます")
            return
        _setup_update(stage="既存ComfyUIを確認中", pct=2, speed_bps=0)
        existing = _detect_existing_comfy()
        if existing:
            _anima_runtime["comfy_url"] = existing
            _save_anima_runtime()
            _setup_update(skipped_comfy=True, comfy_url=existing,
                          message=f"既存のComfyUI（{existing}）を使うにゃん")
        else:
            portable_root = SETUP_DIR / "ComfyUI_windows_portable"
            if not (portable_root / "python_embeded" / "python.exe").is_file():
                SETUP_DIR.mkdir(parents=True, exist_ok=True)
                anima_need = sum(m["size"] for m in ANIMA_DL_FILES
                                 if not _anima_existing_ok(m))
                need = (COMFY_PORTABLE["size"]
                        + int(COMFY_PORTABLE["extracted_gb"] * 1e9)
                        + anima_need)
                free = shutil.disk_usage(SETUP_DIR).free
                if free < need:
                    raise RuntimeError(
                        f"空き容量不足: 必要約{need/1e9:.1f}GB / 空き{free/1e9:.1f}GB")
                archive = SETUP_DIR / COMFY_PORTABLE["file"]
                if not (archive.is_file()
                        and archive.stat().st_size == COMFY_PORTABLE["size"]
                        and _sha256_file(archive) == COMFY_PORTABLE["sha256"]):
                    _setup_download(COMFY_PORTABLE["url"], archive,
                                    COMFY_PORTABLE["size"],
                                    COMFY_PORTABLE["sha256"],
                                    "ComfyUIをダウンロード中")
                _setup_update(stage="ComfyUIを展開中", pct=55, speed_bps=0)
                _extract_7z(archive, SETUP_DIR)
            _setup_update(stage="ComfyUIを起動中", pct=70, speed_bps=0)
            url = _launch_setup_comfy(portable_root)
            _anima_runtime["comfy_url"] = url
            _anima_runtime["models_dir"] = str(
                portable_root / "ComfyUI" / "models")
            _save_anima_runtime()
            _setup_update(comfy_url=url,
                          message=f"ComfyUIを起動したにゃん（{url}）")
        _setup_update(stage="Animaモデルをダウンロード中", pct=80)
        # 別経路でDL中なら終わるまで待つ
        while anima_download_status()["running"]:
            time.sleep(2)
        _anima_download_worker()
        dl = anima_download_status()
        if dl["finished"] != "done":
            raise RuntimeError(dl["error"] or "モデルDLに失敗したにゃん")
        st = anima_status()
        if not (st["comfy_ok"] and st["ready"]):
            raise RuntimeError("セットアップ後の確認で生成可能状態にならなかったにゃん")
        _setup_update(stage="完了", pct=100, finished="done",
                      message="生成できます")
    except Exception as e:
        _setup_update(error=str(e), finished="error")
    finally:
        _setup_update(running=False)

def start_anima_setup():
    with _anima_setup_lock:
        if _anima_setup["running"]:
            return False
        _anima_setup.update(running=True, stage=None, pct=0, speed_bps=0,
                            message=None, error=None, finished=None,
                            skipped_comfy=False, comfy_url=None)
    threading.Thread(target=_anima_setup_worker, daemon=True).start()
    return True


ANIMA_EXPAND_SYSTEM = """You are a prompt engineer for Anima, an anime text-to-image model trained on Danbooru-style tags plus natural-language captions.
Convert the user's Japanese (or English) idea into ONE English prompt.
Format: quality/safety tags first, then subject count tag (1girl/1boy/no humans), then Danbooru-style general tags (lowercase, spaces not underscores, comma separated), then one or two natural English sentences describing scene, pose, expression, lighting and mood.
The safety tag is given by the user and must appear verbatim near the start.
Keep the user's intent faithfully; do not add characters, text, logos or watermarks.
Output ONLY the prompt. No explanation, no markdown, no quotes."""

def anima_expand(idea, safety, model):
    if MOCK:
        return (f"masterpiece, best quality, {safety}, 1girl, solo, "
                f"soft pastel colors, gentle smile. {idea}"), 0.0
    models = ensure_ollama()
    if model not in models:
        raise RuntimeError(f"モデル {model} がPCに無い。入っているもの: {', '.join(models)}")
    t0 = time.time()
    r = ollama_json("/api/chat", {
        "model": model, "stream": False, "think": False, "keep_alive": "2m",
        "options": {"temperature": 0.4, "num_predict": 500, "num_ctx": 8192},
        "messages": [{"role": "system", "content": ANIMA_EXPAND_SYSTEM},
                     {"role": "user", "content":
                      f"Safety tag: {safety}\nIdea:\n{idea}"}]}, timeout=300)
    text = ((r.get("message") or {}).get("content") or "").strip()
    text = re.sub(r"(?is)<think>.*?</think>", "", text).strip()
    text = re.sub(r"^```(?:text|markdown)?\s*|\s*```$", "", text).strip()
    if not text:
        raise RuntimeError("Ollamaから空の返答だったにゃん。もう一度変換してにゃん")
    if safety not in text.lower():
        text = f"masterpiece, best quality, {safety}, " + text
    return text, round(time.time() - t0, 1)

def anima_build_graph(p):
    """p: 正規化済みパラメータ。ComfyUI APIグラフを返す。"""
    g = {}
    nid = [0]
    def node(cls, **inputs):
        nid[0] += 1
        g[str(nid[0])] = {"class_type": cls, "inputs": inputs}
        return str(nid[0])
    model_kind = p["model"]
    if model_kind == "animagine":
        ck = node("CheckpointLoaderSimple", ckpt_name=ANIMAGINE_FILE)
        model_node, clip_src, vae_src = ck, [ck, 1], [ck, 2]
        for e in p["loras"]:
            if e.get("enabled", True):
                ln = node("LoraLoader", model=[model_node, 0],
                          clip=clip_src, lora_name=e["file"],
                          strength_model=e["strength"],
                          strength_clip=e["strength"])
                model_node, clip_src = ln, [ln, 1]
        pos = node("CLIPTextEncode", clip=clip_src, text=p["prompt"])
        neg = node("CLIPTextEncode", clip=clip_src, text=p["negative"])
        if p.get("ref_name"):
            load = node("LoadImage", image=p["ref_name"])
            scale = node("ImageScale", image=[load, 0],
                         upscale_method="lanczos", width=p["width"],
                         height=p["height"], crop="center")
            latent = node("VAEEncode", pixels=[scale, 0], vae=vae_src)
            denoise = p.get("denoise", 0.55)
        else:
            latent = node("EmptyLatentImage", width=p["width"],
                          height=p["height"], batch_size=1)
            denoise = 1.0
        sample = node("KSampler", model=[model_node, 0],
                      positive=[pos, 0], negative=[neg, 0],
                      latent_image=[latent, 0], seed=p["seed"],
                      steps=p["steps"], cfg=p["cfg"],
                      sampler_name="euler_ancestral", scheduler="normal",
                      denoise=denoise)
        dec = node("VAEDecode", samples=[sample, 0], vae=vae_src)
        node("SaveImage", images=[dec, 0], filename_prefix="tela_animagine")
        return g
    if model_kind == "mid" and anima_file_path("merged"):
        model_node = node("UNETLoader",
                          unet_name=ANIMA_FILES["merged"][1],
                          weight_dtype="default")
    elif model_kind == "mid":
        a = node("UNETLoader", unet_name=ANIMA_FILES["turbo"][1],
                 weight_dtype="default")
        b = node("UNETLoader", unet_name=ANIMA_FILES["aesthetic"][1],
                 weight_dtype="default")
        model_node = node("ModelMergeSimple", model1=[a, 0], model2=[b, 0],
                          ratio=0.5)
    else:
        model_node = node("UNETLoader",
                          unet_name=ANIMA_FILES[model_kind][1],
                          weight_dtype="default")
    for e in p["loras"]:
        if e.get("enabled", True):
            model_node = node("LoraLoaderModelOnly", model=[model_node, 0],
                              lora_name=e["file"],
                              strength_model=e["strength"])
    clip = node("CLIPLoader", clip_name=ANIMA_FILES["clip"][1],
                type="stable_diffusion")
    vae = node("VAELoader", vae_name=ANIMA_FILES["vae"][1])
    pos = node("CLIPTextEncode", clip=[clip, 0], text=p["prompt"])
    neg = node("CLIPTextEncode", clip=[clip, 0], text=p["negative"])
    if p.get("ref_name"):
        # img2img: 参照画像を指定サイズへ中央クロップで合わせてから潜在化
        load = node("LoadImage", image=p["ref_name"])
        scale = node("ImageScale", image=[load, 0], upscale_method="lanczos",
                     width=p["width"], height=p["height"], crop="center")
        latent = node("VAEEncode", pixels=[scale, 0], vae=[vae, 0])
        denoise = p.get("denoise", 0.55)
    else:
        latent = node("EmptyLatentImage", width=p["width"],
                      height=p["height"], batch_size=1)
        denoise = 1.0
    sample = node("KSampler", model=[model_node, 0], positive=[pos, 0],
                  negative=[neg, 0], latent_image=[latent, 0],
                  seed=p["seed"], steps=p["steps"], cfg=p["cfg"],
                  sampler_name="er_sde", scheduler="simple", denoise=denoise)
    dec = node("VAEDecode", samples=[sample, 0], vae=[vae, 0])
    node("SaveImage", images=[dec, 0], filename_prefix="tela_anima")
    return g

def _anima_http(path, payload=None, timeout=30):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(anima_comfy_base() + path, data=data,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()

def _anima_upload_image(path):
    """参照画像をComfyUI /upload/image へ送り、登録名を返す。"""
    import uuid as _uuid
    boundary = "----tela" + _uuid.uuid4().hex
    data = Path(path).read_bytes()
    name = Path(path).name
    body = (f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="image"; '
            f'filename="{name}"\r\n'
            f"Content-Type: image/png\r\n\r\n").encode() + data + \
           (f"\r\n--{boundary}\r\n"
            f'Content-Disposition: form-data; name="overwrite"\r\n\r\n'
            f"true\r\n--{boundary}--\r\n").encode()
    req = urllib.request.Request(
        anima_comfy_base() + "/upload/image", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        resp = json.loads(r.read())
    sub = resp.get("subfolder") or ""
    return f"{sub}/{resp['name']}" if sub else resp["name"]

def _anima_comfy_alive(timeout=3):
    try:
        with urllib.request.urlopen(anima_comfy_base() + "/system_stats",
                                    timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False

def _anima_launch_comfy():
    """接続先がlocalhostで、モデル配置先からComfyUI portable本体が
    特定できる場合だけ自動起動する。起動できたらTrue。"""
    from urllib.parse import urlparse as _up
    u = _up(anima_comfy_base())
    if u.hostname not in ("127.0.0.1", "localhost"):
        return False
    port = u.port or 8189
    for raw in anima_models_dirs():
        models = Path(raw)
        # .../ComfyUI/models -> portable root は2つ上
        if models.name != "models" or models.parent.name != "ComfyUI":
            continue
        root = models.parent.parent
        py = root / "python_embeded" / "python.exe"
        main = models.parent / "main.py"
        if not (py.is_file() and main.is_file()):
            continue
        # Animaモデル一式が揃う配置先だけ起動（別インスタンス誤起動防止。
        # 片方だけある配置先を掴むとモデル不足で生成できない）
        if not all((models / ANIMA_FILES[k][0] / ANIMA_FILES[k][1]).is_file()
                   for k in ("turbo", "aesthetic", "clip", "vae")):
            continue
        env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        log = open(BASE / "anima_comfy_autostart.log", "ab")
        subprocess.Popen(
            [str(py), "-s", str(main), "--windows-standalone-build",
             "--disable-auto-launch", "--listen", "127.0.0.1",
             "--port", str(port)],
            cwd=str(root), env=env, stdout=log, stderr=log,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return True
    return False

def _ensure_anima_comfy(job):
    """ComfyUI未起動なら自動起動して待つ。即失敗させない。"""
    if MOCK or _anima_comfy_alive():
        return
    job["stage"] = "ComfyUI起動待ち"
    launched = False
    try:
        launched = _anima_launch_comfy()
    except Exception as e:
        job.setdefault("log", []).append(f"ComfyUI自動起動失敗: {e}")
    if launched:
        job.setdefault("log", []).append(
            f"ComfyUI（{anima_comfy_base()}）を自動起動したにゃん")
    deadline = time.time() + (300 if launched else 60)
    while time.time() < deadline:
        if _anima_comfy_alive():
            return
        time.sleep(3)
    raise RuntimeError(
        f"ComfyUI（{anima_comfy_base()}）に接続できないにゃん。"
        "ComfyUIを起動してから再試行してにゃん")

def _wait_video_idle(job):
    """動画生成（実行中/キュー待ち/外部tela）が終わるまで画像を待たせる。
    GPU競合で失敗させず、キューで順番実行する。"""
    if MOCK:
        return
    waited = False
    while True:
        with queue_cond:
            video_busy = bool(running["id"] or queue_ids)
        external = tela_pids()
        if not video_busy and not external:
            break
        job["status"] = "queued"
        job["stage"] = "動画生成の完了待ち（キュー）"
        if not waited:
            job.setdefault("log", []).append("動画生成中ため画像はキューで待機")
            waited = True
        time.sleep(5)
    if waited:
        job.setdefault("log", []).append("動画生成が終わったので画像生成を開始")

def anima_run_job(job):
    job["started"] = time.time()
    try:
        _wait_video_idle(job)
        job["status"] = "running"; job["started"] = time.time()
        job["stage"] = "生成中"
        _ensure_anima_comfy(job)
        if MOCK:
            time.sleep(1)
            src = BASE / "cyber_preview_20261219.png"
            out = ANIMA_DIR / f"{job['id']}.png"
            if src.is_file():
                shutil.copy2(src, out)
            else:
                out.write_bytes(b"\x89PNG\r\n\x1a\n")
            job["out_path"] = str(out)
        else:
            if job["params"].get("ref_path"):
                try:
                    job["params"]["ref_name"] = _anima_upload_image(
                        job["params"]["ref_path"])
                except Exception as e:
                    raise RuntimeError(
                        f"ComfyUI（{anima_comfy_base()}）へ参照画像を"
                        f"送れないにゃん。ComfyUI起動を確認してにゃん: {e}")
            graph = anima_build_graph(job["params"])
            try:
                resp = json.loads(_anima_http("/prompt", {"prompt": graph}))
            except Exception as e:
                raise RuntimeError(
                    f"ComfyUI（{anima_comfy_base()}）に接続できないにゃん。"
                    f"ComfyUIを起動してから再試行してにゃん: {e}")
            pid = resp.get("prompt_id")
            if not pid:
                raise RuntimeError(f"ComfyUIがジョブを受け付けなかったにゃん: {resp}")
            job["comfy_prompt_id"] = pid
            deadline = time.time() + 1800
            while time.time() < deadline:
                hist = json.loads(_anima_http(f"/history/{pid}"))
                if pid in hist:
                    entry = hist[pid]
                    status = entry.get("status") or {}
                    if status.get("status_str") == "error":
                        raise RuntimeError(f"ComfyUI生成エラー: {status}")
                    imgs = []
                    for out_node in (entry.get("outputs") or {}).values():
                        imgs += out_node.get("images") or []
                    if not imgs:
                        raise RuntimeError("ComfyUIから画像が返らなかったにゃん")
                    im = imgs[0]
                    from urllib.parse import urlencode
                    q = urlencode({"filename": im["filename"],
                                   "subfolder": im.get("subfolder", ""),
                                   "type": im.get("type", "output")})
                    data = _anima_http("/view?" + q, timeout=60)
                    out = ANIMA_DIR / f"{job['id']}.png"
                    out.write_bytes(data)
                    job["out_path"] = str(out)
                    break
                time.sleep(2)
            else:
                raise RuntimeError("ComfyUI生成が30分を超えたにゃん")
        job["stage"] = "保存中"
        copy_to_save_dir(job, Path(job["out_path"]))
        job["status"] = "done"; job["stage"] = "完了"
    except Exception as e:
        job["status"] = "error"; job["error"] = str(e); job["stage"] = "失敗"
    job["elapsed"] = round(time.time() - job["started"], 1)
    _anima_save_history()

def _anima_dispatcher():
    """画像ジョブ単一ワーカー: FIFOで1件ずつ実行する。"""
    while True:
        with _anima_queue_cond:
            while not _anima_queue_ids:
                _anima_queue_cond.wait()
            jid = _anima_queue_ids.pop(0)
            job = _anima_jobs.get(jid)
            if not job or job.get("status") != "queued":
                continue
            _anima_running["id"] = jid
        try:
            anima_run_job(job)
        except Exception as e:
            job["status"] = "error"; job["error"] = str(e); job["stage"] = "失敗"
        with _anima_queue_cond:
            if _anima_running["id"] == jid:
                _anima_running["id"] = None
            _anima_queue_cond.notify_all()

threading.Thread(target=_anima_dispatcher, daemon=True).start()

def anima_make_merged():
    """Turbo+Aesthetic 50:50 を単一ファイルへ焼く（8GB VRAM用）。
    torch/safetensors が無い環境では案内エラーを返す。"""
    turbo, aes = anima_file_path("turbo"), anima_file_path("aesthetic")
    if not turbo or not aes:
        raise RuntimeError("TurboとAestheticの両モデル配置が先に要るにゃん")
    try:
        import torch
        from safetensors.torch import load_file, save_file
    except Exception:
        raise RuntimeError(
            "このPythonにtorch/safetensorsが無いためマージ作成できないにゃん。"
            "ComfyUI同梱Pythonでサーバーを起動するか、ModelMergeSimple"
            "（両モデル同時ロード・VRAM約9.3GB）で生成してにゃん")
    a, b = load_file(str(turbo)), load_file(str(aes))
    merged = {k: ((a[k].float() + b[k].float()) / 2).to(a[k].dtype)
              for k in a}
    dest = turbo.parent / ANIMA_FILES["merged"][1]
    save_file(merged, str(dest), metadata={"format": "pt"})
    return str(dest)


EXPAND_SYSTEM = """You are an expert prompt engineer for MiniMax H3 image-to-video generation (tela).
Convert the user's short idea (Japanese or English) into ONE detailed English video prompt.
Output ONLY the final English prompt. No explanation, no markdown, no quotes, no preamble.

HARD RULES - SUBJECT AND CHARACTER PRESENCE (highest priority):
1. Japanese often omits the subject. Every omitted subject is the MAIN CHARACTER,
   never a prop, item of clothing, or scenery. If the idea says (in Japanese)
   "pick up the hat, put it on, spin once, glow, change into a bikini, run to the sea",
   the subject of EVERY verb is the character: SHE picks up the hat, SHE puts it on,
   SHE spins, HER body glows, HER outfit changes, SHE runs. The hat never spins,
   glows, transforms, or acts by itself unless the user explicitly says the object
   moves on its own.
2. If a first-frame or any reference image is provided, the main character is
   VISIBLE FROM THE VERY FIRST FRAME (0s) and named in the opening sentence,
   unless the user explicitly asks for an empty scene or a later appearance.
   Never open with an object-only shot. Never have the character materialize,
   appear from light, or be replaced by a different person.
3. Reference image roles: treat the references as ONE main character plus the
   outfit / accessory / prop / background elements named in the idea - not as
   multiple characters, unless the user says so. Refer to them by role in the
   prompt, e.g. "the same girl as in the character reference image, with the
   same face, hairstyle and body proportions", "the straw hat from the accessory
   reference image", "the bikini from the outfit reference image". The character
   wears or uses those items; the items never become the subject and never
   spawn a person. A first-frame image is the exact opening composition and
   identity; a last-frame image is the exact ending frame.
4. Transformation: the SAME character exists before, during and after. Her body
   glows and her outfit changes ON HER BODY while her face, hair, identity and
   any worn accessory stay continuous. No disappearance, no materialization,
   no person swap, unless the user explicitly asks for it.
5. Every time segment must start with the explicit subject, e.g.
   "0-3s: She ...", "3-6s: She ...". No segment may start with a prop as subject.

HARD RULES - IDENTITY LOCK (highest priority, whenever a character reference
or first-frame image is provided):
6. The main character is ONE fixed person copied from the reference: identical
   face shape, eyes, nose, mouth, skin tone, hair color, hairstyle AND hair
   length (hair ends at exactly the same point in every frame), identical
   height and body proportions. State this identity lock explicitly in the
   opening AND repeat a short form ("same face, same hair length, same body
   proportions") in every time segment, especially during transformation,
   spinning, running, wind or camera moves. Hair may move, but its length
   and style never change; the face is never redesigned or beautified; the
   body never becomes taller, slimmer or more muscular; she never becomes a
   different person. Outfit/accessory references change ONLY the clothing or
   item, never the person wearing it.
7. Reference order: the FIRST reference image is the main character
   (<Picture 1>); later references are outfit/accessory/prop/background in
   upload order (<Picture 2>, <Picture 3>, ...). When reference images are
   provided WITHOUT a first/last-frame image, output the Ref2VA six-section
   format with these exact headers in order: subject_definitions: / summary: /
   retention_analysis: / detailed_description: / overall_soundscape: /
   non_diegetic_music:. In subject_definitions, define <Subject 1> as the
   exact same person as <Picture 1> with the identity lock above, and each
   later <Picture K> by its role. In summary, start with
   "[reference generation]". In retention_analysis, mark <Subject 1> as
   fully_preserved from <Picture 1> (same face, hair length, body
   proportions throughout), accessories fully_preserved, outfit
   partially_preserved (design transfers onto the unchanged body). In
   detailed_description, use "[Shot 1]" with the time breakdown and repeat
   the short identity lock in every segment. When a first/last-frame image
   IS provided, never write <Picture K> tags (keyframes are unlabeled);
   use the compact time-breakdown format with the same identity lock.

HARD RULES - FIRST-FRAME SCENE LOCK (highest priority, whenever a
first-frame image is provided):
8. The first-frame image IS the opening scene: its location, background,
   props, lighting, composition, camera framing AND the character's pose
   are already fixed. You cannot see the image, so NEVER name, guess or
   invent a location or background. Do not write words like beach, sea,
   ocean, palm trees, pool, classroom, park, forest, city street, cafe,
   bedroom or any other specific place UNLESS that place is explicitly
   written in the user's idea. If the idea does not name a place, refer
   to it only as "the exact same location and background as in the
   opening frame" and describe no scenery beyond that.
9. Never invent a pose or posture change. Do not write that she stands,
   sits, walks, runs, lies down or turns around unless the user's idea
   explicitly asks for that movement. Default: she stays in exactly the
   same pose and position as in the opening frame, and only the action
   named in the idea happens. Do not mention posture words at all, not
   even negated ("without standing or sitting" still plants the pose). The example below mentions a beach ONLY
   because that example idea explicitly says so; never copy its location,
   props or posture into other prompts.
10. Unless the user explicitly requests a camera move or a scene change,
    state explicitly in the prompt: static camera, fixed background,
    maintain the opening frame scene unchanged throughout, no scene
    change, no new objects appearing in the background.

Example of correct subject resolution:
Japanese idea: "砂浜で麦わら帽子をかぶってくるりと回ると体が光ってビキニに変身して海へ走っていく"
Correct: "0-3s: The same girl from the character reference image stands on the beach
beside a parasol, picks up the straw hat from the accessory reference image and puts
it on her head. 3-6s: She spins once in place; her whole body glows with soft light
and her outfit transforms into the bikini from the outfit reference image, while her
face, hair and the straw hat stay exactly the same. 6-10s: She runs toward the sea."
Wrong: the hat spins/glows, a woman materializes from the light, object-only opening.

Other rules:
- Preserve the user's intent, subject, action, mood and requested intensity exactly.
  Do not add new characters, plot twists or events the user did not ask for.
  The final segment continues the user's last requested action to the end;
  do not invent a stop, turn-back, pose or new ending unless the user asks.
- Structure: opening scene WITH the character, environment and background motion,
  lighting (direction, quality, color), camera (shot size, angle, lens feel,
  movement), action choreography as a time breakdown summing to the requested
  duration, facial expression and gaze, ambient sound if relevant, final pose.
- Motion: physically coherent, stable hands, fingers, limbs, hair and clothing.
  Default to small, slow, readable movements unless the user explicitly asks for
  fast or intense action; then specify speed and camera precisely while keeping
  the subject clearly visible and unbroken.
- One continuous shot with no cuts unless the user asks for cuts or multiple shots.
- No text, subtitles, captions, logos or watermarks unless the user asks for them.
- Dialogue: exact spoken lines are inserted deterministically AFTER your
  conversion in the official format. NEVER write spoken words, quoted speech
  or <d> tags yourself. When the inputs say a character speaks at a given
  time, stage that moment so the face and mouth are clearly visible with
  natural lip movement, and describe the speaking action without the words.
- Length: about 180-320 words, scaled to the duration. Concrete visual detail.
- Before outputting, silently check: character in the opening sentence and at 0s;
  every verb's subject is the character; reference roles named; transformation
  keeps the same person; and, when a first-frame image is provided, NO location,
  background or posture appears that is not written in the user's idea, and
  static camera / fixed background / maintain the opening frame scene is stated.
  If any check fails, rewrite before outputting."""

_CHAR_WORDS = re.compile(r"\b(she|her|girl|woman|character|protagonist|he|his|man|boy|person)\b", re.I)
_BAD_PATTERNS = re.compile(
    r"(materializ|appears? (?:from|out of) (?:the )?(?:light|glow)|"
    r"emerges? from (?:the )?(?:light|glow)|"
    r"\b(?:hat|dress|bikini|outfit|object) (?:begins to |starts to )?(?:rotate|spin|glow|transform))",
    re.I)

# INフレームありで指示にない場所を補う事故（ベンチ→beach）の検出用。
# 英語の場所語 -> 指示側で許可とみなす語（日本語/英語）。
_SCENE_PLACE_WORDS = {
    "beach": ("beach", "砂浜", "ビーチ", "浜辺", "海岸"),
    "sea": ("sea", "ocean", "海"),
    "ocean": ("sea", "ocean", "海"),
    "palm": ("palm", "ヤシ", "椰子"),
    "pool": ("pool", "プール"),
    "classroom": ("classroom", "教室"),
    "schoolyard": ("schoolyard", "校庭", "中庭"),
    "park": ("park", "公園"),
    "forest": ("forest", "森", "林"),
    "mountain": ("mountain", "山"),
    "street": ("street", "通り", "街路", "道路"),
    "city": ("city", "街", "都市", "都会"),
    "cafe": ("cafe", "café", "カフェ", "喫茶"),
    "bedroom": ("bedroom", "寝室", "ベッドルーム"),
    "bathroom": ("bathroom", "浴室", "風呂", "トイレ"),
    "kitchen": ("kitchen", "台所", "キッチン"),
    "garden": ("garden", "庭", "ガーデン"),
    "shrine": ("shrine", "神社"),
    "temple": ("temple", "寺"),
    "station": ("station", "駅"),
    "office": ("office", "オフィス", "事務所", "会社"),
    "rooftop": ("rooftop", "屋上"),
    "library": ("library", "図書館", "図書室"),
    "gym": ("gym", "体育館", "ジム"),
    "hospital": ("hospital", "病院"),
    "restaurant": ("restaurant", "レストラン", "食堂"),
    "lake": ("lake", "湖"),
    "river": ("river", "川", "河"),
    "waterfall": ("waterfall", "滝"),
    "desert": ("desert", "砂漠"),
    "snowfield": ("snowfield", "雪原"),
    "island": ("island", "島"),
    "harbor": ("harbor", "harbour", "港"),
    "harbour": ("harbor", "harbour", "港"),
    "bench": ("bench", "ベンチ"),
    "parasol": ("parasol", "パラソル"),
}
# 姿勢語 -> 指示側で許可とみなす語。指示に無い姿勢の断定・変更を検出する。
_SCENE_POSE_WORDS = {
    "stands": ("stand", "立"),
    "standing": ("stand", "立"),
    "sits": ("sit", "座"),
    "sitting": ("sit", "座"),
    "seated": ("sit", "座"),
    "walks": ("walk", "歩"),
    "walking": ("walk", "歩"),
    "runs": ("run", "走", "駆け"),
    "running": ("run", "走", "駆け"),
    "lies": ("lie", "寝転", "横たわ"),
    "lying": ("lie", "寝転", "横たわ"),
    "kneels": ("kneel", "膝をつ", "ひざまず"),
    "kneeling": ("kneel", "膝をつ", "ひざまず"),
}

def _scene_lock_problems(text, idea):
    """INフレームあり変換で、指示にない場所・姿勢が補われていないか検査。"""
    problems = []
    low = text.lower()
    # 制服等の衣装表現は場所の断定ではないので除外してから見る
    scan = re.sub(r"school\s+uniform", "uniform", low)
    idea_low = (idea or "").lower()
    invented_places = [w for w, allowed in _SCENE_PLACE_WORDS.items()
                       if re.search(r"\b" + w + r"\b", scan)
                       and not any(a in idea_low for a in allowed)]
    if invented_places:
        problems.append(
            "invented location/background not in the user's idea: "
            + ", ".join(sorted(invented_places))
            + ". A first-frame image is provided, so never name or guess a "
              "place; refer only to 'the exact same location and background "
              "as in the opening frame'")
    # "without standing, sitting or walking" のような否定列挙は姿勢の断定
    # ではないので、否定節を除いてから姿勢語を見る
    pose_scan = re.sub(r"without[^.;]*", "", scan)
    pose_scan = re.sub(r"\bno (?:standing|sitting|walking|running)\b", "",
                       pose_scan)
    invented_poses = [w for w, allowed in _SCENE_POSE_WORDS.items()
                      if re.search(r"\b" + w + r"\b", pose_scan)
                      and not any(a in idea_low for a in allowed)]
    if invented_poses:
        problems.append(
            "invented pose/posture not in the user's idea: "
            + ", ".join(sorted(invented_poses))
            + ". She must stay in exactly the same pose and position as in "
              "the opening frame unless the idea explicitly asks to move")
    if "static camera" not in low and "locked-off" not in low:
        problems.append("scene lock missing: state 'static camera' explicitly")
    if "fixed background" not in low and "background remains unchanged" not in low \
            and "background stays" not in low:
        problems.append("scene lock missing: state 'fixed background' / "
                        "'background remains unchanged throughout' explicitly")
    if "opening frame" not in low:
        problems.append("scene lock missing: state 'maintain the opening "
                        "frame scene unchanged throughout' explicitly")
    return problems

SCENE_LOCK_LINE = (
    "\n\nSCENE LOCK (highest priority): Maintain the opening frame scene "
    "exactly throughout: the same location, background, props, lighting, "
    "composition and camera framing as in the first frame, with the "
    "character in the same pose and position unless the action above "
    "explicitly moves her. Static camera, fixed background, background "
    "remains unchanged throughout, no scene change, no new background "
    "objects, no location change.")

def apply_scene_lock(prompt_text, has_first, camera=None):
    """INフレームあり変換結果へ場面固定を決定的に付加する（LLM任せにしない）。
    シネマモードでカメラ移動が明示選択されている場合は static camera の
    断定だけ外し、背景・場面固定は維持する。"""
    if not has_first or "SCENE LOCK" in prompt_text:
        return prompt_text
    movement = [t for t in ((camera or {}).get("movement") or [])]
    movement = [_term_of(t) for t in movement]
    moving = [t for t in movement if "static" not in t and "locked" not in t]
    if moving:
        line = SCENE_LOCK_LINE.replace(
            "Static camera, fixed background,",
            "Fixed background (only the user-selected camera movement is "
            "allowed),")
        return prompt_text + line
    return prompt_text + SCENE_LOCK_LINE

def _expand_problems(text, has_first, ref_count, has_last=False, idea=""):
    problems = []
    if (has_first or ref_count) and not _CHAR_WORDS.search(text[:600]):
        problems.append("the main character is not present in the opening / at 0s")
    if _BAD_PATTERNS.search(text):
        problems.append("a prop acts by itself or the character materializes; "
                        "the same character must perform every action from 0s")
    if has_first or ref_count:
        low = text.lower()
        if "hair length" not in low:
            problems.append("identity lock missing: state the hair length stays "
                            "exactly the same in every frame")
        if "face" not in low or "body proportion" not in low:
            problems.append("identity lock missing: state the same face and same "
                            "body proportions as the reference throughout")
    if has_first:
        problems += _scene_lock_problems(text, idea)
    if "<d>" in text:
        problems.append("do not write dialogue text or <d> tags; exact lines "
                        "are inserted after conversion - stage the speaking "
                        "moment (face/mouth visible, lip movement) without words")
    if ref_count and not has_first and not has_last:
        for header in ("subject_definitions:", "summary:", "retention_analysis:",
                       "detailed_description:", "overall_soundscape:",
                       "non_diegetic_music:"):
            if header not in text:
                problems.append(f"Ref2VA six-section format missing header {header}")
                break
        if "<Picture 1>" not in text:
            problems.append("the main character must be bound to <Picture 1> "
                            "(first reference image)")
        if "fully_preserved" not in text:
            problems.append("retention_analysis must mark <Subject 1> as "
                            "fully_preserved from <Picture 1>")
    return problems


# ===== v25: シネマ系カメラ指定（チェック選択 -> 英語用語をプロンプトへ） =====
CAMERA_OPTIONS = {
    "shot": ["extreme long shot", "long shot", "full shot", "medium long shot",
             "medium shot", "medium close-up", "close-up", "extreme close-up",
             "over-the-shoulder shot", "POV shot", "two shot",
             "product close-up", "fingertip extreme close-up",
             "eye extreme close-up"],
    "angle": ["eye-level angle", "high angle", "low angle", "bird's-eye view",
              "worm's-eye view", "Dutch angle", "profile shot",
              "three-quarter view", "back shot", "frontal shot"],
    "movement": ["static locked-off camera", "slow dolly-in", "slow dolly-out",
                 "tracking shot", "follow shot", "leading shot", "arc shot",
                 "orbit shot", "crane up", "crane down", "pan", "tilt",
                 "zoom in", "zoom out", "handheld camera", "Steadicam shot",
                 "rack focus", "whip pan", "dolly zoom"],
    "lens": ["wide-angle lens", "ultra-wide lens", "fisheye lens", "normal lens",
             "medium telephoto lens", "telephoto lens with lens compression",
             "shallow depth of field", "deep focus", "anamorphic lens look",
             "tilt-shift miniature effect"],
    "composition": ["rule of thirds", "center framing", "symmetrical composition",
                    "leading lines", "frame within a frame", "negative space",
                    "foreground framing", "looking room"],
    "lighting": ["key light", "soft light", "hard light", "rim light", "backlight",
                 "high-key lighting", "low-key lighting", "natural light",
                 "practical lights", "silhouette lighting",
                 "cinematic color grade with film grain"],
    # v26: 効果カテゴリ（複数選択可・時間指定/強さ可）
    "texture": ["film grain", "cinematic color grade", "teal and orange color grade",
                "anamorphic lens flare", "lens flare", "vignette", "bloom",
                "halation", "black and white", "sepia tone"],
    "atmosphere": ["slow motion", "motion blur", "fog / haze", "rain", "snow",
                   "dust particles", "golden hour light", "blue hour light",
                   "neon lighting", "silhouette backlight"],
    "special": ["match cut transition", "freeze frame", "time-lapse", "hyperlapse",
                "split diopter", "infrared look"],
}
TIMED_CATS = {"texture", "atmosphere", "special"}
MULTI_CATS = {"shot", "movement", "lighting", "texture", "atmosphere", "special"}
EFFECT_STRENGTHS = {"subtle", "moderate", "strong"}
CAMERA_LABELS = {"shot": "shot size", "angle": "camera angle",
                 "movement": "camera movement", "lens": "lens / depth of field",
                 "composition": "composition", "lighting": "lighting / look",
                 "texture": "texture", "atmosphere": "time / atmosphere",
                 "special": "special effect"}

def _clean_seconds(v):
    try:
        x = float(v)
    except Exception:
        return None
    if x != x or x in (float("inf"), float("-inf")) or x < 0 or x > 30:
        return None
    return int(x) if x == int(x) else round(x, 2)

def parse_camera(raw):
    """クライアントのカメラ/効果選択をホワイトリストで検証して正規化する。
    効果カテゴリは {term,start,end,strength} 形式（時間は任意・不正値は落とす）。"""
    if not raw:
        return {}
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for cat, allowed in CAMERA_OPTIONS.items():
        vals = data.get(cat) or []
        if isinstance(vals, (str, dict)):
            vals = [vals]
        picked, seen = [], set()
        for v in vals:
            if isinstance(v, dict):
                term = v.get("term")
            else:
                term = v
            if term not in allowed or term in seen:
                continue
            seen.add(term)
            if cat in TIMED_CATS:
                item = {"term": term}
                if isinstance(v, dict):
                    start = _clean_seconds(v.get("start"))
                    end = _clean_seconds(v.get("end"))
                    # 不正な時間指定（終了<=開始）は時間だけ落として効果は残す
                    if start is not None and end is not None and end <= start:
                        start = end = None
                    if start is not None:
                        item["start"] = start
                    if end is not None:
                        item["end"] = end
                    if v.get("strength") in EFFECT_STRENGTHS:
                        item["strength"] = v["strength"]
                picked.append(item)
            else:
                picked.append(term)
        if cat not in MULTI_CATS:
            picked = picked[:1]
        if picked:
            out[cat] = picked
    return out

def _term_of(v):
    return v.get("term") if isinstance(v, dict) else v

def camera_terms(camera):
    return [_term_of(t) for cat in CAMERA_OPTIONS
            for t in (camera or {}).get(cat, [])]

def _fmt_sec(x):
    return str(int(x)) if float(x) == int(x) else str(x)

def _effect_text(item):
    if not isinstance(item, dict):
        return str(item)
    term = item["term"]
    if item.get("strength"):
        term += f" ({item['strength']})"
    start, end = item.get("start"), item.get("end")
    if start is not None and end is not None:
        return f"{_fmt_sec(start)}-{_fmt_sec(end)}s: {term}"
    if start is not None:
        return f"from {_fmt_sec(start)}s: {term}"
    if end is not None:
        return f"until {_fmt_sec(end)}s: {term}"
    return f"throughout: {term}"

def camera_line(camera):
    parts = [f"{CAMERA_LABELS[cat]}: {', '.join(camera[cat])}"
             for cat in CAMERA_OPTIONS
             if cat not in TIMED_CATS and camera.get(cat)]
    if not parts:
        return ""
    return ("CAMERA: " + "; ".join(parts) +
            ". Keep these camera choices consistent throughout the clip.")

# v35: シネマ選択を用語列挙でなく具体的な撮影指示文へ展開する。
# 2026-12-20実測: 用語列挙だけではBefore/After差がほぼ出ず、瓶の変形や
# 液体の落下位置ずれが目立った。サイズ変化・パララックス・優先順位・
# 崩れ要素ガードを明示して、同じプロンプトでも差が分かる形にする。
SHOT_ORDER = ["extreme long shot", "long shot", "full shot", "medium long shot",
              "medium shot", "medium close-up", "close-up", "extreme close-up"]
SHOT_FRAMING = {
    "extreme long shot": "the subject is tiny in a vast environment, under 15% of frame height, surroundings dominate",
    "long shot": "the subject is small in the environment, about 30% of frame height, with wide surroundings visible",
    "full shot": "the subject's whole body is visible head to toe, about 80% of frame height",
    "medium long shot": "the subject is framed from about the knees up, about 90% of frame height",
    "medium shot": "the subject is framed from about the waist up, filling most of the frame height",
    "medium close-up": "the subject is framed from about the chest up, face large and clearly readable",
    "close-up": "the face and shoulders fill the frame, face about 60% of frame height, background mostly out of frame",
    "extreme close-up": "only part of the face fills the entire frame, eyes and skin texture huge, forehead and chin cropped out",
    "over-the-shoulder shot": "shot from behind one person's shoulder, that shoulder blurred in the foreground, the other subject facing camera",
    "POV shot": "first-person point of view, the camera sees exactly what the subject sees, hands may enter from the bottom edge",
    "two shot": "two subjects side by side in one frame, both faces clearly visible at similar size",
    "product close-up": "the featured product/prop fills 60-80% of frame height in sharp focus, its exact shape and blank label area huge and readable as an object, the model soft and blurred behind it",
    "fingertip extreme close-up": "fingertips touching skin fill the entire frame, nails, finger pads and skin texture huge, face mostly cropped out",
    "eye extreme close-up": "one eye fills most of the frame width, iris, eyelashes and skin texture huge, forehead, nose and chin cropped out",
}
ANGLE_EXEC = {
    "eye-level angle": "camera at the subject's eye height, level horizon, no tilt up or down",
    "high angle": "camera clearly above the subject looking down at about 30-45 degrees, floor visible around the subject",
    "low angle": "camera clearly below the subject looking up at about 30-45 degrees, ceiling/sky visible above, subject looks powerful",
    "bird's-eye view": "camera directly overhead looking straight down, subject seen from the top of the head",
    "worm's-eye view": "camera at ground level looking almost straight up, subject towering overhead",
    "Dutch angle": "camera rolled diagonally about 15-25 degrees, horizon visibly slanted for the whole clip",
    "profile shot": "subject seen from the exact side, face in full profile, one eye visible",
    "three-quarter view": "subject turned about 45 degrees from camera, both eyes visible, one cheek narrower than the other",
    "back shot": "subject seen from behind, back of head and shoulders to camera, face not visible",
    "frontal shot": "subject facing the camera dead-on, symmetrical face, looking into the lens",
}
LENS_EXEC = {
    "wide-angle lens": "wide 24mm look, strong perspective, foreground objects noticeably larger, deep space",
    "ultra-wide lens": "ultra-wide 14-18mm look, exaggerated perspective, edges stretch, huge sense of space",
    "fisheye lens": "fisheye look, strongly curved barrel distortion, round bulging center, bent straight lines",
    "normal lens": "natural 50mm look, perspective like the human eye, no distortion",
    "medium telephoto lens": "85mm portrait look, flattering compression, background melts into soft blur",
    "telephoto lens with lens compression": "135mm+ telephoto look, background layers stacked flat and large behind the subject, strong compression",
    "shallow depth of field": "very shallow depth of field, only the eyes/subject sharp, foreground and background heavily blurred bokeh",
    "deep focus": "deep focus, foreground, subject and background all sharp at the same time",
    "anamorphic lens look": "anamorphic look, oval bokeh, horizontal blue streak flares from bright points, cinematic widescreen feel",
    "tilt-shift miniature effect": "tilt-shift look, a narrow horizontal band in focus, top and bottom blurred like a miniature model",
}
COMPOSITION_EXEC = {
    "rule of thirds": "subject placed on a rule-of-thirds intersection, clearly off-center, breathing room on one side",
    "center framing": "subject dead center and symmetrical, facing the lens",
    "symmetrical composition": "mirror-symmetric composition, left and right halves balanced",
    "leading lines": "strong diagonal lines in the scene converge toward the subject",
    "frame within a frame": "subject seen through a doorway/window/arch that forms a visible inner frame",
    "negative space": "subject small in a large empty area, most of the frame is clean negative space",
    "foreground framing": "blurred foreground elements at the frame edges frame the subject behind them",
    "looking room": "extra empty space in front of the subject's gaze direction, subject near the opposite edge",
}
LIGHTING_EXEC = {
    "key light": "one clear main key light from the front-side, modeling the face with a lit side and a shadow side",
    "soft light": "large soft diffused light, gentle wraparound illumination, almost no hard shadows, glowing skin",
    "hard light": "hard direct light, crisp sharp-edged shadows, high contrast on the face",
    "rim light": "bright rim light outlining hair and shoulders from behind, edge glow separating subject from background",
    "backlight": "strong light behind the subject toward camera, halo around hair/shoulders, face in softer fill",
    "high-key lighting": "high-key bright airy lighting, white background, minimal shadows, clean commercial look",
    "low-key lighting": "low-key dark moody lighting, most of the frame in shadow, one dramatic pool of light on the subject",
    "natural light": "natural window daylight, soft directional light with realistic falloff",
    "practical lights": "visible in-scene lamps/neon/signs are the light sources, their glow shapes the scene",
    "silhouette lighting": "subject mostly a dark silhouette against a bright background, facial detail in shadow",
    "cinematic color grade with film grain": "cinematic teal-shadow/warm-highlight grade with visible fine film grain over the whole image",
}
EFFECT_EXEC = {
    "film grain": "visible fine film grain dancing over the whole image",
    "cinematic color grade": "rich cinematic color grade, teal shadows and warm skin highlights, clearly not flat video color",
    "teal and orange color grade": "strong teal-and-orange grade, cyan shadows against warm orange skin/light",
    "anamorphic lens flare": "long horizontal blue anamorphic flare streaks crossing the frame from bright points",
    "lens flare": "bright lens flare orbs and streaks washing across the frame",
    "vignette": "dark vignette corners closing in around the subject",
    "bloom": "bright highlights visibly bloom and glow, soft halo around skin highlights and bright edges",
    "halation": "red-orange halation glow bleeding around bright edges like film",
    "black and white": "full black-and-white monochrome, no color at all",
    "sepia tone": "warm brown sepia tone over the whole image",
    "slow motion": "clear slow motion, every movement stretched and graceful, hair/cloth drifting slowly",
    "motion blur": "visible motion blur streaks on moving parts while the subject stays readable",
    "fog / haze": "visible fog/haze in the air, light beams and depth layers separated by mist",
    "rain": "visible rain falling through the frame with splashes and wet surfaces",
    "snow": "visible snowflakes falling and drifting through the frame",
    "dust particles": "glowing dust particles floating in the light around the subject",
    "golden hour light": "warm golden-hour sunlight, long shadows, orange glow on skin and hair",
    "blue hour light": "deep blue twilight ambience with warm practical lights contrasting",
    "neon lighting": "colorful neon light washing the subject, pink/cyan reflections on skin",
    "silhouette backlight": "subject rimmed by strong backlight, partly silhouetted against a bright background",
    "match cut transition": "a match cut transition where shape/position carries across the cut",
    "freeze frame": "the action freezes into a still freeze frame moment",
    "time-lapse": "time-lapse, clouds/light/shadows racing while the subject stays in real time",
    "hyperlapse": "hyperlapse, camera and world rushing forward with streaking surroundings",
    "split diopter": "split-diopter look, extreme foreground and far background both sharp with a soft middle band",
    "infrared look": "infrared look, foliage/skin rendered in surreal pale pink-white tones",
}
STRENGTH_EXEC = {
    "subtle": "subtly but visibly",
    "moderate": "clearly and unmistakably",
    "strong": "strongly and dramatically, impossible to miss",
}

def _shot_transition(shot, movement, seconds):
    """dolly/zoom時は開始サイズ->終了サイズを明示する。"""
    if shot not in SHOT_ORDER:
        return ""
    i = SHOT_ORDER.index(shot)
    dur = f"over the full {seconds:g} seconds" if seconds else "over the whole clip"
    if movement in ("slow dolly-in", "zoom in"):
        if i < len(SHOT_ORDER) - 1:
            end = SHOT_ORDER[i + 1]
            return (f"framing journey: START as a {shot} ({SHOT_FRAMING[shot]}) and "
                    f"END as a {end} ({SHOT_FRAMING[end]}), growing continuously "
                    f"{dur} with no pause and no jump")
        return (f"framing journey: START as an {shot} and push even closer {dur}, "
                "ending with the face filling the entire frame edge to edge")
    if movement in ("slow dolly-out", "zoom out"):
        if i > 0:
            end = SHOT_ORDER[i - 1]
            return (f"framing journey: START as a {shot} ({SHOT_FRAMING[shot]}) and "
                    f"END as a {end} ({SHOT_FRAMING[end]}), widening continuously "
                    f"{dur} with no pause and no jump")
        return (f"framing journey: START as an {shot} and pull even wider {dur}, "
                "ending with the subject tiny in a vast environment")
    return ""

def _movement_exec(movement, shot, seconds):
    dur = f"for the full {seconds:g} seconds" if seconds else "for the whole clip"
    base = {
        "static locked-off camera":
            "the camera is completely locked off on a tripod, zero camera movement, framing identical in every frame; only the subject moves",
        "slow dolly-in":
            f"the camera physically dollies forward toward the subject continuously {dur}, never stopping; "
            "this is a real dolly move, not a zoom: perspective changes, foreground edges slide outward, "
            "background parallax shifts visibly, and the subject grows steadily larger in frame from start to end",
        "slow dolly-out":
            f"the camera physically dollies backward away from the subject continuously {dur}, never stopping; "
            "perspective opens up, more environment is revealed every second, background parallax shifts visibly, "
            "and the subject shrinks steadily smaller in frame from start to end",
        "tracking shot":
            f"the camera tracks sideways alongside the subject {dur}, keeping the subject the same size while the background streams past with strong parallax",
        "follow shot":
            f"the camera follows behind/beside the subject {dur}, moving with them so the background flows past continuously",
        "leading shot":
            f"the camera moves backward in front of the subject {dur}, leading them toward the lens while the background recedes",
        "arc shot":
            f"the camera arcs smoothly around the subject {dur}, sweeping at least 60 degrees so the background rotates visibly behind them",
        "orbit shot":
            f"the camera orbits around the subject {dur}, circling at least 90 degrees, background sweeping around behind them the whole time",
        "crane up":
            f"the camera cranes upward {dur}, rising from low to high so the viewpoint and visible floor area change dramatically",
        "crane down":
            f"the camera cranes downward {dur}, descending from high to low so the viewpoint changes dramatically",
        "pan":
            f"the camera pans horizontally {dur} from a fixed position, sweeping the view across the scene",
        "tilt":
            f"the camera tilts vertically {dur} from a fixed position, sweeping the view up/down across the scene",
        "zoom in":
            f"the lens zooms in continuously {dur}, focal length increasing, subject growing larger while background compression increases",
        "zoom out":
            f"the lens zooms out continuously {dur}, focal length decreasing, subject shrinking while more environment appears",
        "handheld camera":
            "handheld camera with visible organic shake and micro-movements throughout, documentary energy, never tripod-still",
        "Steadicam shot":
            f"the camera glides smoothly like a Steadicam {dur}, floating forward with gentle turns, no shake",
        "rack focus":
            "focus racks visibly from foreground to subject (or subject to background), sharpness traveling through depth",
        "whip pan":
            "a fast whip pan whips the view sideways with heavy motion blur streaks",
        "dolly zoom":
            f"a dolly zoom (Vertigo effect) {dur}: camera dollies one way while zooming the opposite way, subject stays the same size while the background warps and stretches dramatically",
    }
    text = base.get(movement, movement)
    trans = _shot_transition(shot, movement, seconds)
    if trans:
        text += "; " + trans
    return text

def cinema_execution_lines(camera, seconds=None):
    """選択を具体的な撮影指示文へ展開する（v35）。"""
    if not camera:
        return []
    shots = camera.get("shot") or []
    shot = shots[0] if shots else None
    movements = camera.get("movement") or []
    lines = []
    exec_parts = []
    if len(shots) > 1:
        # v36: 複数ショットサイズ選択 = チェック順（画面の上から順）に
        # 被写体サイズが劇的に遷移するフレーミング・シーケンス。
        total = float(seconds) if seconds else 15.0
        seg = total / len(shots)
        stages = []
        for idx, sh in enumerate(shots):
            a, b = seg * idx, seg * (idx + 1)
            stages.append(
                f"{a:g}-{b:g}s {sh.upper()} ({SHOT_FRAMING.get(sh, sh)})")
        exec_parts.append(
            "MANDATORY FRAMING SEQUENCE in exactly this checked order, "
            "subject scale changing dramatically and unmistakably between "
            "stages (never staying at one medium size): "
            + " -> ".join(stages)
            + ". Each stage is its own separate shot: CUT cleanly to the "
            "next stage exactly at each time boundary (this framing "
            "sequence overrides any 'one continuous shot / no cuts' "
            "wording elsewhere). The very first frame must already be the "
            f"first stage ({shots[0]}), never a medium shot. Within each "
            "stage, apply the selected camera movement visibly; each "
            "stage's framing must clearly dominate its whole time range, "
            "ending locked on "
            f"the final {shots[-1]} framing")
        for m in movements:
            exec_parts.append(_movement_exec(m, None, seconds))
    else:
        # サイズ: dolly/zoom遷移がある場合は遷移文が主役、無い場合は固定サイズ明示
        has_transition = any(_shot_transition(shot, m, seconds) for m in movements)
        if shot and not has_transition:
            exec_parts.append(f"shot size stays a {shot} for the entire clip: {SHOT_FRAMING.get(shot, shot)}")
        for m in movements:
            exec_parts.append(_movement_exec(m, shot, seconds))
    angle = (camera.get("angle") or [None])[0]
    if angle:
        exec_parts.append(f"angle: {ANGLE_EXEC.get(angle, angle)}")
    lens = (camera.get("lens") or [None])[0]
    if lens:
        exec_parts.append(f"lens: {LENS_EXEC.get(lens, lens)}")
    comp = (camera.get("composition") or [None])[0]
    if comp:
        exec_parts.append(f"composition: {COMPOSITION_EXEC.get(comp, comp)}")
    lights = camera.get("lighting") or []
    if lights:
        # v36: 照明は複数可（例: 逆光＋リムライトを同時指定）
        exec_parts.append(
            "lighting (all of these together, clearly visible): "
            + " + ".join(LIGHTING_EXEC.get(x, x) for x in lights)
            + "; light direction and edge glow must visibly change as the "
            "camera moves, with bright rim/halo edges against the background")
    if exec_parts:
        lines.append(
            "CINEMA EXECUTION (mandatory shooting instructions, highest priority "
            "for camera, framing, movement, lens, composition and lighting; "
            "these override any conflicting camera/framing/movement/lighting "
            "description elsewhere in this prompt): "
            + "; ".join(exec_parts) + ".")
    # 効果: 強さ未指定は「はっきり分かる」強さで展開する
    eff_items = []
    for cat in ("texture", "atmosphere", "special"):
        for v in camera.get(cat, []):
            if isinstance(v, dict):
                term = v["term"]
                strength = STRENGTH_EXEC.get(v.get("strength") or "moderate",
                                             STRENGTH_EXEC["moderate"])
                desc = EFFECT_EXEC.get(term, term)
                item = dict(v)
                eff_items.append(_effect_text(item) + f" — {strength}: {desc}")
            else:
                eff_items.append(f"throughout: {v} — {STRENGTH_EXEC['moderate']}: "
                                 f"{EFFECT_EXEC.get(v, v)}")
    if eff_items:
        lines.append(
            "EFFECTS: " + "; ".join(eff_items) +
            ". Apply each effect only during its stated time range "
            "(no time range = throughout the clip), at the stated strength.")
    if lines:
        lines.append(
            "STABILITY GUARD: keep every prop's shape, size, color and label area "
            "identical in every frame; props must not morph, melt, duplicate or "
            "change design. Hands, fingers, face and hair stay stable and "
            "anatomically correct. Do not introduce falling or pouring liquid "
            "unless the prompt explicitly asks for it; if a liquid drop is "
            "requested, it stays attached to the dropper/skin and never falls "
            "to the floor.")
    return lines

def effects_line(camera):
    items = [_effect_text(v) for cat in ("texture", "atmosphere", "special")
             for v in (camera or {}).get(cat, [])]
    if not items:
        return ""
    return ("EFFECTS: " + "; ".join(items) +
            ". Apply each effect only during its stated time range "
            "(no time range = throughout the clip).")

def camera_directive_lines(camera, seconds=None):
    lines = []
    cl = camera_line(camera)
    if cl:
        lines.append(cl)
    lines.extend(cinema_execution_lines(camera, seconds))
    return lines

def apply_camera_directive(prompt_text, camera, seconds=None):
    """カメラ/効果指定をプロンプトへ確定反映する。既存行は置換し重複させない。"""
    if not camera or not camera_terms(camera):
        return prompt_text
    lines = camera_directive_lines(camera, seconds)
    text = re.sub(r"(?m)^(CAMERA|CINEMA EXECUTION|EFFECTS|STABILITY GUARD)\b.*\n?",
                  "", prompt_text).rstrip()
    block = "\n".join(lines)
    if "overall_soundscape:" in text:
        return text.replace("overall_soundscape:",
                            block + "\n\noverall_soundscape:", 1)
    return text + "\n\n" + block

def _merge_assigned_effect_times(text, camera):
    """Ollamaが秒数なし効果へ割り振った区間を拾う。
    人間が時間指定した効果は変更禁止（割り振り対象外）。"""
    if not camera:
        return camera
    import copy as _copy
    merged = _copy.deepcopy(camera)
    m = re.search(r"(?m)^EFFECTS:\s*(.+)$", text or "")
    if not m:
        return merged
    assigns = {}
    for seg in m.group(1).split(";"):
        seg = seg.strip()
        mm = re.match(r"(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)s:\s*(.+)", seg)
        if mm:
            assigns[mm.group(3).strip().lower()] = (float(mm.group(1)), float(mm.group(2)))
            continue
        mm = re.match(r"from\s+(\d+(?:\.\d+)?)s:\s*(.+)", seg)
        if mm:
            assigns[mm.group(2).strip().lower()] = (float(mm.group(1)), None)
            continue
        mm = re.match(r"until\s+(\d+(?:\.\d+)?)s:\s*(.+)", seg)
        if mm:
            assigns[mm.group(2).strip().lower()] = (None, float(mm.group(1)))
    for cat in TIMED_CATS:
        for item in merged.get(cat, []):
            if not isinstance(item, dict):
                continue
            if item.get("start") is not None or item.get("end") is not None:
                continue  # 人間の秒数指定は変更禁止
            for key, (st, en) in assigns.items():
                if key.startswith(item["term"].lower()):
                    if st is not None and en is not None and en <= st:
                        continue
                    if st is not None:
                        item["start"] = _clean_seconds(st)
                    if en is not None:
                        item["end"] = _clean_seconds(en)
                    break
    return merged

def expand_prompt(idea, seconds, size, model, has_first, has_last, ref_count,
                  voice_audio=True, sfx_audio=True, camera=None,
                  dialogue=None, cut_dialogue=None, speaker_map=None):
    dialogue = _clean_dialogue(dialogue)
    cut_dialogue = _clean_dialogue(cut_dialogue)
    if dialogue or cut_dialogue:
        voice_audio = True  # セリフがあれば音声は自動ON
    models = ensure_ollama()
    if model not in models:
        raise RuntimeError(f"モデル {model} がPCに無い。入っているもの: {', '.join(models)}")
    inputs = []
    inputs.append("first-frame image: provided (exact opening frame, character visible at 0s; "
                  "SCENE LOCK: its location, background, composition and the character's pose "
                  "are already fixed and you cannot see them - never name or invent a place, "
                  "background or posture that is not written in the idea; refer only to 'the "
                  "exact same location and background as in the opening frame', keep her in the "
                  "same pose unless the idea explicitly moves her, and state static camera / "
                  "fixed background / maintain the opening frame scene unchanged throughout)"
                  if has_first else "first-frame image: none")
    inputs.append("last-frame image: provided (exact ending frame)"
                  if has_last else "last-frame image: none")
    inputs.append(f"reference images: {ref_count} (first = main character <Picture 1> with identity lock: same face, hair length, body proportions; later ones = outfit/accessory/prop roles in upload order; character visible from 0s)")
    if dialogue or cut_dialogue:
        # セリフ本文は Ollama へ渡さない。話者と時刻だけ渡して口元の演出をさせる。
        staging = []
        for d in dialogue + cut_dialogue:
            when = (f"at {d['start']:g}s" if d.get("start") is not None
                    else "at a natural moment")
            who = d.get("speaker") or "the main character"
            staging.append(f"{who} speaks one short Japanese line {when}")
        inputs.append("dialogue staging (exact lines are inserted after your "
                      "conversion; do NOT write any spoken words, quotes or "
                      "<d> tags): " + "; ".join(staging) +
                      ". At each speaking moment keep the speaker's face and "
                      "mouth clearly visible with natural lip movement.")
    if voice_audio and sfx_audio:
        inputs.append("audio: voice ON, sound effects ON - include natural dialogue/voice "
                      "only if the idea asks for speech (never write the exact spoken "
                      "words; they are inserted after conversion), "
                      "plus scene-matched sound effects and ambient sound")
    elif voice_audio:
        inputs.append("audio: voice ON, sound effects OFF - dialogue/voice only; "
                      "explicitly state no sound effects, no ambient noise and no music")
    elif sfx_audio:
        inputs.append("audio: voice OFF, sound effects ON - explicitly state no speech, "
                      "no dialogue and no vocal sounds; only scene-matched sound effects "
                      "and ambient sound, no music")
    else:
        inputs.append("audio: voice OFF, sound effects OFF - silent video; do not "
                      "describe any dialogue, voice, sound effects, ambient sound or music")
    if camera and camera_terms(camera):
        inputs.append("mandatory camera / effect choices selected by the user: "
                      + " ".join(camera_directive_lines(camera, seconds))
                      + " RULES: (1) Any seconds / time ranges written by the "
                      "human in the idea, and any effect with an explicit time "
                      "range above, are LOCKED - never change, move or drop "
                      "them; keep them exactly. (2) Effects marked "
                      "'throughout:' have no human time assignment: if your "
                      "prompt uses scene time ranges, you MAY assign each such "
                      "effect to the scene interval it fits best and state it "
                      "in an EFFECTS line like 'EFFECTS: 0-2s: slow motion; "
                      "throughout: film grain'; if there are no scene ranges, "
                      "keep them throughout. (3) Keep every effect term "
                      "verbatim so the assignment can be read back.")
    user = (f"Duration: {seconds} seconds. Frame size: {size}. "
            f"Inputs: {'; '.join(inputs)}.\n"
            f"User idea in Japanese or English (omitted subjects = the main character):\n{idea}")
    t0 = time.time()
    messages = [{"role": "system", "content": EXPAND_SYSTEM},
                {"role": "user", "content": user}]
    text = ""
    for attempt in range(2):
        r = ollama_json("/api/chat", {
            "model": model, "stream": False, "think": False, "keep_alive": "2m",
            "options": {"temperature": 0.4 if attempt == 0 else 0.25,
                        "num_predict": 800, "num_ctx": 8192},
            "messages": messages}, timeout=300)
        text = ((r.get("message") or {}).get("content") or "").strip()
        text = re.sub(r"(?is)<think>.*?</think>", "", text).strip()
        text = re.sub(r"^```(?:text|markdown)?\s*|\s*```$", "", text).strip()
        if not text:
            raise RuntimeError("Ollamaから空の返答だったにゃん。もう一度変換してにゃん")
        problems = _expand_problems(text, has_first, ref_count, has_last,
                                    idea=idea)
        if not problems:
            break
        messages = messages + [
            {"role": "assistant", "content": text},
            {"role": "user", "content":
             "Rewrite the whole prompt fixing these problems: " + "; ".join(problems) +
             ". The main character must be visible from the first frame, be the "
             "subject of every action verb, wear/use the reference items, and stay "
             "the same person through any transformation. If a first-frame image "
             "is provided, never name a location, background or posture that is "
             "not written in the user's idea; keep the exact opening frame scene "
             "with static camera and fixed background. Output ONLY the prompt."}]
    text = apply_camera_directive(text, _merge_assigned_effect_times(text, camera), seconds)
    if dialogue:
        text = apply_dialogue(text, dialogue, seconds,
                              speaker_map=speaker_map, sfx_audio=sfx_audio)
    elif cut_dialogue:
        text = strip_dialogue(text)  # カット側セリフは絵コンテブロックへ入る
    text = apply_scene_lock(text, has_first, camera)
    return text, round(time.time() - t0, 1)


IDENTITY_LOCK = (
    "\n\nIDENTITY LOCK (highest priority): The character must remain exactly the same "
    "person as in the reference image(s) in every frame: identical face, eyes, eyebrows, "
    "nose, lips, skin tone, hairstyle, hair color and hair LENGTH, body shape and "
    "proportions, and outfit details. Hair must not grow longer or shorter, the face "
    "must not morph into a different person, and age appearance must not change. "
    "Only the pose, expression and camera may change; identity never changes.")

def audio_soundscape(voice_audio, sfx_audio, has_dialogue=False):
    """チェック状態ごとの overall_soundscape 文。
    セリフ本文はここへ重複させない（本文は detailed_description 側のみ）。"""
    if has_dialogue and voice_audio and sfx_audio:
        return ("Clear synchronized Japanese speech with matching lip "
                "movement, plus scene-matched sound effects and ambient sound.")
    if has_dialogue and voice_audio:
        return ("Clear synchronized Japanese speech with matching lip "
                "movement only. No sound effects, no ambient noise and no music.")
    if voice_audio and sfx_audio:
        return ("Natural synchronized dialogue/voice when the scene calls for speech, "
                "plus scene-matched sound effects and ambient sound.")
    if voice_audio:
        return ("Clear synchronized dialogue/voice only. No sound effects, "
                "no ambient noise and no music.")
    if sfx_audio:
        return ("No speech, no dialogue and no vocal sounds. Only scene-matched "
                "sound effects and ambient sound. No music.")
    return "Silent. No dialogue, no voice, no sound effects, no ambient sound, no music."

def apply_audio_directive(prompt_text, voice_audio, sfx_audio, has_dialogue=False):
    """生成直前に音声/効果音チェックをプロンプトへ確定反映する。
    6セクション形式なら overall_soundscape を差し替え、それ以外は末尾に付ける。"""
    line = audio_soundscape(voice_audio, sfx_audio, has_dialogue)
    if "overall_soundscape:" in prompt_text:
        out = re.sub(r"(?m)^overall_soundscape:.*$",
                     "overall_soundscape: " + line, prompt_text, count=1)
        if not (voice_audio and sfx_audio):
            out = re.sub(r"(?m)^non_diegetic_music:.*$",
                         "non_diegetic_music: N/A", out, count=1)
        return out
    return prompt_text + "\n\nAUDIO: " + line

def build_v2v_prompt(user_prompt, char_descs, keep_audio,
                     voice_audio=True, sfx_audio=True):
    """V2V動きトレース用6セクションprompt。char_descs[i]=<Picture i+1>の人物説明
    （元動画の誰と置き換えるか）。短文promptは元動画コピーに崩れるため必ず6セクション化。"""
    n = max(1, len(char_descs))
    subs, ret = [], []
    for i in range(n):
        desc = (char_descs[i] or "").strip() or f"the character in <Picture {i+1}>"
        subs.append(f"<Subject {i+1}>: {desc}, exactly as shown in <Picture {i+1}>, "
                    "keeping the identical face, eyes, eyebrows, nose, lips, skin tone, "
                    "hairstyle, hair color and hair length, body shape, proportions and outfit.")
        ret.append(f"<Subject {i+1}> (throughout [Shot 1]): face, identity, hair and "
                   f"clothing fully_preserved from <Picture {i+1}>.")
    if n == 1:
        replace = "Replace the performer in <Video 1> with <Subject 1>"
    else:
        replace = ("Replace the performers in <Video 1> with " +
                   " and ".join(f"<Subject {i+1}>" for i in range(n)) +
                   ", each subject taking over exactly the motion, position and timing "
                   "of the corresponding performer described above; do not swap, merge "
                   "or duplicate the subjects, and keep every subject distinct")
    extra = (user_prompt or "").strip()
    # 元音声そのままは「元音声ON＋音声/効果音ともON」の時だけ。
    # 片方オフなら元音声は使わず、選んだ音だけ生成する（分離できないため）。
    keep_audio = bool(keep_audio and voice_audio and sfx_audio)
    audio_line = ("<Audio 1> (throughout [Shot 1]): original voice and ambient audio "
                  "fully_copy from <Audio 1>.\n" if keep_audio else "")
    return f"""subject_definitions:
{chr(10).join(subs)}

summary:
[video editing + reference generation{' + audio reuse' if keep_audio else ''}] {replace}, preserving the exact body choreography, gestures, head movement, gaze, facial timing, camera trajectory, framing, environment and lighting from <Video 1>{' while keeping the original soundtrack from <Audio 1>' if keep_audio else ''}.{' ' + extra if extra else ''}

retention_analysis:
{chr(10).join(ret)}
<Video 1> (throughout [Shot 1]): scene layout, lighting, camera movement, posture, hand gestures and timing attribute_transfer from <Video 1>.
{audio_line}
detailed_description:
[Shot 1] One continuous shot matching the exact lens perspective, framing and camera movement of <Video 1>. {' '.join(f'<Subject {i+1}>' for i in range(n))} perform{'s' if n == 1 else ''} the exact movements, poses, gestures and timing of the corresponding performer{'s' if n > 1 else ''} in <Video 1>, in the same positions in the frame, with hair and clothing reacting naturally to each motion. Faces, hairstyles and outfits stay identical to the reference pictures in every frame; nobody changes into a different person. Background, shadows and depth remain consistent with <Video 1> throughout.

overall_soundscape: {'Matches <Audio 1> verbatim with synchronized lip movement.' if keep_audio else audio_soundscape(voice_audio, sfx_audio)}

non_diegetic_music: N/A
"""

def parse_progress(job, line):
    low = line.lower()
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", line)
    if "ready in" in low: job["percent"] = max(job["percent"], 35); job["stage"] = "モデル読込完了・生成中"
    elif "decode" in low: job["percent"] = max(job["percent"], 90); job["stage"] = "デコード中"
    elif "model " in low or "dit_load" in low: job["percent"] = max(job["percent"], 12); job["stage"] = "モデル読込中"
    elif "text_encoder" in low or "encode" in low: job["percent"] = max(job["percent"], 8); job["stage"] = "プロンプト解析中"
    elif m:
        p = float(m.group(1))
        if 0 <= p <= 100:
            job["percent"] = max(job["percent"], min(89, 35 + p * 0.54))
            job["stage"] = "生成中"
    else:
        m2 = re.search(r"\b(\d+)\s*/\s*(\d+)\b", line)
        if m2 and int(m2.group(2)) > 0:
            p = int(m2.group(1)) / int(m2.group(2)) * 100
            job["percent"] = max(job["percent"], min(89, 35 + p * 0.54))
            job["stage"] = "生成中"

def _probe(path):
    """ffprobeで幅・高さ・fps・尺。失敗時は空dict。"""
    try:
        out = subprocess.run(
            [_ffprobe_exe(), "-v", "quiet", "-print_format", "json",
             "-show_streams", "-show_format", str(path)],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=30).stdout
        j = json.loads(out)
        v = next((x for x in j.get("streams", [])
                  if x.get("codec_type") == "video"), {})
        fps = 24.0
        rate = v.get("avg_frame_rate") or v.get("r_frame_rate") or ""
        if "/" in rate:
            a, b = rate.split("/")
            if float(b):
                fps = float(a) / float(b)
        return {"width": int(v.get("width") or 0),
                "height": int(v.get("height") or 0), "fps": fps,
                "duration": float(j.get("format", {}).get("duration") or 0)}
    except Exception:
        return {}

def _pick_scale(job, width, height):
    """倍率決定。fhd=長辺1920上限に合わせ最小整数倍率（最大4）＋後段縮小。"""
    want = str(job.get("upscale_scale") or "2")
    if want in ("2", "3", "4"):
        return int(want), False
    longest = max(width, height, 1)
    need = 1920 / longest
    scale = 2 if need <= 2 else 3 if need <= 3 else 4
    return scale, True

def run_upscale(job, jdir):
    """Real-CUGAN (MIT) アップスケール。動画=フレーム抽出→一括→再エンコード。"""
    src = jdir / job["upscale_src"]
    if not src.exists():
        raise RuntimeError("アップスケール元ファイルが無い")
    is_image = src.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
    job["stage"] = "アップスケール準備中"; job["percent"] = 5
    if MOCK:
        for pct, stage in [(20, "フレーム抽出中"), (55, "アップスケール中"),
                           (88, "再エンコード中")]:
            job["percent"] = pct; job["stage"] = stage
            job["log"].append(f"mock upscale {pct}%"); time.sleep(0.4)
        out = jdir / ("output.png" if is_image else "output.mp4")
        out.write_bytes(b"\x89PNGmock" if is_image
                        else b"\x00\x00\x00\x18ftypmp42mock")
        job["out_ext"] = out.suffix
        return out
    exe = Path(REALCUGAN)
    if not exe.exists():
        raise RuntimeError(
            "Real-CUGANがPCに無い。D:\\tela\\tools\\realcugan を確認してにゃん")
    models = exe.parent / "models-se"
    info = _probe(src)
    scale, fit_fhd = _pick_scale(job, info.get("width", 0),
                                 info.get("height", 0))
    job["log"].append(
        f"Real-CUGAN {scale}x (MIT) 元 {info.get('width')}x{info.get('height')}"
        + ("・FHD上限1920に合わせる" if fit_fhd else ""))
    def cugan(inp, outp):
        cmd = [str(exe), "-i", str(inp), "-o", str(outp),
               "-s", str(scale), "-n", "-1", "-m", str(models)]
        if clean_gpu_device(job.get("gpu_device")) is not None:
            cmd += ["-g", str(job["gpu_device"])]
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=3600, cwd=str(exe.parent))
        if r.returncode != 0:
            tail = (r.stderr or r.stdout or "")[-400:]
            raise RuntimeError(f"Real-CUGAN終了コード {r.returncode}: {tail}")
    if is_image:
        job["stage"] = "アップスケール中"; job["percent"] = 40
        out = jdir / "output.png"
        cugan(src, out)
        if fit_fhd:
            tmp = jdir / "output_fhd.png"
            subprocess.run([FFMPEG, "-y", "-i", str(out), "-vf",
                            "scale='if(gt(iw,ih),min(1920,iw),-2)':"
                            "'if(gt(iw,ih),-2,min(1920,ih))'",
                            str(tmp)], capture_output=True, timeout=300)
            if tmp.exists() and tmp.stat().st_size:
                tmp.replace(out)
        job["out_ext"] = ".png"
        return out
    frames_in = jdir / "frames_in"; frames_out = jdir / "frames_out"
    for d in (frames_in, frames_out):
        if d.exists():
            shutil.rmtree(d)
        d.mkdir()
    job["stage"] = "フレーム抽出中"; job["percent"] = 12
    r = subprocess.run([FFMPEG, "-y", "-i", str(src),
                        str(frames_in / "%06d.png")],
                       capture_output=True, text=True, timeout=1800)
    total = len(list(frames_in.glob("*.png")))
    if r.returncode != 0 or not total:
        raise RuntimeError("フレーム抽出に失敗した。元動画を確認してにゃん")
    job["log"].append(f"フレーム {total}枚を抽出したにゃん")
    job["stage"] = "アップスケール中"
    proc = subprocess.Popen(
        [str(exe), "-i", str(frames_in), "-o", str(frames_out),
         "-s", str(scale), "-n", "-1", "-m", str(models)]
        + (["-g", str(job["gpu_device"])]
           if clean_gpu_device(job.get("gpu_device")) is not None else []),
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        text=True, cwd=str(exe.parent))
    running_procs[job["id"]] = proc
    while proc.poll() is None:
        if _job_deleted(job):
            _kill_proc_tree(proc)
            raise RuntimeError("削除されたジョブ")
        done = len(list(frames_out.glob("*.png")))
        job["percent"] = max(job["percent"], 15 + done / total * 65)
        _status_cache["at"] = 0
        time.sleep(2)
    if proc.returncode != 0:
        tail = (proc.stderr.read() or "")[-400:] if proc.stderr else ""
        raise RuntimeError(f"Real-CUGAN終了コード {proc.returncode}: {tail}")
    job["stage"] = "再エンコード中"; job["percent"] = 86
    out = jdir / "output.mp4"
    fps = info.get("fps") or 24.0
    vf = []
    if fit_fhd:
        vf = ["-vf", "scale='if(gt(iw,ih),min(1920,iw),-2)':"
                     "'if(gt(iw,ih),-2,min(1920,ih))'"]
    base = [FFMPEG, "-y", "-framerate", f"{fps:.3f}",
            "-i", str(frames_out / "%06d.png"), "-i", str(src),
            "-map", "0:v", "-map", "1:a?"] + vf + \
           ["-pix_fmt", "yuv420p", "-c:a", "copy",
            "-movflags", "+faststart"]
    r = subprocess.run(base + ["-c:v", "h264_nvenc", "-cq", "19", str(out)],
                       capture_output=True, text=True, timeout=1800)
    if r.returncode != 0 or not out.exists() or not out.stat().st_size:
        job["log"].append("NVENC失敗のためlibx264で再試行するにゃん")
        r = subprocess.run(base + ["-c:v", "libx264", "-crf", "18",
                                   "-preset", "medium", str(out)],
                           capture_output=True, text=True, timeout=3600)
    if r.returncode != 0 or not out.exists() or not out.stat().st_size:
        raise RuntimeError("再エンコードに失敗した。ログを確認してにゃん")
    shutil.rmtree(frames_in, ignore_errors=True)
    shutil.rmtree(frames_out, ignore_errors=True)
    job["out_ext"] = ".mp4"
    if info.get("duration"):
        job["seconds"] = round(info["duration"], 2)
    return out


def run_smooth_derope(job, jdir, out, prompt_file, env):
    """v70 Smooth-Derope: 2倍スロー→H3低ステップ再描画→元の速さへ復元。
    激しい動きで線が溶ける崩れ対策。失敗時は元動画を残してログに明記。"""
    t0 = time.time()
    before = jdir / "output_derope_before.mp4"
    slow = jdir / "derope_slow.mp4"
    redraw = jdir / "derope_redraw.mp4"
    final = jdir / "output_derope.mp4"
    try:
        shutil.copyfile(out, before)
        info = _probe(before)
        frames = int(job.get("frames") or 0)
        if not frames and info.get("duration"):
            frames = int(round(info["duration"] * 24))
        if not frames:
            raise RuntimeError("フレーム数が分からない")
        target = ((frames * 2 - 5 + 16) // 17) * 17 + 5
        pad = max(0, target - frames * 2)
        job["stage"] = "Smooth-Derope: 2倍スロー化中"; job["percent"] = 92
        _status_cache["at"] = 0
        r = subprocess.run(
            [FFMPEG, "-y", "-i", str(before), "-vf",
             "minterpolate=fps=48:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1,"
             f"setpts=2*PTS,fps=24,tpad=stop_mode=clone:stop_duration={pad / 24:.4f}",
             "-an", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-crf", "16",
             "-preset", "veryfast", str(slow)],
            capture_output=True, text=True, timeout=1800)
        if r.returncode != 0 or not slow.exists() or not slow.stat().st_size:
            raise RuntimeError("2倍スロー化に失敗: " + (r.stderr or "")[-300:])
        job["log"].append(
            f"Smooth-Derope: 2倍スロー化完了（{frames}→{frames*2}フレーム想定）")
        job["stage"] = "Smooth-Derope: 3ステップ再描画中"; job["percent"] = 94
        _status_cache["at"] = 0
        cmd = [TELA_EXE, "render",
               "--checkpoint", "minimax_h3_fl2va_pruned_int8_convrot.safetensors",
               "--quant", "dit=int8", "--quant", "vae-video-dec=fp16",
               "--lora", "minimax_h3_fl2v_turbo_8step_v1.0_768p_comfyui_bf16.safetensors:1.0:fold",
               "--sampler", "euler", "--cfg", "1.0", "--shift", "6/3",
               "--steps", "3", "--canvas", str(slow), "--denoise", "0.35"]
        for ref in job.get("refs", []):
            cmd += ["--ref", ref + ":max"]
        if job.get("refs"):
            cmd += ["--ref-tokens", "full"]
        cmd += ["--size", job["size"], "--frames", str(target),
                "--seed", str(job["seed"]), "--audio", "none",
                "--vram-budget", "8gb", "--preview", "off", "--offline",
                "--prompt", "@" + str(prompt_file), "-o", str(redraw)]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, env=env,
                                cwd=str(jdir))
        running_procs[job["id"]] = proc
        buf = b""
        while True:
            if _job_deleted(job):
                _kill_proc_tree(proc)
                raise RuntimeError("削除されたジョブ")
            chunk = proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            parts = re.split(rb"[\r\n]+", buf); buf = parts.pop()
            for part in parts:
                line = part.decode("utf-8", "replace").strip()
                if line:
                    job["log"] = (job["log"] + ["[derope] " + line])[-80:]
        rc = proc.wait()
        if rc != 0 or not redraw.exists() or not redraw.stat().st_size:
            raise RuntimeError(f"再描画のtela終了コード {rc}")
        job["stage"] = "Smooth-Derope: 元の速さへ復元中"; job["percent"] = 98
        _status_cache["at"] = 0
        base = [FFMPEG, "-y", "-i", str(redraw), "-i", str(before),
                "-vf", "setpts=0.5*PTS,fps=24",
                "-map", "0:v", "-map", "1:a?",
                "-pix_fmt", "yuv420p", "-c:a", "copy",
                "-movflags", "+faststart", "-shortest"]
        r = subprocess.run(base + ["-c:v", "h264_nvenc", "-cq", "19",
                                   str(final)],
                           capture_output=True, text=True, timeout=1800)
        if r.returncode != 0 or not final.exists() or not final.stat().st_size:
            r = subprocess.run(base + ["-c:v", "libx264", "-crf", "18",
                                       "-preset", "medium", str(final)],
                               capture_output=True, text=True, timeout=3600)
        if r.returncode != 0 or not final.exists() or not final.stat().st_size:
            raise RuntimeError("速度復元に失敗: " + (r.stderr or "")[-300:])
        final.replace(out)
        elapsed = round(time.time() - t0, 1)
        job["derope_info"] = {"ok": True, "elapsed": elapsed,
                              "steps": 3, "denoise": 0.35,
                              "frames_before": frames}
        job["log"].append(
            f"Smooth-Derope完了: {elapsed}秒（補正前はoutput_derope_before.mp4）")
    except Exception as e:
        if _job_deleted(job):
            raise
        job["derope_info"] = {"ok": False, "error": str(e),
                              "elapsed": round(time.time() - t0, 1)}
        job["log"].append(
            f"Smooth-Derope失敗のため補正前動画を残したにゃん: {e}")
        if before.exists() and before.stat().st_size:
            shutil.copyfile(before, out)

def run_job(job):
    jdir = JOBS_DIR / job["id"]; jdir.mkdir(exist_ok=True)
    for name, data in job.pop("images", []):
        (jdir / name).write_bytes(data)
    if job.get("mode") == "concat":
        job["status"] = "running"; job["started"] = time.time()
        _save_meta(job)
        try:
            out = run_concat(job, jdir)
            job["percent"] = 100; job["stage"] = "完了"
            job["status"] = "done"; job["size_bytes"] = out.stat().st_size
            copy_to_save_dir(job, out)
        except Exception as e:
            job["status"] = "error"; job["stage"] = "エラー"
            job["error"] = str(e)
        finally:
            job["elapsed"] = round(time.time() - job.get("started", time.time()), 1)
            running_procs.pop(job["id"], None)
            if _job_deleted(job):
                shutil.rmtree(jdir, ignore_errors=True)
            else:
                _save_meta(job); update_project_result(job)
            _status_cache["at"] = 0
        return
    if job.get("mode") == "upscale":
        job["status"] = "running"; job["started"] = time.time()
        _save_meta(job)
        try:
            if not MOCK:
                while comfy_busy() or tela_pids() or expanding["count"]:
                    if _job_deleted(job):
                        raise RuntimeError("削除されたジョブ")
                    job["stage"] = "外部生成待ち"
                    _status_cache["at"] = 0
                    time.sleep(5)
                job["started"] = time.time()
            out = run_upscale(job, jdir)
            job["percent"] = 100; job["stage"] = "完了"
            job["status"] = "done"; job["size_bytes"] = out.stat().st_size
            copy_to_save_dir(job, out)
        except Exception as e:
            job["status"] = "error"; job["stage"] = "エラー"
            job["error"] = str(e)
        finally:
            job["elapsed"] = round(time.time() - job.get("started", time.time()), 1)
            running_procs.pop(job["id"], None)
            if _job_deleted(job):
                shutil.rmtree(jdir, ignore_errors=True)
            else:
                _save_meta(job); update_project_result(job)
            _status_cache["at"] = 0
        return
    prompt_text = job["prompt"]
    # 人物固定: 参照ありで固定指定が薄い手書きプロンプトにも固定文を補う
    if job.get("refs") and "hair length" not in prompt_text.lower():
        if job.get("first_frame") or job.get("last_frame"):
            prompt_text += ("\nIdentity lock: the main character keeps the identical "
                            "face, hair color, hairstyle and hair length, and the "
                            "same body proportions as the reference in every frame; "
                            "only outfit/accessories change, never the person.")
        else:
            prompt_text += ("\nIdentity lock: <Subject 1> is the exact same person as "
                            "<Picture 1>, fully_preserved throughout - identical face, "
                            "hair color, hairstyle and hair length ending at exactly "
                            "the same point, and the same body proportions in every "
                            "frame; only outfit/accessories change, never the person.")
        job["log"].append("人物固定文を補ったにゃん（顔・髪の長さ・体型）")
    voice_audio = job.get("voice_audio", True)
    sfx_audio = job.get("sfx_audio", True)
    sb_cuts = (job.get("storyboard") or {}).get("cuts") or []
    all_dialogue = (list(job.get("dialogue") or []) +
                    cut_dialogue_lines(sb_cuts, job.get("seconds")))
    if all_dialogue:
        voice_audio = True  # セリフがあれば音声は自動ON
        prompt_text = apply_dialogue(prompt_text, all_dialogue,
                                     job.get("seconds"), sfx_audio=sfx_audio)
        job["log"].append(f"セリフ{len(all_dialogue)}行を公式形式で確定挿入"
                          "（音声ON自動）")
    if job.get("mode") != "v2v":
        # V2Vは build_v2v_prompt 側で soundscape に反映済み
        prompt_text = apply_audio_directive(prompt_text, voice_audio, sfx_audio,
                                            has_dialogue=bool(all_dialogue))
    job["log"].append(
        f"音声設定: 音声={'ON' if voice_audio else 'OFF'} / "
        f"効果音={'ON' if sfx_audio else 'OFF'}"
        + ("（両方OFF=無音 --audio none）" if not voice_audio and not sfx_audio else ""))
    vram_budget = "8gb"
    job["vram_budget"] = vram_budget
    job["log"].append(f"VRAM予算: {vram_budget}（8GB固定）")
    prompt_file = jdir / "prompt.txt"; prompt_file.write_text(prompt_text, encoding="utf-8")
    out = jdir / "output.mp4"
    job["status"] = "running"; job["started"] = time.time()
    _save_meta(job)
    try:
        if job.get("extend_from"):
            # v60: 前区間の最後の安定フレームをINフレームへ自動セット
            prev_out = JOBS_DIR / job["extend_from"] / "output.mp4"
            if MOCK:
                job["log"].append("mock延長: フレーム抽出は省略")
            elif not prev_out.exists():
                raise RuntimeError("前区間の動画が無いため延長できないにゃん")
            else:
                info = extract_stable_last_frame(prev_out, jdir / "first_frame.png")
                job["first_frame"] = "first_frame.png"
                job.setdefault("extend_info", {})["frame"] = info
                job["log"].append(
                    f"延長: 前区間 {info['t']}秒地点の安定フレームをINへ"
                    f"（終端から{info['offset_from_end']}秒前・{info['method']}）")
                _save_meta(job)
        if MOCK:
            for i, (pct, stage) in enumerate([(8,"プロンプト解析中"),(35,"モデル読込完了・生成中"),(60,"生成中"),(90,"デコード中")]):
                if _job_deleted(job):
                    raise RuntimeError("削除されたジョブ")
                job["percent"] = pct; job["stage"] = stage
                job["log"].append(f"mock {pct}%"); time.sleep(0.4)
            out.write_bytes(b"\x00\x00\x00\x18ftypmp42mock")
        else:
            # 外部生成（ComfyUI／別tela／プロンプト変換）が終わるまで待つ。
            # キュー投入は生成中でも受け付け、順番が来たらここで待機する。
            waited = False
            while True:
                if _job_deleted(job):
                    raise RuntimeError("削除されたジョブ")
                busy = comfy_busy()
                external = tela_pids()
                if not busy and not external and expanding["count"] == 0:
                    break
                why = (f"ComfyUI {busy} 生成中" if busy else
                       "別のtela生成中" if external else "プロンプト変換中")
                job["stage"] = f"外部生成待ち（{why}）"
                if not waited:
                    job["log"].append(f"外部生成が終わるまで待機: {why}")
                    waited = True
                _status_cache["at"] = 0
                time.sleep(5)
            if waited:
                job["log"].append("外部生成が終わったので開始するにゃん")
                job["started"] = time.time()  # 経過は実生成から数える
            mode = job.get("mode", "normal")
            if mode == "v2v":
                # Ref2VA: 1番目=動き元動画(<Video 1>)、2番目以降=キャラ画像(<Picture K>)。
                # promptは投入時に6セクション化済み。音声は元動画をそのまま使うのが既定。
                cmd = [TELA_EXE, "render",
                       "--checkpoint", "minimax_h3_ref2va_pruned_int8_convrot.safetensors",
                       "--quant", "dit=int8", "--quant", "vae-video-dec=fp16",
                       "--lora", "minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors:1.0:fold",
                       "--sampler", "euler", "--cfg", "1.0", "--shift", "12/3",
                       "--steps", "8"]
                for ref in job.get("refs", []):
                    cmd += ["--ref", ref + ":0.92mp"]
                cmd += ["--ref", job["guide_video"]]
                audio = ("none" if not voice_audio and not sfx_audio else
                         "forced" if job.get("keep_audio", True)
                         and voice_audio and sfx_audio else "generate")
            elif mode in ("identity", "normal") and job.get("refs") and not job.get("first_frame") \
                    and not job.get("last_frame"):
                # 人物固定の本命経路: FL2VAではなくRef2VAで参照条件付けする。
                # 参照1枚目=<Picture 1>人物、以降=衣装/小物。:max+full tokensで細部保持。
                cmd = [TELA_EXE, "render",
                       "--checkpoint", "minimax_h3_ref2va_pruned_int8_convrot.safetensors",
                       "--quant", "dit=int8", "--quant", "vae-video-dec=fp16",
                       "--lora", "minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors:1.0:fold",
                       "--sampler", "euler", "--cfg", "1.0", "--shift", "12/3",
                       "--steps", "8"]
                for ref in job.get("refs", []):
                    cmd += ["--ref", ref + ":max"]
                cmd += ["--ref-tokens", "full"]
                audio = ("none" if not voice_audio and not sfx_audio
                         else "generate")
                job["log"].append("人物固定モード（Ref2VA・参照1枚目=人物）")
            else:
                cmd = [TELA_EXE, "render",
                       "--checkpoint", "minimax_h3_fl2va_pruned_int8_convrot.safetensors",
                       "--quant", "dit=int8", "--quant", "vae-video-dec=fp16",
                       "--lora", "minimax_h3_fl2v_turbo_8step_v1.0_768p_comfyui_bf16.safetensors:1.0:fold",
                       "--sampler", "euler", "--cfg", "1.0", "--shift", "6/3",
                       "--knots", KNOTS]
                if job.get("first_frame"):
                    cmd += ["--first-frame", job["first_frame"]]
                if job.get("last_frame"):
                    cmd += ["--last-frame", job["last_frame"]]
                for ref in job.get("refs", []):
                    # 人物強化: 参照を高解像度(:max)で渡して顔・髪の固定を強める
                    cmd += ["--ref", ref + (":max" if mode == "identity" else "")]
                if mode == "identity" and job.get("refs"):
                    cmd += ["--ref-tokens", "full"]
                audio = ("none" if not voice_audio and not sfx_audio
                         else "generate")
            # v62: 詳細設定の追加LoRA（Turbo LoRAは別枠で常時適用のまま）
            for _le in clean_lora_entries(job.get("loras") or []):
                if _le["enabled"] and _le["strength"] != 0:
                    cmd += ["--lora", f"{_le['file']}:{_le['strength']:g}"]
                    job["log"].append(
                        f"追加LoRA: {_le['file']} 強度{_le['strength']:g}")
            cmd += ["--size", job["size"], "--frames", str(job["frames"]),
                   "--seed", str(job["seed"]), "--audio", audio,
                   "--vram-budget", vram_budget, "--preview", "off", "--offline",
                   "--prompt", "@" + str(prompt_file), "-o", str(out)]
            job["log"].append("mode=" + mode)
            env = dict(os.environ, TELA_MODELS=MODELS, TELA_FFMPEG=_ffmpeg_exe(), TELA_FFPROBE=_ffprobe_exe(), TELA_OVERWRITE="1")
            gpu_dev = clean_gpu_device(job.get("gpu_device"))
            if gpu_dev is not None:
                # tela renderに--deviceは無い（doctor/quantizeのみ）ため、
                # CUDA標準の可視デバイス指定で選択GPUだけを見せる。
                env["CUDA_VISIBLE_DEVICES"] = str(gpu_dev)
                env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
                job["log"].append(f"GPU選択: device {gpu_dev}（CUDA_VISIBLE_DEVICES）")
            unload_ollama(job)
            free_comfy_models(job)
            job["log"].append("tela render 開始")
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    env=env, cwd=str(jdir))
            job["pid"] = proc.pid
            running_procs[job["id"]] = proc
            if _job_deleted(job):
                _kill_proc_tree(proc)
            buf = b""
            while True:
                chunk = proc.stdout.read(4096)
                if not chunk: break
                buf += chunk
                parts = re.split(rb"[\r\n]+", buf); buf = parts.pop()
                for part in parts:
                    line = part.decode("utf-8", "replace").strip()
                    if line:
                        job["log"] = (job["log"] + [line])[-80:]
                        parse_progress(job, line)
            rc = proc.wait()
            if rc != 0 or not out.exists() or out.stat().st_size == 0:
                tail = next((x for x in reversed(job["log"]) if "out of memory" in x or x.startswith("tela:")), "")
                raise RuntimeError(f"tela終了コード {rc}。ログ末尾を確認してにゃん" + (f" / {tail}" if tail else ""))
        if job.get("smooth_derope") and not MOCK:
            run_smooth_derope(job, jdir, out, prompt_file, env)
        job["percent"] = 100; job["stage"] = "完了"; job["status"] = "done"
        job["size_bytes"] = out.stat().st_size
        job["out_ext"] = ".mp4"
        if job.get("extend_from") and not MOCK:
            try:
                prev_out = JOBS_DIR / job["extend_from"] / "output.mp4"
                if prev_out.exists():
                    job["seam_qc"] = seam_qc(prev_out, out)
                    if job["seam_qc"]:
                        job["log"].append(
                            f"継ぎ目QC: {job['seam_qc']['grade']} "
                            f"{job['seam_qc']['score']}/100"
                            + ("（この区間だけ作り直し推奨）"
                               if job["seam_qc"]["recommend_retake"] else ""))
            except Exception:
                pass
        copy_to_save_dir(job, out)
    except Exception as e:
        job["status"] = "error"; job["stage"] = "エラー"; job["error"] = str(e)
    finally:
        job["elapsed"] = round(time.time() - job.get("started", time.time()), 1)
        running_procs.pop(job["id"], None)
        if _job_deleted(job):
            shutil.rmtree(jdir, ignore_errors=True)
        else:
            _save_meta(job); update_project_result(job)
        _status_cache["at"] = 0

def dispatcher():
    """単一ワーカー: キューをFIFOで1件ずつ実行する。"""
    while True:
        with queue_cond:
            while not queue_ids:
                queue_cond.wait()
            jid = queue_ids.pop(0)
            job = jobs.get(jid)
            if not job or job.get("status") != "queued":
                continue
            running["id"] = jid
        _status_cache["at"] = 0
        try:
            run_job(job)
        except Exception as e:  # run_job内で処理済みのはずだが念のため
            job["status"] = "error"; job["stage"] = "エラー"; job["error"] = str(e)
            _save_meta(job)
        with queue_cond:
            if running["id"] == jid:
                running["id"] = None
            queue_cond.notify_all()
        _status_cache["at"] = 0


# ===== v39: 完成動画 自動QC (無料/ローカル, GPU不使用, 8GB配慮) =====
# ffprobe で尺/解像度/fps/音声、ffmpeg で 2fps・160px へ落とした
# フレーム列を純Python解析。黒フレーム/静止/急変/ぼけ/肌色領域の急変
# (顔・手候補)/高周波ノイズ急増(文字・溶け候補)/中央物体の変形候補を
# 「候補」としてスコア化する。断定ではなく目視確認の入口。
_qc_cache = {}
_qc_lock = threading.Lock()

def _qc_probe(path):
    exe = _ffprobe_exe()
    try:
        r = subprocess.run([exe, "-v", "quiet", "-print_format", "json",
                            "-show_format", "-show_streams", str(path)],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=30)
        d = json.loads(r.stdout or "{}")
    except Exception:
        d = {}
    v = next((s for s in d.get("streams", []) if s.get("codec_type") == "video"), {})
    a = next((s for s in d.get("streams", []) if s.get("codec_type") == "audio"), None)
    fps = 0.0
    try:
        n, dn = (v.get("avg_frame_rate") or "0/1").split("/")
        fps = float(n) / float(dn) if float(dn) else 0.0
    except Exception:
        pass
    return {"duration": round(float(d.get("format", {}).get("duration") or 0), 3),
            "width": v.get("width"), "height": v.get("height"),
            "fps": round(fps, 2), "frames": v.get("nb_frames"),
            "vcodec": v.get("codec_name"), "has_audio": bool(a),
            "acodec": a.get("codec_name") if a else None,
            "size_bytes": Path(path).stat().st_size if Path(path).exists() else 0}

def _qc_frames(path, fps=2, w=160):
    """160px幅 rgb24 フレーム列を返す (メモリ軽量: 15秒で30枚×約43KB)。"""
    exe = _ffmpeg_exe()
    # 高さは偶数へ丸めて取得後に実寸を逆算する
    vf = f"fps={fps},scale={w}:-2"
    try:
        r = subprocess.run([exe, "-v", "quiet", "-i", str(path), "-vf", vf,
                            "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                           capture_output=True, timeout=120)
        raw = r.stdout
    except Exception:
        return [], w, 0
    # 16:9想定で高さ推定し、割り切れる高さを探す
    for h in (90, 88, 92, 120, 180, 240, 86, 94):
        fs = w * h * 3
        if fs and len(raw) % fs == 0 and len(raw) >= fs:
            return [raw[i:i+fs] for i in range(0, len(raw), fs)], w, h
    return [], w, 0

def _qc_analyze(path):
    meta = _qc_probe(path)
    frames, w, h = _qc_frames(path)
    issues = []   # {t, kind, label, severity 1-3, detail}
    series = []
    prev = None
    hist = []  # v55: 直近サンプル (意図したズーム/アクションの誤検出低減用)
    for idx, fr in enumerate(frames):
        t = round(idx * 0.5, 1)
        n = w * h
        lum = [0.0] * n
        skin = 0; sat_sum = 0.0
        for i in range(n):
            r, g, b = fr[i*3], fr[i*3+1], fr[i*3+2]
            lum[i] = 0.299*r + 0.587*g + 0.114*b
            mx, mn = max(r, g, b), min(r, g, b)
            sat_sum += (mx - mn)
            # 肌色候補 (顔・手): R>G>B, 赤み優勢, 中明度
            if r > 110 and 55 < g < 195 and b < 180 and r > g > b and (r - b) > 48 and (r - g) > 18 and mx - mn > 42:
                skin += 1
        mean_lum = sum(lum) / n
        dark_ratio = sum(1 for x in lum if x < 16) / n
        # エッジ量 (水平勾配) と高周波 (隣接差の符号反転近似)
        edge = 0.0; hf = 0
        for y in range(h):
            base = y * w
            for x in range(1, w):
                d = abs(lum[base+x] - lum[base+x-1])
                edge += d
                if d > 42:
                    hf += 1
        edge_mean = edge / n
        hf_ratio = hf / n
        diff = None; hist_diff = None
        if prev is not None:
            diff = sum(abs(a-b) for a, b in zip(lum, prev["lum"])) / n
            hist_diff = abs(mean_lum - prev["mean_lum"])
        cur = {"t": t, "mean_lum": round(mean_lum, 1), "dark": round(dark_ratio, 3),
               "edge": round(edge_mean, 2), "hf": round(hf_ratio, 4),
               "skin": round(skin / n, 4), "sat": round(sat_sum / n, 1),
               "diff": round(diff, 2) if diff is not None else None}
        series.append(cur)
        # --- 判定 ---
        if dark_ratio > 0.92:
            issues.append({"t": t, "kind": "black", "label": "黒フレーム候補",
                           "severity": 3, "detail": f"暗部{dark_ratio:.0%}"})
        elif mean_lum < 18:
            issues.append({"t": t, "kind": "dark", "label": "極端に暗い候補",
                           "severity": 2, "detail": f"平均輝度{mean_lum:.0f}"})
        if prev is not None and diff is not None:
            if diff < 0.35 and mean_lum > 18:
                issues.append({"t": t, "kind": "freeze", "label": "静止・フリーズ候補",
                               "severity": 2, "detail": f"前フレーム差{diff:.2f}"})
            # v55: アクション/アニメで常時差分が大きい動画は基準を上げる
            # (絶対値だけでなく直近中央値からの跳ね上がりで判定)
            past_diffs = sorted(x["diff"] for x in hist[-8:] if x.get("diff") is not None)
            base_diff = past_diffs[len(past_diffs)//2] if past_diffs else 0
            if len(past_diffs) >= 2 and diff > 34 and diff > base_diff * 1.6 + 10:  # v58: 冒頭の動き出しは急変にしない
                issues.append({"t": t, "kind": "jump", "label": "急変・カット/崩れ候補",
                               "severity": 2, "detail": f"前フレーム差{diff:.1f}（通常{base_diff:.0f}）"})
            # 肌色領域の急変 = 顔/手の出現・消失・溶け候補
            sd = abs(cur["skin"] - prev["skin"])
            # v55: 肌色が数サンプルかけてなだらかに増減する意図した
            # ズームイン/アウトは急変とみなさない (前回変化が今回の
            # 35%以上あり同方向なら漸進的と判定)。1ステップで跳ねる
            # 場合だけ拾う。
            prev_sd = (prev["skin"] - hist[-2]["skin"]) if len(hist) >= 2 else 0
            cur_sd = cur["skin"] - prev["skin"]
            gradual = (prev_sd * cur_sd > 0 and abs(prev_sd) >= abs(cur_sd) * 0.35
                       and sd <= 0.16)
            if sd > 0.055 and max(cur["skin"], prev["skin"]) > 0.03 and not gradual:
                issues.append({"t": t, "kind": "skin_jump",
                               "label": "顔・手まわり急変候補",
                               "severity": 1,
                               "detail": f"肌色領域 {prev['skin']:.1%}→{cur['skin']:.1%}"})
            # 高周波の急増 = 疑似文字・溶け・ノイズ候補
            if cur["hf"] > 0.034 and cur["hf"] > prev["hf"] * 2.2 + 0.008:
                issues.append({"t": t, "kind": "hf_spike",
                               "label": "文字崩れ・溶け候補",
                               "severity": 2,
                               "detail": f"高周波 {prev['hf']:.1%}→{cur['hf']:.1%}"})
            # エッジ量の急落 = ぼけ・溶け候補
            if prev["edge"] > 4.5 and cur["edge"] < prev["edge"] * 0.55:
                issues.append({"t": t, "kind": "blur_drop",
                               "label": "ぼけ・輪郭溶け候補",
                               "severity": 2,
                               "detail": f"エッジ {prev['edge']:.1f}→{cur['edge']:.1f}"})
        hist.append(cur)
        prev = {**cur, "lum": lum}
    # v55: 単発サンプルだけの静止/ぼけ/高周波はノイズとして落とす
    # (次サンプルでも続く、または極端な場合だけ残す)
    def _sustained(it):
        i = int(round(it["t"] * 2))
        nxt = series[i + 1] if i + 1 < len(series) else None
        if it["kind"] == "freeze":
            return (nxt is not None and nxt.get("diff") is not None
                    and nxt["diff"] < 0.6)
        if it["kind"] == "blur_drop" and nxt is not None and i >= 1:
            return nxt["edge"] < series[i - 1]["edge"] * 0.75
        if it["kind"] == "hf_spike" and nxt is not None and i >= 1:
            return nxt["hf"] > series[i - 1]["hf"] * 1.5 + 0.004
        if it["kind"] == "skin_jump" and nxt is not None and i >= 1:
            cur_sd = series[i]["skin"] - series[i - 1]["skin"]
            nxt_sd = nxt["skin"] - series[i]["skin"]
            # 次も同方向へ小さく続く = ズーム遷移の途中。落とす
            if cur_sd * nxt_sd > 0 and abs(nxt_sd) < abs(cur_sd) * 0.6 \
                    and abs(cur_sd) <= 0.16:
                return False
        return True
    issues = [it for it in issues if _sustained(it)]
    # 連続する同種issueは代表1件へ圧縮 (区間表示)
    merged = []
    for it in sorted(issues, key=lambda x: (x["kind"], x["t"])):
        if merged and merged[-1]["kind"] == it["kind"] and it["t"] - merged[-1]["t_end"] <= 1.0:
            merged[-1]["t_end"] = it["t"]; merged[-1]["count"] += 1
            merged[-1]["severity"] = max(merged[-1]["severity"], it["severity"])
        else:
            merged.append({**it, "t_end": it["t"], "count": 1})
    merged.sort(key=lambda x: x["t"])
    # スコア: 重大度と区間数で減点
    score = 100
    per_kind = {}
    for it in merged:
        d = {1: 2, 2: 7, 3: 16}[it["severity"]] + min(4, it["count"] - 1)
        cap = 4 if it["kind"] == "skin_jump" else 16
        per_kind[it["kind"]] = min(cap, per_kind.get(it["kind"], 0) + d)
    # v55: 同時刻の急変+顔手急変は同一事象の二重減点を避ける
    jump_ts = [it["t"] for it in merged if it["kind"] == "jump"]
    if jump_ts and "skin_jump" in per_kind:
        overlap = any(abs(it["t"] - jt) <= 0.5 for it in merged
                      if it["kind"] == "skin_jump" for jt in jump_ts)
        if overlap:
            per_kind["skin_jump"] = min(per_kind["skin_jump"], 2)
    score -= sum(per_kind.values())
    if not meta["has_audio"]:
        score -= 4
    if meta["duration"] and meta["duration"] < 1:
        score -= 20
    score = max(0, min(100, score))
    # 怪しいフレーム代表時刻 (重大度順に最大6)
    picks = []
    for it in sorted(merged, key=lambda x: (-x["severity"], x["t"])):
        if all(abs(it["t"] - p["t"]) > 1.0 for p in picks):
            picks.append({"t": it["t"], "label": it["label"], "kind": it["kind"]})
        if len(picks) >= 6:
            break
    picks.sort(key=lambda x: x["t"])
    return {"meta": meta, "score": score,
            "grade": "◎" if score >= 90 else "○" if score >= 75 else "△" if score >= 55 else "×",
            "issues": merged, "picks": picks, "series": series,
            "sampled_frames": len(frames), "sample_fps": 2,
            "note": "候補検出です。顔・手・瓶・文字の崩れ断定ではなく目視確認の入口です"}

def run_qc(job_id):
    """ジョブ出力へQC実行し qc.json へキャッシュ。"""
    with _qc_lock:
        if job_id in _qc_cache:
            return _qc_cache[job_id]
    d = JOBS_DIR / job_id
    f = d / "output.mp4"
    if not f.exists():
        return None
    cache_f = d / "qc.json"
    if cache_f.exists():
        try:
            data = json.loads(cache_f.read_text(encoding="utf-8"))
            with _qc_lock:
                _qc_cache[job_id] = data
            return data
        except Exception:
            pass
    data = _qc_analyze(f)
    data["job_id"] = job_id
    try:
        cache_f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    with _qc_lock:
        _qc_cache[job_id] = data
    return data

def qc_frame_jpeg(path, t, width=480):
    exe = _ffmpeg_exe()
    try:
        r = subprocess.run([exe, "-v", "quiet", "-ss", str(max(0.0, t)),
                            "-i", str(path), "-frames:v", "1",
                            "-vf", f"scale={width}:-2", "-f", "image2pipe",
                            "-vcodec", "mjpeg", "-q:v", "4", "-"],
                           capture_output=True, timeout=30)
        return r.stdout if r.stdout[:2] == b"\xff\xd8" else None
    except Exception:
        return None


# ===== v46: QCフィードバック再生成 =====
# QC指摘(kind)ごとに、再生成プロンプトへ足す修正指示と日本語ラベル。
# 元ジョブ設定は引き継ぎ、プロンプト末尾へ確定ブロックを付けるだけ。
QC_FIXES = {
    "skin_jump": ("顔・手の動きを小さくゆっくりに",
        "Keep the exact same gesture, pose sequence and camera movement as "
        "described above, but perform the face and hand movement slightly "
        "smaller and slower so it stays clean. Fingers stay natural and "
        "clearly separated and never merge into the face or body. The same "
        "face, hairstyle and hands keep exactly the same shape in every "
        "frame."),
    "blur_drop": ("シャープで輪郭くっきり",
        "Sharp focus throughout with crisp, clean edges and fine detail. "
        "No blur, no soft melting outlines, no smearing during motion."),
    "hf_spike": ("文字・ロゴなしを強化",
        "Absolutely no text, letters, numbers, logos, labels, watermarks or "
        "signage anywhere in the frame. Product surfaces and backgrounds "
        "stay clean, plain and unmarked."),
    "black": ("黒フレームなし・明るく",
        "Bright, well-lit exposure in every frame. No black frames, no "
        "fade to black, no sudden darkness."),
    "dark": ("明るさを上げる",
        "Raise the overall brightness with clear, even lighting so the "
        "subject is always fully visible. No murky or underexposed frames."),
    "freeze": ("止まらず動き続ける",
        "Continuous gentle motion through the whole clip: the subject and "
        "background keep moving subtly and never freeze or hold a still "
        "frame."),
    "jump": ("急変・カットなしで滑らかに",
        "Keep the exact same camera movement, framing changes and timing "
        "as described above, but make every transition continuous and "
        "gradual: no sudden cuts, jumps, teleporting, morphing or abrupt "
        "changes of pose, costume or scenery within the shot."),
    "no_audio": ("音声をしっかり入れる",
        "Include clear, natural audio for the whole clip as specified "
        "(voice and/or sound effects); do not output a silent video."),
}

def qc_anchor_frames(src_dir, qc):
    """v55: 元動画からアンカー画像 (先頭/中盤) を切り出す。
    再生成で人物・構図・カメラ開始位置を元動画へ寄せるため。"""
    src = src_dir / "output.mp4"
    if not src.exists():
        return []
    meta = (qc or {}).get("meta") or {}
    dur = float(meta.get("duration") or 0)
    first_issue = min([it["t"] for it in (qc or {}).get("issues") or []],
                      default=dur or 5)
    mid_t = max(0.3, min(dur * 0.3 if dur else 1.0, first_issue - 0.6))
    out = []
    for name, t in (("qc_anchor_first.jpg", 0.1), ("qc_anchor_mid.jpg", mid_t)):
        data = qc_frame_jpeg(src, t, width=1024)
        if data:
            (src_dir / name).write_bytes(data)
            out.append(name)
    return out

def qc_feedback_block(qc, job):
    """QC結果から (確定ブロック文字列, 修正ラベル一覧, kind一覧) を作る。"""
    kinds = []
    for it in (qc or {}).get("issues") or []:
        k = it.get("kind")
        if k in QC_FIXES and k not in kinds:
            kinds.append(k)
    meta = (qc or {}).get("meta") or {}
    if not meta.get("has_audio") and (job.get("voice_audio") or job.get("sfx_audio")):
        if "no_audio" not in kinds:
            kinds.append("no_audio")
    if not kinds:
        return "", [], []
    fixes = [QC_FIXES[k][0] for k in kinds]
    lines = ["QC FEEDBACK FIXES (minimal corrections only. Keep the SAME "
             "person: identical face, hairstyle, outfit and body. Keep the "
             "SAME scene, composition, camera movement, framing and timing "
             "as described above. Do not redesign the subject or the shot; "
             "only fix the defects below, with strong temporal "
             "consistency):"]
    lines += [f"- {QC_FIXES[k][1]}" for k in kinds]
    return "\n".join(lines), fixes, kinds

def qc_soften_prompt(prompt, kinds):
    """v58: QC再生成時、元プロンプトの「突然/高速」表現が修正指示と
    衝突して崩れが再発するため、キャラ・カメラ指定は残したまま
    速度表現だけ穏やかに置き換える。"""
    if not ({"jump", "skin_jump"} & set(kinds or [])):
        return prompt
    subs = [
        (r"\bsuddenly\b", "smoothly"), (r"\bsudden\b", "gradual"),
        (r"\bvery fast\b", "at a moderate pace"),
        (r"\brapidly\b", "smoothly"), (r"\brapid\b", "smooth"),
        (r"\bquickly\b", "smoothly"), (r"\bfast\b", "moderate"),
        (r"\bwhipping\b", "flowing"), (r"\bwhips\b", "flows"),
    ]
    out = prompt or ""
    for pat, rep in subs:
        out = re.sub(pat, rep, out, flags=re.I)
    return out

def strip_qc_feedback(prompt):
    """前回のQCフィードバック確定ブロックを剥がす（重ね掛け防止）。"""
    return re.split(r"\n\s*QC FEEDBACK FIXES\b", prompt or "")[0].rstrip()


# ===== v60: 延長（続きを生成）+ 人物強化自動引き継ぎ + 区間結合 =====
# 独立ボタン（OUTPUT MONITOR下）と人物強化パネル側チェックの2入口は
# 同じ延長エンジンを使う。最後の安定フレームを次のINフレームにし、
# 元ジョブのプロンプト/参照/シネマ/秒数/音声を引き継ぐ。人物強化
# モードなら人物参照とIDENTITY LOCKを必ず引き継ぐ。区間はチェーン
# （最大10区間）として保持し、冒頭重複4フレーム切り+4フレーム
# クロスフェードで1本へ結合できる。継ぎ目QCは前区間末尾と次区間
# 冒頭（トリム後）のフレーム差分・色味差・エッジ比で測る。
EXTEND_MAX_SEGMENTS = 10
EXTEND_TRIM_FRAMES = 4
EXTEND_FADE_FRAMES = 4
EXTEND_BLOCK = (
    "\n\nCONTINUATION (this clip continues directly from the previous clip; "
    "the IN frame is the exact last frame of the previous clip): "
    "Start from the IN frame with no cut, no jump and no restart of the motion. "
    "The IN frame defines the pose, background, lighting and camera position at "
    "the start; the reference image(s) define the character's face, hairstyle, "
    "hair length and outfit. Keep the same person, same outfit, same background "
    "and same color grading as the IN frame, and continue the movement smoothly "
    "and slowly from that exact pose. Do not change the scene, do not teleport, "
    "do not morph the face or costume.")
chains = {}  # chain_id -> {id, segments:[job_id...], created, stale_from}
_chain_lock = threading.Lock()

def _ffmpeg_exe():
    global FFMPEG, FFMPEG_OK
    if Path(FFMPEG).exists():
        return FFMPEG
    found = _find_ff_tool("ffmpeg")  # 起動後に置かれた場合も拾う
    if Path(found).exists():
        FFMPEG, FFMPEG_OK = found, True
        return FFMPEG
    raise RuntimeError(
        "ffmpeg が見つかりません。ffmpeg をインストールして PATH に入れるか、"
        "環境変数 TELA_FFMPEG に ffmpeg.exe のフルパスを設定して"
        "サーバーを再起動してください。")

def _ffprobe_exe():
    global FFPROBE, FFPROBE_OK
    if Path(FFPROBE).exists():
        return FFPROBE
    found = _find_ff_tool("ffprobe")
    if Path(found).exists():
        FFPROBE, FFPROBE_OK = found, True
        return FFPROBE
    return FFPROBE  # 呼び出し側は失敗時に空dict等へフォールバックする

def _small_frame_at(path, t, w=160):
    """指定時刻の160px rgb24フレーム1枚。(bytes,w,h) 失敗時 (None,w,0)。"""
    try:
        r = subprocess.run([_ffmpeg_exe(), "-v", "quiet", "-ss", f"{max(0.0, t):.3f}",
                            "-i", str(path), "-frames:v", "1",
                            "-vf", f"scale={w}:-2", "-f", "rawvideo",
                            "-pix_fmt", "rgb24", "-"],
                           capture_output=True, timeout=60)
        raw = r.stdout
    except Exception:
        return None, w, 0
    for h in (90, 88, 92, 120, 180, 240, 86, 94, 284):
        if len(raw) == w * h * 3:
            return raw, w, h
    # 高さ逆算（割り切れる場合のみ）
    if raw and len(raw) % (w * 3) == 0:
        return raw, w, len(raw) // (w * 3)
    return None, w, 0

def _frame_stats(raw, w, h):
    n = w * h
    lum = [0.0] * n
    sr = sg = sb = 0
    for i in range(n):
        r, g, b = raw[i*3], raw[i*3+1], raw[i*3+2]
        lum[i] = 0.299*r + 0.587*g + 0.114*b
        sr += r; sg += g; sb += b
    edge = 0.0
    for y in range(h):
        base = y * w
        for x in range(1, w):
            edge += abs(lum[base+x] - lum[base+x-1])
    return {"lum": lum, "mean_rgb": (sr/n, sg/n, sb/n),
            "edge": edge / n, "mean_lum": sum(lum) / n}

def extract_stable_last_frame(src, dst):
    """終端0.6秒からブレの少ない安定フレームを選んで全解像度PNG保存。
    判定: シャープさ(エッジ量) - 動き量(前フレーム差)*0.8 + 新しさボーナス。
    戻り値 info dict。失敗時は最終フレームへフォールバック。"""
    meta = _qc_probe(src)
    dur = float(meta.get("duration") or 0)
    fps = float(meta.get("fps") or 24) or 24.0
    if dur <= 0:
        raise RuntimeError("元動画の尺が取れないにゃん")
    win = min(0.6, max(0.2, dur * 0.2))
    start = max(0.0, dur - win)
    step = 1.0 / min(fps, 24.0)
    cands = []
    prev = None
    if start > step:  # 先頭候補の動き量も公平に測る
        raw0, w0, h0 = _small_frame_at(src, start - step)
        if raw0:
            prev = _frame_stats(raw0, w0, h0)
    t = start
    while t < dur - 0.01:
        raw, w, h = _small_frame_at(src, t)
        if raw:
            st = _frame_stats(raw, w, h)
            motion = (sum(abs(a-b) for a, b in zip(st["lum"], prev["lum"]))
                      / len(st["lum"])) if prev else 0.0
            cands.append({"t": round(t, 3), "edge": round(st["edge"], 2),
                          "motion": round(motion, 2)})
            prev = st
        t += step
    if cands:
        n = len(cands)
        for i, c in enumerate(cands):
            c["score"] = round(c["edge"] - c["motion"] * 0.8
                               + (i / max(1, n - 1)) * c["edge"] * 0.15, 2)
        best = max(cands, key=lambda c: c["score"])
        pick_t, method = best["t"], "stable"
    else:
        best, pick_t, method = {}, max(0.0, dur - 0.04), "last-frame-fallback"
    r = subprocess.run([_ffmpeg_exe(), "-y", "-v", "quiet", "-ss", f"{pick_t:.3f}",
                        "-i", str(src), "-frames:v", "1", str(dst)],
                       capture_output=True, timeout=120)
    if r.returncode != 0 or not Path(dst).exists() or not Path(dst).stat().st_size:
        raise RuntimeError("最後のフレーム抽出に失敗したにゃん")
    return {"t": pick_t, "duration": dur, "offset_from_end": round(dur - pick_t, 3),
            "method": method, "candidates": len(cands),
            "edge": best.get("edge"), "motion": best.get("motion")}

def seam_qc(prev_path, next_path):
    """継ぎ目QC: 前区間末尾フレーム vs 次区間トリム後冒頭フレーム。
    MAD(輝度平均絶対差)/色味差/エッジ比から100点満点。
    較正(2026-12-20実測): 連続フレームペア=97点前後、場面ジャンプ=10点台。
    70点未満で「この区間だけ作り直し推奨」。"""
    pm, nm = _qc_probe(prev_path), _qc_probe(next_path)
    pdur = float(pm.get("duration") or 0)
    nfps = float(nm.get("fps") or 24) or 24.0
    trim_t = EXTEND_TRIM_FRAMES / nfps
    praw, w, h = _small_frame_at(prev_path, max(0.0, pdur - 0.05))
    nraw, w2, h2 = _small_frame_at(next_path, trim_t)
    if not praw or not nraw or (w, h) != (w2, h2):
        return None
    ps, ns = _frame_stats(praw, w, h), _frame_stats(nraw, w, h)
    n = w * h
    mad = sum(abs(a-b) for a, b in zip(ps["lum"], ns["lum"])) / n
    color = sum(abs(a-b) for a, b in zip(ps["mean_rgb"], ns["mean_rgb"])) / 3
    edge_ratio = (ns["edge"] / ps["edge"]) if ps["edge"] > 0.1 else 1.0
    # 動きの速い動画は連続でもMADが大きい。区間内の通常の動き量
    # (末尾0.45秒前→0.23秒前) を基準にし、超過分だけ減点する。
    base_mad = mad
    braw, bw, bh = _small_frame_at(prev_path, max(0.0, pdur - 0.45))
    craw, cw, chh = _small_frame_at(prev_path, max(0.0, pdur - 0.23))
    if braw and craw and (bw, bh) == (w, h) == (cw, chh):
        bs = _frame_stats(braw, w, h); cs = _frame_stats(craw, w, h)
        base_mad = sum(abs(a-b) for a, b in zip(bs["lum"], cs["lum"])) / n
    excess = max(0.0, mad - base_mad * 1.2)
    score = 100 - min(50, excess * 1.8) - min(30, color * 1.5) \
        - min(20, abs(math.log(max(0.05, edge_ratio))) * 30)
    score = max(0, min(100, round(score)))
    return {"score": score,
            "grade": "◎" if score >= 85 else "○" if score >= 70
                     else "△" if score >= 55 else "×",
            "mad": round(mad, 2), "base_mad": round(base_mad, 2),
            "excess_mad": round(excess, 2),
            "color_diff": round(color, 2),
            "edge_ratio": round(edge_ratio, 3),
            "recommend_retake": score < 70,
            "threshold": 70, "trim_frames": EXTEND_TRIM_FRAMES}

def _chain_of(job):
    cid = job.get("chain_id")
    return chains.get(cid) if cid else None

def _resolve_chain(src):
    """元ジョブのチェーンを解決。途中区間から延長する場合はそこまでで分岐。"""
    ch = _chain_of(src)
    if ch and src.get("_concat_source"):
        return ch
    if ch and src["id"] in ch["segments"]:
        idx = ch["segments"].index(src["id"])
        if idx == len(ch["segments"]) - 1:
            return ch
        segs = ch["segments"][:idx + 1]
    else:
        segs = [src["id"]]
    cid = uuid.uuid4().hex
    ch = {"id": cid, "segments": segs, "created": time.time(),
          "stale_from": None}
    chains[cid] = ch
    for i, sid in enumerate(segs):
        j = jobs.get(sid)
        if j:
            j["chain_id"] = cid; j["chain_index"] = i; _save_meta(j)
    return ch

def _resolve_chain_branch(src):
    """分岐延長: 元動画までの区間を共有したまま新しい枝チェーンを作る。
    共有区間の chain_id は書き換えない（元の枝を壊さない）。"""
    ch = _chain_of(src)
    if src.get("_concat_source") and src.get("concat_segments"):
        segs = list(src["concat_segments"])
    elif ch and src["id"] in ch["segments"]:
        segs = ch["segments"][:ch["segments"].index(src["id"]) + 1]
    elif src.get("concat_segments"):
        segs = list(src["concat_segments"])
    else:
        segs = [src["id"]]
    cid = uuid.uuid4().hex
    ch2 = {"id": cid, "segments": segs, "created": time.time(),
           "stale_from": None, "branch_from": src["id"]}
    chains[cid] = ch2
    return ch2

def _enqueue_new(new_jobs):
    """複数ジョブを原子的にキュー投入。容量不足ならNone。"""
    with queue_cond:
        if len(queue_ids) + len(new_jobs) > MAX_QUEUE:
            return None
        for job in new_jobs:
            jobs[job["id"]] = job
            queue_ids.append(job["id"])
            update_project_result(job)
        ahead = len(queue_ids) - len(new_jobs) + (1 if running["id"] else 0)
        queue_cond.notify_all()
    _status_cache["at"] = 0
    return ahead

def _extend_job(src, prev_id, chain, index, prompt, seconds, seed,
                dialogue=None, storyboard_cut=None, speaker_map=None,
                lora_strength=None, nsfw_mode=False):
    """延長区間ジョブ1件を作る（素材コピー込み、キュー投入は別）。"""
    mode = src.get("mode") or "normal"
    if mode == "v2v":
        mode = "identity" if src.get("refs") else "normal"
    if mode in ("upscale", "concat"):
        mode = "identity" if src.get("refs") else "normal"
    jid = uuid.uuid4().hex
    job = {k: src.get(k) for k in
           ("size", "refs", "voice_audio", "sfx_audio", "camera",
            "save_dir", "project_id", "idea", "ollama_model", "gpu_device",
            "identity_chain", "loras", "lora_preset")}
    if lora_strength is not None:
        loras = clean_lora_entries(job.get("loras") or [])
        nsfw_file = NSFW_VIDEO_LORA["file"]
        if any(e["file"] == nsfw_file for e in loras):
            for e in loras:
                if e["file"] == nsfw_file:
                    e["strength"] = lora_strength; e["enabled"] = True
        elif loras:
            for e in loras:
                if e["enabled"]:
                    e["strength"] = lora_strength
        elif nsfw_mode:
            loras = [{"file": nsfw_file, "strength": lora_strength,
                      "enabled": True}]
        job["loras"] = loras
    frames = int(round(seconds * 24))
    full = (prompt or "").strip()
    if "CONTINUATION (this clip continues" not in full:
        full += EXTEND_BLOCK
    if mode == "identity" and "IDENTITY LOCK (highest priority)" not in full:
        full += IDENTITY_LOCK
    if job.get("camera"):
        full = apply_camera_directive(full, job["camera"], seconds)
    # 絵コンテ区間セリフ: Ollamaを挟まず公式形式で確定挿入する。
    # 空欄カット（storyboard_cut指定あり・セリフなし）は喋らせない。
    seg_dialogue = _clean_dialogue(dialogue)
    if seg_dialogue:
        full = apply_dialogue(full, seg_dialogue, seconds,
                              speaker_map=speaker_map,
                              sfx_audio=job.get("sfx_audio", True))
        if "Speech rules:" not in full:
            full += ("\nSpeech rules: speak only the exact Japanese "
                     "dialogue line written above; do not invent extra "
                     "speech.")
        job["voice_audio"] = True
    elif storyboard_cut is not None:
        full += ("\nSpeech rules: no speech in this segment; sound "
                 "effects / ambience only. Do not invent dialogue.")
        job["voice_audio"] = False
    job.update({"id": jid, "status": "queued", "stage": "開始待ち",
                "percent": 2, "error": None, "elapsed": None,
                "size_bytes": None, "log": [], "prompt": full,
                "user_prompt": (prompt or "").strip(),
                "frames": frames, "seconds": round(seconds, 2),
                "seed": seed, "created": time.time(),
                "first_frame": None, "last_frame": None, "images": [],
                "mode": mode, "guide_video": None, "char_descs": [],
                "keep_audio": True, "storyboard": {"enabled": False, "cuts": []},
                "dialogue": seg_dialogue, "out_ext": None, "saved_path": None,
                "extend_from": prev_id, "chain_id": chain["id"],
                "chain_index": index,
                "extend_info": {"from_job": prev_id,
                                "identity_inherited": mode == "identity",
                                "refs_inherited": len(src.get("refs") or []),
                                "camera_inherited": bool(src.get("camera")),
                                "storyboard_cut": storyboard_cut,
                                "dialogue": seg_dialogue}})
    # 参照画像（人物参照含む）を元ジョブからコピーして引き継ぐ
    src_dir = JOBS_DIR / (src.get("_refs_from") or src["id"])
    jdir = JOBS_DIR / jid; jdir.mkdir(parents=True, exist_ok=True)
    for name in list(job.get("refs") or []):
        if name and (src_dir / name).exists():
            shutil.copy2(src_dir / name, jdir / name)
    _save_meta(job)
    return job

def _concat_job(chain, segment_ids, src):
    jid = uuid.uuid4().hex
    job = {"id": jid, "status": "queued", "stage": "開始待ち", "percent": 2,
           "error": None, "elapsed": None, "size_bytes": None, "log": [],
           "prompt": f"延長区間を1本に結合（{len(segment_ids)}区間）",
           "user_prompt": "", "size": (src or {}).get("size") or "1024x576",
           "frames": 0, "seed": 0, "seconds": None, "created": time.time(),
           "first_frame": None, "last_frame": None, "refs": [], "images": [],
           "mode": "concat", "guide_video": None, "char_descs": [],
           "keep_audio": True, "voice_audio": True, "sfx_audio": True,
           "camera": {}, "save_dir": (src or {}).get("save_dir"),
           "project_id": (src or {}).get("project_id"),
           "gpu_device": (src or {}).get("gpu_device"),
           "out_ext": None, "saved_path": None,
           "chain_id": chain["id"], "chain_index": None,
           "concat_segments": list(segment_ids)}
    _save_meta(job)
    return job

def register_external_source(fields, files):
    """外部動画素材を延長元ジョブ（完了扱い）として登録する。"""
    vf = (files.get("video") or [None])[0]
    if not vf or not vf.get("filename") or not vf.get("data"):
        return None, (400, "動画ファイルが無い")
    ext = Path(vf["filename"]).suffix.lower()
    if ext not in (".mp4", ".webm", ".mov", ".mkv", ".m4v"):
        return None, (400, "対応形式は mp4 / webm / mov / mkv / m4v だにゃん")
    if len(vf["data"]) > 500 * 1024 * 1024:
        return None, (400, "動画は500MBまでだにゃん")
    jid = uuid.uuid4().hex
    jdir = JOBS_DIR / jid; jdir.mkdir(parents=True, exist_ok=True)
    src = jdir / ("source" + ext)
    src.write_bytes(vf["data"])
    meta = _qc_probe(src)
    if not meta.get("duration") or not meta.get("width") or not meta.get("height"):
        shutil.rmtree(jdir, ignore_errors=True)
        return None, (400, "動画を読み取れなかったにゃん（尺・解像度が取れない形式かも）")
    out = jdir / "output.mp4"
    if ext == ".mp4" and meta.get("vcodec") in ("h264", "hevc", "av1"):
        shutil.copy2(src, out)
    else:
        r = subprocess.run([_ffmpeg_exe(), "-y", "-v", "quiet", "-i", str(src),
                            "-c:v", "libx264", "-pix_fmt", "yuv420p",
                            "-c:a", "aac", str(out)],
                           capture_output=True, timeout=600)
        if r.returncode != 0 or not out.exists() or not out.stat().st_size:
            shutil.rmtree(jdir, ignore_errors=True)
            return None, (400, "動画をmp4へ変換できなかったにゃん")
    ref_names = []
    for i, f in enumerate([f for f in (files.get("refs") or [])
                           if f.get("filename") and f.get("data")][:8], 1):
        rext = Path(f["filename"]).suffix.lower()
        if rext not in (".png", ".jpg", ".jpeg", ".webp"):
            rext = ".png"
        name = f"ref_{i:02d}{rext}"
        (jdir / name).write_bytes(f["data"])
        ref_names.append(name)
    w, h = int(meta["width"]), int(meta["height"])
    size = "576x1024" if h > w * 1.2 else "768x768" if abs(w - h) < w * 0.2 else "1024x576"
    mode = "identity" if (ref_names and fields.get("mode") == "identity") else "normal"
    dur = float(meta["duration"])
    job = {"id": jid, "status": "done", "stage": "完了", "percent": 100,
           "error": None, "elapsed": 0, "size_bytes": out.stat().st_size,
           "log": [f"外部動画素材を登録: {vf['filename']} "
                   f"{dur:.1f}秒 {w}x{h}"],
           "prompt": f"外部動画素材: {vf['filename']}",
           "user_prompt": "", "size": size,
           "frames": int(round(dur * 24)), "seed": 42,
           "seconds": round(min(30.0, max(1.0, dur)), 2),
           "created": time.time(), "first_frame": None, "last_frame": None,
           "refs": ref_names, "images": [], "mode": mode,
           "guide_video": None, "char_descs": [], "keep_audio": True,
           "voice_audio": True, "sfx_audio": True, "camera": {},
           "save_dir": fields.get("save_dir") or None,
           "project_id": fields.get("project_id") or None,
           "idea": "", "ollama_model": None, "gpu_device": fields.get("gpu_device") or "",
           "storyboard": {"enabled": False, "cuts": []}, "dialogue": [],
           "out_ext": ".mp4", "saved_path": None,
           "external_source": {"name": vf["filename"], "duration": dur,
                               "width": w, "height": h,
                               "vcodec": meta.get("vcodec"),
                               "has_audio": meta.get("has_audio")}}
    with queue_cond:
        jobs[jid] = job
    _save_meta(job)
    update_project_result(job)
    return {"id": jid, "external_source": job["external_source"],
            "mode": mode, "refs": len(ref_names), "size": size,
            "seconds": job["seconds"]}, None


def create_extend(src_id, body):
    """延長ジョブ群（repeat件）+任意で自動結合ジョブを投入する。"""
    src = jobs.get(src_id)
    if not src or src.get("status") != "done":
        return None, (400, "延長元の完了ジョブが無い")
    if src.get("mode") == "concat" and src.get("concat_segments"):
        # 結合済み動画から延長する時は最終区間の設定（人物強化・参照）を引き継ぐ
        last = jobs.get(src["concat_segments"][-1])
        if last:
            merged = dict(last)
            merged.update({"id": src["id"], "status": "done",
                           "chain_id": src.get("chain_id"),
                           "_concat_source": True, "_refs_from": last["id"]})
            src = merged
    if src.get("out_ext") == ".png" or src.get("mode") == "upscale":
        return None, (400, "動画ジョブだけ延長できるにゃん")
    if not (JOBS_DIR / src_id / "output.mp4").exists():
        return None, (400, "延長元の動画ファイルが無い")
    try:
        repeat = int(body.get("repeat") or 1)
    except (TypeError, ValueError):
        repeat = 1
    repeat = max(1, min(EXTEND_MAX_SEGMENTS - 1, repeat))
    prompts = body.get("prompts") if isinstance(body.get("prompts"), list) else []
    prompts = [str(p).strip()[:8000] for p in prompts]
    sb_cuts = _clean_cuts(body.get("storyboard_cuts")) \
        if isinstance(body.get("storyboard_cuts"), list) else []
    if sb_cuts and not prompts:
        prompts = [c.get("desc", "") for c in sb_cuts]
    # 区間セリフ（話者IDは全カットで一貫させる。開始秒は区間内の相対秒）
    seg_lines, speaker_map = [], None
    if sb_cuts:
        for c in sb_cuts:
            if str(c.get("dialogue") or c.get("line") or "").strip():
                seg_lines.append({"speaker": c.get("speaker", ""),
                                  "voice": c.get("voice", ""),
                                  "text": c.get("dialogue") or c.get("line")})
        speaker_map = dialogue_speaker_map(seg_lines)
    base_prompt = str(body.get("prompt") or "").strip()[:8000] \
        or src.get("user_prompt") or ""
    try:
        seconds = float(body.get("seconds") or src.get("seconds") or 5.2)
    except (TypeError, ValueError):
        seconds = float(src.get("seconds") or 5.2)
    seconds = max(1.0, min(30.0, seconds))
    seed_mode = str(body.get("seed_mode") or "increment")
    base_seed = int(src.get("seed") or 42)
    branch = bool(body.get("branch"))
    try:
        lora_strength = float(body.get("lora_strength"))
        lora_strength = round(max(0.4, min(1.0, lora_strength)), 2)
    except (TypeError, ValueError):
        lora_strength = None
    nsfw_mode = bool(body.get("nsfw_mode"))
    with _chain_lock:
        chain = _resolve_chain_branch(src) if branch else _resolve_chain(src)
        total = len(chain["segments"]) + repeat
        if total > EXTEND_MAX_SEGMENTS:
            return None, (400, f"区間は合計{EXTEND_MAX_SEGMENTS}までだにゃん"
                               f"（現在{len(chain['segments'])}区間）")
        new_jobs, prev_id = [], src_id
        for k in range(repeat):
            cut = sb_cuts[k] if k < len(sb_cuts) else None
            prompt = prompts[k] if k < len(prompts) and prompts[k] else \
                (cut.get("desc", "") if cut else base_prompt)
            if not prompt:
                return None, (400, "次の動きのプロンプトが要るにゃん")
            seg_dialogue = []
            if cut and str(cut.get("dialogue") or cut.get("line") or "").strip():
                off = cut.get("dialogue_start")
                seg_dialogue = [{
                    "speaker": cut.get("speaker", ""),
                    "voice": cut.get("voice", ""),
                    "start": (round(min(max(float(off), 0.0),
                                        max(0.0, seconds - 0.1)), 2)
                              if off is not None else None),
                    "text": cut.get("dialogue") or cut.get("line"),
                    "cut": k + 1}]
            seed = (base_seed if seed_mode == "same"
                    else secrets.randbelow(1000000) if seed_mode == "random"
                    else base_seed + len(chain["segments"]) + k)
            job = _extend_job(src, prev_id, chain,
                              len(chain["segments"]) + k,
                              prompt, seconds, seed,
                              dialogue=seg_dialogue,
                              storyboard_cut=(k + 1 if cut else None),
                              speaker_map=speaker_map,
                              lora_strength=lora_strength,
                              nsfw_mode=nsfw_mode)
            if seg_dialogue or (not cut and body.get("voice_audio")):
                job["voice_audio"] = True
                _save_meta(job)
            new_jobs.append(job)
            prev_id = job["id"]
        concat = None
        if body.get("auto_concat", True):
            concat = _concat_job(chain,
                                 chain["segments"] + [j["id"] for j in new_jobs],
                                 src)
            new_jobs.append(concat)
        ahead = _enqueue_new(new_jobs)
        if ahead is None:
            for job in new_jobs:
                shutil.rmtree(JOBS_DIR / job["id"], ignore_errors=True)
            return None, (429, f"キューがいっぱいだにゃん（最大{MAX_QUEUE}件待ち）")
        chain["segments"] += [j["id"] for j in new_jobs
                               if j.get("mode") != "concat"]
        chain["stale_from"] = None
    mode = src.get("mode") or "normal"
    return {"chain_id": chain["id"], "branch": branch,
            "source_job_id": src_id,
            "job_ids": [j["id"] for j in new_jobs if j.get("mode") != "concat"],
            "concat_job_id": concat["id"] if concat else None,
            "segments": chain["segments"], "ahead": ahead,
            "inherited": {"mode": mode,
                          "identity": mode == "identity",
                          "refs": len(src.get("refs") or []),
                          "camera": bool(src.get("camera")),
                          "seconds": seconds,
                          "voice_audio": bool(seg_lines) or
                           src.get("voice_audio", True),
                           "dialogue_segments": sum(
                               1 for c in sb_cuts
                               if str(c.get("dialogue") or
                                      c.get("line") or "").strip()),
                          "sfx_audio": src.get("sfx_audio", True),
                          "lora_strength": lora_strength}}, None

def retake_segment(chain_id, seg_id, body):
    """区間だけ作り直す。チェーン内の位置はそのまま差し替える。"""
    with _chain_lock:
        chain = chains.get(chain_id)
        if not chain or seg_id not in chain["segments"]:
            return None, (404, "区間が無い")
        idx = chain["segments"].index(seg_id)
        old = jobs.get(seg_id)
        if not old:
            return None, (404, "区間ジョブが無い")
        prompt = str(body.get("prompt") or "").strip()[:8000] \
            or old.get("user_prompt") or ""
        if not prompt:
            return None, (400, "プロンプトが要るにゃん")
        seconds = float(old.get("seconds") or 5.2)
        seed_mode = str(body.get("seed_mode") or "random")
        seed = (int(old.get("seed") or 42) if seed_mode == "same"
                else secrets.randbelow(1000000))
        if idx == 0:
            # 先頭区間: 元のINフレーム/参照ごと複製して作り直す
            job = _extend_job(old, None, chain, 0, prompt, seconds, seed,
                              dialogue=old.get("dialogue") or [],
                              storyboard_cut=(old.get("extend_info") or {})
                              .get("storyboard_cut"))
            job["extend_from"] = None
            job["prompt"] = re.sub(r"\n\nCONTINUATION \(this clip continues.*$",
                                   "", job["prompt"], flags=re.S)
            src_dir, jdir = JOBS_DIR / seg_id, JOBS_DIR / job["id"]
            for name in [old.get("first_frame"), old.get("last_frame")]:
                if name and (src_dir / name).exists():
                    shutil.copy2(src_dir / name, jdir / name)
            job["first_frame"] = old.get("first_frame")
            job["last_frame"] = old.get("last_frame")
            _save_meta(job)
        else:
            prev_id = chain["segments"][idx - 1]
            job = _extend_job(old, prev_id, chain, idx, prompt, seconds, seed,
                              dialogue=old.get("dialogue") or [],
                              storyboard_cut=(old.get("extend_info") or {})
                              .get("storyboard_cut"))
        if _enqueue_new([job]) is None:
            shutil.rmtree(JOBS_DIR / job["id"], ignore_errors=True)
            return None, (429, f"キューがいっぱいだにゃん（最大{MAX_QUEUE}件待ち）")
        chain["segments"][idx] = job["id"]
        # 後続区間は旧区間の末尾から生成済みなので継ぎ目が古くなる
        chain["stale_from"] = idx + 1 if idx + 1 < len(chain["segments"]) else None
        return {"chain_id": chain_id, "job_id": job["id"], "index": idx,
                "stale_from": chain["stale_from"]}, None

def chain_status(chain_id):
    chain = chains.get(chain_id)
    if not chain:
        return None
    segs = []
    for i, sid in enumerate(chain["segments"]):
        j = jobs.get(sid) or {}
        seam = j.get("seam_qc")
        if i > 0 and not seam and j.get("status") == "done":
            prev = JOBS_DIR / chain["segments"][i-1] / "output.mp4"
            cur = JOBS_DIR / sid / "output.mp4"
            if prev.exists() and cur.exists() and not MOCK:
                try:
                    seam = seam_qc(prev, cur)
                    if seam and j:
                        j["seam_qc"] = seam; _save_meta(j)
                except Exception:
                    seam = None
        segs.append({"index": i, "job_id": sid,
                     "status": j.get("status") or "unknown",
                     "seconds": j.get("seconds"), "mode": j.get("mode"),
                     "prompt": (j.get("user_prompt") or "")[:200],
                     "dialogue": j.get("dialogue") or [],
                     "storyboard_cut": (j.get("extend_info") or {})
                     .get("storyboard_cut"),
                     "seam_qc": seam,
                     "stale": chain.get("stale_from") is not None
                              and i >= chain["stale_from"]})
    return {"id": chain_id, "segments": segs,
            "stale_from": chain.get("stale_from"),
            "max_segments": EXTEND_MAX_SEGMENTS}

def run_concat(job, jdir):
    """区間を冒頭4フレーム切り+4フレームクロスフェードで1本へ結合。"""
    seg_ids = job.get("concat_segments") or []
    if len(seg_ids) < 2:
        raise RuntimeError("結合には2区間以上要るにゃん")
    paths = []
    for sid in seg_ids:
        sj = jobs.get(sid)
        p = JOBS_DIR / sid / "output.mp4"
        if not sj or sj.get("status") != "done" or not p.exists():
            raise RuntimeError(f"区間 {sid[:8]} が完成していないため結合できないにゃん")
        paths.append(p)
    job["stage"] = "区間を結合中"; job["percent"] = 20
    out = jdir / "output.mp4"
    if MOCK:
        out.write_bytes(b"\x00\x00\x00\x18ftypmp42mock")
        job["log"].append(f"mock concat {len(paths)}区間")
        job["out_ext"] = ".mp4"
        return out
    metas = [_qc_probe(p) for p in paths]
    W = int(metas[0].get("width") or 1024); H = int(metas[0].get("height") or 576)
    fade = EXTEND_FADE_FRAMES / 24.0
    trim = EXTEND_TRIM_FRAMES / 24.0
    durs = [max(0.5, float(m.get("duration") or 0) - (trim if i else 0))
            for i, m in enumerate(metas)]
    filt = []
    for i, m in enumerate(metas):
        t = f"trim=start_frame={EXTEND_TRIM_FRAMES}," if i else ""
        filt.append(f"[{i}:v]{t}setpts=PTS-STARTPTS,fps=24,"
                    f"scale={W}:{H},format=yuv420p[v{i}]")
        if m.get("has_audio"):
            at = f"atrim=start={trim:.3f}," if i else ""
            filt.append(f"[{i}:a]{at}asetpts=PTS-STARTPTS,aresample=48000[a{i}]")
        else:
            filt.append(f"anullsrc=channel_layout=stereo:sample_rate=48000,"
                        f"atrim=0:{durs[i]:.3f},asetpts=PTS-STARTPTS[a{i}]")
    cur_v, cur_a, cur_d = "[v0]", "[a0]", durs[0]
    for i in range(1, len(paths)):
        offset = max(0.0, cur_d - fade)
        filt.append(f"{cur_v}[v{i}]xfade=transition=fade:duration={fade:.3f}"
                    f":offset={offset:.3f}[x{i}]")
        filt.append(f"{cur_a}[a{i}]acrossfade=d={fade:.3f}[xa{i}]")
        cur_v, cur_a = f"[x{i}]", f"[xa{i}]"
        cur_d = cur_d + durs[i] - fade
    inputs = []
    for p in paths:
        inputs += ["-i", str(p)]
    base = [_ffmpeg_exe(), "-y", "-v", "error"] + inputs + [
        "-filter_complex", ";".join(filt),
        "-map", cur_v, "-map", cur_a, "-r", "24",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"]
    job["log"].append(
        f"結合: {len(paths)}区間 / 冒頭{EXTEND_TRIM_FRAMES}フレーム切り / "
        f"クロスフェード{EXTEND_FADE_FRAMES}フレーム / 予定尺{cur_d:.2f}秒")
    r = subprocess.run(base + ["-c:v", "h264_nvenc", "-cq", "19", str(out)],
                       capture_output=True, text=True, timeout=1800)
    if r.returncode != 0 or not out.exists() or not out.stat().st_size:
        job["log"].append("NVENC失敗のためlibx264で再試行するにゃん")
        r = subprocess.run(base + ["-c:v", "libx264", "-crf", "18",
                                   "-preset", "medium", str(out)],
                           capture_output=True, text=True, timeout=3600)
    if r.returncode != 0 or not out.exists() or not out.stat().st_size:
        raise RuntimeError("結合に失敗したにゃん: " + (r.stderr or "")[-300:])
    meta = _qc_probe(out)
    job["seconds"] = round(float(meta.get("duration") or cur_d), 2)
    job["size"] = f"{meta.get('width')}x{meta.get('height')}"
    job["log"].append(f"結合完了: {job['seconds']}秒 {job['size']}")
    job["out_ext"] = ".mp4"
    return out


HTML = r"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tela Generation Console</title><link rel="icon" type="image/png" href="/assets/tela_generation_console_icon.png"><link rel="apple-touch-icon" href="/assets/tela_generation_console_icon.png"><style>
:root{
 --bg:#02040a;--panel:rgba(8,15,32,.68);--panel2:rgba(5,10,24,.92);
 --line:rgba(0,229,255,.28);--line2:rgba(0,229,255,.12);
 --cyan:#00e5ff;--blue:#2979ff;--violet:#8a5cff;--magenta:#ff2ea6;
 --green:#00ffa3;--amber:#ffc400;--red:#ff3860;
 --text:#eaf6ff;--muted:#8ea6c8;--dim:#5d7396;
}
*{box-sizing:border-box}
html{scrollbar-color:#0e4a63 #02040a}
body{margin:0;min-height:100vh;color:var(--text);
 font-family:"Segoe UI","Hiragino Kaku Gothic ProN","Yu Gothic UI",system-ui,sans-serif;
 background:
  linear-gradient(90deg,rgba(2,4,10,.86) 0%,rgba(2,4,10,.68) 46%,rgba(2,4,10,.20) 78%,rgba(2,4,10,.38) 100%),
  linear-gradient(rgba(0,229,255,.04) 1px,transparent 1px),
  linear-gradient(90deg,rgba(0,229,255,.04) 1px,transparent 1px),
  url("/assets/mio_cyber_bg.webp") right top/cover no-repeat fixed,
  var(--bg);
 background-size:auto,44px 44px,44px 44px,cover,auto;
 padding:16px 18px 24px}
body::before{content:"";position:fixed;inset:0;pointer-events:none;z-index:50;opacity:.5;
 background:repeating-linear-gradient(0deg,transparent 0 3px,rgba(0,0,0,.14) 3px 4px)}
.shell{max-width:1980px;margin:auto;position:relative;z-index:1}
/* ===== top bar ===== */
.topbar{display:flex;align-items:stretch;gap:16px;margin-bottom:16px}
.brand{position:relative;overflow:hidden;flex:1;display:flex;align-items:center;gap:18px;padding:14px 20px;min-height:198px;
 background:linear-gradient(90deg,rgba(4,10,24,.97) 0%,rgba(4,10,24,.92) 46%,rgba(4,10,24,.32) 72%,rgba(4,10,24,.14) 88%,rgba(4,10,24,.34) 100%),
  url("/assets/mio_cyber_bg.webp") right -46px top -22px/auto 440px no-repeat;
 border:1px solid var(--line);clip-path:polygon(0 0,calc(100% - 22px) 0,100% 22px,100% 100%,22px 100%,0 calc(100% - 22px));
 box-shadow:0 0 34px rgba(0,229,255,.10),inset 0 0 34px rgba(0,229,255,.04)}
.logo{width:74px;height:74px;flex:none;
 background:url("/assets/tela_generation_console_icon.png") center/cover no-repeat;
 clip-path:polygon(0 0,calc(100% - 14px) 0,100% 14px,100% 100%,14px 100%,0 calc(100% - 14px));
 box-shadow:0 0 26px rgba(0,229,255,.45)}
h1{margin:0;font-size:30px;letter-spacing:.14em;font-weight:800;line-height:1.05}
h1 .slash{color:var(--cyan);text-shadow:0 0 14px rgba(0,229,255,.8)}
h1 .thin{font-weight:300;color:#cfe9ff}
.sub{color:var(--muted);font-size:13px;margin-top:5px;letter-spacing:.04em}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin-top:9px}
.chip{font:700 10px/1 ui-monospace,Consolas,monospace;letter-spacing:.16em;color:var(--cyan);
 border:1px solid rgba(0,229,255,.4);padding:5px 8px;background:rgba(0,229,255,.06)}
.chip.pink{color:#ff8ac8;border-color:rgba(255,46,166,.45);background:rgba(255,46,166,.07)}
/* status banner */
.busyWrap{flex:0 0 560px;display:flex;flex-direction:column;gap:8px}
#busyBanner{flex:1;min-height:120px;display:flex;align-items:center;gap:12px;padding:8px 18px;
 border:1px solid rgba(0,255,163,.5);background:linear-gradient(100deg,rgba(0,255,163,.12),rgba(5,18,20,.92));
 clip-path:polygon(0 0,calc(100% - 18px) 0,100% 18px,100% 100%,18px 100%,0 calc(100% - 18px));
 box-shadow:0 0 26px rgba(0,255,163,.12)}
#busyBanner.busy{border-color:rgba(255,56,96,.65);background:linear-gradient(100deg,rgba(255,56,96,.16),rgba(24,5,14,.94));box-shadow:0 0 26px rgba(255,56,96,.18)}
#busyBanner.converting{border-color:rgba(255,196,0,.6);background:linear-gradient(100deg,rgba(255,196,0,.14),rgba(24,19,3,.94));box-shadow:0 0 26px rgba(255,196,0,.15)}
#busyDot{width:15px;height:15px;border-radius:50%;background:var(--green);flex:none;box-shadow:0 0 16px var(--green)}
#busyBanner.busy #busyDot{background:var(--red);box-shadow:0 0 16px var(--red);animation:pulse 1s infinite}
#busyBanner.converting #busyDot{background:var(--amber);box-shadow:0 0 16px var(--amber);animation:pulse 1s infinite}
@keyframes pulse{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.35;transform:scale(.72)}}
#busyText{font-size:16px;font-weight:800;letter-spacing:.03em}
@font-face{font-family:'OrbitronPct';src:url(data:font/woff2;base64,d09GMgABAAAAAASIAA8AAAAACSwAAAQuAAIAQgAAAAAAAAAAAAAAAAAAAAAAAAAAGyAcKgZgP1NUQVQqADwRCAqKWIg2ATYCJAMwCxoABCAFgUoHIAwHG+gGIK4HeENM9TuoqGIIVVUHYaQl1G7mrffjywVPZMf7ZubuPnY/Q99GUgexpFQBKpNOfTodjMu7BzSASITbHCLT4iL7MoBi3v//bX5J2JbNLxn6zgt92ogJ4qSKl/SXzUJbaCZp2xudAOb/jWDy9SY54f9/fm1WHh4hQvKooZKI8e7j/u8QkaWlVfG2Eq2LS7SUPOSZrmEoUUnUwKBwvZY99t69ESCbspRHOnftPRgaEcD/AQCRp1RH58aZOmrudGRAYO9IVy1NDLpGGwC9hnOR4VhKMs1QQH/neEluqEYL+/2fA0+EYafUzvoWqIgiCJkIUDT1l0UXTJg4t5oMRBIT1QEKrLrNKB5RfQgJFtQdCp8URv3+e0KLCTKH5aH0ewBKdnz5EtF4u2ZHDjMpIGguG0pcjiTOoNJMW7JIhhXYHI0CviaHKi44XpGNmXFOssQsErPn9Ylb85e1kdP76sh00ceF7uMkp3enyHSZ4NdswwnRPXuIi5hIbH4AJVbFvHlHNk22zPZ/UoxFdw/Xiou2uzC4Na/nXJi61WhkNGe+KuwqOrnM8mlsRBbmOWVCNuPFIVk9RORCrjfkn3NEYHOck8AjOMobFwG5RudwclQoBFfkZkDzwTLNAxKZ4JmKRGpPzD1ymLmHHTKHWCLJcDVRhh6cQ2ApaTWkDORY1wzmDgHTa8N9Gb13F3p2nDgu2x5tsXpOwaLjs4Cw62rbv7EXvHmZn7JiyQqehJedi9uh6HHHmXAfxbCdztle6srddjBUG5rm6VOMCudx4Rd/9FXf9Za1oHgou+KYujrawQK23dBmtv1MSoUyLGuYUl0ENK5uuYEH4XbRcrCW0MJv12OOXm/cb1lt05y1LGDrja0YXmxjuIZhb7cg8EpPpR6lurvc5dqdJY86S9aP3jj62piOPF/mCaPceqCOsIK+iuWZx0FDld+s6bWUCp8Ys2kgrh0Dx4WH+NMN9297U4dQdBnmQIHYJ3L0r5xhq7q8oI1q2t3GZ7hmezEMmi3szlx4tEiwzQ0qr5aNOFk1a6o3e3uIRLKgjvVRosxWyc48vAoPqwwuTmhE1NJWzdlq9csMTAWPqunthILTcLFfQq0kM45sgtjnoH/XY1lWsGNXs822Xc15ZTiuhUAYHYeyspQ2B1f/7xv7Lz8EiHGJHwJlQMksKAln48Zv6ogc+3JN1Y8H4H8AlI5HBrfeHpHX+jdG/AR4bjkWAN/7lI4QsE26BRIUAIEfv/JjhFzALAjt9F7+yDxxkE7EXGlhjjTRdxJV15oWOoaZZ68zje2J+iRyzyDIMwiyX0JfiEhEByEfRKnkkq+MqEh5SNhtVRDwDP+PyVDIZMKoJJMCqqmkjFIiySGPGorJoBIwFvVLn0k8jpwUzyP/pXyod1TJwJOy/EnZEAHgPxrSum/Jf/mlyAcAAAA=) format('woff2');font-weight:800;font-display:swap}
#busyPct{margin-left:auto;font:800 95px/.9 'OrbitronPct','Bahnschrift',Consolas,monospace;color:var(--cyan);min-width:295px;text-align:right;letter-spacing:-.02em;text-shadow:0 0 18px rgba(0,229,255,.55),0 0 42px rgba(255,46,166,.35);transform:skewX(-4deg)} #busyBanner.busy #busyPct{text-shadow:0 0 18px rgba(255,56,96,.75),0 0 46px rgba(255,46,166,.5)}
@media(max-width:1100px){.busyWrap{flex-basis:470px}#busyBanner{min-height:100px}#busyPct{font-size:70px;min-width:217px}}@media(max-width:640px){#busyBanner{min-height:72px}#busyPct{font-size:43px;min-width:136px}} #busyBanner.busy #busyPct{color:#ff8fa8} #busySub{display:block;font-size:12px;font-weight:400;color:var(--muted);margin-top:3px}
/* v72: quick convert/generate under progress % (settings toggle) */
#quickActions{display:none;gap:8px}
body.quick-on #quickActions{display:flex}
body.quick-on #busyBanner{min-height:82px;padding:4px 18px}
body.quick-on #busyPct{font-size:62px;min-width:196px}
@media(max-width:1100px){body.quick-on #busyPct{font-size:52px;min-width:164px}}
@media(max-width:640px){body.quick-on #busyPct{font-size:38px;min-width:120px}body.quick-on #busyBanner{min-height:64px}}
#quickActions button{flex:1;width:auto;padding:12px 8px;font-size:15px}
#quickExpand{background:linear-gradient(95deg,var(--violet),var(--magenta))}
#quickGo{color:#02131a;background:linear-gradient(95deg,var(--cyan),#35b6ff 45%,var(--violet))}
body[data-theme="light"] #quickGo{color:#fff;background:linear-gradient(95deg,#2563eb,#7c3aed)}
body[data-theme="pastel"] #quickGo{color:#fff;background:linear-gradient(95deg,#f472b6,#c084fc 55%,#7dd3fc)}
body[data-theme="pastel"] #quickExpand{background:linear-gradient(95deg,#c084fc,#f472b6)}
body[data-theme="noir"] #quickGo{color:#111;background:linear-gradient(95deg,#f5f5f5,#d4d4d4 50%,#f97316)}
body[data-theme="noir"] #quickExpand{background:linear-gradient(95deg,#404040,#f97316)}
#quickActions button:disabled{opacity:.45;cursor:wait}
/* ===== layout ===== */
.grid{display:grid;grid-template-columns:430px minmax(640px,1fr) 450px;gap:18px;align-items:start}
.panel{position:relative;background:var(--panel);border:1px solid var(--line2);
 padding:18px 18px 20px;backdrop-filter:blur(5px);
 clip-path:polygon(0 0,calc(100% - 18px) 0,100% 18px,100% 100%,18px 100%,0 calc(100% - 18px));
 box-shadow:0 18px 44px rgba(0,0,0,.45),inset 0 0 40px rgba(0,229,255,.025)}
.panel::before{content:"";position:absolute;top:0;left:0;right:18px;height:2px;
 background:linear-gradient(90deg,var(--cyan),transparent 65%)}
.panel.pink::before{background:linear-gradient(90deg,var(--magenta),transparent 65%)}
.panel.violet::before{background:linear-gradient(90deg,var(--violet),var(--cyan),transparent 70%)}
.phead{display:flex;align-items:baseline;gap:10px;margin-bottom:4px}
.pnum{font:800 12px ui-monospace,Consolas,monospace;color:#02131a;background:var(--cyan);padding:3px 7px;letter-spacing:.1em}
.pink .pnum{background:var(--magenta);color:#1a0210}
.violet .pnum{background:var(--violet);color:#0d0524}
.ptitle{font-size:17px;font-weight:800;letter-spacing:.12em}
.pen{font:700 10px ui-monospace,Consolas,monospace;letter-spacing:.22em;color:var(--dim)}
label{display:block;margin:16px 0 7px;font-size:13px;font-weight:700;letter-spacing:.05em;color:#cfe6ff}
label .en{font:700 9px ui-monospace,Consolas,monospace;letter-spacing:.2em;color:var(--cyan);margin-left:7px}
input,textarea,select{width:100%;background:rgba(2,7,18,.92);color:var(--text);
 border:1px solid rgba(0,229,255,.25);border-radius:3px;padding:11px 12px;font-size:14px;outline:none;
 transition:border-color .15s,box-shadow .15s}
input:focus,textarea:focus,select:focus{border-color:var(--cyan);box-shadow:0 0 0 1px rgba(0,229,255,.45),0 0 18px rgba(0,229,255,.16)}
textarea{line-height:1.65;resize:vertical}
#idea{min-height:104px}
#prompt{min-height:238px;font-family:ui-monospace,Consolas,monospace;font-size:13px}
input[type=file]{padding:9px;border-style:dashed;border-color:rgba(0,229,255,.38);cursor:pointer;font-size:12.5px;color:var(--muted)}
input[type=file]:hover{border-color:var(--cyan);background:rgba(0,229,255,.05)}
input[type=file]::file-selector-button{margin-right:10px;border:1px solid rgba(0,229,255,.55);
 background:rgba(0,229,255,.12);color:var(--cyan);font-weight:800;padding:7px 12px;cursor:pointer;letter-spacing:.06em}
input[type=checkbox]{width:auto;accent-color:var(--cyan)}
/* v25 camera picker */
#cameraBox{margin-top:14px;border:1px solid rgba(138,92,255,.4);background:rgba(10,6,28,.55);padding:12px 12px 8px}
#cameraBox .camhead{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
#cameraBox .camtitle{font-size:13px;font-weight:800;letter-spacing:.08em;color:#e6dcff}
#cameraClear{width:auto;margin-left:auto;padding:7px 12px;font-size:12px;background:rgba(255,56,96,.16);border:1px solid rgba(255,56,96,.5);color:#ffb3c2;clip-path:none}
.camcat{margin-top:12px}
.camcat h3{margin:0 0 7px;font-size:12px;letter-spacing:.12em;color:var(--cyan)}
.camopts{display:flex;flex-wrap:wrap;gap:6px}
.camopt{display:inline-flex;align-items:center;gap:6px;margin:0;padding:7px 9px;font-size:12px;font-weight:600;color:#c9def8;background:rgba(2,7,18,.75);border:1px solid var(--line2);cursor:pointer}
.camopt:hover{border-color:var(--cyan)}
.camopt:has(input:checked){border-color:var(--violet);background:rgba(138,92,255,.22);color:#fff;box-shadow:0 0 12px rgba(138,92,255,.35)}
.camopt .camen{font:700 10px ui-monospace,Consolas,monospace;color:var(--dim)}
.camicon{width:36px;height:25px;flex:none;color:var(--cyan)}
.camopt:has(input:checked) .camicon{color:#fff}
#cameraSummary{margin-top:11px;font:700 11px/1.7 ui-monospace,Consolas,monospace;color:#9be9ff;word-break:break-word}
.frames{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.preview{width:100%;aspect-ratio:16/9;object-fit:cover;margin-top:9px;display:none;
 border:1px solid rgba(0,229,255,.45);box-shadow:0 0 18px rgba(0,229,255,.16)}
.thumbs{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-top:10px}
.thumbs:empty{display:none}
.thumbs img{width:100%;aspect-ratio:4/3;object-fit:cover;border:1px solid rgba(0,229,255,.4)}
.thumbwrap{position:relative;min-width:0}
.thumbwrap img{display:block}
.thumbdel{position:absolute;top:3px;right:3px;width:22px;height:22px;padding:0;border-radius:50%;
 border:1px solid rgba(255,255,255,.7);background:rgba(0,0,0,.65);color:#fff;font-size:13px;
 line-height:1;cursor:pointer}
.thumbnum{position:absolute;left:3px;bottom:3px;padding:1px 6px;border-radius:8px;
 background:rgba(0,0,0,.65);color:#fff;font-size:11px;font-weight:800}
.row{display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px}
.row.convert{grid-template-columns:1fr 218px;align-items:end}
button{width:100%;border:0;cursor:pointer;color:#fff;font-weight:800;letter-spacing:.1em;
 clip-path:polygon(0 0,calc(100% - 14px) 0,100% 14px,100% 100%,14px 100%,0 calc(100% - 14px));
 transition:filter .15s,transform .1s}
button:hover:not(:disabled){filter:brightness(1.18)}
button:active:not(:disabled){transform:translateY(1px)}
button:disabled{opacity:.42;cursor:wait}
#modelDl{padding:12px 10px;font-size:13px;color:#02131a;
 background:linear-gradient(95deg,var(--cyan),#35b6ff 45%,var(--violet))}
#modelDlCancel{padding:10px;font-size:13px;background:rgba(255,46,166,.18);
 border:1px solid rgba(255,46,166,.55)}
#expand{padding:13px 10px;font-size:14px;background:linear-gradient(95deg,var(--violet),var(--magenta));
 box-shadow:0 0 22px rgba(138,92,255,.35)}
#go{margin-top:20px;padding:19px 12px;font-size:19px;color:#02131a;
 background:linear-gradient(95deg,var(--cyan),#35b6ff 45%,var(--violet));
 box-shadow:0 0 30px rgba(0,229,255,.35)}
.note{color:var(--muted);font-size:12.5px;margin-top:13px;line-height:1.75}
.note b{color:#cfe9ff}
#expandStatus{min-height:20px;color:#9be9ff}
#framesNote{margin-top:6px;font:700 11px ui-monospace,Consolas,monospace;color:var(--cyan)}
/* queue + jobs */
#queuePanel{display:none;margin-top:4px}
#queuePanel h2,#myJobs h2{font-size:14px;letter-spacing:.16em;margin:18px 0 8px;color:#cfe9ff}
#queuePanel h2::before,#myJobs h2::before{content:"▸ ";color:var(--magenta)}
.qitem{display:flex;gap:8px;align-items:center;padding:9px 10px;margin-top:8px;font-size:13px;
 background:rgba(2,7,18,.75);border:1px solid var(--line2);border-left:3px solid var(--cyan)}
.qpos{flex:none;font:800 11px ui-monospace,Consolas,monospace;color:#02131a;background:var(--cyan);padding:4px 8px}
.qpos.run{background:var(--red);color:#fff;animation:pulse 1.2s infinite}
.qprompt{flex:1;color:#c9def8;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.qmeta{flex:none;color:var(--dim);font:700 11px ui-monospace,Consolas,monospace}
.qcancel{flex:none;width:auto;margin:0;padding:7px 11px;font-size:12px;background:rgba(255,56,96,.18);
 border:1px solid rgba(255,56,96,.55);color:#ffb3c2;clip-path:none}
#myJobs{display:none}
.foldbtn{width:100%;margin-top:11px;padding:11px 12px;font-size:13px;font-weight:800;letter-spacing:.08em;color:#cfe9ff;background:rgba(2,7,18,.75);border:1px dashed var(--line2);cursor:pointer;text-align:center}
.foldbtn:hover{border-color:var(--cyan);color:var(--cyan)}
.jobcard{background:rgba(2,7,18,.8);border:1px solid var(--line2);border-left:3px solid var(--violet);
 padding:13px 14px;margin-top:11px}
.barwrap{height:12px;background:rgba(0,229,255,.08);border:1px solid rgba(0,229,255,.22);overflow:hidden;margin-top:11px}
.jbar{height:100%;width:0;transition:width .5s;
 background:repeating-linear-gradient(115deg,var(--cyan) 0 12px,#35b6ff 12px 24px,var(--violet) 24px 36px);
 box-shadow:0 0 16px rgba(0,229,255,.55)}
.jobcard video{width:100%;aspect-ratio:16/9;background:#000;margin-top:12px;border:1px solid rgba(0,229,255,.4)}
.jobcard a.dl{display:block;text-align:center;margin-top:11px;padding:13px;text-decoration:none;
 font-weight:800;letter-spacing:.1em;color:#021a10;background:linear-gradient(95deg,var(--green),var(--cyan));
 clip-path:polygon(0 0,calc(100% - 12px) 0,100% 12px,100% 100%,12px 100%,0 calc(100% - 12px))}
.jobcard details{margin-top:9px;color:var(--dim);font-size:12px}
.jobcard pre{white-space:pre-wrap;max-height:150px;overflow:auto;font-size:11px}
.monitor{margin-top:16px;border:1px solid rgba(255,46,166,.35);
 background:linear-gradient(160deg,rgba(255,46,166,.08),rgba(2,7,18,.9) 55%);padding:10px}
.monitor-tag{font:800 10px ui-monospace,Consolas,monospace;letter-spacing:.24em;color:#ff8ac8}
.monitor-body{aspect-ratio:16/10;display:grid;place-items:end center;text-align:center;color:var(--cyan);
 font-size:30px;text-shadow:0 0 18px rgba(0,229,255,.7);padding:12px;
 background:linear-gradient(0deg,rgba(2,4,10,.88),transparent 46%),
  url("/assets/mio_cyber_bg.webp") 76% 16%/cover no-repeat;
 border:1px solid rgba(0,229,255,.35);margin-top:8px}
.monitor-body span{display:block;font-size:12px;color:var(--muted);text-shadow:none;line-height:1.7;margin-top:6px}
/* v34: OUTPUT MONITOR plays the finished video (latest auto, job-card click switches) */
.monitor-body.has-media{aspect-ratio:16/9;padding:0;place-items:stretch;background:#000}
.monitor-body video,.monitor-body img.outimg{width:100%;height:100%;object-fit:contain;background:#000;display:block}
.monitor-cap{display:none;margin-top:8px;font-size:12px;color:var(--muted);line-height:1.6;word-break:break-all}
.monitor-cap.show{display:block}
.monitor-cap a{color:var(--cyan);font-weight:800;text-decoration:none}
/* v49: prev/next preview navigation under the finished video */
.monitor-nav{display:none;align-items:center;gap:8px;margin-top:9px}
.monitor-nav.show{display:flex}
.monitor-nav button{flex:1;width:auto;padding:11px 8px;font-weight:900;cursor:pointer;color:#eaf7ff;
 background:rgba(0,229,255,.10);border:1px solid rgba(0,229,255,.45)}
.monitor-nav button:hover:not(:disabled){background:rgba(0,229,255,.22)}
.monitor-nav button:disabled{opacity:.32;cursor:default}
.monitor-nav .mnav-count{flex:0 0 auto;min-width:64px;text-align:center;font:800 13px ui-monospace,Consolas,monospace;color:var(--cyan)}
.monitor-nav .mnav-new{flex:1.2;color:#021a10;background:linear-gradient(95deg,var(--green),var(--cyan));border:0}
body[data-theme="light"] .monitor-nav button,body[data-theme="pastel"] .monitor-nav button{color:#243447}
.jobcard.done{cursor:pointer}
/* v60: extend panel + chain timeline under OUTPUT MONITOR */
.extpanel{border-top:1px solid var(--line2);padding:12px 14px;text-align:left}
.exthead{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.extbadge{color:var(--cyan);font-size:12px}
.extpanel textarea{min-height:64px}
.extrow{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;align-items:end}
.extrow>label{margin:10px 0 0;min-width:0;display:flex;flex-direction:column;gap:6px}
.extrow input,.extrow select{display:block;width:100%;min-width:0;box-sizing:border-box}
.extrow>label.extcheck{flex-direction:row;align-items:center}
.extcheck{display:flex;align-items:center;gap:8px;font-weight:400;line-height:1.45;
 white-space:normal;overflow:visible}
.extcheck input[type="checkbox"]{width:auto;flex:0 0 auto;margin:0}
.extrow .extcheck{align-self:center;padding-bottom:10px}
.extpanel>.extcheck{margin-top:12px}
.extdrop{margin-top:10px;padding:14px 12px;border:2px dashed var(--line2);border-radius:10px;
 text-align:center;cursor:pointer;font-size:13px;line-height:1.6}
.extdrop.drag{border-color:var(--cyan);background:rgba(0,229,255,.08)}
.extpanel.drag{outline:3px dashed var(--cyan);outline-offset:-6px;background:rgba(0,229,255,.06)}
.extdrop input{display:none}
#extendGo{width:100%;margin-top:10px;padding:13px 10px;font-size:14px;color:#02131a;
 background:linear-gradient(95deg,var(--cyan),#35b6ff 45%,var(--violet))}
.extrow>*{min-width:0}
.seg button,.chainbar button{width:auto;color:#eaf7ff;
 background:rgba(0,229,255,.10);border:1px solid rgba(0,229,255,.45)}
.chainbar button{padding:9px 14px;font-weight:800}
body[data-theme="light"] .seg button,body[data-theme="pastel"] .seg button,
body[data-theme="light"] .chainbar button,body[data-theme="pastel"] .chainbar button{color:#243447}
#extendGo:disabled{opacity:.45}
.extthumbs{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;margin:6px 0}
.extthumbs:empty{display:none}
.extthumb{padding:0;border:2px solid transparent;background:none;cursor:pointer;position:relative}
.extthumb img{width:100%;aspect-ratio:16/9;object-fit:cover;display:block}
.extthumb.sel{border-color:var(--cyan);box-shadow:0 0 10px rgba(0,229,255,.6)}
.extthumb span{position:absolute;left:2px;bottom:2px;font-size:10px;background:rgba(0,0,0,.65);color:#fff;padding:1px 5px;border-radius:6px}
#extendGo.attract{box-shadow:0 0 0 2px var(--cyan),0 0 22px rgba(0,229,255,.55)}
.chain{display:flex;gap:6px;flex-wrap:wrap;align-items:stretch;margin-top:10px}
.seg{border:1px solid var(--line2);border-radius:8px;padding:6px 8px;font-size:12px;min-width:74px}
.seg.sel{border-color:var(--cyan)}
.seg .seam{display:block;margin-top:2px}
.seg button{margin-top:4px;margin-right:4px;font-size:11px;padding:2px 7px}
.seg.stale{opacity:.65;border-style:dashed}
.chainbar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px}
/* v39: auto QC panel under OUTPUT MONITOR */
.qcpanel{display:none;margin-top:10px;border:1px solid var(--line2);background:rgba(2,7,18,.72);padding:11px 12px}
.qcpanel.show{display:block}
.qchead{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.qcscore{font:900 30px ui-monospace,Consolas,monospace;color:var(--cyan)}
.qcscore small{font-size:12px;color:var(--muted)}
.qcmeta{font-size:12px;color:var(--muted);line-height:1.7}
.qcbtn{margin-left:auto;width:auto;flex:0 0 auto;padding:9px 14px;font-weight:800;cursor:pointer;color:#021a10;
 background:linear-gradient(95deg,var(--green),var(--cyan));border:0}
.qcfix{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:10px;font-size:12px;color:#d7ecff}
.qcfix select{width:auto;padding:7px 9px}
.qcfix .qcbtn{margin-left:0}
.qcfix .qcbtn:disabled{opacity:.45;cursor:wait}
body[data-theme="light"] .qcfix,body[data-theme="pastel"] .qcfix{color:#243447}
.qcissues{margin-top:9px;font-size:12px;line-height:1.9;color:#d7ecff}
.qcissues .sev3{color:#ff9d94}.qcissues .sev2{color:#ffd28a}.qcissues .sev1{color:#bfe3ff}
.qcpicks{display:flex;gap:8px;flex-wrap:wrap;margin-top:9px}
.qcpick{width:31%;min-width:120px;cursor:pointer;border:1px solid var(--line2);background:#000;padding:0;text-align:left}
.qcpick img{width:100%;aspect-ratio:16/9;object-fit:cover;display:block}
.qcpick span{display:block;padding:5px 7px;font-size:11px;color:#d7ecff;line-height:1.5}
body[data-theme="light"] .qcpanel,body[data-theme="pastel"] .qcpanel{background:rgba(255,255,255,.82)}
body[data-theme="light"] .qcissues,body[data-theme="pastel"] .qcissues{color:#243447}
.jobcard.selected{outline:2px solid var(--magenta);outline-offset:1px}
.flow{display:grid;grid-template-columns:repeat(4,1fr);gap:7px;margin-top:14px}
.flow div{border:1px solid var(--line2);background:rgba(0,229,255,.04);padding:9px 6px;text-align:center;
 font-size:11px;font-weight:800;letter-spacing:.05em;color:#bfe3ff}
.flow div span{display:block;font:800 10px ui-monospace,Consolas,monospace;color:var(--magenta);margin-bottom:4px;letter-spacing:.18em}
.foot{margin-top:16px;display:flex;justify-content:space-between;gap:14px;flex-wrap:wrap;
 font:700 10px ui-monospace,Consolas,monospace;letter-spacing:.2em;color:var(--dim)}

/* ===== v6: background Mio moves while generating (layout unchanged from v5) ===== */
.brand>*{position:relative;z-index:2}
.brand::after{content:"";position:absolute;top:0;right:0;width:52%;height:100%;z-index:1;
 background:url("/assets/mio_cyber_bg.webp") right -46px top -22px/auto 440px no-repeat;
 -webkit-mask-image:linear-gradient(90deg,transparent 0,#000 38%);mask-image:linear-gradient(90deg,transparent 0,#000 38%);
 opacity:0;pointer-events:none;transition:opacity .6s}
body[data-state="busy"] .brand::after{opacity:.55}
body[data-state="converting"] .brand::after{opacity:.4}
.mio-sparks{position:fixed;inset:0;pointer-events:none;z-index:2;overflow:hidden;opacity:0;transition:opacity .6s}
body[data-state="busy"] .mio-sparks,body[data-state="converting"] .mio-sparks{opacity:1}
.mio-sparks i{position:absolute;bottom:-12px;width:5px;height:5px;border-radius:50%;
 background:var(--cyan);box-shadow:0 0 12px var(--cyan),0 0 22px var(--magenta);opacity:0}
body[data-state="busy"] .mio-sparks i{animation:sparkRise 2.6s linear infinite}
body[data-state="converting"] .mio-sparks i{animation:sparkRise 5s linear infinite;background:var(--amber);box-shadow:0 0 12px var(--amber)}
.mio-sparks i:nth-child(1){right:6%;animation-delay:0s}.mio-sparks i:nth-child(2){right:11%;animation-delay:.5s}
.mio-sparks i:nth-child(3){right:16%;animation-delay:1s}.mio-sparks i:nth-child(4){right:21%;animation-delay:1.5s}
.mio-sparks i:nth-child(5){right:26%;animation-delay:.8s}.mio-sparks i:nth-child(6){right:8%;animation-delay:1.9s}
.mio-sparks i:nth-child(7){right:19%;animation-delay:2.2s}.mio-sparks i:nth-child(8){right:30%;animation-delay:1.2s}
@keyframes sparkRise{0%{transform:translateY(0) translateX(0);opacity:0}
 12%{opacity:.95}70%{opacity:.7}100%{transform:translateY(-88vh) translateX(-46px);opacity:0}}
body[data-state="busy"] .monitor-body:not(.has-media){animation:monitorGlow 1.6s ease-in-out infinite}
@keyframes monitorGlow{0%,100%{filter:brightness(1)}50%{filter:brightness(1.22)}}
@media(prefers-reduced-motion:reduce){.brand::after,.logo,.mio-sparks i,.monitor-body{animation:none!important}}


/* ===== v14: Mio blink / smile / lip-flap dissolve (mio theme only) ===== */
.mio-face{position:absolute;inset:0;z-index:1;pointer-events:none;overflow:hidden}
.mio-face i{position:absolute;inset:0;opacity:0;
 background:right -46px top -22px/auto 440px no-repeat;
 -webkit-mask-image:linear-gradient(90deg,transparent 46%,#000 68%);
 mask-image:linear-gradient(90deg,transparent 46%,#000 68%)}
.mio-face .f-blink{background-image:url("/assets/mio_blink.webp?v=14");animation:mioBlink 6s ease-in-out infinite}
.mio-face .f-smile{background-image:url("/assets/mio_smile.webp?v=14");animation:mioSmile 6s ease-in-out infinite}
.mio-face .f-talk{background-image:url("/assets/mio_talk.webp?v=14");animation:mioTalk 6s ease-in-out infinite}
@keyframes mioBlink{0%,6%,16%,100%{opacity:0}9%,13%{opacity:1}}
@keyframes mioSmile{0%,18%,46%,100%{opacity:0}24%,40%{opacity:1}}
@keyframes mioTalk{0%,50%,58%,62%,70%,74%,82%,100%{opacity:0}53%,56%,65%,68%,77%,80%{opacity:1}}
body[data-state="busy"] .mio-face .f-talk,
body[data-state="converting"] .mio-face .f-talk{animation:mioTalkFast 1.4s ease-in-out infinite}
@keyframes mioTalkFast{0%,38%,62%,100%{opacity:0}14%,26%,76%,88%{opacity:1}}
body:not([data-theme="mio"]) .mio-face{display:none}
@media(prefers-reduced-motion:reduce){.mio-face,.mio-face i{animation:none!important}}

/* ===== v7: theme switcher (settings) =====
   mio    = current server version (Mio background, face visible, moves while generating)
   cyber  = simple cyber, no character
   light  = bright simple
   pastel = soft pastel
   noir   = black / matte dark
*/
.themebar{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin:0 0 16px;
 padding:10px 14px;border:1px solid var(--line2);background:var(--panel);backdrop-filter:blur(5px);
 clip-path:polygon(0 0,calc(100% - 14px) 0,100% 14px,100% 100%,14px 100%,0 calc(100% - 14px))}
.themebar .tlabel{font:800 11px ui-monospace,Consolas,monospace;letter-spacing:.22em;color:var(--cyan)}
.theme-btns{display:flex;gap:8px;flex-wrap:wrap}
.theme-btns button{width:auto;padding:9px 14px;font-size:13px;letter-spacing:.04em;
 background:rgba(127,127,127,.14);color:var(--text);border:1px solid var(--line2);clip-path:none;border-radius:999px}
.theme-btns button[aria-pressed="true"]{background:linear-gradient(95deg,var(--cyan),var(--violet));color:#02131a;border-color:transparent}
#themeNote{color:var(--muted);font-size:12.5px}

/* --- shared: no-character themes hide Mio imagery & sparks --- */
body[data-theme="cyber"] .mio-sparks,body[data-theme="light"] .mio-sparks,
body[data-theme="pastel"] .mio-sparks,body[data-theme="noir"] .mio-sparks{display:none}
body[data-theme="cyber"] .brand::after,body[data-theme="light"] .brand::after,
body[data-theme="pastel"] .brand::after,body[data-theme="noir"] .brand::after{display:none}
body[data-theme="cyber"] .logo,body[data-theme="light"] .logo,
body[data-theme="pastel"] .logo,body[data-theme="noir"] .logo{
 background:linear-gradient(135deg,var(--cyan),var(--violet) 55%,var(--magenta))}
body[data-theme="cyber"] .monitor-body,body[data-theme="light"] .monitor-body,
body[data-theme="pastel"] .monitor-body,body[data-theme="noir"] .monitor-body{
 background:linear-gradient(160deg,rgba(127,127,127,.14),transparent 60%)}
body[data-theme="cyber"] .brand,body[data-theme="light"] .brand,
body[data-theme="pastel"] .brand,body[data-theme="noir"] .brand{min-height:132px}

/* --- cyber: simple, no character --- */
body[data-theme="cyber"]{
 background:linear-gradient(rgba(0,229,255,.05) 1px,transparent 1px),
  linear-gradient(90deg,rgba(0,229,255,.05) 1px,transparent 1px),
  radial-gradient(1100px 520px at 85% -10%,rgba(138,92,255,.28),transparent 60%),
  radial-gradient(900px 480px at 0% 110%,rgba(0,229,255,.16),transparent 60%),var(--bg);
 background-size:44px 44px,44px 44px,auto,auto,auto}
body[data-theme="cyber"] .brand{
 background:linear-gradient(100deg,rgba(4,10,24,.96),rgba(10,16,44,.88) 55%,rgba(40,8,52,.82))}

/* --- light: bright simple --- */
body[data-theme="light"]{
 --bg:#f4f7fb;--panel:rgba(255,255,255,.94);--panel2:#fff;
 --line:rgba(37,99,235,.35);--line2:rgba(37,99,235,.16);
 --cyan:#2563eb;--blue:#2563eb;--violet:#7c3aed;--magenta:#db2777;
 --text:#17233b;--muted:#5b6b84;--dim:#8494ab;
 background:linear-gradient(180deg,#eef4ff,#f7f9fc 55%,#eef2f7);color:var(--text)}
body[data-theme="light"]::before{display:none}
body[data-theme="light"] .brand,body[data-theme="light"] .panel,body[data-theme="light"] .themebar{
 background:#fff;border-color:var(--line2);clip-path:none;border-radius:16px;
 box-shadow:0 10px 30px rgba(30,58,95,.10)}
body[data-theme="light"] .panel::before{display:none}
body[data-theme="light"] h1 .thin{color:#334155}
body[data-theme="light"] label,body[data-theme="light"] .note b,
body[data-theme="light"] #queuePanel h2,body[data-theme="light"] #myJobs h2,
body[data-theme="light"] .qprompt{color:#24344d}
body[data-theme="light"] input,body[data-theme="light"] textarea,body[data-theme="light"] select{
 background:#fbfdff;border-color:#cbd8ea;color:var(--text);border-radius:10px}
body[data-theme="light"] input[type=file]{border-color:#b9cbe4;color:var(--muted)}
body[data-theme="light"] input[type=file]::file-selector-button{background:#e8f0fe;color:#1d4ed8;border-color:#b9cbe4;border-radius:8px}
body[data-theme="light"] button{clip-path:none;border-radius:12px}
body[data-theme="light"] .theme-btns button{background:#eef2f7;color:#24344d;border-color:#cbd8ea}
body[data-theme="light"] .theme-btns button[aria-pressed="true"]{background:#2563eb;color:#fff}
body[data-theme="light"] #go{color:#fff;background:linear-gradient(95deg,#2563eb,#7c3aed)}
body[data-theme="light"] .chip{background:#e8f0fe;border-color:#b9cbe4}
body[data-theme="light"] .chip.pink{background:#fdf2f8;border-color:#f5c2dc;color:#be185d}
body[data-theme="light"] #busyBanner{background:#ecfdf5;border-color:#6ee7b7;clip-path:none;border-radius:16px}
body[data-theme="light"] #busyBanner.busy{background:#fff1f2;border-color:#fda4af}
body[data-theme="light"] #busyBanner.converting{background:#fffbeb;border-color:#fcd34d}
body[data-theme="light"] .qitem,body[data-theme="light"] .jobcard{background:#fbfdff;border-color:#dbe5f2}
body[data-theme="light"] .monitor{background:#f8fafc;border-color:#dbe5f2;border-radius:14px}
body[data-theme="light"] .monitor-body{border-color:#dbe5f2;color:#2563eb;text-shadow:none}
body[data-theme="light"] .flow div{background:#f1f5fb;border-color:#dbe5f2;color:#334155}
body[data-theme="light"] .pnum{color:#fff}
body[data-theme="light"] #expandStatus{color:#2563eb}
body[data-theme="pastel"] #expandStatus{color:#be185d}
body[data-theme="noir"] #expandStatus{color:#fdba74}

/* --- pastel: soft pink / lavender / mint --- */
body[data-theme="pastel"]{
 --bg:#fff7fb;--panel:rgba(255,255,255,.88);--panel2:#fff;
 --line:rgba(236,72,153,.32);--line2:rgba(192,132,252,.24);
 --cyan:#ec4899;--blue:#a78bfa;--violet:#c084fc;--magenta:#f472b6;
 --green:#34d399;--amber:#fbbf24;--red:#fb7185;
 --text:#4a2b3d;--muted:#8a6377;--dim:#b08aa0;
 background:radial-gradient(900px 500px at 10% -10%,#ffe4f1,transparent 60%),
  radial-gradient(900px 520px at 95% 0%,#e9e4ff,transparent 60%),
  radial-gradient(800px 600px at 50% 115%,#d9fbe8,transparent 60%),
  linear-gradient(180deg,#fff7fb,#fdf4ff);color:var(--text)}
body[data-theme="pastel"]::before{display:none}
body[data-theme="pastel"] .brand,body[data-theme="pastel"] .panel,body[data-theme="pastel"] .themebar{
 background:rgba(255,255,255,.90);border-color:var(--line2);clip-path:none;border-radius:22px;
 box-shadow:0 14px 34px rgba(236,72,153,.12)}
body[data-theme="pastel"] .panel::before{display:none}
body[data-theme="pastel"] h1 .thin{color:#7a4a63}
body[data-theme="pastel"] h1 .slash{color:#ec4899;text-shadow:none}
body[data-theme="pastel"] label,body[data-theme="pastel"] .note b,
body[data-theme="pastel"] #queuePanel h2,body[data-theme="pastel"] #myJobs h2,
body[data-theme="pastel"] .qprompt{color:#5c3549}
body[data-theme="pastel"] input,body[data-theme="pastel"] textarea,body[data-theme="pastel"] select{
 background:#fffafd;border-color:#f3c6dd;color:var(--text);border-radius:14px}
body[data-theme="pastel"] input:focus,body[data-theme="pastel"] textarea:focus,body[data-theme="pastel"] select:focus{
 border-color:#ec4899;box-shadow:0 0 0 3px rgba(236,72,153,.16)}
body[data-theme="pastel"] input[type=file]{border-color:#f0a8cb;color:var(--muted)}
body[data-theme="pastel"] input[type=file]::file-selector-button{background:#ffe4f1;color:#be185d;border-color:#f0a8cb;border-radius:999px}
body[data-theme="pastel"] button{clip-path:none;border-radius:999px}
body[data-theme="pastel"] .theme-btns button{background:#fff0f7;color:#5c3549;border-color:#f3c6dd}
body[data-theme="pastel"] .theme-btns button[aria-pressed="true"]{background:linear-gradient(95deg,#f472b6,#c084fc);color:#fff}
body[data-theme="pastel"] #go{color:#fff;background:linear-gradient(95deg,#f472b6,#c084fc 55%,#7dd3fc)}
body[data-theme="pastel"] #expand{background:linear-gradient(95deg,#c084fc,#f472b6)}
body[data-theme="pastel"] .chip{background:#ffe4f1;border-color:#f3c6dd;color:#be185d}
body[data-theme="pastel"] .chip.pink{background:#e9e4ff;border-color:#d8ccff;color:#7c3aed}
body[data-theme="pastel"] #busyBanner{background:#ecfdf5;border-color:#a7f3d0;clip-path:none;border-radius:22px}
body[data-theme="pastel"] #busyBanner.busy{background:#fff1f2;border-color:#fecdd3}
body[data-theme="pastel"] #busyBanner.converting{background:#fffbeb;border-color:#fde68a}
body[data-theme="pastel"] .qitem,body[data-theme="pastel"] .jobcard{background:#fffafd;border-color:#f6d7e8;border-radius:14px}
body[data-theme="pastel"] .monitor{background:#fffafd;border-color:#f6d7e8;border-radius:18px}
body[data-theme="pastel"] .monitor-body{border-color:#f6d7e8;color:#ec4899;text-shadow:none}
body[data-theme="pastel"] .flow div{background:#fff0f7;border-color:#f6d7e8;color:#7a4a63;border-radius:12px}
body[data-theme="pastel"] .pnum{color:#fff;border-radius:999px}
body[data-theme="pastel"] .logo{border-radius:18px;clip-path:none}

/* --- noir: black matte --- */
body[data-theme="noir"]{
 --bg:#050505;--panel:rgba(18,18,18,.94);--panel2:#101010;
 --line:rgba(255,255,255,.22);--line2:rgba(255,255,255,.10);
 --cyan:#e5e5e5;--blue:#a3a3a3;--violet:#737373;--magenta:#f97316;
 --green:#a3e635;--amber:#f59e0b;--red:#ef4444;
 --text:#f5f5f5;--muted:#a3a3a3;--dim:#737373;
 background:radial-gradient(1000px 500px at 85% -10%,rgba(249,115,22,.14),transparent 55%),
  linear-gradient(180deg,#0a0a0a,#050505)}
body[data-theme="noir"]::before{opacity:.25}
body[data-theme="noir"] .brand{background:linear-gradient(100deg,#111,#050505 60%,#1a120b);
 border-color:var(--line2);box-shadow:0 18px 44px rgba(0,0,0,.7)}
body[data-theme="noir"] .panel{background:var(--panel);box-shadow:0 18px 44px rgba(0,0,0,.65)}
body[data-theme="noir"] .panel::before{background:linear-gradient(90deg,#f97316,transparent 65%)}
body[data-theme="noir"] h1 .slash{color:#f97316;text-shadow:0 0 14px rgba(249,115,22,.55)}
body[data-theme="noir"] h1 .thin{color:#d4d4d4}
body[data-theme="noir"] .chip{color:#e5e5e5;border-color:rgba(255,255,255,.25);background:rgba(255,255,255,.05)}
body[data-theme="noir"] .chip.pink{color:#fdba74;border-color:rgba(249,115,22,.5);background:rgba(249,115,22,.08)}
body[data-theme="noir"] label{color:#e5e5e5}
body[data-theme="noir"] label .en{color:#f97316}
body[data-theme="noir"] input,body[data-theme="noir"] textarea,body[data-theme="noir"] select{
 background:#0a0a0a;border-color:rgba(255,255,255,.18)}
body[data-theme="noir"] input:focus,body[data-theme="noir"] textarea:focus,body[data-theme="noir"] select:focus{
 border-color:#f97316;box-shadow:0 0 0 1px rgba(249,115,22,.45)}
body[data-theme="noir"] input[type=file]{border-color:rgba(255,255,255,.28)}
body[data-theme="noir"] input[type=file]::file-selector-button{background:#262626;color:#f5f5f5;border-color:rgba(255,255,255,.3)}
body[data-theme="noir"] #go{color:#111;background:linear-gradient(95deg,#f5f5f5,#d4d4d4 50%,#f97316)}
body[data-theme="noir"] #expand{background:linear-gradient(95deg,#404040,#f97316)}
body[data-theme="noir"] .theme-btns button{background:#171717;color:#e5e5e5;border-color:rgba(255,255,255,.18)}
body[data-theme="noir"] .theme-btns button[aria-pressed="true"]{background:#f97316;color:#111}
body[data-theme="noir"] .pnum{background:#f97316;color:#111}
body[data-theme="noir"] .pink .pnum,body[data-theme="noir"] .violet .pnum{background:#e5e5e5;color:#111}
body[data-theme="noir"] #busyBanner{background:linear-gradient(100deg,rgba(163,230,53,.10),#0a0f05);border-color:rgba(163,230,53,.45)}
body[data-theme="noir"] .monitor{border-color:rgba(249,115,22,.35);background:linear-gradient(160deg,rgba(249,115,22,.07),#0a0a0a 55%)}
body[data-theme="noir"] .monitor-tag{color:#fdba74}
body[data-theme="noir"] .monitor-body{color:#e5e5e5;text-shadow:none;border-color:rgba(255,255,255,.16)}
body[data-theme="noir"] .qitem,body[data-theme="noir"] .jobcard{background:#0a0a0a}
body[data-theme="noir"] .logo{background:linear-gradient(135deg,#262626,#f97316)}


/* ===== v9: gear-button settings + wider main + JP/EN ===== */
#settingsBtn{position:fixed;right:20px;bottom:20px;z-index:80;width:60px;height:60px;
 border-radius:50%;clip-path:none;font-size:29px;line-height:1;color:#02131a;
 background:linear-gradient(135deg,var(--cyan),var(--violet) 58%,var(--magenta));
 box-shadow:0 10px 30px rgba(0,0,0,.45),0 0 24px rgba(0,229,255,.35);
 display:grid;place-items:center}
#settingsBtn:hover{transform:rotate(24deg)}
.themebar{display:none;position:fixed;bottom:96px;right:20px;z-index:79;width:min(720px,calc(100vw - 36px));
 margin:0;padding:16px 18px;box-shadow:0 24px 60px rgba(0,0,0,.55)}
.themebar.open{display:flex}
.themebar .setgroup{display:flex;align-items:center;gap:10px;flex-wrap:wrap;width:100%}
.themebar .setgroup+.setgroup{margin-top:10px}
.lang-btns{display:flex;gap:8px;flex-wrap:wrap}
.lang-btns button{width:auto;padding:9px 16px;font-size:13px;letter-spacing:.04em;
 background:rgba(127,127,127,.14);color:var(--text);border:1px solid var(--line2);clip-path:none;border-radius:999px}
.lang-btns button[aria-pressed="true"]{background:linear-gradient(95deg,var(--cyan),var(--violet));color:#02131a;border-color:transparent}
body[data-theme="light"] .lang-btns button{background:#eef2f7;color:#24344d;border-color:#cbd8ea}
body[data-theme="light"] .lang-btns button[aria-pressed="true"]{background:#2563eb;color:#fff}
body[data-theme="pastel"] .lang-btns button{background:#fff0f7;color:#5c3549;border-color:#f3c6dd}
body[data-theme="pastel"] .lang-btns button[aria-pressed="true"]{background:linear-gradient(95deg,#f472b6,#c084fc);color:#fff}
body[data-theme="noir"] .lang-btns button{background:#171717;color:#e5e5e5;border-color:rgba(255,255,255,.18)}
body[data-theme="noir"] .lang-btns button[aria-pressed="true"]{background:#f97316;color:#111}
body[data-theme="light"] #settingsBtn,body[data-theme="pastel"] #settingsBtn{color:#fff}
@media(max-width:1500px){.grid{grid-template-columns:380px minmax(520px,1fr)}.panel.output{grid-column:1/-1}}
@media(max-width:920px){body{padding:12px}.topbar{flex-direction:column}#busyBanner{flex:none}
 .grid{grid-template-columns:1fr}.frames,.row,.row.convert{grid-template-columns:1fr}h1{font-size:24px}}

/* ===== v10: system graphs (left-bottom) + generating display + upscale + save dir ===== */
.colstack{display:flex;flex-direction:column;gap:18px;min-width:0}
.sysmon .pnum{background:var(--green);color:#021a10}
#genState{display:flex;align-items:center;gap:10px;margin-top:12px;padding:11px 12px;
 border:1px solid rgba(0,255,163,.45);background:rgba(0,255,163,.07);font-weight:800;font-size:14px}
#genState.busy{border-color:rgba(255,56,96,.65);background:rgba(255,56,96,.12)}
#genState.converting{border-color:rgba(255,196,0,.6);background:rgba(255,196,0,.10)}
#genDot{width:13px;height:13px;border-radius:50%;background:var(--green);flex:none;box-shadow:0 0 14px var(--green)}
#genState.busy #genDot{background:var(--red);box-shadow:0 0 14px var(--red);animation:pulse 1s infinite}
#genState.converting #genDot{background:var(--amber);box-shadow:0 0 14px var(--amber);animation:pulse 1s infinite}
#genPct{margin-left:auto;font:800 22px ui-monospace,Consolas,monospace;color:var(--cyan)}
#genState.busy #genPct{color:#ff8fa8}
/* v56: keep generation percent readable on bright themes, including while busy */
body[data-theme="light"] #busyBanner #busyPct,body[data-theme="light"] #busyBanner.busy #busyPct,body[data-theme="light"] #busyBanner.converting #busyPct,body[data-theme="light"] #genState #genPct,body[data-theme="light"] #genState.busy #genPct,body[data-theme="light"] #genState.converting #genPct{color:#111827;text-shadow:0 1px 0 rgba(255,255,255,.75),0 0 14px rgba(17,24,39,.18)}
body[data-theme="pastel"] #busyBanner #busyPct,body[data-theme="pastel"] #busyBanner.busy #busyPct,body[data-theme="pastel"] #busyBanner.converting #busyPct,body[data-theme="pastel"] #genState #genPct,body[data-theme="pastel"] #genState.busy #genPct,body[data-theme="pastel"] #genState.converting #genPct{color:#24131d;text-shadow:0 1px 0 rgba(255,255,255,.8),0 0 14px rgba(36,19,29,.18)}
body[data-theme="light"] #busySub{color:#475569}body[data-theme="pastel"] #busySub{color:#6a4359}
#genSub{display:block;font-size:11.5px;font-weight:400;color:var(--muted);margin-top:2px}
/* v32: generating glow — soft breathing aura around the status zones, all themes */
#busyBanner,#genState{position:relative;--glow-rgb:255,56,96;--glow-rgb2:255,46,166}
#busyBanner.converting,#genState.converting{--glow-rgb:255,196,0;--glow-rgb2:255,140,0}
body[data-theme="light"] #busyBanner,body[data-theme="light"] #genState{--glow-rgb:219,39,119;--glow-rgb2:124,58,237}
body[data-theme="light"] #busyBanner.converting,body[data-theme="light"] #genState.converting{--glow-rgb:217,119,6;--glow-rgb2:234,88,12}
body[data-theme="pastel"] #busyBanner,body[data-theme="pastel"] #genState{--glow-rgb:236,72,153;--glow-rgb2:167,139,250}
body[data-theme="pastel"] #busyBanner.converting,body[data-theme="pastel"] #genState.converting{--glow-rgb:245,158,11;--glow-rgb2:251,146,60}
body[data-theme="noir"] #busyBanner,body[data-theme="noir"] #genState{--glow-rgb:249,115,22;--glow-rgb2:163,230,53}
body[data-theme="noir"] #busyBanner.converting,body[data-theme="noir"] #genState.converting{--glow-rgb:250,204,21;--glow-rgb2:249,115,22}
#busyBanner.busy,#busyBanner.converting,#genState.busy,#genState.converting{
 animation:busyAura 2.8s ease-in-out infinite;will-change:filter,box-shadow}
#busyBanner.busy::after,#busyBanner.converting::after,#genState.busy::after,#genState.converting::after{
 content:"";position:absolute;inset:0;pointer-events:none;
 background:radial-gradient(ellipse 70% 130% at 18% 50%,rgba(var(--glow-rgb),.20),transparent 60%),
  radial-gradient(ellipse 55% 120% at 85% 50%,rgba(var(--glow-rgb2),.16),transparent 62%);
 animation:busyDrift 3.6s ease-in-out infinite alternate}
body[data-theme="light"] #busyBanner.busy::after,body[data-theme="light"] #genState.busy::after,
body[data-theme="pastel"] #busyBanner.busy::after,body[data-theme="pastel"] #genState.busy::after{opacity:.45}
@keyframes busyAura{
 0%,100%{filter:drop-shadow(0 0 5px rgba(var(--glow-rgb),.55)) drop-shadow(0 0 14px rgba(var(--glow-rgb),.30));
  box-shadow:0 0 16px rgba(var(--glow-rgb),.30),0 0 38px rgba(var(--glow-rgb2),.14),inset 0 0 16px rgba(var(--glow-rgb),.12)}
 50%{filter:drop-shadow(0 0 10px rgba(var(--glow-rgb),.85)) drop-shadow(0 0 30px rgba(var(--glow-rgb2),.50)) drop-shadow(0 0 54px rgba(var(--glow-rgb),.28));
  box-shadow:0 0 28px rgba(var(--glow-rgb),.50),0 0 66px rgba(var(--glow-rgb2),.30),inset 0 0 26px rgba(var(--glow-rgb),.22)}}
@keyframes busyDrift{
 0%{opacity:.55;transform:translateX(-2.5%) scale(1)}
 100%{opacity:1;transform:translateX(2.5%) scale(1.06)}}
@media(prefers-reduced-motion:reduce){
 #busyBanner.busy,#busyBanner.converting,#genState.busy,#genState.converting{animation:none!important;
  filter:drop-shadow(0 0 10px rgba(var(--glow-rgb),.65));
  box-shadow:0 0 24px rgba(var(--glow-rgb),.42),inset 0 0 18px rgba(var(--glow-rgb),.16)}
 #busyBanner.busy::after,#busyBanner.converting::after,#genState.busy::after,#genState.converting::after{animation:none!important;opacity:.8}}

.sysrow{margin-top:14px}
.syshead{display:flex;justify-content:space-between;align-items:baseline;gap:8px}
.sysname{font:800 11px ui-monospace,Consolas,monospace;letter-spacing:.18em;color:#cfe6ff}
.sysval{font:700 11.5px ui-monospace,Consolas,monospace;color:var(--muted);text-align:right}
.sysval b{color:var(--text);font-size:14px}
.sysgraph{width:100%;height:52px;display:block;margin-top:5px;
 background:rgba(2,7,18,.75);border:1px solid var(--line2)}
body[data-theme="light"] .sysgraph{background:#f4f8fc}
body[data-theme="pastel"] .sysgraph{background:#fff7fb}
body[data-theme="noir"] .sysgraph{background:#0a0a0a}
body[data-theme="light"] .sysname{color:#24344d}
body[data-theme="pastel"] .sysname{color:#5c3549}
.upbox{margin-top:18px;border:1px solid var(--line2);padding:13px 14px;background:rgba(0,229,255,.04)}
.upbox h2{font-size:14px;letter-spacing:.16em;margin:0 0 4px;color:#cfe9ff}
.upbox h2::before{content:"▸ ";color:var(--cyan)}
#upGo{margin-top:13px;padding:14px 10px;font-size:15px;color:#021a10;
 background:linear-gradient(95deg,var(--green),var(--cyan));box-shadow:0 0 22px rgba(0,255,163,.28)}
.jobcard .upbtn{width:auto;margin-top:10px;margin-left:8px;padding:9px 13px;font-size:12.5px;
 color:#021a10;background:linear-gradient(95deg,var(--green),var(--cyan));clip-path:none;border-radius:3px}
.jobcard img.outimg{width:100%;margin-top:12px;border:1px solid rgba(0,229,255,.4)}
.savedpath{margin-top:8px;font:700 11px ui-monospace,Consolas,monospace;color:var(--green);word-break:break-all}
.setgroup .savewrap{display:flex;gap:8px;align-items:center;flex:1;min-width:280px}
.setgroup .savewrap input{flex:1}
.setgroup .savewrap button{width:auto;padding:10px 14px;font-size:12.5px;clip-path:none;border-radius:999px;
 background:rgba(127,127,127,.14);color:var(--text);border:1px solid var(--line2)}

#dirPicker{position:fixed;inset:0;background:rgba(0,0,0,.62);z-index:90;display:none;
 align-items:center;justify-content:center;padding:18px}
#dirPicker.open{display:flex}
.dirbox{width:min(680px,96vw);max-height:88vh;display:flex;flex-direction:column;gap:10px;
 background:var(--panel,#0b1220);color:var(--text);border:1px solid var(--line2);
 padding:18px;box-shadow:0 24px 80px rgba(0,0,0,.55)}
.dirbox h2{margin:0;font-size:16px;letter-spacing:.08em}
.dirpathrow{display:flex;gap:8px}.dirpathrow input{flex:1}
.dirpathrow button,.dirfoot button{width:auto;padding:10px 16px;clip-path:none;border-radius:3px}
#dirList{overflow:auto;border:1px solid var(--line2);min-height:220px;max-height:46vh}
#dirList button{display:block;width:100%;text-align:left;padding:10px 14px;background:transparent;
 color:var(--text);border:0;border-bottom:1px solid var(--line2);clip-path:none;cursor:pointer;font-size:14px}
#dirList button:hover{background:rgba(0,229,255,.12)}
.dirfoot{display:flex;gap:8px;justify-content:flex-end}
#dirSelect{background:linear-gradient(95deg,var(--cyan),var(--violet));color:#02131a}
body[data-theme="light"] .dirbox{background:#fff;color:#24344d}
body[data-theme="pastel"] .dirbox{background:#fff7fb;color:#5c3549}
body[data-theme="noir"] .dirbox{background:#111;color:#e5e5e5}

/* ===== v15: hard-cut face (no dissolve) + readable text ===== */
/* Blink/smile/talk switch instantly like anime cels: no semi-transparent
   in-between frame, so no ghost double-eyes. Blink is a real blink:
   ~140ms, twice per 8s cycle. */
.mio-face .f-blink{background-image:url("/assets/mio_blink.webp?v=15");animation:mioBlinkCut 8s linear infinite}
.mio-face .f-smile{background-image:url("/assets/mio_smile.webp?v=15");animation:mioSmileCut 8s linear infinite}
.mio-face .f-talk{background-image:url("/assets/mio_talk.webp?v=15");animation:mioTalkCut 8s linear infinite}
@keyframes mioBlinkCut{0%,22.49%{opacity:0}22.5%,24.24%{opacity:1}24.25%,84.99%{opacity:0}85%,86.74%{opacity:1}86.75%,100%{opacity:0}}
@keyframes mioSmileCut{0%,32.49%{opacity:0}32.5%,54.99%{opacity:1}55%,100%{opacity:0}}
@keyframes mioTalkCut{0%,62.49%{opacity:0}62.5%,64.59%{opacity:1}64.6%,66.69%{opacity:0}66.7%,68.79%{opacity:1}68.8%,70.79%{opacity:0}70.8%,72.89%{opacity:1}72.9%,100%{opacity:0}}
body[data-state="busy"] .mio-face .f-talk,
body[data-state="converting"] .mio-face .f-talk{animation:mioTalkCutFast 1s linear infinite}
@keyframes mioTalkCutFast{0%,21.99%{opacity:1}22%,44.99%{opacity:0}45%,66.99%{opacity:1}67%,100%{opacity:0}}
/* readable text: darker/more opaque panels so the background art does not
   wash out letters, brighter secondary text, lighter scanlines */
:root{--panel:rgba(6,13,28,.90);--muted:#bdd6f2;--dim:#9db6d8}
body::before{opacity:.26}
.panel{backdrop-filter:blur(8px)}
.sub{color:#d2e5fa;font-size:13.5px;font-weight:600;text-shadow:0 1px 8px rgba(0,0,0,.85)}
h1 .thin{color:#e8f4ff}
.chip{background:rgba(2,10,24,.82);color:#7df3ff}
.chip.pink{color:#ffa8d4;background:rgba(24,4,18,.82)}
label{color:#f0f7ff}
.pen,.qmeta{color:var(--dim)}
.note{color:#c9ddf4}
.note b{color:#eef6ff}
input,textarea,select{background:rgba(2,7,18,.97);border-color:rgba(0,229,255,.42)}
input::placeholder,textarea::placeholder{color:#a8c2e0;opacity:1}
input[type=file]{color:#d2e5fa}
#busySub,.monitor-body span,.sysval{color:#c9ddf4}
.qprompt{color:#e2efff}
.jobcard details{color:#b9d0ec}
body[data-theme="light"]{--muted:#3d5170;--dim:#5a6f8c}
body[data-theme="light"] .sub,body[data-theme="light"] .note{color:#33465f;text-shadow:none}
body[data-theme="light"] input::placeholder,body[data-theme="light"] textarea::placeholder{color:#5a6f8c}
body[data-theme="pastel"]{--muted:#6a4359;--dim:#7f546b}
body[data-theme="pastel"] .sub,body[data-theme="pastel"] .note{color:#5c3a4e;text-shadow:none}
body[data-theme="pastel"] input::placeholder,body[data-theme="pastel"] textarea::placeholder{color:#7f546b}
body[data-theme="noir"]{--muted:#cdcdcd;--dim:#ababab}
body[data-theme="noir"] .sub,body[data-theme="noir"] .note{color:#dcdcdc}
body[data-theme="noir"] input::placeholder,body[data-theme="noir"] textarea::placeholder{color:#ababab}

/* ===== v16: blink double-eye fix =====
   The blink art itself has the eyes fully closed. The double-eye look came
   from the v14 mask: linear-gradient(90deg,transparent 46%,#000 68%) left
   the face layer semi-transparent at narrower widths, so the open eyes of
   the base art showed through under the closed-eye layer. Fix: the fade now
   ends 680px from the right edge (left of the figure, in empty background),
   so the whole figure is fully opaque at any width, and the layer carries
   the same darkening gradient as .brand so it does not pop brighter. */
.mio-face i{
 background:linear-gradient(90deg,rgba(4,10,24,.97) 0%,rgba(4,10,24,.92) 46%,rgba(4,10,24,.32) 72%,rgba(4,10,24,.14) 88%,rgba(4,10,24,.34) 100%),
  var(--face-img) right -46px top -22px/auto 440px no-repeat;
 -webkit-mask-image:linear-gradient(90deg,transparent calc(100% - 760px),#000 calc(100% - 680px));
 mask-image:linear-gradient(90deg,transparent calc(100% - 760px),#000 calc(100% - 680px))}
.mio-face .f-blink{--face-img:url("/assets/mio_blink.webp?v=16")}
.mio-face .f-smile{--face-img:url("/assets/mio_smile.webp?v=16")}
.mio-face .f-talk{--face-img:url("/assets/mio_talk.webp?v=16")}
.mio-face .f-blink,.mio-face .f-smile,.mio-face .f-talk{
 background-image:linear-gradient(90deg,rgba(4,10,24,.97) 0%,rgba(4,10,24,.92) 46%,rgba(4,10,24,.32) 72%,rgba(4,10,24,.14) 88%,rgba(4,10,24,.34) 100%),var(--face-img)}

/* ===== v17: background leak fix (screenshot 2026-12-20 11:06) =====
   The whole-page body background used the same Mio art as the header at
   cover size, so a second giant Mio (hair/ear/floor) leaked out from
   behind the panels and around the header, looking like a glitch.
   Mio now lives only in the header brand (face + blink/smile/talk) and
   the OUTPUT MONITOR; the page background is dark gradient + grid only. */
body[data-theme="mio"]{
 background:
  radial-gradient(1100px 520px at 88% -8%,rgba(41,121,255,.20),transparent 60%),
  radial-gradient(900px 500px at 0% 0%,rgba(138,92,255,.14),transparent 55%),
  linear-gradient(rgba(0,229,255,.04) 1px,transparent 1px),
  linear-gradient(90deg,rgba(0,229,255,.04) 1px,transparent 1px),
  linear-gradient(180deg,#040a1a,#02040a 60%),
  var(--bg);
 background-size:auto,auto,44px 44px,44px 44px,auto,auto;
 background-attachment:fixed}
/* 3-column grid needs 430+640+450+gaps+padding ~= 1592px + scrollbar,
   so at ~1600px windows the output column was clipped off-screen.
   Switch to 2 columns earlier. */
@media(max-width:1680px){.grid{grid-template-columns:400px minmax(520px,1fr)}.panel.output{grid-column:1/-1}}
/* first/last file inputs side by side in a 400px column truncated the
   native "no file chosen" text to gibberish; stack them full-width. */
.frames{grid-template-columns:1fr}

/* ===== v18: longer blink hold (2026-12-20 11:30) =====
   User: the closed-eye time is too short, so it reads as a blur.
   v15 held the closed eyes ~140ms twice per 8s cycle; at that length
   the swap is over before it registers as a blink. Hold each blink
   400ms instead (5% of the 8s cycle, ~2.9x longer), still a hard
   cel cut with no semi-transparent in-between frame (0.01% edges),
   so there is no dissolve/ghosting. Blink windows (20-25% and
   85-90%) stay clear of smile (32.5-55%) and talk (62.5-72.9%). */
.mio-face .f-blink{animation:mioBlinkLong 8s linear infinite}
@keyframes mioBlinkLong{0%,19.99%{opacity:0}20%,24.99%{opacity:1}25%,84.99%{opacity:0}85%,89.99%{opacity:1}90%,100%{opacity:0}}

/* ===== v19: blink double-eye + too-frequent fix (2026-12-20 11:32) =====
   User, looking at it: blinking over and over, and closed + open eyes
   both visible. Two causes, both confirmed visually:
   1) .brand::after is a second open-eyes Mio layer (v6) painted above
      .mio-face at opacity .55 while busy / .4 while converting, so the
      open blue eyes ghosted over the closed-eye blink layer.
   2) The 8s cycle closed the eyes 2x blink (400ms) + a 1.8s crescent
      smile starting 0.6s after a blink: eyes shut ~2.6s of every 8s.
   Fix: kill the ::after ghost layer, use aligned face art (base image
   with only the eyes/mouth swapped at the same position, so nothing
   else moves and no blue iris remains under the closed lash line),
   and slow the cycle to 12s with ONE 400ms blink, one 1.0s smile and
   one short talk burst, the rest open eyes. While busy/converting,
   blink+smile are off so only the mouth flaps (no flicker fight). */
.brand::after{display:none!important}
.brand>.mio-face{z-index:1}
.mio-face .f-blink{--face-img:url("/assets/mio_blink_aligned.webp?v=19");animation:mioBlinkOnce 12s linear infinite}
.mio-face .f-smile{--face-img:url("/assets/mio_smile_aligned.webp?v=19");animation:mioSmileOnce 12s linear infinite}
.mio-face .f-talk{--face-img:url("/assets/mio_talk_aligned.webp?v=19");animation:mioTalkOnce 12s linear infinite}
@keyframes mioBlinkOnce{0%,8.32%{opacity:0}8.33%,11.66%{opacity:1}11.67%,100%{opacity:0}}
@keyframes mioSmileOnce{0%,41.66%{opacity:0}41.67%,49.99%{opacity:1}50%,100%{opacity:0}}
@keyframes mioTalkOnce{0%,74.99%{opacity:0}75%,77.49%{opacity:1}77.5%,78.74%{opacity:0}78.75%,81.24%{opacity:1}81.25%,82.49%{opacity:0}82.5%,84.99%{opacity:1}85%,100%{opacity:0}}
body[data-state="busy"] .mio-face .f-blink,body[data-state="converting"] .mio-face .f-blink,
body[data-state="busy"] .mio-face .f-smile,body[data-state="converting"] .mio-face .f-smile{animation:none;opacity:0}

/* ===== v20: face art fix (2026-12-20 11:43) =====
   v19 aligned smile/talk art had a grey wedge / double mouth from a
   bad patch transplant. v20 art is the base image with only narrow
   feathered eye/mouth ellipses composited from the clean originals,
   visually checked: no wedge, no double mouth, face does not move. */
.mio-face .f-blink{--face-img:url("/assets/mio_blink_v20.webp?v=20")}
.mio-face .f-smile{--face-img:url("/assets/mio_smile_v20.webp?v=20")}
.mio-face .f-talk{--face-img:url("/assets/mio_talk_v20.webp?v=20")}

/* ===== v21: blink restored + random lip flap (2026-12-20 11:46) =====
   User: blink disappeared; make lip flap random.
   Cause: v19 turned blink+smile OFF while busy/converting, and the
   idle cycle blinked only once per 12s, so during generation (the
   normal state while watching this UI) there was no blink at all.
   Fix: JS scheduler (below) drives all three layers with random
   timing in every state: blink every 2.6-5.2s held 340ms, lip flap
   in random bursts (mouth toggles every 110-260ms, burst gaps
   random; livelier while busy), smile occasionally. Layers are
   exclusive in JS, so closed+open eyes never stack. CSS keyframe
   animations for the face are disabled here. */
.mio-face .f-blink,.mio-face .f-smile,.mio-face .f-talk,
body[data-state="busy"] .mio-face .f-blink,body[data-state="converting"] .mio-face .f-blink,
body[data-state="busy"] .mio-face .f-smile,body[data-state="converting"] .mio-face .f-smile,
body[data-state="busy"] .mio-face .f-talk,body[data-state="converting"] .mio-face .f-talk{animation:none;opacity:0}
.mio-face i.face-on{opacity:1!important}
.effrow{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:4px 0;font-size:12px}
.effrow .effname{font-weight:700;min-width:110px}
.effrow input[type=number]{width:64px}
.effrow select{width:auto;min-width:110px}

/* ===== v29: cinema CRT power-on/off (cyber x CRT) =====
   ON: a bright horizontal phosphor line blooms from the centre,
   expands vertically with flicker + RGB fringe + scanlines, then
   settles. OFF: picture collapses to a line, shrinks to a dot,
   fades. Cyber neon stays as accent; CRT is the star.
   Theme vars keep mio/cyber/light/pastel/noir coherent. */
#cameraBox{position:relative;overflow:hidden;transform-origin:50% 50%;box-sizing:border-box;
 border-color:var(--violet);border-radius:20px/26px;
 background:
  linear-gradient(rgba(0,229,255,.05) 1px,transparent 1px),
  linear-gradient(90deg,rgba(0,229,255,.05) 1px,transparent 1px),
  radial-gradient(120% 90% at 50% 42%,rgba(160,255,240,.10),transparent 55%),
  linear-gradient(180deg,rgba(138,92,255,.13),rgba(10,6,28,.58) 34%,rgba(10,6,28,.58) 66%,rgba(0,229,255,.10));
 background-size:26px 26px,26px 26px,auto,auto;
 box-shadow:0 0 0 1px rgba(0,229,255,.14),0 0 26px rgba(138,92,255,.28),
  inset 0 0 34px rgba(0,229,255,.07),
  inset 4px 0 14px rgba(255,0,80,.10),inset -4px 0 14px rgba(0,229,255,.12),
  inset 0 18px 34px rgba(0,0,0,.28),inset 0 -18px 34px rgba(0,0,0,.28)}
body[data-theme="light"] #cameraBox,body[data-theme="pastel"] #cameraBox{
 background:
  linear-gradient(rgba(37,99,235,.07) 1px,transparent 1px),
  linear-gradient(90deg,rgba(37,99,235,.07) 1px,transparent 1px),
  radial-gradient(120% 90% at 50% 42%,rgba(255,255,255,.55),transparent 55%),
  linear-gradient(180deg,rgba(255,255,255,.88),rgba(255,255,255,.72));
 background-size:26px 26px,26px 26px,auto,auto;
 box-shadow:0 0 0 1px rgba(37,99,235,.12),0 10px 30px rgba(37,99,235,.14),
  inset 4px 0 14px rgba(255,0,80,.06),inset -4px 0 14px rgba(37,99,235,.10),
  inset 0 18px 34px rgba(30,60,120,.10),inset 0 -18px 34px rgba(30,60,120,.10)}
body[data-theme="light"] #cameraBox .camtitle,body[data-theme="pastel"] #cameraBox .camtitle{color:var(--text)}
.cameraInner{position:relative;z-index:1;transform-origin:50% 50%}
/* permanent subtle CRT glass: scanlines + curvature vignette */
.crtGlass{position:absolute;inset:0;z-index:5;pointer-events:none;border-radius:inherit;
 background:
  repeating-linear-gradient(0deg,rgba(0,0,0,.16) 0 1px,transparent 1px 3px),
  radial-gradient(115% 100% at 50% 50%,transparent 58%,rgba(0,0,0,.34) 100%);
 opacity:.55;mix-blend-mode:multiply}
body[data-theme="light"] .crtGlass,body[data-theme="pastel"] .crtGlass{opacity:.28}
/* phosphor bloom flash while powering on/off */
.crtPhosphor{position:absolute;inset:0;z-index:6;pointer-events:none;opacity:0;border-radius:inherit;
 background:radial-gradient(90% 60% at 50% 50%,rgba(255,255,255,.95),rgba(170,255,235,.55) 34%,rgba(0,229,255,.22) 58%,transparent 78%);
 mix-blend-mode:screen;filter:blur(1px)}
/* the bright centre line / dot */
.crtLine{position:absolute;left:2%;right:2%;top:50%;height:3px;margin-top:-1.5px;z-index:7;pointer-events:none;opacity:0;
 border-radius:3px;background:linear-gradient(90deg,transparent,#bffff2 18%,#fff 50%,#bffff2 82%,transparent);
 box-shadow:0 0 8px #fff,0 0 22px rgba(140,255,230,.95),0 0 46px rgba(0,229,255,.8),
  0 -3px 10px rgba(255,0,80,.45),0 3px 10px rgba(0,180,255,.45)}
.cameraShutter{position:absolute;left:0;right:0;height:50.6%;z-index:4;pointer-events:none;opacity:0;
 background:
  repeating-linear-gradient(0deg,rgba(0,229,255,.13) 0 1px,transparent 1px 5px),
  linear-gradient(90deg,rgba(0,229,255,.05),transparent 22%,transparent 78%,rgba(255,46,166,.07)),
  linear-gradient(180deg,rgba(16,8,42,.97),rgba(6,10,30,.97));
 border-bottom:2px solid var(--cyan);
 box-shadow:0 0 22px rgba(0,229,255,.55)}
.cameraShutter.top{top:0;transform:translateY(-102%)}
.cameraShutter.bottom{bottom:0;transform:translateY(102%);border-bottom:0;border-top:2px solid var(--magenta);
 box-shadow:0 0 22px rgba(255,46,166,.5)}
body[data-theme="light"] .cameraShutter,body[data-theme="pastel"] .cameraShutter{
 background:
  repeating-linear-gradient(0deg,rgba(37,99,235,.12) 0 1px,transparent 1px 5px),
  linear-gradient(180deg,rgba(255,255,255,.98),rgba(226,238,255,.97))}
.cameraScan{position:absolute;left:0;right:0;top:0;height:64px;z-index:3;pointer-events:none;opacity:0;
 background:linear-gradient(180deg,transparent,rgba(0,229,255,.16) 62%,rgba(0,229,255,.75) 96%,#fff);
 filter:drop-shadow(0 0 10px rgba(0,229,255,.8))}
#cameraBox.cinema-opening .cameraShutter,#cameraBox.cinema-closing .cameraShutter{display:none}
#cameraBox.cinema-opening .cameraScan{animation:cinemaScanSweep .78s cubic-bezier(.2,.8,.3,1) both}
#cameraBox.cinema-opening .crtPhosphor{animation:crtPhosphorOn .72s steps(1,end) both}
#cameraBox.cinema-closing .crtPhosphor{animation:crtPhosphorOff .48s steps(1,end) both}
#cameraBox.cinema-opening .crtLine{animation:crtLineOn .72s cubic-bezier(.2,.8,.3,1) both}
#cameraBox.cinema-closing .crtLine{animation:crtLineOff .48s cubic-bezier(.7,0,.84,.2) both}
#cameraBox.cinema-opening .crtGlass{animation:crtGlassOn .72s steps(1,end) both}
#cameraBox.cinema-opening .cameraInner{transform-origin:50% 0;animation:crtInnerOn .72s cubic-bezier(.2,.8,.3,1) both}
#cameraBox.cinema-closing .cameraInner{transform-origin:50% 0;animation:crtInnerOff .48s cubic-bezier(.7,0,.84,.2) both}
#cameraBox.cinema-opening .camcat{animation:cinemaCatIn .42s cubic-bezier(.16,1.2,.3,1) both}
#cameraBox.cinema-opening .camcat:nth-child(1){animation-delay:.14s}
#cameraBox.cinema-opening .camcat:nth-child(2){animation-delay:.18s}
#cameraBox.cinema-opening .camcat:nth-child(3){animation-delay:.22s}
#cameraBox.cinema-opening .camcat:nth-child(4){animation-delay:.26s}
#cameraBox.cinema-opening .camcat:nth-child(5){animation-delay:.30s}
#cameraBox.cinema-opening .camcat:nth-child(6){animation-delay:.34s}
#cameraBox.cinema-opening .camcat:nth-child(7){animation-delay:.38s}
#cameraBox.cinema-opening .camcat:nth-child(8){animation-delay:.42s}
#cameraBox.cinema-opening .camcat:nth-child(n+9){animation-delay:.46s}
@keyframes cinemaShutterTop{0%{transform:translateY(0);opacity:1}30%{opacity:1}100%{transform:translateY(-102%);opacity:0}}
@keyframes cinemaShutterBottom{0%{transform:translateY(0);opacity:1}30%{opacity:1}100%{transform:translateY(102%);opacity:0}}
@keyframes cinemaShutterTopClose{0%{transform:translateY(-102%);opacity:0}35%{opacity:1}100%{transform:translateY(0);opacity:1}}
@keyframes cinemaShutterBottomClose{0%{transform:translateY(102%);opacity:0}35%{opacity:1}100%{transform:translateY(0);opacity:1}}
@keyframes cinemaScanSweep{0%{transform:translateY(-70px);opacity:0}18%{opacity:1}100%{transform:translateY(1400px);opacity:0}}
@keyframes cinemaCatIn{0%{opacity:0;transform:translateY(10px) scale(.99);filter:brightness(1.9)}100%{opacity:1;transform:none;filter:none}}
/* CRT power-on: dot -> line -> vertical bloom -> flicker -> settle */
@keyframes crtLineOn{
 0%{opacity:0;transform:scaleX(.04) scaleY(.6)}
 10%{opacity:1;transform:scaleX(.22) scaleY(1.6)}
 22%{opacity:1;transform:scaleX(1) scaleY(2.4)}
 38%{opacity:.85;transform:scaleX(1) scaleY(3)}
 55%{opacity:.35;transform:scaleX(1) scaleY(4.5)}
 72%{opacity:.12;transform:scaleX(1) scaleY(6)}
 100%{opacity:0;transform:scaleX(1) scaleY(7)}}
@keyframes crtLineOff{
 0%{opacity:0;transform:scaleX(1) scaleY(6)}
 62%{opacity:.9;transform:scaleX(1) scaleY(2.6)}
 84%{opacity:1;transform:scaleX(1) scaleY(1.4)}
 94%{opacity:1;transform:scaleX(.16) scaleY(1.8)}
 100%{opacity:0;transform:scaleX(.02) scaleY(1)}}
@keyframes crtPhosphorOn{
 0%{opacity:0}10%{opacity:.55}16%{opacity:.15}24%{opacity:.45}32%{opacity:.18}
 44%{opacity:.36}56%{opacity:.12}70%{opacity:.2}84%{opacity:.06}100%{opacity:0}}
@keyframes crtPhosphorOff{
 0%{opacity:0}38%{opacity:.2}58%{opacity:.45}76%{opacity:.6}90%{opacity:.35}100%{opacity:0}}
@keyframes crtGlassOn{
 0%{opacity:1}14%{opacity:.35}22%{opacity:.9}34%{opacity:.45}52%{opacity:.8}100%{opacity:.55}}
@keyframes crtInnerOn{
 0%{transform:scaleY(.015) scaleX(.55);filter:blur(3px) brightness(3.2) saturate(.4);opacity:.9}
 14%{transform:scaleY(.03) scaleX(1.01);filter:blur(2px) brightness(2.6);opacity:1}
 30%{transform:scaleY(.32) scaleX(1.005);filter:blur(1.2px) brightness(1.7) saturate(1.5)}
 44%{transform:scaleY(.78) translateX(1.5px);filter:brightness(.82) saturate(1.7)}
 56%{transform:scaleY(1.035) translateX(-1.5px);filter:brightness(1.55) saturate(1.4)}
 68%{transform:scaleY(.985) translateX(.8px);filter:brightness(.94)}
 82%{transform:scaleY(1.008);filter:brightness(1.12)}
 100%{transform:none;filter:none;opacity:1}}
@keyframes crtInnerOff{
 0%{transform:none;filter:none;opacity:1}
 45%{transform:scaleY(.72) translateX(-1px);filter:brightness(1.5) saturate(1.6)}
 70%{transform:scaleY(.16) scaleX(1.005);filter:blur(1.4px) brightness(2.4)}
 86%{transform:scaleY(.025) scaleX(.92);filter:blur(2px) brightness(3)}
 94%{transform:scaleY(.02) scaleX(.18);filter:brightness(3.4);opacity:1}
 100%{transform:scaleY(.015) scaleX(.03);filter:brightness(3.6);opacity:0}}
label:has(#cinemaMode:checked){color:var(--cyan);text-shadow:0 0 12px rgba(0,229,255,.65)}
@media (prefers-reduced-motion:reduce){
 #cameraBox .cameraShutter,#cameraBox .cameraScan,#cameraBox .crtLine,#cameraBox .crtPhosphor{display:none!important}
 #cameraBox.cinema-opening .camcat,#cameraBox .cameraInner,#cameraBox .crtGlass{animation:none!important}
}

/* v27b: animated movement diagrams (GIF-like CSS/SVG loops).
   The mannequin diagram itself moves per camera move; replacing a
   diagram with a real GIF/WebM is one CAMERA_MEDIA entry (below). */
.camicon .mv{transform-box:fill-box;transform-origin:50% 50%}
.camicon .mv-dolly-in,.camicon .mv-zoom-in{animation:mvGrow 1.8s ease-in-out infinite alternate}
.camicon .mv-dolly-out,.camicon .mv-zoom-out{animation:mvGrow 1.8s ease-in-out infinite alternate-reverse}
.camicon .mv-tracking,.camicon .mv-follow,.camicon .mv-steadicam{animation:mvSlideX 1.8s ease-in-out infinite alternate}
.camicon .mv-leading{animation:mvSlideX 1.8s ease-in-out infinite alternate-reverse}
.camicon .mv-arc{animation:mvArc 2.2s ease-in-out infinite alternate}
.camicon .mv-orbit{animation:mvOrbit 2.6s linear infinite}
.camicon .mv-crane-up{animation:mvSlideY 1.8s ease-in-out infinite alternate-reverse}
.camicon .mv-crane-down{animation:mvSlideY 1.8s ease-in-out infinite alternate}
.camicon .mv-pan{animation:mvPan 2s ease-in-out infinite alternate}
.camicon .mv-tilt{animation:mvTilt 2s ease-in-out infinite alternate}
.camicon .mv-handheld{animation:mvShake .5s steps(2,end) infinite}
.camicon .mv-rack-focus{animation:mvFocus 2.2s ease-in-out infinite alternate}
.camicon .mv-whip-pan{animation:mvWhip 1.1s cubic-bezier(.7,0,.3,1) infinite}
.camicon .mv-dolly-zoom{animation:mvDollyZoom 2.2s ease-in-out infinite alternate}
@keyframes mvGrow{from{transform:scale(.86)}to{transform:scale(1.14)}}
@keyframes mvSlideX{from{transform:translateX(-3.2px)}to{transform:translateX(3.2px)}}
@keyframes mvSlideY{from{transform:translateY(-3px)}to{transform:translateY(3px)}}
@keyframes mvArc{from{transform:rotate(-7deg) translateX(-2px)}to{transform:rotate(7deg) translateX(2px)}}
@keyframes mvOrbit{from{transform:rotate(0deg) scale(1)}50%{transform:rotate(180deg) scale(.92)}to{transform:rotate(360deg) scale(1)}}
@keyframes mvPan{from{transform:translateX(-3px) skewX(4deg)}to{transform:translateX(3px) skewX(-4deg)}}
@keyframes mvTilt{from{transform:translateY(-2.6px) rotate(-3deg)}to{transform:translateY(2.6px) rotate(3deg)}}
@keyframes mvShake{0%{transform:translate(0,0) rotate(0)}25%{transform:translate(1.2px,-1px) rotate(1.6deg)}50%{transform:translate(-1.2px,.8px) rotate(-1.4deg)}75%{transform:translate(.9px,1.1px) rotate(1deg)}100%{transform:translate(0,0) rotate(0)}}
@keyframes mvFocus{from{filter:blur(1.1px);opacity:.55}to{filter:blur(0);opacity:1}}
@keyframes mvWhip{0%{transform:translateX(-5px);filter:blur(1.4px)}55%{transform:translateX(5px);filter:blur(1.4px)}78%,100%{transform:translateX(0);filter:blur(0)}}
@keyframes mvDollyZoom{from{transform:scale(.9,1.08)}to{transform:scale(1.14,.94)}}
.cammedia{width:52px;height:52px;flex:none;object-fit:cover;display:block;border:1px solid rgba(0,229,255,.35)}
/* v30: big mannequin thumbnails + animated diagrams for every option */
.camopts{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.camopt{position:relative;display:flex;flex-direction:column;align-items:center;justify-content:flex-start;
 text-align:center;gap:7px;padding:12px 8px 10px;font-size:13px;line-height:1.4;min-height:176px}
.camopt input[type=checkbox]{position:absolute;top:7px;left:7px;z-index:2;width:18px;height:18px}
.cammedia{width:112px;height:112px;object-fit:cover;border:1px solid rgba(0,229,255,.45);
 box-shadow:0 0 14px rgba(0,229,255,.14)}
.camicon{width:112px;height:112px;flex:none;color:var(--cyan);background:rgba(4,10,24,.72);
 border:1px solid rgba(0,229,255,.35);padding:14px;box-sizing:border-box}
.camopt .camen{font-size:10.5px;line-height:1.35;word-break:break-word}
.camicon{animation:camPulse 2.6s ease-in-out infinite alternate}
.cam-anim-rain,.cam-anim-snow,.cam-anim-dust-particles{animation:camFall 1.5s linear infinite}
.cam-anim-fog-haze{animation:camDrift 2.8s ease-in-out infinite alternate}
.cam-anim-anamorphic-lens-flare,.cam-anim-lens-flare,.cam-anim-bloom,.cam-anim-halation,
.cam-anim-golden-hour-light,.cam-anim-blue-hour-light{animation:camFlicker 1.9s ease-in-out infinite alternate}
.cam-anim-slow-motion,.cam-anim-time-lapse,.cam-anim-hyperlapse{animation:camSpinSlow 3.4s linear infinite}
.cam-anim-motion-blur{animation:camBlurMove 1.4s ease-in-out infinite alternate}
.cam-anim-film-grain,.cam-anim-cinematic-color-grade,.cam-anim-teal-and-orange-color-grade,
.cam-anim-black-and-white,.cam-anim-sepia-tone,.cam-anim-infrared-look,
.cam-anim-cinematic-color-grade-with-film-grain{animation:camHue 3.2s ease-in-out infinite alternate}
.cam-anim-fisheye-lens,.cam-anim-ultra-wide-lens,.cam-anim-tilt-shift-miniature-effect,
.cam-anim-vignette,.cam-anim-split-diopter{animation:camZoomPulse 2.2s ease-in-out infinite alternate}
.cam-anim-freeze-frame,.cam-anim-match-cut-transition{animation:camSteps 1.8s steps(2,end) infinite}
@keyframes camPulse{from{transform:scale(.985);opacity:.88}to{transform:scale(1.015);opacity:1}}
@keyframes camFall{from{transform:translateY(-4px)}to{transform:translateY(5px)}}
@keyframes camDrift{from{transform:translateX(-5px);opacity:.75}to{transform:translateX(5px);opacity:1}}
@keyframes camFlicker{from{filter:brightness(.82);transform:scale(.99)}to{filter:brightness(1.45);transform:scale(1.02)}}
@keyframes camSpinSlow{from{transform:rotate(-4deg)}to{transform:rotate(4deg)}}
@keyframes camBlurMove{from{transform:translateX(-4px);filter:blur(1.4px)}to{transform:translateX(4px);filter:blur(.2px)}}
@keyframes camHue{from{filter:hue-rotate(-14deg) saturate(.85)}to{filter:hue-rotate(18deg) saturate(1.35)}}
@keyframes camZoomPulse{from{transform:scale(.94)}to{transform:scale(1.05)}}
@keyframes camSteps{from{transform:scale(.98);opacity:.8}to{transform:scale(1.02);opacity:1}}
@media (max-width:640px){
 .camopts{grid-template-columns:repeat(auto-fill,minmax(126px,1fr))}
 .cammedia,.camicon{width:96px;height:96px}
 .camopt{min-height:158px;font-size:12.5px}
}
@media (prefers-reduced-motion:reduce){.camicon{animation:none!important}}

@media (prefers-reduced-motion:reduce){
 .camicon .mv{animation:none!important}
}

/* v38 storyboard + project */
#storyboardBox,#projectBox{margin-top:14px;border:1px solid rgba(0,229,255,.35);background:rgba(4,14,28,.55);padding:12px}
#projectBox{border-color:rgba(0,255,163,.35)}
.sbhead{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.sbtitle{font-size:13px;font-weight:800;letter-spacing:.08em}
.sbcut{display:grid;grid-template-columns:190px 1fr;gap:12px;margin-top:12px;padding:10px;border:1px solid var(--line2);background:rgba(2,7,18,.65)}
.sbdrop{position:relative;min-height:118px;border:2px dashed rgba(0,229,255,.45);display:flex;align-items:center;justify-content:center;text-align:center;color:var(--muted);font-size:12px;cursor:pointer;overflow:hidden;background:rgba(0,229,255,.04)}
.sbdrop.over{border-color:var(--magenta);background:rgba(255,46,166,.12);color:var(--text)}
.sbdrop img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.sbdrop .sbno{position:absolute;top:6px;left:6px;z-index:2;background:var(--cyan);color:#02131a;font:800 11px ui-monospace,monospace;padding:2px 7px}
.sbdrop .sbhint{padding:10px;pointer-events:none}
.sbdesc{min-height:64px}
.sbline{margin-top:8px}
#dialogueBox{margin-top:12px;border:1px solid rgba(255,46,166,.35);background:rgba(20,4,18,.45);padding:12px}
.dlgtitle{font-size:13px;font-weight:800;letter-spacing:.08em}
.dlgrow{display:grid;grid-template-columns:1fr 1fr 110px;gap:8px;margin-top:10px}
.dlgrow label,.dlgtext-wrap label{font-size:12px}
/* v51: dialogue field labels above inputs (like the line label) */
.dlgrow label,.sbdlg label{display:flex;flex-direction:column;align-items:stretch;gap:6px;margin:0;white-space:normal;overflow:visible}
.dlgrow label input,.sbdlg label input{width:100%;min-width:0}
.dlgtext{min-height:52px}
.dlgdel{width:auto;padding:8px 12px;font-size:12px;background:linear-gradient(95deg,rgba(255,46,166,.22),rgba(138,92,255,.30));border:1px solid rgba(255,46,166,.5);color:var(--text)}
.sbdlg{display:grid;grid-template-columns:1fr 1fr 130px;gap:8px;margin-top:8px}
.sbdlg label{font-size:12px;margin:0;font-weight:400}
@media(max-width:760px){.dlgrow,.sbdlg{grid-template-columns:1fr}}
.sbrow{display:flex;gap:8px;align-items:center;margin-top:8px;flex-wrap:wrap}
.sbrow input[type=number]{width:96px}
.sbrow button,.sbtools button{width:auto;padding:8px 12px;font-size:12px;background:linear-gradient(95deg,rgba(0,229,255,.22),rgba(138,92,255,.30));border:1px solid rgba(0,229,255,.5);color:var(--text)}
#sbPromptize{background:linear-gradient(95deg,var(--cyan),var(--violet));color:#02131a;font-weight:700}
.projrow button{background:linear-gradient(95deg,rgba(0,255,163,.25),rgba(0,229,255,.25));border:1px solid rgba(0,255,163,.5);color:var(--text)}
.sbtools{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
#sbStatus,#projStatus{margin-top:8px}
.projrow{display:grid;grid-template-columns:1fr auto;gap:8px;margin-top:10px}
.projrow button{width:auto;padding:10px 14px}
@media(max-width:760px){.sbcut{grid-template-columns:1fr}.sbdrop{min-height:150px}}
button,label,.chk,h2,h3,.sbtitle,.dlgtitle,.camtitle,.ptitle{white-space:nowrap}
button{overflow:hidden;text-overflow:ellipsis}
label{overflow:hidden;text-overflow:ellipsis}
label:has(input),label:has(select){overflow:visible}
.note{line-height:1.45}
select{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
/* v62: 詳細設定（マルチLoRA） */
#loraBox{margin-top:14px;border:1px solid var(--line2);background:rgba(127,127,127,.07);padding:12px}
.lorarow{display:grid;grid-template-columns:minmax(0,1fr) 150px 64px auto auto auto auto;gap:8px;align-items:center;margin-top:8px}
.lorarow select{min-width:0;width:100%}
.lorarow input[type=range]{width:100%}
.loraval{font:700 13px ui-monospace,Consolas,monospace;text-align:right}
.lorabtn{width:auto;padding:7px 10px;font-size:12px;background:rgba(127,127,127,.16);color:var(--text);border:1px solid var(--line2);border-radius:8px}
.lorarow.incompat{opacity:.45}
.lorareason{font-size:11px;color:var(--muted)}
@media(max-width:760px){.lorarow{grid-template-columns:minmax(0,1fr) 110px 56px auto auto auto auto}}

/* ===== v69: Anima image mode = video-mode layout, readable buttons all themes ===== */
.modetabs button{width:auto;padding:10px 18px;background:rgba(0,229,255,.10);
 border:1px solid rgba(0,229,255,.45);color:#eaf7ff}
.modetabs button.on{background:linear-gradient(95deg,var(--cyan),var(--violet));color:#02131a;border-color:transparent}
#animaPanel button{background:rgba(0,229,255,.12);border:1px solid rgba(0,229,255,.5);
 color:#eaf7ff;padding:12px 14px;font-size:14px}
#animaPanel button:hover:not(:disabled){background:rgba(0,229,255,.24)}
#animaPanel button:disabled{opacity:.45}
#animaPanel #animaExpand{background:linear-gradient(95deg,var(--violet),var(--magenta));color:#fff;border:0;
 box-shadow:0 0 22px rgba(138,92,255,.35);padding:13px 10px}
#animaPanel #animaGo{margin-top:20px;padding:19px 12px;font-size:19px;color:#02131a;border:0;
 background:linear-gradient(95deg,var(--cyan),#35b6ff 45%,var(--violet));
 box-shadow:0 0 30px rgba(0,229,255,.35)}
#animaPanel #animaSetup,#animaPanel #animaDl{color:#021a10;border:0;background:linear-gradient(95deg,var(--green),var(--cyan))}
#animaPanel #animaRefClear,#animaPanel .al-del{background:rgba(255,56,96,.18);border:1px solid rgba(255,56,96,.55);color:#ffb3c2}
#animaPanel .lorarow{display:flex;gap:8px;align-items:center;margin-top:8px}
#animaPanel .lorarow select{flex:1}#animaPanel .lorarow input[type=range]{flex:0 0 110px}
#animaPanel .loraval{font:700 12px ui-monospace,Consolas,monospace;color:var(--cyan);min-width:38px}
#animaIdea{min-height:104px}
#animaPrompt{min-height:150px;font-family:ui-monospace,Consolas,monospace;font-size:13px}
#animaExpandStatus{min-height:20px;color:#9be9ff}
.anima-state{display:flex;align-items:center;gap:10px;margin-top:14px;padding:11px 12px;
 border:1px solid rgba(0,255,163,.45);background:rgba(0,255,163,.07);font-weight:800;font-size:14px}
.anima-state.busy{border-color:rgba(255,56,96,.65);background:rgba(255,56,96,.12)}
.anima-state.converting{border-color:rgba(255,196,0,.6);background:rgba(255,196,0,.10)}
.anima-dot{width:13px;height:13px;border-radius:50%;background:var(--green);flex:none;box-shadow:0 0 14px var(--green)}
.anima-state.busy .anima-dot{background:var(--red);box-shadow:0 0 14px var(--red);animation:pulse 1s infinite}
.anima-state.converting .anima-dot{background:var(--amber);box-shadow:0 0 14px var(--amber);animation:pulse 1s infinite}
.anima-pct{margin-left:auto;font:800 22px ui-monospace,Consolas,monospace;color:var(--cyan)}
.anima-state.busy .anima-pct{color:#ff8fa8}
.anima-sub{display:block;font-size:11.5px;font-weight:400;color:var(--muted);margin-top:2px}
#animaHistory h2{font-size:14px;letter-spacing:.16em;margin:18px 0 8px;color:#cfe9ff}
#animaHistory h2::before{content:"▸ ";color:var(--magenta)}
.ahist{display:flex;gap:10px;align-items:center;padding:8px;margin-top:8px;cursor:pointer;
 background:rgba(2,7,18,.8);border:1px solid var(--line2);border-left:3px solid var(--violet)}
.ahist:hover{border-color:var(--cyan)}
.ahist.selected{outline:2px solid var(--magenta);outline-offset:1px}
.ahist img{width:96px;aspect-ratio:16/10;object-fit:cover;flex:none;background:#000;border:1px solid var(--line2)}
.ahist .ameta{flex:1;min-width:0;font-size:12px;color:var(--muted);line-height:1.65}
.ahist .ameta b{color:var(--text);font-size:12.5px}
.ahist .aprompt{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#c9def8}
details.advanced{margin-top:12px;border:1px solid var(--line2);padding:10px 12px}
details.advanced summary{cursor:pointer;font-weight:800;font-size:13px;color:var(--text)}
/* light / pastel: dark text on light buttons, white text on saturated buttons */
body[data-theme="light"] .modetabs button,body[data-theme="pastel"] .modetabs button{
 background:#eef2f7;color:#24344d;border-color:#b9cbe4}
body[data-theme="light"] .modetabs button.on{background:linear-gradient(95deg,#2563eb,#7c3aed);color:#fff}
body[data-theme="pastel"] .modetabs button{background:#fff0f7;color:#5c3549;border-color:#f3c6dd}
body[data-theme="pastel"] .modetabs button.on{background:linear-gradient(95deg,#f472b6,#c084fc);color:#fff}
body[data-theme="light"] #animaPanel button{background:#e8f0fe;border:1px solid #b9cbe4;color:#1e3a5f}
body[data-theme="light"] #animaPanel button:hover:not(:disabled){background:#d7e6fd}
body[data-theme="pastel"] #animaPanel button{background:#ffe4f1;border:1px solid #f0a8cb;color:#6d2447}
body[data-theme="pastel"] #animaPanel button:hover:not(:disabled){background:#ffd3e8}
body[data-theme="light"] #animaPanel #animaPanel #animaExpand{background:linear-gradient(95deg,#7c3aed,#db2777);color:#fff;border:0}
body[data-theme="pastel"] #animaPanel #animaPanel #animaExpand{background:linear-gradient(95deg,#c084fc,#f472b6);color:#fff;border:0}
body[data-theme="light"] #animaPanel #animaGo{background:linear-gradient(95deg,#2563eb,#7c3aed);color:#fff;border:0}
body[data-theme="pastel"] #animaPanel #animaGo{background:linear-gradient(95deg,#f472b6,#c084fc 55%,#7dd3fc);color:#fff;border:0}
body[data-theme="light"] #animaPanel #animaSetup,body[data-theme="light"] #animaPanel #animaDl{
 background:linear-gradient(95deg,#059669,#2563eb);color:#fff;border:0}
body[data-theme="pastel"] #animaPanel #animaSetup,body[data-theme="pastel"] #animaPanel #animaDl{
 background:linear-gradient(95deg,#34d399,#f472b6);color:#fff;border:0}
body[data-theme="light"] #animaPanel #animaRefClear,body[data-theme="light"] #animaPanel .al-del{
 background:#fff1f2;border:1px solid #fda4af;color:#9f1239}
body[data-theme="pastel"] #animaPanel #animaRefClear,body[data-theme="pastel"] #animaPanel .al-del{
 background:#fff1f2;border:1px solid #fecdd3;color:#9f1239}
body[data-theme="light"] #animaPanel #animaExpandStatus{color:#2563eb}
body[data-theme="pastel"] #animaPanel #animaExpandStatus{color:#be185d}
body[data-theme="light"] #animaHistory h2{color:#24344d}
body[data-theme="pastel"] #animaHistory h2{color:#5c3549}
body[data-theme="light"] .ahist{background:#fbfdff;border-color:#dbe5f2}
body[data-theme="pastel"] .ahist{background:#fffafd;border-color:#f6d7e8}
body[data-theme="light"] .ahist .aprompt{color:#334155}
body[data-theme="pastel"] .ahist .aprompt{color:#7a4a63}
body[data-theme="light"] .anima-state{background:#ecfdf5;border-color:#6ee7b7;color:#17233b}
body[data-theme="light"] .anima-state.busy{background:#fff1f2;border-color:#fda4af}
body[data-theme="light"] .anima-state.converting{background:#fffbeb;border-color:#fcd34d}
body[data-theme="pastel"] .anima-state{background:#ecfdf5;border-color:#a7f3d0;color:#4a2b3d}
body[data-theme="pastel"] .anima-state.busy{background:#fff1f2;border-color:#fecdd3}
body[data-theme="pastel"] .anima-state.converting{background:#fffbeb;border-color:#fde68a}
body[data-theme="light"] .anima-pct,body[data-theme="light"] .anima-state.busy .anima-pct{color:#111827}
body[data-theme="pastel"] .anima-pct,body[data-theme="pastel"] .anima-state.busy .anima-pct{color:#24131d}
body[data-theme="noir"] .modetabs button{background:#171717;color:#e5e5e5;border-color:rgba(255,255,255,.25)}
body[data-theme="noir"] .modetabs button.on{background:#f97316;color:#111;border-color:transparent}
body[data-theme="noir"] #animaPanel button{background:#262626;border:1px solid rgba(255,255,255,.3);color:#f5f5f5}
body[data-theme="noir"] #animaPanel #animaPanel #animaExpand{background:linear-gradient(95deg,#404040,#f97316);color:#fff;border:0}
body[data-theme="noir"] #animaPanel #animaGo{background:linear-gradient(95deg,#f5f5f5,#d4d4d4 50%,#f97316);color:#111;border:0}
body[data-theme="noir"] #animaPanel #animaSetup,body[data-theme="noir"] #animaPanel #animaDl{
 background:linear-gradient(95deg,#a3e635,#f97316);color:#111;border:0}
body[data-theme="noir"] #animaPanel #animaExpandStatus{color:#fdba74}
body[data-theme="noir"] .ahist{background:#0a0a0a}
body[data-theme="noir"] #animaHistory h2{color:#e5e5e5}
</style></head><body data-state="idle" data-theme="mio"><div class="mio-sparks" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i></div><div class="shell">

<header class="topbar">
 <div class="brand"><div class="mio-face" aria-hidden="true"><i class="f-blink"></i><i class="f-smile"></i><i class="f-talk"></i></div><div class="logo" role="img" aria-label="みお"></div><div>
  <h1>Tela <span class="slash">//</span> <span class="thin">GENERATION CONSOLE</span></h1>
  <div class="sub">IN／OUT＋参照＋プロンプトで動画生成にゃん</div>
  <div class="chips"><span class="chip">MINIMAX H3</span><span class="chip">LOCAL RENDER</span><span class="chip">24 FPS</span><span class="chip pink">QUEUE ×20</span></div>
 </div></div>
 <div class="busyWrap"><div id="busyBanner"><span id="busyDot"></span><span><span id="busyText">状態を確認中…</span><span id="busySub"></span></span><span id="busyPct"></span></div><div id="quickActions"><button id="quickExpand" type="button">✨ プロンプトに変換</button><button id="quickGo" type="button">▶ 生成する</button></div></div>
</header>
<button id="settingsBtn" type="button" aria-label="設定" aria-expanded="false" title="設定 / Settings">⚙</button>
<div class="themebar" id="settingsPanel" aria-label="設定">
 <div class="setgroup"><span class="tlabel">⚙ SETTINGS / テーマ</span>
 <div class="theme-btns" id="themeBtns">
  <button type="button" data-theme-value="mio" aria-pressed="true">🐱 みお</button>
  <button type="button" data-theme-value="cyber" aria-pressed="false">サイバー（キャラなし）</button>
  <button type="button" data-theme-value="light" aria-pressed="false">明るいシンプル</button>
  <button type="button" data-theme-value="pastel" aria-pressed="false">パステル</button>
  <button type="button" data-theme-value="noir" aria-pressed="false">黒系</button>
 </div>
 <span id="themeNote">保存されるにゃん</span></div>
 <div class="setgroup"><span class="tlabel">🌐 LANGUAGE / 言語</span>
  <div class="lang-btns" id="langBtns">
   <button type="button" data-lang-value="ja" aria-pressed="true">日本語</button>
   <button type="button" data-lang-value="en" aria-pressed="false">English</button>
   <button type="button" data-lang-value="zh-CN" aria-pressed="false">简体中文</button>
   <button type="button" data-lang-value="zh-TW" aria-pressed="false">繁體中文</button>
   <button type="button" data-lang-value="ko" aria-pressed="false">한국어</button>
   <button type="button" data-lang-value="es" aria-pressed="false">Español</button>
   <button type="button" data-lang-value="fr" aria-pressed="false">Français</button>
   <button type="button" data-lang-value="de" aria-pressed="false">Deutsch</button>
   <button type="button" data-lang-value="pt-BR" aria-pressed="false">Português</button>
   <button type="button" data-lang-value="ru" aria-pressed="false">Русский</button>
   <button type="button" data-lang-value="ar" aria-pressed="false">العربية</button>
   <button type="button" data-lang-value="hi" aria-pressed="false">हिन्दी</button>
  </div><span id="langNote">保存されるにゃん</span></div>
 <div class="setgroup"><span class="tlabel">💾 SAVE FOLDER / 保存先</span>
  <div class="savewrap"><input id="saveDir" type="text" spellcheck="false"
   placeholder="空欄＝ジョブ内のみ">
  <button type="button" id="saveDirBrowse">📁 選択</button>
  <button type="button" id="saveDirClear">クリア</button></div>
  <span id="saveNote">完成品もここへ保存にゃん</span></div>
 <div class="setgroup"><span class="tlabel">🛠 ADVANCED / 詳細設定</span>
  <label style="font-weight:400;margin:0"><input id="advancedMode" type="checkbox"> 詳細設定（マルチLoRA）</label>
  <span class="note" style="margin:0">ONの間だけ生成画面にLoRAパネルが出るにゃん</span><label style="font-weight:400;margin:0"><input id="quickActionsMode" type="checkbox" checked> 上部に変換・生成ボタン</label><span class="note" style="margin:0">ONで進捗％の下に変換・生成ボタンを出すにゃん（スクロール不要）</span>
  <label style="font-weight:400;margin:0">デフォルトモード <select id="defaultMode" style="width:auto"><option value="normal">通常</option><option value="nsfw">NSFW</option></select></label>
  <span class="note" style="margin:0">NSFW時は画像セーフ設定がNSFW・モデルがAnimagine特化、動画は特化LoRA構成に切り替わるにゃん</span></div>
</div>


<div id="dirPicker" role="dialog" aria-modal="true">
 <div class="dirbox">
  <h2 id="dirTitle">保存先を選択</h2>
  <div class="dirpathrow"><input id="dirPath" type="text" spellcheck="false">
   <button type="button" id="dirUp">⬆ 上へ</button>
   <button type="button" id="dirDrives">💽 ドライブ</button></div>
  <div id="dirList"></div>
  <div class="dirfoot"><button type="button" id="dirCancel">キャンセル</button>
   <button type="button" id="dirSelect">選択</button></div>
 </div>
</div>

<div class="modetabs" style="display:flex;gap:8px;margin:10px 0;align-items:center">
 <span id="nsfwBadge" style="display:none;padding:6px 12px;border-radius:999px;background:#e0245e;color:#fff;font-weight:700">NSFWモード</span>
 <button type="button" id="tabVideo" style="width:auto;padding:10px 18px">🎬 動画</button>
 <button type="button" id="tabImage" style="width:auto;padding:10px 18px">🖼 画像（Anima）</button>
</div>
<main class="grid">
 <!-- 01 INPUT + 04 SYSTEM (left column) -->
 <div class="colstack">
 <section class="panel">
  <div class="phead"><span class="pnum">01</span><span class="ptitle">入力素材</span><span class="pen">INPUT SOURCE</span></div>
  <label>モード<span class="en">MODE</span></label>
  <select id="mode">
   <option value="normal">通常</option>
   <option value="identity">🧑 人物強化</option>
   <option value="v2v">🎬 V2V動きトレース</option>
  </select>
  <div id="v2vBox" style="display:none">
   <label>動き元動画<span class="en">GUIDE VIDEO</span></label>
   <input id="guide" type="file" accept="video/*">
   <label>キャラ画像（最大8）<span class="en">CHARACTER REF</span></label>
   <input id="v2vRefs" type="file" accept="image/*" multiple><div id="v2vThumbs" class="thumbs"></div>
   <div id="charDescs"></div>
   <label style="font-weight:400"><input id="keepAudio" type="checkbox" checked> 元の音声を使う</label>
   <div class="note">置換相手を服・髪で指定にゃん。プロンプト空欄OK。</div>
  </div>
  <div class="frames">
   <div><label>INフレーム<span class="en">INPUT</span></label>
    <input id="img" type="file" accept="image/*"><img id="preview" class="preview"></div>
   <div><label>OUTフレーム<span class="en">OUTPUT</span></label>
    <input id="last" type="file" accept="image/*"><img id="previewLast" class="preview"></div>
  </div>
  <label>参照画像（最大8）<span class="en">REFERENCE ×8</span></label>
  <input id="refs" type="file" accept="image/*" multiple><div id="refThumbs" class="thumbs"></div>
  <div class="note" style="border:1px solid var(--line2);padding:11px 12px;background:rgba(0,229,255,.04)">
   通常＝IN→OUT／人物強化＝顔固定／V2V＝動き複製</div>
  <div class="note">参照1枚目＝人物、以降＝衣装・背景にゃん。</div>
 </section>

 <!-- 04 SYSTEM MONITOR (left-bottom) -->
 <section class="panel sysmon" id="sysmon">
  <div class="phead"><span class="pnum">04</span><span class="ptitle">システム</span><span class="pen">SYSTEM MONITOR</span></div>
  <div class="sysrow"><div class="syshead"><span class="sysname">GPU</span><span class="sysval sysdyn" id="gpuVal">—</span></div>
   <canvas class="sysgraph" id="gpuGraph" width="760" height="104"></canvas></div>
  <div class="sysrow"><div class="syshead"><span class="sysname">VRAM（GPU全体）</span><span class="sysval sysdyn" id="vramVal">—</span></div>
   <canvas class="sysgraph" id="vramGraph" width="760" height="104"></canvas></div>
  <div class="sysrow"><div class="syshead"><span class="sysname">CPU</span><span class="sysval sysdyn" id="cpuVal">—</span></div>
   <canvas class="sysgraph" id="cpuGraph" width="760" height="104"></canvas></div>
  <div class="sysrow"><div class="syshead"><span class="sysname">RAM</span><span class="sysval sysdyn" id="ramVal">—</span></div>
   <canvas class="sysgraph" id="ramGraph" width="760" height="104"></canvas></div>
  <div class="note">直近2分・2秒更新にゃん。</div>
  <label>使用GPU<span class="en">GPU DEVICE</span></label>
  <select id="gpuDevice"><option value="">自動（0番）</option></select>
  <div class="note" id="gpuNote">複数GPUでは生成に使う1枚を選べるにゃん。</div>
  <label>モデル<span class="en">MODELS</span></label>
  <div id="modelFiles" class="note">確認中…</div>
  <div style="margin-top:8px">
   <button id="modelDl" type="button" style="display:none">⬇ 不足モデルをダウンロード</button>
   <button id="modelDlCancel" type="button" style="display:none;margin-top:8px">キャンセル</button>
  </div>
  <div id="modelDlStatus" class="note"></div>
 </section>
 </div>

 <!-- 02 PROMPT -->
 <section class="panel violet">
  <div class="phead"><span class="pnum">02</span><span class="ptitle">プロンプト</span><span class="pen">PROMPT ENGINE</span></div>
  <label>簡単な指示（任意）<span class="en">IDEA → PROMPT</span></label>
  <textarea id="idea" placeholder="例：笑顔で手を振る。ゆっくり寄る"></textarea>
  <div id="dialogueBox">
   <div class="sbhead"><span class="dlgtitle">🎙 セリフ（任意）</span><span class="en">DIALOGUE</span></div>
   <div class="note" style="margin-top:6px">短いセリフが安定にゃん（3秒に1文）。音声は自動ON。</div>
   <div id="dlgLines"></div>
   <div class="sbtools"><button id="dlgAdd" type="button">＋ セリフ追加</button></div>
  </div>
  <div class="row convert">
   <div><label>変換モデル<span class="en">LOCAL LLM</span></label>
    <select id="model"><option value="">読み込み中…</option></select></div>
   <div><button id="expand" type="button">✨ プロンプトに変換</button></div>
  </div>
  <div id="expandStatus" class="note"></div>
  <label>プロンプト（編集OK）<span class="en">FINAL PROMPT</span></label>
  <textarea id="prompt" placeholder="Animate the IN frame: ..."></textarea>
  <label style="margin-bottom:0">音声<span class="en">AUDIO</span></label>
  <div class="row" style="margin-top:10px;align-items:center;min-height:24px">
   <label style="font-weight:400;margin:0"><input id="voiceAudio" type="checkbox" checked> 🎙 音声</label>
   <label style="font-weight:400;margin:0"><input id="sfxAudio" type="checkbox" checked> 🔊 効果音</label>
   <span class="note" style="margin:0;align-self:center">両方オフ＝無音にゃん</span>
  </div>
  <div class="row" style="margin-top:10px;align-items:center;min-height:24px">
   <label style="font-weight:700;margin:0"><input id="cinemaMode" type="checkbox"> 🎬 シネマモード</label>
   <span class="note" id="cinemaNote" style="margin:0">ONでカメラ指定</span>
  </div>
  <div class="row" style="margin-top:10px;align-items:center;min-height:24px">
   <label style="font-weight:700;margin:0"><input id="smoothDerope" type="checkbox"> 🌀 激しい動き補正（Smooth-Derope）</label>
   <span class="note" style="margin:0">2倍スロー→3ステップ再描画→復元。線の溶け対策・時間増</span>
  </div>
  <div id="cameraBox" style="display:none" aria-hidden="true">
   <div class="cameraShutter top" aria-hidden="true"></div>
   <div class="cameraShutter bottom" aria-hidden="true"></div>
   <div class="cameraScan" aria-hidden="true"></div>
   <div class="crtGlass" aria-hidden="true"></div>
   <div class="crtPhosphor" aria-hidden="true"></div>
   <div class="crtLine" aria-hidden="true"></div>
   <div class="cameraInner">
   <div class="camhead"><span class="camtitle">🎥 カメラ指定</span><span class="en" style="font:700 9px ui-monospace,Consolas,monospace;letter-spacing:.2em;color:var(--cyan)">CAMERA</span>
    <button id="cameraClear" type="button">クリア</button></div>
   <div class="note" id="cameraNote" style="margin-top:6px">指定は自動でプロンプトへ。秒・強さは任意にゃん。</div>
   <div id="cameraCats"></div>
   <div id="effectTiming"></div>
   <div id="cameraSummary"></div>
   </div>
  </div>
  <div class="row" style="margin-top:10px;align-items:center;min-height:24px">
   <label style="font-weight:700;margin:0"><input id="storyboardMode" type="checkbox"> 🎞 絵コンテモード</label>
   <span class="note" style="margin:0">画像＋説明→変換→生成にゃん</span>
  </div>
  <div id="storyboardBox" style="display:none">
   <div class="sbhead"><span class="sbtitle">🎞 絵コンテ</span><span class="note" style="margin:0">画像は任意（最大8）にゃん</span></div>
   <div id="sbCuts"></div>
   <div class="sbtools">
    <button id="sbAdd" type="button">＋ カット追加</button>
    <button id="sbPromptize" type="button">✨ プロンプトへ変換</button>
    <label style="font-weight:400;margin:0"><input id="sbUseOllama" type="checkbox" checked> Ollamaで整える</label>
   </div>
   <div id="sbStatus" class="note"></div>
  </div>
  <div id="projectBox">
   <div class="sbhead"><span class="sbtitle">💾 プロジェクト</span><span class="note" style="margin:0">設定・画像・結果を保存にゃん</span></div>
   <div class="projrow"><input id="projName" type="text" placeholder="プロジェクト名"><button id="projSave" type="button">💾 保存</button></div>
   <div class="projrow"><select id="projList"><option value="">プロジェクトを選択</option></select><button id="projLoad" type="button">📂 読込</button></div>
   <div class="sbtools">
    <button id="projReport" type="button">📄 レポート</button>
    <button id="projDelete" type="button">🗑 削除</button>
    <button id="projRefresh" type="button">↻ 一覧更新</button>
   </div>
   <div id="projStatus" class="note"></div>
  </div>
  <div id="loraBox" style="display:none">
   <div class="sbhead"><span class="sbtitle">🛠 マルチLoRA</span><span class="note" id="loraTarget" style="margin:0"></span></div>
   <div class="projrow"><select id="loraPreset"><option value="">プリセットを選択</option></select>
    <button id="loraPresetLoad" type="button">📂 読込</button></div>
   <div class="projrow"><input id="loraPresetName" type="text" placeholder="プリセット名">
    <button id="loraPresetSave" type="button">💾 保存</button></div>
   <div class="sbtools"><button id="loraPresetDelete" type="button">🗑 プリセット削除</button>
    <button id="loraAdd" type="button">＋ LoRAを追加</button>
    <button id="loraRefresh" type="button">↻ 一覧更新</button></div>
   <div id="loraRows"></div>
   <div id="loraStatus" class="note"></div>
  </div>
  <div class="row">
   <div><label>サイズ<span class="en">SIZE</span></label>
    <select id="size"><option>1024x576</option><option>1280x704</option><option>768x768</option><option>576x1024</option></select></div>
   <div><label>秒数<span class="en">SECONDS</span></label>
    <input id="seconds" type="number" min="1" max="30" step="0.5" value="5.2">
    <div id="framesNote"></div></div>
   <div><label>シード<span class="en">SEED</span></label>
    <input id="seed" type="number" value="42"></div>
  </div>
  <button id="go">▶ 生成する</button>
  <div class="flow">
   <div><span>STEP 1</span>日本語指示</div><div><span>STEP 2</span>変換・確認</div>
   <div><span>STEP 3</span>生成／キュー</div><div><span>STEP 4</span>プレビュー・DL</div>
  </div>
 </section>

 <!-- 03 OUTPUT -->
 <section class="panel pink output">
  <div class="phead"><span class="pnum">03</span><span class="ptitle">出力・キュー</span><span class="pen">OUTPUT / QUEUE</span></div>
  <label>実行キー<span class="en">ACCESS KEY</span></label>
  <input id="key" type="password" autocomplete="current-password" placeholder="実行キーを入れてにゃん">
  <div class="monitor"><div class="monitor-tag">OUTPUT MONITOR</div>
   <div class="monitor-body" id="monitorBody"><div id="monitorPlaceholder">▷<span>完成動画がここに出るにゃん</span></div><video id="monitorVideo" controls playsinline preload="metadata" style="display:none"></video><img id="monitorImg" class="outimg" style="display:none" alt=""></div>
   <div class="monitor-nav" id="monitorNav"></div>
   <div class="monitor-cap" id="monitorCap"></div>
   <div class="qcpanel" id="qcPanel"></div>
   <div class="extpanel" id="extendPanel">
    <div class="exthead"><b>🔗 延長</b><span class="en">EXTEND / LONG TAKE</span>
     <span id="extendBadge" class="extbadge"></span></div>
    <label class="extdrop" id="extendDrop">🎞 外部動画素材をここにドラッグ＆ドロップ（クリックで選択もOK）<br><span class="note">Telaで作っていない動画からでも続きを作れるにゃん（mp4 / webm / mov）</span>
     <input id="extendSourceFile" type="file" accept="video/mp4,video/webm,video/quicktime,.mkv,.m4v"></label>
    <div id="extendSourceStatus" class="note"></div>
    <label>OUTフレームに使う動画（サムネイルで選択）<span class="en">EXTEND SOURCE</span></label>
    <div id="extendThumbs" class="extthumbs"></div>
    <div id="extendSourceLabel" class="note"></div>
    <label class="extcheck"><input id="extendBranch" type="checkbox" checked><span>🌿 同じ元動画から分岐して延長（元動画を保持して何度も生成）</span></label>
    <label>LoRA強度（延長区間）<span class="en">LORA STRENGTH</span>
     <span style="display:flex;align-items:center;gap:10px">
      <input id="extendLoraStrength" type="range" min="0.4" max="1.0" step="0.05" value="0.9" style="flex:1">
      <b id="extendLoraStrengthVal">0.90</b></span>
     <span class="note">膨らみ・変形が強い時は0.6〜0.7へ下げるにゃん（既定0.9）</span></label>
    <label>次の動き（プロンプト・編集OK）<span class="en">NEXT PROMPT</span></label>
    <textarea id="extendPrompt" placeholder="例：ゆっくり振り返って、小さく手を振る"></textarea>
    <div class="extrow">
     <label>繰り返し<span class="en">REPEAT</span>
      <input id="extendRepeat" type="number" min="1" max="9" step="1" value="1"></label>
     <label>シード<span class="en">SEED</span>
      <select id="extendSeed"><option value="increment">区間ごとに+1</option>
      <option value="same">同じ</option><option value="random">ランダム</option></select></label>
     <label class="extcheck"><input id="extendAutoConcat" type="checkbox" checked><span>最後に1本へ結合</span></label>
    </div>
    <label class="extcheck"><input id="extendStoryboard" type="checkbox"><span>🎞 絵コンテのカットを区間プロンプトにする（セリフも区間へ入る）</span></label>
    <div class="note" style="margin:2px 0 6px">各カットのセリフ（話者・声の説明・開始秒）も対応する区間へ公式形式で入り、本文は改変されません。セリフ空欄のカットは喋りません。音声は自動でONになります。</div>
    <button id="extendGo" type="button" disabled>▶ 続きを生成</button>
    <div id="extendStatus" class="note">完成動画を選ぶと延長できるにゃん（合計10区間まで）。</div>
    <div id="chainTimeline"></div>
   </div></div>
  <div class="upbox">
   <h2>アップスケール</h2>
   <div class="note" style="margin-top:2px">Real-CUGANで高解像度化にゃん。</div>
   <label>ファイル<span class="en">SOURCE FILE</span></label>
   <input id="upFile" type="file" accept="video/*,image/*">
   <label>倍率<span class="en">SCALE</span></label>
   <select id="upScale">
    <option value="2">2x</option><option value="3">3x</option><option value="4">4x</option>
    <option value="fhd">FHD上限</option>
   </select>
   <button id="upGo" type="button">⬆ 実行</button>
  </div>
  <div id="queuePanel"><h2>キュー</h2><div id="queueList"></div></div>
  <div id="myJobs"><h2>投入したジョブ</h2><div id="myJobList"></div></div>
  <div class="note">目安：<b>1024×576・5秒で約2分20秒、8秒で約3分30秒、10秒で約4分50秒</b>（条件で変動）。進捗%は推定で、推定を超えたら「仕上げ中」と表示するにゃん。完了後はジョブカードとOUTPUT MONITORに所要時間が残るにゃん。キュー最大20件にゃん。</div>
 </section>
</main>
<main class="grid" id="animaPanel" style="display:none">
 <!-- 01 INPUT + 04 SYSTEM (left column, same as video mode) -->
 <div class="colstack">
 <section class="panel">
  <div class="phead"><span class="pnum">01</span><span class="ptitle">入力・モデル</span><span class="pen">INPUT / MODEL</span></div>
  <div id="animaStatus" class="note" style="margin-top:8px">モデル配置を確認中…</div>
  <details class="advanced" id="animaSetupBox">
   <summary>⚙ セットアップ／モデルDL</summary>
   <div class="note"><b>かんたんセットアップ</b>：ComfyUIやAnimaを持っていなくても、下のボタンで公式配布元から自動ダウンロードして生成できる状態まで用意するにゃん（既存のComfyUIがあればそれを使うにゃん）。ComfyUI（GPLv3、公式: https://github.com/Comfy-Org/ComfyUI ）もAnimaモデル（非商用ライセンス・生成画像は商用利用可、公式: https://huggingface.co/circlestone-labs/Anima ）もTelaには同梱されていないにゃん。必要な空き容量は約17GBにゃん。</div>
   <label style="display:flex;gap:8px;align-items:center;font-weight:400"><input id="animaSetupConsent" type="checkbox" style="width:auto"> 両ライセンスを確認して同意する</label>
   <button id="animaSetup" type="button" disabled>⚙ かんたんセットアップ</button>
   <div id="animaSetupStatus" class="note"></div>
   <div class="note">モデル一式（Turbo／Aesthetic／テキストエンコーダー／VAE、合計約9.8GB）は公式Hugging Faceから直接ダウンロードできるにゃん（配置済みファイルはスキップ）。</div>
   <label style="display:flex;gap:8px;align-items:center;font-weight:400"><input id="animaDlConsent" type="checkbox" style="width:auto"> ライセンスを確認して同意する</label>
   <button id="animaDl" type="button" disabled>⬇ モデル一式DL</button>
   <div id="animaDlStatus" class="note"></div>
  </details>
  <label>モデル<span class="en">MODEL</span></label>
  <select id="animaModel">
   <option value="turbo">Turbo（10step・CFG1・高速）</option>
   <option value="aesthetic">Aesthetic（30step・CFG4・淡い）</option>
   <option value="mid">中間マージ（16step・CFG2）</option>
   <option value="animagine">Animagine XL 4.0 Opt（NSFW特化・商用可・28step・CFG5）</option>
  </select>
  <div class="note">中間マージは単一ファイルがあれば8GB VRAMでも動くにゃん。無い場合は両モデル同時ロードでVRAM約9.3GB使うにゃん。
   <button type="button" id="animaMerge" style="width:auto;padding:6px 10px;margin-top:6px">中間マージ単一ファイルを作成</button></div>
  <label>参照画像（img2img・任意）<span class="en">REFERENCE IMAGE</span></label>
  <div id="animaRefDrop" class="note" style="border:1px dashed var(--line);border-radius:8px;padding:14px;text-align:center;cursor:pointer;margin-top:0">
   ここに画像をドラッグ＆ドロップ、またはクリックして選択するにゃん<br>
   <span>選択したサイズへ中央クロップで合わせて生成するにゃん。顔や衣装を寄せたい時に使うにゃん。</span>
   <img id="animaRefImg" alt="" style="display:none;max-width:220px;max-height:220px;margin:10px auto 0;border-radius:6px">
  </div>
  <input id="animaRefFile" type="file" accept="image/png,image/jpeg,image/webp" style="display:none">
  <label>参照の強さ（denoise）<span class="en">DENOISE</span></label>
  <input id="animaDenoise" type="range" min="0.3" max="0.9" step="0.05" value="0.55">
  <div class="note" style="margin-top:4px"><span id="animaDenoiseVal">0.55</span>（小さいほど参照画像に近く、大きいほどプロンプト優先で変わるにゃん）</div>
  <button id="animaRefClear" type="button" style="display:none;margin-top:8px">参照画像を削除</button>
  <div class="sbhead" style="margin-top:16px"><span class="sbtitle">🛠 LoRA（複数可）</span>
   <button type="button" id="animaLoraAdd" style="width:auto;padding:7px 10px">＋ LoRAを追加</button>
   <button type="button" id="animaLoraRefresh" style="width:auto;padding:7px 10px">↻ 一覧更新</button></div>
  <div id="animaLoraRows"></div>
 </section>
 <div id="animaSysmonSlot"></div>
 </div>

 <!-- 02 PROMPT -->
 <section class="panel violet">
  <div class="phead"><span class="pnum">02</span><span class="ptitle">プロンプト</span><span class="pen">PROMPT ENGINE</span></div>
  <label>日本語の説明<span class="en">IDEA → PROMPT</span></label>
  <textarea id="animaIdea" placeholder="例：午後の教室の窓際で本を持つ女性、柔らかい水彩風"></textarea>
  <div class="row convert">
   <div><label>安全タグ<span class="en">SAFETY</span></label>
    <select id="animaSafety"><option value="safe">safe</option><option value="sensitive">sensitive</option><option value="nsfw">nsfw</option><option value="explicit">explicit</option></select></div>
   <div><button id="animaExpand" type="button">✨ プロンプトに変換</button></div>
  </div>
  <div id="animaExpandStatus" class="note"></div>
  <label>プロンプト（編集OK）<span class="en">FINAL PROMPT</span></label>
  <textarea id="animaPrompt" placeholder="masterpiece, best quality, safe, 1girl, ..."></textarea>
  <label>ネガティブ<span class="en">NEGATIVE</span></label>
  <textarea id="animaNegative" style="min-height:48px">worst quality, low quality, harsh contrast, oversaturated, photorealistic, 3d, blurry, bad hands, extra fingers</textarea>
  <div class="row">
   <div><label>サイズ<span class="en">SIZE</span></label>
    <select id="animaSize">
     <option value="1536x864">1536×864（16:9）</option>
     <option value="1216x832">1216×832（約3:2）</option>
     <option value="1024x1024">1024×1024（1:1）</option>
     <option value="832x1216">832×1216（約2:3）</option>
     <option value="864x1536">864×1536（9:16）</option>
     <option value="custom">自由指定</option>
    </select></div>
   <div><label>ステップ<span class="en">STEPS</span></label><input id="animaSteps" type="number" min="1" max="60" value="10"></div>
   <div><label>CFG<span class="en">CFG</span></label><input id="animaCfg" type="number" min="0" max="12" step="0.5" value="1"></div>
  </div>
  <div class="row" id="animaCustomSize" style="display:none">
   <div><label>幅<span class="en">WIDTH</span></label><input id="animaW" type="number" min="256" max="2048" step="64" value="1216"></div>
   <div><label>高さ<span class="en">HEIGHT</span></label><input id="animaH" type="number" min="256" max="2048" step="64" value="832"></div>
   <div></div>
  </div>
  <div class="row">
   <div><label>シード（-1=ランダム）<span class="en">SEED</span></label><input id="animaSeed" type="number" value="-1"></div>
   <div></div><div></div>
  </div>
  <button id="animaGo" type="button">▶ 画像を生成する</button>
  <div class="anima-state" id="animaState"><span class="anima-dot"></span>
   <span><span id="animaStateText">生成できます</span>
   <span class="anima-sub" id="animaStateSub">日本語説明→変換→生成の順に進めるにゃん</span></span>
   <span class="anima-pct" id="animaPct"></span></div>
  <div class="barwrap" id="animaBarWrap" style="display:none"><div class="jbar" id="animaBar"></div></div>
  <div id="animaJobStatus" class="note"></div>
  <div class="flow">
   <div><span>STEP 1</span>入力・モデル</div><div><span>STEP 2</span>変換・確認</div>
   <div><span>STEP 3</span>生成</div><div><span>STEP 4</span>プレビュー・履歴</div>
  </div>
 </section>

 <!-- 03 OUTPUT -->
 <section class="panel pink output">
  <div class="phead"><span class="pnum">03</span><span class="ptitle">出力・履歴</span><span class="pen">OUTPUT / HISTORY</span></div>
  <div id="animaKeySlot"></div>
  <div class="monitor"><div class="monitor-tag">OUTPUT MONITOR</div>
   <div class="monitor-body" id="animaMonitorBody"><div id="animaPlaceholder">▷<span>完成画像がここに出るにゃん</span></div><img id="animaImg" class="outimg" style="display:none" alt=""></div>
   <div class="monitor-nav" id="animaMonitorNav"></div>
   <div class="monitor-cap" id="animaCap"></div></div>
  <div id="animaHistory"><h2>生成履歴</h2><div id="animaHistoryList"><div class="note">まだ履歴が無い（実行キーを入れると読み込む）にゃん</div></div></div>
  <div class="note">Anima: 生成画像は商用利用可、モデル自体は非商用ライセンスにゃん。公式: https://huggingface.co/circlestone-labs/Anima</div>
 </section>
</main>
<div class="foot"><span>TELA LOCAL ENGINE</span><span>WINDOWS PC // RTX RENDER NODE</span><span>DESIGN v70 SMOOTH-DEROPE + IMAGE UI VIDEO-LAYOUT + HISTORY + ANIMA IMG2IMG REFERENCE + COMFYUI AUTO-SETUP + ANIMA IMAGE MODE + TIMING DISPLAY + HONEST PROGRESS + FFMPEG AUTODISCOVER + PORT FALLBACK + MULTI-LORA ADVANCED + STORYBOARD SEGMENT DIALOGUE + EXTEND EXTERNAL SOURCE + REF ACCUMULATE + EXTEND ROW WRAP FIX + IDLE PCT CLEAR + EXTEND LONG-TAKE + IDENTITY INHERIT + SEAM QC + AUTO CONCAT + MODEL AUTO-DOWNLOAD + MULTI-GPU SELECT + QC ANIME SOFTEN + VRAM WHOLE-GPU LABEL + LIGHT PERCENT DARK + QC TUNE + AUDIO ROW SPACING + AUDIO ONE-LINE NOTES + DIALOGUE LABELS ABOVE + SHORT TEXT + MONITOR NAV + QC KEEP + PERCENT 60 + CYBER PERCENT + QC FEEDBACK REGENERATE + JOB DELETE ANYTIME + DIALOGUE + STORYBOARD DIALOGUE + SINGLE STATUS DISPLAY + STORYBOARD PROMPTIZE-ONLY + AUTO-QC + STORYBOARD + PROJECT REPORT + CUT FRAMING SEQUENCE + MULTI LIGHTING + CINEMA EXECUTION + OUTPUT MONITOR VIDEO + IN/OUT FRAME LABELS + BUSY GLOW ALL THEMES + ALL 95 MANNEQUIN + GIF + CRT CINEMA + EFFECTS + TIMING + JOB FOLD + RESTART CLEAR · VRAM FREE · NO BG LEAK · READABLE · I18N</span></div>
</div>
<script>
const $=id=>document.getElementById(id);

const isMioTheme=()=>document.body.dataset.theme==="mio";
const PLAIN_MAP=[
 ["生成中だにゃん","生成中です"],["プロンプト変換中だにゃん","プロンプト変換中です"],
 ["生成できるにゃん","空いています。生成できます"],
 ["状態が取れないにゃん","状態を取得できません"],
 ["実行キーを入れてにゃん","実行キーを入力してください"],
 ["日本語の指示を入れてにゃん","日本語の指示を入力してください"],
 ["プロンプトを入れてにゃん","プロンプトを入力してください"],
 ["1番目に動き元の動画を選んでにゃん","1番目に動き元の動画を選んでください"],
 ["2番目以降にキャラ画像を選んでにゃん","2番目以降にキャラ画像を選んでください"],
 ["キューに追加できるにゃん","キューに追加できます"],
 ["Ollamaが変換してるにゃん。キュー投入はできるにゃん","Ollamaが変換しています。キュー投入はできます"],
 ["Ollamaモデルが見つからないにゃん（変換時に自動起動を試すにゃん）","Ollamaモデルが見つかりません（変換時に自動起動を試します）"],
 ["モデル一覧の取得に失敗したにゃん（変換時に自動起動を試すにゃん）","モデル一覧の取得に失敗しました（変換時に自動起動を試します）"],
 ["初回はモデル読込で長めだにゃん","初回はモデル読込のため長めです"],
 ["押してにゃん🐾","押してください"],["押してにゃん","押してください"],
 ["キューに入れたにゃん🐾 前に","キューに入れました。前に"],
 ["件あるにゃん（待ち","件あります（待ち"],
 ["続けて次のジョブも投入できるにゃん","続けて次のジョブも投入できます"],
 ["生成を開始するにゃん🐾 生成中でも次のジョブをキューに投入できるにゃん","生成を開始します。生成中でも次のジョブをキューに投入できます"],
 ["動画を作るにゃん","動画を作ります"],["保存されるにゃん","保存されます"],
 ["書くにゃん","書いてください"],["減るにゃん","減ります"],["合わせるにゃん","合わせてください"],
 ["背景だにゃん","背景です"],["なるにゃん","なります"],["出るにゃん","表示されます"],["ここに出るにゃん","ここに表示されます"],
 ["切り替わるにゃん","切り替わります"],["表示中だにゃん","表示中です"],
 ["送らないにゃん","送りません"],["降りるにゃん","降ります"],["増えるにゃん","増えます"],
 ["実行されるにゃん","実行されます"],["開始するにゃん🐾","開始します"],["開始するにゃん","開始します"],
 ["実行キーが違うにゃん","実行キーが違います"],
 ["待ち行列に無いので取り消せないにゃん","待ち行列にないため取り消せません"],
 ["JSONが壊れてるにゃん","JSONが壊れています"],
 ["日本語の指示が要るにゃん","日本語の指示が必要です"],
 ["指示は4000字までだにゃん","指示は4000字までです"],
 ["プロンプトが要るにゃん","プロンプトが必要です"],
 ["V2Vは1番目に動き元の動画が要るにゃん","V2Vは1番目に動き元の動画が必要です"],
 ["V2Vは2番目以降にキャラ画像が1枚以上要るにゃん","V2Vは2番目以降にキャラ画像が1枚以上必要です"],
 ["キューがいっぱいだにゃん（最大","キューがいっぱいです（最大"],["少し待ってにゃん","少し待ってください"],
 ["Ollamaに接続できないにゃん。PCでOllamaを起動してから再試行してにゃん","Ollamaに接続できません。PCでOllamaを起動してから再試行してください"],
 ["Ollamaから空の返答だったにゃん。もう一度変換してにゃん","Ollamaから空の返答でした。もう一度変換してください"],
 ["人物固定文を補ったにゃん","人物固定文を補いました"],
 ["外部生成が終わったので開始するにゃん","外部生成が終わったので開始します"],
 ["ログ末尾を確認してにゃん","ログ末尾を確認してください"],
 ["生成中は動くにゃん","生成中は動きます"],
 ["完了した動画／画像をここへもコピーするにゃん（このブラウザに保存）","完了した動画／画像をここへもコピーします（このブラウザに保存）"],
 ["直近約2分の推移だにゃん（2秒ごと更新）。生成中はGPU／VRAMが跳ね上がるにゃん。","直近約2分の推移です（2秒ごと更新）。生成中はGPU／VRAMが跳ね上がります。"],
 ["Real-CUGAN（MIT・アニメ向け）で動画／画像を高解像度化するにゃん。完了ジョブカードの「⬆ アップスケール」からも同じ倍率で実行できるにゃん。",
  "Real-CUGAN（MIT・アニメ向け）で動画／画像を高解像度化します。完了ジョブカードの「⬆ アップスケール」からも同じ倍率で実行できます。"],
 ["アップスケールする動画／画像を選んでにゃん","アップスケールする動画／画像を選んでください"],
 ["アップスケールを開始するにゃん🐾","アップスケールを開始します"],
 ["保存先へコピーしたにゃん: ","保存先へコピーしました: "],
 ["アップスケール準備中","アップスケール準備中"],["フレーム抽出中","フレーム抽出中"],
 ["アップスケール中","アップスケール中"],["再エンコード中","再エンコード中"],
];
function plainify(t){let x=String(t??"");for(const[a,b]of PLAIN_MAP)x=x.split(a).join(b);
 return x.replace(/だにゃん/g,"です").replace(/にゃん🐾/g,"").replace(/にゃん/g,"").replace(/🐾/g,"");}

const LANGS_ALL=["ja","en","zh-CN","zh-TW","ko","es","fr","de","pt-BR","ru","ar","hi"];
function pickLang(v){if(!v)return null;v=String(v);
 if(LANGS_ALL.includes(v))return v;
 const low=v.toLowerCase();
 if(low.startsWith("zh-tw")||low.startsWith("zh-hk")||low.startsWith("zh-mo")||low.includes("hant"))return "zh-TW";
 if(low.startsWith("zh"))return "zh-CN";
 if(low.startsWith("pt"))return "pt-BR";
 const base=low.split("-")[0];return LANGS_ALL.includes(base)?base:null;}
let LANG=pickLang(new URLSearchParams(location.search).get("lang"))
 ||pickLang(localStorage.getItem("telaLang"))||pickLang(navigator.language)||"ja";
const EN_MAP=[
 ["詳細設定（マルチLoRA）","Advanced (multi-LoRA)"],["ONの間だけ生成画面にLoRAパネルが出るにゃん","LoRA panel shows only while ON"],
 ["🛠 マルチLoRA","🛠 Multi-LoRA"],["プリセットを選択","Select preset"],["プリセット名","Preset name"],
 ["🗑 プリセット削除","🗑 Delete preset"],["＋ LoRAを追加","＋ Add LoRA"],["ファイルを選択","Select file"],
 ["現在の対象: ","Current target: "],["（合わないLoRAはグレーアウト、不明は選択可）"," (incompatible LoRAs are greyed out; unknown stays selectable)"],
 ["のため現在のモードでは使えないにゃん"," — not usable in the current mode"],
 ["Ref2VA用","for Ref2VA"],["FL2VA用","for FL2VA"],["画像用","for images"],["他モデル用","for another model"],["不明","unknown"],["有効","Enabled"],
 ["保存されるにゃん","Saved in this browser"],["IN／OUT＋参照＋プロンプトで動画生成にゃん","IN/OUT + references + prompt = video"],["生成できるにゃん","Ready to generate"],["完成品もここへ保存にゃん","Finished files also saved here"],
 ["空欄＝ジョブ内のみ","Empty = job folder only"],["保存先を選択","Choose save folder"],["選択","Select"],
 ["通常","Normal"],["🧑 人物強化","🧑 Identity lock"],["🎬 V2V動きトレース","🎬 V2V motion trace"],
 ["動き元動画","Source video"],["キャラ画像（最大8）","Characters (max 8)"],["元の音声を使う","Keep source audio"],
 ["置換相手を服・髪で指定にゃん。プロンプト空欄OK。","Describe who to replace by outfit/hair. Prompt may be empty."],
 ["参照画像（最大8）","References (max 8)"],
 ["通常＝IN→OUT／人物強化＝顔固定／V2V＝動き複製","Normal = IN→OUT / Identity = face lock / V2V = motion copy"],
 ["参照1枚目＝人物、以降＝衣装・背景にゃん。","Ref #1 = person; rest = outfit/background."],
 ["直近2分・2秒更新にゃん。","Last 2 min, updates every 2 s."],
 ["簡単な指示（任意）","Idea (optional)"],["例：笑顔で手を振る。ゆっくり寄る","e.g. Waves with a smile. Slow push-in"],
 ["🎙 セリフ（任意）","🎙 Dialogue (optional)"],
 ["短いセリフが安定にゃん（3秒に1文）。音声は自動ON。","Short lines work best (1 per 3 s). Voice auto-ON."],
 ["変換モデル","Conversion model"],["プロンプト（編集OK）","Prompt (editable)"],
 ["🎙 音声","🎙 Voice"],["🔊 効果音","🔊 SFX"],["両方オフ＝無音にゃん","Both off = silent"],
 ["ONでカメラ指定","ON = camera options"],
 ["指定は自動でプロンプトへ。秒・強さは任意にゃん。","Choices go into the prompt. Timing/strength optional."],
 ["画像＋説明→変換→生成にゃん","Images + notes → convert → generate"],
 ["画像は任意（最大8）にゃん","Images optional (max 8)"],
 ["💾 プロジェクト","💾 Project"],["設定・画像・結果を保存にゃん","Save settings, images & results"],
 ["プロジェクト名","Project name"],["💾 保存","💾 Save"],["📂 読込","📂 Load"],["📄 レポート","📄 Report"],
 ["プロジェクトを選択","Select project"],["秒数","Seconds"],["実行キー","Access key"],
 ["完成動画がここに出るにゃん","Finished video appears here"],
 ["Real-CUGANで高解像度化にゃん。","Upscale with Real-CUGAN."],["ファイル","File"],["FHD上限","FHD max"],["⬆ 実行","⬆ Run"],
 ["目安：","Guide: "],["1024×576・5.2秒で約130秒","1024×576, 5.2 s ≈ 130 s"],["。キュー最大20件にゃん。",". Queue max 20."],
 ["🆕 最新 ▶","🆕 Latest ▶"],["◀ 前","◀ Prev"],["次 ▶","Next ▶"],["🛠 QCで再生成","🛠 QC regenerate"],
 ["セリフ","Line"],["開始秒","Start (s)"],["番目のキャラ説明"," character"],
 ["💬 セリフ（任意）","💬 Line (optional)"],["簡単な説明","Short note"],["例：young woman","e.g. young woman"],
 ["空欄=自動","blank = auto"],["空欄=開始","blank = start"],["効果の時間（空欄=全編）","Effect timing"],
 ["IN／OUT＋参照＋プロンプトで動画生成にゃん","IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video."],
 ["選んだテーマはこのブラウザに保存されるにゃん","Your theme is saved in this browser."],
 ["言語もこのブラウザに保存されるにゃん","Your language is saved in this browser."],
 ["みお（全体背景・生成中は動くにゃん）","Mio (full background, animates while generating)"],
 ["シンプルなサイバー（キャラなし）","Simple cyber (no character)"],["明るいシンプル","Bright & simple"],
 ["パステル系","Pastel"],["黒っぽいマット系","Matte black"],["このブラウザに保存されるにゃん","saved in this browser"],
 ["サイバー（キャラなし）","Cyber (no character)"],["パステル","Pastel"],["黒系","Noir"],["🐱 みお","🐱 Mio"],
 ["⚙ SETTINGS / テーマ","⚙ SETTINGS / Theme"],["🌐 LANGUAGE / 言語","🌐 LANGUAGE"],
 ["状態を確認中…","Checking status…"],["入力素材","Input"],["プロンプト","Prompt"],["出力・キュー","Output & Queue"],
 ["通常（IN／OUTフレーム＋参照画像）","Normal (IN/OUT frame + reference images)"],
 ["🧑 人物強化（参照画像の顔・髪・体型を強く固定）","🧑 Identity lock (strongly fix face, hair & body from references)"],
 ["🎬 V2V動きトレース（1番目=動き元動画、2番目以降=キャラ画像で置換）","🎬 V2V motion trace (1st = source video, rest = replacement characters)"],
 ["1番目：動き元の動画","1st: source motion video"],["2番目以降：キャラ画像（最大8枚）","2nd onward: character images (max 8)"],
 ["元動画の音声をそのまま使う","Keep the source video audio"],
 ["🎙 セリフ（日本語・任意）","🎙 Dialogue (Japanese, optional)"],
 ["話者・声・開始秒・セリフを入れると、公式形式でプロンプトの該当時間へそのまま入るにゃん。セリフはOllama変換で改変されず、音声は自動でONになるにゃん。短いセリフが安定するにゃん（目安：約3秒に1文）","Add speaker, voice, start time and line — it is inserted verbatim into the prompt at that time in the official format. Ollama never rewrites the line, and voice turns ON automatically. Short lines are most stable (guide: one line per ~3 s)."],
 ["＋ セリフ追加","+ Add line"],
 ["話者","Speaker"],
 ["声の説明","Voice description"],
 ["開始秒（任意）","Start (s, optional)"],
 ["日本語セリフ（複数行OK）","Japanese line (multi-line OK)"],
 ["例：young woman hero（英語推奨）","e.g. young woman hero (English recommended)"],
 ["例：a bright, energetic voice","e.g. a bright, energetic voice"],
 ["例：1.0（空欄=自動）","e.g. 1.0 (blank = auto)"],
 ["例：変身！","e.g. 変身！"],
 ["セリフ削除","Remove line"],
 ["セリフは最大12行だにゃん","Dialogue is limited to 12 lines."],
 ["カット開始からの秒（任意）","Seconds from cut start (optional)"],
 ["0（空欄=カット開始）","0 (blank = cut start)"],
 ["💬 このカットのセリフ（日本語・任意・複数行OK。例：行くぞ！）","💬 Dialogue in this cut (Japanese, optional, multi-line OK, e.g. 「行くぞ！」)"],
 ["秒数","Duration"],
 ["自動","Auto"],
 ["カット削除","Remove cut"],
 ["画像を外す","Remove image"],
 ["🎙 音声を入れる","🎙 Include voice"],["🔊 効果音を入れる","🔊 Include sound effects"],
 ["🎥 カメラ指定","🎥 Camera"],["クリア","Clear"],
 ["両方オフ＝無音。音声のみ／効果音のみも選べるにゃん。V2Vで片方オフの時は元音声をそのまま使わず、選んだ音だけ生成するにゃん。",
  "Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated."],
 ["音声","Audio"],
 ["キャラ説明欄に「元動画の誰と置き換えるか」を書くにゃん（例：","In each character description, write who in the source video they replace (e.g. "],
 ["）。左右だけより服・髪の説明を足すと取り違えが減るにゃん。プロンプト欄は空でもOK。秒数は元動画に合わせるにゃん。",
  "). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video."],
 ["INフレーム","IN frame"],["OUTフレーム","OUT frame"],["参照画像（最大8枚）","Reference images (max 8)"],
 ["通常＝IN→OUTの変化／参照で見た目を補助","Normal = IN→OUT change, references guide the look"],
 ["人物強化＝参照1枚目の顔・髪・体型を強く固定","Identity lock = strongly fix face, hair & body from reference #1"],
 ["V2V＝元動画の動き・カメラを別キャラへトレース","V2V = trace the source motion & camera onto other characters"],
 ["1枚目＝人物固定","#1 = identity lock"],["（顔・髪の長さ・体型を維持）、2枚目以降＝衣装／小物／背景だにゃん。IN→OUTフレームを入れると、その変化へ向かう動きになるにゃん。",
  " (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change."],
 ["日本語で簡単な指示（任意）","Simple idea (optional)"],
 ["例：メイド喫茶で笑顔で手を振って、最後にウインク。カメラはゆっくり寄る","e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in."],
 ["変換モデル（PCのOllama）","Conversion model (Ollama on this PC)"],["読み込み中…","Loading…"],
 ["✨ プロンプトに変換","✨ Convert to prompt"],
 ["✨ プロンプトへ変換","✨ Convert to prompt"],
 ["左に画像をドラッグ、右に簡単な説明とセリフ（空欄OK）。カット列をプロンプトへ変換して、通常の「▶ 生成する」で生成するにゃん","Drag images on the left; on the right write a short description and optional dialogue (may be empty). Convert the cuts to a prompt, then generate with “▶ Generate”."],
 ["簡単な説明（例：白いスタジオで女性モデルが瓶の横で微笑む）","Short description (e.g. a woman smiles beside a bottle in a white studio)"],
 ["💬 セリフ（任意・空欄OK。日本語で喋る。例：行くぞ！）","💬 Dialogue (optional, may be empty; spoken in Japanese, e.g. 「行くぞ！」)"],
 ["プロンプトへ変換中…","Converting to prompt…"],
 ["プロンプトへ変換しました（","Converted to prompt ("],
 ["プロンプトへ変換できませんでした: ","Could not convert to prompt: "],
 ["説明文・時間区間・シネマ指定からプロンプトへ変換","Converted to prompt from descriptions, time ranges and cinema choices"],
 ["Ollama変換に失敗したため、説明文から直接プロンプトへ変換しました: ","Ollama conversion failed, so converted directly from the descriptions: "],
 ["Ollama変換（","Ollama conversion ("],
 ["）+絵コンテ確定ブロック",") + fixed storyboard block"],
 ["プロンプト（変換結果がここに入る。手で直してもOK）","Prompt (conversion result lands here; edit freely)"],
 ["サイズ","Size"],["秒数（1〜30秒）","Duration (1–30 s)"],["シード","Seed"],
 ["▶ 生成する","▶ Generate"],["➕ キューに追加する","➕ Add to queue"],
 ["日本語指示","Idea"],["変換・確認","Convert & check"],["生成／キュー","Generate / queue"],["プレビュー・DL","Preview & download"],
 ["実行キー（変換にも生成にも使う）","Access key (for conversion & generation)"],
 ["実行キーを入れてにゃん","Enter the access key"],["実行キーを入力してください","Enter the access key"],
 ["完了した動画はここに出るにゃん","Finished videos appear here."],
 ["左右ボタンで前後の動画とQCを見られるにゃん","Click a job card to switch."],
 ["最新完成を表示中だにゃん","Showing the latest finished job."],
 ["◀ 前の動画","◀ Previous"],["次の動画 ▶","Next ▶"],
 ["🆕 新しい完成へ ▶","🆕 Jump to newest ▶"],
 ["新しい完成があるにゃん（QCは保持中）","A newer video finished (QC kept)"],
 ["選択したジョブを表示中だにゃん","Showing the selected job."],
 ["キュー","Queue"],["投入したジョブ","Your jobs"],
 ["過去のジョブを表示（","Show older jobs ("],["過去のジョブを折り畳む（","Hide older jobs ("],["件）",")"],
 ["過去ジョブは新しい5件だけ表示し、それより古い分は折り畳まれるにゃん。サーバーを再起動すると投入ジョブ（履歴・キュー）はクリアされるにゃん（保存先フォルダへコピー済みの完成ファイルは残るにゃん）。",
  "Only the 5 newest past jobs are shown; older ones are folded away. Restarting the server clears submitted jobs (history & queue); finished files already copied to the save folder remain."],
 ["変換はPCのOllama（ローカルLLM）で、外部には送らないにゃん。生成開始時にLLMはVRAMから自動で降りるにゃん。",
  "Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts."],
 ["目安：","Guide: "],["1024×576・約5.2秒で約130秒","1024×576, ~5.2 s ≈ 130 s"],["（実測）。秒数が長いほど時間も崩れリスクも増えるにゃん（15秒超は特に）。",
  " (measured). Longer durations take more time and risk more breakup (especially over 15 s)."],
 ["生成中でも「➕ キューに追加」で次のジョブを投入でき、順番に自動実行されるにゃん（待ち最大20件、待ちジョブは取り消し可）。ComfyUIや別のtelaが生成中の間は、順番が来ても終わるまで待ってから開始するにゃん🐾",
  "Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes."],
 ["生成中だにゃん","Generating"],["プロンプト変換中だにゃん","Converting prompt"],
 ["生成できるにゃん","Idle — ready to generate"],["状態が取れないにゃん","Status unavailable"],
 ["サーバーに届いてないかも","Cannot reach the server"],
 ["キュー待ち","queue "],["件"," jobs"],["経過","elapsed "],["秒"," s"],
 ["キューに追加できるにゃん","You can add jobs to the queue"],
 ["Ollamaが変換してるにゃん。キュー投入はできるにゃん","Ollama is converting. You can still queue jobs."],
 ["日本語の指示を入れてにゃん","Enter an idea first"],["プロンプトを入れてにゃん","Enter a prompt first"],
 ["1番目に動き元の動画を選んでにゃん","Choose the source video first"],
 ["2番目以降にキャラ画像を選んでにゃん","Choose at least one character image"],
 ["Ollamaモデルが見つからないにゃん（変換時に自動起動を試すにゃん）","No Ollama model found (auto-start will be tried on conversion)"],
 ["モデル一覧の取得に失敗したにゃん（変換時に自動起動を試すにゃん）","Could not list models (auto-start will be tried on conversion)"],
 ["変換中… ","Converting… "],["初回はモデル読込で長めだにゃん","first run takes longer to load the model"],
 ["変換完了（","Conversion done ("],["）。内容を確認して「▶ 生成する」を押してにゃん🐾"," ). Check it, then press “▶ Generate”."],
 ["変換エラー: ","Conversion error: "],["取り消しエラー: ","Cancel error: "],["投入エラー: ","Submit error: "],
 ["キューに入れたにゃん🐾 前に","Queued. "],["件あるにゃん（待ち"," job(s) ahead (position "],
 ["番目）。続けて次のジョブも投入できるにゃん", "). You can queue the next job right away."],
 ["生成を開始するにゃん🐾 生成中でも次のジョブをキューに投入できるにゃん","Generation started. You can queue more jobs while it runs."],
 ["実行中","Running"],["待ち","Waiting #"],["取り消し済み","Cancelled"],["取り消し","Cancel"],
 ["この待ちジョブを取り消す","Cancel this waiting job"],["🗑 生成中でも削除する","🗑 Delete even while generating"],["🗑 このジョブを削除","🗑 Delete this job"],["🗑 削除","🗑 Delete"],["完了","Done"],["エラー","Error"],
 ["⬇ 動画をダウンロード","⬇ Download video"],["ログ","Log"],["番目",""],
 ["フレーム（24fps）"," frames (24 fps)"],["番目のキャラ説明（元動画の誰と置き換えるか）"," character description (who they replace)"],
 ["例: the ","e.g. the "],
 ["このUI","this UI"],["別のtela","another tela"],
 ["開始待ち","Waiting to start"],["モデル読込完了・生成中","Model loaded · generating"],["デコード中","Decoding"],
 ["モデル読込中","Loading model"],["プロンプト解析中","Analyzing prompt"],["生成中","Generating"],
 ["外部生成待ち","Waiting for external generation"],["外部生成が終わるまで待機: ","Waiting for external generation: "],
 ["外部生成が終わったので開始するにゃん","External generation finished — starting now"],
 ["人物固定モード（Ref2VA・参照1枚目=人物）","Identity-lock mode (Ref2VA, reference #1 = person)"],
 ["人物固定文を補ったにゃん（顔・髪の長さ・体型）","Added identity-lock wording (face, hair length, body)"],
 ["Ollamaモデル解放: ","Ollama model unloaded: "],["tela render 開始","tela render started"],
 ["実行キーが違うにゃん","Wrong access key"],["実行キーが違う","Wrong access key"],
 ["ジョブが無い","Job not found"],["まだ完成してない","Not finished yet"],
 ["待ち行列に無いので取り消せないにゃん","Not in the queue, so it cannot be cancelled"],
 ["JSONが壊れてるにゃん","Broken JSON"],["日本語の指示が要るにゃん","An idea is required"],
 ["指示は4000字までだにゃん","Idea must be 4000 characters or less"],["プロンプトが要るにゃん","A prompt is required"],
 ["V2Vは1番目に動き元の動画が要るにゃん","V2V needs a source video first"],
 ["V2Vは2番目以降にキャラ画像が1枚以上要るにゃん","V2V needs at least one character image"],
 ["キューがいっぱいだにゃん（最大","Queue is full (max "],["少し待ってにゃん","please wait a bit"],
 ["Ollamaに接続できないにゃん。PCでOllamaを起動してから再試行してにゃん","Cannot connect to Ollama. Start Ollama on this PC and retry."],
 ["Ollamaから空の返答だったにゃん。もう一度変換してにゃん","Ollama returned an empty reply. Convert again."],
 ["がPCに無い。入っているもの: "," is not on this PC. Available: "],["モデル ","Model "],
 ["tela終了コード ","tela exit code "],["。ログ末尾を確認してにゃん",". Check the end of the log."],
 ["モード","Mode"],["設定","Settings"],
 ["💾 SAVE FOLDER / 保存先","💾 SAVE FOLDER"],["クリア","Clear"],
 ["例：D:\\tela\\outputs（空欄ならジョブフォルダのみ）","e.g. D:\\tela\\outputs (empty = job folder only)"],
 ["完了した動画／画像をここへもコピーするにゃん（このブラウザに保存）","Finished videos/images are also copied here (saved in this browser)"],
 ["システム","System"],["VRAM（GPU全体）","VRAM (whole GPU)"],
 ["使用GPU","GPU device"],["自動（0番）","Auto (device 0)"],
 ["複数GPUでは生成に使う1枚を選べるにゃん。","With multiple GPUs, pick the one used for generation."],
 ["モデル","Models"],["確認中…","Checking…"],
 ["⬇ 不足モデルをダウンロード","⬇ Download missing models"],
 ["モデルは全部揃ってるにゃん","All models are ready"],
 ["不足","Missing"],["ダウンロード中","Downloading"],
 ["ダウンロード失敗: ","Download failed: "],
 ["ダウンロード完了にゃん🐾","Download complete"],
 ["FL2VA本体（通常/IN・OUT）","FL2VA main (normal / IN·OUT)"],
 ["Ref2VA本体（人物強化/V2V）","Ref2VA main (identity / V2V)"],
 ["テキストエンコーダー Qwen3-VL 32B","Text encoder Qwen3-VL 32B"],
 ["映像VAE","Video VAE"],["音声VAE","Audio VAE"],
 ["FL2V Turbo LoRA（8step）","FL2V Turbo LoRA (8-step)"],
 ["Ref2V Turbo LoRA（4step）","Ref2V Turbo LoRA (4-step)"],["直近約2分の推移だにゃん（2秒ごと更新）。生成中はGPU／VRAMが跳ね上がるにゃん。",
  "Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating."],
 ["アップスケール","Upscale"],["動画／画像ファイル","Video / image file"],["倍率","Scale"],
 ["FHD上限（長辺1920に合わせる）","Fit FHD (long edge 1920)"],
 ["⬆ アップスケールする","⬆ Upscale"],["⬆ アップスケール","⬆ Upscale"],
 ["Real-CUGAN（MIT・アニメ向け）で動画／画像を高解像度化するにゃん。完了ジョブカードの「⬆ アップスケール」からも同じ倍率で実行できるにゃん。",
  "Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale."],
 ["アップスケールする動画／画像を選んでにゃん","Choose a video/image to upscale"],
 ["アップスケールを開始するにゃん🐾","Upscale started"],
 ["アップスケール準備中","Preparing upscale"],["フレーム抽出中","Extracting frames"],
 ["アップスケール中","Upscaling"],["再エンコード中","Re-encoding"],
 ["保存先へコピーしたにゃん: ","Copied to save folder: "],
 ["保存先コピー失敗（ジョブ自体は完了）: ","Save-folder copy failed (job itself done): "],
 ["Real-CUGANがPCに無い。D:\\tela\\tools\\realcugan を確認してにゃん","Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan"],
 ["アップスケール元の完了ジョブが無い","Source finished job not found"],
 ["アップスケールは動画か画像ファイルだにゃん","Upscale source must be a video or image file"],
 ["ファイルは200MBまで","File must be 200 MB or less"],
 ["保存先フォルダのパスが不正だにゃん","Invalid save-folder path"],
 ["保存先は D:\\tela\\outputs のような絶対パスで指定してにゃん","Save folder must be an absolute path like D:\\tela\\outputs"],
 ["保存先に .. は使えないにゃん","Save folder cannot contain .."],
 ["空き・生成できる","Idle — ready"],["生成中","Generating"],["変換中","Converting"],
 ["⬇ 画像をダウンロード","⬇ Download image"],
 ["📁 選択","📁 Browse"],["保存先フォルダを選択","Choose save folder"],
 ["⬆ 上へ","⬆ Up"],["💽 ドライブ","💽 Drives"],["キャンセル","Cancel"],
 ["このフォルダを選択","Select this folder"],["フォルダがありません","No folders"],
 ["フォルダを開けないにゃん","Cannot open folder"],
 ["🛠 QCで再生成","🛠 Regenerate with QC fixes"],["修正方向","Fix direction"],
 ["新しいシード","New seed"],["同じシード","Same seed"],["シード","Seed"],
 ["投入中…","Queueing…"],["再生成エラー: ","Regeneration error: "],
 ["修正方向の指摘はないにゃん（再生成は不要だにゃん）","No fixable issues found (no need to regenerate)"],
 ["顔・手の動きを小さくゆっくりに","Smaller, slower face/hand movement"],
 ["シャープで輪郭くっきり","Sharper focus, crisper edges"],
 ["文字・ロゴなしを強化","Stronger no-text / no-logo"],
 ["黒フレームなし・明るく","No black frames, brighter"],
 ["明るさを上げる","Raise brightness"],
 ["止まらず動き続ける","Keep moving, no freeze"],
 ["急変・カットなしで滑らかに","Smooth, no sudden changes or cuts"],
 ["音声をしっかり入れる","Make sure audio is included"],
 ["QC指摘で再生成をキューに入れたにゃん🐾 修正方向: ","Queued a QC-fix regeneration. Fixes: "],
 ["▶ 続きを生成","▶ Generate continuation"],
 ["🎞 外部動画素材をここにドラッグ＆ドロップ（クリックで選択もOK）","🎞 Drag & drop an external video here (or click to select)"],
 ["Telaで作っていない動画からでも続きを作れるにゃん（mp4 / webm / mov）","Continue even from a video not made with Tela (mp4 / webm / mov)"],
 ["🔗 延長","🔗 Extend"],
 ["次の動き（プロンプト・編集OK）","Next movement (prompt, editable)"],
 ["例：ゆっくり振り返って、小さく手を振る","e.g. Slowly turn back and wave a little"],
 ["繰り返し","Repeat"],
 ["区間ごとに+1","+1 per segment"],
 ["最後に1本へ結合","Join into one video at the end"],
 ["🎞 絵コンテのカットを区間プロンプトにする（セリフも区間へ入る）","🎞 Use storyboard cuts as segment prompts (dialogue included per segment)"],
 ["各カットのセリフ（話者・声の説明・開始秒）も対応する区間へ公式形式で入り、本文は改変されません。セリフ空欄のカットは喋りません。音声は自動でONになります。","Each cut's dialogue (speaker, voice, start second) is inserted into its segment in the official format, unaltered. Cuts with no dialogue stay silent. Voice audio turns on automatically."],
 ["完成動画を選ぶと延長できるにゃん（合計10区間まで）。","Select a finished video to extend it (up to 10 segments total)."],
 
 
 ["人物強化を引き継ぎました","Identity lock carried over"],
 ["設定を引き継ぎました","Settings carried over"],
 ["ここだけ作り直す","Retake this segment"],
 ["外す","Remove"],
 ["1本に結合して書き出す","Join into one and export"],
 ["継ぎ目","Seam"],
 ["作り直し推奨","Retake recommended"],
 ["延長をキューに入れたにゃん","Queued the continuation"],
 ["区間","Segment"],
 ["表示","Show"],
];
const TRANS={"zh-CN":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","IN/OUT帧+参考图+提示词——这台 Windows PC 上的 tela (MiniMax H3) 为你生成视频。"],["Your theme is saved in this browser.","主题已保存在此浏览器中。"],["Your language is saved in this browser.","语言已保存在此浏览器中。"],["Mio (full background, animates while generating)","Mio（全背景，生成时动画）"],["Simple cyber (no character)","简约赛博（无角色）"],["Bright & simple","明亮简约"],["Pastel","粉彩"],["Matte black","哑光黑"],["saved in this browser","已保存在此浏览器中"],["Cyber (no character)","赛博（无角色）"],["Noir","黑色"],["⚙ SETTINGS / Theme","⚙ 设置 / 主题"],["🌐 LANGUAGE","🌐 语言"],["Checking status…","正在检查状态…"],["Input","输入素材"],["Prompt","提示词"],["Output & Queue","输出与队列"],["Normal (IN/OUT frame + reference images)","普通（IN/OUT帧+参考图）"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 人物固定（强力固定参考图的脸、头发和体型）"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V 动作追踪（第1个=源视频，其余=替换角色）"],["1st: source motion video","第1个：源动作视频"],["2nd onward: character images (max 8)","第2个起：角色图片（最多8张）"],["Keep the source video audio","保留源视频音频"],["In each character description, write who in the source video they replace (e.g. ","在每个角色说明中写明要替换源视频中的谁（例如 "],["IN frame","IN帧"],["OUT frame","OUT帧"],["Reference images (max 8)","参考图片（最多8张）"],["Normal = IN→OUT change, references guide the look","普通 = IN→OUT变化，参考图辅助外观"],["Identity lock = strongly fix face, hair & body from reference #1","人物固定 = 强力固定参考图 #1 的脸、头发和体型"],["V2V = trace the source motion & camera onto other characters","V2V = 将源动作与镜头追踪到其他角色"],["#1 = identity lock","#1 = 人物固定"],["Simple idea (optional)","简单想法（可选）"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","例如：她在女仆咖啡馆微笑挥手，最后眨眼。镜头缓慢推近。"],["Conversion model (Ollama on this PC)","转换模型（此 PC 上的 Ollama）"],["Loading…","加载中…"],["✨ Convert to prompt","✨ 转换为提示词"],["Prompt (conversion result lands here; edit freely)","提示词（转换结果在此，可自由编辑）"],["Size","尺寸"],["Duration (1–30 s)","时长（1–30 秒）"],["Seed","种子"],["▶ Generate","▶ 生成"],["➕ Add to queue","➕ 加入队列"],["Idea","想法"],["Convert & check","转换与检查"],["Generate / queue","生成 / 队列"],["Preview & download","预览与下载"],["Access key (for conversion & generation)","访问密钥（用于转换与生成）"],["Enter the access key","输入访问密钥"],["Finished videos appear in the job cards below with","完成的视频会出现在下方任务卡中，包含"],["preview + download.","预览 + 下载。"],["Queue","队列"],["Your jobs","你的任务"],["Guide: ","参考："],["1024×576, ~5.2 s ≈ 130 s","1024×576，约5.2秒 ≈ 130秒"],["Generating","生成中"],["Converting prompt","正在转换提示词"],["Idle — ready to generate","空闲 — 可以生成"],["Status unavailable","状态不可用"],["Cannot reach the server","无法连接服务器"],["queue ","队列 "],[" jobs"," 个任务"],["elapsed ","已用 "],[" s"," 秒"],["You can add jobs to the queue","可以把任务加入队列"],["Ollama is converting. You can still queue jobs.","Ollama 正在转换。仍可加入队列。"],["Enter an idea first","先输入想法"],["Enter a prompt first","先输入提示词"],["Choose the source video first","先选择源视频"],["Choose at least one character image","至少选择一张角色图片"],["No Ollama model found (auto-start will be tried on conversion)","未找到 Ollama 模型（转换时会尝试自动启动）"],["Could not list models (auto-start will be tried on conversion)","无法列出模型（转换时会尝试自动启动）"],["Converting… ","转换中… "],["first run takes longer to load the model","首次运行加载模型需要更久"],["Conversion done (","转换完成（"],[" ). Check it, then press “▶ Generate”."," ）。检查后按“▶ 生成”。"],["Conversion error: ","转换错误： "],["Cancel error: ","取消错误： "],["Submit error: ","提交错误： "],["Queued. ","已加入队列。"],[" job(s) ahead (position "," 个任务在前面（位置 "],["Generation started. You can queue more jobs while it runs.","生成已开始。运行中可继续加入队列。"],["Running","运行中"],["Waiting #","等待 #"],["Cancelled","已取消"],["Cancel","取消"],["Cancel this waiting job","取消此等待任务"],["Done","完成"],["Error","错误"],["⬇ Download video","⬇ 下载视频"],["Log","日志"],[" frames (24 fps)"," 帧（24 fps）"],[" character description (who they replace)"," 号角色说明（要替换谁）"],["e.g. the ","例如 the "],["this UI","此 UI"],["another tela","另一个 tela"],["Waiting to start","等待开始"],["Model loaded · generating","模型已加载 · 生成中"],["Decoding","解码中"],["Loading model","加载模型中"],["Analyzing prompt","分析提示词中"],["Waiting for external generation","等待外部生成"],["Waiting for external generation: ","等待外部生成： "],["External generation finished — starting now","外部生成完成 — 现在开始"],["Identity-lock mode (Ref2VA, reference #1 = person)","人物固定模式（Ref2VA，参考图 #1 = 人物）"],["Added identity-lock wording (face, hair length, body)","已添加人物固定描述（脸、发长、体型）"],["Ollama model unloaded: ","Ollama 模型已卸载： "],["tela render started","tela render 已开始"],["Wrong access key","访问密钥错误"],["Job not found","未找到任务"],["Not finished yet","尚未完成"],["Not in the queue, so it cannot be cancelled","不在队列中，无法取消"],["Broken JSON","JSON 损坏"],["An idea is required","需要输入想法"],["Idea must be 4000 characters or less","想法不能超过 4000 字"],["A prompt is required","需要提示词"],["V2V needs a source video first","V2V 需要先提供源视频"],["V2V needs at least one character image","V2V 至少需要一张角色图片"],["Queue is full (max ","队列已满（最大 "],["please wait a bit","请稍等"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","无法连接 Ollama。请在此 PC 启动 Ollama 后重试。"],["Ollama returned an empty reply. Convert again.","Ollama 返回为空。请重新转换。"],[" is not on this PC. Available: "," 不在此 PC 上。可用： "],["Model ","模型 "],["tela exit code ","tela 退出码 "],[". Check the end of the log.","。请查看日志末尾。"],["Mode","模式"],["Settings","设置"],["💾 SAVE FOLDER","💾 保存文件夹"],["Clear","清除"],["e.g. D:\\tela\\outputs (empty = job folder only)","例如 D:\\\\tela\\\\outputs（空 = 仅任务文件夹）"],["Finished videos/images are also copied here (saved in this browser)","完成的视频/图片也会复制到这里（保存在此浏览器）"],["System","系统"],["Upscale","放大"],["Video / image file","视频 / 图片文件"],["Scale","倍率"],["Fit FHD (long edge 1920)","适配 FHD（长边 1920）"],["⬆ Upscale","⬆ 放大"],["Choose a video/image to upscale","选择要放大的视频/图片"],["Upscale started","放大已开始"],["Preparing upscale","准备放大中"],["Extracting frames","提取帧中"],["Upscaling","放大中"],["Re-encoding","重新编码中"],["Copied to save folder: ","已复制到保存文件夹： "],["Save-folder copy failed (job itself done): ","保存文件夹复制失败（任务本身已完成）： "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","此 PC 上没有 Real-CUGAN。请检查 D:\\\\tela\\\\tools\\\\realcugan"],["Source finished job not found","未找到源完成任务"],["Upscale source must be a video or image file","放大源必须是视频或图片文件"],["File must be 200 MB or less","文件不能超过 200 MB"],["Invalid save-folder path","保存文件夹路径无效"],["Save folder must be an absolute path like D:\\tela\\outputs","保存文件夹必须是 D:\\\\tela\\\\outputs 这样的绝对路径"],["Save folder cannot contain ..","保存文件夹不能包含 .."],["Idle — ready","空闲 — 就绪"],["Converting","转换中"],["⬇ Download image","⬇ 下载图片"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.","）。在左右之外加上服装/发型细节可减少混淆。提示词可留空。时长跟随源视频。"],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change.","（保留脸、发长和体型）；第2张起 = 服装/道具/背景。放入IN→OUT帧后，动作会朝该变化前进。"],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","转换在此 PC 的 Ollama（本地 LLM）上运行，不会发送到外部。生成开始时 LLM 会从 VRAM 卸载。"],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s).","（实测）。时长越长，耗时和崩坏风险越高（尤其超过15秒）。"],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","生成中也可点“➕ 加入队列”投入下一个任务，按顺序自动执行（最多等待20个，可取消）。ComfyUI 或另一个 tela 忙时，你的任务会等它结束。"],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","最近约2分钟（每2秒更新）。生成时 GPU/VRAM 会飙升。"],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","用 Real-CUGAN（MIT、动漫优化）放大视频/图片。完成任务卡上的“⬆ 放大”以相同倍率运行。"],["▶ Generate continuation","▶ 生成续集"],["🔗 Extend","🔗 延长"],["Next movement (prompt, editable)","下一个动作（提示词，可编辑）"],["e.g. Slowly turn back and wave a little","例如：慢慢回头，轻轻挥手"],["Repeat","重复"],["+1 per segment","每段 +1"],["Join into one video at the end","最后合并为一个视频"],["🎞 Use storyboard cuts as segment prompts","🎞 用分镜镜头作为段落提示词"],["Select a finished video to extend it (up to 10 segments total).","选择已完成的视频即可延长（总计最多10段）。"],["Identity lock carried over","已继承人物固定"],["Settings carried over","已继承设置"],["Retake this segment","只重做这一段"],["Remove","移除"],["Join into one and export","合并为一个并导出"],["Seam","接缝"],["Retake recommended","建议重做"],["Queued the continuation","续集已加入队列"],["Segment","段"],["Show","显示"]],"zh-TW":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","IN/OUT幀+參考圖+提示詞——這台 Windows PC 上的 tela (MiniMax H3) 為你生成影片。"],["Your theme is saved in this browser.","主題已儲存在此瀏覽器中。"],["Your language is saved in this browser.","語言已儲存在此瀏覽器中。"],["Mio (full background, animates while generating)","Mio（全背景，生成時動畫）"],["Simple cyber (no character)","簡約賽博（無角色）"],["Bright & simple","明亮簡約"],["Pastel","粉彩"],["Matte black","霧面黑"],["saved in this browser","已儲存在此瀏覽器中"],["Cyber (no character)","賽博（無角色）"],["Noir","黑色"],["⚙ SETTINGS / Theme","⚙ 設定 / 主題"],["🌐 LANGUAGE","🌐 語言"],["Checking status…","正在檢查狀態…"],["Input","輸入素材"],["Prompt","提示詞"],["Output & Queue","輸出與佇列"],["Normal (IN/OUT frame + reference images)","普通（IN/OUT幀+參考圖）"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 人物固定（強力固定參考圖的臉、頭髮和體型）"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V 動作追蹤（第1個=來源影片，其餘=替換角色）"],["1st: source motion video","第1個：來源動作影片"],["2nd onward: character images (max 8)","第2個起：角色圖片（最多8張）"],["Keep the source video audio","保留來源影片音訊"],["In each character description, write who in the source video they replace (e.g. ","在每個角色說明中寫明要替換來源影片中的誰（例如 "],["IN frame","IN幀"],["OUT frame","OUT幀"],["Reference images (max 8)","參考圖片（最多8張）"],["Normal = IN→OUT change, references guide the look","普通 = IN→OUT變化，參考圖輔助外觀"],["Identity lock = strongly fix face, hair & body from reference #1","人物固定 = 強力固定參考圖 #1 的臉、頭髮和體型"],["V2V = trace the source motion & camera onto other characters","V2V = 將來源動作與鏡頭追蹤到其他角色"],["#1 = identity lock","#1 = 人物固定"],["Simple idea (optional)","簡單想法（可選）"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","例如：她在女僕咖啡館微笑揮手，最後眨眼。鏡頭緩慢推近。"],["Conversion model (Ollama on this PC)","轉換模型（此 PC 上的 Ollama）"],["Loading…","載入中…"],["✨ Convert to prompt","✨ 轉換為提示詞"],["Prompt (conversion result lands here; edit freely)","提示詞（轉換結果在此，可自由編輯）"],["Size","尺寸"],["Duration (1–30 s)","時長（1–30 秒）"],["Seed","種子"],["▶ Generate","▶ 生成"],["➕ Add to queue","➕ 加入佇列"],["Idea","想法"],["Convert & check","轉換與檢查"],["Generate / queue","生成 / 佇列"],["Preview & download","預覽與下載"],["Access key (for conversion & generation)","存取金鑰（用於轉換與生成）"],["Enter the access key","輸入存取金鑰"],["Finished videos appear in the job cards below with","完成的影片會出現在下方任務卡中，包含"],["preview + download.","預覽 + 下載。"],["Queue","佇列"],["Your jobs","你的任務"],["Guide: ","參考："],["1024×576, ~5.2 s ≈ 130 s","1024×576，約5.2秒 ≈ 130秒"],["Generating","生成中"],["Converting prompt","正在轉換提示詞"],["Idle — ready to generate","閒置 — 可以生成"],["Status unavailable","狀態無法取得"],["Cannot reach the server","無法連接伺服器"],["queue ","佇列 "],[" jobs"," 個任務"],["elapsed ","已用 "],[" s"," 秒"],["You can add jobs to the queue","可以把任務加入佇列"],["Ollama is converting. You can still queue jobs.","Ollama 正在轉換。仍可加入佇列。"],["Enter an idea first","先輸入想法"],["Enter a prompt first","先輸入提示詞"],["Choose the source video first","先選擇來源影片"],["Choose at least one character image","至少選擇一張角色圖片"],["No Ollama model found (auto-start will be tried on conversion)","未找到 Ollama 模型（轉換時會嘗試自動啟動）"],["Could not list models (auto-start will be tried on conversion)","無法列出模型（轉換時會嘗試自動啟動）"],["Converting… ","轉換中… "],["first run takes longer to load the model","首次執行載入模型需要更久"],["Conversion done (","轉換完成（"],[" ). Check it, then press “▶ Generate”."," ）。檢查後按「▶ 生成」。"],["Conversion error: ","轉換錯誤： "],["Cancel error: ","取消錯誤： "],["Submit error: ","提交錯誤： "],["Queued. ","已加入佇列。"],[" job(s) ahead (position "," 個任務在前面（位置 "],["Generation started. You can queue more jobs while it runs.","生成已開始。執行中可繼續加入佇列。"],["Running","執行中"],["Waiting #","等待 #"],["Cancelled","已取消"],["Cancel","取消"],["Cancel this waiting job","取消此等待任務"],["Done","完成"],["Error","錯誤"],["⬇ Download video","⬇ 下載影片"],["Log","日誌"],[" frames (24 fps)"," 幀（24 fps）"],[" character description (who they replace)"," 號角色說明（要替換誰）"],["e.g. the ","例如 the "],["this UI","此 UI"],["another tela","另一個 tela"],["Waiting to start","等待開始"],["Model loaded · generating","模型已載入 · 生成中"],["Decoding","解碼中"],["Loading model","載入模型中"],["Analyzing prompt","分析提示詞中"],["Waiting for external generation","等待外部生成"],["Waiting for external generation: ","等待外部生成： "],["External generation finished — starting now","外部生成完成 — 現在開始"],["Identity-lock mode (Ref2VA, reference #1 = person)","人物固定模式（Ref2VA，參考圖 #1 = 人物）"],["Added identity-lock wording (face, hair length, body)","已新增人物固定描述（臉、髮長、體型）"],["Ollama model unloaded: ","Ollama 模型已卸載： "],["tela render started","tela render 已開始"],["Wrong access key","存取金鑰錯誤"],["Job not found","未找到任務"],["Not finished yet","尚未完成"],["Not in the queue, so it cannot be cancelled","不在佇列中，無法取消"],["Broken JSON","JSON 損壞"],["An idea is required","需要輸入想法"],["Idea must be 4000 characters or less","想法不能超過 4000 字"],["A prompt is required","需要提示詞"],["V2V needs a source video first","V2V 需要先提供來源影片"],["V2V needs at least one character image","V2V 至少需要一張角色圖片"],["Queue is full (max ","佇列已滿（最大 "],["please wait a bit","請稍等"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","無法連接 Ollama。請在此 PC 啟動 Ollama 後重試。"],["Ollama returned an empty reply. Convert again.","Ollama 回傳為空。請重新轉換。"],[" is not on this PC. Available: "," 不在此 PC 上。可用： "],["Model ","模型 "],["tela exit code ","tela 結束碼 "],[". Check the end of the log.","。請查看日誌末尾。"],["Mode","模式"],["Settings","設定"],["💾 SAVE FOLDER","💾 儲存資料夾"],["Clear","清除"],["e.g. D:\\tela\\outputs (empty = job folder only)","例如 D:\\\\tela\\\\outputs（空 = 僅任務資料夾）"],["Finished videos/images are also copied here (saved in this browser)","完成的影片/圖片也會複製到這裡（儲存在此瀏覽器）"],["System","系統"],["Upscale","放大"],["Video / image file","影片 / 圖片檔案"],["Scale","倍率"],["Fit FHD (long edge 1920)","符合 FHD（長邊 1920）"],["⬆ Upscale","⬆ 放大"],["Choose a video/image to upscale","選擇要放大的影片/圖片"],["Upscale started","放大已開始"],["Preparing upscale","準備放大中"],["Extracting frames","擷取幀中"],["Upscaling","放大中"],["Re-encoding","重新編碼中"],["Copied to save folder: ","已複製到儲存資料夾： "],["Save-folder copy failed (job itself done): ","儲存資料夾複製失敗（任務本身已完成）： "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","此 PC 上沒有 Real-CUGAN。請檢查 D:\\\\tela\\\\tools\\\\realcugan"],["Source finished job not found","未找到來源完成任務"],["Upscale source must be a video or image file","放大來源必須是影片或圖片檔案"],["File must be 200 MB or less","檔案不能超過 200 MB"],["Invalid save-folder path","儲存資料夾路徑無效"],["Save folder must be an absolute path like D:\\tela\\outputs","儲存資料夾必須是 D:\\\\tela\\\\outputs 這樣的絕對路徑"],["Save folder cannot contain ..","儲存資料夾不能包含 .."],["Idle — ready","閒置 — 就緒"],["Converting","轉換中"],["⬇ Download image","⬇ 下載圖片"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.","）。在左右之外加上服裝/髮型細節可減少混淆。提示詞可留空。時長跟隨來源影片。"],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change.","（保留臉、髮長和體型）；第2張起 = 服裝/道具/背景。放入IN→OUT幀後，動作會朝該變化前進。"],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","轉換在此 PC 的 Ollama（本地 LLM）上執行，不會傳送到外部。生成開始時 LLM 會從 VRAM 卸載。"],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s).","（實測）。時長越長，耗時和崩壞風險越高（尤其超過15秒）。"],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","生成中也可點「➕ 加入佇列」投入下一個任務，按順序自動執行（最多等待20個，可取消）。ComfyUI 或另一個 tela 忙時，你的任務會等它結束。"],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","最近約2分鐘（每2秒更新）。生成時 GPU/VRAM 會飆升。"],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","用 Real-CUGAN（MIT、動畫最佳化）放大影片/圖片。完成任務卡上的「⬆ 放大」以相同倍率執行。"],["▶ Generate continuation","▶ 生成續集"],["🔗 Extend","🔗 延長"],["Next movement (prompt, editable)","下一個動作（提示詞，可編輯）"],["e.g. Slowly turn back and wave a little","例如：慢慢回頭，輕輕揮手"],["Repeat","重複"],["+1 per segment","每段 +1"],["Join into one video at the end","最後合併為一個影片"],["🎞 Use storyboard cuts as segment prompts","🎞 用分鏡鏡頭作為段落提示詞"],["Select a finished video to extend it (up to 10 segments total).","選擇已完成的影片即可延長（總計最多10段）。"],["Identity lock carried over","已繼承人物固定"],["Settings carried over","已繼承設定"],["Retake this segment","只重做這一段"],["Remove","移除"],["Join into one and export","合併為一個並匯出"],["Seam","接縫"],["Retake recommended","建議重做"],["Queued the continuation","續集已加入佇列"],["Segment","段"],["Show","顯示"]],"ko":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","IN/OUT 프레임 + 참조 이미지 + 프롬프트 — 이 Windows PC의 tela(MiniMax H3)가 영상을 생성합니다."],["Your theme is saved in this browser.","테마가 이 브라우저에 저장되었습니다."],["Your language is saved in this browser.","언어가 이 브라우저에 저장되었습니다."],["Mio (full background, animates while generating)","Mio(전체 배경, 생성 중 애니메이션)"],["Simple cyber (no character)","심플 사이버(캐릭터 없음)"],["Bright & simple","밝고 심플"],["Pastel","파스텔"],["Matte black","무광 블랙"],["saved in this browser","이 브라우저에 저장됨"],["Cyber (no character)","사이버(캐릭터 없음)"],["Noir","누아르"],["⚙ SETTINGS / Theme","⚙ 설정 / 테마"],["🌐 LANGUAGE","🌐 언어"],["Checking status…","상태 확인 중…"],["Input","입력 소재"],["Prompt","프롬프트"],["Output & Queue","출력 및 대기열"],["Normal (IN/OUT frame + reference images)","일반(IN/OUT 프레임 + 참조 이미지)"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 인물 고정(참조 이미지의 얼굴·머리·체형을 강하게 고정)"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V 모션 트레이스(1번째=원본 영상, 나머지=교체 캐릭터)"],["1st: source motion video","1번째: 원본 모션 영상"],["2nd onward: character images (max 8)","2번째부터: 캐릭터 이미지(최대 8장)"],["Keep the source video audio","원본 영상 오디오 유지"],["In each character description, write who in the source video they replace (e.g. ","각 캐릭터 설명에 원본 영상의 누구를 교체할지 쓰세요(예: "],["IN frame","IN 프레임"],["OUT frame","OUT 프레임"],["Reference images (max 8)","참조 이미지(최대 8장)"],["Normal = IN→OUT change, references guide the look","일반 = IN→OUT 변화, 참조로 외형 보조"],["Identity lock = strongly fix face, hair & body from reference #1","인물 고정 = 참조 #1의 얼굴·머리·체형 강하게 고정"],["V2V = trace the source motion & camera onto other characters","V2V = 원본 모션과 카메라를 다른 캐릭터로 트레이스"],["#1 = identity lock","#1 = 인물 고정"],["Simple idea (optional)","간단한 아이디어(선택)"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","예: 메이드 카페에서 미소로 손을 흔들고 마지막에 윙크. 카메라 천천히 줌인."],["Conversion model (Ollama on this PC)","변환 모델(이 PC의 Ollama)"],["Loading…","로딩 중…"],["✨ Convert to prompt","✨ 프롬프트로 변환"],["Prompt (conversion result lands here; edit freely)","프롬프트(변환 결과가 여기에 표시, 자유 편집)"],["Size","크기"],["Duration (1–30 s)","길이(1–30초)"],["Seed","시드"],["▶ Generate","▶ 생성"],["➕ Add to queue","➕ 대기열에 추가"],["Idea","아이디어"],["Convert & check","변환 및 확인"],["Generate / queue","생성 / 대기열"],["Preview & download","미리보기 및 다운로드"],["Access key (for conversion & generation)","액세스 키(변환 및 생성용)"],["Enter the access key","액세스 키 입력"],["Finished videos appear in the job cards below with","완료된 영상은 아래 작업 카드에"],["preview + download.","미리보기 + 다운로드로 표시됩니다."],["Queue","대기열"],["Your jobs","내 작업"],["Guide: ","참고: "],["1024×576, ~5.2 s ≈ 130 s","1024×576, 약 5.2초 ≈ 130초"],["Generating","생성 중"],["Converting prompt","프롬프트 변환 중"],["Idle — ready to generate","대기 중 — 생성 가능"],["Status unavailable","상태를 가져올 수 없음"],["Cannot reach the server","서버에 연결할 수 없음"],["queue ","대기열 "],[" jobs","개 작업"],["elapsed ","경과 "],[" s","초"],["You can add jobs to the queue","작업을 대기열에 추가할 수 있습니다"],["Ollama is converting. You can still queue jobs.","Ollama가 변환 중입니다. 대기열 추가는 가능합니다."],["Enter an idea first","먼저 아이디어를 입력하세요"],["Enter a prompt first","먼저 프롬프트를 입력하세요"],["Choose the source video first","먼저 원본 영상을 선택하세요"],["Choose at least one character image","캐릭터 이미지를 최소 1장 선택하세요"],["No Ollama model found (auto-start will be tried on conversion)","Ollama 모델을 찾을 수 없음(변환 시 자동 시작 시도)"],["Could not list models (auto-start will be tried on conversion)","모델 목록을 가져올 수 없음(변환 시 자동 시작 시도)"],["Converting… ","변환 중… "],["first run takes longer to load the model","첫 실행은 모델 로딩으로 더 오래 걸립니다"],["Conversion done (","변환 완료("],[" ). Check it, then press “▶ Generate”."," ). 확인 후 “▶ 생성”을 누르세요."],["Conversion error: ","변환 오류: "],["Cancel error: ","취소 오류: "],["Submit error: ","제출 오류: "],["Queued. ","대기열에 추가했습니다. "],[" job(s) ahead (position ","개 작업이 앞에 있습니다(위치 "],["Generation started. You can queue more jobs while it runs.","생성이 시작되었습니다. 실행 중에도 대기열에 추가할 수 있습니다."],["Running","실행 중"],["Waiting #","대기 #"],["Cancelled","취소됨"],["Cancel","취소"],["Cancel this waiting job","이 대기 작업 취소"],["Done","완료"],["Error","오류"],["⬇ Download video","⬇ 영상 다운로드"],["Log","로그"],[" frames (24 fps)"," 프레임(24 fps)"],[" character description (who they replace)","번 캐릭터 설명(누구를 교체하는지)"],["e.g. the ","예: the "],["this UI","이 UI"],["another tela","다른 tela"],["Waiting to start","시작 대기"],["Model loaded · generating","모델 로딩 완료 · 생성 중"],["Decoding","디코딩 중"],["Loading model","모델 로딩 중"],["Analyzing prompt","프롬프트 분석 중"],["Waiting for external generation","외부 생성 대기"],["Waiting for external generation: ","외부 생성 대기: "],["External generation finished — starting now","외부 생성 완료 — 지금 시작"],["Identity-lock mode (Ref2VA, reference #1 = person)","인물 고정 모드(Ref2VA, 참조 #1 = 인물)"],["Added identity-lock wording (face, hair length, body)","인물 고정 문구 추가됨(얼굴·머리 길이·체형)"],["Ollama model unloaded: ","Ollama 모델 언로드: "],["tela render started","tela render 시작"],["Wrong access key","액세스 키가 틀렸습니다"],["Job not found","작업을 찾을 수 없음"],["Not finished yet","아직 완료되지 않음"],["Not in the queue, so it cannot be cancelled","대기열에 없어 취소할 수 없음"],["Broken JSON","JSON이 손상됨"],["An idea is required","아이디어가 필요합니다"],["Idea must be 4000 characters or less","아이디어는 4000자 이하여야 합니다"],["A prompt is required","프롬프트가 필요합니다"],["V2V needs a source video first","V2V에는 먼저 원본 영상이 필요합니다"],["V2V needs at least one character image","V2V에는 캐릭터 이미지가 최소 1장 필요합니다"],["Queue is full (max ","대기열이 가득 찼습니다(최대 "],["please wait a bit","잠시 기다려 주세요"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","Ollama에 연결할 수 없습니다. 이 PC에서 Ollama를 시작하고 다시 시도하세요."],["Ollama returned an empty reply. Convert again.","Ollama가 빈 응답을 반환했습니다. 다시 변환하세요."],[" is not on this PC. Available: "," 이(가) 이 PC에 없습니다. 사용 가능: "],["Model ","모델 "],["tela exit code ","tela 종료 코드 "],[". Check the end of the log.",". 로그 끝을 확인하세요."],["Mode","모드"],["Settings","설정"],["💾 SAVE FOLDER","💾 저장 폴더"],["Clear","지우기"],["e.g. D:\\tela\\outputs (empty = job folder only)","예: D:\\\\tela\\\\outputs(비어 있으면 작업 폴더만)"],["Finished videos/images are also copied here (saved in this browser)","완료된 영상/이미지도 여기에 복사됩니다(이 브라우저에 저장)"],["System","시스템"],["Upscale","업스케일"],["Video / image file","영상 / 이미지 파일"],["Scale","배율"],["Fit FHD (long edge 1920)","FHD 맞춤(긴 변 1920)"],["⬆ Upscale","⬆ 업스케일"],["Choose a video/image to upscale","업스케일할 영상/이미지 선택"],["Upscale started","업스케일 시작"],["Preparing upscale","업스케일 준비 중"],["Extracting frames","프레임 추출 중"],["Upscaling","업스케일 중"],["Re-encoding","재인코딩 중"],["Copied to save folder: ","저장 폴더에 복사됨: "],["Save-folder copy failed (job itself done): ","저장 폴더 복사 실패(작업 자체는 완료): "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","이 PC에 Real-CUGAN이 없습니다. D:\\\\tela\\\\tools\\\\realcugan 확인"],["Source finished job not found","원본 완료 작업을 찾을 수 없음"],["Upscale source must be a video or image file","업스케일 원본은 영상 또는 이미지 파일이어야 합니다"],["File must be 200 MB or less","파일은 200MB 이하여야 합니다"],["Invalid save-folder path","저장 폴더 경로가 잘못됨"],["Save folder must be an absolute path like D:\\tela\\outputs","저장 폴더는 D:\\\\tela\\\\outputs 같은 절대 경로여야 합니다"],["Save folder cannot contain ..","저장 폴더에 ..를 사용할 수 없음"],["Idle — ready","대기 중 — 준비 완료"],["Converting","변환 중"],["⬇ Download image","⬇ 이미지 다운로드"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.",") 왼쪽/오른쪽 외에 옷·머리 설명을 더하면 혼동이 줄어듭니다. 프롬프트는 비워도 됩니다. 길이는 원본 영상을 따릅니다."],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change."," (얼굴·머리 길이·체형 유지), 2번째부터 = 의상/소품/배경. IN→OUT 프레임을 넣으면 그 변화 방향으로 움직입니다."],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","변환은 이 PC의 Ollama(로컬 LLM)에서 실행되며 외부로 보내지 않습니다. 생성 시작 시 LLM은 VRAM에서 내려갑니다."],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s)."," (실측). 길이가 길수록 시간과 붕괴 위험이 커집니다(특히 15초 초과)."],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","생성 중에도 “➕ 대기열에 추가”로 다음 작업을 넣을 수 있고 순서대로 자동 실행됩니다(최대 대기 20개, 취소 가능). ComfyUI나 다른 tela가 바쁘면 끝날 때까지 기다립니다."],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","최근 약 2분(2초마다 업데이트). 생성 중 GPU/VRAM이 치솟습니다."],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","Real-CUGAN(MIT, 애니메이션 특화)으로 영상/이미지를 업스케일합니다. 완료 작업 카드의 “⬆ 업스케일”도 같은 배율로 실행됩니다."],["▶ Generate continuation","▶ 이어서 생성"],["🔗 Extend","🔗 연장"],["Next movement (prompt, editable)","다음 움직임 (프롬프트, 편집 가능)"],["e.g. Slowly turn back and wave a little","예: 천천히 뒤돌아 작게 손 흔들기"],["Repeat","반복"],["+1 per segment","구간마다 +1"],["Join into one video at the end","마지막에 하나로 합치기"],["🎞 Use storyboard cuts as segment prompts","🎞 스토리보드 컷을 구간 프롬프트로 사용"],["Select a finished video to extend it (up to 10 segments total).","완성된 영상을 선택하면 연장할 수 있습니다 (최대 10구간)."],["Identity lock carried over","인물 고정 상속됨"],["Settings carried over","설정 상속됨"],["Retake this segment","이 구간만 다시 만들기"],["Remove","제외"],["Join into one and export","하나로 합쳐 내보내기"],["Seam","이음새"],["Retake recommended","다시 만들기 권장"],["Queued the continuation","이어서 생성을 큐에 넣음"],["Segment","구간"],["Show","표시"]],"es":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","Fotogramas IN/OUT + imágenes de referencia + un prompt: tela (MiniMax H3) en este PC con Windows genera tu video."],["Your theme is saved in this browser.","Tu tema se guarda en este navegador."],["Your language is saved in this browser.","Tu idioma se guarda en este navegador."],["Mio (full background, animates while generating)","Mio (fondo completo, se anima al generar)"],["Simple cyber (no character)","Ciber simple (sin personaje)"],["Bright & simple","Claro y simple"],["Matte black","Negro mate"],["saved in this browser","guardado en este navegador"],["Cyber (no character)","Ciber (sin personaje)"],["⚙ SETTINGS / Theme","⚙ AJUSTES / Tema"],["🌐 LANGUAGE","🌐 IDIOMA"],["Checking status…","Comprobando estado…"],["Input","Entrada"],["Output & Queue","Salida y cola"],["Normal (IN/OUT frame + reference images)","Normal (fotograma IN/OUT + referencias)"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 Bloqueo de identidad (fija rostro, pelo y cuerpo desde las referencias)"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V trazo de movimiento (1.º = video origen, resto = personajes)"],["1st: source motion video","1.º: video de movimiento origen"],["2nd onward: character images (max 8)","Desde el 2.º: imágenes de personaje (máx. 8)"],["Keep the source video audio","Mantener el audio del video origen"],["In each character description, write who in the source video they replace (e.g. ","En cada descripción escribe a quién del video origen reemplaza (ej. "],["IN frame","Fotograma IN"],["OUT frame","Fotograma OUT"],["Reference images (max 8)","Imágenes de referencia (máx. 8)"],["Normal = IN→OUT change, references guide the look","Normal = cambio IN→OUT, referencias guían el aspecto"],["Identity lock = strongly fix face, hair & body from reference #1","Identidad = fija rostro, pelo y cuerpo de la referencia n.º 1"],["V2V = trace the source motion & camera onto other characters","V2V = traza el movimiento y la cámara a otros personajes"],["#1 = identity lock","N.º 1 = bloqueo de identidad"],["Simple idea (optional)","Idea simple (opcional)"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","Ej.: Saluda sonriendo en un maid café y guiña al final. Cámara se acerca despacio."],["Conversion model (Ollama on this PC)","Modelo de conversión (Ollama en este PC)"],["Loading…","Cargando…"],["✨ Convert to prompt","✨ Convertir a prompt"],["Prompt (conversion result lands here; edit freely)","Prompt (el resultado aparece aquí; edítalo libremente)"],["Size","Tamaño"],["Duration (1–30 s)","Duración (1–30 s)"],["Seed","Semilla"],["▶ Generate","▶ Generar"],["➕ Add to queue","➕ Añadir a la cola"],["Convert & check","Convertir y revisar"],["Generate / queue","Generar / cola"],["Preview & download","Vista previa y descarga"],["Access key (for conversion & generation)","Clave de acceso (conversión y generación)"],["Enter the access key","Introduce la clave de acceso"],["Finished videos appear in the job cards below with","Los videos terminados aparecen en las tarjetas de abajo con"],["preview + download.","vista previa + descarga."],["Queue","Cola"],["Your jobs","Tus trabajos"],["Guide: ","Guía: "],["1024×576, ~5.2 s ≈ 130 s","1024×576, ~5,2 s ≈ 130 s"],["Generating","Generando"],["Converting prompt","Convirtiendo prompt"],["Idle — ready to generate","Libre: listo para generar"],["Status unavailable","Estado no disponible"],["Cannot reach the server","No se puede contactar el servidor"],["queue ","cola "],[" jobs"," trabajos"],["elapsed ","transcurrido "],["You can add jobs to the queue","Puedes añadir trabajos a la cola"],["Ollama is converting. You can still queue jobs.","Ollama está convirtiendo. Aún puedes encolar."],["Enter an idea first","Introduce primero una idea"],["Enter a prompt first","Introduce primero un prompt"],["Choose the source video first","Elige primero el video origen"],["Choose at least one character image","Elige al menos una imagen de personaje"],["No Ollama model found (auto-start will be tried on conversion)","No se encontró modelo Ollama (se intentará iniciar al convertir)"],["Could not list models (auto-start will be tried on conversion)","No se pudieron listar modelos (se intentará iniciar al convertir)"],["Converting… ","Convirtiendo… "],["first run takes longer to load the model","la primera vez tarda más en cargar el modelo"],["Conversion done (","Conversión lista ("],[" ). Check it, then press “▶ Generate”."," ). Revísala y pulsa «▶ Generar»."],["Conversion error: ","Error de conversión: "],["Cancel error: ","Error al cancelar: "],["Submit error: ","Error al enviar: "],["Queued. ","En cola. "],[" job(s) ahead (position "," trabajo(s) delante (posición "],["Generation started. You can queue more jobs while it runs.","Generación iniciada. Puedes encolar más mientras corre."],["Running","En ejecución"],["Waiting #","Esperando n.º "],["Cancelled","Cancelado"],["Cancel","Cancelar"],["Cancel this waiting job","Cancelar este trabajo en espera"],["Done","Listo"],["⬇ Download video","⬇ Descargar video"],["Log","Registro"],[" frames (24 fps)"," fotogramas (24 fps)"],[" character description (who they replace)"," descripción del personaje (a quién reemplaza)"],["e.g. the ","ej. the "],["this UI","esta UI"],["another tela","otro tela"],["Waiting to start","Esperando para empezar"],["Model loaded · generating","Modelo cargado · generando"],["Decoding","Decodificando"],["Loading model","Cargando modelo"],["Analyzing prompt","Analizando prompt"],["Waiting for external generation","Esperando generación externa"],["Waiting for external generation: ","Esperando generación externa: "],["External generation finished — starting now","Generación externa terminada: empezando"],["Identity-lock mode (Ref2VA, reference #1 = person)","Modo identidad (Ref2VA, referencia n.º 1 = persona)"],["Added identity-lock wording (face, hair length, body)","Texto de identidad añadido (rostro, largo de pelo, cuerpo)"],["Ollama model unloaded: ","Modelo Ollama descargado: "],["tela render started","tela render iniciado"],["Wrong access key","Clave de acceso incorrecta"],["Job not found","Trabajo no encontrado"],["Not finished yet","Aún no terminado"],["Not in the queue, so it cannot be cancelled","No está en la cola, no se puede cancelar"],["Broken JSON","JSON dañado"],["An idea is required","Se requiere una idea"],["Idea must be 4000 characters or less","La idea debe tener 4000 caracteres o menos"],["A prompt is required","Se requiere un prompt"],["V2V needs a source video first","V2V necesita primero un video origen"],["V2V needs at least one character image","V2V necesita al menos una imagen de personaje"],["Queue is full (max ","Cola llena (máx. "],["please wait a bit","espera un poco"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","No se puede conectar a Ollama. Inícialo en este PC y reintenta."],["Ollama returned an empty reply. Convert again.","Ollama devolvió una respuesta vacía. Convierte de nuevo."],[" is not on this PC. Available: "," no está en este PC. Disponible: "],["Model ","Modelo "],["tela exit code ","código de salida de tela "],[". Check the end of the log.",". Revisa el final del registro."],["Mode","Modo"],["Settings","Ajustes"],["💾 SAVE FOLDER","💾 CARPETA DE GUARDADO"],["Clear","Borrar"],["e.g. D:\\tela\\outputs (empty = job folder only)","ej. D:\\\\tela\\\\outputs (vacío = solo carpeta del trabajo)"],["Finished videos/images are also copied here (saved in this browser)","Los videos/imágenes terminados también se copian aquí (guardado en este navegador)"],["System","Sistema"],["Upscale","Ampliar"],["Video / image file","Archivo de video / imagen"],["Scale","Escala"],["Fit FHD (long edge 1920)","Ajustar FHD (lado largo 1920)"],["⬆ Upscale","⬆ Ampliar"],["Choose a video/image to upscale","Elige un video/imagen para ampliar"],["Upscale started","Ampliación iniciada"],["Preparing upscale","Preparando ampliación"],["Extracting frames","Extrayendo fotogramas"],["Upscaling","Ampliando"],["Re-encoding","Recodificando"],["Copied to save folder: ","Copiado a la carpeta de guardado: "],["Save-folder copy failed (job itself done): ","Falló la copia a la carpeta (el trabajo sí terminó): "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","Real-CUGAN no está en este PC. Revisa D:\\\\tela\\\\tools\\\\realcugan"],["Source finished job not found","Trabajo origen terminado no encontrado"],["Upscale source must be a video or image file","El origen debe ser video o imagen"],["File must be 200 MB or less","El archivo debe ser de 200 MB o menos"],["Invalid save-folder path","Ruta de carpeta no válida"],["Save folder must be an absolute path like D:\\tela\\outputs","La carpeta debe ser una ruta absoluta como D:\\\\tela\\\\outputs"],["Save folder cannot contain ..","La carpeta no puede contener .."],["Idle — ready","Libre: listo"],["Converting","Convirtiendo"],["⬇ Download image","⬇ Descargar imagen"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.",") Añadir ropa/pelo además de izquierda/derecha reduce confusiones. El prompt puede quedar vacío. La duración sigue al video origen."],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change."," (rostro, largo de pelo y cuerpo se mantienen); desde la 2.ª = ropa / objetos / fondo. Con fotogramas IN→OUT, el movimiento va hacia ese cambio."],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","La conversión corre en Ollama (LLM local) en este PC: nada sale fuera. El LLM se descarga de la VRAM al empezar la generación."],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s)."," (medido). Duraciones más largas tardan más y arriesgan más rotura (sobre todo más de 15 s)."],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","Incluso generando, añade el siguiente trabajo con «➕ Añadir a la cola»: corren en orden automáticamente (máx. 20 en espera, cancelables). Si ComfyUI u otro tela está ocupado, tu trabajo espera."],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","Últimos ~2 minutos (actualiza cada 2 s). GPU/VRAM se disparan al generar."],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","Amplía video/imágenes con Real-CUGAN (MIT, para anime). El botón «⬆ Ampliar» de una tarjeta terminada usa la misma escala."],["▶ Generate continuation","▶ Generar continuación"],["🔗 Extend","🔗 Extender"],["Next movement (prompt, editable)","Siguiente movimiento (prompt editable)"],["e.g. Slowly turn back and wave a little","p. ej. Girarse despacio y saludar un poco"],["Repeat","Repetir"],["+1 per segment","+1 por segmento"],["Join into one video at the end","Unir en un solo video al final"],["🎞 Use storyboard cuts as segment prompts","🎞 Usar cortes del storyboard como prompts"],["Select a finished video to extend it (up to 10 segments total).","Selecciona un video terminado para extenderlo (máx. 10 segmentos)."],["Identity lock carried over","Identidad heredada"],["Settings carried over","Ajustes heredados"],["Retake this segment","Rehacer este segmento"],["Remove","Quitar"],["Join into one and export","Unir en uno y exportar"],["Seam","Unión"],["Retake recommended","Se recomienda rehacer"],["Queued the continuation","Continuación en cola"],["Segment","Segmento"],["Show","Mostrar"]],"fr":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","Images IN/OUT + images de référence + un prompt : tela (MiniMax H3) sur ce PC Windows génère votre vidéo."],["Your theme is saved in this browser.","Votre thème est enregistré dans ce navigateur."],["Your language is saved in this browser.","Votre langue est enregistrée dans ce navigateur."],["Mio (full background, animates while generating)","Mio (fond complet, animée pendant la génération)"],["Simple cyber (no character)","Cyber simple (sans personnage)"],["Bright & simple","Clair et simple"],["Matte black","Noir mat"],["saved in this browser","enregistré dans ce navigateur"],["Cyber (no character)","Cyber (sans personnage)"],["⚙ SETTINGS / Theme","⚙ RÉGLAGES / Thème"],["🌐 LANGUAGE","🌐 LANGUE"],["Checking status…","Vérification de l’état…"],["Input","Entrée"],["Output & Queue","Sortie et file"],["Normal (IN/OUT frame + reference images)","Normal (image IN/OUT + références)"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 Verrouillage d’identité (fixe visage, cheveux et corps depuis les références)"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V traçage de mouvement (1er = vidéo source, suite = personnages)"],["1st: source motion video","1er : vidéo de mouvement source"],["2nd onward: character images (max 8)","À partir du 2e : images de personnage (max 8)"],["Keep the source video audio","Conserver l’audio de la vidéo source"],["In each character description, write who in the source video they replace (e.g. ","Dans chaque description, écrivez qui dans la vidéo source il remplace (ex. "],["IN frame","Image IN"],["OUT frame","Image OUT"],["Reference images (max 8)","Images de référence (max 8)"],["Normal = IN→OUT change, references guide the look","Normal = changement IN→OUT, les références guident l’apparence"],["Identity lock = strongly fix face, hair & body from reference #1","Identité = fixe visage, cheveux et corps de la référence n°1"],["V2V = trace the source motion & camera onto other characters","V2V = trace le mouvement et la caméra sur d’autres personnages"],["#1 = identity lock","N°1 = verrouillage d’identité"],["Simple idea (optional)","Idée simple (optionnel)"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","Ex. : Elle salue en souriant dans un maid café et cligne de l’œil à la fin. Caméra qui avance lentement."],["Conversion model (Ollama on this PC)","Modèle de conversion (Ollama sur ce PC)"],["Loading…","Chargement…"],["✨ Convert to prompt","✨ Convertir en prompt"],["Prompt (conversion result lands here; edit freely)","Prompt (le résultat arrive ici ; modifiez librement)"],["Size","Taille"],["Duration (1–30 s)","Durée (1–30 s)"],["Seed","Graine"],["▶ Generate","▶ Générer"],["➕ Add to queue","➕ Ajouter à la file"],["Idea","Idée"],["Convert & check","Convertir et vérifier"],["Generate / queue","Générer / file"],["Preview & download","Aperçu et téléchargement"],["Access key (for conversion & generation)","Clé d’accès (conversion et génération)"],["Enter the access key","Entrez la clé d’accès"],["Finished videos appear in the job cards below with","Les vidéos terminées apparaissent dans les cartes ci-dessous avec"],["preview + download.","aperçu + téléchargement."],["Queue","File"],["Your jobs","Vos tâches"],["Guide: ","Repère : "],["1024×576, ~5.2 s ≈ 130 s","1024×576, ~5,2 s ≈ 130 s"],["Generating","Génération"],["Converting prompt","Conversion du prompt"],["Idle — ready to generate","Libre : prêt à générer"],["Status unavailable","État indisponible"],["Cannot reach the server","Impossible de joindre le serveur"],["queue ","file "],[" jobs"," tâches"],["elapsed ","écoulé "],["You can add jobs to the queue","Vous pouvez ajouter des tâches à la file"],["Ollama is converting. You can still queue jobs.","Ollama convertit. Vous pouvez encore mettre en file."],["Enter an idea first","Entrez d’abord une idée"],["Enter a prompt first","Entrez d’abord un prompt"],["Choose the source video first","Choisissez d’abord la vidéo source"],["Choose at least one character image","Choisissez au moins une image de personnage"],["No Ollama model found (auto-start will be tried on conversion)","Aucun modèle Ollama trouvé (démarrage auto tenté à la conversion)"],["Could not list models (auto-start will be tried on conversion)","Impossible de lister les modèles (démarrage auto tenté à la conversion)"],["Converting… ","Conversion… "],["first run takes longer to load the model","le premier lancement charge le modèle plus longtemps"],["Conversion done (","Conversion terminée ("],[" ). Check it, then press “▶ Generate”."," ). Vérifiez, puis appuyez sur « ▶ Générer »."],["Conversion error: ","Erreur de conversion : "],["Cancel error: ","Erreur d’annulation : "],["Submit error: ","Erreur d’envoi : "],["Queued. ","En file. "],[" job(s) ahead (position "," tâche(s) devant (position "],["Generation started. You can queue more jobs while it runs.","Génération démarrée. Vous pouvez en ajouter pendant l’exécution."],["Running","En cours"],["Waiting #","En attente n° "],["Cancelled","Annulé"],["Cancel","Annuler"],["Cancel this waiting job","Annuler cette tâche en attente"],["Done","Terminé"],["Error","Erreur"],["⬇ Download video","⬇ Télécharger la vidéo"],["Log","Journal"],[" frames (24 fps)"," images (24 ips)"],[" character description (who they replace)"," description du personnage (qui il remplace)"],["e.g. the ","ex. the "],["this UI","cette UI"],["another tela","un autre tela"],["Waiting to start","En attente de démarrage"],["Model loaded · generating","Modèle chargé · génération"],["Decoding","Décodage"],["Loading model","Chargement du modèle"],["Analyzing prompt","Analyse du prompt"],["Waiting for external generation","Attente de génération externe"],["Waiting for external generation: ","Attente de génération externe : "],["External generation finished — starting now","Génération externe terminée : démarrage"],["Identity-lock mode (Ref2VA, reference #1 = person)","Mode identité (Ref2VA, référence n°1 = personne)"],["Added identity-lock wording (face, hair length, body)","Texte d’identité ajouté (visage, longueur des cheveux, corps)"],["Ollama model unloaded: ","Modèle Ollama déchargé : "],["tela render started","tela render démarré"],["Wrong access key","Clé d’accès incorrecte"],["Job not found","Tâche introuvable"],["Not finished yet","Pas encore terminé"],["Not in the queue, so it cannot be cancelled","Pas dans la file, annulation impossible"],["Broken JSON","JSON endommagé"],["An idea is required","Une idée est requise"],["Idea must be 4000 characters or less","L’idée doit faire 4000 caractères maximum"],["A prompt is required","Un prompt est requis"],["V2V needs a source video first","V2V a d’abord besoin d’une vidéo source"],["V2V needs at least one character image","V2V a besoin d’au moins une image de personnage"],["Queue is full (max ","File pleine (max "],["please wait a bit","veuillez patienter"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","Impossible de se connecter à Ollama. Démarrez Ollama sur ce PC et réessayez."],["Ollama returned an empty reply. Convert again.","Ollama a renvoyé une réponse vide. Reconvertissez."],[" is not on this PC. Available: "," n’est pas sur ce PC. Disponible : "],["Model ","Modèle "],["tela exit code ","code de sortie tela "],[". Check the end of the log.",". Vérifiez la fin du journal."],["Settings","Réglages"],["💾 SAVE FOLDER","💾 DOSSIER D’ENREGISTREMENT"],["Clear","Effacer"],["e.g. D:\\tela\\outputs (empty = job folder only)","ex. D:\\\\tela\\\\outputs (vide = dossier de tâche uniquement)"],["Finished videos/images are also copied here (saved in this browser)","Les vidéos/images terminées sont aussi copiées ici (enregistré dans ce navigateur)"],["System","Système"],["Video / image file","Fichier vidéo / image"],["Scale","Échelle"],["Fit FHD (long edge 1920)","Ajuster FHD (grand côté 1920)"],["Choose a video/image to upscale","Choisissez une vidéo/image à upscaler"],["Upscale started","Upscale démarré"],["Preparing upscale","Préparation de l’upscale"],["Extracting frames","Extraction des images"],["Upscaling","Upscale en cours"],["Re-encoding","Réencodage"],["Copied to save folder: ","Copié dans le dossier d’enregistrement : "],["Save-folder copy failed (job itself done): ","Échec de copie vers le dossier (la tâche est terminée) : "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","Real-CUGAN n’est pas sur ce PC. Vérifiez D:\\\\tela\\\\tools\\\\realcugan"],["Source finished job not found","Tâche source terminée introuvable"],["Upscale source must be a video or image file","La source doit être une vidéo ou une image"],["File must be 200 MB or less","Le fichier doit faire 200 Mo maximum"],["Invalid save-folder path","Chemin de dossier invalide"],["Save folder must be an absolute path like D:\\tela\\outputs","Le dossier doit être un chemin absolu comme D:\\\\tela\\\\outputs"],["Save folder cannot contain ..","Le dossier ne peut pas contenir .."],["Idle — ready","Libre : prêt"],["Converting","Conversion"],["⬇ Download image","⬇ Télécharger l’image"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.",") Ajouter vêtements/cheveux en plus de gauche/droite réduit les confusions. Le prompt peut rester vide. La durée suit la vidéo source."],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change."," (visage, longueur des cheveux et corps conservés) ; dès la 2e = tenue / accessoires / fond. Avec IN→OUT, le mouvement va vers ce changement."],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","La conversion tourne sur Ollama (LLM local) sur ce PC — rien n’est envoyé dehors. Le LLM est déchargé de la VRAM au début de la génération."],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s)."," (mesuré). Plus c’est long, plus ça prend du temps et risque de se dégrader (surtout plus de 15 s)."],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","Même pendant la génération, ajoutez la tâche suivante avec « ➕ Ajouter à la file » : exécution automatique dans l’ordre (max 20 en attente, annulables). Si ComfyUI ou un autre tela est occupé, votre tâche attend."],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","Dernières ~2 minutes (mise à jour toutes les 2 s). GPU/VRAM grimpent pendant la génération."],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","Upscalez vidéo/images avec Real-CUGAN (MIT, optimisé anime). Le bouton « ⬆ Upscale » d’une carte terminée utilise la même échelle."],["▶ Generate continuation","▶ Générer la suite"],["🔗 Extend","🔗 Prolonger"],["Next movement (prompt, editable)","Mouvement suivant (prompt modifiable)"],["e.g. Slowly turn back and wave a little","ex. Se retourner lentement et faire un petit signe"],["Repeat","Répéter"],["+1 per segment","+1 par segment"],["Join into one video at the end","Fusionner en une vidéo à la fin"],["🎞 Use storyboard cuts as segment prompts","🎞 Utiliser les plans du storyboard comme prompts"],["Select a finished video to extend it (up to 10 segments total).","Sélectionnez une vidéo terminée pour la prolonger (10 segments max)."],["Identity lock carried over","Identité reprise"],["Settings carried over","Réglages repris"],["Retake this segment","Refaire ce segment"],["Remove","Retirer"],["Join into one and export","Fusionner et exporter"],["Seam","Raccord"],["Retake recommended","Refaire recommandé"],["Queued the continuation","Suite mise en file"],["Segment","Segment"],["Show","Afficher"]],"de":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","IN/OUT-Bild + Referenzbilder + ein Prompt — tela (MiniMax H3) auf diesem Windows-PC erzeugt dein Video."],["Your theme is saved in this browser.","Dein Theme wird in diesem Browser gespeichert."],["Your language is saved in this browser.","Deine Sprache wird in diesem Browser gespeichert."],["Mio (full background, animates while generating)","Mio (voller Hintergrund, animiert beim Generieren)"],["Simple cyber (no character)","Einfaches Cyber (ohne Figur)"],["Bright & simple","Hell und einfach"],["Pastel","Pastell"],["Matte black","Mattschwarz"],["saved in this browser","in diesem Browser gespeichert"],["Cyber (no character)","Cyber (ohne Figur)"],["⚙ SETTINGS / Theme","⚙ EINSTELLUNGEN / Theme"],["🌐 LANGUAGE","🌐 SPRACHE"],["Checking status…","Status wird geprüft…"],["Input","Eingabe"],["Output & Queue","Ausgabe und Warteschlange"],["Normal (IN/OUT frame + reference images)","Normal (IN/OUT-Bild + Referenzen)"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 Identitätssperre (Gesicht, Haar und Körper aus Referenzen fest fixieren)"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V-Bewegungstrace (1. = Quellvideo, Rest = Ersatzfiguren)"],["1st: source motion video","1.: Quell-Bewegungsvideo"],["2nd onward: character images (max 8)","Ab 2.: Figurenbilder (max. 8)"],["Keep the source video audio","Audio des Quellvideos behalten"],["In each character description, write who in the source video they replace (e.g. ","Schreibe in jede Figurenbeschreibung, wen im Quellvideo sie ersetzt (z. B. "],["IN frame","IN-Bild"],["OUT frame","OUT-Bild"],["Reference images (max 8)","Referenzbilder (max. 8)"],["Normal = IN→OUT change, references guide the look","Normal = Änderung IN→OUT, Referenzen leiten das Aussehen"],["Identity lock = strongly fix face, hair & body from reference #1","Identität = Gesicht, Haar und Körper von Referenz Nr. 1 fest fixieren"],["V2V = trace the source motion & camera onto other characters","V2V = Bewegung und Kamera auf andere Figuren übertragen"],["#1 = identity lock","Nr. 1 = Identitätssperre"],["Simple idea (optional)","Einfache Idee (optional)"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","Z. B.: Sie winkt lächelnd in einem Maid-Café und zwinkert am Ende. Kamera fährt langsam näher."],["Conversion model (Ollama on this PC)","Konvertierungsmodell (Ollama auf diesem PC)"],["Loading…","Laden…"],["✨ Convert to prompt","✨ In Prompt umwandeln"],["Prompt (conversion result lands here; edit freely)","Prompt (Ergebnis landet hier; frei bearbeiten)"],["Size","Größe"],["Duration (1–30 s)","Dauer (1–30 s)"],["▶ Generate","▶ Generieren"],["➕ Add to queue","➕ Zur Warteschlange"],["Idea","Idee"],["Convert & check","Umwandeln und prüfen"],["Generate / queue","Generieren / Warteschlange"],["Preview & download","Vorschau und Download"],["Access key (for conversion & generation)","Zugriffsschlüssel (Umwandlung und Generierung)"],["Enter the access key","Zugriffsschlüssel eingeben"],["Finished videos appear in the job cards below with","Fertige Videos erscheinen in den Jobkarten unten mit"],["preview + download.","Vorschau + Download."],["Queue","Warteschlange"],["Your jobs","Deine Jobs"],["Guide: ","Richtwert: "],["1024×576, ~5.2 s ≈ 130 s","1024×576, ~5,2 s ≈ 130 s"],["Generating","Generieren"],["Converting prompt","Prompt wird umgewandelt"],["Idle — ready to generate","Frei — bereit zum Generieren"],["Status unavailable","Status nicht verfügbar"],["Cannot reach the server","Server nicht erreichbar"],["queue ","Warteschlange "],[" jobs"," Jobs"],["elapsed ","vergangen "],["You can add jobs to the queue","Du kannst Jobs zur Warteschlange hinzufügen"],["Ollama is converting. You can still queue jobs.","Ollama wandelt um. Einreihen ist weiterhin möglich."],["Enter an idea first","Zuerst eine Idee eingeben"],["Enter a prompt first","Zuerst einen Prompt eingeben"],["Choose the source video first","Zuerst das Quellvideo wählen"],["Choose at least one character image","Mindestens ein Figurenbild wählen"],["No Ollama model found (auto-start will be tried on conversion)","Kein Ollama-Modell gefunden (Auto-Start wird bei Umwandlung versucht)"],["Could not list models (auto-start will be tried on conversion)","Modelle konnten nicht aufgelistet werden (Auto-Start wird versucht)"],["Converting… ","Umwandeln… "],["first run takes longer to load the model","erster Lauf lädt das Modell länger"],["Conversion done (","Umwandlung fertig ("],[" ). Check it, then press “▶ Generate”."," ). Prüfen, dann „▶ Generieren“ drücken."],["Conversion error: ","Umwandlungsfehler: "],["Cancel error: ","Abbruchfehler: "],["Submit error: ","Sendefehler: "],["Queued. ","Eingereiht. "],[" job(s) ahead (position "," Job(s) davor (Position "],["Generation started. You can queue more jobs while it runs.","Generierung gestartet. Du kannst währenddessen mehr einreihen."],["Running","Läuft"],["Waiting #","Warten Nr. "],["Cancelled","Abgebrochen"],["Cancel","Abbrechen"],["Cancel this waiting job","Diesen wartenden Job abbrechen"],["Done","Fertig"],["Error","Fehler"],["⬇ Download video","⬇ Video herunterladen"],[" frames (24 fps)"," Bilder (24 fps)"],[" character description (who they replace)"," Figurenbeschreibung (wen sie ersetzt)"],["e.g. the ","z. B. the "],["this UI","diese UI"],["another tela","ein anderes tela"],["Waiting to start","Warten auf Start"],["Model loaded · generating","Modell geladen · Generieren"],["Decoding","Dekodieren"],["Loading model","Modell wird geladen"],["Analyzing prompt","Prompt wird analysiert"],["Waiting for external generation","Warten auf externe Generierung"],["Waiting for external generation: ","Warten auf externe Generierung: "],["External generation finished — starting now","Externe Generierung fertig — startet jetzt"],["Identity-lock mode (Ref2VA, reference #1 = person)","Identitätsmodus (Ref2VA, Referenz Nr. 1 = Person)"],["Added identity-lock wording (face, hair length, body)","Identitätstext ergänzt (Gesicht, Haarlänge, Körper)"],["Ollama model unloaded: ","Ollama-Modell entladen: "],["tela render started","tela render gestartet"],["Wrong access key","Falscher Zugriffsschlüssel"],["Job not found","Job nicht gefunden"],["Not finished yet","Noch nicht fertig"],["Not in the queue, so it cannot be cancelled","Nicht in der Warteschlange, kann nicht abgebrochen werden"],["Broken JSON","JSON beschädigt"],["An idea is required","Eine Idee ist erforderlich"],["Idea must be 4000 characters or less","Idee darf höchstens 4000 Zeichen haben"],["A prompt is required","Ein Prompt ist erforderlich"],["V2V needs a source video first","V2V braucht zuerst ein Quellvideo"],["V2V needs at least one character image","V2V braucht mindestens ein Figurenbild"],["Queue is full (max ","Warteschlange voll (max. "],["please wait a bit","bitte kurz warten"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","Keine Verbindung zu Ollama. Ollama auf diesem PC starten und erneut versuchen."],["Ollama returned an empty reply. Convert again.","Ollama gab eine leere Antwort. Erneut umwandeln."],[" is not on this PC. Available: "," ist nicht auf diesem PC. Verfügbar: "],["Model ","Modell "],["tela exit code ","tela-Exitcode "],[". Check the end of the log.",". Ende des Logs prüfen."],["Mode","Modus"],["Settings","Einstellungen"],["💾 SAVE FOLDER","💾 SPEICHERORDNER"],["Clear","Leeren"],["e.g. D:\\tela\\outputs (empty = job folder only)","z. B. D:\\\\tela\\\\outputs (leer = nur Jobordner)"],["Finished videos/images are also copied here (saved in this browser)","Fertige Videos/Bilder werden auch hierher kopiert (in diesem Browser gespeichert)"],["Video / image file","Video- / Bilddatei"],["Scale","Skala"],["Fit FHD (long edge 1920)","FHD anpassen (lange Seite 1920)"],["Choose a video/image to upscale","Video/Bild zum Upscalen wählen"],["Upscale started","Upscale gestartet"],["Preparing upscale","Upscale wird vorbereitet"],["Extracting frames","Bilder werden extrahiert"],["Re-encoding","Neu kodieren"],["Copied to save folder: ","In Speicherordner kopiert: "],["Save-folder copy failed (job itself done): ","Kopie in Speicherordner fehlgeschlagen (Job selbst fertig): "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","Real-CUGAN ist nicht auf diesem PC. D:\\\\tela\\\\tools\\\\realcugan prüfen"],["Source finished job not found","Fertiger Quelljob nicht gefunden"],["Upscale source must be a video or image file","Upscale-Quelle muss Video- oder Bilddatei sein"],["File must be 200 MB or less","Datei darf höchstens 200 MB sein"],["Invalid save-folder path","Ungültiger Speicherordnerpfad"],["Save folder must be an absolute path like D:\\tela\\outputs","Speicherordner muss ein absoluter Pfad wie D:\\\\tela\\\\outputs sein"],["Save folder cannot contain ..","Speicherordner darf kein .. enthalten"],["Idle — ready","Frei — bereit"],["Converting","Umwandeln"],["⬇ Download image","⬇ Bild herunterladen"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.",") Kleidung/Haar zusätzlich zu links/rechts verringert Verwechslungen. Der Prompt darf leer bleiben. Die Dauer folgt dem Quellvideo."],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change."," (Gesicht, Haarlänge und Körper bleiben); ab Nr. 2 = Outfit / Requisiten / Hintergrund. Mit IN→OUT bewegt es sich auf diese Änderung zu."],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","Die Umwandlung läuft auf Ollama (lokales LLM) auf diesem PC — nichts wird nach außen gesendet. Das LLM wird bei Generierungsstart aus dem VRAM entladen."],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s)."," (gemessen). Längere Dauern brauchen mehr Zeit und riskieren mehr Zerfall (besonders über 15 s)."],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","Auch während der Generierung den nächsten Job mit „➕ Zur Warteschlange“ hinzufügen — Jobs laufen automatisch der Reihe nach (max. 20 wartend, abbrechbar). Wenn ComfyUI oder ein anderes tela beschäftigt ist, wartet dein Job."],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","Letzte ~2 Minuten (alle 2 s aktualisiert). GPU/VRAM steigen beim Generieren stark."],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","Video/Bilder mit Real-CUGAN (MIT, Anime-optimiert) upscalen. Die Schaltfläche „⬆ Upscale“ auf einer fertigen Jobkarte nutzt dieselbe Skala."],["▶ Generate continuation","▶ Fortsetzung generieren"],["🔗 Extend","🔗 Verlängern"],["Next movement (prompt, editable)","Nächste Bewegung (Prompt, editierbar)"],["e.g. Slowly turn back and wave a little","z. B. Langsam umdrehen und leicht winken"],["Repeat","Wiederholen"],["+1 per segment","+1 pro Segment"],["Join into one video at the end","Am Ende zu einem Video verbinden"],["🎞 Use storyboard cuts as segment prompts","🎞 Storyboard-Cuts als Segment-Prompts"],["Select a finished video to extend it (up to 10 segments total).","Fertiges Video wählen, um es zu verlängern (max. 10 Segmente)."],["Identity lock carried over","Identität übernommen"],["Settings carried over","Einstellungen übernommen"],["Retake this segment","Dieses Segment neu machen"],["Remove","Entfernen"],["Join into one and export","Zu einem verbinden und exportieren"],["Seam","Naht"],["Retake recommended","Neumachen empfohlen"],["Queued the continuation","Fortsetzung eingereiht"],["Segment","Segment"],["Show","Anzeigen"]],"pt-BR":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","Quadros IN/OUT + imagens de referência + um prompt — o tela (MiniMax H3) neste PC Windows gera seu vídeo."],["Your theme is saved in this browser.","Seu tema é salvo neste navegador."],["Your language is saved in this browser.","Seu idioma é salvo neste navegador."],["Mio (full background, animates while generating)","Mio (fundo completo, anima ao gerar)"],["Simple cyber (no character)","Cyber simples (sem personagem)"],["Bright & simple","Claro e simples"],["Matte black","Preto fosco"],["saved in this browser","salvo neste navegador"],["Cyber (no character)","Cyber (sem personagem)"],["⚙ SETTINGS / Theme","⚙ CONFIGURAÇÕES / Tema"],["🌐 LANGUAGE","🌐 IDIOMA"],["Checking status…","Verificando status…"],["Input","Entrada"],["Output & Queue","Saída e fila"],["Normal (IN/OUT frame + reference images)","Normal (quadro IN/OUT + referências)"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 Trava de identidade (fixa rosto, cabelo e corpo das referências)"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V rastreio de movimento (1º = vídeo fonte, resto = personagens)"],["1st: source motion video","1º: vídeo de movimento fonte"],["2nd onward: character images (max 8)","Do 2º em diante: imagens de personagem (máx. 8)"],["Keep the source video audio","Manter o áudio do vídeo fonte"],["In each character description, write who in the source video they replace (e.g. ","Em cada descrição escreva quem no vídeo fonte ela substitui (ex. "],["IN frame","Quadro IN"],["OUT frame","Quadro OUT"],["Reference images (max 8)","Imagens de referência (máx. 8)"],["Normal = IN→OUT change, references guide the look","Normal = mudança IN→OUT, referências guiam o visual"],["Identity lock = strongly fix face, hair & body from reference #1","Identidade = fixa rosto, cabelo e corpo da referência nº 1"],["V2V = trace the source motion & camera onto other characters","V2V = rastreia movimento e câmera para outros personagens"],["#1 = identity lock","Nº 1 = trava de identidade"],["Simple idea (optional)","Ideia simples (opcional)"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","Ex.: Ela acena sorrindo num maid café e pisca no fim. Câmera aproxima devagar."],["Conversion model (Ollama on this PC)","Modelo de conversão (Ollama neste PC)"],["Loading…","Carregando…"],["✨ Convert to prompt","✨ Converter em prompt"],["Prompt (conversion result lands here; edit freely)","Prompt (o resultado vem aqui; edite livremente)"],["Size","Tamanho"],["Duration (1–30 s)","Duração (1–30 s)"],["▶ Generate","▶ Gerar"],["➕ Add to queue","➕ Adicionar à fila"],["Idea","Ideia"],["Convert & check","Converter e conferir"],["Generate / queue","Gerar / fila"],["Preview & download","Prévia e download"],["Access key (for conversion & generation)","Chave de acesso (conversão e geração)"],["Enter the access key","Digite a chave de acesso"],["Finished videos appear in the job cards below with","Vídeos prontos aparecem nos cartões abaixo com"],["preview + download.","prévia + download."],["Queue","Fila"],["Your jobs","Seus trabalhos"],["Guide: ","Referência: "],["1024×576, ~5.2 s ≈ 130 s","1024×576, ~5,2 s ≈ 130 s"],["Generating","Gerando"],["Converting prompt","Convertendo prompt"],["Idle — ready to generate","Livre — pronto para gerar"],["Status unavailable","Status indisponível"],["Cannot reach the server","Não foi possível alcançar o servidor"],["queue ","fila "],[" jobs"," trabalhos"],["elapsed ","decorrido "],["You can add jobs to the queue","Você pode adicionar trabalhos à fila"],["Ollama is converting. You can still queue jobs.","Ollama está convertendo. Ainda dá para enfileirar."],["Enter an idea first","Digite primeiro uma ideia"],["Enter a prompt first","Digite primeiro um prompt"],["Choose the source video first","Escolha primeiro o vídeo fonte"],["Choose at least one character image","Escolha pelo menos uma imagem de personagem"],["No Ollama model found (auto-start will be tried on conversion)","Nenhum modelo Ollama encontrado (início automático será tentado)"],["Could not list models (auto-start will be tried on conversion)","Não foi possível listar modelos (início automático será tentado)"],["Converting… ","Convertendo… "],["first run takes longer to load the model","a primeira vez demora mais para carregar o modelo"],["Conversion done (","Conversão pronta ("],[" ). Check it, then press “▶ Generate”."," ). Confira e aperte “▶ Gerar”."],["Conversion error: ","Erro de conversão: "],["Cancel error: ","Erro ao cancelar: "],["Submit error: ","Erro ao enviar: "],["Queued. ","Na fila. "],[" job(s) ahead (position "," trabalho(s) na frente (posição "],["Generation started. You can queue more jobs while it runs.","Geração iniciada. Você pode enfileirar mais enquanto roda."],["Running","Executando"],["Waiting #","Aguardando nº "],["Cancelled","Cancelado"],["Cancel","Cancelar"],["Cancel this waiting job","Cancelar este trabalho em espera"],["Done","Pronto"],["Error","Erro"],["⬇ Download video","⬇ Baixar vídeo"],[" frames (24 fps)"," quadros (24 fps)"],[" character description (who they replace)"," descrição do personagem (quem substitui)"],["e.g. the ","ex. the "],["this UI","esta UI"],["another tela","outro tela"],["Waiting to start","Aguardando início"],["Model loaded · generating","Modelo carregado · gerando"],["Decoding","Decodificando"],["Loading model","Carregando modelo"],["Analyzing prompt","Analisando prompt"],["Waiting for external generation","Aguardando geração externa"],["Waiting for external generation: ","Aguardando geração externa: "],["External generation finished — starting now","Geração externa terminou — começando"],["Identity-lock mode (Ref2VA, reference #1 = person)","Modo identidade (Ref2VA, referência nº 1 = pessoa)"],["Added identity-lock wording (face, hair length, body)","Texto de identidade adicionado (rosto, comprimento do cabelo, corpo)"],["Ollama model unloaded: ","Modelo Ollama descarregado: "],["tela render started","tela render iniciado"],["Wrong access key","Chave de acesso incorreta"],["Job not found","Trabalho não encontrado"],["Not finished yet","Ainda não terminou"],["Not in the queue, so it cannot be cancelled","Não está na fila, não pode cancelar"],["Broken JSON","JSON danificado"],["An idea is required","Uma ideia é necessária"],["Idea must be 4000 characters or less","A ideia deve ter até 4000 caracteres"],["A prompt is required","Um prompt é necessário"],["V2V needs a source video first","V2V precisa primeiro de um vídeo fonte"],["V2V needs at least one character image","V2V precisa de pelo menos uma imagem de personagem"],["Queue is full (max ","Fila cheia (máx. "],["please wait a bit","aguarde um pouco"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","Não foi possível conectar ao Ollama. Inicie o Ollama neste PC e tente de novo."],["Ollama returned an empty reply. Convert again.","Ollama retornou resposta vazia. Converta de novo."],[" is not on this PC. Available: "," não está neste PC. Disponível: "],["Model ","Modelo "],["tela exit code ","código de saída do tela "],[". Check the end of the log.",". Verifique o fim do log."],["Mode","Modo"],["Settings","Configurações"],["💾 SAVE FOLDER","💾 PASTA DE SALVAMENTO"],["Clear","Limpar"],["e.g. D:\\tela\\outputs (empty = job folder only)","ex. D:\\\\tela\\\\outputs (vazio = só pasta do trabalho)"],["Finished videos/images are also copied here (saved in this browser)","Vídeos/imagens prontos também são copiados para cá (salvo neste navegador)"],["System","Sistema"],["Video / image file","Arquivo de vídeo / imagem"],["Scale","Escala"],["Fit FHD (long edge 1920)","Ajustar FHD (lado maior 1920)"],["Choose a video/image to upscale","Escolha um vídeo/imagem para upscale"],["Upscale started","Upscale iniciado"],["Preparing upscale","Preparando upscale"],["Extracting frames","Extraindo quadros"],["Upscaling","Fazendo upscale"],["Re-encoding","Recodificando"],["Copied to save folder: ","Copiado para a pasta de salvamento: "],["Save-folder copy failed (job itself done): ","Falha ao copiar para a pasta (o trabalho terminou): "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","Real-CUGAN não está neste PC. Verifique D:\\\\tela\\\\tools\\\\realcugan"],["Source finished job not found","Trabalho fonte pronto não encontrado"],["Upscale source must be a video or image file","A fonte do upscale deve ser vídeo ou imagem"],["File must be 200 MB or less","O arquivo deve ter até 200 MB"],["Invalid save-folder path","Caminho da pasta inválido"],["Save folder must be an absolute path like D:\\tela\\outputs","A pasta deve ser caminho absoluto como D:\\\\tela\\\\outputs"],["Save folder cannot contain ..","A pasta não pode conter .."],["Idle — ready","Livre — pronto"],["Converting","Convertendo"],["⬇ Download image","⬇ Baixar imagem"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.",") Adicionar roupa/cabelo além de esquerda/direita reduz confusões. O prompt pode ficar vazio. A duração segue o vídeo fonte."],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change."," (rosto, comprimento do cabelo e corpo mantidos); da 2ª em diante = roupa / objetos / fundo. Com quadros IN→OUT, o movimento vai para essa mudança."],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","A conversão roda no Ollama (LLM local) neste PC — nada é enviado para fora. O LLM é descarregado da VRAM quando a geração começa."],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s)."," (medido). Durações maiores levam mais tempo e arriscam mais quebra (especialmente acima de 15 s)."],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","Mesmo gerando, adicione o próximo trabalho com “➕ Adicionar à fila” — eles rodam automaticamente em ordem (máx. 20 aguardando, canceláveis). Se o ComfyUI ou outro tela estiver ocupado, seu trabalho espera."],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","Últimos ~2 minutos (atualiza a cada 2 s). GPU/VRAM disparam ao gerar."],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","Faça upscale de vídeo/imagens com Real-CUGAN (MIT, ajustado para anime). O botão “⬆ Upscale” num cartão pronto usa a mesma escala."],["▶ Generate continuation","▶ Gerar continuação"],["🔗 Extend","🔗 Estender"],["Next movement (prompt, editable)","Próximo movimento (prompt editável)"],["e.g. Slowly turn back and wave a little","ex. Virar devagar e acenar um pouco"],["Repeat","Repetir"],["+1 per segment","+1 por segmento"],["Join into one video at the end","Juntar em um vídeo no final"],["🎞 Use storyboard cuts as segment prompts","🎞 Usar cortes do storyboard como prompts"],["Select a finished video to extend it (up to 10 segments total).","Selecione um vídeo pronto para estender (máx. 10 segmentos)."],["Identity lock carried over","Identidade herdada"],["Settings carried over","Configurações herdadas"],["Retake this segment","Refazer este segmento"],["Remove","Remover"],["Join into one and export","Juntar em um e exportar"],["Seam","Junção"],["Retake recommended","Refazer recomendado"],["Queued the continuation","Continuação na fila"],["Segment","Segmento"],["Show","Mostrar"]],"ru":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","IN/OUT кадр + референсные изображения + промпт — tela (MiniMax H3) на этом Windows-ПК создаёт ваше видео."],["Your theme is saved in this browser.","Тема сохранена в этом браузере."],["Your language is saved in this browser.","Язык сохранён в этом браузере."],["Mio (full background, animates while generating)","Mio (полный фон, анимация при генерации)"],["Simple cyber (no character)","Простой кибер (без персонажа)"],["Bright & simple","Светлый и простой"],["Pastel","Пастель"],["Matte black","Матовый чёрный"],["saved in this browser","сохранено в этом браузере"],["Cyber (no character)","Кибер (без персонажа)"],["Noir","Нуар"],["⚙ SETTINGS / Theme","⚙ НАСТРОЙКИ / Тема"],["🌐 LANGUAGE","🌐 ЯЗЫК"],["Checking status…","Проверка статуса…"],["Input","Вход"],["Prompt","Промпт"],["Output & Queue","Вывод и очередь"],["Normal (IN/OUT frame + reference images)","Обычный (IN/OUT кадр + референсы)"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 Фиксация личности (жёстко фиксирует лицо, волосы и тело по референсам)"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V трейс движения (1-й = исходное видео, остальные = персонажи)"],["1st: source motion video","1-й: исходное видео движения"],["2nd onward: character images (max 8)","Со 2-го: изображения персонажей (макс. 8)"],["Keep the source video audio","Сохранить аудио исходного видео"],["In each character description, write who in the source video they replace (e.g. ","В каждом описании напишите, кого в исходном видео он заменяет (напр. "],["IN frame","IN кадр"],["OUT frame","OUT кадр"],["Reference images (max 8)","Референсные изображения (макс. 8)"],["Normal = IN→OUT change, references guide the look","Обычный = изменение IN→OUT, референсы задают вид"],["Identity lock = strongly fix face, hair & body from reference #1","Личность = жёстко фиксирует лицо, волосы и тело референса №1"],["V2V = trace the source motion & camera onto other characters","V2V = переносит движение и камеру на других персонажей"],["#1 = identity lock","№1 = фиксация личности"],["Simple idea (optional)","Простая идея (необязательно)"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","Напр.: Она улыбаясь машет в мейд-кафе и подмигивает в конце. Камера медленно приближается."],["Conversion model (Ollama on this PC)","Модель конвертации (Ollama на этом ПК)"],["Loading…","Загрузка…"],["✨ Convert to prompt","✨ Преобразовать в промпт"],["Prompt (conversion result lands here; edit freely)","Промпт (результат появится здесь; редактируйте свободно)"],["Size","Размер"],["Duration (1–30 s)","Длительность (1–30 с)"],["Seed","Сид"],["▶ Generate","▶ Сгенерировать"],["➕ Add to queue","➕ В очередь"],["Idea","Идея"],["Convert & check","Преобразовать и проверить"],["Generate / queue","Генерация / очередь"],["Preview & download","Предпросмотр и скачивание"],["Access key (for conversion & generation)","Ключ доступа (конвертация и генерация)"],["Enter the access key","Введите ключ доступа"],["Finished videos appear in the job cards below with","Готовые видео появятся в карточках ниже с"],["preview + download.","предпросмотром + скачиванием."],["Queue","Очередь"],["Your jobs","Ваши задачи"],["Guide: ","Ориентир: "],["1024×576, ~5.2 s ≈ 130 s","1024×576, ~5,2 с ≈ 130 с"],["Generating","Генерация"],["Converting prompt","Конвертация промпта"],["Idle — ready to generate","Свободно — готово к генерации"],["Status unavailable","Статус недоступен"],["Cannot reach the server","Сервер недоступен"],["queue ","очередь "],[" jobs"," задач"],["elapsed ","прошло "],[" s"," с"],["You can add jobs to the queue","Можно добавлять задачи в очередь"],["Ollama is converting. You can still queue jobs.","Ollama конвертирует. В очередь ставить можно."],["Enter an idea first","Сначала введите идею"],["Enter a prompt first","Сначала введите промпт"],["Choose the source video first","Сначала выберите исходное видео"],["Choose at least one character image","Выберите хотя бы одно изображение персонажа"],["No Ollama model found (auto-start will be tried on conversion)","Модель Ollama не найдена (при конвертации попробуем автозапуск)"],["Could not list models (auto-start will be tried on conversion)","Не удалось получить список моделей (попробуем автозапуск)"],["Converting… ","Конвертация… "],["first run takes longer to load the model","первый запуск дольше грузит модель"],["Conversion done (","Конвертация готова ("],[" ). Check it, then press “▶ Generate”."," ). Проверьте и нажмите «▶ Сгенерировать»."],["Conversion error: ","Ошибка конвертации: "],["Cancel error: ","Ошибка отмены: "],["Submit error: ","Ошибка отправки: "],["Queued. ","В очереди. "],[" job(s) ahead (position "," задач впереди (позиция "],["Generation started. You can queue more jobs while it runs.","Генерация началась. Можно добавлять ещё во время работы."],["Running","Выполняется"],["Waiting #","Ожидание №"],["Cancelled","Отменено"],["Cancel","Отменить"],["Cancel this waiting job","Отменить эту ожидающую задачу"],["Done","Готово"],["Error","Ошибка"],["⬇ Download video","⬇ Скачать видео"],["Log","Лог"],[" frames (24 fps)"," кадров (24 fps)"],[" character description (who they replace)"," описание персонажа (кого заменяет)"],["e.g. the ","напр. the "],["this UI","этот UI"],["another tela","другой tela"],["Waiting to start","Ожидание старта"],["Model loaded · generating","Модель загружена · генерация"],["Decoding","Декодирование"],["Loading model","Загрузка модели"],["Analyzing prompt","Анализ промпта"],["Waiting for external generation","Ожидание внешней генерации"],["Waiting for external generation: ","Ожидание внешней генерации: "],["External generation finished — starting now","Внешняя генерация завершена — начинаем"],["Identity-lock mode (Ref2VA, reference #1 = person)","Режим личности (Ref2VA, референс №1 = человек)"],["Added identity-lock wording (face, hair length, body)","Добавлен текст фиксации личности (лицо, длина волос, тело)"],["Ollama model unloaded: ","Модель Ollama выгружена: "],["tela render started","tela render запущен"],["Wrong access key","Неверный ключ доступа"],["Job not found","Задача не найдена"],["Not finished yet","Ещё не готово"],["Not in the queue, so it cannot be cancelled","Не в очереди, отменить нельзя"],["Broken JSON","JSON повреждён"],["An idea is required","Нужна идея"],["Idea must be 4000 characters or less","Идея должна быть не длиннее 4000 символов"],["A prompt is required","Нужен промпт"],["V2V needs a source video first","V2V сначала нужно исходное видео"],["V2V needs at least one character image","V2V нужно хотя бы одно изображение персонажа"],["Queue is full (max ","Очередь полна (макс. "],["please wait a bit","подождите немного"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","Не удаётся подключиться к Ollama. Запустите Ollama на этом ПК и повторите."],["Ollama returned an empty reply. Convert again.","Ollama вернул пустой ответ. Конвертируйте снова."],[" is not on this PC. Available: "," нет на этом ПК. Доступно: "],["Model ","Модель "],["tela exit code ","код выхода tela "],[". Check the end of the log.",". Проверьте конец лога."],["Mode","Режим"],["Settings","Настройки"],["💾 SAVE FOLDER","💾 ПАПКА СОХРАНЕНИЯ"],["Clear","Очистить"],["e.g. D:\\tela\\outputs (empty = job folder only)","напр. D:\\\\tela\\\\outputs (пусто = только папка задачи)"],["Finished videos/images are also copied here (saved in this browser)","Готовые видео/изображения также копируются сюда (сохранено в этом браузере)"],["System","Система"],["Upscale","Апскейл"],["Video / image file","Видео / файл изображения"],["Scale","Масштаб"],["Fit FHD (long edge 1920)","Подогнать FHD (длинная сторона 1920)"],["⬆ Upscale","⬆ Апскейл"],["Choose a video/image to upscale","Выберите видео/изображение для апскейла"],["Upscale started","Апскейл начался"],["Preparing upscale","Подготовка апскейла"],["Extracting frames","Извлечение кадров"],["Upscaling","Апскейл"],["Re-encoding","Перекодирование"],["Copied to save folder: ","Скопировано в папку сохранения: "],["Save-folder copy failed (job itself done): ","Копирование в папку не удалось (сама задача готова): "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","Real-CUGAN нет на этом ПК. Проверьте D:\\\\tela\\\\tools\\\\realcugan"],["Source finished job not found","Готовая исходная задача не найдена"],["Upscale source must be a video or image file","Источник апскейла должен быть видео или изображением"],["File must be 200 MB or less","Файл должен быть не больше 200 МБ"],["Invalid save-folder path","Недопустимый путь папки сохранения"],["Save folder must be an absolute path like D:\\tela\\outputs","Папка должна быть абсолютным путём вроде D:\\\\tela\\\\outputs"],["Save folder cannot contain ..","Папка не может содержать .."],["Idle — ready","Свободно — готово"],["Converting","Конвертация"],["⬇ Download image","⬇ Скачать изображение"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.",") Добавление одежды/волос помимо слева/справа уменьшает путаницу. Промпт можно оставить пустым. Длительность следует исходному видео."],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change."," (лицо, длина волос и тело сохраняются); со 2-го = наряд / реквизит / фон. С кадрами IN→OUT движение идёт к этому изменению."],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","Конвертация работает на Ollama (локальная LLM) на этом ПК — ничего не отправляется наружу. LLM выгружается из VRAM при старте генерации."],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s)."," (измерено). Большая длительность занимает больше времени и рискованнее по развалу (особенно свыше 15 с)."],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","Даже во время генерации добавляйте следующую задачу через «➕ В очередь» — задачи идут автоматически по порядку (макс. 20 в ожидании, можно отменять). Если ComfyUI или другой tela занят, ваша задача подождёт."],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","Последние ~2 минуты (обновление каждые 2 с). GPU/VRAM резко растут при генерации."],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","Апскейл видео/изображений через Real-CUGAN (MIT, для аниме). Кнопка «⬆ Апскейл» на готовой карточке использует тот же масштаб."],["▶ Generate continuation","▶ Сгенерировать продолжение"],["🔗 Extend","🔗 Продлить"],["Next movement (prompt, editable)","Следующее движение (промпт, редактируемый)"],["e.g. Slowly turn back and wave a little","напр. Медленно обернуться и слегка помахать"],["Repeat","Повтор"],["+1 per segment","+1 на сегмент"],["Join into one video at the end","В конце объединить в одно видео"],["🎞 Use storyboard cuts as segment prompts","🎞 Кадры раскадровки как промпты сегментов"],["Select a finished video to extend it (up to 10 segments total).","Выберите готовое видео, чтобы продлить (до 10 сегментов)."],["Identity lock carried over","Личность унаследована"],["Settings carried over","Настройки унаследованы"],["Retake this segment","Переделать этот сегмент"],["Remove","Убрать"],["Join into one and export","Объединить в одно и экспортировать"],["Seam","Стык"],["Retake recommended","Рекомендуется переделать"],["Queued the continuation","Продолжение в очереди"],["Segment","Сегмент"],["Show","Показать"]],"ar":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","إطار IN/OUT + صور مرجعية + موجّه — tela (MiniMax H3) على كمبيوتر Windows هذا يولّد الفيديو."],["Your theme is saved in this browser.","تم حفظ السمة في هذا المتصفح."],["Your language is saved in this browser.","تم حفظ اللغة في هذا المتصفح."],["Mio (full background, animates while generating)","Mio (خلفية كاملة، تتحرك أثناء التوليد)"],["Simple cyber (no character)","سايبر بسيط (بدون شخصية)"],["Bright & simple","فاتح وبسيط"],["Pastel","باستيل"],["Matte black","أسود مطفي"],["saved in this browser","محفوظ في هذا المتصفح"],["Cyber (no character)","سايبر (بدون شخصية)"],["Noir","أسود"],["⚙ SETTINGS / Theme","⚙ الإعدادات / السمة"],["🌐 LANGUAGE","🌐 اللغة"],["Checking status…","جارٍ فحص الحالة…"],["Input","الإدخال"],["Prompt","الموجّه"],["Output & Queue","الإخراج وقائمة الانتظار"],["Normal (IN/OUT frame + reference images)","عادي (إطار IN/OUT + مراجع)"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 قفل الهوية (يثبّت الوجه والشعر والجسم من المراجع بقوة)"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V تتبع الحركة (الأول = فيديو المصدر، الباقي = شخصيات بديلة)"],["1st: source motion video","الأول: فيديو حركة المصدر"],["2nd onward: character images (max 8)","من الثاني: صور الشخصيات (حتى 8)"],["Keep the source video audio","الاحتفاظ بصوت فيديو المصدر"],["In each character description, write who in the source video they replace (e.g. ","في كل وصف شخصية اكتب من يستبدله في فيديو المصدر (مثال "],["IN frame","إطار IN"],["OUT frame","إطار OUT"],["Reference images (max 8)","صور مرجعية (حتى 8)"],["Normal = IN→OUT change, references guide the look","عادي = تغير IN→OUT، المراجع توجه المظهر"],["Identity lock = strongly fix face, hair & body from reference #1","الهوية = يثبّت وجه وشعر وجسم المرجع رقم 1 بقوة"],["V2V = trace the source motion & camera onto other characters","V2V = يتتبع الحركة والكاميرا إلى شخصيات أخرى"],["#1 = identity lock","رقم 1 = قفل الهوية"],["Simple idea (optional)","فكرة بسيطة (اختياري)"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","مثال: تلوّح مبتسمة في مقهى خادمات وتغمز في النهاية. الكاميرا تقترب ببطء."],["Conversion model (Ollama on this PC)","نموذج التحويل (Ollama على هذا الكمبيوتر)"],["Loading…","جارٍ التحميل…"],["✨ Convert to prompt","✨ تحويل إلى موجّه"],["Prompt (conversion result lands here; edit freely)","الموجّه (تظهر نتيجة التحويل هنا؛ حرّر بحرية)"],["Size","الحجم"],["Duration (1–30 s)","المدة (1–30 ث)"],["Seed","البذرة"],["▶ Generate","▶ توليد"],["➕ Add to queue","➕ إضافة إلى الانتظار"],["Idea","الفكرة"],["Convert & check","تحويل وفحص"],["Generate / queue","توليد / انتظار"],["Preview & download","معاينة وتنزيل"],["Access key (for conversion & generation)","مفتاح الوصول (للتحويل والتوليد)"],["Enter the access key","أدخل مفتاح الوصول"],["Finished videos appear in the job cards below with","تظهر الفيديوهات المنتهية في بطاقات المهام أدناه مع"],["preview + download.","معاينة + تنزيل."],["Queue","الانتظار"],["Your jobs","مهامك"],["Guide: ","دليل: "],["1024×576, ~5.2 s ≈ 130 s","1024×576، ~5.2 ث ≈ 130 ث"],["Generating","جارٍ التوليد"],["Converting prompt","جارٍ تحويل الموجّه"],["Idle — ready to generate","خامل — جاهز للتوليد"],["Status unavailable","الحالة غير متاحة"],["Cannot reach the server","تعذر الوصول إلى الخادم"],["queue ","انتظار "],[" jobs"," مهام"],["elapsed ","منقضي "],[" s"," ث"],["You can add jobs to the queue","يمكنك إضافة مهام إلى الانتظار"],["Ollama is converting. You can still queue jobs.","Ollama يحوّل الآن. يمكنك الإضافة إلى الانتظار."],["Enter an idea first","أدخل فكرة أولاً"],["Enter a prompt first","أدخل موجّهًا أولاً"],["Choose the source video first","اختر فيديو المصدر أولاً"],["Choose at least one character image","اختر صورة شخصية واحدة على الأقل"],["No Ollama model found (auto-start will be tried on conversion)","لم يتم العثور على نموذج Ollama (سيُحاول البدء التلقائي عند التحويل)"],["Could not list models (auto-start will be tried on conversion)","تعذر سرد النماذج (سيُحاول البدء التلقائي)"],["Converting… ","جارٍ التحويل… "],["first run takes longer to load the model","التشغيل الأول يستغرق تحميل النموذج وقتًا أطول"],["Conversion done (","اكتمل التحويل ("],[" ). Check it, then press “▶ Generate”."," ). افحص ثم اضغط «▶ توليد»."],["Conversion error: ","خطأ تحويل: "],["Cancel error: ","خطأ إلغاء: "],["Submit error: ","خطأ إرسال: "],["Queued. ","في الانتظار. "],[" job(s) ahead (position "," مهمة أمامك (الموضع "],["Generation started. You can queue more jobs while it runs.","بدأ التوليد. يمكنك إضافة المزيد أثناء التشغيل."],["Running","قيد التشغيل"],["Waiting #","انتظار رقم "],["Cancelled","تم الإلغاء"],["Cancel","إلغاء"],["Cancel this waiting job","إلغاء مهمة الانتظار هذه"],["Done","تم"],["Error","خطأ"],["⬇ Download video","⬇ تنزيل الفيديو"],["Log","السجل"],[" frames (24 fps)"," إطار (24 إطار/ث)"],[" character description (who they replace)"," وصف الشخصية (من يستبدله)"],["e.g. the ","مثال the "],["this UI","هذه الواجهة"],["another tela","tela آخر"],["Waiting to start","انتظار البدء"],["Model loaded · generating","تم تحميل النموذج · جارٍ التوليد"],["Decoding","فك الترميز"],["Loading model","تحميل النموذج"],["Analyzing prompt","تحليل الموجّه"],["Waiting for external generation","انتظار توليد خارجي"],["Waiting for external generation: ","انتظار توليد خارجي: "],["External generation finished — starting now","انتهى التوليد الخارجي — البدء الآن"],["Identity-lock mode (Ref2VA, reference #1 = person)","وضع الهوية (Ref2VA، المرجع رقم 1 = الشخص)"],["Added identity-lock wording (face, hair length, body)","أُضيف نص قفل الهوية (الوجه، طول الشعر، الجسم)"],["Ollama model unloaded: ","تم تفريغ نموذج Ollama: "],["tela render started","بدأ tela render"],["Wrong access key","مفتاح وصول خاطئ"],["Job not found","المهمة غير موجودة"],["Not finished yet","لم ينتهِ بعد"],["Not in the queue, so it cannot be cancelled","ليس في الانتظار، لا يمكن الإلغاء"],["Broken JSON","JSON تالف"],["An idea is required","الفكرة مطلوبة"],["Idea must be 4000 characters or less","يجب أن تكون الفكرة 4000 حرف أو أقل"],["A prompt is required","الموجّه مطلوب"],["V2V needs a source video first","V2V يحتاج فيديو مصدر أولاً"],["V2V needs at least one character image","V2V يحتاج صورة شخصية واحدة على الأقل"],["Queue is full (max ","الانتظار ممتلئ (حد أقصى "],["please wait a bit","انتظر قليلاً"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","تعذر الاتصال بـ Ollama. شغّل Ollama على هذا الكمبيوتر وحاول مجددًا."],["Ollama returned an empty reply. Convert again.","أعاد Ollama ردًا فارغًا. حوّل مجددًا."],[" is not on this PC. Available: "," غير موجود على هذا الكمبيوتر. المتاح: "],["Model ","النموذج "],["tela exit code ","رمز خروج tela "],[". Check the end of the log.",". افحص نهاية السجل."],["Mode","الوضع"],["Settings","الإعدادات"],["💾 SAVE FOLDER","💾 مجلد الحفظ"],["Clear","مسح"],["e.g. D:\\tela\\outputs (empty = job folder only)","مثال D:\\\\tela\\\\outputs (فارغ = مجلد المهمة فقط)"],["Finished videos/images are also copied here (saved in this browser)","تُنسخ الفيديوهات/الصور المنتهية إلى هنا أيضًا (محفوظ في هذا المتصفح)"],["System","النظام"],["Upscale","تكبير"],["Video / image file","ملف فيديو / صورة"],["Scale","المقياس"],["Fit FHD (long edge 1920)","ملاءمة FHD (الحافة الطويلة 1920)"],["⬆ Upscale","⬆ تكبير"],["Choose a video/image to upscale","اختر فيديو/صورة للتكبير"],["Upscale started","بدأ التكبير"],["Preparing upscale","تحضير التكبير"],["Extracting frames","استخراج الإطارات"],["Upscaling","جارٍ التكبير"],["Re-encoding","إعادة الترميز"],["Copied to save folder: ","نُسخ إلى مجلد الحفظ: "],["Save-folder copy failed (job itself done): ","فشل النسخ إلى مجلد الحفظ (المهمة نفسها تمت): "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","Real-CUGAN غير موجود على هذا الكمبيوتر. افحص D:\\\\tela\\\\tools\\\\realcugan"],["Source finished job not found","لم يتم العثور على مهمة مصدر منتهية"],["Upscale source must be a video or image file","يجب أن يكون مصدر التكبير فيديو أو صورة"],["File must be 200 MB or less","يجب أن يكون الملف 200 MB أو أقل"],["Invalid save-folder path","مسار مجلد الحفظ غير صالح"],["Save folder must be an absolute path like D:\\tela\\outputs","يجب أن يكون مجلد الحفظ مسارًا مطلقًا مثل D:\\\\tela\\\\outputs"],["Save folder cannot contain ..","لا يمكن أن يحتوي مجلد الحفظ على .."],["Idle — ready","خامل — جاهز"],["Converting","جارٍ التحويل"],["⬇ Download image","⬇ تنزيل الصورة"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.",") إضافة تفاصيل الملابس/الشعر بجانب اليسار/اليمين تقلل الخلط. يمكن ترك الموجّه فارغًا. المدة تتبع فيديو المصدر."],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change."," (يُحتفظ بالوجه وطول الشعر والجسم)؛ من الثاني = الملابس / الأدوات / الخلفية. مع إطاري IN→OUT تتجه الحركة نحو ذلك التغير."],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","يعمل التحويل على Ollama (نموذج لغوي محلي) على هذا الكمبيوتر — لا يُرسل شيء للخارج. يُفرّغ النموذج من VRAM عند بدء التوليد."],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s)."," (مقاس). المدد الأطول تستغرق وقتًا أكثر وتخاطر بانهيار أكبر (خاصة فوق 15 ث)."],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","حتى أثناء التوليد، أضف المهمة التالية بـ«➕ إضافة إلى الانتظار» — تعمل المهام تلقائيًا بالترتيب (حتى 20 انتظارًا، قابلة للإلغاء). إذا كان ComfyUI أو tela آخر مشغولاً، تنتظر مهمتك."],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","آخر ~دقيقتين (تحديث كل ثانيتين). يقفز GPU/VRAM أثناء التوليد."],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","كبّر الفيديو/الصور بـ Real-CUGAN (MIT، مهيأ للأنمي). زر «⬆ تكبير» على بطاقة منتهية يستخدم نفس المقياس."],["▶ Generate continuation","▶ إنشاء التكملة"],["🔗 Extend","🔗 تمديد"],["Next movement (prompt, editable)","الحركة التالية (موجه قابل للتحرير)"],["e.g. Slowly turn back and wave a little","مثال: الاستدارة ببطء والتلويح قليلًا"],["Repeat","تكرار"],["+1 per segment","+1 لكل مقطع"],["Join into one video at the end","الدمج في فيديو واحد في النهاية"],["🎞 Use storyboard cuts as segment prompts","🎞 استخدام لقطات القصة المصورة كموجهات"],["Select a finished video to extend it (up to 10 segments total).","اختر فيديو مكتملًا لتمديده (حتى 10 مقاطع)."],["Identity lock carried over","تم توريث الهوية"],["Settings carried over","تم توريث الإعدادات"],["Retake this segment","إعادة هذا المقطع"],["Remove","إزالة"],["Join into one and export","الدمج في واحد والتصدير"],["Seam","الوصلة"],["Retake recommended","يُنصح بالإعادة"],["Queued the continuation","تمت إضافة التكملة إلى القائمة"],["Segment","مقطع"],["Show","عرض"]],"hi":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","IN/OUT फ्रेम + संदर्भ छवियाँ + प्रॉम्प्ट — इस Windows PC पर tela (MiniMax H3) आपका वीडियो बनाता है।"],["Your theme is saved in this browser.","आपकी थीम इस ब्राउज़र में सहेजी गई है।"],["Your language is saved in this browser.","आपकी भाषा इस ब्राउज़र में सहेजी गई है।"],["Mio (full background, animates while generating)","Mio (पूरी पृष्ठभूमि, जनरेट करते समय एनिमेट)"],["Simple cyber (no character)","सरल साइबर (कोई कैरेक्टर नहीं)"],["Bright & simple","हल्का और सरल"],["Pastel","पेस्टल"],["Matte black","मैट काला"],["saved in this browser","इस ब्राउज़र में सहेजा गया"],["Cyber (no character)","साइबर (कोई कैरेक्टर नहीं)"],["Noir","नोयर"],["⚙ SETTINGS / Theme","⚙ सेटिंग्स / थीम"],["🌐 LANGUAGE","🌐 भाषा"],["Checking status…","स्थिति जाँच रहे हैं…"],["Input","इनपुट"],["Prompt","प्रॉम्प्ट"],["Output & Queue","आउटपुट और कतार"],["Normal (IN/OUT frame + reference images)","सामान्य (IN/OUT फ्रेम + संदर्भ)"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 पहचान लॉक (संदर्भों से चेहरा, बाल और शरीर मजबूती से स्थिर करें)"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V मोशन ट्रेस (पहला = स्रोत वीडियो, बाकी = बदलने वाले कैरेक्टर)"],["1st: source motion video","पहला: स्रोत मोशन वीडियो"],["2nd onward: character images (max 8)","दूसरे से: कैरेक्टर छवियाँ (अधिकतम 8)"],["Keep the source video audio","स्रोत वीडियो का ऑडियो रखें"],["In each character description, write who in the source video they replace (e.g. ","हर कैरेक्टर विवरण में लिखें कि वह स्रोत वीडियो में किसे बदलता है (उदा. "],["IN frame","IN फ्रेम"],["OUT frame","OUT फ्रेम"],["Reference images (max 8)","संदर्भ छवियाँ (अधिकतम 8)"],["Normal = IN→OUT change, references guide the look","सामान्य = IN→OUT बदलाव, संदर्भ लुक गाइड करते हैं"],["Identity lock = strongly fix face, hair & body from reference #1","पहचान = संदर्भ #1 का चेहरा, बाल और शरीर मजबूती से स्थिर करें"],["V2V = trace the source motion & camera onto other characters","V2V = मोशन और कैमरा दूसरे कैरेक्टरों पर ट्रेस"],["#1 = identity lock","#1 = पहचान लॉक"],["Simple idea (optional)","सरल आइडिया (वैकल्पिक)"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","उदा.: वह मेड कैफ़े में मुस्कुराकर हाथ हिलाती है और अंत में आँख मारती है। कैमरा धीरे-धीरे पास आता है।"],["Conversion model (Ollama on this PC)","रूपांतरण मॉडल (इस PC पर Ollama)"],["Loading…","लोड हो रहा है…"],["✨ Convert to prompt","✨ प्रॉम्प्ट में बदलें"],["Prompt (conversion result lands here; edit freely)","प्रॉम्प्ट (रूपांतरण परिणाम यहाँ आएगा; स्वतंत्र रूप से संपादित करें)"],["Size","आकार"],["Duration (1–30 s)","अवधि (1–30 से)"],["Seed","सीड"],["▶ Generate","▶ जनरेट करें"],["➕ Add to queue","➕ कतार में जोड़ें"],["Idea","आइडिया"],["Convert & check","बदलें और जाँचें"],["Generate / queue","जनरेट / कतार"],["Preview & download","पूर्वावलोकन और डाउनलोड"],["Access key (for conversion & generation)","एक्सेस कुंजी (रूपांतरण और जनरेशन के लिए)"],["Enter the access key","एक्सेस कुंजी डालें"],["Finished videos appear in the job cards below with","पूरे हुए वीडियो नीचे जॉब कार्ड में"],["preview + download.","पूर्वावलोकन + डाउनलोड के साथ दिखेंगे।"],["Queue","कतार"],["Your jobs","आपके जॉब"],["Guide: ","मार्गदर्शक: "],["1024×576, ~5.2 s ≈ 130 s","1024×576, ~5.2 से ≈ 130 से"],["Generating","जनरेट हो रहा है"],["Converting prompt","प्रॉम्प्ट बदल रहे हैं"],["Idle — ready to generate","खाली — जनरेट के लिए तैयार"],["Status unavailable","स्थिति उपलब्ध नहीं"],["Cannot reach the server","सर्वर तक नहीं पहुँच सके"],["queue ","कतार "],[" jobs"," जॉब"],["elapsed ","बीता "],[" s"," से"],["You can add jobs to the queue","आप जॉब कतार में जोड़ सकते हैं"],["Ollama is converting. You can still queue jobs.","Ollama बदल रहा है। आप फिर भी कतार में जोड़ सकते हैं।"],["Enter an idea first","पहले आइडिया डालें"],["Enter a prompt first","पहले प्रॉम्प्ट डालें"],["Choose the source video first","पहले स्रोत वीडियो चुनें"],["Choose at least one character image","कम से कम एक कैरेक्टर छवि चुनें"],["No Ollama model found (auto-start will be tried on conversion)","कोई Ollama मॉडल नहीं मिला (रूपांतरण पर ऑटो-स्टार्ट आज़माया जाएगा)"],["Could not list models (auto-start will be tried on conversion)","मॉडल सूची नहीं मिल सकी (ऑटो-स्टार्ट आज़माया जाएगा)"],["Converting… ","बदल रहे हैं… "],["first run takes longer to load the model","पहली बार मॉडल लोड में ज़्यादा समय लगता है"],["Conversion done (","रूपांतरण पूरा ("],[" ). Check it, then press “▶ Generate”."," ). जाँचकर “▶ जनरेट करें” दबाएँ।"],["Conversion error: ","रूपांतरण त्रुटि: "],["Cancel error: ","रद्द त्रुटि: "],["Submit error: ","जमा त्रुटि: "],["Queued. ","कतार में। "],[" job(s) ahead (position "," जॉब आगे हैं (स्थिति "],["Generation started. You can queue more jobs while it runs.","जनरेशन शुरू। चलते समय और जोड़ सकते हैं।"],["Running","चल रहा है"],["Waiting #","प्रतीक्षा #"],["Cancelled","रद्द"],["Cancel","रद्द करें"],["Cancel this waiting job","इस प्रतीक्षा जॉब को रद्द करें"],["Done","पूरा"],["Error","त्रुटि"],["⬇ Download video","⬇ वीडियो डाउनलोड करें"],["Log","लॉग"],[" frames (24 fps)"," फ्रेम (24 fps)"],[" character description (who they replace)"," कैरेक्टर विवरण (किसे बदलता है)"],["e.g. the ","उदा. the "],["this UI","यह UI"],["another tela","दूसरा tela"],["Waiting to start","शुरू होने की प्रतीक्षा"],["Model loaded · generating","मॉडल लोड · जनरेट हो रहा है"],["Decoding","डीकोड हो रहा है"],["Loading model","मॉडल लोड हो रहा है"],["Analyzing prompt","प्रॉम्प्ट विश्लेषण"],["Waiting for external generation","बाहरी जनरेशन की प्रतीक्षा"],["Waiting for external generation: ","बाहरी जनरेशन की प्रतीक्षा: "],["External generation finished — starting now","बाहरी जनरेशन खत्म — अब शुरू"],["Identity-lock mode (Ref2VA, reference #1 = person)","पहचान मोड (Ref2VA, संदर्भ #1 = व्यक्ति)"],["Added identity-lock wording (face, hair length, body)","पहचान लॉक पाठ जोड़ा गया (चेहरा, बालों की लंबाई, शरीर)"],["Ollama model unloaded: ","Ollama मॉडल अनलोड: "],["tela render started","tela render शुरू"],["Wrong access key","गलत एक्सेस कुंजी"],["Job not found","जॉब नहीं मिला"],["Not finished yet","अभी पूरा नहीं"],["Not in the queue, so it cannot be cancelled","कतार में नहीं है, रद्द नहीं हो सकता"],["Broken JSON","JSON खराब है"],["An idea is required","आइडिया आवश्यक है"],["Idea must be 4000 characters or less","आइडिया 4000 अक्षर या कम होना चाहिए"],["A prompt is required","प्रॉम्प्ट आवश्यक है"],["V2V needs a source video first","V2V को पहले स्रोत वीडियो चाहिए"],["V2V needs at least one character image","V2V को कम से कम एक कैरेक्टर छवि चाहिए"],["Queue is full (max ","कतार भरी है (अधिकतम "],["please wait a bit","थोड़ा प्रतीक्षा करें"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","Ollama से कनेक्ट नहीं हो सका। इस PC पर Ollama शुरू करके फिर कोशिश करें।"],["Ollama returned an empty reply. Convert again.","Ollama ने खाली जवाब दिया। फिर बदलें।"],[" is not on this PC. Available: "," इस PC पर नहीं है। उपलब्ध: "],["Model ","मॉडल "],["tela exit code ","tela एग्ज़िट कोड "],[". Check the end of the log.",". लॉग का अंत जाँचें।"],["Mode","मोड"],["Settings","सेटिंग्स"],["💾 SAVE FOLDER","💾 सहेजने का फ़ोल्डर"],["Clear","साफ़ करें"],["e.g. D:\\tela\\outputs (empty = job folder only)","उदा. D:\\\\tela\\\\outputs (खाली = केवल जॉब फ़ोल्डर)"],["Finished videos/images are also copied here (saved in this browser)","पूरे वीडियो/छवियाँ यहाँ भी कॉपी होती हैं (इस ब्राउज़र में सहेजा गया)"],["System","सिस्टम"],["Upscale","अपस्केल"],["Video / image file","वीडियो / छवि फ़ाइल"],["Scale","स्केल"],["Fit FHD (long edge 1920)","FHD फिट (लंबा किनारा 1920)"],["⬆ Upscale","⬆ अपस्केल"],["Choose a video/image to upscale","अपस्केल के लिए वीडियो/छवि चुनें"],["Upscale started","अपस्केल शुरू"],["Preparing upscale","अपस्केल तैयारी"],["Extracting frames","फ्रेम निकाल रहे हैं"],["Upscaling","अपस्केल हो रहा है"],["Re-encoding","फिर एन्कोड"],["Copied to save folder: ","सहेजने के फ़ोल्डर में कॉपी: "],["Save-folder copy failed (job itself done): ","सहेजने के फ़ोल्डर में कॉपी विफल (जॉब खुद पूरा): "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","Real-CUGAN इस PC पर नहीं है। D:\\\\tela\\\\tools\\\\realcugan जाँचें"],["Source finished job not found","स्रोत पूरा जॉब नहीं मिला"],["Upscale source must be a video or image file","अपस्केल स्रोत वीडियो या छवि फ़ाइल होना चाहिए"],["File must be 200 MB or less","फ़ाइल 200 MB या कम होनी चाहिए"],["Invalid save-folder path","सहेजने के फ़ोल्डर का पथ अमान्य"],["Save folder must be an absolute path like D:\\tela\\outputs","सहेजने का फ़ोल्डर D:\\\\tela\\\\outputs जैसा निरपेक्ष पथ होना चाहिए"],["Save folder cannot contain ..","सहेजने के फ़ोल्डर में .. नहीं हो सकता"],["Idle — ready","खाली — तैयार"],["Converting","बदल रहे हैं"],["⬇ Download image","⬇ छवि डाउनलोड करें"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.",") बाएँ/दाएँ के अलावा कपड़े/बाल का विवरण जोड़ने से भ्रम कम होता है। प्रॉम्प्ट खाली छोड़ सकते हैं। अवधि स्रोत वीडियो के अनुसार होती है।"],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change."," (चेहरा, बालों की लंबाई और शरीर बना रहता है); दूसरे से = पोशाक / सामान / पृष्ठभूमि। IN→OUT फ्रेम के साथ गति उस बदलाव की ओर जाती है।"],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","रूपांतरण इस PC पर Ollama (स्थानीय LLM) पर चलता है — कुछ बाहर नहीं भेजा जाता। जनरेशन शुरू होने पर LLM VRAM से उतर जाता है।"],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s)."," (मापा गया)। लंबी अवधि में ज़्यादा समय और टूटने का जोखिम होता है (खासकर 15 से से ज़्यादा)।"],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","जनरेट करते समय भी “➕ कतार में जोड़ें” से अगला जॉब जोड़ें — जॉब क्रम से अपने आप चलते हैं (अधिकतम 20 प्रतीक्षा, रद्द संभव)। ComfyUI या दूसरा tela व्यस्त हो तो आपका जॉब प्रतीक्षा करता है।"],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","पिछले ~2 मिनट (हर 2 से अपडेट)। जनरेट करते समय GPU/VRAM बढ़ जाते हैं।"],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","Real-CUGAN (MIT, एनीमे-ट्यून) से वीडियो/छवियाँ अपस्केल करें। पूरे जॉब कार्ड का “⬆ अपस्केल” बटन वही स्केल चलाता है।"],["▶ Generate continuation","▶ आगे का भाग बनाएं"],["🔗 Extend","🔗 बढ़ाएं"],["Next movement (prompt, editable)","अगली गति (प्रॉम्प्ट, संपादन योग्य)"],["e.g. Slowly turn back and wave a little","उदा. धीरे से मुड़कर हल्का हाथ हिलाना"],["Repeat","दोहराएं"],["+1 per segment","प्रति खंड +1"],["Join into one video at the end","अंत में एक वीडियो में जोड़ें"],["🎞 Use storyboard cuts as segment prompts","🎞 स्टोरीबोर्ड कट को खंड प्रॉम्प्ट बनाएं"],["Select a finished video to extend it (up to 10 segments total).","बढ़ाने के लिए तैयार वीडियो चुनें (कुल अधिकतम 10 खंड)।"],["Identity lock carried over","पहचान आगे बढ़ी"],["Settings carried over","सेटिंग आगे बढ़ी"],["Retake this segment","केवल यह खंड फिर बनाएं"],["Remove","हटाएं"],["Join into one and export","एक में जोड़कर निर्यात करें"],["Seam","जोड़"],["Retake recommended","फिर बनाना अनुशंसित"],["Queued the continuation","आगे का भाग कतार में डाला"],["Segment","खंड"],["Show","दिखाएं"]]};
const LANGS=["ja","en","zh-CN","zh-TW","ko","es","fr","de","pt-BR","ru","ar","hi"];
const EN_SORTED=[...EN_MAP].sort((a,b)=>b[0].length-a[0].length);
const TRANS_EXTRA={"zh-CN": [["📁 Browse", "📁 选择"], ["Choose save folder", "选择保存文件夹"], ["⬆ Up", "⬆ 上一级"], ["💽 Drives", "💽 驱动器"], ["Cancel", "取消"], ["Select this folder", "选择此文件夹"], ["No folders", "没有文件夹"], ["Cannot open folder", "无法打开文件夹"]], "zh-TW": [["📁 Browse", "📁 選擇"], ["Choose save folder", "選擇儲存資料夾"], ["⬆ Up", "⬆ 上一層"], ["💽 Drives", "💽 磁碟機"], ["Cancel", "取消"], ["Select this folder", "選擇此資料夾"], ["No folders", "沒有資料夾"], ["Cannot open folder", "無法開啟資料夾"]], "ko": [["📁 Browse", "📁 선택"], ["Choose save folder", "저장 폴더 선택"], ["⬆ Up", "⬆ 위로"], ["💽 Drives", "💽 드라이브"], ["Cancel", "취소"], ["Select this folder", "이 폴더 선택"], ["No folders", "폴더 없음"], ["Cannot open folder", "폴더를 열 수 없음"]], "es": [["📁 Browse", "📁 Examinar"], ["Choose save folder", "Elegir carpeta de guardado"], ["⬆ Up", "⬆ Subir"], ["💽 Drives", "💽 Unidades"], ["Cancel", "Cancelar"], ["Select this folder", "Seleccionar esta carpeta"], ["No folders", "Sin carpetas"], ["Cannot open folder", "No se puede abrir la carpeta"]], "fr": [["📁 Browse", "📁 Parcourir"], ["Choose save folder", "Choisir le dossier d’enregistrement"], ["⬆ Up", "⬆ Parent"], ["💽 Drives", "💽 Lecteurs"], ["Cancel", "Annuler"], ["Select this folder", "Sélectionner ce dossier"], ["No folders", "Aucun dossier"], ["Cannot open folder", "Impossible d’ouvrir le dossier"]], "de": [["📁 Browse", "📁 Durchsuchen"], ["Choose save folder", "Speicherordner wählen"], ["⬆ Up", "⬆ Nach oben"], ["💽 Drives", "💽 Laufwerke"], ["Cancel", "Abbrechen"], ["Select this folder", "Diesen Ordner wählen"], ["No folders", "Keine Ordner"], ["Cannot open folder", "Ordner kann nicht geöffnet werden"]], "pt-BR": [["📁 Browse", "📁 Procurar"], ["Choose save folder", "Escolher pasta de salvamento"], ["⬆ Up", "⬆ Subir"], ["💽 Drives", "💽 Unidades"], ["Cancel", "Cancelar"], ["Select this folder", "Selecionar esta pasta"], ["No folders", "Sem pastas"], ["Cannot open folder", "Não foi possível abrir a pasta"]], "ru": [["📁 Browse", "📁 Обзор"], ["Choose save folder", "Выбрать папку сохранения"], ["⬆ Up", "⬆ Вверх"], ["💽 Drives", "💽 Диски"], ["Cancel", "Отмена"], ["Select this folder", "Выбрать эту папку"], ["No folders", "Нет папок"], ["Cannot open folder", "Не удаётся открыть папку"]], "ar": [["📁 Browse", "📁 تصفح"], ["Choose save folder", "اختيار مجلد الحفظ"], ["⬆ Up", "⬆ لأعلى"], ["💽 Drives", "💽 محركات الأقراص"], ["Cancel", "إلغاء"], ["Select this folder", "اختيار هذا المجلد"], ["No folders", "لا توجد مجلدات"], ["Cannot open folder", "تعذر فتح المجلد"]], "hi": [["📁 Browse", "📁 चुनें"], ["Choose save folder", "सहेजने का फ़ोल्डर चुनें"], ["⬆ Up", "⬆ ऊपर"], ["💽 Drives", "💽 ड्राइव"], ["Cancel", "रद्द करें"], ["Select this folder", "यह फ़ोल्डर चुनें"], ["No folders", "कोई फ़ोल्डर नहीं"], ["Cannot open folder", "फ़ोल्डर नहीं खोल सके"]]};
const TRANS_STORYBOARD={"zh-CN":[["Drag images on the left, write short descriptions on the right. Convert the cuts to a prompt, then generate with “▶ Generate”.","左侧拖入图片，右侧写简短说明。将分镜转换为提示词，然后用“▶ Generate”生成。"],["Converting to prompt…","正在转换为提示词…"],["Converted to prompt (","已转换为提示词（"],["Could not convert to prompt: ","无法转换为提示词："],["Converted to prompt from descriptions, time ranges and cinema choices","已根据说明、时间区间和电影指定转换为提示词"],["Ollama conversion failed, so converted directly from the descriptions: ","Ollama 转换失败，因此直接根据说明转换为提示词："],["Ollama conversion (","Ollama 转换（"],[") + fixed storyboard block",") + 固定分镜块"]],"zh-TW":[["Drag images on the left, write short descriptions on the right. Convert the cuts to a prompt, then generate with “▶ Generate”.","左側拖入圖片，右側寫簡短說明。將分鏡轉換為提示詞，然後用「▶ Generate」生成。"],["Converting to prompt…","正在轉換為提示詞…"],["Converted to prompt (","已轉換為提示詞（"],["Could not convert to prompt: ","無法轉換為提示詞："],["Converted to prompt from descriptions, time ranges and cinema choices","已根據說明、時間區間和電影指定轉換為提示詞"],["Ollama conversion failed, so converted directly from the descriptions: ","Ollama 轉換失敗，因此直接根據說明轉換為提示詞："],["Ollama conversion (","Ollama 轉換（"],[") + fixed storyboard block",") + 固定分鏡區塊"]],"ko":[["Drag images on the left, write short descriptions on the right. Convert the cuts to a prompt, then generate with “▶ Generate”.","왼쪽에 이미지를 드래그하고 오른쪽에 간단한 설명을 입력하세요. 컷을 프롬프트로 변환한 뒤 “▶ Generate”로 생성하세요."],["Converting to prompt…","프롬프트로 변환 중…"],["Converted to prompt (","프롬프트로 변환했습니다 ("],["Could not convert to prompt: ","프롬프트로 변환할 수 없습니다: "],["Converted to prompt from descriptions, time ranges and cinema choices","설명, 시간 구간, 시네마 지정에서 프롬프트로 변환했습니다"],["Ollama conversion failed, so converted directly from the descriptions: ","Ollama 변환에 실패해 설명에서 직접 프롬프트로 변환했습니다: "],["Ollama conversion (","Ollama 변환 ("],[") + fixed storyboard block",") + 고정 스토리보드 블록"]],"es":[["Drag images on the left, write short descriptions on the right. Convert the cuts to a prompt, then generate with “▶ Generate”.","Arrastra imágenes a la izquierda y escribe descripciones breves a la derecha. Convierte los cortes a prompt y genera con «▶ Generate»."],["Converting to prompt…","Convirtiendo a prompt…"],["Converted to prompt (","Convertido a prompt ("],["Could not convert to prompt: ","No se pudo convertir a prompt: "],["Converted to prompt from descriptions, time ranges and cinema choices","Convertido a prompt desde descripciones, intervalos de tiempo y ajustes de cine"],["Ollama conversion failed, so converted directly from the descriptions: ","La conversión de Ollama falló, así que se convirtió directamente desde las descripciones: "],["Ollama conversion (","Conversión de Ollama ("],[") + fixed storyboard block",") + bloque fijo de storyboard"]],"fr":[["Drag images on the left, write short descriptions on the right. Convert the cuts to a prompt, then generate with “▶ Generate”.","Glissez les images à gauche, écrivez de courtes descriptions à droite. Convertissez les plans en prompt, puis générez avec « ▶ Generate »."],["Converting to prompt…","Conversion en prompt…"],["Converted to prompt (","Converti en prompt ("],["Could not convert to prompt: ","Impossible de convertir en prompt : "],["Converted to prompt from descriptions, time ranges and cinema choices","Converti en prompt à partir des descriptions, plages de temps et réglages cinéma"],["Ollama conversion failed, so converted directly from the descriptions: ","La conversion Ollama a échoué, conversion directe depuis les descriptions : "],["Ollama conversion (","Conversion Ollama ("],[") + fixed storyboard block",") + bloc storyboard fixe"]],"de":[["Drag images on the left, write short descriptions on the right. Convert the cuts to a prompt, then generate with “▶ Generate”.","Bilder links hineinziehen, rechts kurze Beschreibungen schreiben. Schnitte in einen Prompt umwandeln und mit „▶ Generate“ generieren."],["Converting to prompt…","In Prompt umwandeln…"],["Converted to prompt (","In Prompt umgewandelt ("],["Could not convert to prompt: ","Konnte nicht in Prompt umwandeln: "],["Converted to prompt from descriptions, time ranges and cinema choices","Aus Beschreibungen, Zeitbereichen und Cinema-Einstellungen in Prompt umgewandelt"],["Ollama conversion failed, so converted directly from the descriptions: ","Ollama-Umwandlung fehlgeschlagen, daher direkt aus den Beschreibungen umgewandelt: "],["Ollama conversion (","Ollama-Umwandlung ("],[") + fixed storyboard block",") + fester Storyboard-Block"]],"pt-BR":[["Drag images on the left, write short descriptions on the right. Convert the cuts to a prompt, then generate with “▶ Generate”.","Arraste imagens à esquerda e escreva descrições curtas à direita. Converta os cortes em prompt e gere com “▶ Generate”."],["Converting to prompt…","Convertendo em prompt…"],["Converted to prompt (","Convertido em prompt ("],["Could not convert to prompt: ","Não foi possível converter em prompt: "],["Converted to prompt from descriptions, time ranges and cinema choices","Convertido em prompt a partir de descrições, intervalos de tempo e ajustes de cinema"],["Ollama conversion failed, so converted directly from the descriptions: ","A conversão do Ollama falhou, então converteu diretamente das descrições: "],["Ollama conversion (","Conversão do Ollama ("],[") + fixed storyboard block",") + bloco fixo de storyboard"]],"ru":[["Drag images on the left, write short descriptions on the right. Convert the cuts to a prompt, then generate with “▶ Generate”.","Перетащите изображения слева и напишите краткие описания справа. Преобразуйте кадры в промпт и генерируйте кнопкой «▶ Generate»."],["Converting to prompt…","Преобразование в промпт…"],["Converted to prompt (","Преобразовано в промпт ("],["Could not convert to prompt: ","Не удалось преобразовать в промпт: "],["Converted to prompt from descriptions, time ranges and cinema choices","Преобразовано в промпт из описаний, временных диапазонов и кинонастроек"],["Ollama conversion failed, so converted directly from the descriptions: ","Преобразование Ollama не удалось, поэтому преобразовано напрямую из описаний: "],["Ollama conversion (","Преобразование Ollama ("],[") + fixed storyboard block",") + фиксированный блок раскадровки"]],"ar":[["Drag images on the left, write short descriptions on the right. Convert the cuts to a prompt, then generate with “▶ Generate”.","اسحب الصور إلى اليسار واكتب وصفًا قصيرًا على اليمين. حوّل اللقطات إلى موجّه ثم أنشئ باستخدام «▶ Generate»."],["Converting to prompt…","جارٍ التحويل إلى موجّه…"],["Converted to prompt (","تم التحويل إلى موجّه ("],["Could not convert to prompt: ","تعذّر التحويل إلى موجّه: "],["Converted to prompt from descriptions, time ranges and cinema choices","تم التحويل إلى موجّه من الأوصاف والنطاقات الزمنية وإعدادات السينما"],["Ollama conversion failed, so converted directly from the descriptions: ","فشل تحويل Ollama، فتم التحويل مباشرة من الأوصاف: "],["Ollama conversion (","تحويل Ollama ("],[") + fixed storyboard block",") + كتلة لوحة قصة ثابتة"]],"hi":[["Drag images on the left, write short descriptions on the right. Convert the cuts to a prompt, then generate with “▶ Generate”.","बाईं ओर छवियाँ ड्रैग करें, दाईं ओर छोटा विवरण लिखें। कट्स को प्रॉम्प्ट में बदलें, फिर “▶ Generate” से बनाएँ।"],["Converting to prompt…","प्रॉम्प्ट में बदला जा रहा है…"],["Converted to prompt (","प्रॉम्प्ट में बदल दिया ("],["Could not convert to prompt: ","प्रॉम्प्ट में नहीं बदल सके: "],["Converted to prompt from descriptions, time ranges and cinema choices","विवरण, समय-सीमा और सिनेमा सेटिंग से प्रॉम्प्ट में बदला गया"],["Ollama conversion failed, so converted directly from the descriptions: ","Ollama रूपांतरण विफल रहा, इसलिए विवरण से सीधे बदला गया: "],["Ollama conversion (","Ollama रूपांतरण ("],[") + fixed storyboard block",") + निश्चित स्टोरीबोर्ड ब्लॉक"]]};
const TRANS_AUDIO={"zh-CN": [["🎙 Include voice", "🎙 加入语音"], ["🔊 Include sound effects", "🔊 加入音效"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "两者都关＝无声。也可以只选语音或只选音效。V2V 时关掉其中一项将不复用源音频，只生成所选声音。"], ["Audio", "音频"]], "zh-TW": [["🎙 Include voice", "🎙 加入語音"], ["🔊 Include sound effects", "🔊 加入音效"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "兩者都關＝無聲。也可以只選語音或只選音效。V2V 時關掉其中一項將不複用來源音訊，只生成所選聲音。"], ["Audio", "音訊"]], "ko": [["🎙 Include voice", "🎙 음성 넣기"], ["🔊 Include sound effects", "🔊 효과음 넣기"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "둘 다 끄면 무음입니다. 음성만/효과음만도 선택할 수 있습니다. V2V에서 하나를 끄면 원본 오디오를 재사용하지 않고 선택한 소리만 생성합니다."], ["Audio", "오디오"]], "es": [["🎙 Include voice", "🎙 Incluir voz"], ["🔊 Include sound effects", "🔊 Incluir efectos de sonido"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "Ambos desactivados = silencio. También puedes elegir solo voz o solo efectos. En V2V con uno desactivado, el audio original no se reutiliza: solo se genera el sonido seleccionado."], ["Audio", "Audio"]], "fr": [["🎙 Include voice", "🎙 Inclure la voix"], ["🔊 Include sound effects", "🔊 Inclure les effets sonores"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "Les deux désactivés = silence. Voix seule ou effets seuls sont aussi possibles. En V2V avec l’un désactivé, l’audio source n’est pas réutilisé : seul le son sélectionné est généré."], ["Audio", "Audio"]], "de": [["🎙 Include voice", "🎙 Stimme einfügen"], ["🔊 Include sound effects", "🔊 Soundeffekte einfügen"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "Beides aus = stumm. Nur Stimme oder nur Soundeffekte geht auch. Bei V2V mit einer Option aus wird der Originalton nicht wiederverwendet – nur der gewählte Ton wird erzeugt."], ["Audio", "Audio"]], "pt-BR": [["🎙 Include voice", "🎙 Incluir voz"], ["🔊 Include sound effects", "🔊 Incluir efeitos sonoros"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "Ambos desligados = silêncio. Só voz ou só efeitos também funciona. No V2V com um desligado, o áudio original não é reutilizado — só o som selecionado é gerado."], ["Audio", "Áudio"]], "ru": [["🎙 Include voice", "🎙 Добавить голос"], ["🔊 Include sound effects", "🔊 Добавить звуковые эффекты"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "Оба выключены = тишина. Можно выбрать только голос или только эффекты. В V2V при одном выключенном исходный звук не используется — генерируется только выбранный звук."], ["Audio", "Аудио"]], "ar": [["🎙 Include voice", "🎙 تضمين الصوت"], ["🔊 Include sound effects", "🔊 تضمين المؤثرات الصوتية"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "إيقاف كليهما = صامت. يمكن اختيار الصوت فقط أو المؤثرات فقط. في V2V عند إيقاف أحدهما لا يُعاد استخدام الصوت الأصلي، بل يُولَّد الصوت المحدد فقط."], ["Audio", "الصوت"]], "hi": [["🎙 Include voice", "🎙 आवाज़ शामिल करें"], ["🔊 Include sound effects", "🔊 ध्वनि प्रभाव शामिल करें"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "दोनों बंद = मौन। केवल आवाज़ या केवल ध्वनि प्रभाव भी चुन सकते हैं। V2V में एक बंद होने पर मूल ऑडियो दोबारा उपयोग नहीं होता — केवल चुनी हुई ध्वनि बनती है।"], ["Audio", "ऑडियो"]]};
for(const k in TRANS_AUDIO){TRANS[k]=(TRANS[k]||[]).concat(TRANS_AUDIO[k])}
for(const k in TRANS_EXTRA){TRANS[k]=(TRANS[k]||[]).concat(TRANS_EXTRA[k])}
for(const k in TRANS_STORYBOARD){TRANS[k]=(TRANS[k]||[]).concat(TRANS_STORYBOARD[k])}
const TRANS_DIALOGUE={"zh-CN":[["Drag images on the left; on the right write a short description and optional dialogue (may be empty). Convert the cuts to a prompt, then generate with “▶ Generate”.","左侧拖入图片，右侧写简短说明和台词（可留空）。将分镜转换为提示词，然后用“▶ Generate”生成。"],["Short description (e.g. a woman smiles beside a bottle in a white studio)","简短说明（例：白色影棚里女性模特在瓶子旁微笑）"],["💬 Dialogue (optional, may be empty; spoken in Japanese, e.g. 「行くぞ！」)","💬 台词（可选，可留空；用日语说出，例：「行くぞ！」）"]],
"zh-TW":[["Drag images on the left; on the right write a short description and optional dialogue (may be empty). Convert the cuts to a prompt, then generate with “▶ Generate”.","左側拖入圖片，右側寫簡短說明和台詞（可留空）。將分鏡轉換為提示詞，然後用「▶ Generate」生成。"],["Short description (e.g. a woman smiles beside a bottle in a white studio)","簡短說明（例：白色攝影棚裡女性模特在瓶子旁微笑）"],["💬 Dialogue (optional, may be empty; spoken in Japanese, e.g. 「行くぞ！」)","💬 台詞（可選，可留空；用日語說出，例：「行くぞ！」）"]],
"ko":[["Drag images on the left; on the right write a short description and optional dialogue (may be empty). Convert the cuts to a prompt, then generate with “▶ Generate”.","왼쪽에 이미지를 드래그하고 오른쪽에 간단한 설명과 대사(비워도 됨)를 입력하세요. 컷을 프롬프트로 변환한 뒤 “▶ Generate”로 생성하세요."],["Short description (e.g. a woman smiles beside a bottle in a white studio)","간단한 설명 (예: 흰 스튜디오에서 여성 모델이 병 옆에서 미소 짓는다)"],["💬 Dialogue (optional, may be empty; spoken in Japanese, e.g. 「行くぞ！」)","💬 대사 (선택, 비워도 됨; 일본어로 말합니다. 예: 「行くぞ！」)"]],
"es":[["Drag images on the left; on the right write a short description and optional dialogue (may be empty). Convert the cuts to a prompt, then generate with “▶ Generate”.","Arrastra imágenes a la izquierda; a la derecha escribe una descripción breve y un diálogo opcional (puede quedar vacío). Convierte los cortes a prompt y genera con «▶ Generate»."],["Short description (e.g. a woman smiles beside a bottle in a white studio)","Descripción breve (p. ej. una mujer sonríe junto a una botella en un estudio blanco)"],["💬 Dialogue (optional, may be empty; spoken in Japanese, e.g. 「行くぞ！」)","💬 Diálogo (opcional, puede quedar vacío; se dice en japonés, p. ej. 「行くぞ！」)"]],
"fr":[["Drag images on the left; on the right write a short description and optional dialogue (may be empty). Convert the cuts to a prompt, then generate with “▶ Generate”.","Glissez les images à gauche ; à droite, écrivez une courte description et un dialogue facultatif (peut rester vide). Convertissez les plans en prompt, puis générez avec « ▶ Generate »."],["Short description (e.g. a woman smiles beside a bottle in a white studio)","Courte description (p. ex. une femme sourit près d'une bouteille dans un studio blanc)"],["💬 Dialogue (optional, may be empty; spoken in Japanese, e.g. 「行くぞ！」)","💬 Dialogue (facultatif, peut rester vide ; dit en japonais, p. ex. 「行くぞ！」)"]],
"de":[["Drag images on the left; on the right write a short description and optional dialogue (may be empty). Convert the cuts to a prompt, then generate with “▶ Generate”.","Bilder links hineinziehen; rechts kurze Beschreibung und optionalen Dialog schreiben (darf leer bleiben). Schnitte in einen Prompt umwandeln und mit „▶ Generate“ generieren."],["Short description (e.g. a woman smiles beside a bottle in a white studio)","Kurze Beschreibung (z. B. eine Frau lächelt neben einer Flasche in einem weißen Studio)"],["💬 Dialogue (optional, may be empty; spoken in Japanese, e.g. 「行くぞ！」)","💬 Dialog (optional, darf leer bleiben; auf Japanisch gesprochen, z. B. 「行くぞ！」)"]],
"pt-BR":[["Drag images on the left; on the right write a short description and optional dialogue (may be empty). Convert the cuts to a prompt, then generate with “▶ Generate”.","Arraste imagens à esquerda; à direita escreva uma descrição curta e um diálogo opcional (pode ficar vazio). Converta os cortes em prompt e gere com “▶ Generate”."],["Short description (e.g. a woman smiles beside a bottle in a white studio)","Descrição curta (ex.: uma mulher sorri ao lado de uma garrafa em um estúdio branco)"],["💬 Dialogue (optional, may be empty; spoken in Japanese, e.g. 「行くぞ！」)","💬 Diálogo (opcional, pode ficar vazio; falado em japonês, ex.: 「行くぞ！」)"]],
"ru":[["Drag images on the left; on the right write a short description and optional dialogue (may be empty). Convert the cuts to a prompt, then generate with “▶ Generate”.","Перетащите изображения слева; справа напишите краткое описание и необязательную реплику (можно оставить пустой). Преобразуйте кадры в промпт и генерируйте кнопкой «▶ Generate»."],["Short description (e.g. a woman smiles beside a bottle in a white studio)","Краткое описание (напр. женщина улыбается рядом с бутылкой в белой студии)"],["💬 Dialogue (optional, may be empty; spoken in Japanese, e.g. 「行くぞ！」)","💬 Реплика (необязательно, можно пусто; произносится по-японски, напр. 「行くぞ！」)"]],
"ar":[["Drag images on the left; on the right write a short description and optional dialogue (may be empty). Convert the cuts to a prompt, then generate with “▶ Generate”.","اسحب الصور إلى اليسار؛ وعلى اليمين اكتب وصفًا قصيرًا وحوارًا اختياريًا (يمكن تركه فارغًا). حوّل اللقطات إلى موجّه ثم أنشئ باستخدام «▶ Generate»."],["Short description (e.g. a woman smiles beside a bottle in a white studio)","وصف قصير (مثال: امرأة تبتسم بجانب زجاجة في استوديو أبيض)"],["💬 Dialogue (optional, may be empty; spoken in Japanese, e.g. 「行くぞ！」)","💬 الحوار (اختياري، يمكن تركه فارغًا؛ يُنطق باليابانية، مثال: 「行くぞ！」)"]],
"hi":[["Drag images on the left; on the right write a short description and optional dialogue (may be empty). Convert the cuts to a prompt, then generate with “▶ Generate”.","बाईं ओर छवियाँ ड्रैग करें; दाईं ओर छोटा विवरण और वैकल्पिक संवाद लिखें (खाली छोड़ सकते हैं)। कट्स को प्रॉम्प्ट में बदलें, फिर “▶ Generate” से बनाएँ।"],["Short description (e.g. a woman smiles beside a bottle in a white studio)","छोटा विवरण (उदा. सफेद स्टूडियो में बोतल के पास मुस्कुराती महिला)"],["💬 Dialogue (optional, may be empty; spoken in Japanese, e.g. 「行くぞ！」)","💬 संवाद (वैकल्पिक, खाली छोड़ सकते हैं; जापानी में बोला जाएगा, उदा. 「行くぞ！」)"]]};
for(const k in TRANS_DIALOGUE){TRANS[k]=(TRANS[k]||[]).concat(TRANS_DIALOGUE[k])}
const TRANS_DIALOGUE2={"zh-CN": [["🎙 Dialogue (Japanese, optional)", "🎙 台词（日语，可选）"], ["Add speaker, voice, start time and line — it is inserted verbatim into the prompt at that time in the official format. Ollama never rewrites the line, and voice turns ON automatically. Short lines are most stable (guide: one line per ~3 s).", "填写说话者、声音、开始秒和台词后，会以官方格式原样插入提示词的对应时间。Ollama 转换不会改动台词，语音会自动开启。短台词更稳定（参考：约每3秒一句）。"], ["+ Add line", "+ 添加台词"], ["Speaker", "说话者"], ["Voice description", "声音说明"], ["Start (s, optional)", "开始秒（可选）"], ["Japanese line (multi-line OK)", "日语台词（可多行）"], ["e.g. young woman hero (English recommended)", "例：young woman hero（推荐英文）"], ["e.g. a bright, energetic voice", "例：a bright, energetic voice"], ["e.g. 1.0 (blank = auto)", "例：1.0（留空=自动）"], ["e.g. 変身！", "例：変身！"], ["Remove line", "删除台词"], ["Dialogue is limited to 12 lines.", "台词最多12行。"], ["Seconds from cut start (optional)", "距镜头开始的秒数（可选）"], ["0 (blank = cut start)", "0（留空=镜头开始）"], ["💬 Dialogue in this cut (Japanese, optional, multi-line OK, e.g. 「行くぞ！」)", "💬 本镜头的台词（日语，可选，可多行。例：「行くぞ！」）"], ["Duration", "时长"], ["Auto", "自动"], ["Remove cut", "删除镜头"], ["Remove image", "移除图片"]], "zh-TW": [["🎙 Dialogue (Japanese, optional)", "🎙 台詞（日語，可選）"], ["Add speaker, voice, start time and line — it is inserted verbatim into the prompt at that time in the official format. Ollama never rewrites the line, and voice turns ON automatically. Short lines are most stable (guide: one line per ~3 s).", "填寫說話者、聲音、開始秒和台詞後，會以官方格式原樣插入提示詞的對應時間。Ollama 轉換不會改動台詞，語音會自動開啟。短台詞更穩定（參考：約每3秒一句）。"], ["+ Add line", "+ 新增台詞"], ["Speaker", "說話者"], ["Voice description", "聲音說明"], ["Start (s, optional)", "開始秒（可選）"], ["Japanese line (multi-line OK)", "日語台詞（可多行）"], ["e.g. young woman hero (English recommended)", "例：young woman hero（推薦英文）"], ["e.g. a bright, energetic voice", "例：a bright, energetic voice"], ["e.g. 1.0 (blank = auto)", "例：1.0（留空=自動）"], ["e.g. 変身！", "例：変身！"], ["Remove line", "刪除台詞"], ["Dialogue is limited to 12 lines.", "台詞最多12行。"], ["Seconds from cut start (optional)", "距鏡頭開始的秒數（可選）"], ["0 (blank = cut start)", "0（留空=鏡頭開始）"], ["💬 Dialogue in this cut (Japanese, optional, multi-line OK, e.g. 「行くぞ！」)", "💬 本鏡頭的台詞（日語，可選，可多行。例：「行くぞ！」）"], ["Duration", "時長"], ["Auto", "自動"], ["Remove cut", "刪除鏡頭"], ["Remove image", "移除圖片"]], "ko": [["🎙 Dialogue (Japanese, optional)", "🎙 대사 (일본어, 선택)"], ["Add speaker, voice, start time and line — it is inserted verbatim into the prompt at that time in the official format. Ollama never rewrites the line, and voice turns ON automatically. Short lines are most stable (guide: one line per ~3 s).", "화자·목소리·시작 초·대사를 입력하면 공식 형식으로 프롬프트의 해당 시간에 그대로 들어갑니다. Ollama 변환이 대사를 바꾸지 않으며 음성이 자동으로 켜집니다. 짧은 대사가 안정적입니다 (기준: 약 3초에 한 문장)."], ["+ Add line", "+ 대사 추가"], ["Speaker", "화자"], ["Voice description", "목소리 설명"], ["Start (s, optional)", "시작 초 (선택)"], ["Japanese line (multi-line OK)", "일본어 대사 (여러 줄 가능)"], ["e.g. young woman hero (English recommended)", "예: young woman hero (영어 권장)"], ["e.g. a bright, energetic voice", "예: a bright, energetic voice"], ["e.g. 1.0 (blank = auto)", "예: 1.0 (비우면 자동)"], ["e.g. 変身！", "예: 変身！"], ["Remove line", "대사 삭제"], ["Dialogue is limited to 12 lines.", "대사는 최대 12줄입니다."], ["Seconds from cut start (optional)", "컷 시작부터의 초 (선택)"], ["0 (blank = cut start)", "0 (비우면 컷 시작)"], ["💬 Dialogue in this cut (Japanese, optional, multi-line OK, e.g. 「行くぞ！」)", "💬 이 컷의 대사 (일본어, 선택, 여러 줄 가능. 예: 「行くぞ！」)"], ["Duration", "길이"], ["Auto", "자동"], ["Remove cut", "컷 삭제"], ["Remove image", "이미지 제거"]], "es": [["🎙 Dialogue (Japanese, optional)", "🎙 Diálogo (japonés, opcional)"], ["Add speaker, voice, start time and line — it is inserted verbatim into the prompt at that time in the official format. Ollama never rewrites the line, and voice turns ON automatically. Short lines are most stable (guide: one line per ~3 s).", "Añade hablante, voz, segundo de inicio y frase: se inserta tal cual en el prompt en ese momento, en el formato oficial. Ollama nunca reescribe la frase y la voz se activa automáticamente. Las frases cortas son más estables (guía: una frase cada ~3 s)."], ["+ Add line", "+ Añadir frase"], ["Speaker", "Hablante"], ["Voice description", "Descripción de la voz"], ["Start (s, optional)", "Inicio (s, opcional)"], ["Japanese line (multi-line OK)", "Frase en japonés (varias líneas OK)"], ["e.g. young woman hero (English recommended)", "p. ej. young woman hero (inglés recomendado)"], ["e.g. a bright, energetic voice", "p. ej. a bright, energetic voice"], ["e.g. 1.0 (blank = auto)", "p. ej. 1.0 (vacío = auto)"], ["e.g. 変身！", "p. ej. 変身！"], ["Remove line", "Quitar frase"], ["Dialogue is limited to 12 lines.", "El diálogo está limitado a 12 frases."], ["Seconds from cut start (optional)", "Segundos desde el inicio del corte (opcional)"], ["0 (blank = cut start)", "0 (vacío = inicio del corte)"], ["💬 Dialogue in this cut (Japanese, optional, multi-line OK, e.g. 「行くぞ！」)", "💬 Diálogo en este corte (japonés, opcional, varias líneas OK, p. ej. 「行くぞ！」)"], ["Duration", "Duración"], ["Auto", "Auto"], ["Remove cut", "Quitar corte"], ["Remove image", "Quitar imagen"]], "fr": [["🎙 Dialogue (Japanese, optional)", "🎙 Dialogue (japonais, facultatif)"], ["Add speaker, voice, start time and line — it is inserted verbatim into the prompt at that time in the official format. Ollama never rewrites the line, and voice turns ON automatically. Short lines are most stable (guide: one line per ~3 s).", "Ajoutez locuteur, voix, seconde de début et réplique : elle est insérée telle quelle dans le prompt au moment voulu, au format officiel. Ollama ne réécrit jamais la réplique et la voix s'active automatiquement. Les répliques courtes sont plus stables (repère : une réplique par ~3 s)."], ["+ Add line", "+ Ajouter une réplique"], ["Speaker", "Locuteur"], ["Voice description", "Description de la voix"], ["Start (s, optional)", "Début (s, facultatif)"], ["Japanese line (multi-line OK)", "Réplique en japonais (plusieurs lignes OK)"], ["e.g. young woman hero (English recommended)", "p. ex. young woman hero (anglais recommandé)"], ["e.g. a bright, energetic voice", "p. ex. a bright, energetic voice"], ["e.g. 1.0 (blank = auto)", "p. ex. 1.0 (vide = auto)"], ["e.g. 変身！", "p. ex. 変身！"], ["Remove line", "Retirer la réplique"], ["Dialogue is limited to 12 lines.", "Le dialogue est limité à 12 répliques."], ["Seconds from cut start (optional)", "Secondes depuis le début du plan (facultatif)"], ["0 (blank = cut start)", "0 (vide = début du plan)"], ["💬 Dialogue in this cut (Japanese, optional, multi-line OK, e.g. 「行くぞ！」)", "💬 Dialogue de ce plan (japonais, facultatif, plusieurs lignes OK, p. ex. 「行くぞ！」)"], ["Duration", "Durée"], ["Auto", "Auto"], ["Remove cut", "Retirer le plan"], ["Remove image", "Retirer l'image"]], "de": [["🎙 Dialogue (Japanese, optional)", "🎙 Dialog (Japanisch, optional)"], ["Add speaker, voice, start time and line — it is inserted verbatim into the prompt at that time in the official format. Ollama never rewrites the line, and voice turns ON automatically. Short lines are most stable (guide: one line per ~3 s).", "Sprecher, Stimme, Startsekunde und Zeile eingeben — sie wird im offiziellen Format unverändert an dieser Stelle in den Prompt eingefügt. Ollama schreibt die Zeile nie um, und die Stimme schaltet sich automatisch ein. Kurze Zeilen sind stabiler (Richtwert: eine Zeile pro ~3 s)."], ["+ Add line", "+ Zeile hinzufügen"], ["Speaker", "Sprecher"], ["Voice description", "Stimmbeschreibung"], ["Start (s, optional)", "Start (s, optional)"], ["Japanese line (multi-line OK)", "Japanische Zeile (mehrzeilig OK)"], ["e.g. young woman hero (English recommended)", "z. B. young woman hero (Englisch empfohlen)"], ["e.g. a bright, energetic voice", "z. B. a bright, energetic voice"], ["e.g. 1.0 (blank = auto)", "z. B. 1.0 (leer = auto)"], ["e.g. 変身！", "z. B. 変身！"], ["Remove line", "Zeile entfernen"], ["Dialogue is limited to 12 lines.", "Dialog ist auf 12 Zeilen begrenzt."], ["Seconds from cut start (optional)", "Sekunden ab Schnittbeginn (optional)"], ["0 (blank = cut start)", "0 (leer = Schnittbeginn)"], ["💬 Dialogue in this cut (Japanese, optional, multi-line OK, e.g. 「行くぞ！」)", "💬 Dialog in diesem Schnitt (Japanisch, optional, mehrzeilig OK, z. B. 「行くぞ！」)"], ["Duration", "Dauer"], ["Auto", "Auto"], ["Remove cut", "Schnitt entfernen"], ["Remove image", "Bild entfernen"]], "pt-BR": [["🎙 Dialogue (Japanese, optional)", "🎙 Diálogo (japonês, opcional)"], ["Add speaker, voice, start time and line — it is inserted verbatim into the prompt at that time in the official format. Ollama never rewrites the line, and voice turns ON automatically. Short lines are most stable (guide: one line per ~3 s).", "Adicione falante, voz, segundo de início e fala — ela é inserida sem alterações no prompt naquele momento, no formato oficial. O Ollama nunca reescreve a fala e a voz liga automaticamente. Falas curtas são mais estáveis (guia: uma fala a cada ~3 s)."], ["+ Add line", "+ Adicionar fala"], ["Speaker", "Falante"], ["Voice description", "Descrição da voz"], ["Start (s, optional)", "Início (s, opcional)"], ["Japanese line (multi-line OK)", "Fala em japonês (várias linhas OK)"], ["e.g. young woman hero (English recommended)", "ex.: young woman hero (inglês recomendado)"], ["e.g. a bright, energetic voice", "ex.: a bright, energetic voice"], ["e.g. 1.0 (blank = auto)", "ex.: 1.0 (vazio = auto)"], ["e.g. 変身！", "ex.: 変身！"], ["Remove line", "Remover fala"], ["Dialogue is limited to 12 lines.", "O diálogo é limitado a 12 falas."], ["Seconds from cut start (optional)", "Segundos desde o início do corte (opcional)"], ["0 (blank = cut start)", "0 (vazio = início do corte)"], ["💬 Dialogue in this cut (Japanese, optional, multi-line OK, e.g. 「行くぞ！」)", "💬 Diálogo neste corte (japonês, opcional, várias linhas OK, ex.: 「行くぞ！」)"], ["Duration", "Duração"], ["Auto", "Auto"], ["Remove cut", "Remover corte"], ["Remove image", "Remover imagem"]], "ru": [["🎙 Dialogue (Japanese, optional)", "🎙 Диалог (японский, необязательно)"], ["Add speaker, voice, start time and line — it is inserted verbatim into the prompt at that time in the official format. Ollama never rewrites the line, and voice turns ON automatically. Short lines are most stable (guide: one line per ~3 s).", "Укажите говорящего, голос, секунду начала и реплику — она вставится в промпт без изменений в нужное время в официальном формате. Ollama никогда не переписывает реплику, а голос включается автоматически. Короткие реплики стабильнее (ориентир: одна реплика на ~3 с)."], ["+ Add line", "+ Добавить реплику"], ["Speaker", "Говорящий"], ["Voice description", "Описание голоса"], ["Start (s, optional)", "Начало (с, необязательно)"], ["Japanese line (multi-line OK)", "Японская реплика (можно несколько строк)"], ["e.g. young woman hero (English recommended)", "напр. young woman hero (рекомендуется английский)"], ["e.g. a bright, energetic voice", "напр. a bright, energetic voice"], ["e.g. 1.0 (blank = auto)", "напр. 1.0 (пусто = авто)"], ["e.g. 変身！", "напр. 変身！"], ["Remove line", "Убрать реплику"], ["Dialogue is limited to 12 lines.", "Диалог ограничен 12 репликами."], ["Seconds from cut start (optional)", "Секунды от начала кадра (необязательно)"], ["0 (blank = cut start)", "0 (пусто = начало кадра)"], ["💬 Dialogue in this cut (Japanese, optional, multi-line OK, e.g. 「行くぞ！」)", "💬 Диалог в этом кадре (японский, необязательно, несколько строк OK, напр. 「行くぞ！」)"], ["Duration", "Длительность"], ["Auto", "Авто"], ["Remove cut", "Убрать кадр"], ["Remove image", "Убрать изображение"]], "ar": [["🎙 Dialogue (Japanese, optional)", "🎙 الحوار (ياباني، اختياري)"], ["Add speaker, voice, start time and line — it is inserted verbatim into the prompt at that time in the official format. Ollama never rewrites the line, and voice turns ON automatically. Short lines are most stable (guide: one line per ~3 s).", "أضف المتحدث والصوت وثانية البدء والسطر — يُدرج كما هو في الموجّه في ذلك الوقت بالتنسيق الرسمي. لا يعيد Ollama كتابة السطر أبدًا، ويُفعَّل الصوت تلقائيًا. الأسطر القصيرة أكثر استقرارًا (دليل: سطر واحد كل ~3 ثوانٍ)."], ["+ Add line", "+ إضافة سطر"], ["Speaker", "المتحدث"], ["Voice description", "وصف الصوت"], ["Start (s, optional)", "البدء (ث، اختياري)"], ["Japanese line (multi-line OK)", "سطر ياباني (متعدد الأسطر مسموح)"], ["e.g. young woman hero (English recommended)", "مثال: young woman hero (يُنصح بالإنجليزية)"], ["e.g. a bright, energetic voice", "مثال: a bright, energetic voice"], ["e.g. 1.0 (blank = auto)", "مثال: 1.0 (فارغ = تلقائي)"], ["e.g. 変身！", "مثال: 変身！"], ["Remove line", "حذف السطر"], ["Dialogue is limited to 12 lines.", "الحوار محدود بـ 12 سطرًا."], ["Seconds from cut start (optional)", "ثوانٍ من بداية اللقطة (اختياري)"], ["0 (blank = cut start)", "0 (فارغ = بداية اللقطة)"], ["💬 Dialogue in this cut (Japanese, optional, multi-line OK, e.g. 「行くぞ！」)", "💬 حوار هذه اللقطة (ياباني، اختياري، متعدد الأسطر مسموح، مثال: 「行くぞ！」)"], ["Duration", "المدة"], ["Auto", "تلقائي"], ["Remove cut", "حذف اللقطة"], ["Remove image", "إزالة الصورة"]], "hi": [["🎙 Dialogue (Japanese, optional)", "🎙 संवाद (जापानी, वैकल्पिक)"], ["Add speaker, voice, start time and line — it is inserted verbatim into the prompt at that time in the official format. Ollama never rewrites the line, and voice turns ON automatically. Short lines are most stable (guide: one line per ~3 s).", "वक्ता, आवाज़, शुरू का सेकंड और पंक्ति डालें — यह आधिकारिक प्रारूप में उसी समय प्रॉम्प्ट में बिना बदलाव डल जाती है। Ollama पंक्ति को कभी नहीं बदलता और आवाज़ अपने आप चालू हो जाती है। छोटी पंक्तियाँ ज़्यादा स्थिर हैं (मार्गदर्शन: हर ~3 सेकंड में एक पंक्ति)।"], ["+ Add line", "+ पंक्ति जोड़ें"], ["Speaker", "वक्ता"], ["Voice description", "आवाज़ का विवरण"], ["Start (s, optional)", "शुरू (सेकंड, वैकल्पिक)"], ["Japanese line (multi-line OK)", "जापानी पंक्ति (कई पंक्तियाँ ठीक हैं)"], ["e.g. young woman hero (English recommended)", "उदा. young woman hero (अंग्रेज़ी अनुशंसित)"], ["e.g. a bright, energetic voice", "उदा. a bright, energetic voice"], ["e.g. 1.0 (blank = auto)", "उदा. 1.0 (खाली = ऑटो)"], ["e.g. 変身！", "उदा. 変身！"], ["Remove line", "पंक्ति हटाएँ"], ["Dialogue is limited to 12 lines.", "संवाद अधिकतम 12 पंक्तियों तक है।"], ["Seconds from cut start (optional)", "कट शुरू से सेकंड (वैकल्पिक)"], ["0 (blank = cut start)", "0 (खाली = कट शुरू)"], ["💬 Dialogue in this cut (Japanese, optional, multi-line OK, e.g. 「行くぞ！」)", "💬 इस कट का संवाद (जापानी, वैकल्पिक, कई पंक्तियाँ ठीक हैं, उदा. 「行くぞ！」)"], ["Duration", "अवधि"], ["Auto", "ऑटो"], ["Remove cut", "कट हटाएँ"], ["Remove image", "छवि हटाएँ"]]};
for(const k in TRANS_DIALOGUE2){TRANS[k]=(TRANS[k]||[]).concat(TRANS_DIALOGUE2[k])}

const TRANS_QCFIX={"zh-CN":[["🛠 Regenerate with QC fixes","🛠 按 QC 指出重新生成"],["Fix direction","修正方向"],["New seed","新种子"],["Same seed","相同种子"],["Seed","种子"],["Queueing…","加入队列中…"],["Regeneration error: ","重新生成错误："],["No fixable issues found (no need to regenerate)","没有可修正的问题（无需重新生成）"],["Smaller, slower face/hand movement","脸和手的动作更小更慢"],["Sharper focus, crisper edges","更锐利、轮廓更清晰"],["Stronger no-text / no-logo","强化无文字/无标志"],["No black frames, brighter","无黑帧、更明亮"],["Raise brightness","提高亮度"],["Keep moving, no freeze","持续运动、不冻结"],["Smooth, no sudden changes or cuts","平滑、无突变无剪切"],["Make sure audio is included","确保包含音频"],["Queued a QC-fix regeneration. Fixes: ","已加入 QC 修正重新生成队列。修正："]],
"zh-TW":[["🛠 Regenerate with QC fixes","🛠 依 QC 指出重新生成"],["Fix direction","修正方向"],["New seed","新種子"],["Same seed","相同種子"],["Seed","種子"],["Queueing…","加入佇列中…"],["Regeneration error: ","重新生成錯誤："],["No fixable issues found (no need to regenerate)","沒有可修正的問題（無需重新生成）"],["Smaller, slower face/hand movement","臉和手的動作更小更慢"],["Sharper focus, crisper edges","更銳利、輪廓更清晰"],["Stronger no-text / no-logo","強化無文字/無標誌"],["No black frames, brighter","無黑幀、更明亮"],["Raise brightness","提高亮度"],["Keep moving, no freeze","持續運動、不凍結"],["Smooth, no sudden changes or cuts","平滑、無突變無剪切"],["Make sure audio is included","確保包含音訊"],["Queued a QC-fix regeneration. Fixes: ","已加入 QC 修正重新生成佇列。修正："]],
"ko":[["🛠 Regenerate with QC fixes","🛠 QC 지적대로 재생성"],["Fix direction","수정 방향"],["New seed","새 시드"],["Same seed","같은 시드"],["Seed","시드"],["Queueing…","큐에 넣는 중…"],["Regeneration error: ","재생성 오류: "],["No fixable issues found (no need to regenerate)","수정할 지적이 없음 (재생성 불필요)"],["Smaller, slower face/hand movement","얼굴·손 움직임을 작고 느리게"],["Sharper focus, crisper edges","선명하게, 윤곽 또렷하게"],["Stronger no-text / no-logo","문자·로고 없음 강화"],["No black frames, brighter","검은 프레임 없이 밝게"],["Raise brightness","밝기 올리기"],["Keep moving, no freeze","멈추지 않고 계속 움직이기"],["Smooth, no sudden changes or cuts","급변·컷 없이 부드럽게"],["Make sure audio is included","오디오 확실히 넣기"],["Queued a QC-fix regeneration. Fixes: ","QC 수정 재생성을 큐에 넣음. 수정: "]],
"es":[["🛠 Regenerate with QC fixes","🛠 Regenerar con correcciones QC"],["Fix direction","Dirección de corrección"],["New seed","Semilla nueva"],["Same seed","Misma semilla"],["Seed","Semilla"],["Queueing…","Encolando…"],["Regeneration error: ","Error de regeneración: "],["No fixable issues found (no need to regenerate)","Sin problemas corregibles (no hace falta regenerar)"],["Smaller, slower face/hand movement","Movimientos de cara/manos más pequeños y lentos"],["Sharper focus, crisper edges","Enfoque más nítido, bordes definidos"],["Stronger no-text / no-logo","Sin texto ni logos, reforzado"],["No black frames, brighter","Sin fotogramas negros, más brillo"],["Raise brightness","Subir el brillo"],["Keep moving, no freeze","Movimiento continuo, sin congelar"],["Smooth, no sudden changes or cuts","Suave, sin cambios bruscos ni cortes"],["Make sure audio is included","Asegurar el audio"],["Queued a QC-fix regeneration. Fixes: ","Regeneración con correcciones QC en cola. Correcciones: "]],
"fr":[["🛠 Regenerate with QC fixes","🛠 Régénérer avec corrections QC"],["Fix direction","Sens des corrections"],["New seed","Nouvelle graine"],["Same seed","Même graine"],["Seed","Graine"],["Queueing…","Mise en file…"],["Regeneration error: ","Erreur de régénération : "],["No fixable issues found (no need to regenerate)","Aucun problème corrigeable (régénération inutile)"],["Smaller, slower face/hand movement","Mouvements visage/mains plus petits et lents"],["Sharper focus, crisper edges","Mise au point nette, contours précis"],["Stronger no-text / no-logo","Sans texte ni logo, renforcé"],["No black frames, brighter","Pas d'images noires, plus lumineux"],["Raise brightness","Augmenter la luminosité"],["Keep moving, no freeze","Mouvement continu, sans gel"],["Smooth, no sudden changes or cuts","Fluide, sans changements brusques ni coupes"],["Make sure audio is included","Inclure l'audio à coup sûr"],["Queued a QC-fix regeneration. Fixes: ","Régénération avec corrections QC en file. Corrections : "]],
"de":[["🛠 Regenerate with QC fixes","🛠 Mit QC-Korrekturen neu generieren"],["Fix direction","Korrekturrichtung"],["New seed","Neuer Seed"],["Same seed","Gleicher Seed"],["Seed","Seed"],["Queueing…","Wird eingereiht…"],["Regeneration error: ","Fehler bei Neugenerierung: "],["No fixable issues found (no need to regenerate)","Keine korrigierbaren Hinweise (keine Neugenerierung nötig)"],["Smaller, slower face/hand movement","Kleinere, langsamere Gesichts-/Handbewegungen"],["Sharper focus, crisper edges","Schärferer Fokus, klare Kanten"],["Stronger no-text / no-logo","Stärker: kein Text / kein Logo"],["No black frames, brighter","Keine Schwarzframes, heller"],["Raise brightness","Helligkeit erhöhen"],["Keep moving, no freeze","Ständig in Bewegung, kein Einfrieren"],["Smooth, no sudden changes or cuts","Sanft, keine Sprünge oder Schnitte"],["Make sure audio is included","Audio sicher einfügen"],["Queued a QC-fix regeneration. Fixes: ","QC-Korrektur-Neugenerierung eingereiht. Korrekturen: "]],
"pt-BR":[["🛠 Regenerate with QC fixes","🛠 Regenerar com correções de QC"],["Fix direction","Direção das correções"],["New seed","Nova seed"],["Same seed","Mesma seed"],["Seed","Seed"],["Queueing…","Enfileirando…"],["Regeneration error: ","Erro de regeneração: "],["No fixable issues found (no need to regenerate)","Sem problemas corrigíveis (sem necessidade de regenerar)"],["Smaller, slower face/hand movement","Movimentos de rosto/mãos menores e mais lentos"],["Sharper focus, crisper edges","Foco mais nítido, bordas definidas"],["Stronger no-text / no-logo","Sem texto/logo reforçado"],["No black frames, brighter","Sem quadros pretos, mais brilho"],["Raise brightness","Aumentar o brilho"],["Keep moving, no freeze","Movimento contínuo, sem congelar"],["Smooth, no sudden changes or cuts","Suave, sem mudanças bruscas ou cortes"],["Make sure audio is included","Garantir o áudio"],["Queued a QC-fix regeneration. Fixes: ","Regeneração com correções de QC na fila. Correções: "]],
"ru":[["🛠 Regenerate with QC fixes","🛠 Перегенерировать с исправлениями QC"],["Fix direction","Направление исправлений"],["New seed","Новый сид"],["Same seed","Тот же сид"],["Seed","Сид"],["Queueing…","Добавление в очередь…"],["Regeneration error: ","Ошибка перегенерации: "],["No fixable issues found (no need to regenerate)","Исправимых замечаний нет (перегенерация не нужна)"],["Smaller, slower face/hand movement","Меньше и медленнее движения лица/рук"],["Sharper focus, crisper edges","Резче фокус, чётче контуры"],["Stronger no-text / no-logo","Усилить: без текста и логотипов"],["No black frames, brighter","Без чёрных кадров, ярче"],["Raise brightness","Повысить яркость"],["Keep moving, no freeze","Постоянное движение, без зависания"],["Smooth, no sudden changes or cuts","Плавно, без резких изменений и склеек"],["Make sure audio is included","Обязательно включить звук"],["Queued a QC-fix regeneration. Fixes: ","Перегенерация с исправлениями QC в очереди. Исправления: "]],
"ar":[["🛠 Regenerate with QC fixes","🛠 إعادة التوليد مع إصلاحات QC"],["Fix direction","اتجاه الإصلاح"],["New seed","بذرة جديدة"],["Same seed","نفس البذرة"],["Seed","البذرة"],["Queueing…","جارٍ الإضافة إلى القائمة…"],["Regeneration error: ","خطأ في إعادة التوليد: "],["No fixable issues found (no need to regenerate)","لا مشكلات قابلة للإصلاح (لا حاجة لإعادة التوليد)"],["Smaller, slower face/hand movement","حركات وجه/يد أصغر وأبطأ"],["Sharper focus, crisper edges","تركيز أحدّ وحواف أوضح"],["Stronger no-text / no-logo","تعزيز: بلا نص/شعار"],["No black frames, brighter","بلا إطارات سوداء، أكثر سطوعًا"],["Raise brightness","رفع السطوع"],["Keep moving, no freeze","حركة مستمرة بلا تجميد"],["Smooth, no sudden changes or cuts","سلس، بلا تغيرات مفاجئة أو قصّات"],["Make sure audio is included","التأكد من تضمين الصوت"],["Queued a QC-fix regeneration. Fixes: ","أُضيفت إعادة التوليد بإصلاحات QC إلى القائمة. الإصلاحات: "]],
"hi":[["🛠 Regenerate with QC fixes","🛠 QC सुधारों के साथ फिर से बनाएं"],["Fix direction","सुधार की दिशा"],["New seed","नया सीड"],["Same seed","वही सीड"],["Seed","सीड"],["Queueing…","कतार में डाला जा रहा है…"],["Regeneration error: ","पुनः निर्माण त्रुटि: "],["No fixable issues found (no need to regenerate)","सुधार योग्य समस्या नहीं (फिर से बनाने की ज़रूरत नहीं)"],["Smaller, slower face/hand movement","चेहरे/हाथ की गति छोटी और धीमी"],["Sharper focus, crisper edges","तीखा फ़ोकस, स्पष्ट किनारे"],["Stronger no-text / no-logo","टेक्स्ट/लोगो नहीं — और मज़बूत"],["No black frames, brighter","काले फ़्रेम नहीं, ज़्यादा रोशनी"],["Raise brightness","चमक बढ़ाएं"],["Keep moving, no freeze","लगातार गति, फ़्रीज़ नहीं"],["Smooth, no sudden changes or cuts","सुचारु, अचानक बदलाव/कट नहीं"],["Make sure audio is included","ऑडियो ज़रूर शामिल करें"],["Queued a QC-fix regeneration. Fixes: ","QC सुधार पुनः निर्माण कतार में डाला गया। सुधार: "]]};
for(const k in TRANS_QCFIX){TRANS[k]=(TRANS[k]||[]).concat(TRANS_QCFIX[k])}


const TRANS_SHORT={"zh-CN":[["💾 Save","💾 保存"],["📂 Load","📂 读取"],["📄 Report","📄 报告"],["⬆ Run","⬆ 执行"],["◀ Prev","◀ 上一个"],["Next ▶","下一个 ▶"],["🆕 Latest ▶","🆕 最新 ▶"],["🛠 QC regenerate","🛠 QC 重新生成"],["🎙 Voice","🎙 语音"],["🔊 SFX","🔊 音效"]],
"zh-TW":[["💾 Save","💾 儲存"],["📂 Load","📂 讀取"],["📄 Report","📄 報告"],["⬆ Run","⬆ 執行"],["◀ Prev","◀ 上一個"],["Next ▶","下一個 ▶"],["🆕 Latest ▶","🆕 最新 ▶"],["🛠 QC regenerate","🛠 QC 重新生成"],["🎙 Voice","🎙 語音"],["🔊 SFX","🔊 音效"]],
"ko":[["💾 Save","💾 저장"],["📂 Load","📂 불러오기"],["📄 Report","📄 리포트"],["⬆ Run","⬆ 실행"],["◀ Prev","◀ 이전"],["Next ▶","다음 ▶"],["🆕 Latest ▶","🆕 최신 ▶"],["🛠 QC regenerate","🛠 QC 재생성"],["🎙 Voice","🎙 음성"],["🔊 SFX","🔊 효과음"]],
"es":[["💾 Save","💾 Guardar"],["📂 Load","📂 Cargar"],["📄 Report","📄 Informe"],["⬆ Run","⬆ Ejecutar"],["◀ Prev","◀ Anterior"],["Next ▶","Siguiente ▶"],["🆕 Latest ▶","🆕 Último ▶"],["🛠 QC regenerate","🛠 Regenerar QC"],["🎙 Voice","🎙 Voz"],["🔊 SFX","🔊 Efectos"]],
"fr":[["💾 Save","💾 Enregistrer"],["📂 Load","📂 Charger"],["📄 Report","📄 Rapport"],["⬆ Run","⬆ Lancer"],["◀ Prev","◀ Préc."],["Next ▶","Suivant ▶"],["🆕 Latest ▶","🆕 Dernier ▶"],["🛠 QC regenerate","🛠 Régénérer QC"],["🎙 Voice","🎙 Voix"],["🔊 SFX","🔊 Effets"]],
"de":[["💾 Save","💾 Speichern"],["📂 Load","📂 Laden"],["📄 Report","📄 Bericht"],["⬆ Run","⬆ Start"],["◀ Prev","◀ Zurück"],["Next ▶","Weiter ▶"],["🆕 Latest ▶","🆕 Neueste ▶"],["🛠 QC regenerate","🛠 QC neu"],["🎙 Voice","🎙 Stimme"],["🔊 SFX","🔊 Effekte"]],
"pt-BR":[["💾 Save","💾 Salvar"],["📂 Load","📂 Carregar"],["📄 Report","📄 Relatório"],["⬆ Run","⬆ Executar"],["◀ Prev","◀ Anterior"],["Next ▶","Próximo ▶"],["🆕 Latest ▶","🆕 Último ▶"],["🛠 QC regenerate","🛠 Regenerar QC"],["🎙 Voice","🎙 Voz"],["🔊 SFX","🔊 Efeitos"]],
"ru":[["💾 Save","💾 Сохранить"],["📂 Load","📂 Загрузить"],["📄 Report","📄 Отчёт"],["⬆ Run","⬆ Запуск"],["◀ Prev","◀ Назад"],["Next ▶","Далее ▶"],["🆕 Latest ▶","🆕 Новый ▶"],["🛠 QC regenerate","🛠 QC заново"],["🎙 Voice","🎙 Голос"],["🔊 SFX","🔊 Эффекты"]],
"ar":[["💾 Save","💾 حفظ"],["📂 Load","📂 تحميل"],["📄 Report","📄 تقرير"],["⬆ Run","⬆ تشغيل"],["◀ Prev","◀ السابق"],["Next ▶","التالي ▶"],["🆕 Latest ▶","🆕 الأحدث ▶"],["🛠 QC regenerate","🛠 إعادة QC"],["🎙 Voice","🎙 صوت"],["🔊 SFX","🔊 مؤثرات"]],
"hi":[["💾 Save","💾 सेव"],["📂 Load","📂 लोड"],["📄 Report","📄 रिपोर्ट"],["⬆ Run","⬆ चलाएँ"],["◀ Prev","◀ पिछला"],["Next ▶","अगला ▶"],["🆕 Latest ▶","🆕 नवीनतम ▶"],["🛠 QC regenerate","🛠 QC फिर से"],["🎙 Voice","🎙 आवाज़"],["🔊 SFX","🔊 इफ़ेक्ट"]]};
for(const k in TRANS_SHORT){TRANS[k]=(TRANS[k]||[]).concat(TRANS_SHORT[k])}
const TRANS_VRAM={"zh-CN":[["VRAM (whole GPU)","VRAM（整个 GPU）"]],"zh-TW":[["VRAM (whole GPU)","VRAM（整個 GPU）"]],"ko":[["VRAM (whole GPU)","VRAM (GPU 전체)"]],"es":[["VRAM (whole GPU)","VRAM (GPU completa)"]],"fr":[["VRAM (whole GPU)","VRAM (GPU entier)"]],"de":[["VRAM (whole GPU)","VRAM (gesamte GPU)"]],"pt-BR":[["VRAM (whole GPU)","VRAM (GPU inteira)"]],"ru":[["VRAM (whole GPU)","VRAM (весь GPU)"]],"ar":[["VRAM (whole GPU)","VRAM (GPU بالكامل)"]],"hi":[["VRAM (whole GPU)","VRAM (पूरा GPU)"]]};
for(const k in TRANS_VRAM){TRANS[k]=(TRANS[k]||[]).concat(TRANS_VRAM[k])}
const TRANS_SORTED={};for(const k in TRANS)TRANS_SORTED[k]=[...TRANS[k]].sort((a,b)=>b[0].length-a[0].length);
function localize(t){let x=String(t??"");
 EN_SORTED.forEach(([a,b])=>{x=x.split(a).join(b)});
 x=x.replace(/にゃん🐾/g,"").replace(/にゃん/g,"").replace(/🐾/g,"");
 if(LANG!=="en"&&TRANS_SORTED[LANG])TRANS_SORTED[LANG].forEach(([a,b])=>{x=x.split(a).join(b)});
 return x;}
const toneText=t=>LANG!=="ja"?localize(t):(isMioTheme()?String(t??""):plainify(t));
function unplainify(t){let x=String(t??"");
 [...PLAIN_MAP].sort((a,b)=>b[1].length-a[1].length).forEach(([a,b])=>{x=x.split(b).join(a)});
 return x;}
const origText=new WeakMap(),origPh=new WeakMap();let toneReady=false;
function applyTone(){
 const mio=isMioTheme();
 const es=document.getElementById("expandStatus");
 if(es&&es.textContent)es.textContent=LANG!=="ja"?localize(es.textContent):(mio?unplainify(es.textContent):plainify(es.textContent));
 document.querySelectorAll("body *:not(script):not(style)").forEach(el=>{
  if(el.closest("#busyBanner,#themeNote,#expandStatus,#queueList,#myJobList,#framesNote,.sysdyn,#saveNote,#dirPicker,#cameraBox,#cinemaNote"))return;
  if(el.tagName!=="TEXTAREA")el.childNodes.forEach(n=>{if(n.nodeType!==3)return;
   if(!origText.has(n))origText.set(n,n.nodeValue);
   n.nodeValue=LANG!=="ja"?localize(origText.get(n)):(mio?origText.get(n):plainify(origText.get(n)));});
  if(el.placeholder!==undefined&&el.placeholder){
   if(!origPh.has(el))origPh.set(el,el.placeholder);
   el.placeholder=LANG!=="ja"?localize(origPh.get(el)):(mio?origPh.get(el):plainify(origPh.get(el)));}
 });
}
const THEMES={mio:"みお（全体背景・生成中は動くにゃん）",cyber:"シンプルなサイバー（キャラなし）",
 light:"明るいシンプル",pastel:"パステル系",noir:"黒っぽいマット系"};
function applyTheme(name,save){
 if(!THEMES[name])name="mio";
 document.body.dataset.theme=name;
 document.querySelectorAll("#themeBtns button").forEach(b=>
  b.setAttribute("aria-pressed",b.dataset.themeValue===name?"true":"false"));
 $("themeNote").textContent=toneText(THEMES[name]+"／このブラウザに保存されるにゃん");
 $("saveNote").textContent=toneText("完了した動画／画像をここへもコピーするにゃん（このブラウザに保存）");
 applyTone();
 if(save)localStorage.setItem("telaTheme",name);
 if(toneReady){pollStatus();pollMyJobs();}
}
document.querySelectorAll("#themeBtns button").forEach(b=>
 b.addEventListener("click",()=>applyTheme(b.dataset.themeValue,true)));
applyTheme(new URLSearchParams(location.search).get("theme")
 ||localStorage.getItem("telaTheme")||"mio",false);
function applyLang(lang,save){
 LANG=pickLang(lang)||"ja";
 document.documentElement.lang=LANG;
 document.documentElement.dir=LANG==="ar"?"rtl":"ltr";
 document.querySelectorAll("#langBtns button").forEach(b=>
  b.setAttribute("aria-pressed",b.dataset.langValue===LANG?"true":"false"));
 const sb=$("settingsBtn");sb.title=LANG==="ja"?"設定 / Settings":toneText("設定");
 sb.setAttribute("aria-label",LANG==="ja"?"設定":toneText("設定"));
 applyTheme(document.body.dataset.theme||"mio",false);
 if(save)localStorage.setItem("telaLang",LANG);
 if(toneReady){pollStatus();pollMyJobs();updFrames();}
 try{sbRender()}catch(e){}
}
document.querySelectorAll("#langBtns button").forEach(b=>
 b.addEventListener("click",()=>applyLang(b.dataset.langValue,true)));
const settingsPanel=$("settingsPanel"),settingsBtn=$("settingsBtn");
settingsBtn.addEventListener("click",e=>{e.stopPropagation();
 const open=settingsPanel.classList.toggle("open");
 settingsBtn.setAttribute("aria-expanded",open?"true":"false");});
document.addEventListener("click",e=>{
 if(settingsPanel.classList.contains("open")&&!settingsPanel.contains(e.target)){
  settingsPanel.classList.remove("open");settingsBtn.setAttribute("aria-expanded","false");}});
document.addEventListener("keydown",e=>{if(e.key==="Escape"){
 settingsPanel.classList.remove("open");settingsBtn.setAttribute("aria-expanded","false");}});
applyLang(LANG,false);

const fmtDur=sec=>{if(sec==null||isNaN(sec))return"";sec=Math.max(0,Math.round(sec));const m=Math.floor(sec/60),r=sec%60;return m?`${m}分${String(r).padStart(2,"0")}秒`:`${r}秒`};
const esc=t=>String(t??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
async function cancelJob(id){
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 const r=await fetch("/api/jobs/"+id+"?key="+encodeURIComponent($("key").value),{method:"DELETE"});
 const j=await r.json().catch(()=>({}));
 if(!r.ok){alert(toneText("取り消しエラー: "+(j.error||r.status)))}
 else{myJobIds=myJobIds.filter(x=>x!==id);delete jobState[id];
  monitorSeenDone.delete(id);delete qcCache[id];qcLoadingIds.delete(id);if(monitorJobId===id){monitorJobId=null;monitorPinned=false;monitorNewDone=false}
  localStorage.setItem("telaMyJobs",JSON.stringify(myJobIds));}
 pollStatus();pollMyJobs();
}
function renderQueue(s){
 const q=s.queue||[];
 const panel=$("queuePanel");
 if(!s.job&&!q.length){panel.style.display="none";return}
 panel.style.display="block";
 let h="";
 if(s.job)h+=`<div class="qitem"><span class="qpos run">${esc(toneText("実行中"))}</span><span class="qprompt">${esc(s.job.prompt||"")}</span><span class="qmeta">${esc(toneText(s.job.overtime?"仕上げ中（デコード/保存）":(s.job.stage||"")))} ${s.job.percent}%・${s.job.seconds??"?"}${esc(toneText("秒"))}・${esc(toneText("経過"))}${fmtDur(s.job.elapsed||0)}${s.job.estimate?`／${esc(toneText("推定約"))}${fmtDur(s.job.estimate)}`:""}</span><button class="qcancel" onclick="cancelJob('${s.job.id}')">${esc(toneText("🗑 削除"))}</button></div>`;
 q.forEach(it=>{h+=`<div class="qitem"><span class="qpos">${esc(toneText("待ち"))}${it.position}</span><span class="qprompt">${esc(it.prompt||"")}</span><span class="qmeta">${it.seconds??"?"}${esc(toneText("秒"))}・${esc(it.size||"")}</span><button class="qcancel" onclick="cancelJob('${it.id}')">${esc(toneText("取り消し"))}</button></div>`});
 $("queueList").innerHTML=h;
}
const fav=document.createElement("link");fav.rel="icon";document.head.appendChild(fav);
const setFav=e=>{fav.href="data:image/svg+xml,"+encodeURIComponent(`<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>${e}</text></svg>`)};
async function pollStatus(){
 try{
  const s=await (await fetch("/api/status")).json();
  if(s.boot_id&&s.boot_id!==BOOT_ID){location.reload();return}
  const b=$("busyBanner"),qc=s.queue_count||0;
  renderQueue(s);renderSystem(s);
  $("go").disabled=false;
  if(s.busy){
   document.body.dataset.state="busy";
   b.className="busy";
   $("busyText").textContent=toneText("生成中だにゃん（"+s.sources.join("・")+"）"+(qc?`・キュー待ち${qc}件`:""));
   $("busySub").textContent=toneText(s.job?`${s.job.overtime?"仕上げ中（デコード/保存）・推定超過":(s.job.stage||"")}・経過${fmtDur(s.job.elapsed||0)}${s.job.estimate?`／推定約${fmtDur(s.job.estimate)}`:""}`:"キューに追加できるにゃん");$("busyPct").textContent=s.job?Math.floor(s.job.percent||0)+"%":"";
   document.title=LANG!=="ja"?`🔴 ${toneText("生成中")}${qc?` · ${toneText("キュー")||"queue"} ${qc}`:""} — Tela Generation Console`
    :toneText(`🔴生成中${qc?`・待ち${qc}`:""} Tela Generation Console 🐱`).replace(" 🐱",isMioTheme()?" 🐱":"");setFav("🔴");
   $("go").textContent=toneText("➕ キューに追加する");
  }else if(s.expanding){
   document.body.dataset.state="converting";
   b.className="converting";
   $("busyText").textContent=toneText("プロンプト変換中だにゃん"+(qc?`・キュー待ち${qc}件`:""));
   $("busySub").textContent=toneText("Ollamaが変換してるにゃん。キュー投入はできるにゃん");$("busyPct").textContent="";
   document.title=LANG!=="ja"?`🟡 ${toneText("変換中")} — Tela Generation Console`:(isMioTheme()?"🟡変換中 Tela Generation Console 🐱":"🟡変換中 Tela Generation Console");setFav("🟡");
   $("go").textContent=toneText(qc?"➕ キューに追加する":"▶ 生成する");
  }else{
   document.body.dataset.state="idle";
   b.className="";
   $("busyText").textContent=toneText("生成できるにゃん"+(qc?`・キュー待ち${qc}件`:""));
   $("busySub").textContent="";$("busyPct").textContent="";
   document.title=LANG!=="ja"?"🟢 Tela Generation Console":(isMioTheme()?"🟢 Tela Generation Console 🐱":"🟢 Tela Generation Console");setFav("🟢");
   $("go").textContent=toneText(qc?"➕ キューに追加する":"▶ 生成する");
  }
 }catch(e){
  $("busyText").textContent=toneText("⚪ 状態が取れないにゃん");
  $("busySub").textContent=toneText("サーバーに届いてないかも");$("busyPct").textContent="";
 }
}
const sysHist={gpu:[],vram:[],cpu:[],ram:[]};
function drawGraph(cv,data,color){
 const ctx=cv.getContext("2d"),W=cv.width,H=cv.height;
 ctx.clearRect(0,0,W,H);
 ctx.strokeStyle="rgba(127,160,200,.18)";ctx.lineWidth=1;
 [0.25,0.5,0.75].forEach(f=>{ctx.beginPath();ctx.moveTo(0,H*f);ctx.lineTo(W,H*f);ctx.stroke()});
 if(data.length<2)return;
 const step=W/59;
 ctx.beginPath();
 data.forEach((v,i)=>{const x=W-(data.length-1-i)*step,y=H-4-(Math.max(0,Math.min(100,v))/100)*(H-10);
  i?ctx.lineTo(x,y):ctx.moveTo(x,y)});
 ctx.strokeStyle=color;ctx.lineWidth=3;ctx.lineJoin="round";ctx.stroke();
 ctx.lineTo(W,H);ctx.lineTo(W-(data.length-1)*step,H);ctx.closePath();
 ctx.fillStyle=color+"33";ctx.fill();
 const last=data[data.length-1];
 ctx.beginPath();ctx.arc(W-2,H-4-(Math.max(0,Math.min(100,last))/100)*(H-10),5,0,7);
 ctx.fillStyle=color;ctx.fill();
}
function pushHist(k,v){if(v==null||isNaN(v))return;sysHist[k].push(v);if(sysHist[k].length>60)sysHist[k].shift()}
let gpuSel=localStorage.getItem("telaGpuDevice")||"";
function renderSystem(s){
 const sys=s.system||{},ram=sys.ram;
 const gpus=sys.gpus&&sys.gpus.length?sys.gpus:(sys.gpu?[sys.gpu]:[]);
 const g=gpus.find(x=>String(x.index)===String(gpuSel))||gpus[0]||sys.gpu;
 const sel=$("gpuDevice");
 if(sel&&gpus.length&&sel.options.length!==gpus.length+1){
  sel.innerHTML='<option value="">'+esc(toneText("自動（0番）"))+"</option>"+
   gpus.map(x=>`<option value="${x.index}">GPU ${x.index}: ${esc(x.name)}（${x.vram_total_gb}GB）</option>`).join("");
  sel.value=gpuSel;
 }
 pushHist("gpu",g?g.percent:null);pushHist("vram",g?g.vram_percent:null);
 pushHist("cpu",sys.cpu_percent);pushHist("ram",ram?ram.percent:null);
 drawGraph($("gpuGraph"),sysHist.gpu,"#ff2ea6");
 drawGraph($("vramGraph"),sysHist.vram,"#8a5cff");
 drawGraph($("cpuGraph"),sysHist.cpu,"#00e5ff");
 drawGraph($("ramGraph"),sysHist.ram,"#00ffa3");
 $("gpuVal").innerHTML=g?`<b>${g.percent}%</b> ・ ${g.temp}℃`:"—";
 $("vramVal").innerHTML=g?`<b>${g.vram_used_gb}</b> / ${g.vram_total_gb} GB (${g.vram_percent}%)`:"—";
 $("cpuVal").innerHTML=sys.cpu_percent!=null?`<b>${sys.cpu_percent}%</b>`:"—";
 $("ramVal").innerHTML=ram?`<b>${ram.used_gb}</b> / ${ram.total_gb} GB (${ram.percent}%)`:"—";
}
toneReady=true;pollStatus();setInterval(pollStatus,2000);
$("gpuDevice").value=gpuSel;
$("gpuDevice").onchange=e=>{gpuSel=e.target.value;
 localStorage.setItem("telaGpuDevice",gpuSel);
 sysHist.gpu.length=0;sysHist.vram.length=0;pollStatus()};
const fmtGB=b=>(b/1e9).toFixed(1)+"GB";
async function pollModelFiles(){
 try{
  const j=await (await fetch("/api/model-files")).json();
  const dl=j.download||{};
  $("modelFiles").innerHTML=(j.files||[]).map(f=>
   `${f.ok?"✅":"⬜"} ${esc(toneText(f.label))}（${fmtGB(f.size)}）`).join("<br>")+
   (j.all_ok?"<br>"+esc(toneText("モデルは全部揃ってるにゃん")):
    "<br>"+esc(toneText("不足"))+" "+fmtGB(j.missing_bytes));
  $("modelDl").style.display=(!j.all_ok&&!dl.running)?"":"none";
  $("modelDl").textContent=toneText("⬇ 不足モデルをダウンロード")+
   (j.all_ok?"":"（"+fmtGB(j.missing_bytes)+"）");
  $("modelDlCancel").style.display=dl.running?"":"none";
  if(dl.running){
   const pct=dl.total_bytes?Math.round((dl.done_bytes+dl.file_done)/dl.total_bytes*100):0;
   $("modelDlStatus").textContent=toneText("ダウンロード中")+" "+pct+"% "+
    (dl.file||"")+" "+fmtGB(dl.file_done)+"/"+fmtGB(dl.file_total)+
    (dl.speed_bps?" ・ "+(dl.speed_bps/1e6).toFixed(0)+"MB/s":"");
  }else if(dl.error){
   $("modelDlStatus").textContent=toneText("ダウンロード失敗: ")+dl.error;
  }else if(dl.finished==="done"){
   $("modelDlStatus").textContent=toneText("ダウンロード完了にゃん🐾");
  }else $("modelDlStatus").textContent="";
  if(dl.running)setTimeout(pollModelFiles,2000);
 }catch(e){}
}
$("modelDl").onclick=async()=>{
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 localStorage.setItem("telaKey",$("key").value);
 const r=await fetch("/api/model-files/download",{method:"POST",
  headers:{"Content-Type":"application/json"},
  body:JSON.stringify({key:$("key").value})});
 const j=await r.json().catch(()=>({}));
 if(!r.ok)return alert(toneText("投入エラー: ")+(j.error||r.status));
 pollModelFiles();
};
$("modelDlCancel").onclick=async()=>{
 await fetch("/api/model-files/cancel",{method:"POST",
  headers:{"Content-Type":"application/json"},
  body:JSON.stringify({key:$("key").value})});
 setTimeout(pollModelFiles,1000);
};
pollModelFiles();
const showOne=(input,img)=>{input.onchange=e=>{const f=e.target.files[0];if(f){img.src=URL.createObjectURL(f);img.style.display="block"}}};
showOne($("img"),$("preview"));showOne($("last"),$("previewLast"));
$("mode").onchange=e=>{$("v2vBox").style.display=e.target.value==="v2v"?"block":"none"};
/* v61: reference images accumulate one by one (drag or select), max 8, removable */
let refFiles=[],v2vRefFiles=[];
function renderThumbs(boxId,files,onRemove){
 const box=$(boxId);box.innerHTML="";
 files.forEach((f,i)=>{
  const w=document.createElement("div");w.className="thumbwrap";
  const img=document.createElement("img");img.src=URL.createObjectURL(f);img.alt=f.name||"";
  const num=document.createElement("span");num.className="thumbnum";num.textContent=(i+1)+"/"+files.length;
  const del=document.createElement("button");del.type="button";del.className="thumbdel";
  del.textContent="×";del.title=toneText("削除");del.onclick=()=>onRemove(i);
  w.append(img,num,del);box.appendChild(w);
 });
}
function renderRefThumbs(){renderThumbs("refThumbs",refFiles,i=>{refFiles.splice(i,1);renderRefThumbs()})}
function renderV2vThumbs(){
 const prev=v2vRefFiles.map((f,i)=>($("charDesc"+(i+1))||{}).value||"");
 renderThumbs("v2vThumbs",v2vRefFiles,i=>{v2vRefFiles.splice(i,1);renderV2vThumbs()});
 $("charDescs").innerHTML=v2vRefFiles.map((f,i)=>`<label>${i+2}${esc(toneText("番目のキャラ説明"))}</label><input id="charDesc${i+1}" placeholder="${esc(toneText("例: the "))}${i===0?"man on the left":"woman on the right"}...">`).join("");
 v2vRefFiles.forEach((f,i)=>{const el=$("charDesc"+(i+1));if(el&&prev[i])el.value=prev[i]});
}
function addRefFiles(list){
 [...list].filter(f=>f.type.startsWith("image/")).forEach(f=>{if(refFiles.length<8)refFiles.push(f)});
 renderRefThumbs();
}
function addV2vRefFiles(list){
 [...list].filter(f=>f.type.startsWith("image/")).forEach(f=>{if(v2vRefFiles.length<8)v2vRefFiles.push(f)});
 renderV2vThumbs();
}
$("v2vRefs").onchange=e=>{addV2vRefFiles(e.target.files);e.target.value=""};
$("refs").onchange=e=>{addRefFiles(e.target.files);e.target.value=""};
[["refs","refThumbs",addRefFiles],["v2vRefs","v2vThumbs",addV2vRefFiles]].forEach(([inputId,boxId,add])=>{
 [$(inputId),$(boxId)].forEach(el=>{
  el.addEventListener("dragover",e=>{e.preventDefault()});
  el.addEventListener("drop",e=>{e.preventDefault();add(e.dataTransfer.files)});
 });
});
const updFrames=()=>{const s=Math.max(1,Math.min(30,parseFloat($("seconds").value)||5.2));$("framesNote").textContent=toneText(`= ${Math.round(s*24)}フレーム（24fps）`)};
$("seconds").oninput=updFrames;updFrames();
$("key").value=localStorage.getItem("telaKey")||"";
$("saveDir").value=localStorage.getItem("telaSaveDir")||"";
$("saveDir").addEventListener("change",()=>localStorage.setItem("telaSaveDir",$("saveDir").value.trim()));
$("saveDirClear").onclick=()=>{$("saveDir").value="";localStorage.removeItem("telaSaveDir")};
let dirCurrent="",dirParent=null;
function dirTexts(){$("dirTitle").textContent=toneText("保存先フォルダを選択");
 $("dirUp").textContent=toneText("⬆ 上へ");$("dirDrives").textContent=toneText("💽 ドライブ");
 $("dirCancel").textContent=toneText("キャンセル");$("dirSelect").textContent=toneText("このフォルダを選択");}
async function loadDirs(path){
 dirTexts();$("dirList").innerHTML=`<button type="button" disabled>${esc(toneText("読み込み中…"))}</button>`;
 try{
  const r=await fetch("/api/list-dirs",{method:"POST",headers:{"Content-Type":"application/json"},
   body:JSON.stringify({key:$("key").value,path:path||""})});
  const j=await r.json().catch(()=>({}));
  if(!r.ok)throw new Error(j.error||r.status);
  dirCurrent=j.path||"";dirParent=j.parent;$("dirPath").value=dirCurrent;
  $("dirUp").disabled=!dirParent&&!dirCurrent;
  $("dirSelect").disabled=!dirCurrent;
  const dirs=j.dirs||[];
  $("dirList").innerHTML=dirs.length?dirs.map(d=>
   `<button type="button" data-dir="${esc(d.path)}">📁 ${esc(d.name)}</button>`).join("")
   :`<button type="button" disabled>${esc(toneText("フォルダがありません"))}</button>`;
  document.querySelectorAll("#dirList button[data-dir]").forEach(b=>
   b.onclick=()=>loadDirs(b.dataset.dir));
 }catch(e){$("dirList").innerHTML=`<button type="button" disabled>${esc(toneText(String(e.message||e)))}</button>`}
}
$("saveDirBrowse").onclick=()=>{
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 localStorage.setItem("telaKey",$("key").value);
 $("dirPicker").classList.add("open");
 loadDirs($("saveDir").value.trim());};
$("dirCancel").onclick=()=>$("dirPicker").classList.remove("open");
$("dirPicker").addEventListener("click",e=>{if(e.target.id==="dirPicker")$("dirPicker").classList.remove("open")});
$("dirDrives").onclick=()=>loadDirs("");
$("dirUp").onclick=()=>loadDirs(dirParent||"");
$("dirPath").addEventListener("keydown",e=>{if(e.key==="Enter")loadDirs($("dirPath").value.trim())});
$("dirSelect").onclick=()=>{const p=($("dirPath").value.trim()||dirCurrent);
 if(!p)return;loadDirs(p).then(()=>{if(dirCurrent){$("saveDir").value=dirCurrent;
  localStorage.setItem("telaSaveDir",dirCurrent);$("dirPicker").classList.remove("open");}});};

$("voiceAudio").checked=localStorage.getItem("telaVoiceAudio")!=="0";
$("sfxAudio").checked=localStorage.getItem("telaSfxAudio")!=="0";
$("voiceAudio").addEventListener("change",()=>localStorage.setItem("telaVoiceAudio",$("voiceAudio").checked?"1":"0"));
$("sfxAudio").addEventListener("change",()=>localStorage.setItem("telaSfxAudio",$("sfxAudio").checked?"1":"0"));
$("smoothDerope").checked=localStorage.getItem("telaSmoothDerope")==="1";
$("smoothDerope").addEventListener("change",()=>localStorage.setItem("telaSmoothDerope",$("smoothDerope").checked?"1":"0"));
/* ===== v25: cinema camera picker (checkbox -> prompt) ===== */
const CAMERA_CATS=[
 {id:"shot",ja:"ショットサイズ（複数=上から順に遷移）",en:"Shot size (multiple = sequence)",multi:true,opts:[
  ["全身遠景","extreme long shot"],["ロング","long shot"],["全身","full shot"],
  ["膝上","medium long shot"],["腰上","medium shot"],["胸上","medium close-up"],
  ["顔アップ","close-up"],["目・手アップ","extreme close-up"],
  ["肩越し","over-the-shoulder shot"],["主観POV","POV shot"],["2人","two shot"],
  ["商品アップ","product close-up"],["指先ドアップ","fingertip extreme close-up"],
  ["目ドアップ","eye extreme close-up"]]},
 {id:"angle",ja:"カメラアングル",en:"Camera angle",multi:false,opts:[
  ["目線","eye-level angle"],["俯瞰気味","high angle"],["煽り","low angle"],
  ["真俯瞰","bird's-eye view"],["地面から","worm's-eye view"],["斜め構図","Dutch angle"],
  ["真横","profile shot"],["斜め45度","three-quarter view"],["背後","back shot"],["正面","frontal shot"]]},
 {id:"movement",ja:"カメラワーク（複数可）",en:"Camera movement (multiple)",multi:true,opts:[
  ["固定","static locked-off camera"],["ゆっくり寄る","slow dolly-in"],["ゆっくり引く","slow dolly-out"],
  ["並走","tracking shot"],["追いかける","follow shot"],["前から後退","leading shot"],
  ["弧を描く","arc shot"],["周回","orbit shot"],["上昇","crane up"],["下降","crane down"],
  ["パン","pan"],["ティルト","tilt"],["ズームイン","zoom in"],["ズームアウト","zoom out"],
  ["手持ち","handheld camera"],["ステディカム","Steadicam shot"],["ピント移動","rack focus"],
  ["高速パン","whip pan"],["ドリーズーム","dolly zoom"]]},
 {id:"lens",ja:"レンズ・被写界深度",en:"Lens / depth of field",multi:false,opts:[
  ["広角","wide-angle lens"],["超広角","ultra-wide lens"],["魚眼","fisheye lens"],["標準","normal lens"],
  ["中望遠","medium telephoto lens"],["望遠圧縮","telephoto lens with lens compression"],
  ["背景ぼかし","shallow depth of field"],["全焦点","deep focus"],["アナモルフィック","anamorphic lens look"],
  ["チルトシフト","tilt-shift miniature effect"]]},
 {id:"composition",ja:"構図",en:"Composition",multi:false,opts:[
  ["三分割","rule of thirds"],["中央","center framing"],["左右対称","symmetrical composition"],
  ["誘導線","leading lines"],["枠の中の枠","frame within a frame"],["余白多め","negative space"],
  ["手前越し","foreground framing"],["視線先に余白","looking room"]]},
 {id:"lighting",ja:"照明・質感（複数可）",en:"Lighting / look (multiple)",multi:true,opts:[
  ["キーライト","key light"],["柔らかい光","soft light"],["硬い光","hard light"],["輪郭光","rim light"],["逆光","backlight"],
  ["明るい","high-key lighting"],["暗い影多め","low-key lighting"],["自然光","natural light"],
  ["画面内の灯り","practical lights"],["シルエット","silhouette lighting"],
  ["映画色調・粒子","cinematic color grade with film grain"]]},
 {id:"texture",ja:"質感（複数可）",en:"Texture (multiple)",multi:true,timed:true,opts:[
  ["フィルムグレイン","film grain"],["シネマティックカラー","cinematic color grade"],
  ["ティール&オレンジ","teal and orange color grade"],["アナモルフィックフレア","anamorphic lens flare"],
  ["レンズフレア","lens flare"],["ビネット","vignette"],["ブルーム","bloom"],
  ["ハレーション","halation"],["モノクロ","black and white"],["セピア","sepia tone"]]},
 {id:"atmosphere",ja:"時間・空気（複数可）",en:"Time / atmosphere (multiple)",multi:true,timed:true,opts:[
  ["スローモーション","slow motion"],["モーションブラー","motion blur"],["フォグ/ヘイズ","fog / haze"],
  ["雨","rain"],["雪","snow"],["塵の粒子","dust particles"],["ゴールデンアワー","golden hour light"],
  ["ブルーアワー","blue hour light"],["ネオン照明","neon lighting"],["シルエット逆光","silhouette backlight"]]},
 {id:"special",ja:"特殊効果（複数可）",en:"Special effects (multiple)",multi:true,timed:true,opts:[
  ["マッチカット","match cut transition"],["フリーズ","freeze frame"],["タイムラプス","time-lapse"],
  ["ハイパーラプス","hyperlapse"],["スプリットディオプター","split diopter"],["赤外線風","infrared look"]]},
];

/* v25 camera icons: lightweight inline SVG diagrams (no external images) */
/* Replace a diagram with a real animated file: drop e.g.
   camera/pan.gif (or .webm) next to this server and add one line:
   "pan":{gif:"/assets/camera/pan.gif"} / {webm:"/assets/camera/pan.webm"}.
   Empty = animated SVG diagram (default, no external files). */
const CAMERA_MEDIA={
 "extreme long shot":{img:"/assets/camera/shot_els.webp"},
 "long shot":{img:"/assets/camera/shot_ls.webp"},
 "full shot":{img:"/assets/camera/shot_fs.webp"},
 "medium long shot":{img:"/assets/camera/shot_mls.webp"},
 "medium shot":{img:"/assets/camera/shot_ms.webp"},
 "medium close-up":{img:"/assets/camera/shot_mcu.webp"},
 "close-up":{img:"/assets/camera/shot_cu.webp"},
 "extreme close-up":{img:"/assets/camera/shot_ecu.webp"},
 "over-the-shoulder shot":{img:"/assets/camera/shot_ots.webp"},
 "POV shot":{img:"/assets/camera/shot_pov.webp"},
 "two shot":{img:"/assets/camera/shot_two_shot.webp"},
 "eye-level angle":{img:"/assets/camera/angle_eye_level.webp"},
 "high angle":{img:"/assets/camera/angle_high_angle.webp"},
 "low angle":{img:"/assets/camera/angle_low_angle.webp"},
 "bird's-eye view":{img:"/assets/camera/angle_birds_eye.webp"},
 "worm's-eye view":{img:"/assets/camera/angle_worms_eye.webp"},
 "Dutch angle":{img:"/assets/camera/angle_dutch.webp"},
 "profile shot":{img:"/assets/camera/angle_profile.webp"},
 "three-quarter view":{img:"/assets/camera/angle_three_quarter.webp"},
 "back shot":{img:"/assets/camera/angle_back.webp"},
 "frontal shot":{img:"/assets/camera/angle_front.webp"},
 "pan":{gif:"/assets/camera/move_pan.gif"},
 "tilt":{gif:"/assets/camera/move_tilt.gif"},
 "slow dolly-in":{gif:"/assets/camera/move_dolly_in.gif"},
 "slow dolly-out":{gif:"/assets/camera/move_dolly_out.gif"},
 "tracking shot":{gif:"/assets/camera/move_tracking_follow.gif"},
 "follow shot":{gif:"/assets/camera/move_tracking_follow.gif"},
 "leading shot":{gif:"/assets/camera/move_lead.gif"},
 "arc shot":{gif:"/assets/camera/move_arc.gif"},
 "orbit shot":{gif:"/assets/camera/move_orbit.gif"},
 "crane up":{gif:"/assets/camera/move_crane_up.gif"},
 "crane down":{gif:"/assets/camera/move_crane_down.gif"},
 "zoom in":{gif:"/assets/camera/move_zoom_in.gif"},
 "zoom out":{gif:"/assets/camera/move_zoom_out.gif"},
 "whip pan":{gif:"/assets/camera/move_whip_pan.gif"},
 "rack focus":{gif:"/assets/camera/move_rack_focus.gif"},
 "handheld camera":{gif:"/assets/camera/move_handheld.gif"},
 "Steadicam shot":{gif:"/assets/camera/move_gimbal.gif"},
 "static locked-off camera":{gif:"/assets/camera/move_locked_off.gif"},
 "wide-angle lens":{img:"/assets/camera/lens_wide.webp"},
 "normal lens":{img:"/assets/camera/lens_normal.webp"},
 "medium telephoto lens":{img:"/assets/camera/lens_short_tele.webp"},
 "telephoto lens with lens compression":{img:"/assets/camera/lens_tele_compression.webp"},
 "shallow depth of field":{img:"/assets/camera/lens_shallow_dof.webp"},
 "deep focus":{img:"/assets/camera/lens_deep_dof.webp"},
 "rule of thirds":{img:"/assets/camera/comp_thirds.webp"},
 "center framing":{img:"/assets/camera/comp_center.webp"},
 "symmetrical composition":{img:"/assets/camera/comp_symmetry.webp"},
 "frame within a frame":{img:"/assets/camera/comp_frame_within.webp"},
 "negative space":{img:"/assets/camera/comp_negative_space.webp"},
 "leading lines":{img:"/assets/camera/comp_leading_lines.webp"},
 "key light":{img:"/assets/camera/light_key.webp"},
 "rim light":{img:"/assets/camera/light_rim.webp"},
 "high-key lighting":{img:"/assets/camera/light_high_key.webp"},
 "low-key lighting":{img:"/assets/camera/light_low_key.webp"},
 "hard light":{img:"/assets/camera/light_hard.webp"},
 "soft light":{img:"/assets/camera/light_soft.webp"},
 "silhouette lighting":{img:"/assets/camera/light_silhouette.webp"},
 "silhouette backlight":{img:"/assets/camera/atmosphere_backlit_silhouette.webp"},
 "practical lights":{img:"/assets/camera/light_neon_practical.webp"},
 "neon lighting":{img:"/assets/camera/atmosphere_neon_lighting.webp"},
 "dolly zoom":{gif:"/assets/camera/move_dolly_zoom.gif"},
 "ultra-wide lens":{img:"/assets/camera/lens_ultra_wide.webp"},
 "fisheye lens":{img:"/assets/camera/lens_extra_fisheye.webp"},
 "anamorphic lens look":{img:"/assets/camera/lens_anamorphic.webp"},
 "tilt-shift miniature effect":{img:"/assets/camera/lens_extra_tilt_shift.webp"},
 "foreground framing":{img:"/assets/camera/comp_foreground.webp"},
 "looking room":{img:"/assets/camera/comp_looking_room.webp"},
 "backlight":{img:"/assets/camera/light_backlight.webp"},
 "natural light":{img:"/assets/camera/light_natural.webp"},
 "cinematic color grade with film grain":{img:"/assets/camera/light_cinematic_grain.webp"},
 "film grain":{img:"/assets/camera/texture_film_grain.webp"},
 "cinematic color grade":{img:"/assets/camera/texture_cinematic_color.webp"},
 "teal and orange color grade":{img:"/assets/camera/texture_teal_orange.webp"},
 "anamorphic lens flare":{img:"/assets/camera/texture_anamorphic_flare.webp"},
 "lens flare":{img:"/assets/camera/texture_lens_flare.webp"},
 "vignette":{img:"/assets/camera/texture_vignette.webp"},
 "bloom":{img:"/assets/camera/texture_bloom.webp"},
 "halation":{img:"/assets/camera/texture_halation.webp"},
 "black and white":{img:"/assets/camera/texture_monochrome.webp"},
 "sepia tone":{img:"/assets/camera/texture_sepia.webp"},
 "slow motion":{img:"/assets/camera/atmosphere_slow_motion.webp"},
 "motion blur":{img:"/assets/camera/atmosphere_motion_blur.webp"},
 "fog / haze":{img:"/assets/camera/atmosphere_fog_haze.webp"},
 "rain":{img:"/assets/camera/atmosphere_rain.webp"},
 "snow":{img:"/assets/camera/atmosphere_snow.webp"},
 "dust particles":{img:"/assets/camera/atmosphere_dust.webp"},
 "golden hour light":{img:"/assets/camera/atmosphere_golden_hour.webp"},
 "blue hour light":{img:"/assets/camera/atmosphere_blue_hour.webp"},
 "match cut transition":{img:"/assets/camera/special_match_cut.webp"},
 "freeze frame":{img:"/assets/camera/special_freeze_frame.webp"},
 "time-lapse":{img:"/assets/camera/special_time_lapse.webp"},
 "hyperlapse":{img:"/assets/camera/special_hyperlapse.webp"},
 "split diopter":{img:"/assets/camera/special_split_diopter.webp"},
 "infrared look":{img:"/assets/camera/special_infrared.webp"}
};
function camMedia(val){
 const m=CAMERA_MEDIA[val];if(!m)return "";
 if(m.webm)return `<video class="cammedia" src="${esc(m.webm)}" autoplay muted loop playsinline aria-hidden="true"></video>`;
 if(m.gif)return `<img class="cammedia" src="${esc(m.gif)}" alt="" aria-hidden="true">`;
 if(m.img)return `<img class="cammedia" src="${esc(m.img)}" alt="" loading="lazy" aria-hidden="true">`;
 return "";
}
function camIcon(cat,val){
 const media=camMedia(val);if(media)return media;
 const _slug=val.toLowerCase().replace(/[^a-z0-9]+/g,"-").replace(/^-|-$/g,"");
 const S=(inner)=>`<svg class="camicon cam-anim-${_slug}" viewBox="0 0 40 28" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">${inner}</svg>`;
 /* mannequin figure (self-made SVG, no external/copyrighted image) */
 const person=(x,y,s)=>`<g fill="currentColor" stroke="none" opacity=".92">
  <circle cx="${x}" cy="${y}" r="${3.1*s}"/>
  <path d="M${x-1.1*s} ${y+3.2*s} L${x+1.1*s} ${y+3.2*s} L${x+2.6*s} ${y+5*s} L${x+1.7*s} ${y+10.5*s} L${x-1.7*s} ${y+10.5*s} L${x-2.6*s} ${y+5*s} Z"/>
  <path d="M${x-2.4*s} ${y+5.2*s} L${x-5.2*s} ${y+9.5*s} L${x-3.9*s} ${y+10.6*s} L${x-1.5*s} ${y+7*s} Z"/>
  <path d="M${x+2.4*s} ${y+5.2*s} L${x+5.2*s} ${y+9.5*s} L${x+3.9*s} ${y+10.6*s} L${x+1.5*s} ${y+7*s} Z"/>
  <path d="M${x-1.6*s} ${y+10.5*s} L${x-.2*s} ${y+10.5*s} L${x-2.8*s} ${y+17*s} L${x-4.3*s} ${y+16.4*s} Z"/>
  <path d="M${x+.2*s} ${y+10.5*s} L${x+1.6*s} ${y+10.5*s} L${x+4.3*s} ${y+16.4*s} L${x+2.8*s} ${y+17*s} Z"/>
  <circle cx="${x-4.6*s}" cy="${y+10*s}" r="${1*s}"/><circle cx="${x+4.6*s}" cy="${y+10*s}" r="${1*s}"/>
 </g>`;
 const cam=(x,y,a)=>`<g transform="translate(${x} ${y}) rotate(${a})"><rect x="-5" y="-3.5" width="8" height="7"/><path d="M3 -2 L8 -4.5 V4.5 L3 2 Z"/></g>`;
 const arrow=(x1,y1,x2,y2)=>`<path d="M${x1} ${y1} L${x2} ${y2}"/><path d="M${x2} ${y2} l-4 -1 M${x2} ${y2} l-1 4"/>`;
 if(cat==="shot"){
  const m={"extreme long shot":[20,7,.55,26],"long shot":[20,5,.8,24],"full shot":[20,4,1,24],
   "medium long shot":[20,3,1.25,25],"medium shot":[20,2,1.6,26],"medium close-up":[20,1,2,27],
   "close-up":[20,4,3,28],"extreme close-up":[20,8,4.2,28]}[val];
  if(val==="close-up")return S(`<rect x="3" y="2" width="34" height="24"/><circle cx="20" cy="12" r="7"/><path d="M9 26 Q20 17 31 26"/>`);
  if(val==="extreme close-up")return S(`<rect x="3" y="2" width="34" height="24"/><path d="M7 14 Q20 4 33 14 Q20 24 7 14Z"/><circle cx="20" cy="14" r="4.5"/><circle cx="20" cy="14" r="1.5" fill="currentColor"/>`);
  if(m)return S(`<rect x="3" y="2" width="34" height="24"/>${person(m[0],m[1],m[2])}<path d="M3 ${m[3]} H37" stroke-dasharray="3 3"/>`);
  if(val==="over-the-shoulder shot")return S(`<circle cx="11" cy="17" r="7"/><path d="M3 27 Q11 20 19 27"/>${person(29,5,.85)}`);
  return S(`<path d="M4 14 Q20 2 36 14 Q20 26 4 14Z"/><circle cx="20" cy="14" r="5"/><circle cx="20" cy="14" r="1.6" fill="currentColor"/>`);
 }
 if(cat==="angle"){
  const pos={"eye-level angle":[7,14,0],"high angle":[7,5,28],"low angle":[7,23,-28],
   "bird's-eye view":[20,4,90],"worm's-eye view":[20,25,-90],"Dutch angle":[7,14,0],
   "profile shot":[6,14,0],"three-quarter view":[8,8,24],"back shot":[7,14,0],
   "frontal shot":[7,14,0]}[val]||[7,14,0];
  let extra="";
  if(val==="Dutch angle")extra=`<g transform="rotate(-14 27 14)">${person(27,6,.75)}</g><path d="M18 24 L38 18" stroke-dasharray="3 3"/>`;
  else if(val==="back shot")extra=`<circle cx="28" cy="8" r="4"/><path d="M21 25 Q28 13 35 25"/>`;
  else if(val==="profile shot")extra=`<circle cx="29" cy="8" r="4"/><path d="M33 8 L37 10 L33 12 M29 12 V24"/>`;
  else extra=person(28,val==="bird's-eye view"?11:6,.75);
  return S(`${cam(pos[0],pos[1],pos[2])}<path d="M14 ${pos[1]} L22 13" stroke-dasharray="2.5 2.5"/>${extra}`);
 }
 if(cat==="movement"){
  const subj=person(20,6,.7);
  const map={
   "static locked-off camera":`${cam(7,14,0)}<path d="M14 14 H24" stroke-dasharray="2.5 2.5"/>`,
   "slow dolly-in":arrow(5,14,15,14),"slow dolly-out":arrow(15,14,5,14),
   "tracking shot":arrow(5,23,35,23),"follow shot":arrow(6,14,14,14),
   "leading shot":arrow(14,14,6,14),
   "arc shot":`<path d="M6 22 A17 17 0 0 1 34 22"/><path d="M34 22 l-5 -1 M34 22 l-1 -5"/>`,
   "orbit shot":`<ellipse cx="20" cy="15" rx="16" ry="9"/><path d="M36 15 l-5 -2 M36 15 l-2 4"/>`,
   "crane up":arrow(7,24,7,5),"crane down":arrow(7,5,7,24),
   "pan":`<path d="M6 9 A18 18 0 0 1 34 9"/><path d="M34 9 l-5 0 M34 9 l-2 4"/>`,
   "tilt":`<path d="M33 5 A18 18 0 0 1 33 23"/><path d="M33 23 l-4 -2 M33 23 l0 -5"/>`,
   "zoom in":`<path d="M6 6 L15 11 M6 22 L15 17 M34 6 L25 11 M34 22 L25 17"/>`,
   "zoom out":`<path d="M15 11 L6 6 M15 17 L6 22 M25 11 L34 6 M25 17 L34 22"/>`,
   "handheld camera":`<path d="M4 20 L10 9 L15 19 L21 8 L27 18 L34 9"/>`,
   "Steadicam shot":`<path d="M4 18 Q12 8 20 15 T36 12"/>`,
   "rack focus":`<circle cx="11" cy="14" r="6"/><circle cx="30" cy="14" r="3"/>${arrow(18,14,25,14)}`,
   "whip pan":`<path d="M3 9 H28 M3 14 H34 M3 19 H28"/><path d="M34 14 l-5 -3 M34 14 l-5 3"/>`,
   "dolly zoom":`<path d="M5 5 L14 11 M5 23 L14 17"/>${arrow(16,14,24,14)}<rect x="27" y="5" width="9" height="18"/>`};
  const slug=val.toLowerCase().replace(/[^a-z]+/g,"-").replace(/^-|-$/g,"")
    .replace("slow-","").replace("-camera","").replace("-shot","")
    .replace("static-locked-off","static");
  return S(`<g class="mv mv-${slug}">`+subj+(map[val]||arrow(5,14,15,14))+"</g>");
 }
 if(cat==="lens"){
  if(val.includes("shallow"))return S(`<circle cx="14" cy="14" r="6"/><circle cx="30" cy="9" r="4" opacity=".45"/><circle cx="32" cy="20" r="5" opacity=".3"/>`);
  if(val.includes("deep"))return S(`<circle cx="10" cy="14" r="4"/><circle cx="21" cy="14" r="4"/><circle cx="32" cy="14" r="4"/><path d="M4 24 H36"/>`);
  if(val.includes("anamorphic"))return S(`<ellipse cx="20" cy="14" rx="15" ry="7"/><path d="M2 14 H38"/>`);
  if(val.includes("fisheye"))return S(`<circle cx="20" cy="14" r="11"/><path d="M9 14 Q20 6 31 14 Q20 22 9 14Z"/><circle cx="20" cy="14" r="2.5"/>`);
  if(val.includes("tilt-shift"))return S(`<path d="M3 10 H37 M3 18 H37" stroke-dasharray="3 3"/>${person(20,8,.6)}`);
  const wide=val.includes("ultra")?16:val.includes("wide")?13:val.includes("telephoto lens with")?5:val.includes("medium telephoto")?7:10;
  return S(`<circle cx="13" cy="14" r="7"/><circle cx="13" cy="14" r="3"/><path d="M19 11 L37 ${14-wide} M19 17 L37 ${14+wide}"/>`);
 }
 if(cat==="composition"){
  const frame=`<rect x="3" y="2" width="34" height="24"/>`;
  if(val==="rule of thirds")return S(frame+`<path d="M14 2 V26 M26 2 V26 M3 10 H37 M3 18 H37"/><circle cx="26" cy="10" r="2.6" fill="currentColor"/>`);
  if(val==="center framing")return S(frame+person(20,5,.8));
  if(val==="symmetrical composition")return S(frame+`<path d="M20 2 V26" stroke-dasharray="3 3"/>${person(11,6,.65)}${person(29,6,.65)}`);
  if(val==="leading lines")return S(frame+`<path d="M3 26 L18 12 M37 26 L22 12 M3 2 L18 12 M37 2 L22 12"/><circle cx="20" cy="11" r="2.5"/>`);
  if(val==="frame within a frame")return S(frame+`<rect x="11" y="6" width="18" height="16"/>${person(20,8,.55)}`);
  if(val==="negative space")return S(frame+person(31,15,.55));
  if(val==="foreground framing")return S(frame+`<circle cx="8" cy="18" r="7" opacity=".55"/>${person(28,6,.7)}`);
  return S(frame+person(11,6,.7)+arrow(17,9,33,9));
 }
 if(cat==="texture"||cat==="atmosphere"||cat==="special"){
  const p=person(20,7,.72);
  if(val.includes("flare"))return S(p+`<path d="M2 14 H38 M8 8 L32 20 M32 8 L8 20"/><circle cx="20" cy="14" r="3"/>`);
  if(val==="film grain")return S(`<rect x="3" y="3" width="34" height="22"/>`+[[9,8],[16,18],[24,9],[31,19],[13,13],[28,14]].map(q=>`<circle cx="${q[0]}" cy="${q[1]}" r="1.1" fill="currentColor"/>`).join(""));
  if(val.includes("color grade"))return S(`<rect x="3" y="3" width="16" height="22"/><rect x="21" y="3" width="16" height="22" fill="currentColor" opacity=".35"/>`);
  if(val==="vignette")return S(`<rect x="3" y="2" width="34" height="24" fill="currentColor" opacity=".3"/><ellipse cx="20" cy="14" rx="10" ry="7" fill="none"/>`+p);
  if(val==="bloom"||val==="halation")return S(`<circle cx="20" cy="13" r="5"/><circle cx="20" cy="13" r="9" opacity=".55"/><circle cx="20" cy="13" r="12" opacity=".3"/>`);
  if(val==="black and white")return S(`<rect x="3" y="3" width="17" height="22" fill="currentColor"/><rect x="20" y="3" width="17" height="22"/>`);
  if(val==="sepia tone")return S(`<rect x="3" y="3" width="34" height="22" fill="currentColor" opacity=".4"/>`+p);
  if(val==="slow motion")return S(p+`<path d="M5 23 H30"/><path d="M30 23 l-4 -2 M30 23 l-4 2"/><circle cx="33" cy="8" r="4"/><path d="M33 8 V5 M33 8 L35 9"/>`);
  if(val==="motion blur")return S(`<path d="M3 9 H18 M3 14 H20 M3 19 H18"/>`+person(27,7,.72));
  if(val==="fog / haze")return S(p+`<path d="M3 18 Q12 15 20 18 T37 18 M3 23 Q12 20 20 23 T37 23"/>`);
  if(val==="rain")return S(p+`<path d="M8 3 L6 9 M16 3 L14 9 M24 3 L22 9 M32 3 L30 9"/>`);
  if(val==="snow")return S(p+[[8,6],[16,4],[25,7],[33,5],[12,11],[30,12]].map(q=>`<path d="M${q[0]-2} ${q[1]} H${q[0]+2} M${q[0]} ${q[1]-2} V${q[1]+2}"/>`).join(""));
  if(val==="dust particles")return S(p+[[8,7],[14,12],[28,6],[33,15],[10,20]].map(q=>`<circle cx="${q[0]}" cy="${q[1]}" r="1.2" fill="currentColor"/>`).join(""));
  if(val.includes("hour"))return S(`<circle cx="20" cy="17" r="6"/><path d="M3 24 H37 M20 5 V8 M9 9 L11 12 M31 9 L29 12"/>`);
  if(val==="neon lighting")return S(`<rect x="6" y="5" width="28" height="15" rx="3"/><path d="M11 12 H29 M11 16 H23"/>`+person(20,15,.45));
  if(val==="silhouette backlight")return S(`<circle cx="20" cy="8" r="5"/>${person(20,10,.8)}`);
  if(val==="match cut transition")return S(`<circle cx="12" cy="14" r="7"/><rect x="25" y="7" width="11" height="14"/>`+arrow(19,14,24,14));
  if(val==="freeze frame")return S(p+`<path d="M31 5 V19 M26 8 L36 8"/>`);
  if(val.includes("lapse"))return S(`<circle cx="14" cy="14" r="8"/><path d="M14 14 V8 M14 14 L19 16"/>`+arrow(25,20,35,20));
  if(val==="split diopter")return S(`<path d="M20 2 V26"/><circle cx="10" cy="14" r="5"/><circle cx="30" cy="14" r="3"/>`);
  if(val==="infrared look")return S(`<circle cx="31" cy="7" r="4"/><path d="M8 25 V14 M4 18 Q8 10 12 18 M20 25 V12 M15 17 Q20 8 25 17"/>`);
  return S(p);
 }
 // lighting
 const sun=(x,y)=>`<circle cx="${x}" cy="${y}" r="3.4"/><path d="M${x-6} ${y} H${x-4.5} M${x+4.5} ${y} H${x+6} M${x} ${y-6} V${y-4.5} M${x} ${y+4.5} V${y+6}"/>`;
 if(val==="rim light")return S(person(20,5,.85)+`<path d="M14 4 Q20 -1 26 4 M13 10 Q11 18 14 25 M27 10 Q29 18 26 25"/>`);
 if(val==="backlight"||val==="silhouette lighting")return S(sun(20,7)+`<circle cx="20" cy="15" r="5" fill="currentColor"/><path d="M12 27 Q20 18 28 27" fill="currentColor"/>`);
 if(val==="high-key lighting")return S(sun(8,8)+sun(32,8)+person(20,8,.7));
 if(val==="low-key lighting")return S(`<rect x="3" y="2" width="34" height="24" fill="currentColor" opacity=".22"/>`+sun(8,8)+person(24,7,.75));
 if(val==="practical lights")return S(`<path d="M8 25 V12 M4 12 H12 L10 6 H6 Z"/>${person(26,7,.7)}`);
 if(val==="cinematic color grade with film grain")return S(`<rect x="3" y="3" width="34" height="22"/><circle cx="10" cy="9" r="1" fill="currentColor"/><circle cx="18" cy="18" r="1" fill="currentColor"/><circle cx="28" cy="8" r="1" fill="currentColor"/><circle cx="33" cy="20" r="1" fill="currentColor"/><path d="M3 21 Q14 12 24 18 T37 13"/>`);
 if(val==="hard light")return S(sun(7,7)+person(24,7,.75)+`<path d="M18 25 L34 25 L28 19"/>`);
 if(val==="natural light")return S(sun(8,8)+`<path d="M13 12 L24 18 M12 17 L23 22"/>${person(28,8,.65)}`);
 return S(sun(8,8)+`<path d="M13 11 Q19 14 24 17" stroke-dasharray="2.5 2.5"/>${person(28,8,.65)}`);
}
let cinemaMode=localStorage.getItem("telaCinemaMode")==="1";
let cameraState={};
try{cameraState=JSON.parse(localStorage.getItem("telaCamera")||"{}")}catch(e){cameraState={}}
function _camTerm(v){return (v&&typeof v==="object")?v.term:v}
function cameraSelection(){
 if(!cinemaMode)return {};
 const out={};
 CAMERA_CATS.forEach(c=>{
  const raw=(cameraState[c.id]||[]).filter(v=>c.opts.some(o=>o[1]===_camTerm(v)));
  const vals=c.timed?raw.map(v=>{
    const it={term:_camTerm(v)};
    if(v&&typeof v==="object"){
      if(v.start!==undefined&&v.start!=="")it.start=Number(v.start);
      if(v.end!==undefined&&v.end!=="")it.end=Number(v.end);
      if(v.strength)it.strength=v.strength;
    }
    return it;
  }):raw.map(_camTerm);
  if(vals.length)out[c.id]=c.multi?vals:vals.slice(0,1);
 });
 return out;
}
function saveCamera(){
 // OFF時も選択保持のため cinemaMode に依らず cameraState を保存する
 const keep={};
 CAMERA_CATS.forEach(c=>{
  const raw=(cameraState[c.id]||[]).filter(v=>c.opts.some(o=>o[1]===_camTerm(v)));
  if(raw.length)keep[c.id]=c.multi?raw:raw.slice(0,1);
 });
 cameraState=keep;
 localStorage.setItem("telaCamera",JSON.stringify(cameraState));}

/* v29: cinema CRT power-on/off. Dot -> phosphor line -> vertical
   bloom with flicker, then settle; OFF collapses to line -> dot.
   WAAPI so rapid re-toggles cancel cleanly; reduced-motion = instant. */
let cinemaAnim=null,cinemaAnimating=false,cinemaGen=0;
const cinemaReduced=()=>window.matchMedia&&matchMedia("(prefers-reduced-motion: reduce)").matches;
function cinemaSetInstant(){
 const box=$("cameraBox");
 box.classList.remove("cinema-opening","cinema-closing");
 box.style.display=cinemaMode?"block":"none";
 box.style.height="";box.style.clipPath="";box.style.opacity="";box.style.transform="";box.style.filter="";box.style.paddingTop="";box.style.paddingBottom="";
 box.setAttribute("aria-hidden",cinemaMode?"false":"true");
 $("cinemaMode").setAttribute("aria-expanded",cinemaMode?"true":"false");
}
function animateCinema(open,wasHiddenArg){
 const box=$("cameraBox");
 $("cinemaMode").setAttribute("aria-expanded",open?"true":"false");
 const gen=++cinemaGen;
 if(cinemaAnim){cinemaAnim.cancel();cinemaAnim=null}
 if(cinemaReduced()){cinemaAnimating=false;cinemaSetInstant();return}
 cinemaAnimating=true;
 const wasHidden=wasHiddenArg!==undefined?wasHiddenArg:getComputedStyle(box).display==="none";
 box.style.display="block";
 box.setAttribute("aria-hidden","false");
 const full=box.querySelector(".cameraInner").offsetHeight+22;
 const cur=box.getBoundingClientRect().height||0;
 box.classList.remove("cinema-opening","cinema-closing");
 void box.offsetWidth; /* restart shutter keyframes */
 box.classList.add(open?"cinema-opening":"cinema-closing");
 const fromH=open?(wasHidden?2:Math.min(cur,full)):full;
 const frames=open?[
   {height:"3px",paddingTop:"0px",paddingBottom:"0px",clipPath:"inset(0 48% 0 48%)",opacity:.9,transform:"scaleX(.12)",filter:"brightness(3.2) saturate(.5)",offset:0},
   {height:"4px",clipPath:"inset(0 0 0 0)",opacity:1,transform:"scaleX(1)",filter:"brightness(2.8)",offset:.16},
   {height:Math.round(full*.14)+"px",clipPath:"inset(0 0 0 0)",opacity:1,transform:"scaleY(1.02)",filter:"brightness(1.9) saturate(1.6)",offset:.34},
   {height:Math.round(full*.68)+"px",clipPath:"inset(0 0 0 0)",opacity:1,transform:"translateX(1px)",filter:"brightness(.86) saturate(1.5)",offset:.52},
   {height:full+"px",clipPath:"inset(0 0 0 0)",opacity:1,transform:"scaleY(1.012)",filter:"brightness(1.5)",offset:.68},
   {height:full+"px",clipPath:"inset(0 0 0 0)",opacity:1,transform:"scaleY(.996)",filter:"brightness(.94)",offset:.84},
   {height:full+"px",paddingTop:"12px",paddingBottom:"8px",clipPath:"inset(0 0 0 0)",opacity:1,transform:"none",filter:"brightness(1)",offset:1}
  ]:[
   {height:full+"px",paddingTop:"12px",paddingBottom:"8px",clipPath:"inset(0 0 0 0)",opacity:1,transform:"none",filter:"brightness(1)",offset:0},
   {height:Math.round(full*.55)+"px",clipPath:"inset(0 0 0 0)",opacity:1,transform:"translateX(-1px)",filter:"brightness(1.6) saturate(1.6)",offset:.45},
   {height:"6px",clipPath:"inset(0 0 0 0)",opacity:1,transform:"scaleX(1)",filter:"brightness(3)",offset:.82},
   {height:"3px",clipPath:"inset(0 42% 0 42%)",opacity:1,transform:"scaleX(.18)",filter:"brightness(3.4)",offset:.93},
   {height:"2px",paddingTop:"0px",paddingBottom:"0px",clipPath:"inset(0 49% 0 49%)",opacity:0,transform:"scaleX(.04)",filter:"brightness(3.6)",offset:1}
  ];
 cinemaAnim=box.animate(frames,{duration:open?720:480,
  easing:"linear",fill:"both"});
 const animRef=cinemaAnim;
 const finishCinema=()=>{
   if(gen!==cinemaGen)return;
   cinemaAnim=null;cinemaAnimating=false;
   box.classList.remove("cinema-opening","cinema-closing");
   cinemaSetInstant();
 };
 cinemaAnim.onfinish=finishCinema;
 /* fallback if WAAPI is paused (hidden tab): never leave box stuck */
 setTimeout(finishCinema,(open?720:480)+140);
 cinemaAnim.oncancel=()=>{if(gen===cinemaGen)cinemaAnim=null};
}
function renderCamera(){
 const ja=LANG==="ja";
 $("cinemaMode").checked=cinemaMode;
 if(!cinemaAnimating)cinemaSetInstant();
 document.querySelector('label:has(#cinemaMode)').lastChild.textContent=ja?" 🎬 シネマモード":" 🎬 Cinema mode";
 $("cinemaNote").textContent=ja?toneText(cinemaMode?"カメラ指定をプロンプトへ入れるにゃん":"ONでカメラ指定が現れるにゃん"):(cinemaMode?"Camera choices are added to the prompt":"Turn on to show camera choices");
 document.querySelector("#cameraBox .camtitle").textContent=ja?"🎥 カメラ指定":"🎥 Camera";
 $("cameraClear").textContent=ja?"クリア":"Clear";
 $("cameraNote").textContent=ja
  ?toneText("チェックしたカメラ・効果指定が英語でプロンプトへ自動で入るにゃん。日本語変換でも保持されるにゃん。効果（質感・時間/空気・特殊）は複数可で、選んだ効果だけ開始秒/終了秒と強さを指定できるにゃん（空欄=全編）。")
  :"Checked camera/effect choices are added to the prompt in English and kept through idea conversion. Effects allow multiple choices with optional start/end seconds and strength (blank = throughout).";
 const sel=cameraSelection();
 $("cameraCats").innerHTML=CAMERA_CATS.map(c=>
  `<div class="camcat"><h3>${esc(ja?c.ja:c.en)}</h3><div class="camopts">`+
  c.opts.map(o=>`<label class="camopt"><input type="checkbox" data-camcat="${c.id}" value="${esc(o[1])}"${(sel[c.id]||[]).map(_camTerm).includes(o[1])?" checked":""}>${camIcon(c.id,o[1])}${esc(ja?o[0]:o[1])}${ja?`<span class="camen">${esc(o[1])}</span>`:""}</label>`).join("")+
  `</div></div>`).join("");
 document.querySelectorAll("#cameraCats input[data-camcat]").forEach(cb=>{
  cb.addEventListener("change",()=>{
   const cat=CAMERA_CATS.find(c=>c.id===cb.dataset.camcat);
   if(cb.checked&&!cat.multi){
    document.querySelectorAll(`#cameraCats input[data-camcat="${cat.id}"]`)
     .forEach(x=>{if(x!==cb)x.checked=false});
   }
   const prev={};
   CAMERA_CATS.filter(c=>c.timed).forEach(c=>(cameraState[c.id]||[]).forEach(v=>{
     if(v&&typeof v==="object")prev[c.id+"|"+v.term]=v;}));
   cameraState={};
   document.querySelectorAll("#cameraCats input[data-camcat]:checked").forEach(x=>{
    const c=CAMERA_CATS.find(k=>k.id===x.dataset.camcat);
    const val=c.timed?(prev[x.dataset.camcat+"|"+x.value]||{term:x.value}):x.value;
    (cameraState[x.dataset.camcat]=cameraState[x.dataset.camcat]||[]).push(val);});
   saveCamera();renderEffectTiming();renderCameraSummary();
  });
 });
 renderEffectTiming();
 renderCameraSummary();
}
function renderEffectTiming(){
 const ja=LANG==="ja";
 const rows=[];
 CAMERA_CATS.filter(c=>c.timed).forEach(c=>{
  (cameraState[c.id]||[]).forEach(v=>{
   const term=_camTerm(v), o=c.opts.find(x=>x[1]===term);
   const it=(v&&typeof v==="object")?v:{term};
   rows.push(`<div class="effrow" data-effcat="${c.id}" data-effterm="${esc(term)}">
    <span class="effname">${esc(ja&&o?o[0]:term)}</span>
    <label>${ja?"開始":"from"} <input type="number" min="0" max="30" step="0.5" class="effstart" value="${it.start??""}" placeholder="0"></label>
    <label>${ja?"終了":"to"} <input type="number" min="0" max="30" step="0.5" class="effend" value="${it.end??""}" placeholder="${ja?"全編":"end"}">s</label>
    <select class="effstrength">
     <option value="">${ja?"強さ任意":"strength"}</option>
     <option value="subtle"${it.strength==="subtle"?" selected":""}>${ja?"弱め":"subtle"}</option>
     <option value="moderate"${it.strength==="moderate"?" selected":""}>${ja?"普通":"moderate"}</option>
     <option value="strong"${it.strength==="strong"?" selected":""}>${ja?"強め":"strong"}</option>
    </select></div>`);
  });
 });
 $("effectTiming").innerHTML=rows.length
  ?`<div class="camcat"><h3>${ja?"効果の時間（空欄=全編）":"Effect timing"}</h3>${rows.join("")}</div>`:"";
 document.querySelectorAll("#effectTiming .effrow").forEach(row=>{
  const upd=()=>{
   const cat=row.dataset.effcat, term=row.dataset.effterm;
   const st=row.querySelector(".effstart").value, en=row.querySelector(".effend").value;
   const it={term};
   if(st!=="")it.start=Number(st);
   if(en!=="")it.end=Number(en);
   const str=row.querySelector(".effstrength").value;
   if(str)it.strength=str;
   cameraState[cat]=(cameraState[cat]||[]).map(v=>_camTerm(v)===term?it:v);
   saveCamera();renderCameraSummary();
  };
  row.querySelectorAll("input,select").forEach(el=>el.addEventListener("change",upd));
 });
}
function renderCameraSummary(){
 const sel=cameraSelection();
 const camTerms=CAMERA_CATS.filter(c=>!c.timed).flatMap(c=>sel[c.id]||[]);
 const eff=CAMERA_CATS.filter(c=>c.timed).flatMap(c=>(sel[c.id]||[]).map(it=>{
   let t=it.term+(it.strength?` (${it.strength})`:"");
   if(it.start!==undefined&&it.end!==undefined)return `${it.start}-${it.end}s: ${t}`;
   if(it.start!==undefined)return `from ${it.start}s: ${t}`;
   if(it.end!==undefined)return `until ${it.end}s: ${t}`;
   return `throughout: ${t}`;
 }));
 const lines=[];
 if(camTerms.length)lines.push("CAMERA: "+camTerms.join(", "));
 if(eff.length)lines.push("EFFECTS: "+eff.join("; "));
 $("cameraSummary").textContent=!cinemaMode
  ?(LANG==="ja"?toneText("シネマモードOFF（選択は保持、プロンプトへ入れないにゃん）"):"Cinema mode OFF (choices kept, not added to prompt)")
  :lines.length?lines.join(" / ")
  :(LANG==="ja"?toneText("カメラ・効果指定なし（従来どおり生成するにゃん）"):"No camera/effect choices (generates as before)");
}
$("cinemaMode").addEventListener("change",()=>{
 cinemaMode=$("cinemaMode").checked;
 localStorage.setItem("telaCinemaMode",cinemaMode?"1":"0");
 const wasHidden=getComputedStyle($("cameraBox")).display==="none";
 renderCamera();animateCinema(cinemaMode,wasHidden);});
$("cameraClear").onclick=()=>{cameraState={};saveCamera();renderCamera();};
renderCamera();
document.querySelectorAll("#langBtns button,#themeBtns button").forEach(b=>
 b.addEventListener("click",()=>setTimeout(renderCamera,0)));

$("upScale").value=localStorage.getItem("telaUpScale")||"2";
$("upScale").addEventListener("change",()=>localStorage.setItem("telaUpScale",$("upScale").value));
$("model").value=localStorage.getItem("telaModel")||"";
fetch("/api/models").then(r=>r.json()).then(j=>{
 const sel=$("model");sel.innerHTML="";
 (j.models||[]).forEach(m=>{const o=document.createElement("option");o.value=m;o.textContent=m;sel.appendChild(o)});
 const want=localStorage.getItem("telaModel")||j.default;
 if(want&&[...sel.options].some(o=>o.value===want))sel.value=want;
 if(!j.models||!j.models.length)$("expandStatus").textContent=toneText("Ollamaモデルが見つからないにゃん（変換時に自動起動を試すにゃん）");
}).catch(()=>{$("expandStatus").textContent=toneText("モデル一覧の取得に失敗したにゃん（変換時に自動起動を試すにゃん）")});
$("expand").onclick=async()=>{
 if(!$("idea").value.trim())return alert(toneText("日本語の指示を入れてにゃん"));
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 localStorage.setItem("telaKey",$("key").value);
 if($("model").value)localStorage.setItem("telaModel",$("model").value);
 $("expand").disabled=true;
 const t0=Date.now();
 const tick=setInterval(()=>{$("expandStatus").textContent=toneText(`変換中… ${Math.floor((Date.now()-t0)/1000)}秒（初回はモデル読込で長めだにゃん）`)},500);
 try{
  const r=await fetch("/api/expand",{method:"POST",headers:{"Content-Type":"application/json"},
   body:JSON.stringify({key:$("key").value,idea:($("mode").value==="identity"?"":"")+$("idea").value,model:$("model").value,
    seconds:parseFloat($("seconds").value)||5.2,size:$("size").value,
    has_first:!!$("img").files[0],has_last:!!$("last").files[0],
    ref_count:Math.min(8,refFiles.length||loadedFiles.refs.length),
    voice_audio:$("voiceAudio").checked||dlgPayload().length>0,sfx_audio:$("sfxAudio").checked,camera:cameraSelection(),camera_enabled:cinemaMode,dialogue:dlgPayload()})});
  const j=await r.json();
  if(!r.ok)throw new Error(j.error||r.status);
  $("prompt").value=j.prompt;
  $("expandStatus").textContent=toneText(`変換完了（${j.model}・${j.elapsed}秒）。内容を確認して「▶ 生成する」を押してにゃん🐾`);
 }catch(e){$("expandStatus").textContent=toneText("変換エラー: "+e.message)}
 clearInterval(tick);$("expand").disabled=false;
};
const BOOT_ID="__BOOT_ID__";
let myJobIds=[];
try{myJobIds=JSON.parse(localStorage.getItem("telaMyJobs")||"[]")}catch(e){myJobIds=[]}
if(localStorage.getItem("telaBootId")!==BOOT_ID){
 myJobIds=[];localStorage.removeItem("telaMyJobs");
 localStorage.setItem("telaBootId",BOOT_ID);
}
let pastExpanded=false;
let monitorJobId=null,monitorSeenDone=new Set(),monitorInitDone=false;
// v49: manual browsing pins the monitor so a queued job finishing does not
// steal the preview (and its QC) away; QC results are cached per job.
let monitorPinned=false,monitorNewDone=false;
let qcJobId=null,qcData=null,qcLoading=false;
const qcCache={},qcLoadingIds=new Set();
async function runQC(force){
 const id=monitorJobId;if(!id)return;
 if(!force&&qcCache[id]){qcJobId=id;qcData=qcCache[id];qcLoading=false;renderQC();return}
 if(qcLoadingIds.has(id)){qcJobId=id;qcData=null;qcLoading=true;renderQC();return}
 qcLoadingIds.add(id);qcJobId=id;qcData=null;qcLoading=true;renderQC();
 let data;
 try{
  const r=await fetch("/api/jobs/"+id+"/qc?"+(force?"force=1&":"")+"key="+encodeURIComponent($("key").value));
  data=await r.json();
 }catch(e){data={error:String(e)}}
 qcLoadingIds.delete(id);
 if(data&&!data.error)qcCache[id]=data;
 if(monitorJobId===id){qcJobId=id;qcData=data;qcLoading=false;renderQC()}
}
let qcSeedMode="same",qcRegenBusy=false; // v55 default same seed
const QC_FIX_LABELS={skin_jump:"顔・手の動きを小さくゆっくりに",blur_drop:"シャープで輪郭くっきり",hf_spike:"文字・ロゴなしを強化",black:"黒フレームなし・明るく",dark:"明るさを上げる",freeze:"止まらず動き続ける",jump:"急変・カットなしで滑らかに",no_audio:"音声をしっかり入れる"};
function qcFixKinds(){
 const kinds=[];(qcData&&qcData.issues||[]).forEach(i=>{if(QC_FIX_LABELS[i.kind]&&!kinds.includes(i.kind))kinds.push(i.kind)});
 const s=monitorJobId?jobState[monitorJobId]:null;
 if(qcData&&qcData.meta&&!qcData.meta.has_audio&&s&&(s.voice_audio||s.sfx_audio)&&!kinds.includes("no_audio"))kinds.push("no_audio");
 return kinds;
}
async function qcRegenerate(){
 const id=monitorJobId;if(!id||qcRegenBusy)return;
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 qcRegenBusy=true;renderQC();
 try{
  const r=await fetch("/api/jobs/"+id+"/qc-regenerate",{method:"POST",headers:{"Content-Type":"application/json"},
   body:JSON.stringify({key:$("key").value,seed_mode:qcSeedMode})});
  const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);
  myJobIds=[j.id,...myJobIds.filter(x=>x!==j.id)].slice(0,20);
  localStorage.setItem("telaMyJobs",JSON.stringify(myJobIds));
  $("expandStatus").textContent=toneText("QC指摘で再生成をキューに入れたにゃん🐾 修正方向: "+((j.fixes||[]).join("、")||"なし")+"／seed "+j.seed);
 }catch(e){alert(toneText("再生成エラー: "+e.message))}
 qcRegenBusy=false;renderQC();pollStatus();pollMyJobs();
}
function qcSeek(t){const v=$("monitorVideo");if(v){v.currentTime=t;v.play().catch(()=>{})}}
function renderQC(){
 const el=$("qcPanel");if(!el)return;
 const s=monitorJobId?jobState[monitorJobId]:null;
 if(!s||s.status!=="done"||s.out_ext===".png"){el.className="qcpanel";el.innerHTML="";return}
 el.className="qcpanel show";
 if(qcLoadingIds.has(monitorJobId)||qcJobId!==monitorJobId){
  el.innerHTML=`<div class="qchead"><b>🔍 ${esc(toneText("自動QC"))}</b><span class="qcmeta">${esc(toneText("解析中だにゃん…"))}</span></div>`;return;
 }
 if(!qcData||qcData.error){
  el.innerHTML=`<div class="qchead"><b>🔍 ${esc(toneText("自動QC"))}</b><span class="qcmeta">${esc(toneText("QCを実行できなかったにゃん"))}</span><button class="qcbtn" onclick="runQC(true)">${esc(toneText("再実行"))}</button></div>`;return;
 }
 const m=qcData.meta||{};
 const issues=(qcData.issues||[]).map(i=>`<div class="sev${i.severity}">⚠ ${i.t}s${i.t_end>i.t?"–"+i.t_end+"s":""} ${esc(toneText(i.label))} <span style="opacity:.75">${esc(i.detail||"")}</span></div>`).join("");
 const picks=(qcData.picks||[]).map(pk=>`<button class="qcpick" onclick="qcSeek(${pk.t})" title="${esc(toneText("ここから再生するにゃん"))}"><img src="/api/jobs/${monitorJobId}/qc-frame?t=${pk.t}&key=${encodeURIComponent($("key").value)}" alt=""><span>${pk.t}s ${esc(toneText(pk.label))}</span></button>`).join("");
 el.innerHTML=`<div class="qchead"><b>🔍 ${esc(toneText("自動QC"))}</b>
  <span class="qcscore">${qcData.grade} ${qcData.score}<small>/100</small></span>
  <span class="qcmeta">${m.duration??"?"}${esc(toneText("秒"))}・${m.width??"?"}×${m.height??"?"}・${m.fps??"?"}fps・${esc(toneText(m.has_audio?"音声あり":"音声なし"))}<br>${esc(toneText("候補検出だにゃん。崩れの断定ではなく目視確認の入口だにゃん"))}</span>
  <button class="qcbtn" onclick="runQC(true)">${esc(toneText("再実行"))}</button></div>
  <div class="qcissues">${issues||esc(toneText("✅ 怪しい区間は検出されなかったにゃん"))}</div>
  ${picks?`<div class="qcpicks">${picks}</div>`:""}
  ${(()=>{const kinds=qcFixKinds();if(!kinds.length)return `<div class="qcfix"><span>${esc(toneText("修正方向の指摘はないにゃん（再生成は不要だにゃん）"))}</span></div>`;
   return `<div class="qcfix"><span><b>${esc(toneText("修正方向"))}:</b> ${kinds.map(k=>esc(toneText(QC_FIX_LABELS[k]))).join("、")}</span>
   <select onchange="qcSeedMode=this.value" title="${esc(toneText("シード"))}">
    <option value="new"${qcSeedMode==="new"?" selected":""}>${esc(toneText("新しいシード"))}</option>
    <option value="same"${qcSeedMode==="same"?" selected":""}>${esc(toneText("同じシード"))}</option></select>
   <button class="qcbtn" ${qcRegenBusy?"disabled":""} onclick="qcRegenerate()">${esc(toneText(qcRegenBusy?"投入中…":"🛠 QCで再生成"))}</button></div>`})()}`;
}

/* ===== v60 extend (long take) UI ===== */
let extendInfo=null,extendInfoFor=null,chainData=null,chainSig="",extendDirty=false;
let extendSourceId=null,extendSourcePinned=false,extendThumbSig="";
function extendSrcId(){return (extendSourcePinned&&extendSourceId&&jobState[extendSourceId]&&jobState[extendSourceId].status==="done")?extendSourceId:monitorJobId}
function selectExtendSource(id){extendSourceId=id;extendSourcePinned=true;extendInfoFor=null;extendDirty=false;chainSig="";extendThumbSig="";renderExtend()}
function renderExtendThumbs(){
 const box=$("extendThumbs");if(!box)return;
 const ids=doneJobIds().filter(id=>jobState[id].out_ext!==".png"&&jobState[id].mode!=="upscale");
 const src=extendSrcId();
 const sig=ids.join(",")+"|"+src+"|"+($("key").value?"k":"");
 if(sig===extendThumbSig)return;extendThumbSig=sig;
 box.innerHTML=ids.map((id,i)=>`<button type="button" class="extthumb${id===src?" sel":""}" onclick="selectExtendSource('${id}')" title="${esc(toneText("この動画の最終フレームをOUT/延長の起点にするにゃん"))}"><img loading="lazy" src="/api/jobs/${id}/qc-frame?t=-1&key=${encodeURIComponent($("key").value)}" alt=""><span>${i+1}${id===src?" ✓OUT":""}</span></button>`).join("");
 const lab=$("extendSourceLabel");
 if(lab)lab.textContent=src?("OUT起点: "+(ids.indexOf(src)+1)+"番目の動画の最終フレーム"+(extendSourcePinned?"（固定中）":"")):"";
}
$("extendPrompt").addEventListener("input",()=>{extendDirty=true});
function extendEnabled(){
 const id=extendSrcId();
 const s=id?jobState[id]:null;
 return !!(s&&s.status==="done"&&s.out_ext!==".png"&&s.mode!=="upscale");
}
async function renderExtend(){
 const btn=$("extendGo");if(!btn)return;
 const on=extendEnabled();
 btn.disabled=!on;
 btn.classList.toggle("attract",on);
 renderExtendThumbs();
 if(!on){$("extendBadge").textContent="";return}
 const srcId=extendSrcId();
 if(extendInfoFor!==srcId&&$("key").value){
  extendInfoFor=srcId;
  try{
   const r=await fetch("/api/jobs/"+srcId+"/extend-info?key="+
    encodeURIComponent($("key").value));
   const j=await r.json();
   if(r.ok&&extendInfoFor===srcId){
    extendInfo=j;
    if(!extendDirty&&j.prompt)$("extendPrompt").value=j.prompt;
    $("extendBadge").textContent=toneText(j.identity?
     "🧑 人物強化を引き継ぎました":"設定を引き継ぎました")+
     ` (${j.chain_segments}/${j.max_segments} ${toneText("区間")})`;
    chainSig="";renderChain();
   }
  }catch(e){}
 }else if(extendInfo&&extendInfoFor===srcId){
  renderChain();
 }
}
async function renderChain(){
 const box=$("chainTimeline");if(!box)return;
 const cid=(extendInfo&&extendInfo.chain_id)||
  (monitorJobId&&jobState[monitorJobId]&&jobState[monitorJobId].chain_id);
 if(!cid||!$("key").value){
  if(chainSig!=="single"){chainSig="single";chainData=null;
   box.innerHTML=extendEnabled()?
    `<div class="chain"><div class="seg sel">[1] ${esc(toneText("区間"))}<span class="seam">✅ ${esc(toneText("完了"))}</span></div></div>`:"";}
  return;
 }
 try{
  const r=await fetch("/api/chains/"+cid+"?key="+encodeURIComponent($("key").value));
  const j=await r.json();if(!r.ok)return;
  const sig=JSON.stringify(j.segments.map(sg=>[sg.job_id,sg.status,
   sg.seam_qc&&sg.seam_qc.score,sg.stale]));
  if(sig===chainSig)return;
  chainSig=sig;chainData=j;
  const allDone=j.segments.every(sg=>sg.status==="done");
  box.innerHTML=`<div class="chain">`+j.segments.map(sg=>{
   const seam=sg.seam_qc?`<span class="seam">${esc(toneText("継ぎ目"))} ${sg.seam_qc.grade} ${sg.seam_qc.score}/100${sg.seam_qc.recommend_retake?" ⚠ "+esc(toneText("作り直し推奨")):""}</span>`:"";
   const st=sg.status==="done"?"✅":sg.status==="running"?"🔴":
    sg.status==="queued"?"⏳":"❌";
   return `<div class="seg${sg.job_id===monitorJobId?" sel":""}${sg.stale?" stale":""}">`+
    `[${sg.index+1}] ${st} ${sg.seconds??"?"}${esc(toneText("秒"))}${seam}`+
    `<button onclick="selectMonitor('${sg.job_id}')">${esc(toneText("表示"))}</button>`+
    `<button onclick="retakeSegment('${cid}','${sg.job_id}')">${esc(toneText("ここだけ作り直す"))}</button>`+
    (j.segments.length>1?`<button onclick="removeSegment('${cid}','${sg.job_id}')">${esc(toneText("外す"))}</button>`:"")+
    `</div>`}).join("")+`</div>`+
   `<div class="chainbar"><button ${allDone&&j.segments.length>=2?"":"disabled"} `+
   `onclick="concatChain('${cid}')">${esc(toneText("1本に結合して書き出す"))}</button>`+
   `<span class="note" style="margin:0">${j.segments.length} / ${j.max_segments} ${esc(toneText("区間"))}</span></div>`;
 }catch(e){}
}
async function uploadExtendSource(file){
 if(!file)return;
 if(!/\.(mp4|webm|mov|mkv|m4v)$/i.test(file.name)&&!(file.type||"").startsWith("video/")){$("extendSourceStatus").textContent=toneText("動画ファイル（mp4 / webm / mov）を落としてにゃん");return}
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 localStorage.setItem("telaKey",$("key").value);
 const fd=new FormData();
 fd.append("key",$("key").value);fd.append("video",file);
 fd.append("mode",$("mode").value);
 fd.append("save_dir",$("saveDir").value.trim());
 fd.append("gpu_device",$("gpuDevice").value);
 fd.append("project_id",currentProjectId||"");
 (refFiles.length?refFiles:loadedFiles.refs).slice(0,8).forEach(f=>fd.append("refs",f));
 $("extendSourceStatus").textContent=toneText("外部動画素材を登録中…");
 try{
  const r=await fetch("/api/extend-source",{method:"POST",body:fd});
  const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);
  myJobIds=[j.id,...myJobIds.filter(x=>x!==j.id)].slice(0,20);
  localStorage.setItem("telaMyJobs",JSON.stringify(myJobIds));
  monitorJobId=j.id;monitorPinned=true;extendSourceId=j.id;extendSourcePinned=true;extendThumbSig="";extendInfoFor=null;extendDirty=false;chainSig="";
  const ex=j.external_source||{};
  $("extendSourceStatus").textContent=toneText("外部動画素材を登録したにゃん")+
   `：${ex.name||file.name} ${ex.duration?ex.duration.toFixed(1):"?"}${toneText("秒")} ${ex.width||"?"}x${ex.height||"?"}`;
  await pollMyJobs();renderMonitor();renderExtend();
 }catch(e){$("extendSourceStatus").textContent=toneText("登録エラー: "+e.message)}
}
$("extendSourceFile").onchange=e=>{uploadExtendSource(e.target.files[0]);e.target.value=""};
["dragover","dragenter"].forEach(ev=>$("extendDrop").addEventListener(ev,e=>{
 e.preventDefault();$("extendDrop").classList.add("drag")}));
["dragleave","drop"].forEach(ev=>$("extendDrop").addEventListener(ev,e=>{
 e.preventDefault();$("extendDrop").classList.remove("drag")}));
$("extendDrop").addEventListener("drop",e=>{e.stopPropagation();uploadExtendSource(e.dataTransfer.files[0])});
/* 延長パネル全体をドロップ先に（外部動画をどこに落としても起点になる） */
["dragover","dragenter"].forEach(ev=>$("extendPanel").addEventListener(ev,e=>{
 if(e.dataTransfer&&[...e.dataTransfer.types].includes("Files")){e.preventDefault();$("extendPanel").classList.add("drag");$("extendDrop").classList.add("drag")}}));
["dragleave","drop"].forEach(ev=>$("extendPanel").addEventListener(ev,e=>{
 if(ev==="dragleave"&&$("extendPanel").contains(e.relatedTarget))return;
 $("extendPanel").classList.remove("drag");$("extendDrop").classList.remove("drag")}));
$("extendPanel").addEventListener("drop",e=>{
 if(e.dataTransfer&&e.dataTransfer.files.length){e.preventDefault();uploadExtendSource(e.dataTransfer.files[0])}});
/* ドロップを外してもブラウザが動画へ遷移しないように */
["dragover","drop"].forEach(ev=>document.addEventListener(ev,e=>{
 if(e.dataTransfer&&[...e.dataTransfer.types].includes("Files"))e.preventDefault()}));
(()=>{const el=$("extendLoraStrength");if(!el)return;
 const saved=parseFloat(localStorage.getItem("telaExtendLoraStrength"));
 if(saved>=0.4&&saved<=1.0)el.value=saved;
 const sync=()=>{$("extendLoraStrengthVal").textContent=Number(el.value).toFixed(2);
  localStorage.setItem("telaExtendLoraStrength",el.value)};
 el.addEventListener("input",sync);sync();})();
$("extendGo").onclick=async()=>{
 if(!extendEnabled())return;
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 localStorage.setItem("telaKey",$("key").value);
 let prompts=[],repeat=parseInt($("extendRepeat").value)||1,storyboardCuts=[];
 if($("extendStoryboard").checked){
  storyboardCuts=sbPayload();
  prompts=storyboardCuts.map(c=>c.desc);
  if(!storyboardCuts.length||!prompts.some(Boolean))
   return alert(toneText("絵コンテの説明を1カット以上入れてにゃん"));
  repeat=storyboardCuts.length;
  if(storyboardCuts.some(c=>c.line))$("voiceAudio").checked=true;
 }
 const prompt=$("extendPrompt").value.trim();
 if(!prompts.length&&!prompt)return alert(toneText("プロンプトを入れてにゃん"));
 $("extendGo").disabled=true;
 try{
  const srcId=extendSrcId();
  const r=await fetch("/api/jobs/"+srcId+"/extend",{method:"POST",
   headers:{"Content-Type":"application/json"},
   body:JSON.stringify({key:$("key").value,prompt,prompts,repeat,
    storyboard_cuts:storyboardCuts,
    voice_audio:$("voiceAudio").checked,sfx_audio:$("sfxAudio").checked,
    auto_concat:$("extendAutoConcat").checked,
    branch:$("extendBranch").checked,
    lora_strength:parseFloat($("extendLoraStrength").value),
    nsfw_mode:localStorage.getItem("telaDefaultMode")==="nsfw",
    seed_mode:$("extendSeed").value,
    seconds:parseFloat($("seconds").value)||undefined})});
  const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);
  const ids=[...(j.concat_job_id?[j.concat_job_id]:[]),...j.job_ids.slice().reverse()];
  myJobIds=[...ids,...myJobIds.filter(x=>!ids.includes(x))].slice(0,20);
  localStorage.setItem("telaMyJobs",JSON.stringify(myJobIds));
  if($("extendBranch").checked){extendSourceId=srcId;extendSourcePinned=true;monitorJobId=srcId;monitorPinned=true}
  extendInfoFor=null;extendDirty=false;chainSig="";extendThumbSig="";
  $("extendStatus").textContent=toneText("延長をキューに入れたにゃん")+
   `（${j.job_ids.length}${toneText("区間")}`+
   (j.inherited&&j.inherited.identity?"・"+toneText("人物強化を引き継ぎました"):"")+
   (j.concat_job_id?"・"+toneText("最後に1本へ結合"):"")+"）";
 }catch(e){alert(toneText("投入エラー: "+e.message))}
 $("extendGo").disabled=false;pollStatus();pollMyJobs();
};
async function retakeSegment(cid,segId){
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 try{
  const r=await fetch(`/api/chains/${cid}/segments/${segId}/retake`,
   {method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({key:$("key").value,
     prompt:$("extendPrompt").value.trim(),seed_mode:"random"})});
  const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);
  myJobIds=[j.job_id,...myJobIds.filter(x=>x!==j.job_id)].slice(0,20);
  localStorage.setItem("telaMyJobs",JSON.stringify(myJobIds));
  chainSig="";extendInfoFor=null;
  $("extendStatus").textContent=toneText("ここだけ作り直す")+
   ` [${j.index+1}] `+toneText("延長をキューに入れたにゃん");
 }catch(e){alert(toneText("投入エラー: "+e.message))}
 pollStatus();pollMyJobs();
}
async function removeSegment(cid,segId){
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 const r=await fetch(`/api/chains/${cid}/segments/${segId}?key=`+
  encodeURIComponent($("key").value),{method:"DELETE"});
 const j=await r.json().catch(()=>({}));
 if(!r.ok)return alert(toneText("削除エラー: "+(j.error||r.status)));
 chainSig="";extendInfoFor=null;renderExtend();
}
async function concatChain(cid){
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 try{
  const r=await fetch(`/api/chains/${cid}/concat`,{method:"POST",
   headers:{"Content-Type":"application/json"},
   body:JSON.stringify({key:$("key").value})});
  const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);
  myJobIds=[j.concat_job_id,...myJobIds.filter(x=>x!==j.concat_job_id)].slice(0,20);
  localStorage.setItem("telaMyJobs",JSON.stringify(myJobIds));
  $("extendStatus").textContent=toneText("1本に結合して書き出す")+"…";
 }catch(e){alert(toneText("投入エラー: "+e.message))}
 pollStatus();pollMyJobs();
}
function doneJobIds(){return myJobIds.filter(id=>jobState[id]&&jobState[id].status==="done")}
function selectMonitor(id){monitorJobId=id;monitorPinned=true;
 monitorNewDone=doneJobIds()[0]!==id&&monitorNewDone;renderMonitor();pollMyJobs()}
function monitorStep(dir){ // dir -1 = newer (left), +1 = older (right) in newest-first list
 const ids=doneJobIds();const i=ids.indexOf(monitorJobId);if(i<0)return;
 const j=i+dir;if(j<0||j>=ids.length)return;
 monitorJobId=ids[j];monitorPinned=true;
 if(j===0)monitorNewDone=false;
 renderMonitor();pollMyJobs();
}
function monitorLatest(){const ids=doneJobIds();if(!ids.length)return;
 monitorJobId=ids[0];monitorPinned=false;monitorNewDone=false;renderMonitor();pollMyJobs()}
function renderMonitorNav(){
 const nav=$("monitorNav");if(!nav)return;
 const ids=doneJobIds();const i=ids.indexOf(monitorJobId);
 if(i<0||!ids.length){nav.className="monitor-nav";nav.innerHTML="";return}
 nav.className="monitor-nav show";
 nav.innerHTML=
  `<button ${i>=ids.length-1?"disabled":""} onclick="monitorStep(1)" title="${esc(toneText("◀ 前"))}">${esc(toneText("◀ 前"))}</button>`+
  `<span class="mnav-count">${i+1} / ${ids.length}</span>`+
  `<button ${i<=0?"disabled":""} onclick="monitorStep(-1)" title="${esc(toneText("次 ▶"))}">${esc(toneText("次 ▶"))}</button>`+
  (monitorNewDone&&i>0?`<button class="mnav-new" onclick="monitorLatest()">${esc(toneText("🆕 最新 ▶"))}</button>`:"");
}
function renderMonitor(){
 const body=$("monitorBody"),vid=$("monitorVideo"),img=$("monitorImg"),ph=$("monitorPlaceholder"),cap=$("monitorCap");
 if(!body)return;
 const s=monitorJobId?jobState[monitorJobId]:null;
 if(!s||s.status!=="done"){
  body.classList.remove("has-media");vid.style.display="none";img.style.display="none";
  ph.style.display="";cap.className="monitor-cap";cap.innerHTML="";renderMonitorNav();renderQC();renderExtend();return;
 }
 const u="/api/jobs/"+monitorJobId+"/download?key="+encodeURIComponent($("key").value);
 body.classList.add("has-media");ph.style.display="none";
 if(s.out_ext===".png"){
  vid.pause();vid.style.display="none";img.style.display="";
  if(img.dataset.src!==u){img.src=u;img.dataset.src=u}
 }else{
  img.style.display="none";vid.style.display="";
  if(vid.dataset.src!==u){vid.src=u+"#t=0.1";vid.dataset.src=u;vid.load()}
 }
 const latest=myJobIds.find(id=>jobState[id]&&jobState[id].status==="done");
 cap.className="monitor-cap show";
 cap.innerHTML=`${esc(toneText(monitorJobId===latest?"最新完成を表示中だにゃん":"選択したジョブを表示中だにゃん"))} ${s.seconds??"?"}${esc(toneText("秒"))}・${esc(s.size||"")}${s.elapsed?`・${esc(toneText("所要"))}${fmtDur(s.elapsed)}`:""} <a href="${u}">${esc(toneText(s.out_ext===".png"?"⬇ 画像をダウンロード":"⬇ 動画をダウンロード"))}</a>${monitorNewDone&&monitorJobId!==latest?`<br>🆕 ${esc(toneText("新しい完成があるにゃん（QCは保持中）"))}`:""}${s.saved_path?`<br>💾 ${esc(s.saved_path)}`:""}`;
 renderMonitorNav();
 if(s.out_ext!==".png")runQC(false);else renderQC();
 renderExtend();
}
function updateMonitor(){
 const doneIds=myJobIds.filter(id=>jobState[id]&&jobState[id].status==="done");
 if(!monitorInitDone){
  monitorInitDone=true;doneIds.forEach(id=>monitorSeenDone.add(id));
  if(doneIds.length)monitorJobId=doneIds[0];
 }else{
  const fresh=doneIds.find(id=>!monitorSeenDone.has(id));
  doneIds.forEach(id=>monitorSeenDone.add(id));
  if(fresh){
   if(monitorPinned&&monitorJobId&&doneIds.includes(monitorJobId)){
    monitorNewDone=true; // keep current preview + QC; nav offers jump to newest
   }else{monitorJobId=fresh;monitorNewDone=false}
  }
  if(monitorJobId&&!doneIds.includes(monitorJobId)){monitorJobId=doneIds[0]||null;monitorPinned=false;monitorNewDone=false}
 }
 renderMonitor();
}
function togglePastJobs(){pastExpanded=!pastExpanded;pollMyJobs()}
const jobState={};
const openLogs=new Set(); // ログ欄の開閉状態をジョブごとに保持（2秒ポーリングの再描画で畳まれないように）
function logToggled(id,el){if(el.open)openLogs.add(id);else openLogs.delete(id)}
function jobCard(id,s){
  const label=s.status==="queued"?`⏳ ${esc(toneText("待ち"))}${s.position??"?"}${esc(toneText("番目"))}`:
    s.status==="running"?`🔴 ${esc(toneText(s.stage||"生成中"))} ${Math.floor(s.percent||0)}%`:
    s.status==="done"?esc(toneText("✅ 完了")):s.status==="cancelled"?esc(toneText("🚫 取り消し済み")):esc(toneText("❌ エラー"));
  const u="/api/jobs/"+id+"/download?key="+encodeURIComponent($("key").value);
  return `<div class="jobcard${s.status==="done"?" done":""}${id===monitorJobId?" selected":""}"${s.status==="done"?` onclick="selectMonitor('${id}')" title="${esc(toneText("OUTPUT MONITORに表示するにゃん"))}"`:""}><div>${label} <span class="qmeta">${s.seconds??"?"}${esc(toneText("秒"))}・${esc(s.size||"")}${s.status==="done"&&s.elapsed?`・${esc(toneText("所要"))}${fmtDur(s.elapsed)}`:s.status==="running"&&s.elapsed!=null?`・${esc(toneText("経過"))}${fmtDur(s.elapsed)}${s.estimate?`／${esc(toneText("推定約"))}${fmtDur(s.estimate)}${s.overtime?`・${esc(toneText("仕上げ中（デコード/保存）"))}`:""}`:""}`:s.elapsed?`・${esc(toneText("所要"))}${fmtDur(s.elapsed)}`:""}</span></div>
   <div class="qprompt" style="white-space:normal">${esc(s.prompt||"")}</div>
   ${s.error?`<div style="color:#ff9d94">${esc(toneText(s.error))}</div>`:""}
   <div class="barwrap"><div class="jbar" style="width:${s.percent||0}%"></div></div>
   ${s.status==="queued"?`<button class="qcancel" style="margin-top:10px" onclick="cancelJob('${id}')">${esc(toneText("取り消し"))}</button>`:""}
   ${s.status==="running"?`<button class="qcancel" style="margin-top:10px" onclick="cancelJob('${id}')">${esc(toneText("🗑 削除"))}</button>`:""}
   ${["done","error","cancelled"].includes(s.status)?`<button class="qcancel" style="margin-top:10px" onclick="cancelJob('${id}')">${esc(toneText("🗑 削除"))}</button>`:""}
   ${s.status==="done"?(s.out_ext===".png"
     ?`<img class="outimg" src="${u}"><a class="dl" href="${u}">${esc(toneText("⬇ 画像をダウンロード"))}</a>`
     :`<video controls src="${u}"></video><a class="dl" href="${u}">${esc(toneText("⬇ 動画をダウンロード"))}</a>`)
     +`<button class="upbtn" onclick="upscaleFrom('${id}')">${esc(toneText("⬆ アップスケール"))}</button>`:""}
   ${s.saved_path?`<div class="savedpath">💾 ${esc(s.saved_path)}</div>`:""}
   ${(s.log&&s.log.length)?`<details${openLogs.has(id)?" open":""} ontoggle="logToggled('${id}',this)"><summary>${esc(toneText("ログ"))}</summary><pre>${esc(toneText(s.log.join("\n")))}</pre></details>`:""}
  </div>`;
}
async function pollMyJobs(){
 if(!myJobIds.length){$("myJobs").style.display="none";monitorJobId=null;renderMonitor();return}
 try{
  const st=await (await fetch("/api/status")).json();
  if(st.boot_id&&st.boot_id!==BOOT_ID){location.reload();return}
 }catch(e){}
 $("myJobs").style.display="block";
 await Promise.all(myJobIds.map(async id=>{
  try{
   const r=await fetch("/api/jobs/"+id);
   if(r.status===404){delete jobState[id];return}
   jobState[id]=await r.json();
  }catch(e){}
 }));
 const alive=myJobIds.filter(id=>jobState[id]);
 if(alive.length!==myJobIds.length){
  myJobIds=alive;localStorage.setItem("telaMyJobs",JSON.stringify(myJobIds));
  if(!myJobIds.length){$("myJobs").style.display="none";return}
 }
 // 実行中・待ちは常時表示。過去ジョブ（完了/エラー/取り消し）は新しい5件だけ表示し、
 // それより古い分は通常折り畳む（ボタンで展開/折り畳み切替）。
 let pastSeen=0,foldInserted=false,html="";
 const pastTotal=myJobIds.filter(id=>!["queued","running"].includes(jobState[id].status)).length;
 const hiddenCount=Math.max(0,pastTotal-5);
 for(const id of myJobIds){
  const s=jobState[id];
  const isPast=!["queued","running"].includes(s.status);
  if(isPast){
   pastSeen++;
   if(pastSeen>5&&!foldInserted){
    foldInserted=true;
    html+=`<button class="foldbtn" onclick="togglePastJobs()">${pastExpanded?"▾":"▸"} ${esc(toneText(pastExpanded?"過去のジョブを折り畳む（":"過去のジョブを表示（"))}${hiddenCount}${esc(toneText("件）"))}</button>`;
   }
   if(pastSeen>5&&!pastExpanded)continue;
  }
  html+=jobCard(id,s);
 }
 $("myJobList").innerHTML=html;
 updateMonitor();
}
pollMyJobs();setInterval(pollMyJobs,2000);
/* ===== v62: 詳細設定（汎用マルチLoRAプリセット） ===== */
let loraFiles=[],loraPresets={},loraRows=[];
function loraTargetKind(){return ($("mode").value==="identity"||$("mode").value==="v2v")?"ref2va":"fl2va"}
function loraCompatOf(name){const f=loraFiles.find(x=>x.name===name);return f||{compat:"unknown",reason:"不明"}}
function loraIncompat(name){const c=loraCompatOf(name).compat;
 return c!=="unknown"&&c!==loraTargetKind()}
function loraPayload(){
 if(!$("advancedMode").checked)return[];
 return loraRows.filter(r=>r.file&&!loraIncompat(r.file))
  .map(r=>({file:r.file,strength:Number(r.strength),enabled:!!r.enabled}));}
function loraRender(){
 const kind=loraTargetKind();
 $("loraTarget").textContent=toneText("現在の対象: ")+(kind==="ref2va"?"Ref2VA":"FL2VA")
  +toneText("（合わないLoRAはグレーアウト、不明は選択可）");
 const sel=$("loraPreset");const cur=sel.value;
 sel.innerHTML='<option value="">'+esc(toneText("プリセットを選択"))+"</option>"
  +Object.keys(loraPresets).sort().map(n=>`<option value="${esc(n)}">${esc(n)}</option>`).join("");
 sel.value=cur;
 $("loraRows").innerHTML=loraRows.map((r,i)=>{
  const inc=r.file&&loraIncompat(r.file);
  const opts=loraFiles.map(f=>{
   const bad=f.compat!=="unknown"&&f.compat!==kind;
   const tag=f.compat==="unknown"?toneText("（不明）"):bad?"（"+toneText(f.reason)+"）":"";
   return `<option value="${esc(f.name)}"${f.name===r.file?" selected":""}${bad?" disabled":""}>${esc(f.name)}${esc(tag)}</option>`}).join("");
  return `<div class="lorarow${inc?" incompat":""}">
   <select data-lora-file="${i}"><option value="">${esc(toneText("ファイルを選択"))}</option>${opts}</select>
   <input type="range" min="-2" max="2" step="0.05" value="${r.strength}" data-lora-strength="${i}">
   <span class="loraval">${Number(r.strength).toFixed(2)}</span>
   <label style="font-weight:400;margin:0"><input type="checkbox" data-lora-enabled="${i}"${r.enabled?" checked":""}> ${esc(toneText("有効"))}</label>
   <button type="button" class="lorabtn" data-lora-up="${i}" title="上へ">↑</button>
   <button type="button" class="lorabtn" data-lora-down="${i}" title="下へ">↓</button>
   <button type="button" class="lorabtn" data-lora-del="${i}" title="削除">✕</button>
   ${inc?`<span class="lorareason">${esc(toneText(loraCompatOf(r.file).reason))}${esc(toneText("のため現在のモードでは使えないにゃん"))}</span>`:""}
  </div>`}).join("");
 document.querySelectorAll("[data-lora-file]").forEach(el=>el.onchange=e=>{
  loraRows[+e.target.dataset.loraFile].file=e.target.value;loraRender()});
 document.querySelectorAll("[data-lora-strength]").forEach(el=>el.oninput=e=>{
  const i=+e.target.dataset.loraStrength;loraRows[i].strength=Number(e.target.value);
  e.target.parentElement.querySelector(".loraval").textContent=Number(e.target.value).toFixed(2)});
 document.querySelectorAll("[data-lora-enabled]").forEach(el=>el.onchange=e=>{
  loraRows[+e.target.dataset.loraEnabled].enabled=e.target.checked});
 document.querySelectorAll("[data-lora-up]").forEach(el=>el.onclick=()=>{
  const i=+el.dataset.loraUp;if(i>0){[loraRows[i-1],loraRows[i]]=[loraRows[i],loraRows[i-1]];loraRender()}});
 document.querySelectorAll("[data-lora-down]").forEach(el=>el.onclick=()=>{
  const i=+el.dataset.loraDown;if(i<loraRows.length-1){[loraRows[i+1],loraRows[i]]=[loraRows[i],loraRows[i+1]];loraRender()}});
 document.querySelectorAll("[data-lora-del]").forEach(el=>el.onclick=()=>{
  loraRows.splice(+el.dataset.loraDel,1);loraRender()});
}
async function loraFetch(){
 if(!$("key").value){$("loraStatus").textContent=toneText("実行キーを入れるとLoRA一覧が出るにゃん");return}
 try{
  const r=await fetch("/api/lora-presets?key="+encodeURIComponent($("key").value));
  const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);
  loraFiles=j.files||[];loraPresets=j.presets||{};
  $("loraStatus").textContent=toneText("LoRAファイル ")+loraFiles.length+toneText("件");
 }catch(e){$("loraStatus").textContent=toneText("LoRA一覧エラー: ")+e.message}
 loraRender();
}
/* v72 quick actions: delegate to original buttons, sync disabled/text.
   画像モードでは変換・生成とも画像側ボタンへ自動移行する。 */
function quickTargets(){
 const image=document.body.dataset.telaMode==="image";
 return image?[$("animaExpand"),$("animaGo")]:[$("expand"),$("go")];}
function syncQuick(){
 const qe=$("quickExpand"),qg=$("quickGo");if(!qe||!qg)return;
 const [te,tg]=quickTargets();if(!te||!tg)return;
 qe.disabled=te.disabled;qg.disabled=tg.disabled;
 qe.textContent=te.textContent;
 qg.textContent=document.body.dataset.telaMode==="image"
  ?"▶ キューに追加する（生成）":tg.textContent;}
$("quickExpand").onclick=()=>{const [te]=quickTargets();
 if(te&&!te.disabled)te.click();syncQuick()};
$("quickGo").onclick=()=>{const [,tg]=quickTargets();
 if(tg&&!tg.disabled)tg.click();syncQuick()};
["expand","go","animaExpand","animaGo"].forEach(id=>{
 const el=$(id);if(el)new MutationObserver(syncQuick).observe(el,
  {attributes:true,attributeFilter:["disabled"],childList:true,
   characterData:true,subtree:true});});
setInterval(syncQuick,1000);syncQuick();
function applyQuick(on){document.body.classList.toggle("quick-on",on);
 $("quickActionsMode").checked=on;localStorage.setItem("telaQuickActions",on?"1":"0");}
$("quickActionsMode").addEventListener("change",e=>applyQuick(e.target.checked));
applyQuick(localStorage.getItem("telaQuickActions")!=="0");
/* NSFWモード: 設定のデフォルトモードで切替。画像=セーフNSFW+Animagine特化、
   動画=特化LoRA(2dan1m 0.9、商用可確認済み)をLoRA行へ自動投入。 */
let nsfwPrev=null;
function applyNsfwMode(on){
 document.body.dataset.nsfwMode=on?"1":"0";
 $("nsfwBadge").style.display=on?"inline-block":"none";
 $("defaultMode").value=on?"nsfw":"normal";
 localStorage.setItem("telaDefaultMode",on?"nsfw":"normal");
 if(on){
  if(!nsfwPrev)nsfwPrev={safety:$("animaSafety").value,
   model:$("animaModel").value,steps:$("animaSteps").value,
   cfg:$("animaCfg").value,advanced:$("advancedMode").checked};
  $("animaSafety").value="nsfw";
  $("animaModel").value="animagine";
  $("animaModel").dispatchEvent(new Event("change"));
  if(!$("advancedMode").checked){
   $("advancedMode").checked=true;
   $("advancedMode").dispatchEvent(new Event("change"));}
  const f="2d_nsfw_minimax_h3_v1.safetensors";
  if(!loraRows.some(r=>r.file===f)){
   loraRows.push({file:f,strength:0.9,enabled:true});}
  loraFetch();
 }else if(nsfwPrev){
  $("animaSafety").value=nsfwPrev.safety;
  $("animaModel").value=nsfwPrev.model;
  $("animaModel").dispatchEvent(new Event("change"));
  loraRows=loraRows.filter(r=>r.file!=="2d_nsfw_minimax_h3_v1.safetensors");
  loraRender();nsfwPrev=null;
 }
}
$("defaultMode").addEventListener("change",e=>
 applyNsfwMode(e.target.value==="nsfw"));
if(localStorage.getItem("telaDefaultMode")==="nsfw")applyNsfwMode(true);
$("advancedMode").addEventListener("change",e=>{
 $("loraBox").style.display=e.target.checked?"block":"none";
 localStorage.setItem("telaAdvanced",e.target.checked?"1":"0");
 if(e.target.checked)loraFetch();});
if(localStorage.getItem("telaAdvanced")==="1"){$("advancedMode").checked=true;
 $("loraBox").style.display="block";}
$("mode").addEventListener("change",()=>{if($("advancedMode").checked)loraRender()});
$("loraAdd").onclick=()=>{if(loraRows.length>=8)return alert(toneText("LoRAは最大8本だにゃん"));
 loraRows.push({file:"",strength:1.0,enabled:true});loraRender()};
$("loraRefresh").onclick=loraFetch;
$("loraPresetLoad").onclick=()=>{
 const name=$("loraPreset").value;if(!name)return;
 loraRows=(loraPresets[name]||[]).map(r=>({...r}));
 $("loraPresetName").value=name;loraRender();};
async function loraPresetPost(action){
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 const name=($("loraPresetName").value||$("loraPreset").value||"").trim();
 if(!name)return alert(toneText("プリセット名を入れてにゃん"));
 const r=await fetch("/api/lora-presets",{method:"POST",
  headers:{"Content-Type":"application/json"},
  body:JSON.stringify({key:$("key").value,action,name,
   loras:loraRows.filter(x=>x.file)})});
 const j=await r.json().catch(()=>({}));
 if(!r.ok)return alert(toneText("プリセットエラー: ")+(j.error||r.status));
 loraPresets=j.presets||{};loraRender();
 $("loraStatus").textContent=toneText(action==="delete"?"プリセットを削除したにゃん":"プリセットを保存したにゃん");}
$("loraPresetSave").onclick=()=>loraPresetPost("save");
$("loraPresetDelete").onclick=()=>loraPresetPost("delete");
if($("advancedMode").checked&&$("key").value)loraFetch();

$("go").onclick=async()=>{
 if($("mode").value!=="v2v"&&!$("prompt").value.trim())return alert(toneText("プロンプトを入れてにゃん"));
if($("mode").value==="v2v"&&!$("guide").files[0])return alert(toneText("1番目に動き元の動画を選んでにゃん"));
if($("mode").value==="v2v"&&!v2vRefFiles.length)return alert(toneText("2番目以降にキャラ画像を選んでにゃん"));
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 localStorage.setItem("telaKey",$("key").value);
 const fd=new FormData();
 const sbOn=$("storyboardMode").checked;
 const sbImages=sbOn?sbCuts.filter(c=>c.file).map(c=>c.file):[];
 const inFile=$("img").files[0]||loadedFiles.img||sbImages[0];
 const outFile=$("last").files[0]||loadedFiles.last;
 if(inFile)fd.append("image",inFile);
 if(outFile)fd.append("last_frame",outFile);
 if($("mode").value==="v2v"){
fd.append("guide_video",$("guide").files[0]);
v2vRefFiles.slice(0,8).forEach((f,i)=>{fd.append("refs",f);
fd.append("char_desc_"+(i+1),($("charDesc"+(i+1))||{}).value||"")});
fd.append("keep_audio",$("keepAudio").checked?"1":"0");
}else{
 const baseRefs=refFiles.length?refFiles:loadedFiles.refs;
 [...baseRefs,...sbImages].slice(0,8).forEach(f=>fd.append("refs",f));
}
fd.append("project_id",currentProjectId||"");
fd.append("idea",$("idea").value);
fd.append("ollama_model",$("model").value);
fd.append("gpu_device",$("gpuDevice").value);
fd.append("storyboard_enabled",sbOn?"1":"0");
fd.append("storyboard",JSON.stringify(sbOn?sbPayload():[]));
fd.append("dialogue",JSON.stringify(dlgPayload()));
syncVoiceForDialogue();
fd.append("voice_audio",$("voiceAudio").checked?"1":"0");
fd.append("sfx_audio",$("sfxAudio").checked?"1":"0");
fd.append("smooth_derope",$("smoothDerope").checked?"1":"0");
fd.append("camera",JSON.stringify(cameraSelection()));
fd.append("camera_enabled",cinemaMode?"1":"0");
fd.append("advanced_enabled",$("advancedMode").checked?"1":"0");
fd.append("loras",JSON.stringify(loraPayload()));
fd.append("lora_preset",$("advancedMode").checked?($("loraPreset").value||""):"");
fd.append("mode",$("mode").value);
fd.append("identity_chain","0");
 fd.append("save_dir",$("saveDir").value.trim());
 fd.append("prompt",$("prompt").value);
 fd.append("key",$("key").value);fd.append("size",$("size").value);
 fd.append("seconds",$("seconds").value||"5.2");fd.append("seed",$("seed").value||"42");
 $("go").disabled=true;
 try{
  const r=await fetch("/api/jobs",{method:"POST",body:fd});
  const j=await r.json();
  if(!r.ok)throw new Error(j.error||r.status);
  myJobIds=[j.id,...myJobIds.filter(x=>x!==j.id)].slice(0,20);
  localStorage.setItem("telaMyJobs",JSON.stringify(myJobIds));
  $("expandStatus").textContent=toneText(j.ahead>0?
   `キューに入れたにゃん🐾 前に${j.ahead}件あるにゃん（待ち${j.position}番目）。続けて次のジョブも投入できるにゃん`:
   "生成を開始するにゃん🐾 生成中でも次のジョブをキューに投入できるにゃん");
 }catch(e){alert(toneText("投入エラー: "+e.message))}
 $("go").disabled=false;pollStatus();pollMyJobs();
};
async function submitUpscale(extra){
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 localStorage.setItem("telaKey",$("key").value);
 const fd=new FormData();
 fd.append("mode","upscale");fd.append("key",$("key").value);
 fd.append("gpu_device",$("gpuDevice").value);
 fd.append("upscale_scale",$("upScale").value);
 fd.append("save_dir",$("saveDir").value.trim());
 if(extra.file)fd.append("upscale_file",extra.file);
 if(extra.from)fd.append("upscale_from",extra.from);
 try{
  const r=await fetch("/api/jobs",{method:"POST",body:fd});
  const j=await r.json();
  if(!r.ok)throw new Error(j.error||r.status);
  myJobIds=[j.id,...myJobIds.filter(x=>x!==j.id)].slice(0,20);
  localStorage.setItem("telaMyJobs",JSON.stringify(myJobIds));
  $("expandStatus").textContent=toneText(j.ahead>0?
   `キューに入れたにゃん🐾 前に${j.ahead}件あるにゃん（待ち${j.position}番目）。続けて次のジョブも投入できるにゃん`:
   "アップスケールを開始するにゃん🐾");
 }catch(e){alert(toneText("投入エラー: "+e.message))}
 pollStatus();pollMyJobs();
}
$("upGo").onclick=()=>{
 if(!$("upFile").files[0])return alert(toneText("アップスケールする動画／画像を選んでにゃん"));
 submitUpscale({file:$("upFile").files[0]});
};
function upscaleFrom(id){submitUpscale({from:id})}


/* ===== v38 storyboard + project save/report ===== */
function sbNewCut(){return{desc:"",line:"",speaker:"",voice:"",dialogue_start:"",dur:"",file:null,url:""}}
let sbCuts=[sbNewCut(),sbNewCut(),sbNewCut()];
/* ===== v43 dialogue lines ===== */
function dlgNewLine(){return{speaker:"",voice:"",start:"",text:""}}
let dlgLines=[dlgNewLine()];
function dlgPayload(){
 return dlgLines.filter(d=>d.text.trim()).map(d=>({speaker:d.speaker.trim(),
  voice:d.voice.trim(),start:d.start===""?null:Number(d.start),text:d.text.trim()}));
}
function syncVoiceForDialogue(){
 const has=dlgLines.some(d=>d.text.trim())||sbCuts.some(c=>(c.line||"").trim());
 if(has)$("voiceAudio").checked=true;
}
function dlgRender(){
 const box=$("dlgLines");if(!box)return;box.innerHTML="";
 dlgLines.forEach((d,i)=>{
  const row=document.createElement("div");
  row.innerHTML=`<div class="dlgrow">
   <label>${esc(toneText("話者"))}<input type="text" class="dlgSpeaker" data-i="${i}" value="${esc(d.speaker)}" placeholder="${esc(toneText("例：young woman"))}"></label>
   <label>${esc(toneText("声の説明"))}<input type="text" class="dlgVoice" data-i="${i}" value="${esc(d.voice)}" placeholder="${esc(toneText("例：a bright, energetic voice"))}"></label>
   <label>${esc(toneText("開始秒"))}<input type="number" class="dlgStart" data-i="${i}" min="0" max="30" step="0.1" value="${esc(d.start)}" placeholder="${esc(toneText("空欄=自動"))}"></label></div>
   <div class="dlgtext-wrap" style="margin-top:6px"><label>${esc(toneText("セリフ"))}</label>
   <textarea class="dlgtext" data-i="${i}" placeholder="${esc(toneText("例：変身！"))}">${esc(d.text)}</textarea></div>
   ${dlgLines.length>1?`<button type="button" class="dlgdel" data-i="${i}">${esc(toneText("セリフ削除"))}</button>`:""}`;
  box.appendChild(row);
 });
 box.querySelectorAll(".dlgSpeaker").forEach(el=>el.oninput=()=>{dlgLines[+el.dataset.i].speaker=el.value});
 box.querySelectorAll(".dlgVoice").forEach(el=>el.oninput=()=>{dlgLines[+el.dataset.i].voice=el.value});
 box.querySelectorAll(".dlgStart").forEach(el=>el.oninput=()=>{dlgLines[+el.dataset.i].start=el.value});
 box.querySelectorAll(".dlgtext").forEach(el=>el.oninput=()=>{dlgLines[+el.dataset.i].text=el.value;syncVoiceForDialogue()});
 box.querySelectorAll(".dlgdel").forEach(el=>el.onclick=()=>{dlgLines.splice(+el.dataset.i,1);
  if(!dlgLines.length)dlgLines=[dlgNewLine()];dlgRender()});
}
$("dlgAdd").onclick=()=>{if(dlgLines.length>=12)return alert(toneText("セリフは最大12行だにゃん"));
 dlgLines.push(dlgNewLine());dlgRender()};
dlgRender();
document.querySelectorAll("#langBtns button,#themeBtns button").forEach(b=>
 b.addEventListener("click",()=>setTimeout(()=>{dlgRender();try{sbRender()}catch(e){}},0)));
let currentProjectId=null;
let loadedFiles={img:null,last:null,refs:[]};
function sbRender(){
 const box=$("sbCuts");box.innerHTML="";
 sbCuts.forEach((c,i)=>{
  const row=document.createElement("div");row.className="sbcut";
  row.innerHTML=`<div class="sbdrop" data-i="${i}"><span class="sbno">CUT ${i+1}</span>${c.url?`<img src="${c.url}" alt="">`:`<span class="sbhint">🖼 ここへ画像を<br>ドラッグ＆ドロップ<br>（クリックで選択）</span>`}</div>
   <div><textarea class="sbdesc" data-i="${i}" placeholder="${esc(toneText("簡単な説明"))}">${esc(c.desc)}</textarea>
    <div class="sbdlg">
     <label>${esc(toneText("話者"))}<input type="text" class="sbSpeaker" data-i="${i}" value="${esc(c.speaker||"")}" placeholder="${esc(toneText("例：young woman"))}"></label>
     <label>${esc(toneText("声の説明"))}<input type="text" class="sbVoice" data-i="${i}" value="${esc(c.voice||"")}" placeholder="${esc(toneText("例：a bright, energetic voice"))}"></label>
     <label>${esc(toneText("開始秒"))}<input type="number" class="sbDlgStart" data-i="${i}" min="0" max="30" step="0.1" value="${esc(c.dialogue_start??"")}" placeholder="${esc(toneText("空欄=開始"))}"></label></div>
    <textarea class="sbline" data-i="${i}" placeholder="${esc(toneText("💬 セリフ（任意）"))}">${esc(c.line||"")}</textarea>
    <div class="sbrow"><label style="margin:0;font-weight:400">秒数 <input type="number" class="sbdur" data-i="${i}" min="0.5" max="30" step="0.5" value="${esc(c.dur)}" placeholder="自動"></label>
    <button type="button" class="sbup" data-i="${i}">↑</button><button type="button" class="sbdown" data-i="${i}">↓</button>
    <button type="button" class="sbdel" data-i="${i}">カット削除</button>
    ${c.file?`<button type="button" class="sbimgdel" data-i="${i}">画像を外す</button>`:""}</div></div>`;
  box.appendChild(row);
 });
 box.querySelectorAll(".sbdesc").forEach(el=>el.oninput=()=>{sbCuts[+el.dataset.i].desc=el.value});
 box.querySelectorAll(".sbline").forEach(el=>el.oninput=()=>{sbCuts[+el.dataset.i].line=el.value;syncVoiceForDialogue()});
 box.querySelectorAll(".sbSpeaker").forEach(el=>el.oninput=()=>{sbCuts[+el.dataset.i].speaker=el.value});
 box.querySelectorAll(".sbVoice").forEach(el=>el.oninput=()=>{sbCuts[+el.dataset.i].voice=el.value});
 box.querySelectorAll(".sbDlgStart").forEach(el=>el.oninput=()=>{sbCuts[+el.dataset.i].dialogue_start=el.value});
 box.querySelectorAll(".sbdur").forEach(el=>el.oninput=()=>{sbCuts[+el.dataset.i].dur=el.value});
 box.querySelectorAll(".sbup").forEach(el=>el.onclick=()=>{const i=+el.dataset.i;if(i>0){[sbCuts[i-1],sbCuts[i]]=[sbCuts[i],sbCuts[i-1]];sbRender()}});
 box.querySelectorAll(".sbdown").forEach(el=>el.onclick=()=>{const i=+el.dataset.i;if(i<sbCuts.length-1){[sbCuts[i+1],sbCuts[i]]=[sbCuts[i],sbCuts[i+1]];sbRender()}});
 box.querySelectorAll(".sbdel").forEach(el=>el.onclick=()=>{sbCuts.splice(+el.dataset.i,1);if(!sbCuts.length)sbCuts=[sbNewCut()];sbRender()});
 box.querySelectorAll(".sbimgdel").forEach(el=>el.onclick=()=>{const c=sbCuts[+el.dataset.i];c.file=null;c.url="";sbRender()});
 box.querySelectorAll(".sbdrop").forEach(el=>{
  const i=+el.dataset.i;
  el.onclick=()=>{const inp=document.createElement("input");inp.type="file";inp.accept="image/*";
   inp.onchange=()=>{if(inp.files[0])sbSetImage(i,inp.files[0])};inp.click()};
  el.ondragover=e=>{e.preventDefault();el.classList.add("over")};
  el.ondragleave=()=>el.classList.remove("over");
  el.ondrop=e=>{e.preventDefault();el.classList.remove("over");
   const f=[...e.dataTransfer.files].find(f=>f.type.startsWith("image/"));
   if(f)sbSetImage(i,f);else $("sbStatus").textContent=toneText("画像ファイルをドロップしてにゃん")};
 });
}
function sbSetImage(i,f){
 if(f.size>30*1024*1024)return alert(toneText("画像は1枚30MBまでだにゃん"));
 sbCuts[i].file=f;sbCuts[i].url=URL.createObjectURL(f);sbRender();
}
function sbPayload(){
 return sbCuts.filter(c=>c.desc.trim()||(c.line||"").trim()||c.file)
  .map(c=>({desc:c.desc.trim(),line:(c.line||"").trim(),dialogue:(c.line||"").trim(),
   speaker:(c.speaker||"").trim(),voice:(c.voice||"").trim(),
   dialogue_start:(c.dialogue_start===""||c.dialogue_start==null)?null:Number(c.dialogue_start),
   dur:c.dur===""?null:Number(c.dur),has_image:!!c.file}));
}
$("storyboardMode").checked=localStorage.getItem("telaStoryboard")==="1";
$("storyboardBox").style.display=$("storyboardMode").checked?"block":"none";
$("storyboardMode").addEventListener("change",()=>{
 localStorage.setItem("telaStoryboard",$("storyboardMode").checked?"1":"0");
 $("storyboardBox").style.display=$("storyboardMode").checked?"block":"none";});
$("sbAdd").onclick=()=>{if(sbCuts.length>=12)return alert(toneText("絵コンテは最大12カットだにゃん"));
 sbCuts.push(sbNewCut());sbRender()};
sbRender();
async function sbPromptize(){
 const cuts=sbPayload();
 if(!cuts.length||!cuts.some(c=>c.desc||c.line))return alert(toneText("絵コンテの説明を1カット以上入れてにゃん")),false;
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん")),false;
 localStorage.setItem("telaKey",$("key").value);
 $("sbPromptize").disabled=true;$("sbStatus").textContent=toneText("プロンプトへ変換中…");
 try{
  const r=await fetch("/api/storyboard-prompt",{method:"POST",headers:{"Content-Type":"application/json"},
   body:JSON.stringify({key:$("key").value,cuts,seconds:parseFloat($("seconds").value)||5.2,
    size:$("size").value,model:$("model").value,camera:cameraSelection(),
    camera_enabled:cinemaMode,voice_audio:$("voiceAudio").checked||dlgPayload().length>0||cuts.some(c=>c.line),
    sfx_audio:$("sfxAudio").checked,use_ollama:$("sbUseOllama").checked,dialogue:dlgPayload(),
    has_first:!!($("img").files[0]||loadedFiles.img||sbCuts.some(c=>c.file)),
    has_last:!!($("last").files[0]||loadedFiles.last),
    ref_count:Math.min(8,(refFiles.length||loadedFiles.refs.length)+sbCuts.filter(c=>c.file).length)})});
  const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);
  $("prompt").value=j.prompt;
  $("sbStatus").textContent=toneText("プロンプトへ変換しました（"+(j.note||"")+"）。内容を確認して「▶ 生成する」を押してにゃん🐾");
  return true;
 }catch(e){$("sbStatus").textContent=toneText("プロンプトへ変換できませんでした: "+e.message);return false}
 finally{$("sbPromptize").disabled=false}
}
$("sbPromptize").onclick=sbPromptize;

function collectState(){
 return {id:currentProjectId,name:$("projName").value.trim()||"無題プロジェクト",
  mode:$("mode").value,idea:$("idea").value,prompt:$("prompt").value,
  size:$("size").value,seconds:parseFloat($("seconds").value)||5.2,
  seed:parseInt($("seed").value)||42,voice_audio:$("voiceAudio").checked,
  sfx_audio:$("sfxAudio").checked,cinema_mode:cinemaMode,camera:cameraSelection(),
  ollama_model:$("model").value,save_dir:$("saveDir").value.trim(),
  storyboard:{enabled:$("storyboardMode").checked,cuts:sbPayload()},
  dialogue:dlgPayload(),gpu_device:$("gpuDevice").value,
  extend:{repeat:parseInt($("extendRepeat").value)||1,
   auto_concat:$("extendAutoConcat").checked,
   identity_chain:false,
   seed_mode:$("extendSeed").value,
   chain_id:(extendInfo&&extendInfo.chain_id)||null,
   segments:(chainData&&chainData.segments||[]).map(sg=>({job_id:sg.job_id,prompt:sg.prompt,dialogue:sg.dialogue||[],storyboard_cut:sg.storyboard_cut??null}))}};
}
async function projRefresh(){
 if(!$("key").value)return;
 try{
  const r=await fetch("/api/projects?key="+encodeURIComponent($("key").value));
  const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);
  const sel=$("projList"),cur=currentProjectId||sel.value;
  sel.innerHTML='<option value="">保存済みプロジェクトを選ぶにゃん</option>'+
   (j.projects||[]).map(p=>`<option value="${p.id}">${esc(p.name)}（結果${p.results}件）</option>`).join("");
  if(cur)sel.value=cur;
 }catch(e){$("projStatus").textContent=toneText("一覧取得エラー: "+e.message)}
}
$("projRefresh").onclick=projRefresh;
$("projSave").onclick=async()=>{
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 localStorage.setItem("telaKey",$("key").value);
 const fd=new FormData();fd.append("key",$("key").value);
 fd.append("project",JSON.stringify(collectState()));
 const inF=$("img").files[0]||loadedFiles.img||(sbCuts.find(c=>c.file)||{}).file;
 const outF=$("last").files[0]||loadedFiles.last;
 if(inF)fd.append("asset_in",inF);
 if(outF)fd.append("asset_out",outF);
 const refs=(refFiles.length?refFiles:loadedFiles.refs).slice(0,8);
 refs.forEach((f,i)=>fd.append("asset_ref_"+(i+1),f));
 sbCuts.filter(c=>c.desc.trim()||(c.line||"").trim()||c.file).forEach((c,i)=>{if(c.file)fd.append("asset_sb_"+(i+1),c.file)});
 $("projSave").disabled=true;
 try{
  const r=await fetch("/api/projects",{method:"POST",body:fd});
  const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);
  currentProjectId=j.id;
  $("projStatus").textContent=toneText("プロジェクトを保存したにゃん🐾 レポートも更新済みだにゃん");
  await projRefresh();$("projList").value=j.id;
 }catch(e){$("projStatus").textContent=toneText("保存エラー: "+e.message)}
 $("projSave").disabled=false;
};
async function fetchAsset(pid,name){
 const r=await fetch(`/api/projects/${pid}/assets/${name}?key=`+encodeURIComponent($("key").value));
 if(!r.ok)throw new Error("素材取得エラー: "+name);
 const b=await r.blob();return new File([b],name,{type:b.type});
}
$("projLoad").onclick=async()=>{
 const pid=$("projList").value;
 if(!pid)return alert(toneText("プロジェクトを選んでにゃん"));
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 try{
  const r=await fetch(`/api/projects/${pid}?key=`+encodeURIComponent($("key").value));
  const proj=await r.json();if(!r.ok)throw new Error(proj.error||r.status);
  const st=proj.state||{};currentProjectId=proj.id;
  $("projName").value=proj.name||"";$("mode").value=st.mode||"normal";
  $("mode").dispatchEvent(new Event("change"));
  $("idea").value=st.idea||"";$("prompt").value=st.prompt||"";
  $("size").value=st.size||"1024x576";$("seconds").value=st.seconds||5.2;
  $("seed").value=st.seed??42;$("voiceAudio").checked=st.voice_audio!==false;
  $("sfxAudio").checked=st.sfx_audio!==false;$("saveDir").value=st.save_dir||"";
  if(st.ollama_model)$("model").value=st.ollama_model;
  if(st.gpu_device!=null&&st.gpu_device!==""){gpuSel=String(st.gpu_device);
   $("gpuDevice").value=gpuSel;localStorage.setItem("telaGpuDevice",gpuSel)}
  cinemaMode=!!st.cinema_mode;$("cinemaMode").checked=cinemaMode;
  localStorage.setItem("telaCinemaMode",cinemaMode?"1":"0");
  cameraState=st.camera||{};saveCamera();renderCamera();
  const sb=st.storyboard||{};
  $("storyboardMode").checked=!!sb.enabled;
  $("storyboardBox").style.display=sb.enabled?"block":"none";
  sbCuts=[];
  for(const c of (sb.cuts||[])){
   const cut={desc:c.desc||"",line:c.dialogue||c.line||"",speaker:c.speaker||"",
    voice:c.voice||"",dialogue_start:c.dialogue_start??"",dur:c.dur??"",file:null,url:""};
   if(c.image){cut.file=await fetchAsset(pid,c.image);cut.url=URL.createObjectURL(cut.file)}
   sbCuts.push(cut);
  }
  if(!sbCuts.length)sbCuts=[sbNewCut()];
  dlgLines=(st.dialogue&&st.dialogue.length)?st.dialogue.map(d=>({speaker:d.speaker||"",
   voice:d.voice||"",start:d.start??"",text:d.text||""})):[dlgNewLine()];
  dlgRender();sbRender();syncVoiceForDialogue();
  loadedFiles={img:null,last:null,refs:[]};
  const assets=proj.assets||{};
  if(assets.in_frame){loadedFiles.img=await fetchAsset(pid,assets.in_frame);
   $("preview").src=URL.createObjectURL(loadedFiles.img);$("preview").style.display="block"}
  if(assets.out_frame){loadedFiles.last=await fetchAsset(pid,assets.out_frame);
   $("previewLast").src=URL.createObjectURL(loadedFiles.last);$("previewLast").style.display="block"}
  for(const name of (assets.refs||[]))loadedFiles.refs.push(await fetchAsset(pid,name));
  refFiles=[...loadedFiles.refs].slice(0,8);renderRefThumbs();
  updFrames();
  const ext=st.extend||{};
  if(ext.repeat)$("extendRepeat").value=ext.repeat;
  if(ext.auto_concat!=null)$("extendAutoConcat").checked=!!ext.auto_concat;
  if(ext.seed_mode)$("extendSeed").value=ext.seed_mode;
  $("projStatus").textContent=toneText("プロジェクトを読み込んだにゃん🐾 同じシードで生成すれば再現できるにゃん");
 }catch(e){$("projStatus").textContent=toneText("読み込みエラー: "+e.message)}
};
$("projReport").onclick=()=>{
 const pid=currentProjectId||$("projList").value;
 if(!pid)return alert(toneText("先にプロジェクトを保存するか選んでにゃん"));
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 location.href=`/api/projects/${pid}/report?key=`+encodeURIComponent($("key").value);
};
$("projDelete").onclick=async()=>{
 const pid=$("projList").value||currentProjectId;
 if(!pid)return alert(toneText("プロジェクトを選んでにゃん"));
 if(!confirm(toneText("このプロジェクトを削除するにゃん？")))return;
 const r=await fetch(`/api/projects/${pid}?key=`+encodeURIComponent($("key").value),{method:"DELETE"});
 const j=await r.json().catch(()=>({}));
 if(!r.ok)return alert(toneText("削除エラー: "+(j.error||r.status)));
 if(currentProjectId===pid)currentProjectId=null;
 $("projStatus").textContent=toneText("プロジェクトを削除したにゃん");projRefresh();
};
if($("key").value)projRefresh();

/* v21 random face scheduler: blink always (incl. busy), random lip flap */
(function(){
 const layers={blink:document.querySelector(".mio-face .f-blink"),
  smile:document.querySelector(".mio-face .f-smile"),
  talk:document.querySelector(".mio-face .f-talk")};
 if(!layers.blink)return;
 if(matchMedia("(prefers-reduced-motion: reduce)").matches)return;
 const rnd=(a,b)=>a+Math.random()*(b-a);
 let current=null; // exclusive layer name or null
 function show(name){current=name;
  for(const k in layers)layers[k].classList.toggle("face-on",k===name);}
 function scheduleBlink(){
  setTimeout(()=>{
   if(document.body.dataset.theme==="mio"){
    const prev=current; show("blink");
    setTimeout(()=>{ if(current==="blink")show(prev==="blink"?null:prev);
      scheduleBlink(); },340);
   }else scheduleBlink();
  },rnd(2600,5200));
 }
 function talkBurst(){
  // random burst: 3-9 mouth toggles, each 110-260ms, then random gap
  let n=3+Math.floor(Math.random()*7);
  (function step(){
   if(document.body.dataset.theme!=="mio"||current==="blink"||current==="smile"){
    setTimeout(talkBurst,rnd(600,1400));return;}
   if(n--<=0){ if(current==="talk")show(null);
    const busy=document.body.dataset.state!=="idle";
    setTimeout(talkBurst,busy?rnd(350,1100):rnd(1400,3600));return;}
   show(current==="talk"?null:"talk");
   setTimeout(step,rnd(110,260));
  })();
 }
 function scheduleSmile(){
  setTimeout(()=>{
   if(document.body.dataset.theme==="mio"&&current!=="blink"){
    show("smile");
    setTimeout(()=>{ if(current==="smile")show(null); scheduleSmile(); },rnd(800,1300));
   }else scheduleSmile();
  },rnd(9000,18000));
 }
 scheduleBlink(); talkBurst(); scheduleSmile();
})();

// v66: Anima画像モード
let animaLoraFiles=[];
let animaSelId=null,animaHist=[];
function animaTab(image){
 document.body.dataset.telaMode=image?"image":"video";
 document.querySelector("main.grid").style.display=image?"none":"";
 $("animaPanel").style.display=image?"":"none";
 $("tabVideo").classList.toggle("on",!image);
 $("tabImage").classList.toggle("on",image);
 if(typeof syncQuick==="function")syncQuick();
 const sys=$("sysmon");
 if(image){$("animaSysmonSlot").appendChild(sys);
  const keyLabel=document.querySelector('label .en')&&
   [...document.querySelectorAll("label")].find(l=>l.textContent.includes("ACCESS KEY"));
  if(keyLabel&&!$("animaKeySlot").contains(keyLabel)){
   $("animaKeySlot").appendChild(keyLabel);$("animaKeySlot").appendChild($("key"));}
  animaRefreshStatus();animaLoadHistory();
 }else{
  const stack=document.querySelector("main.grid .colstack");
  if(stack)stack.appendChild(sys);
  const out=document.querySelector("main.grid .panel.output");
  const keyLabel=[...document.querySelectorAll("label")].find(l=>l.textContent.includes("ACCESS KEY"));
  if(out&&keyLabel){out.insertBefore($("key"),out.querySelector(".monitor"));
   out.insertBefore(keyLabel,$("key"));}
 }
}
function animaSetState(kind,text,sub,pct){
 const st=$("animaState");st.className="anima-state"+(kind?" "+kind:"");
 $("animaStateText").textContent=text;
 $("animaStateSub").textContent=sub||"";
 $("animaPct").textContent=pct==null?"":Math.floor(pct)+"%";
 $("animaBarWrap").style.display=pct==null?"none":"";
 if(pct!=null)$("animaBar").style.width=Math.min(100,pct)+"%";
}
function animaShowJob(j){
 if(!j||j.status!=="done")return;
 animaSelId=j.id;
 const u=`/api/anima/jobs/${j.id}/image?key=`+encodeURIComponent($("key").value);
 $("animaImg").src=u;$("animaImg").style.display="";
 $("animaPlaceholder").style.display="none";
 $("animaMonitorBody").classList.add("has-media");
 const cap=$("animaCap");cap.className="monitor-cap show";
 const pm=j.params||{};
 cap.innerHTML=`${esc(pm.model||"")}・${pm.width||"?"}×${pm.height||"?"}・seed ${pm.seed??"?"}${j.elapsed?`・所要${fmtDur(j.elapsed)}`:""} <a href="${u}" download="tela_anima_${j.id.slice(0,8)}.png">⬇ 画像をダウンロード</a>${j.saved_path?`<br>💾 ${esc(j.saved_path)}`:""}`;
 const idx=animaHist.findIndex(x=>x.id===j.id);
 const nav=$("animaMonitorNav");nav.className="monitor-nav show";
 nav.innerHTML=`<button type="button" ${idx>=animaHist.length-1?"disabled":""} onclick="animaNav(1)">◀ 前</button>
  <span class="mnav-count">${idx+1} / ${animaHist.length}</span>
  <button type="button" ${idx<=0?"disabled":""} onclick="animaNav(-1)">次 ▶</button>
  <button type="button" class="mnav-new" onclick="animaNav(0)">最新</button>`;
 document.querySelectorAll(".ahist").forEach(el=>
  el.classList.toggle("selected",el.dataset.id===j.id));
}
function animaNav(d){
 const done=animaHist.filter(j=>j.status==="done");
 if(!done.length)return;
 if(d===0){animaShowJob(done[0]);return;}
 const idx=done.findIndex(j=>j.id===animaSelId);
 const n=done[Math.max(0,Math.min(done.length-1,idx+d))];
 if(n)animaShowJob(n);
}
async function animaLoadHistory(){
 const list=$("animaHistoryList");
 if(!$("key").value){list.innerHTML='<div class="note">実行キーを入れると履歴を読み込むにゃん</div>';return;}
 try{
  const r=await fetch("/api/anima/jobs?key="+encodeURIComponent($("key").value));
  const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);
  animaHist=j.jobs||[];
  if(!animaHist.length){list.innerHTML='<div class="note">まだ生成履歴が無い・生成するとここに残るにゃん</div>';return;}
  list.innerHTML=animaHist.map(x=>{
   const pm=x.params||{};
   const when=x.created?new Date(x.created*1000).toLocaleString("ja-JP",{month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit"}):"";
   const thumb=x.status==="done"
    ?`<img src="/api/anima/jobs/${x.id}/image?key=${encodeURIComponent($("key").value)}" alt="">`
    :'<img alt="">';
   return `<div class="ahist${x.id===animaSelId?" selected":""}" data-id="${x.id}" onclick="animaHistClick('${x.id}')">${thumb}
    <div class="ameta"><b>${esc(pm.model||"")}・${pm.width||"?"}×${pm.height||"?"}・seed ${pm.seed??"?"}</b>
    ${x.status==="done"&&x.elapsed?`・所要${fmtDur(x.elapsed)}`:x.status==="error"?"・失敗":"・"+esc(x.stage||x.status)}
    ${when?`・${when}`:""}<div class="aprompt">${esc(pm.prompt||"")}</div></div></div>`;
  }).join("");
  if(!animaSelId){const first=animaHist.find(x=>x.status==="done");
   if(first)animaShowJob(first);}
 }catch(e){list.innerHTML='<div class="note">履歴取得に失敗したにゃん: '+esc(e.message)+'</div>';}
}
function animaHistClick(id){
 const j=animaHist.find(x=>x.id===id);
 if(j&&j.status==="done")animaShowJob(j);
}
$("tabVideo").onclick=()=>animaTab(false);
$("tabImage").onclick=()=>animaTab(true);
async function animaRefreshStatus(){
 try{
  const s=await (await fetch("/api/anima/status")).json();
  const miss=Object.entries(s.files).filter(([k,v])=>k!=="merged"&&!v.found)
   .map(([k,v])=>`${v.subdir}/${v.name}`);
  let t=s.ready?"✅ 生成できます／":(s.comfy_ok?`ComfyUI接続OK（${s.comfy_url}）`:
   `⚠ ComfyUI（${s.comfy_url}）に接続できないにゃん。かんたんセットアップかComfyUI起動をしてにゃん`);
  if(miss.length)t+=`／⚠ モデル未配置: ${miss.join(", ")} を models 配下へ置いてにゃん（入手先 ${s.hf_url}）`;
  else t+="／モデル配置OK";
  t+=s.merged_ready?"／中間マージ単一ファイルあり":"／中間マージ単一ファイルなし";
  $("animaStatus").textContent=t;
  if(typeof animaSetupShow==="function"){animaSetupShow(s.setup);
   if(s.setup&&s.setup.running&&!animaSetupTimer)
    animaSetupTimer=setInterval(animaSetupPoll,1500);}
  if(typeof animaDlShow==="function"){animaDlShow(s.download);
   if(s.download&&s.download.running&&!animaDlTimer)
    animaDlTimer=setInterval(animaDlPoll,1500);}
 }catch(e){$("animaStatus").textContent="状態取得に失敗したにゃん: "+e;}
}
let animaDlTimer=null;
function animaDlShow(d){
 if(!d)return;
 const el=$("animaDlStatus");
 if(d.running){
  const pct=d.total_bytes?Math.floor((d.done_bytes+d.file_done)*100/d.total_bytes):0;
  el.textContent=`DL中だにゃん… ${d.file||""} ${pct}%`+
   (d.speed_bps?`（${(d.speed_bps/1e6).toFixed(1)}MB/s）`:"");
 }else if(d.finished==="done"){
  el.textContent="モデル一式DL完了したにゃん🐱"+
   (d.skipped&&d.skipped.length?`（配置済みスキップ: ${d.skipped.join(", ")}）`:"");
 }else if(d.finished==="error"){
  el.textContent="DL失敗: "+d.error;
 }
}
async function animaDlPoll(){
 try{
  const s=await (await fetch("/api/anima/status")).json();
  animaDlShow(s.download);
  if(s.download&&s.download.running)return;
 }catch(e){/* 次回ポーリングで回復 */}
 clearInterval(animaDlTimer); animaDlTimer=null;
 $("animaDl").disabled=!$("animaDlConsent").checked;
 animaRefreshStatus();
}
$("animaDlConsent").onchange=()=>{
 $("animaDl").disabled=!$("animaDlConsent").checked;};
$("animaDl").onclick=async()=>{
 if(!$("animaDlConsent").checked){
  $("animaDlStatus").textContent="ライセンスへの同意チェックが要るにゃん";return;}
 $("animaDl").disabled=true;
 $("animaDlStatus").textContent="DLを開始するにゃん…";
 try{
  const r=await fetch("/api/anima/download",{method:"POST",
   headers:{"Content-Type":"application/json"},
   body:JSON.stringify({key:$("key").value,consent:true})});
  const j=await r.json();
  if(!r.ok)throw new Error(j.error||r.status);
  animaDlShow(j.download);
  if(!animaDlTimer)animaDlTimer=setInterval(animaDlPoll,1500);
 }catch(e){
  $("animaDl").disabled=!$("animaDlConsent").checked;
  $("animaDlStatus").textContent="DL開始失敗: "+e.message;
 }
};
let animaSetupTimer=null;
function animaSetupShow(d){
 if(!d)return;
 const el=$("animaSetupStatus");
 if(d.running){
  el.textContent=`セットアップ中だにゃん… ${d.stage||""} ${d.pct||0}%`+
   (d.speed_bps?`（${(d.speed_bps/1e6).toFixed(1)}MB/s）`:"")+
   (d.message?`／${d.message}`:"");
 }else if(d.finished==="done"){
  el.textContent="✅ セットアップ完了、生成できます🐱"+
   (d.skipped_comfy?"（既存ComfyUIを使用）":"");
 }else if(d.finished==="error"){
  el.textContent="セットアップ失敗: "+d.error+"（もう一度ボタンで再試行できるにゃん）";
 }
}
async function animaSetupPoll(){
 try{
  const s=await (await fetch("/api/anima/status")).json();
  animaSetupShow(s.setup); animaDlShow(s.download);
  if(s.setup&&s.setup.running)return;
 }catch(e){/* 次回ポーリングで回復 */}
 clearInterval(animaSetupTimer); animaSetupTimer=null;
 $("animaSetup").disabled=!$("animaSetupConsent").checked;
 animaRefreshStatus();
}
$("animaSetupConsent").onchange=()=>{
 $("animaSetup").disabled=!$("animaSetupConsent").checked;};
$("animaSetup").onclick=async()=>{
 if(!$("animaSetupConsent").checked){
  $("animaSetupStatus").textContent="ライセンスへの同意チェックが要るにゃん";return;}
 $("animaSetup").disabled=true;
 $("animaSetupStatus").textContent="セットアップを開始するにゃん…";
 try{
  const r=await fetch("/api/anima/setup",{method:"POST",
   headers:{"Content-Type":"application/json"},
   body:JSON.stringify({key:$("key").value,consent:true})});
  const j=await r.json();
  if(!r.ok)throw new Error(j.error||r.status);
  animaSetupShow(j.setup);
  if(!animaSetupTimer)animaSetupTimer=setInterval(animaSetupPoll,1500);
 }catch(e){
  $("animaSetup").disabled=!$("animaSetupConsent").checked;
  $("animaSetupStatus").textContent="セットアップ開始失敗: "+e.message;
 }
};

$("animaModel").onchange=()=>{
 const p={turbo:[10,1],aesthetic:[30,4],mid:[16,2],animagine:[28,5]}[$("animaModel").value];
 if(p){$("animaSteps").value=p[0];$("animaCfg").value=p[1];}
};
$("animaSize").onchange=()=>{
 $("animaCustomSize").style.display=$("animaSize").value==="custom"?"":"none";
};
$("animaExpand").onclick=async()=>{
 const idea=$("animaIdea").value.trim();
 if(!idea){$("animaExpandStatus").textContent="日本語の説明を入れてにゃん";return;}
 $("animaExpandStatus").textContent="Ollamaが変換中だにゃん…";
 animaSetState("converting","プロンプト変換中","Ollamaが日本語説明を変換してるにゃん",40);
 try{
  const r=await fetch("/api/anima/expand",{method:"POST",
   headers:{"Content-Type":"application/json"},
   body:JSON.stringify({key:$("key").value,idea,
    safety:$("animaSafety").value,model:$("model").value})});
  const j=await r.json();
  if(!r.ok)throw new Error(j.error||r.status);
  $("animaPrompt").value=j.prompt;
  $("animaExpandStatus").textContent=`変換したにゃん（${j.elapsed}秒・${j.model}）`;
  animaSetState("","変換できた","プロンプトを確認して生成するにゃん",null);
 }catch(e){$("animaExpandStatus").textContent="変換失敗: "+e.message;
  animaSetState("","変換失敗",e.message,null);}
};
async function animaLoadLoras(){
 try{
  const r=await fetch("/api/lora-presets?key="+encodeURIComponent($("key").value));
  const j=await r.json(); animaLoraFiles=j.files||[];
 }catch(e){animaLoraFiles=[];}
}
$("animaLoraRefresh").onclick=animaLoadLoras;
$("animaLoraAdd").onclick=async()=>{
 if(!animaLoraFiles.length)await animaLoadLoras();
 const row=document.createElement("div"); row.className="lorarow";
 const opts=animaLoraFiles.map(f=>
  `<option value="${esc(f.name)}">${esc(f.name)}</option>`).join("");
 row.innerHTML=`<select class="al-file">${opts||'<option value="">LoRAが無い（実行キー確認）</option>'}</select>
  <input class="al-str" type="range" min="-2" max="2" step="0.05" value="0.8">
  <span class="loraval">0.80</span>
  <button type="button" class="lorabtn al-del">削除</button>`;
 row.querySelector(".al-str").oninput=e=>{
  row.querySelector(".loraval").textContent=Number(e.target.value).toFixed(2);};
 row.querySelector(".al-del").onclick=()=>row.remove();
 $("animaLoraRows").appendChild(row);
};
$("animaMerge").onclick=async()=>{
 $("animaJobStatus").textContent="中間マージ単一ファイルを作成中だにゃん…";
 try{
  const r=await fetch("/api/anima/merge",{method:"POST",
   headers:{"Content-Type":"application/json"},
   body:JSON.stringify({key:$("key").value})});
  const j=await r.json();
  if(!r.ok)throw new Error(j.error||r.status);
  $("animaJobStatus").textContent="作成したにゃん: "+j.path;
  animaRefreshStatus();
 }catch(e){$("animaJobStatus").textContent="作成失敗: "+e.message;}
};
let animaRefData="";
const animaRefSet=f=>{
 if(!f)return;
 if(!/^image\/(png|jpeg|webp)$/.test(f.type)){$("animaJobStatus").textContent="参照画像はPNG/JPEG/WebPにしてにゃん";return;}
 const rd=new FileReader();
 rd.onload=()=>{animaRefData=rd.result;$("animaRefImg").src=animaRefData;
  $("animaRefImg").style.display="block";$("animaRefClear").style.display="";
  $("animaJobStatus").textContent="参照画像をセットしたにゃん（img2img）";};
 rd.readAsDataURL(f);
};
$("animaRefDrop").onclick=()=>$("animaRefFile").click();
$("animaRefFile").onchange=e=>animaRefSet(e.target.files[0]);
$("animaRefDrop").ondragover=e=>{e.preventDefault();};
$("animaRefDrop").ondrop=e=>{e.preventDefault();animaRefSet(e.dataTransfer.files[0]);};
$("animaRefClear").onclick=()=>{animaRefData="";$("animaRefImg").style.display="none";
 $("animaRefClear").style.display="none";$("animaRefFile").value="";
 $("animaJobStatus").textContent="参照画像を外したにゃん（通常生成）";};
$("animaDenoise").oninput=e=>{$("animaDenoiseVal").textContent=Number(e.target.value).toFixed(2);};
$("animaGo").onclick=async()=>{
 const prompt=$("animaPrompt").value.trim();
 if(!prompt){$("animaJobStatus").textContent="プロンプトを入れてにゃん（変換ボタンでもOK）";return;}
 let w,h;
 if($("animaSize").value==="custom"){w=+$("animaW").value;h=+$("animaH").value;}
 else{[w,h]=$("animaSize").value.split("x").map(Number);}
 const loras=[...document.querySelectorAll("#animaLoraRows .lorarow")]
  .map(r=>({file:r.querySelector(".al-file").value,
            strength:Number(r.querySelector(".al-str").value),enabled:true}))
  .filter(e=>e.file);
 $("animaGo").disabled=true;
 $("animaJobStatus").textContent="生成を開始するにゃん…";
 animaSetState("busy","生成中","ComfyUIへ投入してるにゃん",3);
 try{
  const r=await fetch("/api/anima/generate",{method:"POST",
   headers:{"Content-Type":"application/json"},
   body:JSON.stringify({key:$("key").value,prompt,
    negative:$("animaNegative").value,model:$("animaModel").value,
    width:w,height:h,steps:+$("animaSteps").value,cfg:+$("animaCfg").value,
    seed:+$("animaSeed").value,loras,save_dir:$("saveDir").value.trim(),
    ref_image:animaRefData,denoise:+$("animaDenoise").value})});
  const j=await r.json();
  if(!r.ok)throw new Error(j.error||r.status);
  const id=j.id,t0=Date.now();
  $("animaGo").disabled=false;
  $("animaJobStatus").textContent=
   `キューに追加したにゃん（${j.queue_position||1}番目）`;
  animaSetState("busy","キュー待ち","順番が来たら生成するにゃん",3);
  const timer=setInterval(async()=>{
   try{
    const s=await (await fetch(`/api/anima/jobs/${id}?key=`+
     encodeURIComponent($("key").value))).json();
    const sec=Math.round((Date.now()-t0)/1000);
    if(s.status==="done"){
     clearInterval(timer); $("animaGo").disabled=false;
     animaSetState("","完成した",`所要${fmtDur(s.elapsed)}・seed ${s.params.seed}`,100);
     $("animaJobStatus").textContent="完成したにゃん🐱";
     animaHist=[s,...animaHist.filter(x=>x.id!==s.id)];
     animaShowJob(s);animaLoadHistory();
    }else if(s.status==="error"){
     clearInterval(timer); $("animaGo").disabled=false;
     animaSetState("","生成失敗",s.error||"",null);
     $("animaJobStatus").textContent="生成失敗: "+s.error;
     animaLoadHistory();
    }else{
     animaSetState("busy",s.overtime?"生成中（モデル読込・切替で推定超過）":(s.stage||"生成中"),
      `経過${fmtDur(s.elapsed||sec)}／推定約${fmtDur(s.estimate||0)}${s.overtime?"・推定超過":""}`,
      s.percent??3);
     $("animaJobStatus").textContent=s.status==="queued"
      ?`キュー待ちだにゃん… ${s.stage||""}`
      :`生成中だにゃん… ${sec}秒経過`;
    }
   }catch(e){/* 一時的な取得失敗は次回ポーリングで回復 */}
  },2000);
 }catch(e){
  $("animaGo").disabled=false;
  animaSetState("","生成失敗",e.message,null);
  $("animaJobStatus").textContent="生成失敗: "+e.message;
 }
};
$("key").addEventListener("change",()=>{if($("animaPanel").style.display!=="none")animaLoadHistory();});
</script></body></html>"""

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send_json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            b = HTML.replace("__BOOT_ID__", BOOT_ID).encode(); self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); return
        if u.path in ("/assets/tela_generation_console_icon.png",
                      "/assets/tela_generation_console.ico"):
            f = BASE / u.path.rsplit("/", 1)[-1]
            if not f.exists():
                self.send_json({"error": "asset not found"}, 404); return
            b = f.read_bytes(); self.send_response(200)
            self.send_header("Content-Type", "image/png" if f.suffix == ".png"
                             else "image/x-icon")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); return
        if u.path in ("/assets/mio_cyber_bg.webp", "/assets/mio_blink.webp",
                      "/assets/mio_smile.webp", "/assets/mio_talk.webp",
                      "/assets/mio_blink_aligned.webp",
                      "/assets/mio_smile_aligned.webp",
                      "/assets/mio_talk_aligned.webp",
                      "/assets/mio_blink_v20.webp",
                      "/assets/mio_smile_v20.webp",
                      "/assets/mio_talk_v20.webp"):
            f = BASE / u.path.rsplit("/", 1)[-1]
            if not f.exists():
                self.send_json({"error": "asset not found"}, 404); return
            b = f.read_bytes(); self.send_response(200)
            self.send_header("Content-Type", "image/webp")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); return
        m_cam = re.match(r"^/assets/camera/([A-Za-z0-9_.-]+\.(?:gif|webm|webp|png))$", u.path)
        if m_cam:
            f = BASE / "camera" / m_cam.group(1)
            if not f.exists():
                self.send_json({"error": "asset not found"}, 404); return
            b = f.read_bytes(); self.send_response(200)
            self.send_header("Content-Type", {
                ".gif": "image/gif", ".webm": "video/webm",
                ".webp": "image/webp", ".png": "image/png"}[f.suffix])
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); return
        if u.path == "/health":
            self.send_json({"ok": True, "app": APP_ID, "port": ACTUAL_PORT, "mock": MOCK, "running": running["id"], "boot_id": BOOT_ID}); return
        if u.path == "/api/anima/status":
            self.send_json(anima_status()); return
        if u.path == "/api/anima/jobs":
            key = parse_qs(u.query).get("key", [""])[0]
            if not hmac.compare_digest(key, KEY):
                self.send_json({"error": "実行キーが違うにゃん"}, 403); return
            with _anima_lock:
                items = sorted(_anima_jobs.values(),
                               key=lambda j: j.get("created") or 0,
                               reverse=True)[:60]
            self.send_json({"jobs": [anima_job_view(j) for j in items]})
            return
        m_an = re.match(r"^/api/anima/jobs/([a-f0-9]{32})(/image)?$", u.path)
        if m_an:
            key = parse_qs(u.query).get("key", [""])[0]
            if not hmac.compare_digest(key, KEY):
                self.send_json({"error": "実行キーが違うにゃん"}, 403); return
            job = _anima_jobs.get(m_an.group(1))
            if not job:
                self.send_json({"error": "画像ジョブが無い"}, 404); return
            if m_an.group(2):
                f = Path(job.get("out_path") or "")
                if job.get("status") != "done" or not f.is_file():
                    self.send_json({"error": "画像がまだ無い"}, 404); return
                data = f.read_bytes(); self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers(); self.wfile.write(data); return
            self.send_json(anima_job_view(job)); return
        if u.path == "/api/status":
            self.send_json(busy_status()); return
        if u.path == "/api/lora-presets":
            key = parse_qs(u.query).get("key", [""])[0]
            if not hmac.compare_digest(key, KEY):
                self.send_json({"error": "実行キーが違うにゃん"}, 403); return
            self.send_json({"files": list_lora_files(),
                            "presets": load_lora_presets()}); return
        if u.path == "/api/model-files":
            self.send_json(model_files_status()); return
        if u.path == "/api/models":
            try:
                models = ollama_models()
            except Exception:
                models = []
            # 無検閲系を上に、既定モデルを先頭に
            def rank(m):
                low = m.lower()
                return (0 if m == OLLAMA_DEFAULT_MODEL else
                        1 if any(k in low for k in
                                 ("uncensored", "abliterated", "dolphin")) else 2, m)
            self.send_json({"models": sorted(models, key=rank),
                            "default": OLLAMA_DEFAULT_MODEL}); return
        if u.path == "/api/projects" or u.path.startswith("/api/projects/"):
            key = parse_qs(u.query).get("key", [""])[0]
            if not hmac.compare_digest(key, KEY):
                self.send_json({"error": "実行キーが違うにゃん"}, 403); return
            if u.path == "/api/projects":
                items = []
                for d in sorted(PROJECTS_DIR.iterdir(), key=lambda x: -x.stat().st_mtime) if PROJECTS_DIR.exists() else []:
                    proj = load_project(d.name) if d.is_dir() else None
                    if proj:
                        items.append({"id": proj["id"], "name": proj.get("name"),
                                      "created": proj.get("created"),
                                      "updated": proj.get("updated"),
                                      "results": len(proj.get("results") or [])})
                self.send_json({"projects": items}); return
            m_p = re.match(r"^/api/projects/([a-f0-9]{32})(?:/(report|assets/([A-Za-z0-9_.-]+)))?$", u.path)
            if not m_p:
                self.send_json({"error": "not found"}, 404); return
            proj = load_project(m_p.group(1))
            if not proj:
                self.send_json({"error": "プロジェクトが無い"}, 404); return
            if m_p.group(2) == "report":
                data = build_project_report(proj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header("Content-Disposition",
                                 f'attachment; filename="tela_project_{proj["id"][:8]}_report.md"')
                self.send_header("Content-Length", str(len(data))); self.end_headers()
                self.wfile.write(data); return
            if m_p.group(3):
                f = _project_dir(proj["id"]) / "assets" / m_p.group(3)
                if not f.exists() or f.parent.name != "assets":
                    self.send_json({"error": "素材が無い"}, 404); return
                data = f.read_bytes(); self.send_response(200)
                self.send_header("Content-Type", {
                    ".png": "image/png", ".jpg": "image/jpeg",
                    ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(f.suffix.lower(), "application/octet-stream"))
                self.send_header("Content-Length", str(len(data))); self.end_headers()
                self.wfile.write(data); return
            self.send_json(proj); return
        m_chain = re.match(r"^/api/chains/([a-f0-9]{32})$", u.path)
        if m_chain:
            key = parse_qs(u.query).get("key", [""])[0]
            if not hmac.compare_digest(key, KEY):
                self.send_json({"error": "実行キーが違う"}, 403); return
            data = chain_status(m_chain.group(1))
            if not data:
                self.send_json({"error": "チェーンが無い"}, 404); return
            self.send_json(data); return
        m_ei = re.match(r"^/api/jobs/([a-f0-9]+)/extend-info$", u.path)
        if m_ei:
            key = parse_qs(u.query).get("key", [""])[0]
            if not hmac.compare_digest(key, KEY):
                self.send_json({"error": "実行キーが違う"}, 403); return
            job = jobs.get(m_ei.group(1))
            if not job or job.get("status") != "done":
                self.send_json({"error": "完了ジョブが無い"}, 404); return
            ch = _chain_of(job)
            if job.get("mode") == "concat" and job.get("concat_segments"):
                last = jobs.get(job["concat_segments"][-1])
                if last:
                    job = {**last, "id": job["id"], "chain_id": job.get("chain_id")}
                    ch = _chain_of(job)
            self.send_json({
                "job_id": job["id"], "mode": job.get("mode"),
                "identity": job.get("mode") == "identity",
                "prompt": job.get("user_prompt") or "",
                "seconds": job.get("seconds"), "seed": job.get("seed"),
                "voice_audio": job.get("voice_audio", True),
                "sfx_audio": job.get("sfx_audio", True),
                "refs": len(job.get("refs") or []),
                "camera": bool(job.get("camera")),
                "chain_id": job.get("chain_id"),
                "chain_segments": len(ch["segments"]) if ch else 1,
                "max_segments": EXTEND_MAX_SEGMENTS}); return
        m_qc = re.match(r"^/api/jobs/([a-f0-9]+)/(qc|qc-frame)$", u.path)
        if m_qc:
            key = parse_qs(u.query).get("key", [""])[0]
            if not hmac.compare_digest(key, KEY):
                self.send_json({"error": "実行キーが違う"}, 403); return
            job = jobs.get(m_qc.group(1))
            f = JOBS_DIR / m_qc.group(1) / "output.mp4"
            if not job or job["status"] != "done" or not f.exists():
                self.send_json({"error": "まだ完成してない"}, 409); return
            if m_qc.group(2) == "qc-frame":
                try:
                    t = float(parse_qs(u.query).get("t", ["0"])[0])
                except Exception:
                    t = 0.0
                if t < 0:
                    dur = float(_qc_probe(f).get("duration") or 0)
                    t = max(0.0, dur - 0.1)
                data = qc_frame_jpeg(f, t)
                if not data:
                    self.send_json({"error": "フレーム取得失敗"}, 500); return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "private, max-age=3600")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers(); self.wfile.write(data); return
            if parse_qs(u.query).get("force", [""])[0] == "1":
                with _qc_lock:
                    _qc_cache.pop(m_qc.group(1), None)
                try:
                    (JOBS_DIR / m_qc.group(1) / "qc.json").unlink()
                except Exception:
                    pass
            data = run_qc(m_qc.group(1))
            if data is None:
                self.send_json({"error": "QC失敗"}, 500); return
            self.send_json(data); return
        m = re.match(r"^/api/jobs/([a-f0-9]+)(/download)?$", u.path)
        if m:
            job = jobs.get(m.group(1))
            if not job: self.send_json({"error": "ジョブが無い"}, 404); return
            if m.group(2):
                key = parse_qs(u.query).get("key", [""])[0]
                if not hmac.compare_digest(key, KEY):
                    self.send_json({"error": "実行キーが違う"}, 403); return
                f = JOBS_DIR / job["id"] / "output.mp4"
                if not f.exists():
                    f = JOBS_DIR / job["id"] / "output.png"
                if job["status"] != "done" or not f.exists():
                    self.send_json({"error": "まだ完成してない"}, 409); return
                data = f.read_bytes(); self.send_response(200)
                self.send_header("Content-Type",
                                 "image/png" if f.suffix == ".png" else "video/mp4")
                self.send_header("Content-Disposition",
                                 f'attachment; filename="tela_{job["id"][:8]}{f.suffix}"')
                self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data); return
            out = {k: job.get(k) for k in
                ("id","status","stage","percent","error","elapsed","size_bytes","log",
                 "seconds","size","created","mode","out_ext","save_dir","saved_path",
                 "seed","voice_audio","sfx_audio","qc_feedback",
                 "extend_from","chain_id","chain_index","seam_qc",
                 "concat_segments","extend_info","identity_chain","external_source")}
            out["prompt"] = (job.get("prompt") or "")[:120]
            out.setdefault("estimate", estimate_seconds(job) if job.get("frames") else None)
            out.setdefault("overtime", False)
            with lock:
                out["position"] = (queue_ids.index(job["id"]) + 1
                                   if job["id"] in queue_ids else None)
                out["queue_count"] = len(queue_ids)
            if job["status"] == "running" and job.get("started") and job.get("mode") != "upscale":
                pct, el, est, overtime = progress_view(job)
                out["percent"] = pct; out["elapsed"] = el
                out["estimate"] = est; out["overtime"] = overtime
                if overtime:
                    out["stage"] = "仕上げ中（デコード/保存）"
                elif out["stage"] in ("開始待ち", None):
                    out["stage"] = ("プロンプト解析中" if out["percent"] < 15 else
                                    "モデル読込中" if out["percent"] < 40 else
                                    "生成中" if out["percent"] < 88 else "デコード中")
            self.send_json(out); return
        self.send_json({"error": "not found"}, 404)
    def do_DELETE(self):
        u = urlparse(self.path)
        m_p = re.match(r"^/api/projects/([a-f0-9]{32})$", u.path)
        if m_p:
            key = parse_qs(u.query).get("key", [""])[0]
            if not hmac.compare_digest(key, KEY):
                self.send_json({"error": "実行キーが違うにゃん"}, 403); return
            d = _project_dir(m_p.group(1))
            if not d or not d.exists():
                self.send_json({"error": "プロジェクトが無い"}, 404); return
            shutil.rmtree(d, ignore_errors=True)
            self.send_json({"id": m_p.group(1), "deleted": True}); return
        m_seg = re.match(r"^/api/chains/([a-f0-9]{32})/segments/([a-f0-9]+)$", u.path)
        if m_seg:
            key = parse_qs(u.query).get("key", [""])[0]
            if not hmac.compare_digest(key, KEY):
                self.send_json({"error": "実行キーが違うにゃん"}, 403); return
            with _chain_lock:
                chain = chains.get(m_seg.group(1))
                if not chain or m_seg.group(2) not in chain["segments"]:
                    self.send_json({"error": "区間が無い"}, 404); return
                if len(chain["segments"]) <= 1:
                    self.send_json({"error": "最後の1区間は外せないにゃん"}, 400); return
                chain["segments"].remove(m_seg.group(2))
                for i, sid in enumerate(chain["segments"]):
                    j = jobs.get(sid)
                    if j:
                        j["chain_index"] = i; _save_meta(j)
            self.send_json(chain_status(m_seg.group(1))); return
        m = re.match(r"^/api/jobs/([a-f0-9]+)$", u.path)
        if not m:
            self.send_json({"error": "not found"}, 404); return
        key = parse_qs(u.query).get("key", [""])[0]
        if not hmac.compare_digest(key, KEY):
            self.send_json({"error": "実行キーが違うにゃん"}, 403); return
        job = jobs.get(m.group(1))
        if not job:
            self.send_json({"error": "ジョブが無い"}, 404); return
        # 待ち・生成中・完了・エラーのどれでも削除できる。
        # 生成中はプロセスを止め、一覧表示からも完全に消す。
        was = job.get("status")
        with queue_cond:
            if job["id"] in queue_ids:
                queue_ids.remove(job["id"])
            job["cancel_requested"] = True
            job["status"] = "cancelled"; job["stage"] = "削除"
            deleted_jobs.add(job["id"])
            jobs.pop(job["id"], None)
            queue_cond.notify_all()
        _kill_proc_tree(running_procs.pop(job["id"], None))
        if was != "running":
            shutil.rmtree(JOBS_DIR / job["id"], ignore_errors=True)
        # 生成中はrun_jobのfinallyがフォルダを片付ける
        _status_cache["at"] = 0
        self.send_json({"id": job["id"], "status": "deleted",
                        "deleted": True, "was_status": was})
    def parse_multipart(self):
        ctype = self.headers.get("Content-Type", "")
        m = re.search(r"boundary=(.+)$", ctype)
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length else b""
        fields, files = {}, {}
        if not m: return fields, files
        boundary = b"--" + m.group(1).strip().strip('"').encode()
        for part in body.split(boundary):
            part = part.strip(b"\r\n")
            if not part or part == b"--": continue
            if part.endswith(b"--"): part = part[:-2].rstrip(b"\r\n")
            head, _, data = part.partition(b"\r\n\r\n")
            if not _: continue
            if data.endswith(b"\r\n"): data = data[:-2]
            name_m = re.search(rb'name="([^"]+)"', head)
            if not name_m: continue
            name = name_m.group(1).decode()
            file_m = re.search(rb'filename="([^"]*)"', head)
            if file_m:
                files.setdefault(name, []).append(
                    {"filename": file_m.group(1).decode("utf-8","replace"), "data": data})
            else:
                fields[name] = data.decode("utf-8", "replace")
        return fields, files
    def do_POST(self):
        _p = urlparse(self.path).path
        if _p in ("/api/model-files/download", "/api/model-files/cancel"):
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                body = {}
            if not hmac.compare_digest(str(body.get("key", "")), KEY):
                self.send_json({"error": "実行キーが違うにゃん"}, 403); return
            if _p.endswith("/cancel"):
                with _dl_lock:
                    _dl["cancel"] = True
                self.send_json({"ok": True}); return
            started = start_model_download()
            self.send_json({"ok": True, "started": started,
                            **model_files_status()}); return
        path = urlparse(self.path).path
        if path in ("/api/anima/expand", "/api/anima/generate", "/api/anima/merge",
                    "/api/anima/download", "/api/anima/setup"):
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self.send_json({"error": "JSONが壊れてるにゃん"}, 400); return
            if not hmac.compare_digest(str(body.get("key", "")), KEY):
                self.send_json({"error": "実行キーが違うにゃん"}, 403); return
            if path == "/api/anima/download":
                if body.get("consent") is not True:
                    self.send_json({"error": "ライセンスへの同意チェックが要るにゃん。"
                                    "Animaモデルは非商用ライセンス、生成画像は商用利用可。"
                                    "公式 https://huggingface.co/circlestone-labs/Anima"},
                                   400); return
                started = start_anima_download()
                self.send_json({"ok": True, "started": started,
                                "download": anima_download_status()}); return
            if path == "/api/anima/setup":
                if body.get("consent") is not True:
                    self.send_json({"error": "ライセンスへの同意チェックが要るにゃん。"
                                    "ComfyUIはGPLv3（公式 https://github.com/Comfy-Org/ComfyUI ）、"
                                    "Animaモデルは非商用ライセンス・生成画像は商用利用可"
                                    "（公式 https://huggingface.co/circlestone-labs/Anima ）"},
                                   400); return
                started = start_anima_setup()
                self.send_json({"ok": True, "started": started,
                                "setup": anima_setup_status()}); return
            if path == "/api/anima/merge":
                try:
                    dest = anima_make_merged()
                except Exception as e:
                    self.send_json({"error": str(e)}, 502); return
                self.send_json({"ok": True, "path": dest}); return
            if path == "/api/anima/expand":
                idea = str(body.get("idea", "")).strip()
                if not idea or len(idea) > 4000:
                    self.send_json({"error": "日本語の説明を4000字以内で入れてにゃん"}, 400); return
                safety = body.get("safety") if body.get("safety") in \
                    ("safe", "sensitive", "nsfw", "explicit") else "safe"
                model = str(body.get("model") or OLLAMA_DEFAULT_MODEL)
                try:
                    prompt, elapsed = anima_expand(idea, safety, model)
                except Exception as e:
                    self.send_json({"error": str(e)}, 502); return
                self.send_json({"prompt": prompt, "model": model,
                                "elapsed": elapsed, "safety": safety}); return
            # /api/anima/generate
            prompt = str(body.get("prompt", "")).strip()
            if not prompt or len(prompt) > 4000:
                self.send_json({"error": "プロンプトを4000字以内で入れてにゃん"}, 400); return
            model_kind = body.get("model") if body.get("model") in \
                ("turbo", "aesthetic", "mid", "animagine") else "turbo"
            if model_kind == "animagine":
                ck_ok = any((Path(d) / "checkpoints" / ANIMAGINE_FILE).is_file()
                            for d in anima_models_dirs())
                missing = [] if ck_ok else \
                    [f"checkpoints/{ANIMAGINE_FILE}"]
            else:
                need = ["clip", "vae"] + (["turbo", "aesthetic"]
                                          if model_kind == "mid"
                                          and not anima_file_path("merged")
                                          else [model_kind if model_kind != "mid"
                                                else "merged"])
                missing = [f"{ANIMA_FILES[k][0]}/{ANIMA_FILES[k][1]}"
                           for k in need if not anima_file_path(k)]
            if missing and not MOCK:
                self.send_json({"error": "モデル未配置にゃん: " +
                                ", ".join(missing) +
                                " をComfyUI models配下へ置いてにゃん（入手先 "
                                "https://huggingface.co/circlestone-labs/Anima ）"},
                               400); return
            def _num(v, lo, hi, default):
                try:
                    return max(lo, min(hi, type(default)(v)))
                except (TypeError, ValueError):
                    return default
            dsteps, dcfg = ANIMA_PRESETS[model_kind]
            seed = _num(body.get("seed"), -1, 2**31 - 1, -1)
            if seed < 0:
                seed = secrets.randbelow(2**31)
            try:
                save_dir = validate_save_dir(body.get("save_dir", ""))
            except ValueError as e:
                self.send_json({"error": str(e)}, 400); return
            params = {"model": model_kind, "prompt": prompt,
                      "negative": str(body.get("negative", ""))[:2000],
                      "width": _num(body.get("width"), 256, 2048, 1216) // 8 * 8,
                      "height": _num(body.get("height"), 256, 2048, 832) // 8 * 8,
                      "steps": _num(body.get("steps"), 1, 60, dsteps),
                      "cfg": _num(body.get("cfg"), 0.0, 12.0, dcfg),
                      "seed": seed,
                      "denoise": _num(body.get("denoise"), 0.3, 0.9, 0.55),
                      "ref_path": None,
                      "loras": clean_lora_entries(body.get("loras"))}
            ref_raw = str(body.get("ref_image", "") or "")
            if ref_raw:
                import base64 as _b64
                if "," in ref_raw and ref_raw.startswith("data:"):
                    ref_raw = ref_raw.split(",", 1)[1]
                if len(ref_raw) > 28_000_000:
                    self.send_json({"error": "参照画像が大きすぎるにゃん（約20MBまで）"}, 400); return
                try:
                    ref_bytes = _b64.b64decode(ref_raw, validate=True)
                except Exception:
                    self.send_json({"error": "参照画像の形式が読めないにゃん"}, 400); return
                if not (ref_bytes[:8] == b"\x89PNG\r\n\x1a\n"
                        or ref_bytes[:3] == b"\xff\xd8\xff"
                        or ref_bytes[:4] == b"RIFF"):
                    self.send_json({"error": "参照画像はPNG/JPEG/WebPにしてにゃん"}, 400); return
                ref_file = ANIMA_DIR / f"ref_{uuid.uuid4().hex}.png"
                ref_file.write_bytes(ref_bytes)
                params["ref_path"] = str(ref_file)
            job = {"id": uuid.uuid4().hex, "status": "queued",
                   "params": params, "save_dir": save_dir, "log": [],
                   "error": None, "elapsed": None, "saved_path": None,
                   "created": time.time(), "stage": "待機中"}
            with _anima_queue_cond:
                if len(_anima_queue_ids) >= MAX_QUEUE:
                    self.send_json({"error": f"画像キューがいっぱいだにゃん（最大{MAX_QUEUE}件待ち）"}, 429); return
                _anima_jobs[job["id"]] = job
                _anima_queue_ids.append(job["id"])
                pos = len(_anima_queue_ids) + (1 if _anima_running["id"] else 0)
                _anima_queue_cond.notify_all()
            self.send_json({"ok": True, "id": job["id"], "params": params,
                            "queue_position": pos})
            return
        if path == "/api/lora-presets":
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self.send_json({"error": "JSONが壊れてるにゃん"}, 400); return
            if not hmac.compare_digest(str(body.get("key", "")), KEY):
                self.send_json({"error": "実行キーが違うにゃん"}, 403); return
            name = str(body.get("name") or "").strip()[:80]
            if not name:
                self.send_json({"error": "プリセット名が要るにゃん"}, 400); return
            with _lora_lock:
                presets = load_lora_presets()
                if body.get("action") == "delete":
                    presets.pop(name, None)
                else:
                    presets[name] = clean_lora_entries(body.get("loras"))
                save_lora_presets(presets)
            self.send_json({"ok": True, "presets": presets}); return
        if path == "/api/list-dirs":
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self.send_json({"error": "JSONが壊れてるにゃん"}, 400); return
            if not hmac.compare_digest(str(body.get("key", "")), KEY):
                self.send_json({"error": "実行キーが違うにゃん"}, 403); return
            raw = str(body.get("path", "") or "").strip().strip('"')
            try:
                if not raw:
                    if os.name == "nt":
                        dirs = [{"name": f"{c}:\\", "path": f"{c}:\\"}
                                for c in "CDEFGHIJKLMNOPQRSTUVWXYZAB"
                                if Path(f"{c}:\\").exists()]
                    else:
                        dirs = [{"name": str(BASE), "path": str(BASE)},
                                {"name": "/tmp", "path": "/tmp"}]
                    self.send_json({"path": "", "parent": None, "dirs": dirs}); return
                if os.name == "nt":
                    raw = validate_save_dir(raw) or raw
                    if re.match(r"^[A-Za-z]:$", raw):
                        raw += "\\"
                p = Path(raw)
                if not p.is_absolute() or not p.is_dir():
                    raise ValueError("フォルダを開けないにゃん")
                entries = []
                for child in p.iterdir():
                    try:
                        if child.is_dir():
                            entries.append({"name": child.name,
                                            "path": str(child)})
                    except OSError:
                        continue
                entries.sort(key=lambda d: d["name"].casefold())
                parent = str(p.parent) if str(p.parent) != str(p) else None
                self.send_json({"path": str(p), "parent": parent,
                                "dirs": entries[:500]})
            except PermissionError:
                self.send_json({"error": "フォルダを開けないにゃん"}, 403)
            except (ValueError, OSError) as e:
                self.send_json({"error": str(e) or "フォルダを開けないにゃん"}, 400)
            return
        if path == "/api/expand":
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self.send_json({"error": "JSONが壊れてるにゃん"}, 400); return
            if not hmac.compare_digest(str(body.get("key", "")), KEY):
                self.send_json({"error": "実行キーが違うにゃん"}, 403); return
            idea = str(body.get("idea", "")).strip()
            if not idea:
                self.send_json({"error": "日本語の指示が要るにゃん"}, 400); return
            if len(idea) > 4000:
                self.send_json({"error": "指示は4000字までだにゃん"}, 400); return
            try:
                seconds = max(1.0, min(30.0, float(body.get("seconds") or 5.2)))
            except (TypeError, ValueError):
                seconds = 5.2
            size = body.get("size") if body.get("size") in \
                ("1024x576", "1280x704", "768x768", "576x1024") else "1024x576"
            model = str(body.get("model") or OLLAMA_DEFAULT_MODEL)
            dialogue = _clean_dialogue(body.get("dialogue"))
            with lock: expanding["count"] += 1
            _status_cache["at"] = 0
            try:
                prompt, elapsed = expand_prompt(
                    idea, seconds, size, model,
                    bool(body.get("has_first")), bool(body.get("has_last")),
                    max(0, min(8, int(body.get("ref_count") or 0))),
                    bool(body.get("voice_audio", True)) or bool(dialogue),
                    bool(body.get("sfx_audio", True)),
                    parse_camera(body.get("camera")) if body.get("camera_enabled", True) else {},
                    dialogue=dialogue)
            except Exception as e:
                self.send_json({"error": str(e)}, 502); return
            finally:
                with lock: expanding["count"] = max(0, expanding["count"] - 1)
                _status_cache["at"] = 0
            self.send_json({"prompt": prompt, "model": model, "elapsed": elapsed,
                            "dialogue": dialogue,
                            "voice_audio": bool(body.get("voice_audio", True)) or bool(dialogue)})
            return
        if path == "/api/storyboard-prompt":
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self.send_json({"error": "JSONが壊れてるにゃん"}, 400); return
            if not hmac.compare_digest(str(body.get("key", "")), KEY):
                self.send_json({"error": "実行キーが違うにゃん"}, 403); return
            cuts = _clean_cuts(body.get("cuts"))
            if not cuts:
                self.send_json({"error": "絵コンテの説明を1カット以上入れてにゃん"}, 400); return
            try:
                seconds = max(1.0, min(30.0, float(body.get("seconds") or 5.2)))
            except (TypeError, ValueError):
                seconds = 5.2
            size = body.get("size") if body.get("size") in \
                ("1024x576", "1280x704", "768x768", "576x1024") else "1024x576"
            camera = parse_camera(body.get("camera")) if body.get("camera_enabled", True) else {}
            model = str(body.get("model") or OLLAMA_DEFAULT_MODEL)
            dialogue = _clean_dialogue(body.get("dialogue"))
            cut_dlg = cut_dialogue_lines(cuts, seconds)
            speaker_map = dialogue_speaker_map(dialogue + cut_dlg)
            voice_audio = bool(body.get("voice_audio", True)) or bool(dialogue or cut_dlg)
            sfx_audio = bool(body.get("sfx_audio", True))
            prompt, note, elapsed = None, "", 0
            if body.get("use_ollama", True) and not MOCK:
                ranges = storyboard_ranges(cuts, seconds)
                # セリフ本文は Ollama へ渡さない（改変禁止）。話す演出だけ伝える。
                idea = "\n".join(
                    f"Cut {i} ({a:g}-{b:g}s): {c['desc']}"
                    + (" / the speaker speaks one short Japanese line in this "
                       "cut (exact line inserted later; keep face and mouth "
                       "clearly visible, do not write the words)"
                       if c.get("line") else "")
                    for i, (c, (a, b)) in enumerate(zip(cuts, ranges), 1))
                with lock: expanding["count"] += 1
                _status_cache["at"] = 0
                try:
                    expanded, elapsed = expand_prompt(
                        idea, seconds, size, model,
                        bool(body.get("has_first")), bool(body.get("has_last")),
                        max(0, min(8, int(body.get("ref_count") or 0))),
                        voice_audio, sfx_audio, camera,
                        dialogue=dialogue, cut_dialogue=cut_dlg,
                        speaker_map=speaker_map)
                    # 絵コンテ区間＋各カットセリフは確定ブロックとして必ず残す
                    prompt = (expanded.rstrip() + "\n\n" +
                              storyboard_block(cuts, seconds, speaker_map))
                    note = f"Ollama変換（{model}）+絵コンテ確定ブロック"
                except Exception as e:
                    note = f"Ollama変換に失敗したため、説明文から直接プロンプトへ変換しました: {e}"
                finally:
                    with lock: expanding["count"] = max(0, expanding["count"] - 1)
                    _status_cache["at"] = 0
            if not prompt:
                prompt = storyboard_prompt(cuts, seconds, camera,
                                           dialogue=dialogue, sfx_audio=sfx_audio)
                note = note or "説明文・時間区間・シネマ指定からプロンプトへ変換"
            self.send_json({"prompt": prompt, "model": model,
                            "elapsed": elapsed, "note": note,
                            "dialogue": dialogue, "voice_audio": voice_audio,
                            "ranges": storyboard_ranges(cuts, seconds)})
            return
        if path == "/api/projects":
            fields, files = self.parse_multipart()
            if not hmac.compare_digest(fields.get("key", ""), KEY):
                self.send_json({"error": "実行キーが違うにゃん"}, 403); return
            try:
                state = json.loads(fields.get("project") or "{}")
            except Exception:
                self.send_json({"error": "プロジェクトJSONが壊れてるにゃん"}, 400); return
            if not isinstance(state, dict):
                self.send_json({"error": "プロジェクトJSONが壊れてるにゃん"}, 400); return
            pid = state.get("id") if _project_dir(state.get("id")) and load_project(state.get("id")) else uuid.uuid4().hex
            old = load_project(pid) or {}
            proj = {"id": pid,
                    "name": str(state.get("name") or "無題プロジェクト")[:120],
                    "created": old.get("created") or time.time(),
                    "state": {k: state.get(k) for k in
                              ("mode", "idea", "prompt", "size", "seconds", "seed",
                               "voice_audio", "sfx_audio", "cinema_mode", "camera",
                               "ollama_model", "save_dir", "storyboard",
                               "dialogue", "gpu_device", "extend")},
                    "assets": {}, "asset_meta": {},
                    "results": old.get("results") or []}
            # 絵コンテ cuts を正規化して state へ戻す
            sb = proj["state"].get("storyboard") or {}
            cuts = _clean_cuts(sb.get("cuts"))
            proj["state"]["storyboard"] = {"enabled": bool(sb.get("enabled")),
                                           "cuts": cuts}
            proj["state"]["dialogue"] = _clean_dialogue(
                proj["state"].get("dialogue"))
            if proj["state"]["dialogue"] or any(c.get("line") for c in cuts):
                proj["state"]["voice_audio"] = True
            d = _project_dir(pid); adir = d / "assets"
            adir.mkdir(parents=True, exist_ok=True)
            def save_asset(field, stem):
                lst = files.get(field) or []
                f = lst[0] if lst and lst[0].get("filename") else None
                if not f:
                    return None
                if not f["data"] or len(f["data"]) > 30 * 1024 * 1024:
                    raise ValueError("画像は1枚30MBまで")
                ext = Path(f["filename"]).suffix.lower()
                if ext not in (".png", ".jpg", ".jpeg", ".webp"):
                    ext = ".png"
                name = stem + ext
                (adir / name).write_bytes(f["data"])
                proj["asset_meta"][name] = {"bytes": len(f["data"]),
                                            "sha256": _sha256(f["data"])}
                return name
            try:
                proj["assets"]["in_frame"] = save_asset("asset_in", "in_frame")
                proj["assets"]["out_frame"] = save_asset("asset_out", "out_frame")
                proj["assets"]["refs"] = [n for n in
                    (save_asset(f"asset_ref_{i}", f"ref_{i:02d}") for i in range(1, 9)) if n]
                sb_names = []
                for i, c in enumerate(cuts, 1):
                    name = save_asset(f"asset_sb_{i}", f"storyboard_{i:02d}")
                    sb_names.append(name)
                    c["image"] = name
                    c["has_image"] = bool(name)
                proj["assets"]["storyboard"] = sb_names
            except ValueError as e:
                self.send_json({"error": str(e)}, 400); return
            save_project_files(proj)
            self.send_json({"id": pid, "name": proj["name"],
                            "report_url": f"/api/projects/{pid}/report"})
            return
        if path == "/api/extend-source":
            fields, files = self.parse_multipart()
            if not hmac.compare_digest(fields.get("key", ""), KEY):
                self.send_json({"error": "実行キーが違うにゃん"}, 403); return
            data, err = register_external_source(fields, files)
            if err:
                self.send_json({"error": err[1]}, err[0]); return
            self.send_json(data); return
        m_ext = re.match(r"^/api/jobs/([a-f0-9]+)/extend$", path)
        m_retake = re.match(r"^/api/chains/([a-f0-9]{32})/segments/([a-f0-9]+)/retake$", path)
        m_concat = re.match(r"^/api/chains/([a-f0-9]{32})/concat$", path)
        if m_ext or m_retake or m_concat:
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self.send_json({"error": "JSONが壊れてるにゃん"}, 400); return
            if not hmac.compare_digest(str(body.get("key", "")), KEY):
                self.send_json({"error": "実行キーが違うにゃん"}, 403); return
            if m_ext:
                data, err = create_extend(m_ext.group(1), body)
            elif m_retake:
                data, err = retake_segment(m_retake.group(1), m_retake.group(2), body)
            else:
                chain = chains.get(m_concat.group(1))
                if not chain or len(chain["segments"]) < 2:
                    data, err = None, (400, "結合には2区間以上要るにゃん")
                else:
                    src = jobs.get(chain["segments"][-1])
                    job = _concat_job(chain, chain["segments"], src)
                    if _enqueue_new([job]) is None:
                        shutil.rmtree(JOBS_DIR / job["id"], ignore_errors=True)
                        data, err = None, (429, "キューがいっぱいだにゃん")
                    else:
                        data, err = {"chain_id": chain["id"],
                                     "concat_job_id": job["id"]}, None
            if err:
                self.send_json({"error": err[1]}, err[0]); return
            self.send_json(data); return
        m_qcregen = re.match(r"^/api/jobs/([a-f0-9]+)/qc-regenerate$", path)
        if m_qcregen:
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self.send_json({"error": "JSONが壊れてるにゃん"}, 400); return
            if not hmac.compare_digest(str(body.get("key", "")), KEY):
                self.send_json({"error": "実行キーが違うにゃん"}, 403); return
            src_id = m_qcregen.group(1)
            src = jobs.get(src_id)
            if not src or src.get("status") != "done":
                self.send_json({"error": "再生成元の完了ジョブが無い"}, 400); return
            if src.get("mode") == "upscale":
                self.send_json({"error": "アップスケールジョブはQC再生成できないにゃん"}, 400); return
            qc = run_qc(src_id)
            if not qc:
                self.send_json({"error": "QC結果が取れないにゃん"}, 500); return
            block, fixes, kinds = qc_feedback_block(qc, src)
            base_prompt = qc_soften_prompt(strip_qc_feedback(src.get("prompt") or ""), kinds)  # v58
            prompt = base_prompt + ("\n\n" + block if block else "")
            seed_mode = str(body.get("seed_mode") or "same")  # v55: 人物/カメラ維持のため既定は同じシード
            try:
                seed = int(body.get("seed")) if body.get("seed") not in (None, "") else None
            except (TypeError, ValueError):
                seed = None
            if seed is None:
                seed = (src.get("seed") or 42) if seed_mode == "same" \
                    else secrets.randbelow(1000000)
            jid = uuid.uuid4().hex
            job = {k: src.get(k) for k in
                   ("size", "frames", "seconds", "first_frame", "last_frame",
                    "refs", "mode", "guide_video", "char_descs", "keep_audio",
                    "voice_audio", "sfx_audio", "camera",
                    "save_dir", "project_id", "user_prompt", "idea",
                    "storyboard", "dialogue", "ollama_model", "gpu_device",
                    "loras", "lora_preset")}
            job.update({"id": jid, "status": "queued", "stage": "開始待ち",
                        "percent": 2, "error": None, "elapsed": None,
                        "size_bytes": None, "log": [], "prompt": prompt,
                        "seed": seed, "created": time.time(), "images": [],
                        "out_ext": None, "saved_path": None,
                        "qc_feedback": {"from_job": src_id,
                                        "score": qc.get("score"),
                                        "grade": qc.get("grade"),
                                        "kinds": kinds, "fixes": fixes,
                                        "seed_from": src.get("seed"),
                                        "seed_mode": seed_mode}})
            # 入力素材を元ジョブフォルダからコピーして引き継ぐ
            src_dir = JOBS_DIR / src_id
            jdir = JOBS_DIR / jid; jdir.mkdir(parents=True, exist_ok=True)
            for name in [job.get("first_frame"), job.get("last_frame"),
                         job.get("guide_video")] + list(job.get("refs") or []):
                if name and (src_dir / name).exists():
                    shutil.copy2(src_dir / name, jdir / name)
            # v55実測: 元動画アンカー(first_frame/ref)は背景黒化を招いたため使わない。
            # 人物/カメラ維持は同じシード既定+最小修正指示で行う。
            _save_meta(job)
            with queue_cond:
                if len(queue_ids) >= MAX_QUEUE:
                    job["status"] = "cancelled"; _save_meta(job)
                    self.send_json(
                        {"error": f"キューがいっぱいだにゃん（最大{MAX_QUEUE}件待ち）。少し待ってにゃん"},
                        429); return
                jobs[jid] = job
                queue_ids.append(jid)
                update_project_result(job)
                position = len(queue_ids)
                ahead = position - 1 + (1 if running["id"] else 0)
                queue_cond.notify_all()
            _status_cache["at"] = 0
            self.send_json({"id": jid, "status": "queued",
                            "position": position, "ahead": ahead,
                            "fixes": fixes, "kinds": kinds, "seed": seed,
                            "from_job": src_id, "score": qc.get("score")})
            return
        if path != "/api/jobs":
            self.send_json({"error": "not found"}, 404); return
        fields, files = self.parse_multipart()
        class F:
            def getfirst(self, n, d=""): return fields.get(n, d)
            def __contains__(self, n): return n in files
            def __getitem__(self, n): return files[n]
        form = F()
        key = form.getfirst("key", "")
        if not hmac.compare_digest(key, KEY):
            self.send_json({"error": "実行キーが違うにゃん"}, 403); return
        prompt = (form.getfirst("prompt", "") or "").strip()
        _mode_pre = form.getfirst("mode", "normal")
        try:
            save_dir = validate_save_dir(form.getfirst("save_dir", ""))
        except ValueError as e:
            self.send_json({"error": str(e)}, 400); return
        if _mode_pre == "upscale":
            scale = form.getfirst("upscale_scale", "2")
            if scale not in ("2", "3", "4", "fhd"): scale = "2"
            jid = uuid.uuid4().hex
            jdir = JOBS_DIR / jid; jdir.mkdir(parents=True, exist_ok=True)
            src_name = None
            from_id = (form.getfirst("upscale_from", "") or "").strip()
            up_file = (files.get("upscale_file") or [None])[0]
            if from_id and re.fullmatch(r"[a-f0-9]+", from_id):
                src_job = jobs.get(from_id)
                cand = JOBS_DIR / from_id / "output.mp4"
                if not cand.exists():
                    cand = JOBS_DIR / from_id / "output.png"
                if not src_job or src_job.get("status") != "done" or not cand.exists():
                    self.send_json({"error": "アップスケール元の完了ジョブが無い"}, 400); return
                src_name = "upscale_src" + cand.suffix
                shutil.copy2(cand, jdir / src_name)
            elif up_file and up_file.get("filename"):
                ext = Path(up_file["filename"]).suffix.lower()
                if ext not in (".mp4", ".mov", ".mkv", ".webm",
                               ".png", ".jpg", ".jpeg", ".webp"):
                    self.send_json({"error": "アップスケールは動画か画像ファイルだにゃん"}, 400); return
                if not up_file["data"] or len(up_file["data"]) > 200 * 1024 * 1024:
                    self.send_json({"error": "ファイルは200MBまで"}, 400); return
                src_name = "upscale_src" + ext
                (jdir / src_name).write_bytes(up_file["data"])
            else:
                self.send_json({"error": "アップスケールする動画／画像を選んでにゃん"}, 400); return
            label = "FHD上限" if scale == "fhd" else scale + "x"
            job = {"id": jid, "status": "queued", "stage": "開始待ち",
                   "percent": 2, "error": None, "elapsed": None,
                   "size_bytes": None, "log": [],
                   "prompt": f"アップスケール {label}（Real-CUGAN）",
                   "size": label, "frames": 0, "seed": 0, "seconds": None,
                   "created": time.time(), "first_frame": None,
                   "last_frame": None, "refs": [], "images": [],
                   "mode": "upscale", "guide_video": None,
                   "char_descs": [], "keep_audio": True,
                   "voice_audio": True, "sfx_audio": True, "camera": {},
                   "save_dir": save_dir, "upscale_scale": scale,
                   "upscale_src": src_name, "out_ext": None,
                   "gpu_device": clean_gpu_device(form.getfirst("gpu_device", "")),
                   "saved_path": None}
            _save_meta(job)
            with queue_cond:
                if len(queue_ids) >= MAX_QUEUE:
                    job["status"] = "cancelled"; _save_meta(job)
                    self.send_json(
                        {"error": f"キューがいっぱいだにゃん（最大{MAX_QUEUE}件待ち）。少し待ってにゃん"},
                        429); return
                jobs[jid] = job
                queue_ids.append(jid)
                position = len(queue_ids)
                ahead = position - 1 + (1 if running["id"] else 0)
                queue_cond.notify_all()
            _status_cache["at"] = 0
            self.send_json({"id": jid, "status": "queued",
                            "position": position, "ahead": ahead})
            return
        if not prompt and _mode_pre != "v2v":
            self.send_json({"error": "プロンプトが要るにゃん"}, 400); return
        def one(name):
            lst = files.get(name) or []
            return lst[0] if lst and lst[0].get("filename") else None
        first, last = one("image"), one("last_frame")
        refs = [f for f in (files.get("refs") or []) if f.get("filename")][:8]
        mode = form.getfirst("mode", "normal")
        if mode not in ("normal", "identity", "v2v"): mode = "normal"
        guide = one("guide_video")
        if mode == "v2v" and not guide:
            self.send_json({"error": "V2Vは1番目に動き元の動画が要るにゃん"}, 400); return
        if mode == "v2v" and not refs:
            self.send_json({"error": "V2Vは2番目以降にキャラ画像が1枚以上要るにゃん"}, 400); return
        char_descs = [form.getfirst(f"char_desc_{i}", "") for i in range(1, len(refs) + 1)]
        keep_audio = form.getfirst("keep_audio", "1") != "0"
        voice_audio = form.getfirst("voice_audio", "1") != "0"
        sfx_audio = form.getfirst("sfx_audio", "1") != "0"
        smooth_derope = form.getfirst("smooth_derope", "0") == "1"
        project_id = form.getfirst("project_id", "") or None
        if project_id and not load_project(project_id):
            project_id = None
        storyboard = {"enabled": form.getfirst("storyboard_enabled", "0") == "1",
                      "cuts": _clean_cuts(form.getfirst("storyboard", ""))}
        dialogue = _clean_dialogue(form.getfirst("dialogue", ""))
        if dialogue or any(c.get("line") for c in storyboard["cuts"]):
            voice_audio = True  # セリフがあれば音声は自動ON
            if mode == "v2v":
                keep_audio = False  # 新規セリフ生成と元音声保持は両立しない
        camera = parse_camera(form.getfirst("camera", "")) if form.getfirst("camera_enabled", "1") != "0" else {}
        # v62: 詳細設定OFF時はLoRA指定を無視し通常生成と完全同一にする
        job_loras = (clean_lora_entries(form.getfirst("loras", ""))
                     if form.getfirst("advanced_enabled", "0") == "1" else [])
        job_lora_preset = (form.getfirst("lora_preset", "")[:80]
                           if job_loras else "")
        images, first_name, last_name, ref_names = [], None, None, []
        def add(f, stem):
            data = f["data"]
            if not data or len(data) > 30 * 1024 * 1024:
                raise ValueError("画像は1枚30MBまで")
            ext = Path(f["filename"]).suffix.lower()
            if ext not in (".png", ".jpg", ".jpeg", ".webp"): ext = ".png"
            name = stem + ext; images.append((name, data)); return name
        guide_name = None
        try:
            if guide:
                if not guide["data"] or len(guide["data"]) > 200 * 1024 * 1024:
                    raise ValueError("動画は200MBまで")
                ext = Path(guide["filename"]).suffix.lower()
                if ext not in (".mp4", ".mov", ".mkv", ".webm"): ext = ".mp4"
                guide_name = "guide" + ext; images.append((guide_name, guide["data"]))
            if first: first_name = add(first, "first_frame")
            if last: last_name = add(last, "last_frame")
            for i, f in enumerate(refs, 1):
                ref_names.append(add(f, f"ref_{i:02d}"))
        except ValueError as e:
            self.send_json({"error": str(e)}, 400); return
        size = form.getfirst("size", "1024x576")
        if size not in ("1024x576", "1280x704", "768x768", "576x1024"): size = "1024x576"
        # 秒数自由指定（優先）。無ければ旧frames指定。24fps、1〜30秒。
        try:
            seconds = float(form.getfirst("seconds", "") or 0)
        except ValueError:
            seconds = 0
        if seconds > 0:
            seconds = max(1.0, min(30.0, seconds))
            frames = int(round(seconds * 24))
        else:
            frames = int(form.getfirst("frames", "124") or 124)
            frames = max(24, min(720, frames))
            seconds = frames / 24
        seed = int(form.getfirst("seed", "42") or 42)
        jid = uuid.uuid4().hex
        job = {"id": jid, "status": "queued", "stage": "開始待ち", "percent": 2,
               "error": None, "elapsed": None, "size_bytes": None, "log": [],
               "prompt": prompt, "size": size, "frames": frames, "seed": seed,
               "seconds": round(seconds, 2), "created": time.time(),
               "first_frame": first_name, "last_frame": last_name,
               "refs": ref_names, "images": [],
               "mode": mode, "guide_video": guide_name,
               "char_descs": char_descs, "keep_audio": keep_audio,
               "voice_audio": voice_audio, "sfx_audio": sfx_audio,
               "smooth_derope": smooth_derope,
               "camera": camera,
               "save_dir": save_dir, "out_ext": None, "saved_path": None,
               "project_id": project_id, "user_prompt": prompt,
               "idea": form.getfirst("idea", "")[:4000],
               "storyboard": storyboard, "dialogue": dialogue,
               "ollama_model": form.getfirst("ollama_model", ""),
               "identity_chain": form.getfirst("identity_chain", "0") == "1",
               "loras": job_loras, "lora_preset": job_lora_preset,
               "gpu_device": clean_gpu_device(form.getfirst("gpu_device", ""))}
        if mode == "identity":
            job["prompt"] = prompt + IDENTITY_LOCK
        elif mode == "v2v":
            job["prompt"] = build_v2v_prompt(prompt, char_descs, keep_audio,
                                             voice_audio, sfx_audio)
        if camera:
            job["prompt"] = apply_camera_directive(job["prompt"], camera, seconds)
        all_dialogue = dialogue + cut_dialogue_lines(storyboard["cuts"], seconds)
        if all_dialogue:
            # 変換済みプロンプトでも重複しないよう、剥がしてから確定挿入する
            job["prompt"] = apply_dialogue(job["prompt"], all_dialogue, seconds,
                                           sfx_audio=sfx_audio)
        # 画像とメタを先に保存（サーバー再起動でも待ちジョブを復元できる）
        jdir = JOBS_DIR / jid; jdir.mkdir(parents=True, exist_ok=True)
        for name, data in images:
            (jdir / name).write_bytes(data)
        _save_meta(job)
        with queue_cond:
            if len(queue_ids) >= MAX_QUEUE:
                job["status"] = "cancelled"; _save_meta(job)
                self.send_json(
                    {"error": f"キューがいっぱいだにゃん（最大{MAX_QUEUE}件待ち）。少し待ってにゃん"},
                    429); return
            jobs[jid] = job
            queue_ids.append(jid)
            update_project_result(job)
            position = len(queue_ids)  # 待ち行列内の順番（実行中は含まない）
            ahead = position - 1 + (1 if running["id"] else 0)
            queue_cond.notify_all()
        _status_cache["at"] = 0
        self.send_json({"id": jid, "status": "queued",
                        "position": position, "ahead": ahead})

class _Server(ThreadingHTTPServer):
    # WindowsではSO_REUSEADDR有効だと使用中ポートにもbindできてしまい、
    # 別アプリとポートを共有してフォールバックが働かない。無効化して検出する。
    allow_reuse_address = False
    daemon_threads = True

def _start_server():
    """8766が使用中なら空きポートへ自動フォールバックし、実際のURLを表示。
    環境変数 TELA_UI_PORT で希望ポートを変更可能。"""
    binds = [BIND] if BIND in ("127.0.0.1", "0.0.0.0") else [BIND, "127.0.0.1"]
    last_err = None
    for bind in binds:
        for port in range(PORT, PORT + 21):
            try:
                srv = _Server((bind, port), H)
            except OSError as e:
                last_err = e
                continue
            if port != PORT:
                print(f"[Tela] ポート {PORT} は使用中のため {port} で起動します。"
                      f"(固定したい場合は環境変数 TELA_UI_PORT で指定)",
                      flush=True)
            if bind != BIND:
                print(f"[Tela] {BIND} にバインドできないため {bind} で起動します。",
                      flush=True)
            global ACTUAL_BIND, ACTUAL_PORT
            ACTUAL_BIND, ACTUAL_PORT = bind, port
            # ランチャーが実際の起動URLを受け取れるよう書き出す。
            # 8766が別アプリに使われていても、ランチャーはこの実ポートを開ける。
            try:
                (BASE / "tela_ui_runtime.json").write_text(json.dumps({
                    "app": APP_ID, "bind": bind, "port": port,
                    "url": f"http://{bind}:{port}/",
                    "pid": os.getpid(), "boot_id": BOOT_ID,
                }), encoding="utf-8")
            except Exception as e:
                print(f"[Tela] runtime file write failed: {e}", flush=True)
            print(f"Tela Generation Console http://{bind}:{port}/ "
                  f"mock={MOCK} queued={len(queue_ids)} "
                  f"ffmpeg={FFMPEG if FFMPEG_OK else '未検出'}", flush=True)
            return srv
    raise SystemExit(f"[Tela] ポート {PORT}〜{PORT + 20} がすべて使用中です。"
                     f"環境変数 TELA_UI_PORT で空きポートを指定してください。"
                     f" ({last_err})")

if __name__ == "__main__":
    threading.Thread(target=dispatcher, daemon=True).start()
    _start_server().serve_forever()
