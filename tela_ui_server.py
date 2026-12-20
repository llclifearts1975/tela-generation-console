#!/usr/bin/env python3
"""tela生成UI: 画像1枚+プロンプト+実行キー -> 進捗バー -> mp4 DL。
Windows PC常駐用。Python標準ライブラリのみ。既存ComfyUIには触れない
(キュー確認のGETのみ。生成中なら開始を断る)。
"""
import hmac, json, math, os, re, secrets, shutil, subprocess, sys
import threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
import urllib.request

BASE = Path(__file__).resolve().parent
JOBS_DIR = BASE / "jobs"; JOBS_DIR.mkdir(exist_ok=True)
TELA_EXE = os.environ.get("TELA_EXE", r"D:\tela\bin\tela.exe")
MODELS = os.environ.get("TELA_MODELS", r"D:\ComfyUI_windows_portable\ComfyUI\models")
FFMPEG = os.environ.get("TELA_FFMPEG", r"D:\H3-Creator-Studio\bin\ffmpeg.exe")
FFPROBE = os.environ.get("TELA_FFPROBE", r"D:\H3-Creator-Studio\bin\ffprobe.exe")
BIND = os.environ.get("TELA_UI_BIND", "127.0.0.1")
PORT = int(os.environ.get("TELA_UI_PORT", "8766"))
MOCK = os.environ.get("TELA_UI_MOCK") == "1"
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_EXE = os.environ.get("OLLAMA_EXE",
    "ollama")
OLLAMA_DEFAULT_MODEL = os.environ.get("OLLAMA_MODEL", "jaahas/qwen3.5-uncensored:9b")
# アップスケール: Real-CUGAN (nihui版 ncnn-vulkan, MIT) アニメ向け
REALCUGAN = os.environ.get("TELA_REALCUGAN",
    r"D:\tela\tools\realcugan\realcugan-ncnn-vulkan-20220728-windows\realcugan-ncnn-vulkan.exe")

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
expanding = {"count": 0}  # Ollamaプロンプト変換中（他タブ分も含む）

def _save_meta(job):
    try:
        d = JOBS_DIR / job["id"]; d.mkdir(exist_ok=True)
        meta = {k: job.get(k) for k in
                ("id", "status", "prompt", "size", "frames", "seed", "seconds",
                 "first_frame", "last_frame", "refs", "created", "error",
                 "mode", "guide_video", "char_descs", "keep_audio",
                 "voice_audio", "sfx_audio", "camera",
                 "save_dir", "upscale_scale", "upscale_src", "out_ext",
                 "saved_path", "log")}
        (d / "meta.json").write_text(json.dumps(meta, ensure_ascii=False),
                                     encoding="utf-8")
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
    gpu = None
    if MOCK:
        t = now % 60
        gpu = {"percent": round(55 + 40 * math.sin(t / 6)),
               "vram_used_gb": 9.4, "vram_total_gb": 12.3,
               "vram_percent": 76, "temp": 52, "name": "MOCK GPU"}
        cpu = round(35 + 25 * math.sin(t / 9 + 1))
        ram = {"used_gb": 21.5, "total_gb": 64.0, "percent": 34}
    else:
        try:
            out = subprocess.run(
                ["nvidia-smi",
                 "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=5).stdout.strip()
            f = [x.strip() for x in out.splitlines()[0].split(",")]
            used, total = float(f[2]) / 1024, float(f[3]) / 1024
            gpu = {"name": f[0], "percent": round(float(f[1])),
                   "vram_used_gb": round(used, 1),
                   "vram_total_gb": round(total, 1),
                   "vram_percent": round(used / total * 100) if total else None,
                   "temp": round(float(f[4]))}
        except Exception:
            gpu = None
        cpu, ram = _cpu_ram()
    value = {"gpu": gpu, "cpu_percent": cpu, "ram": ram}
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


def busy_status():
    """生成中マーク用: このUIのジョブ／ComfyUI／UI外tela／変換中をまとめる。2秒キャッシュ。"""
    now = time.time()
    if _status_cache["value"] is not None and now - _status_cache["at"] < 2:
        return _status_cache["value"]
    job = jobs.get(running["id"]) if running["id"] else None
    job_info = None
    if job:
        el = round(now - job["started"], 1) if job.get("started") else None
        pct = job.get("percent") or 0
        if job.get("started"):
            est = 60 + job.get("frames", 124) * 0.65
            pct = max(pct, min(95, (now - job["started"]) / est * 100))
        job_info = {"id": job["id"], "stage": job.get("stage"),
                    "percent": round(pct), "elapsed": el,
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
- Length: about 180-320 words, scaled to the duration. Concrete visual detail.
- Before outputting, silently check: character in the opening sentence and at 0s;
  every verb's subject is the character; reference roles named; transformation
  keeps the same person. If any check fails, rewrite before outputting."""

_CHAR_WORDS = re.compile(r"\b(she|her|girl|woman|character|protagonist|he|his|man|boy|person)\b", re.I)
_BAD_PATTERNS = re.compile(
    r"(materializ|appears? (?:from|out of) (?:the )?(?:light|glow)|"
    r"emerges? from (?:the )?(?:light|glow)|"
    r"\b(?:hat|dress|bikini|outfit|object) (?:begins to |starts to )?(?:rotate|spin|glow|transform))",
    re.I)

def _expand_problems(text, has_first, ref_count, has_last=False):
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
                  voice_audio=True, sfx_audio=True, camera=None):
    models = ensure_ollama()
    if model not in models:
        raise RuntimeError(f"モデル {model} がPCに無い。入っているもの: {', '.join(models)}")
    inputs = []
    inputs.append("first-frame image: provided (exact opening frame, character visible at 0s)"
                  if has_first else "first-frame image: none")
    inputs.append("last-frame image: provided (exact ending frame)"
                  if has_last else "last-frame image: none")
    inputs.append(f"reference images: {ref_count} (first = main character <Picture 1> with identity lock: same face, hair length, body proportions; later ones = outfit/accessory/prop roles in upload order; character visible from 0s)")
    if voice_audio and sfx_audio:
        inputs.append("audio: voice ON, sound effects ON - include natural dialogue/voice "
                      "only if the idea asks for speech (keep any exact spoken line verbatim), "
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
        problems = _expand_problems(text, has_first, ref_count, has_last)
        if not problems:
            break
        messages = messages + [
            {"role": "assistant", "content": text},
            {"role": "user", "content":
             "Rewrite the whole prompt fixing these problems: " + "; ".join(problems) +
             ". The main character must be visible from the first frame, be the "
             "subject of every action verb, wear/use the reference items, and stay "
             "the same person through any transformation. Output ONLY the prompt."}]
    return apply_camera_directive(text, _merge_assigned_effect_times(text, camera), seconds), round(time.time() - t0, 1)


IDENTITY_LOCK = (
    "\n\nIDENTITY LOCK (highest priority): The character must remain exactly the same "
    "person as in the reference image(s) in every frame: identical face, eyes, eyebrows, "
    "nose, lips, skin tone, hairstyle, hair color and hair LENGTH, body shape and "
    "proportions, and outfit details. Hair must not grow longer or shorter, the face "
    "must not morph into a different person, and age appearance must not change. "
    "Only the pose, expression and camera may change; identity never changes.")

def audio_soundscape(voice_audio, sfx_audio):
    """チェック状態ごとの overall_soundscape 文。"""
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

def apply_audio_directive(prompt_text, voice_audio, sfx_audio):
    """生成直前に音声/効果音チェックをプロンプトへ確定反映する。
    6セクション形式なら overall_soundscape を差し替え、それ以外は末尾に付ける。"""
    line = audio_soundscape(voice_audio, sfx_audio)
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
            [FFPROBE, "-v", "quiet", "-print_format", "json",
             "-show_streams", "-show_format", str(path)],
            capture_output=True, text=True, timeout=30).stdout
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
         "-s", str(scale), "-n", "-1", "-m", str(models)],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        text=True, cwd=str(exe.parent))
    while proc.poll() is None:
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

def run_job(job):
    jdir = JOBS_DIR / job["id"]; jdir.mkdir(exist_ok=True)
    for name, data in job.pop("images", []):
        (jdir / name).write_bytes(data)
    if job.get("mode") == "upscale":
        job["status"] = "running"; job["started"] = time.time()
        _save_meta(job)
        try:
            if not MOCK:
                while comfy_busy() or tela_pids() or expanding["count"]:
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
            _save_meta(job)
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
    if job.get("mode") != "v2v":
        # V2Vは build_v2v_prompt 側で soundscape に反映済み
        prompt_text = apply_audio_directive(prompt_text, voice_audio, sfx_audio)
    job["log"].append(
        f"音声設定: 音声={'ON' if voice_audio else 'OFF'} / "
        f"効果音={'ON' if sfx_audio else 'OFF'}"
        + ("（両方OFF=無音 --audio none）" if not voice_audio and not sfx_audio else ""))
    prompt_file = jdir / "prompt.txt"; prompt_file.write_text(prompt_text, encoding="utf-8")
    out = jdir / "output.mp4"
    job["status"] = "running"; job["started"] = time.time()
    _save_meta(job)
    try:
        if MOCK:
            for i, (pct, stage) in enumerate([(8,"プロンプト解析中"),(35,"モデル読込完了・生成中"),(60,"生成中"),(90,"デコード中")]):
                job["percent"] = pct; job["stage"] = stage
                job["log"].append(f"mock {pct}%"); time.sleep(0.4)
            out.write_bytes(b"\x00\x00\x00\x18ftypmp42mock")
        else:
            # 外部生成（ComfyUI／別tela／プロンプト変換）が終わるまで待つ。
            # キュー投入は生成中でも受け付け、順番が来たらここで待機する。
            waited = False
            while True:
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
            cmd += ["--size", job["size"], "--frames", str(job["frames"]),
                   "--seed", str(job["seed"]), "--audio", audio,
                   "--vram-budget", "8gb", "--preview", "off", "--offline",
                   "--prompt", "@" + str(prompt_file), "-o", str(out)]
            job["log"].append("mode=" + mode)
            env = dict(os.environ, TELA_MODELS=MODELS, TELA_FFMPEG=FFMPEG, TELA_FFPROBE=FFPROBE, TELA_OVERWRITE="1")
            unload_ollama(job)
            free_comfy_models(job)
            job["log"].append("tela render 開始")
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    env=env, cwd=str(jdir))
            job["pid"] = proc.pid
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
        job["percent"] = 100; job["stage"] = "完了"; job["status"] = "done"
        job["size_bytes"] = out.stat().st_size
        job["out_ext"] = ".mp4"
        copy_to_save_dir(job, out)
    except Exception as e:
        job["status"] = "error"; job["stage"] = "エラー"; job["error"] = str(e)
    finally:
        job["elapsed"] = round(time.time() - job.get("started", time.time()), 1)
        _save_meta(job)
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
#busyBanner{flex:0 0 430px;display:flex;align-items:center;gap:12px;padding:14px 18px;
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
#busySub{display:block;font-size:12px;font-weight:400;color:var(--muted);margin-top:3px}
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
.row{display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px}
.row.convert{grid-template-columns:1fr 218px;align-items:end}
button{width:100%;border:0;cursor:pointer;color:#fff;font-weight:800;letter-spacing:.1em;
 clip-path:polygon(0 0,calc(100% - 14px) 0,100% 14px,100% 100%,14px 100%,0 calc(100% - 14px));
 transition:filter .15s,transform .1s}
button:hover:not(:disabled){filter:brightness(1.18)}
button:active:not(:disabled){transform:translateY(1px)}
button:disabled{opacity:.42;cursor:wait}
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
.jobcard.done{cursor:pointer}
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
#busySub,#genSub,.monitor-body span,.sysval{color:#c9ddf4}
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
</style></head><body data-state="idle" data-theme="mio"><div class="mio-sparks" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i></div><div class="shell">

<header class="topbar">
 <div class="brand"><div class="mio-face" aria-hidden="true"><i class="f-blink"></i><i class="f-smile"></i><i class="f-talk"></i></div><div class="logo" role="img" aria-label="みお"></div><div>
  <h1>Tela <span class="slash">//</span> <span class="thin">GENERATION CONSOLE</span></h1>
  <div class="sub">IN／OUTフレーム＋参照画像＋プロンプトで、Windows PCのtela（MiniMax H3）が動画を作るにゃん</div>
  <div class="chips"><span class="chip">MINIMAX H3</span><span class="chip">LOCAL RENDER</span><span class="chip">24 FPS</span><span class="chip pink">QUEUE ×20</span></div>
 </div></div>
 <div id="busyBanner"><span id="busyDot"></span><span><span id="busyText">状態を確認中…</span><span id="busySub"></span></span></div>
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
 <span id="themeNote">選んだテーマはこのブラウザに保存されるにゃん</span></div>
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
  </div><span id="langNote">言語もこのブラウザに保存されるにゃん</span></div>
 <div class="setgroup"><span class="tlabel">💾 SAVE FOLDER / 保存先</span>
  <div class="savewrap"><input id="saveDir" type="text" spellcheck="false"
   placeholder="例：D:\tela\outputs（空欄ならジョブフォルダのみ）">
  <button type="button" id="saveDirBrowse">📁 選択</button>
  <button type="button" id="saveDirClear">クリア</button></div>
  <span id="saveNote">完了した動画／画像をここへもコピーするにゃん（このブラウザに保存）</span></div>
</div>


<div id="dirPicker" role="dialog" aria-modal="true">
 <div class="dirbox">
  <h2 id="dirTitle">保存先フォルダを選択</h2>
  <div class="dirpathrow"><input id="dirPath" type="text" spellcheck="false">
   <button type="button" id="dirUp">⬆ 上へ</button>
   <button type="button" id="dirDrives">💽 ドライブ</button></div>
  <div id="dirList"></div>
  <div class="dirfoot"><button type="button" id="dirCancel">キャンセル</button>
   <button type="button" id="dirSelect">このフォルダを選択</button></div>
 </div>
</div>

<main class="grid">
 <!-- 01 INPUT + 04 SYSTEM (left column) -->
 <div class="colstack">
 <section class="panel">
  <div class="phead"><span class="pnum">01</span><span class="ptitle">入力素材</span><span class="pen">INPUT SOURCE</span></div>
  <label>モード<span class="en">MODE</span></label>
  <select id="mode">
   <option value="normal">通常（IN／OUTフレーム＋参照画像）</option>
   <option value="identity">🧑 人物強化（参照画像の顔・髪・体型を強く固定）</option>
   <option value="v2v">🎬 V2V動きトレース（1番目=動き元動画、2番目以降=キャラ画像で置換）</option>
  </select>
  <div id="v2vBox" style="display:none">
   <label>1番目：動き元の動画<span class="en">GUIDE VIDEO</span></label>
   <input id="guide" type="file" accept="video/*">
   <label>2番目以降：キャラ画像（最大8枚）<span class="en">CHARACTER REF</span></label>
   <input id="v2vRefs" type="file" accept="image/*" multiple><div id="v2vThumbs" class="thumbs"></div>
   <div id="charDescs"></div>
   <label style="font-weight:400"><input id="keepAudio" type="checkbox" checked> 元動画の音声をそのまま使う</label>
   <div class="note">キャラ説明欄に「元動画の誰と置き換えるか」を書くにゃん（例：the man on the left in the black jacket ／ the woman on the right with long hair）。左右だけより服・髪の説明を足すと取り違えが減るにゃん。プロンプト欄は空でもOK。秒数は元動画に合わせるにゃん。</div>
  </div>
  <div class="frames">
   <div><label>INフレーム<span class="en">INPUT</span></label>
    <input id="img" type="file" accept="image/*"><img id="preview" class="preview"></div>
   <div><label>OUTフレーム<span class="en">OUTPUT</span></label>
    <input id="last" type="file" accept="image/*"><img id="previewLast" class="preview"></div>
  </div>
  <label>参照画像（最大8枚）<span class="en">REFERENCE ×8</span></label>
  <input id="refs" type="file" accept="image/*" multiple><div id="refThumbs" class="thumbs"></div>
  <div class="note" style="border:1px solid var(--line2);padding:11px 12px;background:rgba(0,229,255,.04)">
   <b>MODE GUIDE</b><br>通常＝IN→OUTの変化／参照で見た目を補助<br>
   人物強化＝参照1枚目の顔・髪・体型を強く固定<br>
   V2V＝元動画の動き・カメラを別キャラへトレース</div>
  <div class="note"><b>1枚目＝人物固定</b>（顔・髪の長さ・体型を維持）、2枚目以降＝衣装／小物／背景だにゃん。IN→OUTフレームを入れると、その変化へ向かう動きになるにゃん。</div>
 </section>

 <!-- 04 SYSTEM MONITOR (left-bottom) -->
 <section class="panel sysmon" id="sysmon">
  <div class="phead"><span class="pnum">04</span><span class="ptitle">システム</span><span class="pen">SYSTEM MONITOR</span></div>
  <div id="genState"><span id="genDot"></span><span><span id="genText">状態を確認中…</span><span id="genSub"></span></span><span id="genPct"></span></div>
  <div class="sysrow"><div class="syshead"><span class="sysname">GPU</span><span class="sysval sysdyn" id="gpuVal">—</span></div>
   <canvas class="sysgraph" id="gpuGraph" width="760" height="104"></canvas></div>
  <div class="sysrow"><div class="syshead"><span class="sysname">VRAM</span><span class="sysval sysdyn" id="vramVal">—</span></div>
   <canvas class="sysgraph" id="vramGraph" width="760" height="104"></canvas></div>
  <div class="sysrow"><div class="syshead"><span class="sysname">CPU</span><span class="sysval sysdyn" id="cpuVal">—</span></div>
   <canvas class="sysgraph" id="cpuGraph" width="760" height="104"></canvas></div>
  <div class="sysrow"><div class="syshead"><span class="sysname">RAM</span><span class="sysval sysdyn" id="ramVal">—</span></div>
   <canvas class="sysgraph" id="ramGraph" width="760" height="104"></canvas></div>
  <div class="note">直近約2分の推移だにゃん（2秒ごと更新）。生成中はGPU／VRAMが跳ね上がるにゃん。</div>
 </section>
 </div>

 <!-- 02 PROMPT -->
 <section class="panel violet">
  <div class="phead"><span class="pnum">02</span><span class="ptitle">プロンプト</span><span class="pen">PROMPT ENGINE</span></div>
  <label>日本語で簡単な指示（任意）<span class="en">IDEA → PROMPT</span></label>
  <textarea id="idea" placeholder="例：メイド喫茶で笑顔で手を振って、最後にウインク。カメラはゆっくり寄る"></textarea>
  <div class="row convert">
   <div><label>変換モデル（PCのOllama）<span class="en">LOCAL LLM</span></label>
    <select id="model"><option value="">読み込み中…</option></select></div>
   <div><button id="expand" type="button">✨ プロンプトに変換</button></div>
  </div>
  <div id="expandStatus" class="note"></div>
  <label>プロンプト（変換結果がここに入る。手で直してもOK）<span class="en">FINAL PROMPT</span></label>
  <textarea id="prompt" placeholder="Animate the IN frame: ..."></textarea>
  <label>音声<span class="en">AUDIO</span></label>
  <div class="row" style="margin-top:2px">
   <label style="font-weight:400"><input id="voiceAudio" type="checkbox" checked> 🎙 音声を入れる</label>
   <label style="font-weight:400"><input id="sfxAudio" type="checkbox" checked> 🔊 効果音を入れる</label>
  </div>
  <div class="note" style="margin-top:2px">両方オフ＝無音。音声のみ／効果音のみも選べるにゃん。V2Vで片方オフの時は元音声をそのまま使わず、選んだ音だけ生成するにゃん。</div>
  <div class="row" style="margin-top:10px;align-items:center">
   <label style="font-weight:700;margin:0"><input id="cinemaMode" type="checkbox"> 🎬 シネマモード</label>
   <span class="note" id="cinemaNote" style="margin:0">ONでカメラ指定が現れるにゃん</span>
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
   <div class="note" id="cameraNote" style="margin-top:6px">チェックしたカメラ・効果指定が英語でプロンプトへ自動で入るにゃん。日本語変換でも保持されるにゃん。効果（質感・時間/空気・特殊）は複数可で、選んだ効果だけ開始秒/終了秒と強さを指定できるにゃん（空欄=全編）。</div>
   <div id="cameraCats"></div>
   <div id="effectTiming"></div>
   <div id="cameraSummary"></div>
   </div>
  </div>
  <div class="row">
   <div><label>サイズ<span class="en">SIZE</span></label>
    <select id="size"><option>1024x576</option><option>1280x704</option><option>768x768</option><option>576x1024</option></select></div>
   <div><label>秒数（1〜30秒）<span class="en">SECONDS</span></label>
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
  <label>実行キー（変換にも生成にも使う）<span class="en">ACCESS KEY</span></label>
  <input id="key" type="password" autocomplete="current-password" placeholder="実行キーを入れてにゃん">
  <div class="monitor"><div class="monitor-tag">OUTPUT MONITOR</div>
   <div class="monitor-body" id="monitorBody"><div id="monitorPlaceholder">▷<span>完了した動画はここに出るにゃん<br>ジョブカードを押すと切り替わるにゃん</span></div><video id="monitorVideo" controls playsinline preload="metadata" style="display:none"></video><img id="monitorImg" class="outimg" style="display:none" alt=""></div>
   <div class="monitor-cap" id="monitorCap"></div></div>
  <div class="upbox">
   <h2>アップスケール</h2>
   <div class="note" style="margin-top:2px">Real-CUGAN（MIT・アニメ向け）で動画／画像を高解像度化するにゃん。完了ジョブカードの「⬆ アップスケール」からも同じ倍率で実行できるにゃん。</div>
   <label>動画／画像ファイル<span class="en">SOURCE FILE</span></label>
   <input id="upFile" type="file" accept="video/*,image/*">
   <label>倍率<span class="en">SCALE</span></label>
   <select id="upScale">
    <option value="2">2x</option><option value="3">3x</option><option value="4">4x</option>
    <option value="fhd">FHD上限（長辺1920に合わせる）</option>
   </select>
   <button id="upGo" type="button">⬆ アップスケールする</button>
  </div>
  <div id="queuePanel"><h2>キュー</h2><div id="queueList"></div></div>
  <div id="myJobs"><h2>投入したジョブ</h2><div id="myJobList"></div></div>
  <div class="note">変換はPCのOllama（ローカルLLM）で、外部には送らないにゃん。生成開始時にLLMはVRAMから自動で降りるにゃん。<br>
  目安：<b>1024×576・約5.2秒で約130秒</b>（実測）。秒数が長いほど時間も崩れリスクも増えるにゃん（15秒超は特に）。<br>
  生成中でも「➕ キューに追加」で次のジョブを投入でき、順番に自動実行されるにゃん（待ち最大20件、待ちジョブは取り消し可）。ComfyUIや別のtelaが生成中の間は、順番が来ても終わるまで待ってから開始するにゃん🐾<br>
  過去ジョブは新しい5件だけ表示し、それより古い分は折り畳まれるにゃん。サーバーを再起動すると投入ジョブ（履歴・キュー）はクリアされるにゃん（保存先フォルダへコピー済みの完成ファイルは残るにゃん）。</div>
 </section>
</main>
<div class="foot"><span>TELA LOCAL ENGINE</span><span>WINDOWS PC // RTX RENDER NODE</span><span>DESIGN v37 CUT FRAMING SEQUENCE + MULTI LIGHTING + CINEMA EXECUTION + OUTPUT MONITOR VIDEO + IN/OUT FRAME LABELS + BUSY GLOW ALL THEMES + ALL 95 MANNEQUIN + GIF + CRT CINEMA + EFFECTS + TIMING + JOB FOLD + RESTART CLEAR · VRAM FREE · NO BG LEAK · READABLE · I18N</span></div>
</div>
<script>
const $=id=>document.getElementById(id);

const isMioTheme=()=>document.body.dataset.theme==="mio";
const PLAIN_MAP=[
 ["生成中だにゃん","生成中です"],["プロンプト変換中だにゃん","プロンプト変換中です"],
 ["空いてるよ、生成できるにゃん","空いています。生成できます"],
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
 ["IN／OUTフレーム＋参照画像＋プロンプトで、Windows PCのtela（MiniMax H3）が動画を作るにゃん","IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video."],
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
 ["プロンプト（変換結果がここに入る。手で直してもOK）","Prompt (conversion result lands here; edit freely)"],
 ["サイズ","Size"],["秒数（1〜30秒）","Duration (1–30 s)"],["シード","Seed"],
 ["▶ 生成する","▶ Generate"],["➕ キューに追加する","➕ Add to queue"],
 ["日本語指示","Idea"],["変換・確認","Convert & check"],["生成／キュー","Generate / queue"],["プレビュー・DL","Preview & download"],
 ["実行キー（変換にも生成にも使う）","Access key (for conversion & generation)"],
 ["実行キーを入れてにゃん","Enter the access key"],["実行キーを入力してください","Enter the access key"],
 ["完了した動画はここに出るにゃん","Finished videos appear here."],
 ["ジョブカードを押すと切り替わるにゃん","Click a job card to switch."],
 ["最新完成を表示中だにゃん","Showing the latest finished job."],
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
 ["空いてるよ、生成できるにゃん","Idle — ready to generate"],["状態が取れないにゃん","Status unavailable"],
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
 ["この待ちジョブを取り消す","Cancel this waiting job"],["完了","Done"],["エラー","Error"],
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
 ["システム","System"],["直近約2分の推移だにゃん（2秒ごと更新）。生成中はGPU／VRAMが跳ね上がるにゃん。",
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
];
const TRANS={"zh-CN":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","IN/OUT帧+参考图+提示词——这台 Windows PC 上的 tela (MiniMax H3) 为你生成视频。"],["Your theme is saved in this browser.","主题已保存在此浏览器中。"],["Your language is saved in this browser.","语言已保存在此浏览器中。"],["Mio (full background, animates while generating)","Mio（全背景，生成时动画）"],["Simple cyber (no character)","简约赛博（无角色）"],["Bright & simple","明亮简约"],["Pastel","粉彩"],["Matte black","哑光黑"],["saved in this browser","已保存在此浏览器中"],["Cyber (no character)","赛博（无角色）"],["Noir","黑色"],["⚙ SETTINGS / Theme","⚙ 设置 / 主题"],["🌐 LANGUAGE","🌐 语言"],["Checking status…","正在检查状态…"],["Input","输入素材"],["Prompt","提示词"],["Output & Queue","输出与队列"],["Normal (IN/OUT frame + reference images)","普通（IN/OUT帧+参考图）"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 人物固定（强力固定参考图的脸、头发和体型）"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V 动作追踪（第1个=源视频，其余=替换角色）"],["1st: source motion video","第1个：源动作视频"],["2nd onward: character images (max 8)","第2个起：角色图片（最多8张）"],["Keep the source video audio","保留源视频音频"],["In each character description, write who in the source video they replace (e.g. ","在每个角色说明中写明要替换源视频中的谁（例如 "],["IN frame","IN帧"],["OUT frame","OUT帧"],["Reference images (max 8)","参考图片（最多8张）"],["Normal = IN→OUT change, references guide the look","普通 = IN→OUT变化，参考图辅助外观"],["Identity lock = strongly fix face, hair & body from reference #1","人物固定 = 强力固定参考图 #1 的脸、头发和体型"],["V2V = trace the source motion & camera onto other characters","V2V = 将源动作与镜头追踪到其他角色"],["#1 = identity lock","#1 = 人物固定"],["Simple idea (optional)","简单想法（可选）"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","例如：她在女仆咖啡馆微笑挥手，最后眨眼。镜头缓慢推近。"],["Conversion model (Ollama on this PC)","转换模型（此 PC 上的 Ollama）"],["Loading…","加载中…"],["✨ Convert to prompt","✨ 转换为提示词"],["Prompt (conversion result lands here; edit freely)","提示词（转换结果在此，可自由编辑）"],["Size","尺寸"],["Duration (1–30 s)","时长（1–30 秒）"],["Seed","种子"],["▶ Generate","▶ 生成"],["➕ Add to queue","➕ 加入队列"],["Idea","想法"],["Convert & check","转换与检查"],["Generate / queue","生成 / 队列"],["Preview & download","预览与下载"],["Access key (for conversion & generation)","访问密钥（用于转换与生成）"],["Enter the access key","输入访问密钥"],["Finished videos appear in the job cards below with","完成的视频会出现在下方任务卡中，包含"],["preview + download.","预览 + 下载。"],["Queue","队列"],["Your jobs","你的任务"],["Guide: ","参考："],["1024×576, ~5.2 s ≈ 130 s","1024×576，约5.2秒 ≈ 130秒"],["Generating","生成中"],["Converting prompt","正在转换提示词"],["Idle — ready to generate","空闲 — 可以生成"],["Status unavailable","状态不可用"],["Cannot reach the server","无法连接服务器"],["queue ","队列 "],[" jobs"," 个任务"],["elapsed ","已用 "],[" s"," 秒"],["You can add jobs to the queue","可以把任务加入队列"],["Ollama is converting. You can still queue jobs.","Ollama 正在转换。仍可加入队列。"],["Enter an idea first","先输入想法"],["Enter a prompt first","先输入提示词"],["Choose the source video first","先选择源视频"],["Choose at least one character image","至少选择一张角色图片"],["No Ollama model found (auto-start will be tried on conversion)","未找到 Ollama 模型（转换时会尝试自动启动）"],["Could not list models (auto-start will be tried on conversion)","无法列出模型（转换时会尝试自动启动）"],["Converting… ","转换中… "],["first run takes longer to load the model","首次运行加载模型需要更久"],["Conversion done (","转换完成（"],[" ). Check it, then press “▶ Generate”."," ）。检查后按“▶ 生成”。"],["Conversion error: ","转换错误： "],["Cancel error: ","取消错误： "],["Submit error: ","提交错误： "],["Queued. ","已加入队列。"],[" job(s) ahead (position "," 个任务在前面（位置 "],["Generation started. You can queue more jobs while it runs.","生成已开始。运行中可继续加入队列。"],["Running","运行中"],["Waiting #","等待 #"],["Cancelled","已取消"],["Cancel","取消"],["Cancel this waiting job","取消此等待任务"],["Done","完成"],["Error","错误"],["⬇ Download video","⬇ 下载视频"],["Log","日志"],[" frames (24 fps)"," 帧（24 fps）"],[" character description (who they replace)"," 号角色说明（要替换谁）"],["e.g. the ","例如 the "],["this UI","此 UI"],["another tela","另一个 tela"],["Waiting to start","等待开始"],["Model loaded · generating","模型已加载 · 生成中"],["Decoding","解码中"],["Loading model","加载模型中"],["Analyzing prompt","分析提示词中"],["Waiting for external generation","等待外部生成"],["Waiting for external generation: ","等待外部生成： "],["External generation finished — starting now","外部生成完成 — 现在开始"],["Identity-lock mode (Ref2VA, reference #1 = person)","人物固定模式（Ref2VA，参考图 #1 = 人物）"],["Added identity-lock wording (face, hair length, body)","已添加人物固定描述（脸、发长、体型）"],["Ollama model unloaded: ","Ollama 模型已卸载： "],["tela render started","tela render 已开始"],["Wrong access key","访问密钥错误"],["Job not found","未找到任务"],["Not finished yet","尚未完成"],["Not in the queue, so it cannot be cancelled","不在队列中，无法取消"],["Broken JSON","JSON 损坏"],["An idea is required","需要输入想法"],["Idea must be 4000 characters or less","想法不能超过 4000 字"],["A prompt is required","需要提示词"],["V2V needs a source video first","V2V 需要先提供源视频"],["V2V needs at least one character image","V2V 至少需要一张角色图片"],["Queue is full (max ","队列已满（最大 "],["please wait a bit","请稍等"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","无法连接 Ollama。请在此 PC 启动 Ollama 后重试。"],["Ollama returned an empty reply. Convert again.","Ollama 返回为空。请重新转换。"],[" is not on this PC. Available: "," 不在此 PC 上。可用： "],["Model ","模型 "],["tela exit code ","tela 退出码 "],[". Check the end of the log.","。请查看日志末尾。"],["Mode","模式"],["Settings","设置"],["💾 SAVE FOLDER","💾 保存文件夹"],["Clear","清除"],["e.g. D:\\tela\\outputs (empty = job folder only)","例如 D:\\\\tela\\\\outputs（空 = 仅任务文件夹）"],["Finished videos/images are also copied here (saved in this browser)","完成的视频/图片也会复制到这里（保存在此浏览器）"],["System","系统"],["Upscale","放大"],["Video / image file","视频 / 图片文件"],["Scale","倍率"],["Fit FHD (long edge 1920)","适配 FHD（长边 1920）"],["⬆ Upscale","⬆ 放大"],["Choose a video/image to upscale","选择要放大的视频/图片"],["Upscale started","放大已开始"],["Preparing upscale","准备放大中"],["Extracting frames","提取帧中"],["Upscaling","放大中"],["Re-encoding","重新编码中"],["Copied to save folder: ","已复制到保存文件夹： "],["Save-folder copy failed (job itself done): ","保存文件夹复制失败（任务本身已完成）： "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","此 PC 上没有 Real-CUGAN。请检查 D:\\\\tela\\\\tools\\\\realcugan"],["Source finished job not found","未找到源完成任务"],["Upscale source must be a video or image file","放大源必须是视频或图片文件"],["File must be 200 MB or less","文件不能超过 200 MB"],["Invalid save-folder path","保存文件夹路径无效"],["Save folder must be an absolute path like D:\\tela\\outputs","保存文件夹必须是 D:\\\\tela\\\\outputs 这样的绝对路径"],["Save folder cannot contain ..","保存文件夹不能包含 .."],["Idle — ready","空闲 — 就绪"],["Converting","转换中"],["⬇ Download image","⬇ 下载图片"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.","）。在左右之外加上服装/发型细节可减少混淆。提示词可留空。时长跟随源视频。"],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change.","（保留脸、发长和体型）；第2张起 = 服装/道具/背景。放入IN→OUT帧后，动作会朝该变化前进。"],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","转换在此 PC 的 Ollama（本地 LLM）上运行，不会发送到外部。生成开始时 LLM 会从 VRAM 卸载。"],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s).","（实测）。时长越长，耗时和崩坏风险越高（尤其超过15秒）。"],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","生成中也可点“➕ 加入队列”投入下一个任务，按顺序自动执行（最多等待20个，可取消）。ComfyUI 或另一个 tela 忙时，你的任务会等它结束。"],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","最近约2分钟（每2秒更新）。生成时 GPU/VRAM 会飙升。"],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","用 Real-CUGAN（MIT、动漫优化）放大视频/图片。完成任务卡上的“⬆ 放大”以相同倍率运行。"]],"zh-TW":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","IN/OUT幀+參考圖+提示詞——這台 Windows PC 上的 tela (MiniMax H3) 為你生成影片。"],["Your theme is saved in this browser.","主題已儲存在此瀏覽器中。"],["Your language is saved in this browser.","語言已儲存在此瀏覽器中。"],["Mio (full background, animates while generating)","Mio（全背景，生成時動畫）"],["Simple cyber (no character)","簡約賽博（無角色）"],["Bright & simple","明亮簡約"],["Pastel","粉彩"],["Matte black","霧面黑"],["saved in this browser","已儲存在此瀏覽器中"],["Cyber (no character)","賽博（無角色）"],["Noir","黑色"],["⚙ SETTINGS / Theme","⚙ 設定 / 主題"],["🌐 LANGUAGE","🌐 語言"],["Checking status…","正在檢查狀態…"],["Input","輸入素材"],["Prompt","提示詞"],["Output & Queue","輸出與佇列"],["Normal (IN/OUT frame + reference images)","普通（IN/OUT幀+參考圖）"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 人物固定（強力固定參考圖的臉、頭髮和體型）"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V 動作追蹤（第1個=來源影片，其餘=替換角色）"],["1st: source motion video","第1個：來源動作影片"],["2nd onward: character images (max 8)","第2個起：角色圖片（最多8張）"],["Keep the source video audio","保留來源影片音訊"],["In each character description, write who in the source video they replace (e.g. ","在每個角色說明中寫明要替換來源影片中的誰（例如 "],["IN frame","IN幀"],["OUT frame","OUT幀"],["Reference images (max 8)","參考圖片（最多8張）"],["Normal = IN→OUT change, references guide the look","普通 = IN→OUT變化，參考圖輔助外觀"],["Identity lock = strongly fix face, hair & body from reference #1","人物固定 = 強力固定參考圖 #1 的臉、頭髮和體型"],["V2V = trace the source motion & camera onto other characters","V2V = 將來源動作與鏡頭追蹤到其他角色"],["#1 = identity lock","#1 = 人物固定"],["Simple idea (optional)","簡單想法（可選）"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","例如：她在女僕咖啡館微笑揮手，最後眨眼。鏡頭緩慢推近。"],["Conversion model (Ollama on this PC)","轉換模型（此 PC 上的 Ollama）"],["Loading…","載入中…"],["✨ Convert to prompt","✨ 轉換為提示詞"],["Prompt (conversion result lands here; edit freely)","提示詞（轉換結果在此，可自由編輯）"],["Size","尺寸"],["Duration (1–30 s)","時長（1–30 秒）"],["Seed","種子"],["▶ Generate","▶ 生成"],["➕ Add to queue","➕ 加入佇列"],["Idea","想法"],["Convert & check","轉換與檢查"],["Generate / queue","生成 / 佇列"],["Preview & download","預覽與下載"],["Access key (for conversion & generation)","存取金鑰（用於轉換與生成）"],["Enter the access key","輸入存取金鑰"],["Finished videos appear in the job cards below with","完成的影片會出現在下方任務卡中，包含"],["preview + download.","預覽 + 下載。"],["Queue","佇列"],["Your jobs","你的任務"],["Guide: ","參考："],["1024×576, ~5.2 s ≈ 130 s","1024×576，約5.2秒 ≈ 130秒"],["Generating","生成中"],["Converting prompt","正在轉換提示詞"],["Idle — ready to generate","閒置 — 可以生成"],["Status unavailable","狀態無法取得"],["Cannot reach the server","無法連接伺服器"],["queue ","佇列 "],[" jobs"," 個任務"],["elapsed ","已用 "],[" s"," 秒"],["You can add jobs to the queue","可以把任務加入佇列"],["Ollama is converting. You can still queue jobs.","Ollama 正在轉換。仍可加入佇列。"],["Enter an idea first","先輸入想法"],["Enter a prompt first","先輸入提示詞"],["Choose the source video first","先選擇來源影片"],["Choose at least one character image","至少選擇一張角色圖片"],["No Ollama model found (auto-start will be tried on conversion)","未找到 Ollama 模型（轉換時會嘗試自動啟動）"],["Could not list models (auto-start will be tried on conversion)","無法列出模型（轉換時會嘗試自動啟動）"],["Converting… ","轉換中… "],["first run takes longer to load the model","首次執行載入模型需要更久"],["Conversion done (","轉換完成（"],[" ). Check it, then press “▶ Generate”."," ）。檢查後按「▶ 生成」。"],["Conversion error: ","轉換錯誤： "],["Cancel error: ","取消錯誤： "],["Submit error: ","提交錯誤： "],["Queued. ","已加入佇列。"],[" job(s) ahead (position "," 個任務在前面（位置 "],["Generation started. You can queue more jobs while it runs.","生成已開始。執行中可繼續加入佇列。"],["Running","執行中"],["Waiting #","等待 #"],["Cancelled","已取消"],["Cancel","取消"],["Cancel this waiting job","取消此等待任務"],["Done","完成"],["Error","錯誤"],["⬇ Download video","⬇ 下載影片"],["Log","日誌"],[" frames (24 fps)"," 幀（24 fps）"],[" character description (who they replace)"," 號角色說明（要替換誰）"],["e.g. the ","例如 the "],["this UI","此 UI"],["another tela","另一個 tela"],["Waiting to start","等待開始"],["Model loaded · generating","模型已載入 · 生成中"],["Decoding","解碼中"],["Loading model","載入模型中"],["Analyzing prompt","分析提示詞中"],["Waiting for external generation","等待外部生成"],["Waiting for external generation: ","等待外部生成： "],["External generation finished — starting now","外部生成完成 — 現在開始"],["Identity-lock mode (Ref2VA, reference #1 = person)","人物固定模式（Ref2VA，參考圖 #1 = 人物）"],["Added identity-lock wording (face, hair length, body)","已新增人物固定描述（臉、髮長、體型）"],["Ollama model unloaded: ","Ollama 模型已卸載： "],["tela render started","tela render 已開始"],["Wrong access key","存取金鑰錯誤"],["Job not found","未找到任務"],["Not finished yet","尚未完成"],["Not in the queue, so it cannot be cancelled","不在佇列中，無法取消"],["Broken JSON","JSON 損壞"],["An idea is required","需要輸入想法"],["Idea must be 4000 characters or less","想法不能超過 4000 字"],["A prompt is required","需要提示詞"],["V2V needs a source video first","V2V 需要先提供來源影片"],["V2V needs at least one character image","V2V 至少需要一張角色圖片"],["Queue is full (max ","佇列已滿（最大 "],["please wait a bit","請稍等"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","無法連接 Ollama。請在此 PC 啟動 Ollama 後重試。"],["Ollama returned an empty reply. Convert again.","Ollama 回傳為空。請重新轉換。"],[" is not on this PC. Available: "," 不在此 PC 上。可用： "],["Model ","模型 "],["tela exit code ","tela 結束碼 "],[". Check the end of the log.","。請查看日誌末尾。"],["Mode","模式"],["Settings","設定"],["💾 SAVE FOLDER","💾 儲存資料夾"],["Clear","清除"],["e.g. D:\\tela\\outputs (empty = job folder only)","例如 D:\\\\tela\\\\outputs（空 = 僅任務資料夾）"],["Finished videos/images are also copied here (saved in this browser)","完成的影片/圖片也會複製到這裡（儲存在此瀏覽器）"],["System","系統"],["Upscale","放大"],["Video / image file","影片 / 圖片檔案"],["Scale","倍率"],["Fit FHD (long edge 1920)","符合 FHD（長邊 1920）"],["⬆ Upscale","⬆ 放大"],["Choose a video/image to upscale","選擇要放大的影片/圖片"],["Upscale started","放大已開始"],["Preparing upscale","準備放大中"],["Extracting frames","擷取幀中"],["Upscaling","放大中"],["Re-encoding","重新編碼中"],["Copied to save folder: ","已複製到儲存資料夾： "],["Save-folder copy failed (job itself done): ","儲存資料夾複製失敗（任務本身已完成）： "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","此 PC 上沒有 Real-CUGAN。請檢查 D:\\\\tela\\\\tools\\\\realcugan"],["Source finished job not found","未找到來源完成任務"],["Upscale source must be a video or image file","放大來源必須是影片或圖片檔案"],["File must be 200 MB or less","檔案不能超過 200 MB"],["Invalid save-folder path","儲存資料夾路徑無效"],["Save folder must be an absolute path like D:\\tela\\outputs","儲存資料夾必須是 D:\\\\tela\\\\outputs 這樣的絕對路徑"],["Save folder cannot contain ..","儲存資料夾不能包含 .."],["Idle — ready","閒置 — 就緒"],["Converting","轉換中"],["⬇ Download image","⬇ 下載圖片"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.","）。在左右之外加上服裝/髮型細節可減少混淆。提示詞可留空。時長跟隨來源影片。"],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change.","（保留臉、髮長和體型）；第2張起 = 服裝/道具/背景。放入IN→OUT幀後，動作會朝該變化前進。"],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","轉換在此 PC 的 Ollama（本地 LLM）上執行，不會傳送到外部。生成開始時 LLM 會從 VRAM 卸載。"],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s).","（實測）。時長越長，耗時和崩壞風險越高（尤其超過15秒）。"],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","生成中也可點「➕ 加入佇列」投入下一個任務，按順序自動執行（最多等待20個，可取消）。ComfyUI 或另一個 tela 忙時，你的任務會等它結束。"],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","最近約2分鐘（每2秒更新）。生成時 GPU/VRAM 會飆升。"],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","用 Real-CUGAN（MIT、動畫最佳化）放大影片/圖片。完成任務卡上的「⬆ 放大」以相同倍率執行。"]],"ko":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","IN/OUT 프레임 + 참조 이미지 + 프롬프트 — 이 Windows PC의 tela(MiniMax H3)가 영상을 생성합니다."],["Your theme is saved in this browser.","테마가 이 브라우저에 저장되었습니다."],["Your language is saved in this browser.","언어가 이 브라우저에 저장되었습니다."],["Mio (full background, animates while generating)","Mio(전체 배경, 생성 중 애니메이션)"],["Simple cyber (no character)","심플 사이버(캐릭터 없음)"],["Bright & simple","밝고 심플"],["Pastel","파스텔"],["Matte black","무광 블랙"],["saved in this browser","이 브라우저에 저장됨"],["Cyber (no character)","사이버(캐릭터 없음)"],["Noir","누아르"],["⚙ SETTINGS / Theme","⚙ 설정 / 테마"],["🌐 LANGUAGE","🌐 언어"],["Checking status…","상태 확인 중…"],["Input","입력 소재"],["Prompt","프롬프트"],["Output & Queue","출력 및 대기열"],["Normal (IN/OUT frame + reference images)","일반(IN/OUT 프레임 + 참조 이미지)"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 인물 고정(참조 이미지의 얼굴·머리·체형을 강하게 고정)"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V 모션 트레이스(1번째=원본 영상, 나머지=교체 캐릭터)"],["1st: source motion video","1번째: 원본 모션 영상"],["2nd onward: character images (max 8)","2번째부터: 캐릭터 이미지(최대 8장)"],["Keep the source video audio","원본 영상 오디오 유지"],["In each character description, write who in the source video they replace (e.g. ","각 캐릭터 설명에 원본 영상의 누구를 교체할지 쓰세요(예: "],["IN frame","IN 프레임"],["OUT frame","OUT 프레임"],["Reference images (max 8)","참조 이미지(최대 8장)"],["Normal = IN→OUT change, references guide the look","일반 = IN→OUT 변화, 참조로 외형 보조"],["Identity lock = strongly fix face, hair & body from reference #1","인물 고정 = 참조 #1의 얼굴·머리·체형 강하게 고정"],["V2V = trace the source motion & camera onto other characters","V2V = 원본 모션과 카메라를 다른 캐릭터로 트레이스"],["#1 = identity lock","#1 = 인물 고정"],["Simple idea (optional)","간단한 아이디어(선택)"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","예: 메이드 카페에서 미소로 손을 흔들고 마지막에 윙크. 카메라 천천히 줌인."],["Conversion model (Ollama on this PC)","변환 모델(이 PC의 Ollama)"],["Loading…","로딩 중…"],["✨ Convert to prompt","✨ 프롬프트로 변환"],["Prompt (conversion result lands here; edit freely)","프롬프트(변환 결과가 여기에 표시, 자유 편집)"],["Size","크기"],["Duration (1–30 s)","길이(1–30초)"],["Seed","시드"],["▶ Generate","▶ 생성"],["➕ Add to queue","➕ 대기열에 추가"],["Idea","아이디어"],["Convert & check","변환 및 확인"],["Generate / queue","생성 / 대기열"],["Preview & download","미리보기 및 다운로드"],["Access key (for conversion & generation)","액세스 키(변환 및 생성용)"],["Enter the access key","액세스 키 입력"],["Finished videos appear in the job cards below with","완료된 영상은 아래 작업 카드에"],["preview + download.","미리보기 + 다운로드로 표시됩니다."],["Queue","대기열"],["Your jobs","내 작업"],["Guide: ","참고: "],["1024×576, ~5.2 s ≈ 130 s","1024×576, 약 5.2초 ≈ 130초"],["Generating","생성 중"],["Converting prompt","프롬프트 변환 중"],["Idle — ready to generate","대기 중 — 생성 가능"],["Status unavailable","상태를 가져올 수 없음"],["Cannot reach the server","서버에 연결할 수 없음"],["queue ","대기열 "],[" jobs","개 작업"],["elapsed ","경과 "],[" s","초"],["You can add jobs to the queue","작업을 대기열에 추가할 수 있습니다"],["Ollama is converting. You can still queue jobs.","Ollama가 변환 중입니다. 대기열 추가는 가능합니다."],["Enter an idea first","먼저 아이디어를 입력하세요"],["Enter a prompt first","먼저 프롬프트를 입력하세요"],["Choose the source video first","먼저 원본 영상을 선택하세요"],["Choose at least one character image","캐릭터 이미지를 최소 1장 선택하세요"],["No Ollama model found (auto-start will be tried on conversion)","Ollama 모델을 찾을 수 없음(변환 시 자동 시작 시도)"],["Could not list models (auto-start will be tried on conversion)","모델 목록을 가져올 수 없음(변환 시 자동 시작 시도)"],["Converting… ","변환 중… "],["first run takes longer to load the model","첫 실행은 모델 로딩으로 더 오래 걸립니다"],["Conversion done (","변환 완료("],[" ). Check it, then press “▶ Generate”."," ). 확인 후 “▶ 생성”을 누르세요."],["Conversion error: ","변환 오류: "],["Cancel error: ","취소 오류: "],["Submit error: ","제출 오류: "],["Queued. ","대기열에 추가했습니다. "],[" job(s) ahead (position ","개 작업이 앞에 있습니다(위치 "],["Generation started. You can queue more jobs while it runs.","생성이 시작되었습니다. 실행 중에도 대기열에 추가할 수 있습니다."],["Running","실행 중"],["Waiting #","대기 #"],["Cancelled","취소됨"],["Cancel","취소"],["Cancel this waiting job","이 대기 작업 취소"],["Done","완료"],["Error","오류"],["⬇ Download video","⬇ 영상 다운로드"],["Log","로그"],[" frames (24 fps)"," 프레임(24 fps)"],[" character description (who they replace)","번 캐릭터 설명(누구를 교체하는지)"],["e.g. the ","예: the "],["this UI","이 UI"],["another tela","다른 tela"],["Waiting to start","시작 대기"],["Model loaded · generating","모델 로딩 완료 · 생성 중"],["Decoding","디코딩 중"],["Loading model","모델 로딩 중"],["Analyzing prompt","프롬프트 분석 중"],["Waiting for external generation","외부 생성 대기"],["Waiting for external generation: ","외부 생성 대기: "],["External generation finished — starting now","외부 생성 완료 — 지금 시작"],["Identity-lock mode (Ref2VA, reference #1 = person)","인물 고정 모드(Ref2VA, 참조 #1 = 인물)"],["Added identity-lock wording (face, hair length, body)","인물 고정 문구 추가됨(얼굴·머리 길이·체형)"],["Ollama model unloaded: ","Ollama 모델 언로드: "],["tela render started","tela render 시작"],["Wrong access key","액세스 키가 틀렸습니다"],["Job not found","작업을 찾을 수 없음"],["Not finished yet","아직 완료되지 않음"],["Not in the queue, so it cannot be cancelled","대기열에 없어 취소할 수 없음"],["Broken JSON","JSON이 손상됨"],["An idea is required","아이디어가 필요합니다"],["Idea must be 4000 characters or less","아이디어는 4000자 이하여야 합니다"],["A prompt is required","프롬프트가 필요합니다"],["V2V needs a source video first","V2V에는 먼저 원본 영상이 필요합니다"],["V2V needs at least one character image","V2V에는 캐릭터 이미지가 최소 1장 필요합니다"],["Queue is full (max ","대기열이 가득 찼습니다(최대 "],["please wait a bit","잠시 기다려 주세요"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","Ollama에 연결할 수 없습니다. 이 PC에서 Ollama를 시작하고 다시 시도하세요."],["Ollama returned an empty reply. Convert again.","Ollama가 빈 응답을 반환했습니다. 다시 변환하세요."],[" is not on this PC. Available: "," 이(가) 이 PC에 없습니다. 사용 가능: "],["Model ","모델 "],["tela exit code ","tela 종료 코드 "],[". Check the end of the log.",". 로그 끝을 확인하세요."],["Mode","모드"],["Settings","설정"],["💾 SAVE FOLDER","💾 저장 폴더"],["Clear","지우기"],["e.g. D:\\tela\\outputs (empty = job folder only)","예: D:\\\\tela\\\\outputs(비어 있으면 작업 폴더만)"],["Finished videos/images are also copied here (saved in this browser)","완료된 영상/이미지도 여기에 복사됩니다(이 브라우저에 저장)"],["System","시스템"],["Upscale","업스케일"],["Video / image file","영상 / 이미지 파일"],["Scale","배율"],["Fit FHD (long edge 1920)","FHD 맞춤(긴 변 1920)"],["⬆ Upscale","⬆ 업스케일"],["Choose a video/image to upscale","업스케일할 영상/이미지 선택"],["Upscale started","업스케일 시작"],["Preparing upscale","업스케일 준비 중"],["Extracting frames","프레임 추출 중"],["Upscaling","업스케일 중"],["Re-encoding","재인코딩 중"],["Copied to save folder: ","저장 폴더에 복사됨: "],["Save-folder copy failed (job itself done): ","저장 폴더 복사 실패(작업 자체는 완료): "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","이 PC에 Real-CUGAN이 없습니다. D:\\\\tela\\\\tools\\\\realcugan 확인"],["Source finished job not found","원본 완료 작업을 찾을 수 없음"],["Upscale source must be a video or image file","업스케일 원본은 영상 또는 이미지 파일이어야 합니다"],["File must be 200 MB or less","파일은 200MB 이하여야 합니다"],["Invalid save-folder path","저장 폴더 경로가 잘못됨"],["Save folder must be an absolute path like D:\\tela\\outputs","저장 폴더는 D:\\\\tela\\\\outputs 같은 절대 경로여야 합니다"],["Save folder cannot contain ..","저장 폴더에 ..를 사용할 수 없음"],["Idle — ready","대기 중 — 준비 완료"],["Converting","변환 중"],["⬇ Download image","⬇ 이미지 다운로드"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.",") 왼쪽/오른쪽 외에 옷·머리 설명을 더하면 혼동이 줄어듭니다. 프롬프트는 비워도 됩니다. 길이는 원본 영상을 따릅니다."],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change."," (얼굴·머리 길이·체형 유지), 2번째부터 = 의상/소품/배경. IN→OUT 프레임을 넣으면 그 변화 방향으로 움직입니다."],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","변환은 이 PC의 Ollama(로컬 LLM)에서 실행되며 외부로 보내지 않습니다. 생성 시작 시 LLM은 VRAM에서 내려갑니다."],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s)."," (실측). 길이가 길수록 시간과 붕괴 위험이 커집니다(특히 15초 초과)."],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","생성 중에도 “➕ 대기열에 추가”로 다음 작업을 넣을 수 있고 순서대로 자동 실행됩니다(최대 대기 20개, 취소 가능). ComfyUI나 다른 tela가 바쁘면 끝날 때까지 기다립니다."],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","최근 약 2분(2초마다 업데이트). 생성 중 GPU/VRAM이 치솟습니다."],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","Real-CUGAN(MIT, 애니메이션 특화)으로 영상/이미지를 업스케일합니다. 완료 작업 카드의 “⬆ 업스케일”도 같은 배율로 실행됩니다."]],"es":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","Fotogramas IN/OUT + imágenes de referencia + un prompt: tela (MiniMax H3) en este PC con Windows genera tu video."],["Your theme is saved in this browser.","Tu tema se guarda en este navegador."],["Your language is saved in this browser.","Tu idioma se guarda en este navegador."],["Mio (full background, animates while generating)","Mio (fondo completo, se anima al generar)"],["Simple cyber (no character)","Ciber simple (sin personaje)"],["Bright & simple","Claro y simple"],["Matte black","Negro mate"],["saved in this browser","guardado en este navegador"],["Cyber (no character)","Ciber (sin personaje)"],["⚙ SETTINGS / Theme","⚙ AJUSTES / Tema"],["🌐 LANGUAGE","🌐 IDIOMA"],["Checking status…","Comprobando estado…"],["Input","Entrada"],["Output & Queue","Salida y cola"],["Normal (IN/OUT frame + reference images)","Normal (fotograma IN/OUT + referencias)"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 Bloqueo de identidad (fija rostro, pelo y cuerpo desde las referencias)"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V trazo de movimiento (1.º = video origen, resto = personajes)"],["1st: source motion video","1.º: video de movimiento origen"],["2nd onward: character images (max 8)","Desde el 2.º: imágenes de personaje (máx. 8)"],["Keep the source video audio","Mantener el audio del video origen"],["In each character description, write who in the source video they replace (e.g. ","En cada descripción escribe a quién del video origen reemplaza (ej. "],["IN frame","Fotograma IN"],["OUT frame","Fotograma OUT"],["Reference images (max 8)","Imágenes de referencia (máx. 8)"],["Normal = IN→OUT change, references guide the look","Normal = cambio IN→OUT, referencias guían el aspecto"],["Identity lock = strongly fix face, hair & body from reference #1","Identidad = fija rostro, pelo y cuerpo de la referencia n.º 1"],["V2V = trace the source motion & camera onto other characters","V2V = traza el movimiento y la cámara a otros personajes"],["#1 = identity lock","N.º 1 = bloqueo de identidad"],["Simple idea (optional)","Idea simple (opcional)"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","Ej.: Saluda sonriendo en un maid café y guiña al final. Cámara se acerca despacio."],["Conversion model (Ollama on this PC)","Modelo de conversión (Ollama en este PC)"],["Loading…","Cargando…"],["✨ Convert to prompt","✨ Convertir a prompt"],["Prompt (conversion result lands here; edit freely)","Prompt (el resultado aparece aquí; edítalo libremente)"],["Size","Tamaño"],["Duration (1–30 s)","Duración (1–30 s)"],["Seed","Semilla"],["▶ Generate","▶ Generar"],["➕ Add to queue","➕ Añadir a la cola"],["Convert & check","Convertir y revisar"],["Generate / queue","Generar / cola"],["Preview & download","Vista previa y descarga"],["Access key (for conversion & generation)","Clave de acceso (conversión y generación)"],["Enter the access key","Introduce la clave de acceso"],["Finished videos appear in the job cards below with","Los videos terminados aparecen en las tarjetas de abajo con"],["preview + download.","vista previa + descarga."],["Queue","Cola"],["Your jobs","Tus trabajos"],["Guide: ","Guía: "],["1024×576, ~5.2 s ≈ 130 s","1024×576, ~5,2 s ≈ 130 s"],["Generating","Generando"],["Converting prompt","Convirtiendo prompt"],["Idle — ready to generate","Libre: listo para generar"],["Status unavailable","Estado no disponible"],["Cannot reach the server","No se puede contactar el servidor"],["queue ","cola "],[" jobs"," trabajos"],["elapsed ","transcurrido "],["You can add jobs to the queue","Puedes añadir trabajos a la cola"],["Ollama is converting. You can still queue jobs.","Ollama está convirtiendo. Aún puedes encolar."],["Enter an idea first","Introduce primero una idea"],["Enter a prompt first","Introduce primero un prompt"],["Choose the source video first","Elige primero el video origen"],["Choose at least one character image","Elige al menos una imagen de personaje"],["No Ollama model found (auto-start will be tried on conversion)","No se encontró modelo Ollama (se intentará iniciar al convertir)"],["Could not list models (auto-start will be tried on conversion)","No se pudieron listar modelos (se intentará iniciar al convertir)"],["Converting… ","Convirtiendo… "],["first run takes longer to load the model","la primera vez tarda más en cargar el modelo"],["Conversion done (","Conversión lista ("],[" ). Check it, then press “▶ Generate”."," ). Revísala y pulsa «▶ Generar»."],["Conversion error: ","Error de conversión: "],["Cancel error: ","Error al cancelar: "],["Submit error: ","Error al enviar: "],["Queued. ","En cola. "],[" job(s) ahead (position "," trabajo(s) delante (posición "],["Generation started. You can queue more jobs while it runs.","Generación iniciada. Puedes encolar más mientras corre."],["Running","En ejecución"],["Waiting #","Esperando n.º "],["Cancelled","Cancelado"],["Cancel","Cancelar"],["Cancel this waiting job","Cancelar este trabajo en espera"],["Done","Listo"],["⬇ Download video","⬇ Descargar video"],["Log","Registro"],[" frames (24 fps)"," fotogramas (24 fps)"],[" character description (who they replace)"," descripción del personaje (a quién reemplaza)"],["e.g. the ","ej. the "],["this UI","esta UI"],["another tela","otro tela"],["Waiting to start","Esperando para empezar"],["Model loaded · generating","Modelo cargado · generando"],["Decoding","Decodificando"],["Loading model","Cargando modelo"],["Analyzing prompt","Analizando prompt"],["Waiting for external generation","Esperando generación externa"],["Waiting for external generation: ","Esperando generación externa: "],["External generation finished — starting now","Generación externa terminada: empezando"],["Identity-lock mode (Ref2VA, reference #1 = person)","Modo identidad (Ref2VA, referencia n.º 1 = persona)"],["Added identity-lock wording (face, hair length, body)","Texto de identidad añadido (rostro, largo de pelo, cuerpo)"],["Ollama model unloaded: ","Modelo Ollama descargado: "],["tela render started","tela render iniciado"],["Wrong access key","Clave de acceso incorrecta"],["Job not found","Trabajo no encontrado"],["Not finished yet","Aún no terminado"],["Not in the queue, so it cannot be cancelled","No está en la cola, no se puede cancelar"],["Broken JSON","JSON dañado"],["An idea is required","Se requiere una idea"],["Idea must be 4000 characters or less","La idea debe tener 4000 caracteres o menos"],["A prompt is required","Se requiere un prompt"],["V2V needs a source video first","V2V necesita primero un video origen"],["V2V needs at least one character image","V2V necesita al menos una imagen de personaje"],["Queue is full (max ","Cola llena (máx. "],["please wait a bit","espera un poco"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","No se puede conectar a Ollama. Inícialo en este PC y reintenta."],["Ollama returned an empty reply. Convert again.","Ollama devolvió una respuesta vacía. Convierte de nuevo."],[" is not on this PC. Available: "," no está en este PC. Disponible: "],["Model ","Modelo "],["tela exit code ","código de salida de tela "],[". Check the end of the log.",". Revisa el final del registro."],["Mode","Modo"],["Settings","Ajustes"],["💾 SAVE FOLDER","💾 CARPETA DE GUARDADO"],["Clear","Borrar"],["e.g. D:\\tela\\outputs (empty = job folder only)","ej. D:\\\\tela\\\\outputs (vacío = solo carpeta del trabajo)"],["Finished videos/images are also copied here (saved in this browser)","Los videos/imágenes terminados también se copian aquí (guardado en este navegador)"],["System","Sistema"],["Upscale","Ampliar"],["Video / image file","Archivo de video / imagen"],["Scale","Escala"],["Fit FHD (long edge 1920)","Ajustar FHD (lado largo 1920)"],["⬆ Upscale","⬆ Ampliar"],["Choose a video/image to upscale","Elige un video/imagen para ampliar"],["Upscale started","Ampliación iniciada"],["Preparing upscale","Preparando ampliación"],["Extracting frames","Extrayendo fotogramas"],["Upscaling","Ampliando"],["Re-encoding","Recodificando"],["Copied to save folder: ","Copiado a la carpeta de guardado: "],["Save-folder copy failed (job itself done): ","Falló la copia a la carpeta (el trabajo sí terminó): "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","Real-CUGAN no está en este PC. Revisa D:\\\\tela\\\\tools\\\\realcugan"],["Source finished job not found","Trabajo origen terminado no encontrado"],["Upscale source must be a video or image file","El origen debe ser video o imagen"],["File must be 200 MB or less","El archivo debe ser de 200 MB o menos"],["Invalid save-folder path","Ruta de carpeta no válida"],["Save folder must be an absolute path like D:\\tela\\outputs","La carpeta debe ser una ruta absoluta como D:\\\\tela\\\\outputs"],["Save folder cannot contain ..","La carpeta no puede contener .."],["Idle — ready","Libre: listo"],["Converting","Convirtiendo"],["⬇ Download image","⬇ Descargar imagen"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.",") Añadir ropa/pelo además de izquierda/derecha reduce confusiones. El prompt puede quedar vacío. La duración sigue al video origen."],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change."," (rostro, largo de pelo y cuerpo se mantienen); desde la 2.ª = ropa / objetos / fondo. Con fotogramas IN→OUT, el movimiento va hacia ese cambio."],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","La conversión corre en Ollama (LLM local) en este PC: nada sale fuera. El LLM se descarga de la VRAM al empezar la generación."],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s)."," (medido). Duraciones más largas tardan más y arriesgan más rotura (sobre todo más de 15 s)."],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","Incluso generando, añade el siguiente trabajo con «➕ Añadir a la cola»: corren en orden automáticamente (máx. 20 en espera, cancelables). Si ComfyUI u otro tela está ocupado, tu trabajo espera."],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","Últimos ~2 minutos (actualiza cada 2 s). GPU/VRAM se disparan al generar."],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","Amplía video/imágenes con Real-CUGAN (MIT, para anime). El botón «⬆ Ampliar» de una tarjeta terminada usa la misma escala."]],"fr":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","Images IN/OUT + images de référence + un prompt : tela (MiniMax H3) sur ce PC Windows génère votre vidéo."],["Your theme is saved in this browser.","Votre thème est enregistré dans ce navigateur."],["Your language is saved in this browser.","Votre langue est enregistrée dans ce navigateur."],["Mio (full background, animates while generating)","Mio (fond complet, animée pendant la génération)"],["Simple cyber (no character)","Cyber simple (sans personnage)"],["Bright & simple","Clair et simple"],["Matte black","Noir mat"],["saved in this browser","enregistré dans ce navigateur"],["Cyber (no character)","Cyber (sans personnage)"],["⚙ SETTINGS / Theme","⚙ RÉGLAGES / Thème"],["🌐 LANGUAGE","🌐 LANGUE"],["Checking status…","Vérification de l’état…"],["Input","Entrée"],["Output & Queue","Sortie et file"],["Normal (IN/OUT frame + reference images)","Normal (image IN/OUT + références)"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 Verrouillage d’identité (fixe visage, cheveux et corps depuis les références)"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V traçage de mouvement (1er = vidéo source, suite = personnages)"],["1st: source motion video","1er : vidéo de mouvement source"],["2nd onward: character images (max 8)","À partir du 2e : images de personnage (max 8)"],["Keep the source video audio","Conserver l’audio de la vidéo source"],["In each character description, write who in the source video they replace (e.g. ","Dans chaque description, écrivez qui dans la vidéo source il remplace (ex. "],["IN frame","Image IN"],["OUT frame","Image OUT"],["Reference images (max 8)","Images de référence (max 8)"],["Normal = IN→OUT change, references guide the look","Normal = changement IN→OUT, les références guident l’apparence"],["Identity lock = strongly fix face, hair & body from reference #1","Identité = fixe visage, cheveux et corps de la référence n°1"],["V2V = trace the source motion & camera onto other characters","V2V = trace le mouvement et la caméra sur d’autres personnages"],["#1 = identity lock","N°1 = verrouillage d’identité"],["Simple idea (optional)","Idée simple (optionnel)"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","Ex. : Elle salue en souriant dans un maid café et cligne de l’œil à la fin. Caméra qui avance lentement."],["Conversion model (Ollama on this PC)","Modèle de conversion (Ollama sur ce PC)"],["Loading…","Chargement…"],["✨ Convert to prompt","✨ Convertir en prompt"],["Prompt (conversion result lands here; edit freely)","Prompt (le résultat arrive ici ; modifiez librement)"],["Size","Taille"],["Duration (1–30 s)","Durée (1–30 s)"],["Seed","Graine"],["▶ Generate","▶ Générer"],["➕ Add to queue","➕ Ajouter à la file"],["Idea","Idée"],["Convert & check","Convertir et vérifier"],["Generate / queue","Générer / file"],["Preview & download","Aperçu et téléchargement"],["Access key (for conversion & generation)","Clé d’accès (conversion et génération)"],["Enter the access key","Entrez la clé d’accès"],["Finished videos appear in the job cards below with","Les vidéos terminées apparaissent dans les cartes ci-dessous avec"],["preview + download.","aperçu + téléchargement."],["Queue","File"],["Your jobs","Vos tâches"],["Guide: ","Repère : "],["1024×576, ~5.2 s ≈ 130 s","1024×576, ~5,2 s ≈ 130 s"],["Generating","Génération"],["Converting prompt","Conversion du prompt"],["Idle — ready to generate","Libre : prêt à générer"],["Status unavailable","État indisponible"],["Cannot reach the server","Impossible de joindre le serveur"],["queue ","file "],[" jobs"," tâches"],["elapsed ","écoulé "],["You can add jobs to the queue","Vous pouvez ajouter des tâches à la file"],["Ollama is converting. You can still queue jobs.","Ollama convertit. Vous pouvez encore mettre en file."],["Enter an idea first","Entrez d’abord une idée"],["Enter a prompt first","Entrez d’abord un prompt"],["Choose the source video first","Choisissez d’abord la vidéo source"],["Choose at least one character image","Choisissez au moins une image de personnage"],["No Ollama model found (auto-start will be tried on conversion)","Aucun modèle Ollama trouvé (démarrage auto tenté à la conversion)"],["Could not list models (auto-start will be tried on conversion)","Impossible de lister les modèles (démarrage auto tenté à la conversion)"],["Converting… ","Conversion… "],["first run takes longer to load the model","le premier lancement charge le modèle plus longtemps"],["Conversion done (","Conversion terminée ("],[" ). Check it, then press “▶ Generate”."," ). Vérifiez, puis appuyez sur « ▶ Générer »."],["Conversion error: ","Erreur de conversion : "],["Cancel error: ","Erreur d’annulation : "],["Submit error: ","Erreur d’envoi : "],["Queued. ","En file. "],[" job(s) ahead (position "," tâche(s) devant (position "],["Generation started. You can queue more jobs while it runs.","Génération démarrée. Vous pouvez en ajouter pendant l’exécution."],["Running","En cours"],["Waiting #","En attente n° "],["Cancelled","Annulé"],["Cancel","Annuler"],["Cancel this waiting job","Annuler cette tâche en attente"],["Done","Terminé"],["Error","Erreur"],["⬇ Download video","⬇ Télécharger la vidéo"],["Log","Journal"],[" frames (24 fps)"," images (24 ips)"],[" character description (who they replace)"," description du personnage (qui il remplace)"],["e.g. the ","ex. the "],["this UI","cette UI"],["another tela","un autre tela"],["Waiting to start","En attente de démarrage"],["Model loaded · generating","Modèle chargé · génération"],["Decoding","Décodage"],["Loading model","Chargement du modèle"],["Analyzing prompt","Analyse du prompt"],["Waiting for external generation","Attente de génération externe"],["Waiting for external generation: ","Attente de génération externe : "],["External generation finished — starting now","Génération externe terminée : démarrage"],["Identity-lock mode (Ref2VA, reference #1 = person)","Mode identité (Ref2VA, référence n°1 = personne)"],["Added identity-lock wording (face, hair length, body)","Texte d’identité ajouté (visage, longueur des cheveux, corps)"],["Ollama model unloaded: ","Modèle Ollama déchargé : "],["tela render started","tela render démarré"],["Wrong access key","Clé d’accès incorrecte"],["Job not found","Tâche introuvable"],["Not finished yet","Pas encore terminé"],["Not in the queue, so it cannot be cancelled","Pas dans la file, annulation impossible"],["Broken JSON","JSON endommagé"],["An idea is required","Une idée est requise"],["Idea must be 4000 characters or less","L’idée doit faire 4000 caractères maximum"],["A prompt is required","Un prompt est requis"],["V2V needs a source video first","V2V a d’abord besoin d’une vidéo source"],["V2V needs at least one character image","V2V a besoin d’au moins une image de personnage"],["Queue is full (max ","File pleine (max "],["please wait a bit","veuillez patienter"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","Impossible de se connecter à Ollama. Démarrez Ollama sur ce PC et réessayez."],["Ollama returned an empty reply. Convert again.","Ollama a renvoyé une réponse vide. Reconvertissez."],[" is not on this PC. Available: "," n’est pas sur ce PC. Disponible : "],["Model ","Modèle "],["tela exit code ","code de sortie tela "],[". Check the end of the log.",". Vérifiez la fin du journal."],["Settings","Réglages"],["💾 SAVE FOLDER","💾 DOSSIER D’ENREGISTREMENT"],["Clear","Effacer"],["e.g. D:\\tela\\outputs (empty = job folder only)","ex. D:\\\\tela\\\\outputs (vide = dossier de tâche uniquement)"],["Finished videos/images are also copied here (saved in this browser)","Les vidéos/images terminées sont aussi copiées ici (enregistré dans ce navigateur)"],["System","Système"],["Video / image file","Fichier vidéo / image"],["Scale","Échelle"],["Fit FHD (long edge 1920)","Ajuster FHD (grand côté 1920)"],["Choose a video/image to upscale","Choisissez une vidéo/image à upscaler"],["Upscale started","Upscale démarré"],["Preparing upscale","Préparation de l’upscale"],["Extracting frames","Extraction des images"],["Upscaling","Upscale en cours"],["Re-encoding","Réencodage"],["Copied to save folder: ","Copié dans le dossier d’enregistrement : "],["Save-folder copy failed (job itself done): ","Échec de copie vers le dossier (la tâche est terminée) : "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","Real-CUGAN n’est pas sur ce PC. Vérifiez D:\\\\tela\\\\tools\\\\realcugan"],["Source finished job not found","Tâche source terminée introuvable"],["Upscale source must be a video or image file","La source doit être une vidéo ou une image"],["File must be 200 MB or less","Le fichier doit faire 200 Mo maximum"],["Invalid save-folder path","Chemin de dossier invalide"],["Save folder must be an absolute path like D:\\tela\\outputs","Le dossier doit être un chemin absolu comme D:\\\\tela\\\\outputs"],["Save folder cannot contain ..","Le dossier ne peut pas contenir .."],["Idle — ready","Libre : prêt"],["Converting","Conversion"],["⬇ Download image","⬇ Télécharger l’image"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.",") Ajouter vêtements/cheveux en plus de gauche/droite réduit les confusions. Le prompt peut rester vide. La durée suit la vidéo source."],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change."," (visage, longueur des cheveux et corps conservés) ; dès la 2e = tenue / accessoires / fond. Avec IN→OUT, le mouvement va vers ce changement."],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","La conversion tourne sur Ollama (LLM local) sur ce PC — rien n’est envoyé dehors. Le LLM est déchargé de la VRAM au début de la génération."],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s)."," (mesuré). Plus c’est long, plus ça prend du temps et risque de se dégrader (surtout plus de 15 s)."],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","Même pendant la génération, ajoutez la tâche suivante avec « ➕ Ajouter à la file » : exécution automatique dans l’ordre (max 20 en attente, annulables). Si ComfyUI ou un autre tela est occupé, votre tâche attend."],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","Dernières ~2 minutes (mise à jour toutes les 2 s). GPU/VRAM grimpent pendant la génération."],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","Upscalez vidéo/images avec Real-CUGAN (MIT, optimisé anime). Le bouton « ⬆ Upscale » d’une carte terminée utilise la même échelle."]],"de":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","IN/OUT-Bild + Referenzbilder + ein Prompt — tela (MiniMax H3) auf diesem Windows-PC erzeugt dein Video."],["Your theme is saved in this browser.","Dein Theme wird in diesem Browser gespeichert."],["Your language is saved in this browser.","Deine Sprache wird in diesem Browser gespeichert."],["Mio (full background, animates while generating)","Mio (voller Hintergrund, animiert beim Generieren)"],["Simple cyber (no character)","Einfaches Cyber (ohne Figur)"],["Bright & simple","Hell und einfach"],["Pastel","Pastell"],["Matte black","Mattschwarz"],["saved in this browser","in diesem Browser gespeichert"],["Cyber (no character)","Cyber (ohne Figur)"],["⚙ SETTINGS / Theme","⚙ EINSTELLUNGEN / Theme"],["🌐 LANGUAGE","🌐 SPRACHE"],["Checking status…","Status wird geprüft…"],["Input","Eingabe"],["Output & Queue","Ausgabe und Warteschlange"],["Normal (IN/OUT frame + reference images)","Normal (IN/OUT-Bild + Referenzen)"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 Identitätssperre (Gesicht, Haar und Körper aus Referenzen fest fixieren)"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V-Bewegungstrace (1. = Quellvideo, Rest = Ersatzfiguren)"],["1st: source motion video","1.: Quell-Bewegungsvideo"],["2nd onward: character images (max 8)","Ab 2.: Figurenbilder (max. 8)"],["Keep the source video audio","Audio des Quellvideos behalten"],["In each character description, write who in the source video they replace (e.g. ","Schreibe in jede Figurenbeschreibung, wen im Quellvideo sie ersetzt (z. B. "],["IN frame","IN-Bild"],["OUT frame","OUT-Bild"],["Reference images (max 8)","Referenzbilder (max. 8)"],["Normal = IN→OUT change, references guide the look","Normal = Änderung IN→OUT, Referenzen leiten das Aussehen"],["Identity lock = strongly fix face, hair & body from reference #1","Identität = Gesicht, Haar und Körper von Referenz Nr. 1 fest fixieren"],["V2V = trace the source motion & camera onto other characters","V2V = Bewegung und Kamera auf andere Figuren übertragen"],["#1 = identity lock","Nr. 1 = Identitätssperre"],["Simple idea (optional)","Einfache Idee (optional)"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","Z. B.: Sie winkt lächelnd in einem Maid-Café und zwinkert am Ende. Kamera fährt langsam näher."],["Conversion model (Ollama on this PC)","Konvertierungsmodell (Ollama auf diesem PC)"],["Loading…","Laden…"],["✨ Convert to prompt","✨ In Prompt umwandeln"],["Prompt (conversion result lands here; edit freely)","Prompt (Ergebnis landet hier; frei bearbeiten)"],["Size","Größe"],["Duration (1–30 s)","Dauer (1–30 s)"],["▶ Generate","▶ Generieren"],["➕ Add to queue","➕ Zur Warteschlange"],["Idea","Idee"],["Convert & check","Umwandeln und prüfen"],["Generate / queue","Generieren / Warteschlange"],["Preview & download","Vorschau und Download"],["Access key (for conversion & generation)","Zugriffsschlüssel (Umwandlung und Generierung)"],["Enter the access key","Zugriffsschlüssel eingeben"],["Finished videos appear in the job cards below with","Fertige Videos erscheinen in den Jobkarten unten mit"],["preview + download.","Vorschau + Download."],["Queue","Warteschlange"],["Your jobs","Deine Jobs"],["Guide: ","Richtwert: "],["1024×576, ~5.2 s ≈ 130 s","1024×576, ~5,2 s ≈ 130 s"],["Generating","Generieren"],["Converting prompt","Prompt wird umgewandelt"],["Idle — ready to generate","Frei — bereit zum Generieren"],["Status unavailable","Status nicht verfügbar"],["Cannot reach the server","Server nicht erreichbar"],["queue ","Warteschlange "],[" jobs"," Jobs"],["elapsed ","vergangen "],["You can add jobs to the queue","Du kannst Jobs zur Warteschlange hinzufügen"],["Ollama is converting. You can still queue jobs.","Ollama wandelt um. Einreihen ist weiterhin möglich."],["Enter an idea first","Zuerst eine Idee eingeben"],["Enter a prompt first","Zuerst einen Prompt eingeben"],["Choose the source video first","Zuerst das Quellvideo wählen"],["Choose at least one character image","Mindestens ein Figurenbild wählen"],["No Ollama model found (auto-start will be tried on conversion)","Kein Ollama-Modell gefunden (Auto-Start wird bei Umwandlung versucht)"],["Could not list models (auto-start will be tried on conversion)","Modelle konnten nicht aufgelistet werden (Auto-Start wird versucht)"],["Converting… ","Umwandeln… "],["first run takes longer to load the model","erster Lauf lädt das Modell länger"],["Conversion done (","Umwandlung fertig ("],[" ). Check it, then press “▶ Generate”."," ). Prüfen, dann „▶ Generieren“ drücken."],["Conversion error: ","Umwandlungsfehler: "],["Cancel error: ","Abbruchfehler: "],["Submit error: ","Sendefehler: "],["Queued. ","Eingereiht. "],[" job(s) ahead (position "," Job(s) davor (Position "],["Generation started. You can queue more jobs while it runs.","Generierung gestartet. Du kannst währenddessen mehr einreihen."],["Running","Läuft"],["Waiting #","Warten Nr. "],["Cancelled","Abgebrochen"],["Cancel","Abbrechen"],["Cancel this waiting job","Diesen wartenden Job abbrechen"],["Done","Fertig"],["Error","Fehler"],["⬇ Download video","⬇ Video herunterladen"],[" frames (24 fps)"," Bilder (24 fps)"],[" character description (who they replace)"," Figurenbeschreibung (wen sie ersetzt)"],["e.g. the ","z. B. the "],["this UI","diese UI"],["another tela","ein anderes tela"],["Waiting to start","Warten auf Start"],["Model loaded · generating","Modell geladen · Generieren"],["Decoding","Dekodieren"],["Loading model","Modell wird geladen"],["Analyzing prompt","Prompt wird analysiert"],["Waiting for external generation","Warten auf externe Generierung"],["Waiting for external generation: ","Warten auf externe Generierung: "],["External generation finished — starting now","Externe Generierung fertig — startet jetzt"],["Identity-lock mode (Ref2VA, reference #1 = person)","Identitätsmodus (Ref2VA, Referenz Nr. 1 = Person)"],["Added identity-lock wording (face, hair length, body)","Identitätstext ergänzt (Gesicht, Haarlänge, Körper)"],["Ollama model unloaded: ","Ollama-Modell entladen: "],["tela render started","tela render gestartet"],["Wrong access key","Falscher Zugriffsschlüssel"],["Job not found","Job nicht gefunden"],["Not finished yet","Noch nicht fertig"],["Not in the queue, so it cannot be cancelled","Nicht in der Warteschlange, kann nicht abgebrochen werden"],["Broken JSON","JSON beschädigt"],["An idea is required","Eine Idee ist erforderlich"],["Idea must be 4000 characters or less","Idee darf höchstens 4000 Zeichen haben"],["A prompt is required","Ein Prompt ist erforderlich"],["V2V needs a source video first","V2V braucht zuerst ein Quellvideo"],["V2V needs at least one character image","V2V braucht mindestens ein Figurenbild"],["Queue is full (max ","Warteschlange voll (max. "],["please wait a bit","bitte kurz warten"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","Keine Verbindung zu Ollama. Ollama auf diesem PC starten und erneut versuchen."],["Ollama returned an empty reply. Convert again.","Ollama gab eine leere Antwort. Erneut umwandeln."],[" is not on this PC. Available: "," ist nicht auf diesem PC. Verfügbar: "],["Model ","Modell "],["tela exit code ","tela-Exitcode "],[". Check the end of the log.",". Ende des Logs prüfen."],["Mode","Modus"],["Settings","Einstellungen"],["💾 SAVE FOLDER","💾 SPEICHERORDNER"],["Clear","Leeren"],["e.g. D:\\tela\\outputs (empty = job folder only)","z. B. D:\\\\tela\\\\outputs (leer = nur Jobordner)"],["Finished videos/images are also copied here (saved in this browser)","Fertige Videos/Bilder werden auch hierher kopiert (in diesem Browser gespeichert)"],["Video / image file","Video- / Bilddatei"],["Scale","Skala"],["Fit FHD (long edge 1920)","FHD anpassen (lange Seite 1920)"],["Choose a video/image to upscale","Video/Bild zum Upscalen wählen"],["Upscale started","Upscale gestartet"],["Preparing upscale","Upscale wird vorbereitet"],["Extracting frames","Bilder werden extrahiert"],["Re-encoding","Neu kodieren"],["Copied to save folder: ","In Speicherordner kopiert: "],["Save-folder copy failed (job itself done): ","Kopie in Speicherordner fehlgeschlagen (Job selbst fertig): "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","Real-CUGAN ist nicht auf diesem PC. D:\\\\tela\\\\tools\\\\realcugan prüfen"],["Source finished job not found","Fertiger Quelljob nicht gefunden"],["Upscale source must be a video or image file","Upscale-Quelle muss Video- oder Bilddatei sein"],["File must be 200 MB or less","Datei darf höchstens 200 MB sein"],["Invalid save-folder path","Ungültiger Speicherordnerpfad"],["Save folder must be an absolute path like D:\\tela\\outputs","Speicherordner muss ein absoluter Pfad wie D:\\\\tela\\\\outputs sein"],["Save folder cannot contain ..","Speicherordner darf kein .. enthalten"],["Idle — ready","Frei — bereit"],["Converting","Umwandeln"],["⬇ Download image","⬇ Bild herunterladen"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.",") Kleidung/Haar zusätzlich zu links/rechts verringert Verwechslungen. Der Prompt darf leer bleiben. Die Dauer folgt dem Quellvideo."],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change."," (Gesicht, Haarlänge und Körper bleiben); ab Nr. 2 = Outfit / Requisiten / Hintergrund. Mit IN→OUT bewegt es sich auf diese Änderung zu."],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","Die Umwandlung läuft auf Ollama (lokales LLM) auf diesem PC — nichts wird nach außen gesendet. Das LLM wird bei Generierungsstart aus dem VRAM entladen."],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s)."," (gemessen). Längere Dauern brauchen mehr Zeit und riskieren mehr Zerfall (besonders über 15 s)."],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","Auch während der Generierung den nächsten Job mit „➕ Zur Warteschlange“ hinzufügen — Jobs laufen automatisch der Reihe nach (max. 20 wartend, abbrechbar). Wenn ComfyUI oder ein anderes tela beschäftigt ist, wartet dein Job."],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","Letzte ~2 Minuten (alle 2 s aktualisiert). GPU/VRAM steigen beim Generieren stark."],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","Video/Bilder mit Real-CUGAN (MIT, Anime-optimiert) upscalen. Die Schaltfläche „⬆ Upscale“ auf einer fertigen Jobkarte nutzt dieselbe Skala."]],"pt-BR":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","Quadros IN/OUT + imagens de referência + um prompt — o tela (MiniMax H3) neste PC Windows gera seu vídeo."],["Your theme is saved in this browser.","Seu tema é salvo neste navegador."],["Your language is saved in this browser.","Seu idioma é salvo neste navegador."],["Mio (full background, animates while generating)","Mio (fundo completo, anima ao gerar)"],["Simple cyber (no character)","Cyber simples (sem personagem)"],["Bright & simple","Claro e simples"],["Matte black","Preto fosco"],["saved in this browser","salvo neste navegador"],["Cyber (no character)","Cyber (sem personagem)"],["⚙ SETTINGS / Theme","⚙ CONFIGURAÇÕES / Tema"],["🌐 LANGUAGE","🌐 IDIOMA"],["Checking status…","Verificando status…"],["Input","Entrada"],["Output & Queue","Saída e fila"],["Normal (IN/OUT frame + reference images)","Normal (quadro IN/OUT + referências)"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 Trava de identidade (fixa rosto, cabelo e corpo das referências)"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V rastreio de movimento (1º = vídeo fonte, resto = personagens)"],["1st: source motion video","1º: vídeo de movimento fonte"],["2nd onward: character images (max 8)","Do 2º em diante: imagens de personagem (máx. 8)"],["Keep the source video audio","Manter o áudio do vídeo fonte"],["In each character description, write who in the source video they replace (e.g. ","Em cada descrição escreva quem no vídeo fonte ela substitui (ex. "],["IN frame","Quadro IN"],["OUT frame","Quadro OUT"],["Reference images (max 8)","Imagens de referência (máx. 8)"],["Normal = IN→OUT change, references guide the look","Normal = mudança IN→OUT, referências guiam o visual"],["Identity lock = strongly fix face, hair & body from reference #1","Identidade = fixa rosto, cabelo e corpo da referência nº 1"],["V2V = trace the source motion & camera onto other characters","V2V = rastreia movimento e câmera para outros personagens"],["#1 = identity lock","Nº 1 = trava de identidade"],["Simple idea (optional)","Ideia simples (opcional)"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","Ex.: Ela acena sorrindo num maid café e pisca no fim. Câmera aproxima devagar."],["Conversion model (Ollama on this PC)","Modelo de conversão (Ollama neste PC)"],["Loading…","Carregando…"],["✨ Convert to prompt","✨ Converter em prompt"],["Prompt (conversion result lands here; edit freely)","Prompt (o resultado vem aqui; edite livremente)"],["Size","Tamanho"],["Duration (1–30 s)","Duração (1–30 s)"],["▶ Generate","▶ Gerar"],["➕ Add to queue","➕ Adicionar à fila"],["Idea","Ideia"],["Convert & check","Converter e conferir"],["Generate / queue","Gerar / fila"],["Preview & download","Prévia e download"],["Access key (for conversion & generation)","Chave de acesso (conversão e geração)"],["Enter the access key","Digite a chave de acesso"],["Finished videos appear in the job cards below with","Vídeos prontos aparecem nos cartões abaixo com"],["preview + download.","prévia + download."],["Queue","Fila"],["Your jobs","Seus trabalhos"],["Guide: ","Referência: "],["1024×576, ~5.2 s ≈ 130 s","1024×576, ~5,2 s ≈ 130 s"],["Generating","Gerando"],["Converting prompt","Convertendo prompt"],["Idle — ready to generate","Livre — pronto para gerar"],["Status unavailable","Status indisponível"],["Cannot reach the server","Não foi possível alcançar o servidor"],["queue ","fila "],[" jobs"," trabalhos"],["elapsed ","decorrido "],["You can add jobs to the queue","Você pode adicionar trabalhos à fila"],["Ollama is converting. You can still queue jobs.","Ollama está convertendo. Ainda dá para enfileirar."],["Enter an idea first","Digite primeiro uma ideia"],["Enter a prompt first","Digite primeiro um prompt"],["Choose the source video first","Escolha primeiro o vídeo fonte"],["Choose at least one character image","Escolha pelo menos uma imagem de personagem"],["No Ollama model found (auto-start will be tried on conversion)","Nenhum modelo Ollama encontrado (início automático será tentado)"],["Could not list models (auto-start will be tried on conversion)","Não foi possível listar modelos (início automático será tentado)"],["Converting… ","Convertendo… "],["first run takes longer to load the model","a primeira vez demora mais para carregar o modelo"],["Conversion done (","Conversão pronta ("],[" ). Check it, then press “▶ Generate”."," ). Confira e aperte “▶ Gerar”."],["Conversion error: ","Erro de conversão: "],["Cancel error: ","Erro ao cancelar: "],["Submit error: ","Erro ao enviar: "],["Queued. ","Na fila. "],[" job(s) ahead (position "," trabalho(s) na frente (posição "],["Generation started. You can queue more jobs while it runs.","Geração iniciada. Você pode enfileirar mais enquanto roda."],["Running","Executando"],["Waiting #","Aguardando nº "],["Cancelled","Cancelado"],["Cancel","Cancelar"],["Cancel this waiting job","Cancelar este trabalho em espera"],["Done","Pronto"],["Error","Erro"],["⬇ Download video","⬇ Baixar vídeo"],[" frames (24 fps)"," quadros (24 fps)"],[" character description (who they replace)"," descrição do personagem (quem substitui)"],["e.g. the ","ex. the "],["this UI","esta UI"],["another tela","outro tela"],["Waiting to start","Aguardando início"],["Model loaded · generating","Modelo carregado · gerando"],["Decoding","Decodificando"],["Loading model","Carregando modelo"],["Analyzing prompt","Analisando prompt"],["Waiting for external generation","Aguardando geração externa"],["Waiting for external generation: ","Aguardando geração externa: "],["External generation finished — starting now","Geração externa terminou — começando"],["Identity-lock mode (Ref2VA, reference #1 = person)","Modo identidade (Ref2VA, referência nº 1 = pessoa)"],["Added identity-lock wording (face, hair length, body)","Texto de identidade adicionado (rosto, comprimento do cabelo, corpo)"],["Ollama model unloaded: ","Modelo Ollama descarregado: "],["tela render started","tela render iniciado"],["Wrong access key","Chave de acesso incorreta"],["Job not found","Trabalho não encontrado"],["Not finished yet","Ainda não terminou"],["Not in the queue, so it cannot be cancelled","Não está na fila, não pode cancelar"],["Broken JSON","JSON danificado"],["An idea is required","Uma ideia é necessária"],["Idea must be 4000 characters or less","A ideia deve ter até 4000 caracteres"],["A prompt is required","Um prompt é necessário"],["V2V needs a source video first","V2V precisa primeiro de um vídeo fonte"],["V2V needs at least one character image","V2V precisa de pelo menos uma imagem de personagem"],["Queue is full (max ","Fila cheia (máx. "],["please wait a bit","aguarde um pouco"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","Não foi possível conectar ao Ollama. Inicie o Ollama neste PC e tente de novo."],["Ollama returned an empty reply. Convert again.","Ollama retornou resposta vazia. Converta de novo."],[" is not on this PC. Available: "," não está neste PC. Disponível: "],["Model ","Modelo "],["tela exit code ","código de saída do tela "],[". Check the end of the log.",". Verifique o fim do log."],["Mode","Modo"],["Settings","Configurações"],["💾 SAVE FOLDER","💾 PASTA DE SALVAMENTO"],["Clear","Limpar"],["e.g. D:\\tela\\outputs (empty = job folder only)","ex. D:\\\\tela\\\\outputs (vazio = só pasta do trabalho)"],["Finished videos/images are also copied here (saved in this browser)","Vídeos/imagens prontos também são copiados para cá (salvo neste navegador)"],["System","Sistema"],["Video / image file","Arquivo de vídeo / imagem"],["Scale","Escala"],["Fit FHD (long edge 1920)","Ajustar FHD (lado maior 1920)"],["Choose a video/image to upscale","Escolha um vídeo/imagem para upscale"],["Upscale started","Upscale iniciado"],["Preparing upscale","Preparando upscale"],["Extracting frames","Extraindo quadros"],["Upscaling","Fazendo upscale"],["Re-encoding","Recodificando"],["Copied to save folder: ","Copiado para a pasta de salvamento: "],["Save-folder copy failed (job itself done): ","Falha ao copiar para a pasta (o trabalho terminou): "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","Real-CUGAN não está neste PC. Verifique D:\\\\tela\\\\tools\\\\realcugan"],["Source finished job not found","Trabalho fonte pronto não encontrado"],["Upscale source must be a video or image file","A fonte do upscale deve ser vídeo ou imagem"],["File must be 200 MB or less","O arquivo deve ter até 200 MB"],["Invalid save-folder path","Caminho da pasta inválido"],["Save folder must be an absolute path like D:\\tela\\outputs","A pasta deve ser caminho absoluto como D:\\\\tela\\\\outputs"],["Save folder cannot contain ..","A pasta não pode conter .."],["Idle — ready","Livre — pronto"],["Converting","Convertendo"],["⬇ Download image","⬇ Baixar imagem"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.",") Adicionar roupa/cabelo além de esquerda/direita reduz confusões. O prompt pode ficar vazio. A duração segue o vídeo fonte."],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change."," (rosto, comprimento do cabelo e corpo mantidos); da 2ª em diante = roupa / objetos / fundo. Com quadros IN→OUT, o movimento vai para essa mudança."],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","A conversão roda no Ollama (LLM local) neste PC — nada é enviado para fora. O LLM é descarregado da VRAM quando a geração começa."],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s)."," (medido). Durações maiores levam mais tempo e arriscam mais quebra (especialmente acima de 15 s)."],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","Mesmo gerando, adicione o próximo trabalho com “➕ Adicionar à fila” — eles rodam automaticamente em ordem (máx. 20 aguardando, canceláveis). Se o ComfyUI ou outro tela estiver ocupado, seu trabalho espera."],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","Últimos ~2 minutos (atualiza a cada 2 s). GPU/VRAM disparam ao gerar."],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","Faça upscale de vídeo/imagens com Real-CUGAN (MIT, ajustado para anime). O botão “⬆ Upscale” num cartão pronto usa a mesma escala."]],"ru":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","IN/OUT кадр + референсные изображения + промпт — tela (MiniMax H3) на этом Windows-ПК создаёт ваше видео."],["Your theme is saved in this browser.","Тема сохранена в этом браузере."],["Your language is saved in this browser.","Язык сохранён в этом браузере."],["Mio (full background, animates while generating)","Mio (полный фон, анимация при генерации)"],["Simple cyber (no character)","Простой кибер (без персонажа)"],["Bright & simple","Светлый и простой"],["Pastel","Пастель"],["Matte black","Матовый чёрный"],["saved in this browser","сохранено в этом браузере"],["Cyber (no character)","Кибер (без персонажа)"],["Noir","Нуар"],["⚙ SETTINGS / Theme","⚙ НАСТРОЙКИ / Тема"],["🌐 LANGUAGE","🌐 ЯЗЫК"],["Checking status…","Проверка статуса…"],["Input","Вход"],["Prompt","Промпт"],["Output & Queue","Вывод и очередь"],["Normal (IN/OUT frame + reference images)","Обычный (IN/OUT кадр + референсы)"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 Фиксация личности (жёстко фиксирует лицо, волосы и тело по референсам)"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V трейс движения (1-й = исходное видео, остальные = персонажи)"],["1st: source motion video","1-й: исходное видео движения"],["2nd onward: character images (max 8)","Со 2-го: изображения персонажей (макс. 8)"],["Keep the source video audio","Сохранить аудио исходного видео"],["In each character description, write who in the source video they replace (e.g. ","В каждом описании напишите, кого в исходном видео он заменяет (напр. "],["IN frame","IN кадр"],["OUT frame","OUT кадр"],["Reference images (max 8)","Референсные изображения (макс. 8)"],["Normal = IN→OUT change, references guide the look","Обычный = изменение IN→OUT, референсы задают вид"],["Identity lock = strongly fix face, hair & body from reference #1","Личность = жёстко фиксирует лицо, волосы и тело референса №1"],["V2V = trace the source motion & camera onto other characters","V2V = переносит движение и камеру на других персонажей"],["#1 = identity lock","№1 = фиксация личности"],["Simple idea (optional)","Простая идея (необязательно)"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","Напр.: Она улыбаясь машет в мейд-кафе и подмигивает в конце. Камера медленно приближается."],["Conversion model (Ollama on this PC)","Модель конвертации (Ollama на этом ПК)"],["Loading…","Загрузка…"],["✨ Convert to prompt","✨ Преобразовать в промпт"],["Prompt (conversion result lands here; edit freely)","Промпт (результат появится здесь; редактируйте свободно)"],["Size","Размер"],["Duration (1–30 s)","Длительность (1–30 с)"],["Seed","Сид"],["▶ Generate","▶ Сгенерировать"],["➕ Add to queue","➕ В очередь"],["Idea","Идея"],["Convert & check","Преобразовать и проверить"],["Generate / queue","Генерация / очередь"],["Preview & download","Предпросмотр и скачивание"],["Access key (for conversion & generation)","Ключ доступа (конвертация и генерация)"],["Enter the access key","Введите ключ доступа"],["Finished videos appear in the job cards below with","Готовые видео появятся в карточках ниже с"],["preview + download.","предпросмотром + скачиванием."],["Queue","Очередь"],["Your jobs","Ваши задачи"],["Guide: ","Ориентир: "],["1024×576, ~5.2 s ≈ 130 s","1024×576, ~5,2 с ≈ 130 с"],["Generating","Генерация"],["Converting prompt","Конвертация промпта"],["Idle — ready to generate","Свободно — готово к генерации"],["Status unavailable","Статус недоступен"],["Cannot reach the server","Сервер недоступен"],["queue ","очередь "],[" jobs"," задач"],["elapsed ","прошло "],[" s"," с"],["You can add jobs to the queue","Можно добавлять задачи в очередь"],["Ollama is converting. You can still queue jobs.","Ollama конвертирует. В очередь ставить можно."],["Enter an idea first","Сначала введите идею"],["Enter a prompt first","Сначала введите промпт"],["Choose the source video first","Сначала выберите исходное видео"],["Choose at least one character image","Выберите хотя бы одно изображение персонажа"],["No Ollama model found (auto-start will be tried on conversion)","Модель Ollama не найдена (при конвертации попробуем автозапуск)"],["Could not list models (auto-start will be tried on conversion)","Не удалось получить список моделей (попробуем автозапуск)"],["Converting… ","Конвертация… "],["first run takes longer to load the model","первый запуск дольше грузит модель"],["Conversion done (","Конвертация готова ("],[" ). Check it, then press “▶ Generate”."," ). Проверьте и нажмите «▶ Сгенерировать»."],["Conversion error: ","Ошибка конвертации: "],["Cancel error: ","Ошибка отмены: "],["Submit error: ","Ошибка отправки: "],["Queued. ","В очереди. "],[" job(s) ahead (position "," задач впереди (позиция "],["Generation started. You can queue more jobs while it runs.","Генерация началась. Можно добавлять ещё во время работы."],["Running","Выполняется"],["Waiting #","Ожидание №"],["Cancelled","Отменено"],["Cancel","Отменить"],["Cancel this waiting job","Отменить эту ожидающую задачу"],["Done","Готово"],["Error","Ошибка"],["⬇ Download video","⬇ Скачать видео"],["Log","Лог"],[" frames (24 fps)"," кадров (24 fps)"],[" character description (who they replace)"," описание персонажа (кого заменяет)"],["e.g. the ","напр. the "],["this UI","этот UI"],["another tela","другой tela"],["Waiting to start","Ожидание старта"],["Model loaded · generating","Модель загружена · генерация"],["Decoding","Декодирование"],["Loading model","Загрузка модели"],["Analyzing prompt","Анализ промпта"],["Waiting for external generation","Ожидание внешней генерации"],["Waiting for external generation: ","Ожидание внешней генерации: "],["External generation finished — starting now","Внешняя генерация завершена — начинаем"],["Identity-lock mode (Ref2VA, reference #1 = person)","Режим личности (Ref2VA, референс №1 = человек)"],["Added identity-lock wording (face, hair length, body)","Добавлен текст фиксации личности (лицо, длина волос, тело)"],["Ollama model unloaded: ","Модель Ollama выгружена: "],["tela render started","tela render запущен"],["Wrong access key","Неверный ключ доступа"],["Job not found","Задача не найдена"],["Not finished yet","Ещё не готово"],["Not in the queue, so it cannot be cancelled","Не в очереди, отменить нельзя"],["Broken JSON","JSON повреждён"],["An idea is required","Нужна идея"],["Idea must be 4000 characters or less","Идея должна быть не длиннее 4000 символов"],["A prompt is required","Нужен промпт"],["V2V needs a source video first","V2V сначала нужно исходное видео"],["V2V needs at least one character image","V2V нужно хотя бы одно изображение персонажа"],["Queue is full (max ","Очередь полна (макс. "],["please wait a bit","подождите немного"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","Не удаётся подключиться к Ollama. Запустите Ollama на этом ПК и повторите."],["Ollama returned an empty reply. Convert again.","Ollama вернул пустой ответ. Конвертируйте снова."],[" is not on this PC. Available: "," нет на этом ПК. Доступно: "],["Model ","Модель "],["tela exit code ","код выхода tela "],[". Check the end of the log.",". Проверьте конец лога."],["Mode","Режим"],["Settings","Настройки"],["💾 SAVE FOLDER","💾 ПАПКА СОХРАНЕНИЯ"],["Clear","Очистить"],["e.g. D:\\tela\\outputs (empty = job folder only)","напр. D:\\\\tela\\\\outputs (пусто = только папка задачи)"],["Finished videos/images are also copied here (saved in this browser)","Готовые видео/изображения также копируются сюда (сохранено в этом браузере)"],["System","Система"],["Upscale","Апскейл"],["Video / image file","Видео / файл изображения"],["Scale","Масштаб"],["Fit FHD (long edge 1920)","Подогнать FHD (длинная сторона 1920)"],["⬆ Upscale","⬆ Апскейл"],["Choose a video/image to upscale","Выберите видео/изображение для апскейла"],["Upscale started","Апскейл начался"],["Preparing upscale","Подготовка апскейла"],["Extracting frames","Извлечение кадров"],["Upscaling","Апскейл"],["Re-encoding","Перекодирование"],["Copied to save folder: ","Скопировано в папку сохранения: "],["Save-folder copy failed (job itself done): ","Копирование в папку не удалось (сама задача готова): "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","Real-CUGAN нет на этом ПК. Проверьте D:\\\\tela\\\\tools\\\\realcugan"],["Source finished job not found","Готовая исходная задача не найдена"],["Upscale source must be a video or image file","Источник апскейла должен быть видео или изображением"],["File must be 200 MB or less","Файл должен быть не больше 200 МБ"],["Invalid save-folder path","Недопустимый путь папки сохранения"],["Save folder must be an absolute path like D:\\tela\\outputs","Папка должна быть абсолютным путём вроде D:\\\\tela\\\\outputs"],["Save folder cannot contain ..","Папка не может содержать .."],["Idle — ready","Свободно — готово"],["Converting","Конвертация"],["⬇ Download image","⬇ Скачать изображение"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.",") Добавление одежды/волос помимо слева/справа уменьшает путаницу. Промпт можно оставить пустым. Длительность следует исходному видео."],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change."," (лицо, длина волос и тело сохраняются); со 2-го = наряд / реквизит / фон. С кадрами IN→OUT движение идёт к этому изменению."],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","Конвертация работает на Ollama (локальная LLM) на этом ПК — ничего не отправляется наружу. LLM выгружается из VRAM при старте генерации."],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s)."," (измерено). Большая длительность занимает больше времени и рискованнее по развалу (особенно свыше 15 с)."],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","Даже во время генерации добавляйте следующую задачу через «➕ В очередь» — задачи идут автоматически по порядку (макс. 20 в ожидании, можно отменять). Если ComfyUI или другой tela занят, ваша задача подождёт."],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","Последние ~2 минуты (обновление каждые 2 с). GPU/VRAM резко растут при генерации."],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","Апскейл видео/изображений через Real-CUGAN (MIT, для аниме). Кнопка «⬆ Апскейл» на готовой карточке использует тот же масштаб."]],"ar":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","إطار IN/OUT + صور مرجعية + موجّه — tela (MiniMax H3) على كمبيوتر Windows هذا يولّد الفيديو."],["Your theme is saved in this browser.","تم حفظ السمة في هذا المتصفح."],["Your language is saved in this browser.","تم حفظ اللغة في هذا المتصفح."],["Mio (full background, animates while generating)","Mio (خلفية كاملة، تتحرك أثناء التوليد)"],["Simple cyber (no character)","سايبر بسيط (بدون شخصية)"],["Bright & simple","فاتح وبسيط"],["Pastel","باستيل"],["Matte black","أسود مطفي"],["saved in this browser","محفوظ في هذا المتصفح"],["Cyber (no character)","سايبر (بدون شخصية)"],["Noir","أسود"],["⚙ SETTINGS / Theme","⚙ الإعدادات / السمة"],["🌐 LANGUAGE","🌐 اللغة"],["Checking status…","جارٍ فحص الحالة…"],["Input","الإدخال"],["Prompt","الموجّه"],["Output & Queue","الإخراج وقائمة الانتظار"],["Normal (IN/OUT frame + reference images)","عادي (إطار IN/OUT + مراجع)"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 قفل الهوية (يثبّت الوجه والشعر والجسم من المراجع بقوة)"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V تتبع الحركة (الأول = فيديو المصدر، الباقي = شخصيات بديلة)"],["1st: source motion video","الأول: فيديو حركة المصدر"],["2nd onward: character images (max 8)","من الثاني: صور الشخصيات (حتى 8)"],["Keep the source video audio","الاحتفاظ بصوت فيديو المصدر"],["In each character description, write who in the source video they replace (e.g. ","في كل وصف شخصية اكتب من يستبدله في فيديو المصدر (مثال "],["IN frame","إطار IN"],["OUT frame","إطار OUT"],["Reference images (max 8)","صور مرجعية (حتى 8)"],["Normal = IN→OUT change, references guide the look","عادي = تغير IN→OUT، المراجع توجه المظهر"],["Identity lock = strongly fix face, hair & body from reference #1","الهوية = يثبّت وجه وشعر وجسم المرجع رقم 1 بقوة"],["V2V = trace the source motion & camera onto other characters","V2V = يتتبع الحركة والكاميرا إلى شخصيات أخرى"],["#1 = identity lock","رقم 1 = قفل الهوية"],["Simple idea (optional)","فكرة بسيطة (اختياري)"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","مثال: تلوّح مبتسمة في مقهى خادمات وتغمز في النهاية. الكاميرا تقترب ببطء."],["Conversion model (Ollama on this PC)","نموذج التحويل (Ollama على هذا الكمبيوتر)"],["Loading…","جارٍ التحميل…"],["✨ Convert to prompt","✨ تحويل إلى موجّه"],["Prompt (conversion result lands here; edit freely)","الموجّه (تظهر نتيجة التحويل هنا؛ حرّر بحرية)"],["Size","الحجم"],["Duration (1–30 s)","المدة (1–30 ث)"],["Seed","البذرة"],["▶ Generate","▶ توليد"],["➕ Add to queue","➕ إضافة إلى الانتظار"],["Idea","الفكرة"],["Convert & check","تحويل وفحص"],["Generate / queue","توليد / انتظار"],["Preview & download","معاينة وتنزيل"],["Access key (for conversion & generation)","مفتاح الوصول (للتحويل والتوليد)"],["Enter the access key","أدخل مفتاح الوصول"],["Finished videos appear in the job cards below with","تظهر الفيديوهات المنتهية في بطاقات المهام أدناه مع"],["preview + download.","معاينة + تنزيل."],["Queue","الانتظار"],["Your jobs","مهامك"],["Guide: ","دليل: "],["1024×576, ~5.2 s ≈ 130 s","1024×576، ~5.2 ث ≈ 130 ث"],["Generating","جارٍ التوليد"],["Converting prompt","جارٍ تحويل الموجّه"],["Idle — ready to generate","خامل — جاهز للتوليد"],["Status unavailable","الحالة غير متاحة"],["Cannot reach the server","تعذر الوصول إلى الخادم"],["queue ","انتظار "],[" jobs"," مهام"],["elapsed ","منقضي "],[" s"," ث"],["You can add jobs to the queue","يمكنك إضافة مهام إلى الانتظار"],["Ollama is converting. You can still queue jobs.","Ollama يحوّل الآن. يمكنك الإضافة إلى الانتظار."],["Enter an idea first","أدخل فكرة أولاً"],["Enter a prompt first","أدخل موجّهًا أولاً"],["Choose the source video first","اختر فيديو المصدر أولاً"],["Choose at least one character image","اختر صورة شخصية واحدة على الأقل"],["No Ollama model found (auto-start will be tried on conversion)","لم يتم العثور على نموذج Ollama (سيُحاول البدء التلقائي عند التحويل)"],["Could not list models (auto-start will be tried on conversion)","تعذر سرد النماذج (سيُحاول البدء التلقائي)"],["Converting… ","جارٍ التحويل… "],["first run takes longer to load the model","التشغيل الأول يستغرق تحميل النموذج وقتًا أطول"],["Conversion done (","اكتمل التحويل ("],[" ). Check it, then press “▶ Generate”."," ). افحص ثم اضغط «▶ توليد»."],["Conversion error: ","خطأ تحويل: "],["Cancel error: ","خطأ إلغاء: "],["Submit error: ","خطأ إرسال: "],["Queued. ","في الانتظار. "],[" job(s) ahead (position "," مهمة أمامك (الموضع "],["Generation started. You can queue more jobs while it runs.","بدأ التوليد. يمكنك إضافة المزيد أثناء التشغيل."],["Running","قيد التشغيل"],["Waiting #","انتظار رقم "],["Cancelled","تم الإلغاء"],["Cancel","إلغاء"],["Cancel this waiting job","إلغاء مهمة الانتظار هذه"],["Done","تم"],["Error","خطأ"],["⬇ Download video","⬇ تنزيل الفيديو"],["Log","السجل"],[" frames (24 fps)"," إطار (24 إطار/ث)"],[" character description (who they replace)"," وصف الشخصية (من يستبدله)"],["e.g. the ","مثال the "],["this UI","هذه الواجهة"],["another tela","tela آخر"],["Waiting to start","انتظار البدء"],["Model loaded · generating","تم تحميل النموذج · جارٍ التوليد"],["Decoding","فك الترميز"],["Loading model","تحميل النموذج"],["Analyzing prompt","تحليل الموجّه"],["Waiting for external generation","انتظار توليد خارجي"],["Waiting for external generation: ","انتظار توليد خارجي: "],["External generation finished — starting now","انتهى التوليد الخارجي — البدء الآن"],["Identity-lock mode (Ref2VA, reference #1 = person)","وضع الهوية (Ref2VA، المرجع رقم 1 = الشخص)"],["Added identity-lock wording (face, hair length, body)","أُضيف نص قفل الهوية (الوجه، طول الشعر، الجسم)"],["Ollama model unloaded: ","تم تفريغ نموذج Ollama: "],["tela render started","بدأ tela render"],["Wrong access key","مفتاح وصول خاطئ"],["Job not found","المهمة غير موجودة"],["Not finished yet","لم ينتهِ بعد"],["Not in the queue, so it cannot be cancelled","ليس في الانتظار، لا يمكن الإلغاء"],["Broken JSON","JSON تالف"],["An idea is required","الفكرة مطلوبة"],["Idea must be 4000 characters or less","يجب أن تكون الفكرة 4000 حرف أو أقل"],["A prompt is required","الموجّه مطلوب"],["V2V needs a source video first","V2V يحتاج فيديو مصدر أولاً"],["V2V needs at least one character image","V2V يحتاج صورة شخصية واحدة على الأقل"],["Queue is full (max ","الانتظار ممتلئ (حد أقصى "],["please wait a bit","انتظر قليلاً"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","تعذر الاتصال بـ Ollama. شغّل Ollama على هذا الكمبيوتر وحاول مجددًا."],["Ollama returned an empty reply. Convert again.","أعاد Ollama ردًا فارغًا. حوّل مجددًا."],[" is not on this PC. Available: "," غير موجود على هذا الكمبيوتر. المتاح: "],["Model ","النموذج "],["tela exit code ","رمز خروج tela "],[". Check the end of the log.",". افحص نهاية السجل."],["Mode","الوضع"],["Settings","الإعدادات"],["💾 SAVE FOLDER","💾 مجلد الحفظ"],["Clear","مسح"],["e.g. D:\\tela\\outputs (empty = job folder only)","مثال D:\\\\tela\\\\outputs (فارغ = مجلد المهمة فقط)"],["Finished videos/images are also copied here (saved in this browser)","تُنسخ الفيديوهات/الصور المنتهية إلى هنا أيضًا (محفوظ في هذا المتصفح)"],["System","النظام"],["Upscale","تكبير"],["Video / image file","ملف فيديو / صورة"],["Scale","المقياس"],["Fit FHD (long edge 1920)","ملاءمة FHD (الحافة الطويلة 1920)"],["⬆ Upscale","⬆ تكبير"],["Choose a video/image to upscale","اختر فيديو/صورة للتكبير"],["Upscale started","بدأ التكبير"],["Preparing upscale","تحضير التكبير"],["Extracting frames","استخراج الإطارات"],["Upscaling","جارٍ التكبير"],["Re-encoding","إعادة الترميز"],["Copied to save folder: ","نُسخ إلى مجلد الحفظ: "],["Save-folder copy failed (job itself done): ","فشل النسخ إلى مجلد الحفظ (المهمة نفسها تمت): "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","Real-CUGAN غير موجود على هذا الكمبيوتر. افحص D:\\\\tela\\\\tools\\\\realcugan"],["Source finished job not found","لم يتم العثور على مهمة مصدر منتهية"],["Upscale source must be a video or image file","يجب أن يكون مصدر التكبير فيديو أو صورة"],["File must be 200 MB or less","يجب أن يكون الملف 200 MB أو أقل"],["Invalid save-folder path","مسار مجلد الحفظ غير صالح"],["Save folder must be an absolute path like D:\\tela\\outputs","يجب أن يكون مجلد الحفظ مسارًا مطلقًا مثل D:\\\\tela\\\\outputs"],["Save folder cannot contain ..","لا يمكن أن يحتوي مجلد الحفظ على .."],["Idle — ready","خامل — جاهز"],["Converting","جارٍ التحويل"],["⬇ Download image","⬇ تنزيل الصورة"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.",") إضافة تفاصيل الملابس/الشعر بجانب اليسار/اليمين تقلل الخلط. يمكن ترك الموجّه فارغًا. المدة تتبع فيديو المصدر."],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change."," (يُحتفظ بالوجه وطول الشعر والجسم)؛ من الثاني = الملابس / الأدوات / الخلفية. مع إطاري IN→OUT تتجه الحركة نحو ذلك التغير."],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","يعمل التحويل على Ollama (نموذج لغوي محلي) على هذا الكمبيوتر — لا يُرسل شيء للخارج. يُفرّغ النموذج من VRAM عند بدء التوليد."],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s)."," (مقاس). المدد الأطول تستغرق وقتًا أكثر وتخاطر بانهيار أكبر (خاصة فوق 15 ث)."],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","حتى أثناء التوليد، أضف المهمة التالية بـ«➕ إضافة إلى الانتظار» — تعمل المهام تلقائيًا بالترتيب (حتى 20 انتظارًا، قابلة للإلغاء). إذا كان ComfyUI أو tela آخر مشغولاً، تنتظر مهمتك."],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","آخر ~دقيقتين (تحديث كل ثانيتين). يقفز GPU/VRAM أثناء التوليد."],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","كبّر الفيديو/الصور بـ Real-CUGAN (MIT، مهيأ للأنمي). زر «⬆ تكبير» على بطاقة منتهية يستخدم نفس المقياس."]],"hi":[["IN/OUT frames + reference images + a prompt — tela (MiniMax H3) on this Windows PC generates your video.","IN/OUT फ्रेम + संदर्भ छवियाँ + प्रॉम्प्ट — इस Windows PC पर tela (MiniMax H3) आपका वीडियो बनाता है।"],["Your theme is saved in this browser.","आपकी थीम इस ब्राउज़र में सहेजी गई है।"],["Your language is saved in this browser.","आपकी भाषा इस ब्राउज़र में सहेजी गई है।"],["Mio (full background, animates while generating)","Mio (पूरी पृष्ठभूमि, जनरेट करते समय एनिमेट)"],["Simple cyber (no character)","सरल साइबर (कोई कैरेक्टर नहीं)"],["Bright & simple","हल्का और सरल"],["Pastel","पेस्टल"],["Matte black","मैट काला"],["saved in this browser","इस ब्राउज़र में सहेजा गया"],["Cyber (no character)","साइबर (कोई कैरेक्टर नहीं)"],["Noir","नोयर"],["⚙ SETTINGS / Theme","⚙ सेटिंग्स / थीम"],["🌐 LANGUAGE","🌐 भाषा"],["Checking status…","स्थिति जाँच रहे हैं…"],["Input","इनपुट"],["Prompt","प्रॉम्प्ट"],["Output & Queue","आउटपुट और कतार"],["Normal (IN/OUT frame + reference images)","सामान्य (IN/OUT फ्रेम + संदर्भ)"],["🧑 Identity lock (strongly fix face, hair & body from references)","🧑 पहचान लॉक (संदर्भों से चेहरा, बाल और शरीर मजबूती से स्थिर करें)"],["🎬 V2V motion trace (1st = source video, rest = replacement characters)","🎬 V2V मोशन ट्रेस (पहला = स्रोत वीडियो, बाकी = बदलने वाले कैरेक्टर)"],["1st: source motion video","पहला: स्रोत मोशन वीडियो"],["2nd onward: character images (max 8)","दूसरे से: कैरेक्टर छवियाँ (अधिकतम 8)"],["Keep the source video audio","स्रोत वीडियो का ऑडियो रखें"],["In each character description, write who in the source video they replace (e.g. ","हर कैरेक्टर विवरण में लिखें कि वह स्रोत वीडियो में किसे बदलता है (उदा. "],["IN frame","IN फ्रेम"],["OUT frame","OUT फ्रेम"],["Reference images (max 8)","संदर्भ छवियाँ (अधिकतम 8)"],["Normal = IN→OUT change, references guide the look","सामान्य = IN→OUT बदलाव, संदर्भ लुक गाइड करते हैं"],["Identity lock = strongly fix face, hair & body from reference #1","पहचान = संदर्भ #1 का चेहरा, बाल और शरीर मजबूती से स्थिर करें"],["V2V = trace the source motion & camera onto other characters","V2V = मोशन और कैमरा दूसरे कैरेक्टरों पर ट्रेस"],["#1 = identity lock","#1 = पहचान लॉक"],["Simple idea (optional)","सरल आइडिया (वैकल्पिक)"],["e.g. She waves with a smile in a maid café and winks at the end. Slow camera push-in.","उदा.: वह मेड कैफ़े में मुस्कुराकर हाथ हिलाती है और अंत में आँख मारती है। कैमरा धीरे-धीरे पास आता है।"],["Conversion model (Ollama on this PC)","रूपांतरण मॉडल (इस PC पर Ollama)"],["Loading…","लोड हो रहा है…"],["✨ Convert to prompt","✨ प्रॉम्प्ट में बदलें"],["Prompt (conversion result lands here; edit freely)","प्रॉम्प्ट (रूपांतरण परिणाम यहाँ आएगा; स्वतंत्र रूप से संपादित करें)"],["Size","आकार"],["Duration (1–30 s)","अवधि (1–30 से)"],["Seed","सीड"],["▶ Generate","▶ जनरेट करें"],["➕ Add to queue","➕ कतार में जोड़ें"],["Idea","आइडिया"],["Convert & check","बदलें और जाँचें"],["Generate / queue","जनरेट / कतार"],["Preview & download","पूर्वावलोकन और डाउनलोड"],["Access key (for conversion & generation)","एक्सेस कुंजी (रूपांतरण और जनरेशन के लिए)"],["Enter the access key","एक्सेस कुंजी डालें"],["Finished videos appear in the job cards below with","पूरे हुए वीडियो नीचे जॉब कार्ड में"],["preview + download.","पूर्वावलोकन + डाउनलोड के साथ दिखेंगे।"],["Queue","कतार"],["Your jobs","आपके जॉब"],["Guide: ","मार्गदर्शक: "],["1024×576, ~5.2 s ≈ 130 s","1024×576, ~5.2 से ≈ 130 से"],["Generating","जनरेट हो रहा है"],["Converting prompt","प्रॉम्प्ट बदल रहे हैं"],["Idle — ready to generate","खाली — जनरेट के लिए तैयार"],["Status unavailable","स्थिति उपलब्ध नहीं"],["Cannot reach the server","सर्वर तक नहीं पहुँच सके"],["queue ","कतार "],[" jobs"," जॉब"],["elapsed ","बीता "],[" s"," से"],["You can add jobs to the queue","आप जॉब कतार में जोड़ सकते हैं"],["Ollama is converting. You can still queue jobs.","Ollama बदल रहा है। आप फिर भी कतार में जोड़ सकते हैं।"],["Enter an idea first","पहले आइडिया डालें"],["Enter a prompt first","पहले प्रॉम्प्ट डालें"],["Choose the source video first","पहले स्रोत वीडियो चुनें"],["Choose at least one character image","कम से कम एक कैरेक्टर छवि चुनें"],["No Ollama model found (auto-start will be tried on conversion)","कोई Ollama मॉडल नहीं मिला (रूपांतरण पर ऑटो-स्टार्ट आज़माया जाएगा)"],["Could not list models (auto-start will be tried on conversion)","मॉडल सूची नहीं मिल सकी (ऑटो-स्टार्ट आज़माया जाएगा)"],["Converting… ","बदल रहे हैं… "],["first run takes longer to load the model","पहली बार मॉडल लोड में ज़्यादा समय लगता है"],["Conversion done (","रूपांतरण पूरा ("],[" ). Check it, then press “▶ Generate”."," ). जाँचकर “▶ जनरेट करें” दबाएँ।"],["Conversion error: ","रूपांतरण त्रुटि: "],["Cancel error: ","रद्द त्रुटि: "],["Submit error: ","जमा त्रुटि: "],["Queued. ","कतार में। "],[" job(s) ahead (position "," जॉब आगे हैं (स्थिति "],["Generation started. You can queue more jobs while it runs.","जनरेशन शुरू। चलते समय और जोड़ सकते हैं।"],["Running","चल रहा है"],["Waiting #","प्रतीक्षा #"],["Cancelled","रद्द"],["Cancel","रद्द करें"],["Cancel this waiting job","इस प्रतीक्षा जॉब को रद्द करें"],["Done","पूरा"],["Error","त्रुटि"],["⬇ Download video","⬇ वीडियो डाउनलोड करें"],["Log","लॉग"],[" frames (24 fps)"," फ्रेम (24 fps)"],[" character description (who they replace)"," कैरेक्टर विवरण (किसे बदलता है)"],["e.g. the ","उदा. the "],["this UI","यह UI"],["another tela","दूसरा tela"],["Waiting to start","शुरू होने की प्रतीक्षा"],["Model loaded · generating","मॉडल लोड · जनरेट हो रहा है"],["Decoding","डीकोड हो रहा है"],["Loading model","मॉडल लोड हो रहा है"],["Analyzing prompt","प्रॉम्प्ट विश्लेषण"],["Waiting for external generation","बाहरी जनरेशन की प्रतीक्षा"],["Waiting for external generation: ","बाहरी जनरेशन की प्रतीक्षा: "],["External generation finished — starting now","बाहरी जनरेशन खत्म — अब शुरू"],["Identity-lock mode (Ref2VA, reference #1 = person)","पहचान मोड (Ref2VA, संदर्भ #1 = व्यक्ति)"],["Added identity-lock wording (face, hair length, body)","पहचान लॉक पाठ जोड़ा गया (चेहरा, बालों की लंबाई, शरीर)"],["Ollama model unloaded: ","Ollama मॉडल अनलोड: "],["tela render started","tela render शुरू"],["Wrong access key","गलत एक्सेस कुंजी"],["Job not found","जॉब नहीं मिला"],["Not finished yet","अभी पूरा नहीं"],["Not in the queue, so it cannot be cancelled","कतार में नहीं है, रद्द नहीं हो सकता"],["Broken JSON","JSON खराब है"],["An idea is required","आइडिया आवश्यक है"],["Idea must be 4000 characters or less","आइडिया 4000 अक्षर या कम होना चाहिए"],["A prompt is required","प्रॉम्प्ट आवश्यक है"],["V2V needs a source video first","V2V को पहले स्रोत वीडियो चाहिए"],["V2V needs at least one character image","V2V को कम से कम एक कैरेक्टर छवि चाहिए"],["Queue is full (max ","कतार भरी है (अधिकतम "],["please wait a bit","थोड़ा प्रतीक्षा करें"],["Cannot connect to Ollama. Start Ollama on this PC and retry.","Ollama से कनेक्ट नहीं हो सका। इस PC पर Ollama शुरू करके फिर कोशिश करें।"],["Ollama returned an empty reply. Convert again.","Ollama ने खाली जवाब दिया। फिर बदलें।"],[" is not on this PC. Available: "," इस PC पर नहीं है। उपलब्ध: "],["Model ","मॉडल "],["tela exit code ","tela एग्ज़िट कोड "],[". Check the end of the log.",". लॉग का अंत जाँचें।"],["Mode","मोड"],["Settings","सेटिंग्स"],["💾 SAVE FOLDER","💾 सहेजने का फ़ोल्डर"],["Clear","साफ़ करें"],["e.g. D:\\tela\\outputs (empty = job folder only)","उदा. D:\\\\tela\\\\outputs (खाली = केवल जॉब फ़ोल्डर)"],["Finished videos/images are also copied here (saved in this browser)","पूरे वीडियो/छवियाँ यहाँ भी कॉपी होती हैं (इस ब्राउज़र में सहेजा गया)"],["System","सिस्टम"],["Upscale","अपस्केल"],["Video / image file","वीडियो / छवि फ़ाइल"],["Scale","स्केल"],["Fit FHD (long edge 1920)","FHD फिट (लंबा किनारा 1920)"],["⬆ Upscale","⬆ अपस्केल"],["Choose a video/image to upscale","अपस्केल के लिए वीडियो/छवि चुनें"],["Upscale started","अपस्केल शुरू"],["Preparing upscale","अपस्केल तैयारी"],["Extracting frames","फ्रेम निकाल रहे हैं"],["Upscaling","अपस्केल हो रहा है"],["Re-encoding","फिर एन्कोड"],["Copied to save folder: ","सहेजने के फ़ोल्डर में कॉपी: "],["Save-folder copy failed (job itself done): ","सहेजने के फ़ोल्डर में कॉपी विफल (जॉब खुद पूरा): "],["Real-CUGAN is not on this PC. Check D:\\tela\\tools\\realcugan","Real-CUGAN इस PC पर नहीं है। D:\\\\tela\\\\tools\\\\realcugan जाँचें"],["Source finished job not found","स्रोत पूरा जॉब नहीं मिला"],["Upscale source must be a video or image file","अपस्केल स्रोत वीडियो या छवि फ़ाइल होना चाहिए"],["File must be 200 MB or less","फ़ाइल 200 MB या कम होनी चाहिए"],["Invalid save-folder path","सहेजने के फ़ोल्डर का पथ अमान्य"],["Save folder must be an absolute path like D:\\tela\\outputs","सहेजने का फ़ोल्डर D:\\\\tela\\\\outputs जैसा निरपेक्ष पथ होना चाहिए"],["Save folder cannot contain ..","सहेजने के फ़ोल्डर में .. नहीं हो सकता"],["Idle — ready","खाली — तैयार"],["Converting","बदल रहे हैं"],["⬇ Download image","⬇ छवि डाउनलोड करें"],["). Adding clothing/hair details beyond left/right reduces mix-ups. The prompt may be left empty. Duration follows the source video.",") बाएँ/दाएँ के अलावा कपड़े/बाल का विवरण जोड़ने से भ्रम कम होता है। प्रॉम्प्ट खाली छोड़ सकते हैं। अवधि स्रोत वीडियो के अनुसार होती है।"],[" (face, hair length & body kept); #2 onward = outfit / props / background. With IN→OUT frames, motion heads toward that change."," (चेहरा, बालों की लंबाई और शरीर बना रहता है); दूसरे से = पोशाक / सामान / पृष्ठभूमि। IN→OUT फ्रेम के साथ गति उस बदलाव की ओर जाती है।"],["Conversion runs on Ollama (local LLM) on this PC — nothing is sent outside. The LLM is unloaded from VRAM when generation starts.","रूपांतरण इस PC पर Ollama (स्थानीय LLM) पर चलता है — कुछ बाहर नहीं भेजा जाता। जनरेशन शुरू होने पर LLM VRAM से उतर जाता है।"],[" (measured). Longer durations take more time and risk more breakup (especially over 15 s)."," (मापा गया)। लंबी अवधि में ज़्यादा समय और टूटने का जोखिम होता है (खासकर 15 से से ज़्यादा)।"],["Even while generating, add the next job with “➕ Add to queue” — jobs run automatically in order (max 20 waiting, waiting jobs can be cancelled). If ComfyUI or another tela is busy, your job waits until it finishes.","जनरेट करते समय भी “➕ कतार में जोड़ें” से अगला जॉब जोड़ें — जॉब क्रम से अपने आप चलते हैं (अधिकतम 20 प्रतीक्षा, रद्द संभव)। ComfyUI या दूसरा tela व्यस्त हो तो आपका जॉब प्रतीक्षा करता है।"],["Last ~2 minutes (updates every 2 s). GPU/VRAM spike while generating.","पिछले ~2 मिनट (हर 2 से अपडेट)। जनरेट करते समय GPU/VRAM बढ़ जाते हैं।"],["Upscale video/images with Real-CUGAN (MIT, anime-tuned). The “⬆ Upscale” button on a finished job card runs the same scale.","Real-CUGAN (MIT, एनीमे-ट्यून) से वीडियो/छवियाँ अपस्केल करें। पूरे जॉब कार्ड का “⬆ अपस्केल” बटन वही स्केल चलाता है।"]]};
const LANGS=["ja","en","zh-CN","zh-TW","ko","es","fr","de","pt-BR","ru","ar","hi"];
const EN_SORTED=[...EN_MAP].sort((a,b)=>b[0].length-a[0].length);
const TRANS_EXTRA={"zh-CN": [["📁 Browse", "📁 选择"], ["Choose save folder", "选择保存文件夹"], ["⬆ Up", "⬆ 上一级"], ["💽 Drives", "💽 驱动器"], ["Cancel", "取消"], ["Select this folder", "选择此文件夹"], ["No folders", "没有文件夹"], ["Cannot open folder", "无法打开文件夹"]], "zh-TW": [["📁 Browse", "📁 選擇"], ["Choose save folder", "選擇儲存資料夾"], ["⬆ Up", "⬆ 上一層"], ["💽 Drives", "💽 磁碟機"], ["Cancel", "取消"], ["Select this folder", "選擇此資料夾"], ["No folders", "沒有資料夾"], ["Cannot open folder", "無法開啟資料夾"]], "ko": [["📁 Browse", "📁 선택"], ["Choose save folder", "저장 폴더 선택"], ["⬆ Up", "⬆ 위로"], ["💽 Drives", "💽 드라이브"], ["Cancel", "취소"], ["Select this folder", "이 폴더 선택"], ["No folders", "폴더 없음"], ["Cannot open folder", "폴더를 열 수 없음"]], "es": [["📁 Browse", "📁 Examinar"], ["Choose save folder", "Elegir carpeta de guardado"], ["⬆ Up", "⬆ Subir"], ["💽 Drives", "💽 Unidades"], ["Cancel", "Cancelar"], ["Select this folder", "Seleccionar esta carpeta"], ["No folders", "Sin carpetas"], ["Cannot open folder", "No se puede abrir la carpeta"]], "fr": [["📁 Browse", "📁 Parcourir"], ["Choose save folder", "Choisir le dossier d’enregistrement"], ["⬆ Up", "⬆ Parent"], ["💽 Drives", "💽 Lecteurs"], ["Cancel", "Annuler"], ["Select this folder", "Sélectionner ce dossier"], ["No folders", "Aucun dossier"], ["Cannot open folder", "Impossible d’ouvrir le dossier"]], "de": [["📁 Browse", "📁 Durchsuchen"], ["Choose save folder", "Speicherordner wählen"], ["⬆ Up", "⬆ Nach oben"], ["💽 Drives", "💽 Laufwerke"], ["Cancel", "Abbrechen"], ["Select this folder", "Diesen Ordner wählen"], ["No folders", "Keine Ordner"], ["Cannot open folder", "Ordner kann nicht geöffnet werden"]], "pt-BR": [["📁 Browse", "📁 Procurar"], ["Choose save folder", "Escolher pasta de salvamento"], ["⬆ Up", "⬆ Subir"], ["💽 Drives", "💽 Unidades"], ["Cancel", "Cancelar"], ["Select this folder", "Selecionar esta pasta"], ["No folders", "Sem pastas"], ["Cannot open folder", "Não foi possível abrir a pasta"]], "ru": [["📁 Browse", "📁 Обзор"], ["Choose save folder", "Выбрать папку сохранения"], ["⬆ Up", "⬆ Вверх"], ["💽 Drives", "💽 Диски"], ["Cancel", "Отмена"], ["Select this folder", "Выбрать эту папку"], ["No folders", "Нет папок"], ["Cannot open folder", "Не удаётся открыть папку"]], "ar": [["📁 Browse", "📁 تصفح"], ["Choose save folder", "اختيار مجلد الحفظ"], ["⬆ Up", "⬆ لأعلى"], ["💽 Drives", "💽 محركات الأقراص"], ["Cancel", "إلغاء"], ["Select this folder", "اختيار هذا المجلد"], ["No folders", "لا توجد مجلدات"], ["Cannot open folder", "تعذر فتح المجلد"]], "hi": [["📁 Browse", "📁 चुनें"], ["Choose save folder", "सहेजने का फ़ोल्डर चुनें"], ["⬆ Up", "⬆ ऊपर"], ["💽 Drives", "💽 ड्राइव"], ["Cancel", "रद्द करें"], ["Select this folder", "यह फ़ोल्डर चुनें"], ["No folders", "कोई फ़ोल्डर नहीं"], ["Cannot open folder", "फ़ोल्डर नहीं खोल सके"]]};
const TRANS_AUDIO={"zh-CN": [["🎙 Include voice", "🎙 加入语音"], ["🔊 Include sound effects", "🔊 加入音效"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "两者都关＝无声。也可以只选语音或只选音效。V2V 时关掉其中一项将不复用源音频，只生成所选声音。"], ["Audio", "音频"]], "zh-TW": [["🎙 Include voice", "🎙 加入語音"], ["🔊 Include sound effects", "🔊 加入音效"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "兩者都關＝無聲。也可以只選語音或只選音效。V2V 時關掉其中一項將不複用來源音訊，只生成所選聲音。"], ["Audio", "音訊"]], "ko": [["🎙 Include voice", "🎙 음성 넣기"], ["🔊 Include sound effects", "🔊 효과음 넣기"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "둘 다 끄면 무음입니다. 음성만/효과음만도 선택할 수 있습니다. V2V에서 하나를 끄면 원본 오디오를 재사용하지 않고 선택한 소리만 생성합니다."], ["Audio", "오디오"]], "es": [["🎙 Include voice", "🎙 Incluir voz"], ["🔊 Include sound effects", "🔊 Incluir efectos de sonido"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "Ambos desactivados = silencio. También puedes elegir solo voz o solo efectos. En V2V con uno desactivado, el audio original no se reutiliza: solo se genera el sonido seleccionado."], ["Audio", "Audio"]], "fr": [["🎙 Include voice", "🎙 Inclure la voix"], ["🔊 Include sound effects", "🔊 Inclure les effets sonores"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "Les deux désactivés = silence. Voix seule ou effets seuls sont aussi possibles. En V2V avec l’un désactivé, l’audio source n’est pas réutilisé : seul le son sélectionné est généré."], ["Audio", "Audio"]], "de": [["🎙 Include voice", "🎙 Stimme einfügen"], ["🔊 Include sound effects", "🔊 Soundeffekte einfügen"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "Beides aus = stumm. Nur Stimme oder nur Soundeffekte geht auch. Bei V2V mit einer Option aus wird der Originalton nicht wiederverwendet – nur der gewählte Ton wird erzeugt."], ["Audio", "Audio"]], "pt-BR": [["🎙 Include voice", "🎙 Incluir voz"], ["🔊 Include sound effects", "🔊 Incluir efeitos sonoros"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "Ambos desligados = silêncio. Só voz ou só efeitos também funciona. No V2V com um desligado, o áudio original não é reutilizado — só o som selecionado é gerado."], ["Audio", "Áudio"]], "ru": [["🎙 Include voice", "🎙 Добавить голос"], ["🔊 Include sound effects", "🔊 Добавить звуковые эффекты"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "Оба выключены = тишина. Можно выбрать только голос или только эффекты. В V2V при одном выключенном исходный звук не используется — генерируется только выбранный звук."], ["Audio", "Аудио"]], "ar": [["🎙 Include voice", "🎙 تضمين الصوت"], ["🔊 Include sound effects", "🔊 تضمين المؤثرات الصوتية"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "إيقاف كليهما = صامت. يمكن اختيار الصوت فقط أو المؤثرات فقط. في V2V عند إيقاف أحدهما لا يُعاد استخدام الصوت الأصلي، بل يُولَّد الصوت المحدد فقط."], ["Audio", "الصوت"]], "hi": [["🎙 Include voice", "🎙 आवाज़ शामिल करें"], ["🔊 Include sound effects", "🔊 ध्वनि प्रभाव शामिल करें"], ["Both off = silent. Voice-only or sound-effects-only also works. In V2V with one off, the source audio is not reused — only the selected sound is generated.", "दोनों बंद = मौन। केवल आवाज़ या केवल ध्वनि प्रभाव भी चुन सकते हैं। V2V में एक बंद होने पर मूल ऑडियो दोबारा उपयोग नहीं होता — केवल चुनी हुई ध्वनि बनती है।"], ["Audio", "ऑडियो"]]};
for(const k in TRANS_AUDIO){TRANS[k]=(TRANS[k]||[]).concat(TRANS_AUDIO[k])}
for(const k in TRANS_EXTRA){TRANS[k]=(TRANS[k]||[]).concat(TRANS_EXTRA[k])}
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
  if(el.closest("#busyBanner,#themeNote,#expandStatus,#queueList,#myJobList,#framesNote,#genState,.sysdyn,#saveNote,#dirPicker,#cameraBox,#cinemaNote"))return;
  el.childNodes.forEach(n=>{if(n.nodeType!==3)return;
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

const esc=t=>String(t??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
async function cancelJob(id){
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 const r=await fetch("/api/jobs/"+id+"?key="+encodeURIComponent($("key").value),{method:"DELETE"});
 const j=await r.json().catch(()=>({}));
 if(!r.ok)alert(toneText("取り消しエラー: "+(j.error||r.status)));
 pollStatus();pollMyJobs();
}
function renderQueue(s){
 const q=s.queue||[];
 const panel=$("queuePanel");
 if(!s.job&&!q.length){panel.style.display="none";return}
 panel.style.display="block";
 let h="";
 if(s.job)h+=`<div class="qitem"><span class="qpos run">${esc(toneText("実行中"))}</span><span class="qprompt">${esc(s.job.prompt||"")}</span><span class="qmeta">${esc(toneText(s.job.stage||""))} ${s.job.percent}%・${s.job.seconds??"?"}${esc(toneText("秒"))}</span></div>`;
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
   $("busySub").textContent=toneText(s.job?`${s.job.stage||""} ${s.job.percent}%・経過${Math.floor(s.job.elapsed||0)}秒`:"キューに追加できるにゃん");
   document.title=LANG!=="ja"?`🔴 ${toneText("生成中")}${qc?` · ${toneText("キュー")||"queue"} ${qc}`:""} — Tela Generation Console`
    :toneText(`🔴生成中${qc?`・待ち${qc}`:""} Tela Generation Console 🐱`).replace(" 🐱",isMioTheme()?" 🐱":"");setFav("🔴");
   $("go").textContent=toneText("➕ キューに追加する");
  }else if(s.expanding){
   document.body.dataset.state="converting";
   b.className="converting";
   $("busyText").textContent=toneText("プロンプト変換中だにゃん"+(qc?`・キュー待ち${qc}件`:""));
   $("busySub").textContent=toneText("Ollamaが変換してるにゃん。キュー投入はできるにゃん");
   document.title=LANG!=="ja"?`🟡 ${toneText("変換中")} — Tela Generation Console`:(isMioTheme()?"🟡変換中 Tela Generation Console 🐱":"🟡変換中 Tela Generation Console");setFav("🟡");
   $("go").textContent=toneText(qc?"➕ キューに追加する":"▶ 生成する");
  }else{
   document.body.dataset.state="idle";
   b.className="";
   $("busyText").textContent=toneText("空いてるよ、生成できるにゃん"+(qc?`・キュー待ち${qc}件`:""));
   $("busySub").textContent="";
   document.title=LANG!=="ja"?"🟢 Tela Generation Console":(isMioTheme()?"🟢 Tela Generation Console 🐱":"🟢 Tela Generation Console");setFav("🟢");
   $("go").textContent=toneText(qc?"➕ キューに追加する":"▶ 生成する");
  }
 }catch(e){
  $("busyText").textContent=toneText("⚪ 状態が取れないにゃん");
  $("busySub").textContent=toneText("サーバーに届いてないかも");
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
function renderSystem(s){
 const sys=s.system||{},g=sys.gpu,ram=sys.ram;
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
 const box=$("genState"),qc=s.queue_count||0;
 if(s.busy){
  box.className="busy";
  $("genText").textContent=toneText("🔴 生成中だにゃん（"+s.sources.join("・")+"）");
  $("genSub").textContent=toneText(s.job?`${s.job.stage||""}・経過${Math.floor(s.job.elapsed||0)}秒${qc?`・キュー待ち${qc}件`:""}`:(qc?`キュー待ち${qc}件`:""));
  $("genPct").textContent=s.job?s.job.percent+"%":"";
 }else if(s.expanding){
  box.className="converting";
  $("genText").textContent=toneText("🟡 プロンプト変換中だにゃん");
  $("genSub").textContent=toneText(qc?`キュー待ち${qc}件`:"Ollamaが変換してるにゃん");
  $("genPct").textContent="";
 }else{
  box.className="";
  $("genText").textContent=toneText("🟢 空いてるよ、生成できるにゃん");
  $("genSub").textContent=toneText(qc?`キュー待ち${qc}件`:"");
  $("genPct").textContent="";
 }
}
toneReady=true;pollStatus();setInterval(pollStatus,2000);
const showOne=(input,img)=>{input.onchange=e=>{const f=e.target.files[0];if(f){img.src=URL.createObjectURL(f);img.style.display="block"}}};
showOne($("img"),$("preview"));showOne($("last"),$("previewLast"));
$("mode").onchange=e=>{$("v2vBox").style.display=e.target.value==="v2v"?"block":"none"};
$("v2vRefs").onchange=e=>{
const files=[...e.target.files].slice(0,8);
$("v2vThumbs").innerHTML="";files.forEach(f=>{const i=document.createElement("img");i.src=URL.createObjectURL(f);$("v2vThumbs").appendChild(i)});
$("charDescs").innerHTML=files.map((f,i)=>`<label>${i+2}${esc(toneText("番目のキャラ説明（元動画の誰と置き換えるか）"))}</label><input id="charDesc${i+1}" placeholder="${esc(toneText("例: the "))}${i===0?"man on the left":"woman on the right"}...">`).join("");
};
$("refs").onchange=e=>{$("refThumbs").innerHTML="";[...e.target.files].slice(0,8).forEach(f=>{const i=document.createElement("img");i.src=URL.createObjectURL(f);$("refThumbs").appendChild(i)})};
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
  ?`<div class="camcat"><h3>${ja?"効果の時間指定（空欄=全編）":"Effect timing (blank = throughout)"}</h3>${rows.join("")}</div>`:"";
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
    ref_count:Math.min(8,$("refs").files.length),
    voice_audio:$("voiceAudio").checked,sfx_audio:$("sfxAudio").checked,camera:cameraSelection(),camera_enabled:cinemaMode})});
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
function selectMonitor(id){monitorJobId=id;renderMonitor();pollMyJobs()}
function renderMonitor(){
 const body=$("monitorBody"),vid=$("monitorVideo"),img=$("monitorImg"),ph=$("monitorPlaceholder"),cap=$("monitorCap");
 if(!body)return;
 const s=monitorJobId?jobState[monitorJobId]:null;
 if(!s||s.status!=="done"){
  body.classList.remove("has-media");vid.style.display="none";img.style.display="none";
  ph.style.display="";cap.className="monitor-cap";cap.innerHTML="";return;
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
 cap.innerHTML=`${esc(toneText(monitorJobId===latest?"最新完成を表示中だにゃん":"選択したジョブを表示中だにゃん"))} ${s.seconds??"?"}${esc(toneText("秒"))}・${esc(s.size||"")} <a href="${u}">${esc(toneText(s.out_ext===".png"?"⬇ 画像をダウンロード":"⬇ 動画をダウンロード"))}</a>${s.saved_path?`<br>💾 ${esc(s.saved_path)}`:""}`;
}
function updateMonitor(){
 const doneIds=myJobIds.filter(id=>jobState[id]&&jobState[id].status==="done");
 if(!monitorInitDone){
  monitorInitDone=true;doneIds.forEach(id=>monitorSeenDone.add(id));
  if(doneIds.length)monitorJobId=doneIds[0];
 }else{
  const fresh=doneIds.find(id=>!monitorSeenDone.has(id));
  doneIds.forEach(id=>monitorSeenDone.add(id));
  if(fresh)monitorJobId=fresh;
  if(monitorJobId&&!doneIds.includes(monitorJobId))monitorJobId=doneIds[0]||null;
 }
 renderMonitor();
}
function togglePastJobs(){pastExpanded=!pastExpanded;pollMyJobs()}
const jobState={};
function jobCard(id,s){
  const label=s.status==="queued"?`⏳ ${esc(toneText("待ち"))}${s.position??"?"}${esc(toneText("番目"))}`:
    s.status==="running"?`🔴 ${esc(toneText(s.stage||"生成中"))} ${Math.floor(s.percent||0)}%`:
    s.status==="done"?esc(toneText("✅ 完了")):s.status==="cancelled"?esc(toneText("🚫 取り消し済み")):esc(toneText("❌ エラー"));
  const u="/api/jobs/"+id+"/download?key="+encodeURIComponent($("key").value);
  return `<div class="jobcard${s.status==="done"?" done":""}${id===monitorJobId?" selected":""}"${s.status==="done"?` onclick="selectMonitor('${id}')" title="${esc(toneText("OUTPUT MONITORに表示するにゃん"))}"`:""}><div>${label} <span class="qmeta">${s.seconds??"?"}${esc(toneText("秒"))}・${esc(s.size||"")}${s.elapsed?`・${Math.floor(s.elapsed)}${esc(toneText("秒"))}`:""}</span></div>
   <div class="qprompt" style="white-space:normal">${esc(s.prompt||"")}</div>
   ${s.error?`<div style="color:#ff9d94">${esc(toneText(s.error))}</div>`:""}
   <div class="barwrap"><div class="jbar" style="width:${s.percent||0}%"></div></div>
   ${s.status==="queued"?`<button class="qcancel" style="margin-top:10px" onclick="cancelJob('${id}')">${esc(toneText("この待ちジョブを取り消す"))}</button>`:""}
   ${s.status==="done"?(s.out_ext===".png"
     ?`<img class="outimg" src="${u}"><a class="dl" href="${u}">${esc(toneText("⬇ 画像をダウンロード"))}</a>`
     :`<video controls src="${u}"></video><a class="dl" href="${u}">${esc(toneText("⬇ 動画をダウンロード"))}</a>`)
     +`<button class="upbtn" onclick="upscaleFrom('${id}')">${esc(toneText("⬆ アップスケール"))}</button>`:""}
   ${s.saved_path?`<div class="savedpath">💾 ${esc(s.saved_path)}</div>`:""}
   ${(s.log&&s.log.length)?`<details><summary>${esc(toneText("ログ"))}</summary><pre>${esc(toneText(s.log.join("\n")))}</pre></details>`:""}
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
$("go").onclick=async()=>{
 if($("mode").value!=="v2v"&&!$("prompt").value.trim())return alert(toneText("プロンプトを入れてにゃん"));
if($("mode").value==="v2v"&&!$("guide").files[0])return alert(toneText("1番目に動き元の動画を選んでにゃん"));
if($("mode").value==="v2v"&&!$("v2vRefs").files.length)return alert(toneText("2番目以降にキャラ画像を選んでにゃん"));
 if(!$("key").value)return alert(toneText("実行キーを入れてにゃん"));
 localStorage.setItem("telaKey",$("key").value);
 const fd=new FormData();
 if($("img").files[0])fd.append("image",$("img").files[0]);
 if($("last").files[0])fd.append("last_frame",$("last").files[0]);
 if($("mode").value==="v2v"){
fd.append("guide_video",$("guide").files[0]);
[...$("v2vRefs").files].slice(0,8).forEach((f,i)=>{fd.append("refs",f);
fd.append("char_desc_"+(i+1),($("charDesc"+(i+1))||{}).value||"")});
fd.append("keep_audio",$("keepAudio").checked?"1":"0");
}else{
[...$("refs").files].slice(0,8).forEach(f=>fd.append("refs",f));
}
fd.append("voice_audio",$("voiceAudio").checked?"1":"0");
fd.append("sfx_audio",$("sfxAudio").checked?"1":"0");
fd.append("camera",JSON.stringify(cameraSelection()));
fd.append("camera_enabled",cinemaMode?"1":"0");
fd.append("mode",$("mode").value);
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
            self.send_json({"ok": True, "mock": MOCK, "running": running["id"], "boot_id": BOOT_ID}); return
        if u.path == "/api/status":
            self.send_json(busy_status()); return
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
                 "seconds","size","created","mode","out_ext","save_dir","saved_path")}
            out["prompt"] = (job.get("prompt") or "")[:120]
            with lock:
                out["position"] = (queue_ids.index(job["id"]) + 1
                                   if job["id"] in queue_ids else None)
                out["queue_count"] = len(queue_ids)
            if job["status"] == "running" and job.get("started") and job.get("mode") != "upscale":
                el = time.time() - job["started"]
                est = 60 + job.get("frames", 124) * 0.65
                out["percent"] = max(out["percent"] or 0, min(95, el / est * 100))
                out["elapsed"] = round(el, 1)
                if out["stage"] in ("開始待ち", None):
                    out["stage"] = ("プロンプト解析中" if out["percent"] < 15 else
                                    "モデル読込中" if out["percent"] < 40 else
                                    "生成中" if out["percent"] < 88 else "デコード中")
            self.send_json(out); return
        self.send_json({"error": "not found"}, 404)
    def do_DELETE(self):
        u = urlparse(self.path)
        m = re.match(r"^/api/jobs/([a-f0-9]+)$", u.path)
        if not m:
            self.send_json({"error": "not found"}, 404); return
        key = parse_qs(u.query).get("key", [""])[0]
        if not hmac.compare_digest(key, KEY):
            self.send_json({"error": "実行キーが違うにゃん"}, 403); return
        job = jobs.get(m.group(1))
        if not job:
            self.send_json({"error": "ジョブが無い"}, 404); return
        with queue_cond:
            if job["id"] not in queue_ids:
                self.send_json({"error": "待ち行列に無いので取り消せないにゃん"
                                          "（実行中・完了・エラーは対象外）"}, 409); return
            queue_ids.remove(job["id"])
            job["status"] = "cancelled"; job["stage"] = "取り消し"
            queue_cond.notify_all()
        _save_meta(job)
        _status_cache["at"] = 0
        self.send_json({"id": job["id"], "status": "cancelled"})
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
        path = urlparse(self.path).path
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
            with lock: expanding["count"] += 1
            _status_cache["at"] = 0
            try:
                prompt, elapsed = expand_prompt(
                    idea, seconds, size, model,
                    bool(body.get("has_first")), bool(body.get("has_last")),
                    max(0, min(8, int(body.get("ref_count") or 0))),
                    bool(body.get("voice_audio", True)),
                    bool(body.get("sfx_audio", True)),
                    parse_camera(body.get("camera")) if body.get("camera_enabled", True) else {})
            except Exception as e:
                self.send_json({"error": str(e)}, 502); return
            finally:
                with lock: expanding["count"] = max(0, expanding["count"] - 1)
                _status_cache["at"] = 0
            self.send_json({"prompt": prompt, "model": model, "elapsed": elapsed})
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
        camera = parse_camera(form.getfirst("camera", "")) if form.getfirst("camera_enabled", "1") != "0" else {}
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
               "voice_audio": voice_audio, "sfx_audio": sfx_audio, "camera": camera,
               "save_dir": save_dir, "out_ext": None, "saved_path": None}
        if mode == "identity":
            job["prompt"] = prompt + IDENTITY_LOCK
        elif mode == "v2v":
            job["prompt"] = build_v2v_prompt(prompt, char_descs, keep_audio,
                                             voice_audio, sfx_audio)
        if camera:
            job["prompt"] = apply_camera_directive(job["prompt"], camera, seconds)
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
            position = len(queue_ids)  # 待ち行列内の順番（実行中は含まない）
            ahead = position - 1 + (1 if running["id"] else 0)
            queue_cond.notify_all()
        _status_cache["at"] = 0
        self.send_json({"id": jid, "status": "queued",
                        "position": position, "ahead": ahead})

if __name__ == "__main__":
    print(f"Tela Generation Console http://{BIND}:{PORT}/ mock={MOCK} queued={len(queue_ids)}", flush=True)
    threading.Thread(target=dispatcher, daemon=True).start()
    ThreadingHTTPServer((BIND, PORT), H).serve_forever()
