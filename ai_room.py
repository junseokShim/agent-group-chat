# AI 단톡방: 로컬 CLI(claude / codex / gemini)를 프로젝트별 방에 모으는 웹 채팅
# 실행: python ai_room.py (또는 ai_room.exe) -> 브라우저가 열림, 출력 주소로 폰에서도 접속
import ipaddress, json, mimetypes, os, re, secrets, shlex, shutil, signal, subprocess, sys, threading, time, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

PORT = 8787
BASE = os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))
ROOMS = os.path.join(BASE, "rooms")            # 방마다 폴더: rooms/<방이름>/
KEYFILE = os.path.join(BASE, "room_key.txt")   # 접속 키
MAX_HOPS = 4                                   # AI끼리 서로 부르는 최대 횟수
DEBATE_ROUNDS = 5                              # @토론 최대 바퀴 수 (새 논점이 없으면 일찍 끝남, "@토론 8 주제"로 변경)
MAX_STEPS = 6                                  # @작업 리더가 위임·검토를 반복하는 최대 횟수

AGENTS_FILE = os.path.join(BASE, "agents.json")  # 등록한 AI 목록 (화면의 "AI 관리"에서 편집)
DEFAULT_AGENTS = {  # 이름: {명령, 색}  - 프롬프트는 stdin으로 전달
    "클로드":   {"cmd": "claude -p", "color": "#d97757"},
    "코덱스":   {"cmd": "codex exec --skip-git-repo-check -", "color": "#10a37f"},
    "제미나이": {"cmd": "gemini", "color": "#4285f4"},
}
AGENTS = {}
lock, rooms, busy = threading.Lock(), {}, {}    # rooms: 이름 -> {dir, msgs}, busy: (방, AI) -> {시작 시각, 마지막 출력}
RESERVED = ("나", "모두", "토론", "작업", "그만", "진행", "기억", "잊어")
PALETTE = ["#8e44ad", "#c0392b", "#16a085", "#d35400", "#2c3e50", "#7f8c8d", "#b7950b", "#1f618d"]
jobs = {}                                          # 방 -> 중지 신호 (토론·작업 진행 중인 방)
SETTINGS_FILE = os.path.join(BASE, "settings.json")
SETTINGS = {"allow_lan": False}                    # False: 이 PC(localhost)와 Tailscale 주소에서만 접속 허용
CLOCK = [time.time]                                # 테스트에서 시계를 앞당길 때 바꿔 끼운다


def now():
    return CLOCK[0]()


# ---- 원자적 저장: 임시 파일에 쓴 뒤 교체 (쓰는 도중 꺼져도 원본이 깨지지 않음) ----
def write_atomic(path, text):
    tmp = f"{path}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def save_json(path, obj):
    write_atomic(path, json.dumps(obj, ensure_ascii=False, indent=1))


def load_json(path, default):
    try:
        return json.load(open(path, encoding="utf-8")) if os.path.exists(path) else default
    except ValueError:
        return default


def save_agents():
    save_json(AGENTS_FILE, AGENTS)


def split_cmd(cmd):
    return [t.strip('"') for t in shlex.split(cmd, posix=False)]


ORIG_PATH = os.environ.get("PATH", "")
KNOWN = {  # 알려진 CLI: 설치 패키지, 로그인 명령, 안내, 모델 옵션, 파일 수정 허용 옵션, API 키 환경변수, 모델 예시
    "claude": {"cmd": "claude -p", "pkg": "@anthropic-ai/claude-code", "login": [], "tip": " 열린 창에서 /login 입력 → 브라우저 로그인 → /exit.",
               "model": "--model", "adddir": "--add-dir", "key": "ANTHROPIC_API_KEY",
               "perm": {"edit": ["--permission-mode", "acceptEdits"], "full": ["--permission-mode", "bypassPermissions"]},
               "deny": ["--disallowedTools", "Bash(rm -rf:*)", "Bash(rm -fr:*)", "Bash(rmdir /s:*)", "Bash(del /s:*)",
                        "Bash(Remove-Item -Recurse:*)", "Bash(format:*)", "Bash(git push --force:*)", "Bash(git push -f:*)",
                        "Bash(git reset --hard:*)", "Bash(git clean -fd:*)"],
               "models": [["opus", "Opus (최신)"], ["sonnet", "Sonnet (최신)"], ["haiku", "Haiku (최신)"],
                          ["claude-opus-5-5", "Opus 5.5"], ["claude-sonnet-5-5", "Sonnet 5.5"],
                          ["claude-haiku-5-5", "Haiku 5.5"], ["claude-fable-5-2", "Fable 5.2"]]},
    "codex":  {"cmd": "codex exec --skip-git-repo-check -", "pkg": "@openai/codex", "login": ["login"], "tip": " 열린 창이 브라우저 로그인을 엽니다.",
               "model": "-m", "adddir": "--add-dir", "key": "OPENAI_API_KEY",
               "perm": {"read": ["-s", "read-only"], "edit": ["-s", "workspace-write"], "full": ["-s", "danger-full-access"]},
               "models": [["gpt-6.3-astra", "GPT 6.3 Astra"], ["gpt-6.2-sol", "GPT 6.2 Sol"]]},
    "gemini": {"cmd": "gemini", "pkg": "@google/gemini-cli", "login": [], "tip": " 열린 창에서 /auth → 로그인 방식 선택 → /quit.",
               "model": "-m", "adddir": "--include-directories", "key": "GEMINI_API_KEY", "models": [],
               "perm": {"edit": ["--approval-mode", "auto_edit"], "full": ["--approval-mode", "yolo"]}},
}
NONE = {"pkg": "", "login": [], "tip": "", "model": "", "adddir": "", "perm": {}, "key": "", "models": [], "deny": []}
PERMS = {"read": "읽기 전용", "edit": "파일 수정", "full": "전체 권한(실행·빌드·설치)"}


def normalize_model(cmd, text):
    """사람이 쓰는 모델 이름(Opus 5.5, GPT 6.3 Astra)을 CLI가 받는 ID로 바꾼다"""
    t = text.strip()
    if not t:
        return ""
    base = base_name(cmd)
    for mid, label in KNOWN.get(base, NONE)["models"]:
        if t.lower() in (mid.lower(), label.lower()):
            return mid
    t = re.sub(r"\s+", "-", t.lower())
    if base == "claude":
        t = t.replace(".", "-")
        if re.fullmatch(r"(opus|sonnet|haiku|fable|mythos)-\d+(-\d+)?", t):
            t = "claude-" + t
    return t


def perm_of(agent):
    return agent.get("perm") or ("edit" if agent.get("write") else "read")


def refresh_path():
    """설치 직후에도 재시작 없이 명령을 찾도록 Windows 환경변수 PATH를 다시 읽는다."""
    if os.name != "nt":
        return
    import winreg
    parts = []
    for root, key in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                      (winreg.HKEY_CURRENT_USER, "Environment")):
        try:
            with winreg.OpenKey(root, key) as k:
                parts.append(os.path.expandvars(winreg.QueryValueEx(k, "Path")[0]))
        except OSError:
            pass
    os.environ["PATH"] = ";".join(parts + [ORIG_PATH])


def find_exe(cmd):
    args = split_cmd(cmd)
    if not args:
        return None
    refresh_path()
    return shutil.which(args[0])


def base_name(cmd):
    args = split_cmd(cmd)
    return os.path.splitext(os.path.basename(args[0]))[0].lower() if args else ""


def known(agent):
    return KNOWN.get(base_name(agent["cmd"]), NONE)


def build_args(agent, dirs=(), more=()):
    """등록된 명령 + 모델 옵션 + 권한 옵션 + 추가로 접근할 폴더"""
    args, k = split_cmd(agent["cmd"]), known(agent)
    extra = ([k["model"], agent["model"]] if agent.get("model") and k["model"] else []) + k["perm"].get(perm_of(agent), []) + k.get("deny", [])
    for d in dirs if k["adddir"] else ():
        extra += [k["adddir"], d]
    pos = args.index("exec") + 1 if "exec" in args[:3] else 1
    return args[:pos] + extra + list(more) + args[pos:]


def noise(line):
    return "rmcp::" in line or "256-color" in line or "ripgrep" in line.lower()


def kill_tree(p):
    """자식 프로세스까지 한꺼번에 종료"""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True, timeout=5)
        else:
            os.killpg(p.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        p.kill()
    except OSError:
        pass


CANCELLED, TIMED_OUT = "(사용자 취소)", "(시간 초과)"


def run_cli(agent, prompt, cwd, timeout=1800, on_line=None, dirs=(), cancel=None, more=()):
    """(답변 텍스트, 정상 여부). on_line: 출력 한 줄마다 호출, cancel(): True면 프로세스 트리를 즉시 종료"""
    args = build_args(agent, dirs, more)
    exe = find_exe(agent["cmd"])
    if not exe:
        return f"({args[0] if args else agent['cmd']} 명령을 찾을 수 없음)", False
    try:
        p = subprocess.Popen([exe] + args[1:], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             cwd=cwd, text=True, encoding="utf-8", errors="replace",
                             env={**os.environ, **agent.get("env", {})},
                             **({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}))
    except OSError as e:
        return f"(실행 실패: {e})", False
    outs, errs = [], []

    def pump(stream, buf):
        for line in stream:
            buf.append(line)
            if on_line and line.strip() and not noise(line):
                on_line(line.strip())
    ts = [threading.Thread(target=pump, args=(p.stdout, outs), daemon=True),
          threading.Thread(target=pump, args=(p.stderr, errs), daemon=True)]
    [t.start() for t in ts]
    try:
        p.stdin.write(prompt)
        p.stdin.close()
    except OSError:
        pass
    t0 = time.time()
    while p.poll() is None:          # 0.3초마다 취소·시간 초과 확인 → 5초 안에 종료
        if cancel and cancel():
            kill_tree(p)
            return CANCELLED, False
        if time.time() - t0 > timeout:
            kill_tree(p)
            return TIMED_OUT, False
        time.sleep(0.3)
    end = time.time() + 2               # 백그라운드 자식이 출력 통로를 잡고 있어도 최대 2초만 기다림
    for t in ts:
        t.join(max(0, end - time.time()))
    out, stderr = "".join(outs).strip(), "".join(errs)
    if p.returncode == 0 and out:
        return out, True
    msgs = list(dict.fromkeys(re.findall(r'"message"\s*:\s*"([^"]+)"', stderr)))
    lines = [l for l in stderr.strip().splitlines() if not noise(l)]
    detail = "\n".join(msgs or lines[-5:])
    return "(오류) " + "\n".join(x for x in (out, detail) if x) if (out or detail) else "(빈 응답)", False


def diagnose(agent, out):
    """오류 텍스트에서 원인과 해결 버튼을 고른다. ui_로 시작하는 조치는 화면에서 처리."""
    base, k, low = base_name(agent["cmd"]), known(agent), out.lower()
    term = {"action": "terminal", "label": "PC 터미널에서 열기"}
    if "명령을 찾을 수 없음" in out:
        fixes = [{"action": "install", "label": "설치하기"}] if k["pkg"] else []
        return {"hint": "PC에서 명령을 찾지 못했습니다. " + ("[설치하기]를 누르거나 " if fixes else "") +
                        "[수정]에서 전체 경로를 넣으세요.", "fixes": fixes + [{"action": "ui_edit", "label": "수정"}]}
    if re.search(r"no longer supported|code assist for individuals", low):
        return {"hint": "구글이 개인 구글 계정 로그인 방식을 막았습니다. AI Studio에서 API 키를 발급받아 [API 키 입력]에 넣으면 "
                        "API 키 방식으로 바꿔 실행합니다.",
                "fixes": [{"action": "ui_link", "label": "AI Studio에서 키 발급", "url": "https://aistudio.google.com/apikey"},
                          {"action": "ui_key", "label": "API 키 입력"}]}
    if re.search(r"model.{0,60}(not supported|not found|does not exist|not available|invalid)|model_not_found|unknown model", low):
        cur = agent.get("model") or "CLI 설정에 지정된 모델"
        fixes = [{"action": "ui_model", "label": "모델 바꾸기"}]
        if base == "codex":
            fixes.append({"action": "terminal", "label": "쓸 수 있는 모델 보기 (PC 창에서 /model)"})
            if not agent.get("model"):
                fixes.append({"action": "codex_model", "label": "config.toml 모델 지정 끄기"})
        return {"hint": f"'{cur}'을(를) 이 계정으로 쓸 수 없습니다. [모델 바꾸기]에서 다른 모델을 고르세요 (비우면 계정 기본 모델).",
                "fixes": fixes}
    if re.search(r"auth|login|log in|oauth|401|403|unauthori[sz]ed|api key|credential|expired|permission denied", low):
        fixes = [{"action": "login", "label": "로그인 창 열기"}] + ([{"action": "ui_key", "label": "API 키로 바꾸기"}] if k["key"] else [])
        return {"hint": "로그인(인증)이 필요합니다. [로그인 창 열기]를 누르면 PC에 창이 열립니다." + k["tip"] +
                        " 끝나면 [다시 점검]을 누르세요.", "fixes": fixes}
    if "시간 초과" in out:
        return {"hint": "응답이 너무 오래 걸립니다. PC 터미널에서 직접 실행해 확인하세요.", "fixes": [term]}
    return {"hint": "알 수 없는 오류입니다. PC 터미널에서 직접 실행해 확인하세요.", "fixes": [term, {"action": "ui_edit", "label": "수정"}]}


def gemini_use_key():
    """Gemini CLI 인증 방식을 API 키로 바꾼다 (~/.gemini/settings.json, 백업 후 수정)."""
    path = os.path.join(os.path.expanduser("~"), ".gemini", "settings.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        cfg = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else {}
    except ValueError:
        return " (settings.json을 읽지 못해 인증 방식은 그대로입니다. 터미널에서 /auth로 바꾸세요)"
    if os.path.exists(path):
        shutil.copy(path, path + ".bak")
    cfg.setdefault("security", {}).setdefault("auth", {})["selectedType"] = "gemini-api-key"
    if "selectedAuthType" in cfg:
        cfg["selectedAuthType"] = "gemini-api-key"
    save_json(path, cfg)
    return " Gemini 인증 방식을 API 키로 바꿨습니다 (백업: settings.json.bak)."


def open_console(args):
    subprocess.Popen(["cmd", "/k"] + args, cwd=BASE, creationflags=subprocess.CREATE_NEW_CONSOLE)


def update_clis(names):
    """claude는 자체 업데이트(claude update), codex·gemini는 npm 최신 버전 설치를 PC 창 하나에서 차례로 실행"""
    if os.name != "nt":
        return "Windows PC에서만 됩니다"
    refresh_path()
    npm, steps, done = shutil.which("npm"), [], []
    for n in names:
        a = AGENTS.get(n)
        b = base_name(a["cmd"]) if a else ""
        if b not in KNOWN or b in done:
            continue
        exe = find_exe(a["cmd"])
        if b == "claude" and exe:
            steps.append([exe, "update"])
        elif npm:
            steps.append([npm, "install", "-g", KNOWN[b]["pkg"] + "@latest"])
        else:
            continue
        done.append(b)
    if not steps:
        return "업데이트할 CLI가 없습니다 (claude·codex·gemini만 가능, codex·gemini는 Node.js 필요)"
    args = ["chcp", "65001", ">nul"]
    for st in steps:
        args += ["&", "echo", "===", base_name(st[0]) if st[-1] == "update" else st[-1], "==="] + ["&"] + st
    open_console(args + ["&", "echo", "끝. 창을 닫고 [전체 점검]을 누르세요."])
    return f"PC에 업데이트 창을 열었습니다 ({', '.join(done)}). AI가 작업 중이면 끝난 뒤 누르는 게 안전합니다. 끝나면 [전체 점검]을 누르세요."


def apply_fix(name, action):
    a = AGENTS.get(name)
    if not a:
        return "없는 AI입니다"
    if os.name != "nt":
        return "Windows PC에서만 됩니다"
    k = known(a)
    if action in ("login", "terminal"):
        exe = find_exe(a["cmd"])
        if not exe:
            return "명령을 찾을 수 없습니다. 먼저 설치하세요."
        open_console([exe] + (k["login"] if action == "login" else []))
        return "PC에 창을 열었습니다." + (k["tip"] if action == "login" else "") + " 끝나면 창을 닫고 [다시 점검]을 누르세요."
    if action == "install" and k["pkg"]:
        refresh_path()
        npm = shutil.which("npm")
        if not npm:
            return "Node.js가 없습니다. https://nodejs.org 에서 설치한 뒤 다시 누르세요."
        open_console([npm, "install", "-g", k["pkg"]])
        return "PC에 설치 창을 열었습니다. 설치가 끝나면 창을 닫고 [다시 점검]을 누르세요."
    if action == "codex_model":
        home = os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
        cfg = os.path.join(home, "config.toml")
        if not os.path.exists(cfg):
            return "설정 파일이 없습니다: " + cfg
        lines, top, changed = open(cfg, encoding="utf-8").read().splitlines(True), True, False
        for i, l in enumerate(lines):
            if l.strip().startswith("["):
                top = False
            if top and re.match(r"\s*model\s*=", l):
                lines[i], changed = "# (ai_room에서 끔) " + l, True
        if not changed:
            return "config.toml에 모델 지정이 없습니다. [모델 바꾸기]에서 모델을 고르세요."
        shutil.copy(cfg, cfg + ".bak")
        open(cfg, "w", encoding="utf-8").writelines(lines)
        return "모델 지정을 껐습니다 (백업: config.toml.bak). [다시 점검]을 누르세요."
    return "할 수 없는 조치입니다"


# ---- 작업 도구 점검 (문서·이미지·코드 작업에 쓰는 PC 프로그램) ----
PY_MODS = {"pptx": "python-pptx", "docx": "python-docx", "openpyxl": "openpyxl", "matplotlib": "matplotlib",
           "PIL": "pillow", "reportlab": "reportlab", "pypdf": "pypdf", "win32com": "pywin32"}
WINGET = {"python": "Python.Python.3.12", "git": "Git.Git", "node": "OpenJS.NodeJS.LTS", "xelatex": "MiKTeX.MiKTeX",
          "pandoc": "JohnMacFarlane.Pandoc", "soffice": "TheDocumentFoundation.LibreOffice", "ffmpeg": "Gyan.FFmpeg"}
TOOL_NAMES = {"python": "Python (코드 실행·문서 생성)", "git": "Git", "node": "Node.js (CLI 설치)",
              "xelatex": "LaTeX (MiKTeX)", "pandoc": "Pandoc (문서 변환)", "soffice": "LibreOffice (PPT·DOCX→PDF)",
              "ffmpeg": "ffmpeg (영상 편집)"}


def which_tool(t):
    refresh_path()
    found = shutil.which(t) or (shutil.which("py") if t == "python" else None)
    if not found and t == "soffice" and os.name == "nt":
        p = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "LibreOffice", "program", "soffice.exe")
        found = p if os.path.exists(p) else None
    return found


def check_tools():
    out = [{"id": t, "name": TOOL_NAMES[t], "ok": bool(which_tool(t))} for t in WINGET]
    py = which_tool("python")
    if py:
        code = "import importlib.util as u,json;print(json.dumps({m:bool(u.find_spec(m)) for m in %r}))" % list(PY_MODS)
        try:
            have = json.loads(subprocess.run([py, "-c", code], capture_output=True, text=True, timeout=30).stdout or "{}")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            have = {}
        missing = [PY_MODS[m] for m in PY_MODS if not have.get(m)]
        out.append({"id": "pymods", "name": "파이썬 문서 패키지 (pptx·docx·xlsx·pdf·이미지·한글 연동)", "ok": not missing,
                    "detail": "없음: " + ", ".join(missing) if missing else ""})
    hwp = False
    if os.name == "nt":
        import winreg
        try:
            winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "HWPFrame.HwpObject").Close()
            hwp = True
        except OSError:
            pass
    out.append({"id": "hwp", "name": "한글 프로그램 (HWP 작성)", "ok": hwp,
                "detail": "" if hwp else "없으면 AI가 .docx로 대신 만듭니다 (한글은 직접 설치해야 함)"})
    return out


def install_tool(tid):
    if os.name != "nt":
        return "Windows PC에서만 됩니다"
    if tid == "pymods":
        py = which_tool("python")
        if not py:
            return "Python부터 설치하세요"
        open_console([py, "-m", "pip", "install", "--upgrade"] + list(PY_MODS.values()))
        return "PC에 설치 창을 열었습니다. 끝나면 [도구 점검]을 다시 누르세요."
    if tid in WINGET:
        open_console(["winget", "install", "-e", "--id", WINGET[tid], "--accept-source-agreements", "--accept-package-agreements"])
        return "PC에 설치 창을 열었습니다 (winget). 끝나면 [도구 점검]을 다시 누르세요."
    return "자동 설치할 수 없는 항목입니다"


# ---- 작업 공간 파일 (보기·받기·올리기) ----
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv"}
HIDE_FILES = {"CLAUDE.md", "AGENTS.md", "GEMINI.md"}


def space_root(room, key):
    if room not in rooms:
        return None
    if key == "_project":
        return rooms[room]["dir"]
    return os.path.join(rooms[room]["dir"], "agents", key) if key in AGENTS else None


def list_files(root, limit=300, skip_top=()):
    files = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP_DIRS and not d.startswith(".") and not (dp == root and d in skip_top)]
        for fn in fns:
            if fn in HIDE_FILES and dp == root:
                continue
            fp = os.path.join(dp, fn)
            try:
                st = os.stat(fp)
            except OSError:
                continue
            files.append({"path": os.path.relpath(fp, root).replace("\\", "/"), "size": st.st_size, "mtime": int(st.st_mtime)})
    files.sort(key=lambda f: -f["mtime"])
    return files[:limit]


def safe_path(root, rel):
    full = os.path.realpath(os.path.join(root, rel))
    return full if os.path.commonpath([full, os.path.realpath(root)]) == os.path.realpath(root) else None


# ======================= 확장: MCP · 스킬 · 플러그인 =======================
EXT_FILE = os.path.join(BASE, "extensions.json")
SKILLS_DIR, PLUGINS_DIR, STAGE_DIR = (os.path.join(BASE, d) for d in ("skills", "plugins", "ext_upload"))
EXT = {"mcp": {}, "skills": {}, "plugins": {}}
MCP_NAME = re.compile(r"[A-Za-z0-9_-]{1,40}")


def save_ext():
    save_json(EXT_FILE, EXT)


def for_agent(item, name):
    return item.get("agents", "all") == "all" or name in item.get("agents", [])


def parse_front(text):
    """SKILL.md 앞머리(---)에서 name·description"""
    m = re.match(r"^---\s*\n(.*?)\n---", text, re.S)
    meta = {}
    for line in (m.group(1).splitlines() if m else []):
        k, _, v = line.partition(":")
        if k.strip() in ("name", "description"):
            meta[k.strip()] = v.strip().strip("\"'")
    return meta


def add_mcp(name, spec, plugin="", agents="all"):
    name = re.sub(r"[^A-Za-z0-9_-]", "-", name)[:40].strip("-") or "mcp"
    if spec.get("url") or spec.get("httpUrl") or spec.get("serverUrl"):
        item = {"type": "http", "url": spec.get("url") or spec.get("httpUrl") or spec.get("serverUrl"),
                "headers": spec.get("headers") or spec.get("http_headers") or {}}
    elif spec.get("command"):
        item = {"type": "stdio", "command": spec["command"], "args": [str(a) for a in spec.get("args", [])],
                "env": {str(k): str(v) for k, v in (spec.get("env") or {}).items()}}
    else:
        return None
    item.update(plugin=plugin, agents=agents)
    EXT["mcp"][name] = item
    return name


def add_skill_dir(src, plugin="", agents="all", name=None):
    """SKILL.md가 든 폴더를 스킬로 등록 (플러그인 것은 그 자리에서, 아니면 skills/로 복사)"""
    sk = os.path.join(src, "SKILL.md")
    if not os.path.isfile(sk):
        return None
    meta = parse_front(open(sk, encoding="utf-8", errors="replace").read())
    name = re.sub(r"[^\w가-힣-]", "-", name or meta.get("name") or os.path.basename(src.rstrip("/\\")))[:60]
    if name in EXT["skills"] and EXT["skills"][name].get("plugin") != plugin:
        name = f"{plugin or 'skill'}-{name}"[:60]
    path = src
    if not plugin:
        path = os.path.join(SKILLS_DIR, name)
        if os.path.realpath(src) != os.path.realpath(path):
            shutil.rmtree(path, ignore_errors=True)
            shutil.copytree(src, path)
    EXT["skills"][name] = {"description": meta.get("description", "")[:300], "path": path, "plugin": plugin, "agents": agents}
    return name


def write_skill(name, description, body, folder=None):
    folder = folder or os.path.join(SKILLS_DIR, re.sub(r"[^\w가-힣-]", "-", name)[:60])
    os.makedirs(folder, exist_ok=True)
    write_atomic(os.path.join(folder, "SKILL.md"),
                 f"---\nname: {name}\ndescription: {description.replace(chr(10), ' ')}\n---\n\n{body.strip()}\n")
    return folder


def import_tree(root, plugin_name=""):
    """폴더 안의 스킬·명령·MCP·Gemini 확장을 찾아 등록. 마켓플레이스면 안의 플러그인을 모두."""
    got = {"skills": [], "mcp": []}
    sub = lambda s: s.replace("${CLAUDE_PLUGIN_ROOT}", root).replace("${extensionPath}", root).replace("${workspacePath}", root)
    mk = os.path.join(root, ".claude-plugin", "marketplace.json")
    if os.path.isfile(mk):
        for p in load_json(mk, {}).get("plugins", []):
            src = p.get("source")
            if isinstance(src, str) and not src.startswith(("http", "git")):
                r = import_tree(os.path.normpath(os.path.join(root, src)), plugin_name)
                got["skills"] += r["skills"]
                got["mcp"] += r["mcp"]
            for sp in p.get("skills", []) if isinstance(p.get("skills"), list) else []:
                n = add_skill_dir(os.path.normpath(os.path.join(root, sp)), plugin_name)
                if n:
                    got["skills"].append(n)
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP_DIRS and d != ".git"]
        if dp[len(root):].count(os.sep) > 4:
            continue
        if "SKILL.md" in fns:
            n = add_skill_dir(dp, plugin_name)
            if n and n not in got["skills"]:
                got["skills"].append(n)
        if os.path.basename(dp) == "commands":          # Claude 플러그인 명령 → 스킬로
            for fn in fns:
                if fn.endswith(".md"):
                    text = open(os.path.join(dp, fn), encoding="utf-8", errors="replace").read()
                    meta = parse_front(text)
                    cname = f"{plugin_name or 'cmd'}-{fn[:-3]}"
                    folder = write_skill(cname, meta.get("description") or f"/{fn[:-3]} 명령", re.sub(r"^---.*?---", "", text, flags=re.S),
                                         os.path.join(root, "_ai_room_skills", fn[:-3]))
                    n = add_skill_dir(folder, plugin_name, name=cname)
                    if n:
                        got["skills"].append(n)
    for fn in (".mcp.json", "mcp.json", os.path.join(".claude-plugin", "plugin.json"), "gemini-extension.json"):
        f = os.path.join(root, fn)
        if os.path.isfile(f):
            data = load_json(f, {})
            servers = data.get("mcpServers", {}) if "mcpServers" in data or fn.endswith("plugin.json") or fn.startswith("gemini") else data
            for k, v in (servers or {}).items():
                if isinstance(v, dict):
                    v = json.loads(sub(json.dumps(v)))
                    n = add_mcp(k, v, plugin_name)
                    if n:
                        got["mcp"].append(n)
            if fn == "gemini-extension.json":
                ctx = os.path.join(root, data.get("contextFileName", "GEMINI.md"))
                if os.path.isfile(ctx):
                    folder = write_skill(f"{plugin_name or data.get('name', 'ext')}-지침", data.get("description", "Gemini 확장 지침"),
                                         open(ctx, encoding="utf-8", errors="replace").read(), os.path.join(root, "_ai_room_skills", "context"))
                    n = add_skill_dir(folder, plugin_name)
                    if n:
                        got["skills"].append(n)
    return got


def install_plugin(name, folder, source):
    name = re.sub(r"[^\w가-힣-]", "-", name)[:40] or "plugin"
    remove_plugin(name, keep_files=True)
    got = import_tree(folder, name)
    EXT["plugins"][name] = {"source": source, "path": folder, "skills": got["skills"], "mcp": got["mcp"]}
    save_ext()
    return name, got


def remove_plugin(name, keep_files=False):
    p = EXT["plugins"].pop(name, None)
    for k in ("skills", "mcp"):
        for n in [n for n, v in EXT[k].items() if v.get("plugin") == name]:
            EXT[k].pop(n)
    if p and not keep_files and p["path"].startswith(PLUGINS_DIR):
        shutil.rmtree(p["path"], ignore_errors=True)


def import_local():
    """이 PC의 claude·codex·gemini 설정에 이미 있는 MCP와 Claude 스킬을 가져온다"""
    got, home = [], os.path.expanduser("~")
    sources = [(load_json(os.path.join(home, ".claude.json"), {}).get("mcpServers", {}), "claude"),
               (load_json(os.path.join(home, ".gemini", "settings.json"), {}).get("mcpServers", {}), "gemini")]
    try:
        import tomllib
        cfg = os.path.join(os.environ.get("CODEX_HOME") or os.path.join(home, ".codex"), "config.toml")
        if os.path.isfile(cfg):
            sources.append((tomllib.load(open(cfg, "rb")).get("mcp_servers", {}), "codex"))
    except (ImportError, ValueError):
        pass
    for servers, src in sources:
        for k, v in (servers or {}).items():
            if isinstance(v, dict) and re.sub(r"[^A-Za-z0-9_-]", "-", k) not in EXT["mcp"]:
                n = add_mcp(k, v)
                if n:
                    got.append(f"MCP {n} ({src})")
    sk = os.path.join(home, ".claude", "skills")
    for d in sorted(os.listdir(sk)) if os.path.isdir(sk) else []:
        if d not in EXT["skills"] and os.path.isfile(os.path.join(sk, d, "SKILL.md")):
            meta = parse_front(open(os.path.join(sk, d, "SKILL.md"), encoding="utf-8", errors="replace").read())
            EXT["skills"][d] = {"description": meta.get("description", "")[:300], "path": os.path.join(sk, d), "plugin": "", "agents": "all"}
            got.append(f"스킬 {d}")
    save_ext()
    return got


def win_cmd(command, args):
    """Windows에서 npx·uvx 같은 .cmd는 cmd /c 로 감싸야 MCP가 뜬다"""
    if os.name == "nt":
        exe = shutil.which(command) or ""
        if exe.lower().endswith((".cmd", ".bat")):
            return "cmd", ["/c", command] + args
    return command, args


def toml_val(v):
    if isinstance(v, dict):
        return "{" + ", ".join(f"{json.dumps(k)} = {toml_val(x)}" for k, x in v.items()) + "}"
    return json.dumps(v, ensure_ascii=False)


def ext_args(name, ws):
    """이 AI에 켜진 MCP·스킬을 작업 공간에 넣고, CLI에 줄 추가 인자를 돌려준다 (전역 설정은 건드리지 않음)"""
    agent = AGENTS[name]
    base = base_name(agent["cmd"])
    servers = {n: s for n, s in EXT["mcp"].items() if for_agent(s, name)}
    skills = {n: s for n, s in EXT["skills"].items() if for_agent(s, name) and os.path.isfile(os.path.join(s["path"], "SKILL.md"))}
    for sd in (os.path.join(ws, ".claude", "skills"), os.path.join(ws, ".codex", "skills"), os.path.join(ws, ".gemini", "skills")):
        if os.path.isdir(sd):
            for d in os.listdir(sd):
                if d not in skills and os.path.exists(os.path.join(sd, d, ".ai_room")):
                    shutil.rmtree(os.path.join(sd, d), ignore_errors=True)
        if skills and base in ("claude", "codex", "gemini") and sd.split(os.sep)[-2] == "." + base:
            for n, s in skills.items():
                dst = os.path.join(sd, n)
                src_m = os.path.getmtime(os.path.join(s["path"], "SKILL.md"))
                mark = os.path.join(dst, ".ai_room")
                if not os.path.exists(mark) or os.path.getmtime(mark) < src_m:
                    shutil.rmtree(dst, ignore_errors=True)
                    shutil.copytree(s["path"], dst, ignore=shutil.ignore_patterns(".git", "node_modules"))
                    open(mark, "w").close()
    if not servers:
        return []
    if base == "claude":
        conf = {}
        for n, s in servers.items():
            if s["type"] == "http":
                conf[n] = {"type": "http", "url": s["url"], **({"headers": s["headers"]} if s.get("headers") else {})}
            else:
                c, a = win_cmd(s["command"], s["args"])
                conf[n] = {"command": c, "args": a, "env": s.get("env", {})}
        f = os.path.join(ws, ".ai_room", "mcp.json")
        os.makedirs(os.path.dirname(f), exist_ok=True)
        save_json(f, {"mcpServers": conf})
        return ["--mcp-config", f, "--allowedTools"] + [f"mcp__{n}" for n in servers]
    if base == "codex":
        out = []
        for n, s in servers.items():
            if s["type"] == "http":
                out += ["-c", f"mcp_servers.{n}.url={toml_val(s['url'])}"]
            else:
                c, a = win_cmd(s["command"], s["args"])
                out += ["-c", f"mcp_servers.{n}.command={toml_val(c)}", "-c", f"mcp_servers.{n}.args={toml_val(a)}"]
                if s.get("env"):
                    out += ["-c", f"mcp_servers.{n}.env={toml_val(s['env'])}"]
        return out
    if base == "gemini":
        f = os.path.join(ws, ".gemini", "settings.json")
        cfg = load_json(f, {})
        cfg["mcpServers"] = {n: ({"httpUrl": s["url"], **({"headers": s["headers"]} if s.get("headers") else {})} if s["type"] == "http"
                                 else {"command": win_cmd(s["command"], s["args"])[0], "args": win_cmd(s["command"], s["args"])[1],
                                       "env": s.get("env", {})}) for n, s in servers.items()}
        os.makedirs(os.path.dirname(f), exist_ok=True)
        save_json(f, cfg)
        return ["--allowed-mcp-server-names"] + list(servers)
    return []


def ext_rules(name):
    """프롬프트 1계층에 들어갈 확장 안내 (모든 CLI가 파일을 읽어 스킬을 따를 수 있게)"""
    skills = [(n, s) for n, s in EXT["skills"].items() if for_agent(s, name)]
    mcp = [n for n, s in EXT["mcp"].items() if for_agent(s, name)]
    lines = []
    if skills:
        lines.append("- 쓸 수 있는 스킬 (관련된 일이면 먼저 SKILL.md를 읽고 그대로 따르라):")
        lines += [f"  · {n}: {s['description'][:120]} → {os.path.join(s['path'], 'SKILL.md')}" for n, s in skills[:40]]
    if mcp:
        lines.append(f"- 연결된 MCP 도구 서버: {', '.join(mcp)} (필요하면 그 도구를 직접 써라)")
    return lines


# ---- 추천 확장: 브라우저·유튜브·영상 편집·비서 ----
PRESET_SKILLS = {
    "브라우저-사용": ("웹사이트를 열어 읽고, 클릭·입력·로그인 유지 상태로 작업할 때",
                  """# 브라우저 사용
- 'browser' MCP(Playwright) 도구로 페이지를 연다: browser_navigate → browser_snapshot으로 화면 구조를 읽고 → browser_click / browser_type 으로 조작.
- 로그인은 사용자가 처음 한 번 열린 브라우저 창에서 직접 한다. 이후에는 로그인 상태가 유지된다(프로필 폴더 공유).
- 비밀번호·인증 코드는 절대 대신 입력하지 말고 사용자에게 창에서 직접 입력해 달라고 보고하라.
- 결제·송금·삭제·게시처럼 되돌리기 어려운 버튼은 누르기 전에 무엇을 누를지 보고하고 사용자 확인을 받아라.
- 작업 결과는 스크린샷(browser_take_screenshot)을 작업 공간에 저장해 파일 이름으로 보고하라."""),
    "영상-편집": ("영상 자르기·합치기·자막·BGM·쇼츠(9:16) 변환·썸네일 추출 등 영상 편집",
              """# 영상 편집 (ffmpeg)
- 먼저 `ffmpeg -version`으로 설치를 확인한다. 없으면 '[파일·도구]에서 ffmpeg 설치가 필요'하다고 보고.
- 원본은 절대 덮어쓰지 말고 결과는 작업 공간에 새 파일로 저장한다.
- 자주 쓰는 명령:
  - 자르기: ffmpeg -ss 00:00:05 -to 00:00:20 -i in.mp4 -c:v libx264 -c:a aac out.mp4
  - 합치기: list.txt(file 'a.mp4' 줄들) 만든 뒤 ffmpeg -f concat -safe 0 -i list.txt -c copy out.mp4
  - 쇼츠 9:16: ffmpeg -i in.mp4 -vf "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920" -c:a copy shorts.mp4
  - 자막 입히기: ffmpeg -i in.mp4 -vf "subtitles=sub.srt:force_style='FontName=Malgun Gothic,FontSize=14'" out.mp4
  - BGM 섞기: ffmpeg -i in.mp4 -i bgm.mp3 -filter_complex "[1:a]volume=0.15[b];[0:a][b]amix=inputs=2:duration=first" -c:v copy out.mp4
  - 썸네일: ffmpeg -ss 00:00:03 -i in.mp4 -frames:v 1 thumb.jpg
- 만든 뒤 ffprobe로 길이·해상도를 확인해 보고하라. 자막(.srt)이 필요하면 직접 작성한다."""),
    "유튜브-업로드": ("유튜브(YouTube Studio)에 영상 올리기·제목·설명·태그·썸네일·공개 설정",
                "# 유튜브 업로드 (브라우저로 YouTube Studio 사용)\n"
                "- 'browser' MCP로 https://studio.youtube.com 을 연다. 로그인 안 돼 있으면 사용자에게 열린 창에서 로그인해 달라고 보고하고 멈춘다.\n"
                "- 만들기(업로드) → 파일 선택에 작업 공간의 영상 경로를 넣는다 (browser_file_upload).\n"
                "- 제목·설명·태그·썸네일을 채운다. '아동용 아님'을 고른다(사용자가 달리 말하지 않으면).\n"
                "- 공개 범위는 사용자가 '공개'라고 분명히 말하지 않았으면 **비공개**로 둔다. 예약을 요청받으면 그 시각으로 예약.\n"
                "- 업로드가 끝나면 영상 링크와 설정한 내용을 보고하고, 화면 스크린샷을 작업 공간에 저장한다.\n"
                "- 저작권 확인 경고가 뜨면 그대로 보고한다."),
    "비서-업무": ("메일·일정·문서 정리, 회의록, 할 일 관리, 자료 조사 등 비서 업무",
              "# 비서 업무\n"
              "- 연결된 MCP(메일·캘린더·노션 등)가 있으면 그 도구를 쓰고, 없으면 'browser' MCP로 웹(Gmail·네이버 메일·구글 캘린더 등)에서 한다.\n"
              "- 메일·메시지는 기본적으로 **초안만** 만들고, 보낼 내용을 보고해 사용자 확인 후 보낸다(사용자가 바로 보내라고 했으면 보냄).\n"
              "- 일정은 날짜·시간·장소를 다시 확인해 등록하고, 등록 결과를 보고한다.\n"
              "- 할 일·결정 사항은 프로젝트 메모리에 남길 가치가 있으면 '[기억] 내용' 줄로 적는다.\n"
              "- 조사 결과는 출처 링크와 함께 작업 공간에 .md 또는 .docx로 저장한다."),
}


def install_presets():
    prof = os.path.join(BASE, "browser_profile")
    add_mcp("browser", {"command": "npx", "args": ["-y", "@playwright/mcp@latest", "--user-data-dir", prof]})
    for n, (desc, body) in PRESET_SKILLS.items():
        add_skill_dir(write_skill(n, desc, body))
    save_ext()
    return ["MCP browser (Playwright, 로그인 유지 프로필)"] + [f"스킬 {n}" for n in PRESET_SKILLS]


# ======================= 프로젝트 메모리 · 노하우 =======================
GLOBAL_MEM = os.path.join(BASE, "global_memory.md")


def mem_paths(room):
    d = os.path.join(rooms[room]["dir"], "메모리")
    return os.path.join(d, "memory.md"), os.path.join(d, "노하우.md")


def mem_add(path, line, who):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    old = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
    if line.strip() and line.strip() not in old:
        write_atomic(path, old + f"- {line.strip()}  ({time.strftime('%Y-%m-%d')}, {who})\n")
        return True
    return False


def mem_forget(room, word):
    n = 0
    for path in (*mem_paths(room), GLOBAL_MEM):
        if os.path.exists(path):
            lines = open(path, encoding="utf-8").read().splitlines(True)
            keep = [l for l in lines if word not in l]
            n += len(lines) - len(keep)
            write_atomic(path, "".join(keep))
    return n


def tail(path, n):
    t = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
    return t[-n:]


def mem_rules(room):
    mem, know = mem_paths(room)
    parts = []
    for title, text in (("사용자 공통 메모리", tail(GLOBAL_MEM, 2000)), ("이 프로젝트 메모리", tail(mem, 4000)),
                        ("이 프로젝트 노하우 (지난 작업에서 배운 점)", tail(know, 3000))):
        if text.strip():
            parts.append(f"- {title}:\n" + "\n".join("  " + l for l in text.strip().splitlines()))
    parts.append("- 오래 기억할 사실·결정·사용자 선호가 생기면 답 마지막에 '[기억] 내용' 한 줄로 적어라 (프로젝트 메모리에 저장됨).")
    return parts


MEM_TAG = re.compile(r"^\s*\[기억\]\s*(.+)$", re.M)


def capture_memory(room, who, text):
    mem, _ = mem_paths(room)
    saved = [m for m in MEM_TAG.findall(text) if mem_add(mem, m, who)]
    if saved:
        add(room, "진행", f"메모리에 저장 ({who}): " + " / ".join(s[:60] for s in saved))


def unpack_stage(batch):
    """올린 파일 묶음 → 폴더. zip·.skill 하나면 풀어서."""
    d = os.path.join(STAGE_DIR, batch)
    files = [os.path.join(dp, f) for dp, _, fs in os.walk(d) for f in fs]
    if len(files) == 1 and files[0].lower().endswith((".zip", ".skill")):
        import zipfile
        out = os.path.join(d, "_unzipped")
        with zipfile.ZipFile(files[0]) as z:
            for zi in z.infolist():
                target = os.path.realpath(os.path.join(out, zi.filename))
                if os.path.commonpath([target, os.path.realpath(out)]) == os.path.realpath(out):
                    z.extract(zi, out)
        return out
    subs = [x for x in os.listdir(d)] if os.path.isdir(d) else []
    return os.path.join(d, subs[0]) if len(subs) == 1 and os.path.isdir(os.path.join(d, subs[0])) else d


def ext_post(path, b):
    """확장·메모리 저장 요청 처리 → {"msg": ...} 또는 {"error": ...}"""
    try:
        if path == "/ext/mcp":
            name, line, envtxt = b.get("name", "").strip(), b.get("line", "").strip(), b.get("env", "")
            if not MCP_NAME.fullmatch(name):
                return {"error": "MCP 이름은 영문·숫자·-·_ 만 (예: notion, browser)"}
            env = dict(l.split("=", 1) for l in envtxt.splitlines() if "=" in l)
            env = {k.strip(): v.strip() for k, v in env.items()}
            if line.startswith(("http://", "https://")):
                spec = {"url": line, "headers": env}
            else:
                args = split_cmd(line)
                if not args:
                    return {"error": "실행 명령이나 URL을 넣으세요"}
                spec = {"command": args[0], "args": args[1:], "env": {**EXT["mcp"].get(name, {}).get("env", {}), **env}}
            add_mcp(name, spec, agents=b.get("agents", "all"))
            save_ext()
            return {"msg": f"MCP '{name}' 등록"}
        if path == "/ext/mcp_json":
            data = json.loads(b.get("json", "") or "{}")
            servers = data.get("mcpServers", data.get("mcp_servers", data)) if isinstance(data, dict) else {}
            got = [n for k, v in servers.items() if isinstance(v, dict) for n in [add_mcp(k, v)] if n]
            save_ext()
            return {"msg": f"MCP {len(got)}개 등록: {', '.join(got)}" if got else "JSON에서 MCP 서버를 찾지 못했습니다"}
        if path == "/ext/local":
            got = import_local()
            return {"msg": ("가져왔습니다: " + ", ".join(got)) if got else "새로 가져올 MCP·스킬이 없습니다"}
        if path == "/ext/presets":
            return {"msg": "설치했습니다: " + ", ".join(install_presets()) +
                           ".\n처음 브라우저를 쓸 때 열리는 창에서 유튜브·메일 등에 한 번 로그인해 두세요. 영상 편집에는 [파일·도구]의 ffmpeg가 필요합니다."}
        if path == "/ext/skill":
            name, desc, body = b.get("name", "").strip(), b.get("description", "").strip(), b.get("body", "")
            if not name or not desc or not body.strip():
                return {"error": "이름·설명(언제 쓰는지)·내용을 모두 넣으세요"}
            n = add_skill_dir(write_skill(name, desc, body), agents=b.get("agents", "all"))
            save_ext()
            return {"msg": f"스킬 '{n}' 저장"}
        if path == "/ext/install":
            kind, url, batch = b.get("kind", "plugin"), b.get("url", "").strip(), b.get("batch", "")
            if url:
                if re.fullmatch(r"[\w.-]+/[\w.-]+", url):
                    url = f"https://github.com/{url}"
                if not re.match(r"(https://|git@)", url):
                    return {"error": "https:// Git 주소나 '계정/저장소' 형식으로 넣으세요"}
                git = which_tool("git")
                if not git:
                    return {"error": "Git이 없습니다. [파일·도구]에서 Git을 설치하세요"}
                name = re.sub(r"\.git$", "", url.rstrip("/").split("/")[-1])
                dest = os.path.join(PLUGINS_DIR, name)
                shutil.rmtree(dest, ignore_errors=True)
                r = subprocess.run([git, "clone", "--depth", "1", url, dest], capture_output=True, text=True, timeout=300)
                if r.returncode:
                    return {"error": "내려받기 실패: " + (r.stderr.strip().splitlines() or ["?"])[-1]}
                folder, source = dest, url
            elif batch:
                folder = unpack_stage(re.sub(r"[^0-9A-Za-z_]", "", batch))
                name, source = (b.get("name") or os.path.basename(folder.rstrip("/\\")) or "upload"), "올린 파일"
                if kind == "plugin":
                    dest = os.path.join(PLUGINS_DIR, re.sub(r"[^\w가-힣-]", "-", name)[:40])
                    shutil.rmtree(dest, ignore_errors=True)
                    shutil.copytree(folder, dest)
                    folder = dest
            else:
                return {"error": "Git 주소를 넣거나 파일·폴더를 올리세요"}
            if kind == "skill":
                got = import_tree(folder, "")
                save_ext()
                if batch:
                    shutil.rmtree(os.path.join(STAGE_DIR, batch), ignore_errors=True)
                return {"msg": f"스킬 {len(got['skills'])}개 등록: {', '.join(got['skills'])}" if got["skills"] else "SKILL.md가 든 폴더를 찾지 못했습니다"}
            n, got = install_plugin(name, folder, source)
            if batch:
                shutil.rmtree(os.path.join(STAGE_DIR, batch), ignore_errors=True)
            return {"msg": f"플러그인 '{n}' 설치: 스킬 {len(got['skills'])}개, MCP {len(got['mcp'])}개" +
                           ("" if got["skills"] or got["mcp"] else " (가져올 스킬·MCP를 찾지 못했습니다)")}
        if path == "/ext/delete":
            kind, name = b.get("kind"), b.get("name", "")
            if kind == "plugins":
                remove_plugin(name)
            elif kind in ("mcp", "skills") and name in EXT[kind]:
                item = EXT[kind].pop(name)
                if kind == "skills" and item["path"].startswith(SKILLS_DIR):
                    shutil.rmtree(item["path"], ignore_errors=True)
            save_ext()
            return {"msg": "삭제했습니다"}
        if path == "/ext/agents":
            kind, name, ags = b.get("kind"), b.get("name", ""), b.get("agents", "all")
            if kind in ("mcp", "skills") and name in EXT[kind]:
                EXT[kind][name]["agents"] = ags if ags == "all" else [a for a in ags if a in AGENTS]
                save_ext()
            return {"msg": "적용 대상 변경"}
        if path == "/memory":
            room, which, text = b.get("room", ""), b.get("which", ""), b.get("text", "")
            if room not in rooms or which not in ("project", "knowhow", "global"):
                return {"error": "잘못된 요청"}
            f = {"project": mem_paths(room)[0], "knowhow": mem_paths(room)[1], "global": GLOBAL_MEM}[which]
            os.makedirs(os.path.dirname(f), exist_ok=True)
            write_atomic(f, text if text.endswith("\n") or not text else text + "\n")
            return {"msg": "저장했습니다"}
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        return {"error": f"처리 실패: {e}"}
    return {"error": "알 수 없는 요청"}


def mentions(text):
    names = sorted(AGENTS, key=len, reverse=True)
    found = re.findall(r"@(" + "|".join(map(re.escape, names + ["모두"])) + r")", text)
    if "모두" in found:
        return list(AGENTS)
    return [n for n in dict.fromkeys(found) if n in AGENTS]
BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def open_room(name, workdir=""):
    d = os.path.join(ROOMS, name)
    os.makedirs(d, exist_ok=True)
    cfg = os.path.join(d, "room.json")
    if not workdir and os.path.exists(cfg):
        workdir = json.load(open(cfg, encoding="utf-8")).get("dir", "")
    workdir = workdir or os.path.join(d, "workspace")
    os.makedirs(workdir, exist_ok=True)
    owner = load_json(cfg, {}).get("owner", "")
    save_json(cfg, {"dir": workdir, "owner": owner})
    log, msgs = os.path.join(d, "chat.jsonl"), []
    if os.path.exists(log):
        for l in open(log, encoding="utf-8", errors="replace"):
            try:
                msgs.append(json.loads(l))
            except ValueError:            # 꺼지면서 반쯤 써진 줄은 건너뜀
                pass
    for i, m in enumerate(msgs):
        m["id"] = i
    rooms[name] = {"dir": workdir, "msgs": msgs, "owner": owner}
    stale = [c for c in cards_of(name) if c["status"] not in CARD_DONE]
    for c in stale:                     # 앱이 꺼질 때 진행 중이던 카드
        c.update(status="중단", reason="앱 재시작", verdict="앱 재시작으로 중단 — '#%d 다시 해줘'로 재개" % c["id"])
    if stale:
        save_cards(name)


def new_room(name, workdir):
    if not name or len(name) > 40 or BAD_NAME.search(name) or name.strip(".") == "":
        return "방 이름에 \\ / : * ? \" < > | 는 쓸 수 없습니다"
    if name in rooms:
        return "이미 있는 방입니다"
    if workdir and not os.path.isdir(workdir):
        return "폴더가 없습니다: " + workdir
    with lock:
        open_room(name, workdir)
    return ""


def add(room, who, text, files=None):
    """대화 기록 추가: 한 줄씩 덧붙이고 디스크에 바로 기록 (읽을 때 깨진 줄은 건너뜀)"""
    with lock:
        msgs = rooms[room]["msgs"]
        m = {"id": len(msgs), "who": who, "text": text, "t": time.strftime("%H:%M")}
        if files:
            m["files"] = files
        msgs.append(m)
        with open(os.path.join(ROOMS, room, "chat.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(m, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())


def dispatch(room, text, hops=0, sender=None):
    for n in mentions(text):
        if n != sender:
            threading.Thread(target=run_agent, args=(room, n, hops), daemon=True).start()


# ======================= 1단계: 실행 관리자 =======================
SLOTS = {}             # AI 이름 -> 잠금 (AI마다 한 번에 하나씩 실행)
RUNNING = {}           # (방, AI) -> 실행 중 표시


def slot(name):
    with lock:
        return SLOTS.setdefault(name, threading.Lock())


def stop_gen(room):
    return rooms[room].get("stop_gen", 0)


def stop_room(room):
    """@그만: 진행 중인 토론·작업 중지 + 이 방에서 실행 중·대기 중인 AI 호출을 모두 취소"""
    rooms[room]["stop_gen"] = stop_gen(room) + 1
    if room in jobs:
        jobs[room].set()


HEALTH = {}            # AI 이름 -> (확인 시각, 정상 여부, 한 줄 사유)
HEALTH_TTL = 600


def classify(out):
    """오류를 ('perm' 고쳐야 함 | 'temp' 일시적 | 'cancel' | 'other', 한 줄 사유)로 분류"""
    low = out.lower()
    if out == CANCELLED:
        return "cancel", "사용자 취소"
    if out == TIMED_OUT:
        return "other", "시간 초과"
    if "명령을 찾을 수 없음" in out or "CLI 실행 불가" in out:
        return "perm", "CLI 없음·실행 불가"
    if re.search(r"rate.?limit|429|overloaded|503|502|temporarily", low):
        return "temp", "일시적 과부하"
    if re.search(r"model.{0,60}(not supported|not found|does not exist|not available|invalid)|model_not_found|unknown model", low):
        return "perm", "모델 사용 불가"
    if re.search(r"no longer supported|code assist for individuals", low):
        return "perm", "로그인 방식 막힘 (API 키 필요)"
    if re.search(r"auth|login|log in|oauth|401|403|unauthori[sz]ed|api key|credential|expired", low):
        return "perm", "인증 필요"
    if re.search(r"timed? ?out|econnreset|etimedout|enotfound|network|socket|connection (reset|refused|closed|error)", low):
        return "temp", "일시적 연결 오류"
    first = next((l for l in out.replace("(오류)", "").splitlines() if l.strip()), "알 수 없는 오류")
    return "other", first.strip()[:100]


def run_retry(agent, prompt, cwd, on_line=None, dirs=(), timeout=1800, tries=3, cancel=None, more=()):
    """일시적 연결 오류만 재시도(5초·15초 뒤). 인증·모델 오류·취소는 바로 끝."""
    for i in range(tries):
        out, ok = run_cli(agent, prompt, cwd, timeout=timeout, on_line=on_line, dirs=dirs, cancel=cancel, more=more)
        if ok or classify(out)[0] != "temp" or i == tries - 1:
            return out, ok
        if on_line:
            on_line(f"일시적 오류 — {5 + 10 * i}초 뒤 재시도 ({i + 1}/{tries - 1})")
        for _ in range((5 + 10 * i) * 2):
            if cancel and cancel():
                return CANCELLED, False
            time.sleep(0.5)


def quick_check(agent):
    """1~2초 사전 진단: CLI가 있고 실행되는지만 본다 (AI 호출 없음)"""
    exe = find_exe(agent["cmd"])
    if not exe:
        return False, "CLI 없음"
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, timeout=3, stdin=subprocess.DEVNULL)
        return (True, "") if r.returncode == 0 else (False, "CLI 실행 불가")
    except (OSError, subprocess.TimeoutExpired):
        return False, "CLI 실행 불가"


def health(name):
    h = HEALTH.get(name)
    if h and h[1] and now() - h[0] < HEALTH_TTL:
        return h
    ok, why = quick_check(AGENTS[name])
    if ok:
        out, ok = run_retry(AGENTS[name], "'OK'라고만 답해.", BASE, timeout=150, tries=2)
        why = "" if ok else classify(out)[1]
    HEALTH[name] = (now(), ok, why)
    return HEALTH[name]


def preflight(room, names):
    """시작 전에 응답 가능한 AI만 골라낸다. 고장 난 AI는 한 줄로 알리고 제외."""
    for n in names:
        busy[(room, n)] = {"t0": time.time(), "last": "응답 확인 중"}
    res = {}

    def chk(n):
        try:
            res[n] = health(n)
        finally:
            busy.pop((room, n), None)
    ts = [threading.Thread(target=chk, args=(n,), daemon=True) for n in names]
    [t.start() for t in ts]
    [t.join() for t in ts]
    bad = [f"{n}({res[n][2]})" for n in names if n in res and not res[n][1]]
    if bad:
        add(room, "진행", "제외: " + ", ".join(bad) + " → [AI 관리]에서 해결하면 다음부터 참여")
    return [n for n in names if n in res and res[n][1]]


def owner_of(room):
    o = rooms[room].get("owner", "")
    return o if o in AGENTS else pick_lead()


def snapshot(roots, limit=5000):
    """변경 파일 추적용: 경로 -> 수정 시각. 프로젝트 폴더에서는 agents(다른 AI 공간)를 빼고 본다"""
    snap = {}
    for root in roots:
        for dp, dns, fns in os.walk(root):
            dns[:] = [d for d in dns if d not in SKIP_DIRS and not d.startswith(".")
                      and not (dp == root and d == "agents" and os.path.basename(os.path.dirname(root)) != "agents")]
            for fn in fns:
                fp = os.path.join(dp, fn)
                try:
                    snap[fp] = os.stat(fp).st_mtime
                except OSError:
                    pass
                if len(snap) >= limit:
                    return snap
    return snap


GUIDE = """<!-- ai_room 자동 생성: 이 줄을 지우면 직접 고친 내용이 유지됩니다 -->
# ai_room 작업 규칙 — {name}

{rules}

## 결과물 만드는 법 (이 PC의 도구 사용)
- 코딩·빌드·실행·디버깅: 직접 실행해서 확인하고, 실패하면 원인을 찾아 고친 뒤 결과를 보고
- PPT: python-pptx로 .pptx 생성 / Word: python-docx로 .docx / 엑셀: openpyxl로 .xlsx
- 한글(HWP/HWPX): 한글 프로그램이 있으면 pywin32(win32com, "HWPFrame.HwpObject")로 작성·저장, 없으면 .docx로 만들고 그렇다고 알림
- LaTeX: .tex 작성 후 xelatex(한글은 kotex 패키지)로 PDF 컴파일, 오류는 .log를 보고 고침
- PDF: reportlab·pypdf, 또는 LibreOffice(soffice --headless --convert-to pdf)로 변환
- 이미지: 쓸 수 있는 이미지 생성 도구가 있으면 사용, 없으면 matplotlib·Pillow·SVG로 그려 .png로 저장
- 필요한 파이썬 패키지가 없으면 pip로 설치(권한이 있을 때)하거나 설치가 필요하다고 보고
- 비서 업무(메일·일정·노션 등): 이 CLI에 연결된 MCP 도구가 있으면 사용
"""


def rules_of(room, name):
    """프롬프트 1계층: 항상 지킬 규칙"""
    proj, owner = rooms[room]["dir"], owner_of(room)
    ws = os.path.join(proj, "agents", name)
    return "\n".join([
        f"- 너는 ai_room '{room}' 프로젝트 단톡방의 '{name}'이다. 멤버: 나(사용자), {', '.join(AGENTS)}.",
        f"- 너 전용 작업 공간(현재 폴더): {ws} — 결과물은 모두 여기에 저장하고, 보고할 때 파일 이름을 적어라.",
        f"- 프로젝트 폴더(공용): {proj} — " + ("너는 담당이다. 공용 파일 수정은 너만 한다." if owner == name else
                                         f"읽기만 하라. 수정은 담당 '{owner}'만 한다. 바꿀 내용은 네 작업 공간에 만들어 보고하라."),
        f"- 다른 AI 작업 공간: {os.path.join(proj, 'agents')}\\<이름> — 읽기만. 절대 수정하지 마라.",
        "- 프로젝트 폴더 밖의 파일은 읽거나 바꾸지 마라.",
        "- 되돌릴 수 없는 명령 금지: 폴더 통째 삭제(rm -rf, rmdir /s, Remove-Item -Recurse), 디스크 포맷, git push --force, git reset --hard, 시스템 설정 변경.",
        f"- 권한: {PERMS[perm_of(AGENTS[name])]}. 권한이 부족해서 못 하는 일은 무엇이 필요한지 보고하라.",
        "- 사용자가 첨부한 파일은 (첨부: 경로)로 표시된다. 필요하면 그 파일을 직접 열어 보라.",
    ] + ext_rules(name) + mem_rules(room))


def agent_ws(room, name):
    """프로젝트 폴더 안에 AI별 작업 공간을 만들고 작업 지침 파일을 넣는다."""
    ws = os.path.join(rooms[room]["dir"], "agents", name)
    os.makedirs(ws, exist_ok=True)
    text = GUIDE.format(name=name, rules=rules_of(room, name))
    for fn in ("CLAUDE.md", "AGENTS.md", "GEMINI.md"):   # claude / codex / gemini 가 자동으로 읽는 파일
        f = os.path.join(ws, fn)
        if not os.path.exists(f) or open(f, encoding="utf-8").read().startswith("<!-- ai_room 자동 생성"):
            write_atomic(f, text)
    return ws


def history_text(room, n=30):
    proj = rooms[room]["dir"]
    with lock:
        ms = rooms[room]["msgs"][-n:]
    return "\n".join(f"[{m['who']}] {m['text'][:4000]}" +
                     (f"\n(첨부: {', '.join(os.path.join(proj, f) for f in m['files'])})" if m.get("files") else "")
                     for m in ms)


def speak(room, name, task, strip=None, info=None, post=True):
    """AI 한 명이 한 번 말한다. AI마다 한 번에 하나씩(대기열), @그만이면 대기 중이든 실행 중이든 취소.
    info(dict)에 실패 사유(reason)와 바뀐 파일(changed)을 채워 준다. 실패하면 한 줄 오류만 남기고 ''."""
    info = {} if info is None else info
    agent = AGENTS.get(name)
    if not agent:
        info["reason"] = "없는 AI"
        return ""
    key, gen = (room, name), stop_gen(room)
    cancel = lambda: stop_gen(room) != gen
    busy[key] = {"t0": time.time(), "last": "대기 중 (앞 작업이 끝나면 시작)"}
    lk = slot(name)
    try:
        while not lk.acquire(timeout=0.5):        # 대기열: 취소된 대기 작업은 시작하지 않는다
            if cancel():
                info["reason"] = "사용자 취소"
                return ""
        try:
            if cancel():
                info["reason"] = "사용자 취소"
                return ""
            busy[key] = {"t0": time.time(), "last": ""}
            ws = agent_ws(room, name)
            proj = rooms[room]["dir"]
            prompt = (f"[1. 규칙 — 항상 지킬 것]\n{rules_of(room, name)}\n\n"
                      f"[2. 지금 할 일]\n{task}\n\n"
                      f"[3. 최근 대화]\n{history_text(room)}\n\n[{name}]")
            # 공용 폴더 쓰기 범위는 담당에게만 연다 (codex는 샌드박스로 실제 차단, 나머지는 규칙으로 제한)
            dirs = [proj] if (owner_of(room) == name or base_name(agent["cmd"]) != "codex") else []
            before = snapshot([ws, proj])
            out, ok = run_retry(agent, prompt, ws, dirs=dirs, cancel=cancel, more=ext_args(name, ws),
                                on_line=lambda l: busy.get(key, {}).update(last=l[:140]))
            after = snapshot([ws, proj])
            info["changed"] = sorted(os.path.relpath(p, proj).replace("\\", "/") for p, t in after.items()
                                     if before.get(p) != t and os.path.basename(p) not in HIDE_FILES)[:50]
        finally:
            lk.release()
        if not ok:
            kind, why = classify(out)
            info["reason"] = why
            if kind == "perm":
                HEALTH[name] = (now(), False, why)
            if post:
                add(room, name, f"⚠ 중단 — {why}" if kind == "cancel" else f"⚠ 응답 실패 — {why} ([AI 관리] → 점검에서 해결)")
            return ""
        HEALTH[name] = (now(), True, "")
        if post:
            add(room, name, strip(out) if strip else out)
            capture_memory(room, name, out)
        return out
    finally:
        busy.pop(key, None)


def run_agent(room, name, hops):
    out = speak(room, name, "최근 대화를 읽고 마지막으로 너를 부른 말에 한국어로 답하라.\n"
                            "다른 AI의 의견이 꼭 필요할 때만 @이름 으로 불러라.")
    if out and hops < MAX_HOPS:
        dispatch(room, out, hops + 1, sender=name)


def save_summary(room, who, kind, title, members, extra=""):
    out = speak(room, who,
                f"지금까지의 {kind}을(를) 아래 형식의 마크다운으로 요약하라. 다른 말은 쓰지 마라.\n"
                "## 결론\n## 미합의 사항 (사용자가 결정할 것)\n## 담당자\n## 다음 행동\n"
                "## 배운 점 (다음 작업에 쓸 노하우: 잘 된 방법, 막혔던 점과 해결, 피할 것 — 한 줄씩)")
    if not out:
        return add(room, "진행", f"{kind} 요약을 만들지 못했습니다 ({who} 응답 실패)")
    folder = os.path.join(rooms[room]["dir"], "회의록")
    os.makedirs(folder, exist_ok=True)
    fname = f"{time.strftime('%Y-%m-%d_%H%M')}_{kind}_{re.sub(r'[^0-9A-Za-z가-힣]+', '_', title)[:30].strip('_')}.md"
    write_atomic(os.path.join(folder, fname),
                 f"# {kind} 요약 — {title}\n\n- 일시: {time.strftime('%Y-%m-%d %H:%M')}\n- 방: {room}\n"
                 f"- 참여: {', '.join(members)}\n\n{out}\n" + (f"\n{extra}\n" if extra else ""))
    add(room, "진행", f"요약 저장: 회의록/{fname}")
    m = re.search(r"##\s*배운 점[^\n]*\n(.*?)(?=\n##\s|\Z)", out, re.S)
    lessons = [re.sub(r"^\s*[-*•\d.)]+\s*", "", l).strip() for l in (m.group(1).splitlines() if m else []) if l.strip()]
    know = mem_paths(room)[1]
    saved = [l for l in lessons if l and mem_add(know, f"[{kind}: {title[:30]}] {l}", who)]
    if saved:
        add(room, "진행", f"노하우 {len(saved)}개를 메모리/노하우.md에 쌓았습니다")


ROLES = [("초안", "핵심 주장과 구체안을 낸다"), ("검증", "앞 의견의 사실·수치·실행 가능성을 확인한다"),
         ("반론", "약점과 반례, 대안을 제시한다")]
NEW_TAG = re.compile(r"^\s*\[새 논점 (있음|없음)\]\s*$", re.M)


def debate(room, topic, max_rounds):
    stop = jobs[room]
    members = preflight(room, list(AGENTS))
    if len(members) < 2:
        add(room, "진행", "응답 가능한 AI가 2명 미만이라 토론을 시작하지 않습니다")
        return jobs.pop(room, None)
    role = {n: ROLES[i % 3] for i, n in enumerate(members)}
    add(room, "진행", f"토론 시작: {topic}\n" + ", ".join(f"{n}={role[n][0]}" for n in members) +
        f"\n(최대 {max_rounds}바퀴, 새 논점이 없으면 일찍 끝냄 · 멈추려면 @그만)")
    for r in range(max_rounds):
        new = False
        for n in members:
            if stop.is_set() or not HEALTH.get(n, (0, True))[1]:
                continue
            out = speak(room, n,
                        f"AI 토론 중 (주제: {topic}, {r + 1}바퀴). 네 역할은 '{role[n][0]}': {role[n][1]}. "
                        "앞 사람들 말을 구체적으로 받아서 3~5문장으로 말하라. 이미 나온 말은 반복하지 마라. 한국어, @멘션 금지.\n"
                        "마지막 줄에 새 논점을 냈으면 [새 논점 있음], 더 보탤 게 없으면 [새 논점 없음] 이라고만 써라.",
                        strip=lambda t: NEW_TAG.sub("", t).strip())
            if out and "[새 논점 없음]" not in out:
                new = True
        if stop.is_set():
            break
        if not new:
            add(room, "진행", f"새 논점이 없어 {r + 1}바퀴에서 토론을 마칩니다")
            break
    add(room, "진행", "토론 중지" if stop.is_set() else "토론 끝 — 요약을 만듭니다")
    alive = [n for n in members if HEALTH.get(n, (0, True))[1]]
    if alive and not stop.is_set():
        save_summary(room, alive[0], "토론", topic, members)
    jobs.pop(room, None)


def invite(spec):
    """'codex:gpt-6.2-sol' 형식의 CLI:모델을 하위 에이전트로 단톡방에 초대한다. (이름, 새로 초대했는지)"""
    cli, _, model = spec.partition(":")
    cli, model = cli.strip().lower(), model.strip()
    if not model or not re.fullmatch(r"[\w.\-\[\]]{1,80}", model):
        return None, False
    same = [a for a in AGENTS.values() if base_name(a["cmd"]) == cli]
    if not same and cli not in KNOWN:
        return None, False
    for n, a in AGENTS.items():
        if base_name(a["cmd"]) == cli and a.get("model") == model:
            return n, False
    tmpl = same[0] if same else {"cmd": KNOWN[cli]["cmd"]}
    name = base = re.sub(r"[\s@\\\[\]]", "", model)[:12]
    i = 2
    while name in AGENTS or name in RESERVED:
        name, i = f"{base[:10]}{i}", i + 1
    AGENTS[name] = {"cmd": tmpl["cmd"], "model": model, "perm": perm_of(tmpl) if same else "read", "role": "",
                    "env": dict(tmpl.get("env", {})), "color": PALETTE[len(AGENTS) % len(PALETTE)]}
    save_agents()
    return name, True


# ======================= 2단계: 카드 기반 요구사항·검증 =======================
TEMPLATES = {
    "버그": "버그 재현(절차·로그 확보) → 원인 수정 → 같은 절차로 다시 실행해 해결 확인",
    "기능": "요구사항 정리 → 구현 → 테스트 작성·실행 → 사용법 정리",
    "문서": "목차·핵심 메시지 → 초안 작성 → 사실·수치 검증 → 파일(docx·pptx·hwp·pdf)로 저장",
    "조사": "질문 정의 → 자료 수집(출처 포함) → 교차 검증 → 요약 보고서 저장",
}
CARD_DONE = {"완료", "반려", "실패", "검증 불가", "중단"}
DEFAULT_CRITERIA = "지시한 결과물이 작업 공간에 파일로 저장되어 있고, 열거나 실행해서 정상 동작이 확인됨"
CARD_LOCKS, WORKING = {}, set()
REMIND_AFTER, HOLD_AFTER = 30 * 60, 24 * 3600     # 카드 선택 대기: 30분 뒤 재알림, 24시간 뒤 보류함


def cards_of(room):
    rm = rooms[room]
    if "cards" not in rm:
        rm["cards"] = load_json(os.path.join(ROOMS, room, "cards.json"), [])
    return rm["cards"]


def save_cards(room):
    with lock:
        save_json(os.path.join(ROOMS, room, "cards.json"), cards_of(room))


def card_lock(room, cid):
    with lock:
        return CARD_LOCKS.setdefault((room, cid), threading.Lock())


def card_set(room, card, **kw):
    card.update(kw, t=time.strftime("%m-%d %H:%M"))
    save_cards(room)


def card_by_id(room, cid):
    return next((c for c in cards_of(room) if c["id"] == cid), None)


def new_card(room, job, who, request, criteria, lead, task):
    with lock:
        cs = cards_of(room)
        card = {"id": len(cs) + 1, "job": job, "who": who, "lead": lead, "task": task, "request": request,
                "criteria": criteria or DEFAULT_CRITERIA, "revisions": [], "version": 1, "done_v": 0,
                "status": "대기", "verifier": "", "result": "", "verdict": "", "reason": "", "files": [], "changed": []}
        cs.append(card)
    card_set(room, card)
    return card


def pick_verifier(members, who, lead):
    """검증 담당: '검증' 특기 → 다른 CLI → 리더 아닌 사람 순"""
    cand = [n for n in members if n != who and n in AGENTS and HEALTH.get(n, (0, True))[1]] or [lead]
    wb = base_name(AGENTS[who]["cmd"]) if who in AGENTS else ""
    return sorted(cand, key=lambda n: ("검증" not in AGENTS.get(n, {}).get("role", ""),
                                       base_name(AGENTS[n]["cmd"]) == wb if n in AGENTS else True, n == lead))[0]


def card_spec(card, proj, new_revs):
    revs = "\n".join(f"  v{r['v']}: {r['text']}" for r in card["revisions"]) or "  (없음)"
    files = "\n".join(f"  {os.path.join(proj, f)}" for f in card["files"]) or "  (아직 없음)"
    return (f"카드 #{card['id']} (버전 v{card['version']})\n- 최초 요청: {card['request']}\n- 완료 조건: {card['criteria']}\n"
            f"- 수정 지시 이력:\n{revs}\n- 결과 파일:\n{files}" +
            (f"\n- 이번에 새로 들어온 수정 지시: " + " / ".join(r["text"] for r in new_revs) if new_revs else ""))


def work_card(room, card, members):
    """카드 한 장 처리: 담당 작업 → 다른 AI 검증. 작업·검증 중에 들어온 수정 지시는 묶어서 다시 처리.
    버전 비교와 완료 저장은 카드 잠금 안에서 한다."""
    k = (room, card["id"])
    with lock:
        if k in WORKING:
            return
        WORKING.add(k)
    try:
        proj, who, lead = rooms[room]["dir"], card["who"], card["lead"]
        while True:
            with card_lock(room, card["id"]):
                v = card["version"]
                new_revs = [r for r in card["revisions"] if r["v"] > card["done_v"]]
            card_set(room, card, status="작업 중", reason="")
            info = {}
            res = speak(room, who, f"너는 리더 '{lead}'에게 카드를 받은 하위 에이전트다(역할: 초안).\n전체 작업: {card['task']}\n"
                                   f"{card_spec(card, proj, new_revs)}\n"
                                   + ("이번 수정 지시만 반영하라. 이미 된 부분은 건드리지 마라.\n" if new_revs and card["result"] else
                                      "완료 조건을 만족하도록 맡은 일만 수행하라.\n") +
                                   "보고 형식:\n■ 한 일\n■ 결과 (만든 파일 이름 포함)\n■ 남은 문제·다음 제안\n@멘션·[위임] 금지.", info=info)
            add(room, "진행", f"보고: {who} → {lead}  [카드 #{card['id']}]")
            if not res:
                why = info.get("reason", "응답 실패")
                st = "중단" if why in ("사용자 취소", "시간 초과") else "실패"
                return card_set(room, card, status=st, reason=why,
                                verdict=f"{who}: {why}" + (f" · 마지막 변경 파일: {', '.join(info.get('changed', [])[:5])}" if info.get("changed") else ""))
            files = list(dict.fromkeys(card["files"] + info.get("changed", [])))[:50]
            card_set(room, card, status="검증 중", result=res[:1500], files=files, changed=info.get("changed", []))
            vr = pick_verifier(members, who, lead)
            card_set(room, card, verifier=vr)
            add(room, "진행", f"검증: {vr} → {who}  [카드 #{card['id']} v{v}]")
            vinfo = {}
            verdict = speak(room, vr, f"너는 카드 #{card['id']}의 검증 담당이다(역할: 검증). 아래 카드를 기준으로 직접 확인하라 — "
                                      "파일 열어보기, 코드 실행, 사실·수치 대조 등.\n" + card_spec(card, proj, new_revs) + "\n"
                                      f"담당 보고:\n{res[:3000]}\n"
                                      + ("1) 이번 수정 지시가 반영됐는지 먼저 확인하고, 2) 완료 조건 전체를 최신 버전으로 한 번 더 확인하라.\n"
                                         if new_revs else "완료 조건 전체를 확인하라.\n") +
                                      "첫 줄에 [검증 통과] 또는 [검증 실패: 이유 한 줄]을 쓰고, 아래에 근거를 3줄 이내로. @멘션 금지.", info=vinfo)
            with card_lock(room, card["id"]):
                if card["version"] != v:            # 검증 중에 새 수정 지시가 들어옴 → 묶어서 다시
                    add(room, "진행", f"카드 #{card['id']}: 작업 중 들어온 수정 지시를 묶어서 다시 처리합니다")
                    continue
                if not verdict:
                    why = vinfo.get("reason", "응답 실패")
                    return card_set(room, card, status="중단" if why == "사용자 취소" else "검증 불가", reason=why,
                                    verdict=f"{vr}: {why}")
                first = verdict.strip().splitlines()[0]
                passed = "[검증 통과]" in first
                card_set(room, card, status="완료" if passed else "반려", verdict=first[:200], done_v=v if passed else card["done_v"])
            add(room, "진행", f"카드 #{card['id']} {card['status']} — {first[:120]}")
            return
    finally:
        with lock:
            WORKING.discard(k)


def add_revision(room, cid, text):
    """수정 지시를 카드에 붙인다. 작업 중이면 끝난 뒤 묶어서 처리, 쉬고 있으면 바로 다시 작업."""
    card = card_by_id(room, cid)
    if not card:
        return add(room, "진행", f"카드 #{cid}가 없습니다")
    with card_lock(room, cid):
        card["version"] += 1
        card["revisions"].append({"v": card["version"], "text": text, "t": time.strftime("%m-%d %H:%M")})
        save_cards(room)
    running = (room, cid) in WORKING
    add(room, "진행", f"카드 #{cid}에 수정 지시 추가 (v{card['version']})" + (" — 지금 작업이 끝나면 묶어서 반영" if running else " — 다시 작업 시작"))
    if not running:
        members = [n for n in AGENTS if HEALTH.get(n, (0, True))[1]]
        threading.Thread(target=work_card, args=(room, card, members), daemon=True).start()


# ---- 대상이 모호한 지시: 카드 선택 대기 → 30분 뒤 재알림 → 24시간 뒤 보류함 ----
def pending_of(room):
    rm = rooms[room]
    if "pending" not in rm:
        rm["pending"] = load_json(os.path.join(ROOMS, room, "pending.json"), [])
    return rm["pending"]


def save_pending(room):
    with lock:
        save_json(os.path.join(ROOMS, room, "pending.json"), pending_of(room))


def active_cards(room):
    return [c for c in cards_of(room) if c["status"] not in CARD_DONE]


def park(room, text):
    ps = pending_of(room)
    item = {"id": (max((p["id"] for p in ps), default=0) + 1), "text": text, "t0": now(), "reminded": False, "status": "대기"}
    ps.append(item)
    save_pending(room)
    opts = " · ".join(f"#{c['id']} {c['who']}({c['request'][:20]})" for c in active_cards(room))
    add(room, "진행", f"어느 카드에 대한 지시인가요? '#번호'로 답해 주세요 — {opts}\n(다른 카드는 계속 진행합니다)")


def tick():
    """카드 선택 대기 항목 점검 (30초마다, 테스트에서는 직접 호출)"""
    for room in list(rooms):
        changed = False
        for p in pending_of(room):
            if p["status"] != "대기":
                continue
            age = now() - p["t0"]
            if age >= HOLD_AFTER:
                p["status"], changed = "보류", True
                add(room, "진행", f"24시간 동안 카드를 고르지 않아 보류함으로 옮겼습니다 (원문 그대로 보관): {p['text']}")
            elif age >= REMIND_AFTER and not p["reminded"]:
                p["reminded"], changed = True, True
                add(room, "진행", f"아직 카드를 고르지 않은 지시가 있습니다: \"{p['text'][:60]}\" — '#번호'로 답해 주세요")
        if changed:
            save_pending(room)


def ticker():
    while True:
        time.sleep(30)
        try:
            tick()
        except Exception as e:   # 점검 실패가 앱을 멈추지 않게
            print("tick 오류:", e)


def board(room, job):
    cs = [c for c in cards_of(room) if c["job"] == job]
    return "\n".join(f"#{c['id']} [{c['status']}] v{c['version']} {c['who']}: {c['request'][:80]}" +
                     (f" — {c['verdict'][:80]}" if c["verdict"] else "") for c in cs) or "(아직 없음)"


def orchestrate(room, lead, task, template=""):
    """리더가 일을 카드로 나눠 맡기고, 각 카드는 다른 AI의 검증을 받아야 완료된다."""
    stop, job = jobs[room], time.strftime("%Y%m%d%H%M%S")
    members = preflight(room, list(AGENTS))
    if lead not in members:
        lead = next((n for n in [pick_lead()] + members if n in members), "")
    if not lead:
        add(room, "진행", "응답 가능한 AI가 없어 작업을 시작하지 않습니다")
        return jobs.pop(room, None)
    add(room, "진행", f"작업 시작 — 리더: {lead} · 공용 폴더 담당: {owner_of(room)}\n{task}" +
        (f"\n양식: {template}" if template else "") + "\n(멈추려면 @그만 · 진행 중 '#카드번호 수정 내용'으로 수정 지시)")
    for step in range(MAX_STEPS):
        if stop.is_set():
            break
        alive = [n for n in members if HEALTH.get(n, (0, True))[1]]
        roster = "\n".join(f"- {n}: {base_name(AGENTS[n]['cmd'])} CLI, 모델 {AGENTS[n].get('model') or '기본'}, "
                           f"권한 {PERMS[perm_of(AGENTS[n])]}" + (f", 특기: {AGENTS[n]['role']}" if AGENTS[n].get("role") else "")
                           for n in alive if n != lead)
        out = speak(room, lead,
                    f"너는 이번 작업의 리더(오케스트레이터)다. 작업: {task}\n" + (f"작업 양식(이 순서를 지켜라): {template}\n" if template else "") +
                    f"하위 에이전트로 쓸 수 있는 AI:\n{roster or '(없음 — 네가 직접 하라)'}\n"
                    f"작업 카드 현황:\n{board(room, job)}\n"
                    "새 일을 맡기려면 한 줄씩 '[위임 이름] 지시 // 완료 조건: 확인 가능한 기준'을 써라 (줄마다 카드가 생기고 동시에 실행). "
                    "반려된 카드를 고치게 하려면 '[수정 #카드번호] 고칠 내용'을 써라. "
                    "목록에 없는 모델이 필요하면 '[위임 CLI:모델] …'로 불러라 (예: [위임 codex:gpt-6.2-sol] …). "
                    "누구에게 맡길지는 모델·특기·권한을 보고 네가 정하라. 각 카드는 다른 AI가 검증해야 완료다. "
                    "모든 카드가 완료되면 [위임]·[수정] 없이 최종 결과를 정리하라. "
                    f"(현재 {step + 1}/{MAX_STEPS}단계" + (", 마지막 단계이니 반드시 최종 정리" if step == MAX_STEPS - 1 else "") + ")")
        orders = [(n.strip(), t.strip()) for n, t in re.findall(r"^\s*\[위임\s*:?\s*([^\]]+?)\s*\]\s*(.+)$", out or "", re.M)]
        fixes = [(int(n), t.strip()) for n, t in re.findall(r"^\s*\[수정\s*#?(\d+)\s*\]\s*(.+)$", out or "", re.M)]
        ok_orders, bad = [], []
        for n, t in orders:
            if ":" in n and n not in AGENTS:
                new, fresh = invite(n)
                if new and fresh:
                    a = AGENTS[new]
                    add(room, "진행", f"초대: {new} ({base_name(a['cmd'])} · {a['model']}) — {lead}가 하위 에이전트로 불렀습니다")
                    if new in preflight(room, [new]):
                        members.append(new)
                n = new or n
            (ok_orders if n in members and n != lead and HEALTH.get(n, (0, True))[1] else bad).append((n, t))
        if bad:
            add(room, "진행", "맡길 수 없어 건너뜀 (없거나 응답 불가): " + ", ".join(n for n, _ in bad))
        if not out or (not ok_orders and not fixes):
            break
        threads = []
        for n, t in ok_orders:
            parts = re.split(r"//\s*완료\s*조건\s*:", t, maxsplit=1)
            req, crit = parts[0], (parts[1] if len(parts) > 1 else "")
            card = new_card(room, job, n, req.strip(), crit.strip(), lead, task)
            add(room, "진행", f"위임: {lead} → {n}  [카드 #{card['id']}]\n{card['request']}\n완료 조건: {card['criteria']}")
            threads.append(threading.Thread(target=work_card, args=(room, card, members), daemon=True))
        for cid, t in fixes:
            c = card_by_id(room, cid)
            if c and c["job"] == job:
                with card_lock(room, cid):
                    c["version"] += 1
                    c["revisions"].append({"v": c["version"], "text": t, "t": time.strftime("%m-%d %H:%M")})
                    save_cards(room)
                add(room, "진행", f"수정: {lead} → {c['who']}  [카드 #{cid} v{c['version']}]\n{t}")
                threads.append(threading.Thread(target=work_card, args=(room, c, members), daemon=True))
        [t.start() for t in threads]
        [t.join() for t in threads]
    add(room, "진행", "작업 중지" if stop.is_set() else "작업 끝 — 요약을 만듭니다")
    if not stop.is_set():
        save_summary(room, lead, "작업", task, members, extra="## 작업 카드\n" + board(room, job))
    jobs.pop(room, None)


def pick_lead():
    """리더 자동 선택: '리더' 특기 → 전체 권한 → 파일 수정 권한 → 첫 번째 순 (응답 불가로 확인된 AI는 뒤로)"""
    order = sorted(AGENTS, key=lambda n: (not HEALTH.get(n, (0, True))[1], "리더" not in AGENTS[n].get("role", ""),
                                          {"full": 0, "edit": 1, "read": 2}[perm_of(AGENTS[n])]))
    return order[0] if order else ""


def handle_user(room, text, files=None):
    m = re.match(r"@작업\s+(.*)", text, re.S)
    if m:
        if room in jobs:
            return add(room, "진행", "이미 토론·작업 중입니다 (@그만 으로 중지)")
        words, lead, template = m.group(1).strip().split(), "", ""
        if words and words[0] in TEMPLATES:
            template = TEMPLATES[words.pop(0)]
        if words and words[0] in AGENTS:
            lead = words.pop(0)
        task = " ".join(words) + (f"\n(첨부 파일: {', '.join(files)} — 프로젝트 폴더 기준 경로)" if files else "")
        if not words:
            return add(room, "진행", "형식: @작업 [양식] [리더] 할 일   양식: " + " · ".join(TEMPLATES) + "  (예: @작업 버그 로그인이 안 됨)")
        jobs[room] = threading.Event()
        return threading.Thread(target=orchestrate, args=(room, lead or pick_lead(), task, template), daemon=True).start()
    m = re.match(r"@토론\s*(\d+)?\s*(.*)", text, re.S)
    if m:
        if room in jobs:
            return add(room, "진행", "이미 토론·작업 중입니다 (@그만 으로 중지)")
        if len(AGENTS) < 2:
            return add(room, "진행", "토론하려면 AI가 2명 이상 필요합니다")
        jobs[room] = threading.Event()
        rounds = min(int(m.group(1) or DEBATE_ROUNDS), 10)
        topic = m.group(2).strip() or "직전 대화 내용"
        return threading.Thread(target=debate, args=(room, topic, rounds), daemon=True).start()
    m = re.match(r"@기억\s+(전체\s+)?(.+)", text, re.S)
    if m:
        path = GLOBAL_MEM if m.group(1) else mem_paths(room)[0]
        ok = mem_add(path, m.group(2), "나")
        return add(room, "진행", ("기억했습니다" if ok else "이미 기억하고 있습니다") + (" (모든 프로젝트 공통)" if m.group(1) else " (이 프로젝트)"))
    m = re.match(r"@잊어\s+(.+)", text, re.S)
    if m:
        n = mem_forget(room, m.group(1).strip())
        return add(room, "진행", f"'{m.group(1).strip()}'가 들어간 기억 {n}줄을 지웠습니다")
    if text.startswith("@그만"):
        stop_room(room)
        return add(room, "진행", "중지합니다 — 실행 중인 AI는 5초 안에 멈추고, 대기 중인 일은 시작하지 않습니다")
    # '#번호 내용' → 그 카드에 수정 지시, '#번호'만 → 카드 선택 대기 중인 지시를 그 카드로
    m = re.match(r"#(\d+)\s*(.*)", text, re.S)
    if m and card_by_id(room, int(m.group(1))):
        cid, body = int(m.group(1)), m.group(2).strip()
        if body:
            return add_revision(room, cid, body)
        waiting = [p for p in pending_of(room) if p["status"] == "대기"]
        if waiting:
            p = waiting[0]
            p["status"] = "처리"
            save_pending(room)
            return add_revision(room, cid, p["text"])
        return add(room, "진행", f"카드 #{cid}에 붙일 지시가 없습니다. '#{cid} 수정 내용'으로 보내 주세요")
    # 작업 중 @없이 보낸 말 → 진행 중인 카드에 대한 수정 지시
    if room in jobs and not text.startswith("@") and not mentions(text):
        act = active_cards(room)
        if len(act) == 1:
            return add_revision(room, act[0]["id"], text)
        if len(act) > 1:
            return park(room, text)
    dispatch(room, text)


PAGE = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>AI 단톡방</title>
<style>
*{box-sizing:border-box}body{margin:0;font-family:system-ui,sans-serif;background:#b2c7da;height:100dvh;display:flex;flex-direction:column}
header{background:#a9bdce;padding:8px 10px;display:flex;gap:6px;align-items:center;flex-wrap:wrap}
header select{font:inherit;font-weight:700;padding:5px 6px;border-radius:6px;border:1px solid #889;max-width:55vw}
header button{padding:6px 10px;background:#fff}#ownl{font-size:12px;color:#334}#owner{font:inherit;font-size:12px;padding:3px}
#cbtn.on{background:#fee500}#dir{font-size:11px;color:#334;word-break:break-all;flex-basis:100%}
#log{flex:1;overflow-y:auto;padding:12px}
.m{display:flex;flex-direction:column;margin:10px 0;max-width:88%}.me{margin-left:auto;align-items:flex-end}
.who{font-size:12px;font-weight:700;margin-bottom:3px}
.b{background:#fff;padding:9px 12px;border-radius:12px;white-space:pre-wrap;word-break:break-word;font-size:15px;line-height:1.45}
.me .b{background:#fee500}.sys{text-align:center;font-size:12px;color:#334;background:rgba(255,255,255,.45);border-radius:10px;padding:4px 10px;margin:10px auto;width:fit-content;max-width:90%}
.tags{overflow-x:auto}.tags span{white-space:nowrap}.t{font-size:10px;color:#556;margin-top:2px}
#busy{font-size:12px;padding:0 14px 4px;min-height:18px;color:#334;white-space:pre-line;max-height:5.5em;overflow:hidden}
.tags{display:flex;gap:6px;padding:8px 8px 0;background:#fff}
.tags span{font-size:13px;padding:4px 10px;border-radius:12px;background:#eef;cursor:pointer}
form{display:flex;gap:6px;padding:8px;background:#fff;align-items:stretch}
.clipw{position:relative;display:flex}#clip{background:#eef;font-size:18px;padding:0 10px}
#amenu{position:absolute;bottom:52px;left:0;background:#fff;border:1px solid #ddd;border-radius:8px;box-shadow:0 2px 8px rgba(0,0,0,.15);display:flex;flex-direction:column;z-index:5}
#amenu[hidden],#pend[hidden]{display:none}#amenu button{background:#fff;font-weight:400;padding:9px 14px;white-space:nowrap;text-align:left;border-radius:0}
#pend{background:#fff;padding:6px 8px 0;display:flex;flex-wrap:wrap;gap:5px;align-items:center}
.chip{display:inline-block;background:#eef1f6;border-radius:12px;padding:3px 9px;font-size:12px;color:#223;text-decoration:none;cursor:pointer;max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.att{display:flex;flex-wrap:wrap;gap:5px;margin-top:4px;align-items:flex-start}.att img{max-width:180px;max-height:140px;border-radius:8px;display:block;border:1px solid #dde}
.me .att{justify-content:flex-end}
#drop{position:fixed;inset:0;background:rgba(30,60,120,.35);display:flex;align-items:center;justify-content:center;z-index:50}
#drop[hidden]{display:none}#drop div{background:#fff;padding:28px 40px;border-radius:14px;font-size:18px;font-weight:700;text-align:center;pointer-events:none}
.b.md{white-space:normal}.b.md .h1,.b.md .h2{font-weight:800;font-size:16px;margin:6px 0 3px}.b.md .h3,.b.md .h4{font-weight:700;margin:5px 0 2px}
.h3{font-weight:700;margin:12px 0 2px}
.b.md .gap{height:6px}.b.md code{background:#f1f2f6;padding:1px 4px;border-radius:4px;font-size:13px}
.b.md pre.code{background:#1f2430;color:#e8e8e8;padding:8px 10px;border-radius:6px;overflow:auto;font-size:12.5px;white-space:pre;margin:5px 0}
.b.md table{border-collapse:collapse;margin:5px 0;font-size:13px}.b.md th,.b.md td{border:1px solid #dde;padding:3px 7px}.b.md th{background:#f3f5f9}
.b.md a.fl{color:#1f5fbf;text-decoration:underline dotted;word-break:break-all}.me .b.md a.fl{color:#5a3e00}
textarea{flex:1;resize:none;border:1px solid #ccd;border-radius:8px;padding:9px;font:inherit;height:46px}
button{border:0;border-radius:8px;padding:0 16px;background:#fee500;font-weight:700}
dialog{border:0;border-radius:12px;width:min(580px,94vw);padding:16px}dialog::backdrop{background:rgba(0,0,0,.35)}
.ar{border-bottom:1px solid #eee;padding:9px 0;font-size:14px}.ar code{display:block;margin:4px 0;font-size:12px;background:#f4f4f6;padding:4px 6px;border-radius:4px;word-break:break-all}
.ar button,#agclose{padding:4px 10px;margin-right:4px;background:#eee;font-weight:400}.ar pre{white-space:pre-wrap;font-size:12px;background:#fffbe0;padding:6px;margin:6px 0 0;border-radius:4px}
#agf{display:flex;gap:6px;margin-top:12px;flex-wrap:wrap}#agf input{padding:7px;border:1px solid #ccd;border-radius:6px;font:inherit}#an{width:110px}#ac{flex:1;min-width:160px}#am{width:170px}#ak{flex:1;min-width:200px}#arole{flex:1;min-width:200px}#ap{padding:7px;border:1px solid #ccd;border-radius:6px;font:inherit}#acol{width:44px;padding:2px}
.chk{display:flex;align-items:center;gap:4px;font-size:13px}
.mrow{display:flex;align-items:center;gap:6px;font-size:13px;margin:2px 0 4px}.msel{font:inherit;font-size:13px;padding:4px 6px;border:1px solid #ccd;border-radius:6px;max-width:100%}
.msel.hl{outline:3px solid #fee500}.meta{font-size:12px;color:#556;margin-bottom:4px}
.hint{font-size:12px;color:#667;margin:8px 0}
.sp{border:1px solid #eee;border-radius:8px;padding:8px 10px;margin-top:10px}.sp h4{margin:0 0 4px;display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap}
.sp .dir{font-size:11px;color:#778;word-break:break-all}.sp a{display:flex;justify-content:space-between;gap:8px;font-size:13px;padding:3px 0;color:#225;text-decoration:none;border-bottom:1px dashed #f0f0f0}
.sp a span:last-child{color:#889;white-space:nowrap;font-size:11px}.sp button,.sp label.up{padding:3px 9px;background:#eee;font-weight:400;font-size:12px;border-radius:6px;cursor:pointer}
.xrow{display:flex;gap:6px;flex-wrap:wrap;margin:6px 0}.xrow button{padding:7px 12px}
.xi{border:1px solid #eee;border-radius:8px;padding:7px 10px;margin-top:6px;font-size:13px}.xi b{margin-right:6px}.xi .d{font-size:12px;color:#667;word-break:break-all;margin:2px 0}
.xi .ags{display:flex;gap:4px;flex-wrap:wrap;margin-top:4px}.xi .ags span{font-size:11px;padding:2px 8px;border-radius:10px;background:#eee;cursor:pointer;color:#888}
.xi .ags span.on{background:#dff3e8;color:#126b45;font-weight:700}.xi button{float:right;padding:2px 8px;font-size:12px;background:#f4f4f4;font-weight:400}
details{margin-top:6px}summary{cursor:pointer;font-size:13px;color:#335}.xform{display:flex;flex-direction:column;gap:6px;margin-top:6px}
.xform input,.xform textarea{padding:7px;border:1px solid #ccd;border-radius:6px;font:inherit;font-size:13px}.xform textarea{min-height:60px}
.xform button{align-self:flex-start;padding:6px 14px}label.up{cursor:pointer;margin-right:6px}
.memta{width:100%;min-height:110px;padding:8px;border:1px solid #ccd;border-radius:6px;font:inherit;font-size:13px;box-sizing:border-box}
.card{border:1px solid #eee;border-left:5px solid #bbb;border-radius:8px;padding:8px 10px;margin-top:8px;font-size:13px}
.card b{margin-right:6px}.card button{margin:6px 6px 0 0;padding:4px 10px}.card .st{float:right;font-size:12px;font-weight:700}.card pre{white-space:pre-wrap;font-size:12px;background:#f8f8fa;padding:6px;border-radius:4px;max-height:140px;overflow:auto;margin:6px 0 0}
.s-진행중{border-left-color:#f0ad00}.s-검증중{border-left-color:#3b82f6}.s-완료{border-left-color:#10a37f}.s-반려,.s-실패,.s-검증불가{border-left-color:#d33}
.tr{display:flex;justify-content:space-between;align-items:center;padding:5px 0;border-bottom:1px solid #f2f2f2;font-size:13px;color:#333;gap:8px}.res{margin-top:6px;padding:8px;background:#f8f8fa;border-radius:6px;font-size:13px}
.res pre{background:#fff3f3;max-height:120px;overflow:auto}.res .fix{background:#fee500;font-weight:700}.msg{margin:6px 0;color:#225;font-size:12px}
#chkall,#updall{padding:6px 12px;background:#fee500}.ok{color:#10a37f}.no{color:#d33}
.ow{flex:none;background:linear-gradient(#eadfca 41.7%,#9c7650 41.7%,#9c7650 43%,transparent 43%),repeating-linear-gradient(#c9a274 0 19px,#b28b5f 19px 20px)}
#office{position:relative;width:100%;max-width:calc(36vh*640/240);margin:0 auto;aspect-ratio:640/240}
#scene{width:100%;height:100%;display:block}
.desk{cursor:pointer}.desk.busy .person{animation:bob .35s infinite alternate}
@keyframes bob{to{transform:translateY(-2px)}}
.typing{display:none}.desk.busy .typing{display:inline}
.typing circle{animation:blink 1s infinite}.typing circle:nth-of-type(2){animation-delay:.2s}.typing circle:nth-of-type(3){animation-delay:.4s}
@keyframes blink{50%{opacity:.2}}
.desk.busy .logo{animation:blink .8s infinite}
.bub{position:absolute;transform:translate(-50%,-100%);background:#fff;border-radius:8px;padding:0 8px;border-block:5px solid #fff;font-size:12px;line-height:1.35;
 max-width:23%;box-shadow:0 1px 4px rgba(0,0,0,.25);pointer-events:none;transition:opacity .4s;
 display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
@media(max-width:600px){.bub{font-size:10px;padding:0 6px;border-block-width:3px;-webkit-line-clamp:2}}
</style></head><body>
<header><select id="room"></select><button id="new" type="button">+ 새 방</button><button id="mng" type="button">AI 관리</button><button id="fbtn" type="button">파일·도구</button><button id="cbtn" type="button">작업 카드</button><button id="xbtn" type="button">확장</button><button id="membtn" type="button">메모리</button><span id="dir"></span>
<label id="ownl">공용 폴더 담당 <select id="owner"></select></label></header>
<dialog id="ag"><div style="display:flex;justify-content:space-between;align-items:center"><b style="font-size:17px">AI 관리</b>
<span><button type="button" id="updall">전체 업데이트</button> <button type="button" id="chkall">전체 점검</button></span></div><div id="aglist"></div>
<form id="agf"><input id="an" placeholder="이름 (예: 오퍼스)" required><input id="ac" placeholder="명령 (예: claude -p)" required>
<input id="am" list="ml" placeholder="모델 (예: Opus 5.5 · 비우면 기본)"><datalist id="ml"></datalist>
<input id="ak" type="password" autocomplete="off" placeholder="API 키 (선택 · 비우면 유지 · - 는 삭제)">
<select id="ap"><option value="read">읽기 전용</option><option value="edit">파일 수정</option><option value="full">전체 권한 (실행·빌드·설치)</option></select>
<input id="arole" placeholder="특기 (선택, 예: 코딩·디버깅 / 문서·PPT / 리더)">
<input id="acol" type="color" value="#8e44ad"><button>저장</button></form>
<p class="hint"><b>전체 권한</b>이면 AI가 PC에서 명령을 직접 실행합니다 (코드 실행·빌드·디버깅·패키지 설치). 믿을 수 있는 작업에만 쓰세요.
리더는 특기를 보고 하위 에이전트를 고르고, 특기에 '리더'가 있는 AI가 @작업의 기본 리더가 됩니다.<br>같은 CLI를 모델만 바꿔 여러 명 등록할 수 있습니다 (예: 오퍼스=claude -p + opus, 소넷=claude -p + sonnet).
같은 이름으로 저장하면 수정됩니다. 대화 내용은 표준입력(stdin)으로 전달됩니다.<br>PATH에 없는 명령은 전체 경로로 넣으세요 (예: "C:\\tools\\qwen.exe" -p)</p>
<label class="chk hint"><input type="checkbox" id="lan"> 같은 와이파이(사설망)에서도 접속 허용 — 끄면 이 PC와 Tailscale에서만 접속 (이 PC에서만 바꿀 수 있음)</label>
<div style="text-align:right"><button type="button" id="agclose">닫기</button></div></dialog>
<dialog id="xd"><div style="display:flex;justify-content:space-between;align-items:center"><b style="font-size:17px">확장 — MCP · 스킬 · 플러그인</b>
<button type="button" id="xclose">닫기</button></div>
<p class="hint">한 번 등록하면 클로드·코덱스·제미나이에 모두 적용됩니다 (각 CLI의 전역 설정은 그대로). 항목마다 적용할 AI를 고를 수 있습니다.</p>
<div class="xrow"><button type="button" class="fix" id="xpre">추천 확장 설치 (브라우저·유튜브·영상 편집·비서)</button><button type="button" id="xloc">내 CLI 설정에서 가져오기</button></div>
<div class="h3">MCP 서버</div><div id="xmcp"></div>
<details><summary>MCP 추가</summary><div class="xform">
<input id="mn" placeholder="이름 (영문, 예: notion)"><input id="ml2" placeholder="실행 명령 (예: npx -y @playwright/mcp@latest) 또는 URL (https://…)">
<textarea id="menv" placeholder="환경변수·헤더 (한 줄에 KEY=VALUE, 예: API_KEY=xxx)"></textarea><button type="button" id="madd">추가</button>
<textarea id="mjson" placeholder='또는 문서의 JSON을 그대로 붙여넣기: {"mcpServers": {"이름": {"command": "npx", "args": [...]}}}'></textarea><button type="button" id="mjs">JSON 가져오기</button></div></details>
<div class="h3">스킬</div><div id="xsk"></div>
<details><summary>스킬 추가</summary><div class="xform">
<span><label class="up chip">SKILL.md 폴더 올리기<input type="file" id="skd" webkitdirectory multiple hidden></label>
<label class="up chip">.skill · .zip 올리기<input type="file" id="skz" accept=".zip,.skill" hidden></label></span>
<input id="skn" placeholder="직접 작성 — 이름"><input id="skdesc" placeholder="언제 쓰는지 (설명)"><textarea id="skb" placeholder="지침 내용 (마크다운)"></textarea><button type="button" id="skadd">스킬 저장</button></div></details>
<div class="h3">플러그인</div><div id="xpl"></div>
<details><summary>플러그인 설치</summary><div class="xform">
<input id="plu" placeholder="Git 주소 또는 계정/저장소 (Claude 플러그인·마켓플레이스, Gemini 확장, 스킬 모음)"><button type="button" id="pladd">설치</button>
<span><label class="up chip">플러그인 폴더 올리기<input type="file" id="pld" webkitdirectory multiple hidden></label>
<label class="up chip">.zip 올리기<input type="file" id="plz" accept=".zip" hidden></label></span></div></details>
<div id="xmsg" class="msg"></div></dialog>
<dialog id="memd"><div style="display:flex;justify-content:space-between;align-items:center"><b style="font-size:17px">메모리 · 노하우</b>
<button type="button" id="memclose">닫기</button></div>
<p class="hint">모든 AI가 매번 읽습니다. 채팅에서 <b>@기억 내용</b>(이 프로젝트) · <b>@기억 전체 내용</b>(모든 프로젝트) · <b>@잊어 단어</b>로도 관리할 수 있고,
AI가 답에 '[기억] …'을 쓰면 자동 저장, 작업·토론이 끝나면 '배운 점'이 노하우에 쌓입니다.</p>
<div class="h3">이 프로젝트 메모리</div><textarea id="mem_project" class="memta"></textarea>
<div class="h3">이 프로젝트 노하우</div><textarea id="mem_knowhow" class="memta"></textarea>
<div class="h3">모든 프로젝트 공통 메모리</div><textarea id="mem_global" class="memta"></textarea>
<div style="text-align:right;margin-top:8px"><button type="button" class="fix" id="memsave">저장</button></div></dialog>
<dialog id="cd"><div style="display:flex;justify-content:space-between;align-items:center"><b style="font-size:17px">작업 카드</b>
<button type="button" id="cclose">닫기</button></div><p class="hint">리더가 일을 맡기는 순간 카드가 생기고, 다른 AI의 검증을 통과해야 '완료'가 됩니다.</p><div id="clist"></div></dialog>
<dialog id="fd"><div style="display:flex;justify-content:space-between;align-items:center"><b style="font-size:17px">작업 공간 파일</b>
<button type="button" id="fclose">닫기</button></div><div id="flist"></div>
<div style="display:flex;justify-content:space-between;align-items:center;margin-top:14px"><b>작업 도구</b><button type="button" id="tchk">도구 점검</button></div>
<div id="tlist" class="hint">문서·이미지·코드 작업에 쓰는 PC 프로그램이 있는지 확인합니다.</div></dialog>
<div class="ow"><div id="office"><svg id="scene" viewBox="0 0 640 240"></svg></div></div>
<div id="log"></div><div id="busy"></div>
<div class="tags">__TAGS__</div>
<div id="pend" hidden></div>
<form id="f"><span class="clipw"><button id="clip" type="button" title="파일·폴더 첨부">📎</button>
<span id="amenu" hidden><button type="button" id="apf">파일 첨부</button><button type="button" id="apd">폴더 첨부</button></span></span>
<input id="fpick" type="file" multiple hidden><input id="dpick" type="file" webkitdirectory multiple hidden>
<textarea id="i" placeholder="@이름 질문 · @모두 · @토론 주제 · @작업 [버그|기능|문서|조사] 할 일 · 📎 파일·폴더를 끌어다 놓기"></textarea><button>전송</button></form>
<div id="drop" hidden><div>여기에 놓으면 첨부됩니다<br><small>파일·폴더 모두 가능 · 프로젝트 폴더/첨부/ 에 저장</small></div></div>
<script>
const C=__COLORS__,log=document.getElementById('log'),inp=document.getElementById('i');let last=-1,first=true,room='',gen=0;
// ---- 오피스 화면 ----
const NAMES=['나',...Object.keys(C)],W=640,X=i=>W*(i+.5)/NAMES.length,S=Math.min(1.15,W/NAMES.length/128);
const svg=document.getElementById('scene'),office=document.getElementById('office');
function win(x){return `<rect x="${x-44}" y="16" width="88" height="62" rx="2" fill="#fff"/><rect x="${x-39}" y="21" width="78" height="52" fill="url(#sky)"/>
 <rect x="${x-1.5}" y="21" width="3" height="52" fill="#fff"/><rect x="${x-39}" y="45" width="78" height="3" fill="#fff"/>`}
function desk(n,i){const x=X(i),me=n==='나',hair=me?'#2b2b2b':C[n],shirt=me?'#f2c200':'#eef1f5';
 return `<g class="desk" data-n="${n}" transform="translate(${x},240) scale(${S}) translate(0,-240)">
 <rect x="-60" y="92" width="120" height="132" fill="transparent"/>
 <rect x="-18" y="116" width="36" height="52" rx="6" fill="#4b3a2f"/>
 <g class="person">
  <rect x="-16" y="146" width="32" height="28" rx="7" fill="${shirt}"/>
  ${me?'':`<path d="M-4 146h8l-4 18z" fill="${C[n]}"/>`}
  <rect x="-11" y="121" width="22" height="22" rx="5" fill="#f1c9a5"/>
  <rect x="-12" y="117" width="24" height="9" rx="4" fill="${hair}"/>
  <rect x="-6" y="131" width="3" height="3" fill="#2b2b2b"/><rect x="3" y="131" width="3" height="3" fill="#2b2b2b"/>
 </g>
 <rect x="-20" y="149" width="40" height="25" rx="2" fill="#8d939b"/><circle class="logo" cx="0" cy="161" r="3.5" fill="${me?'#fff':C[n]}"/>
 <rect x="-62" y="173" width="124" height="11" rx="2" fill="#7a5233"/>
 <rect x="-56" y="184" width="112" height="36" fill="#664329"/>
 <rect x="-32" y="191" width="64" height="20" rx="2" fill="#f4ecd8"/>
 <text x="0" y="205.5" text-anchor="middle" font-size="${n.length>6?Math.max(7.5,13*6/n.length):13}" font-weight="700" fill="#333">${n}</text>
 <g class="typing"><rect x="-17" y="94" width="34" height="16" rx="8" fill="#fff"/>
  <circle cx="-8" cy="102" r="2.4" fill="#666"/><circle cx="0" cy="102" r="2.4" fill="#666"/><circle cx="8" cy="102" r="2.4" fill="#666"/></g>
 </g>`}
svg.innerHTML=`<defs><linearGradient id="sky" x2="0" y2="1"><stop offset="0" stop-color="#7fbbe8"/><stop offset="1" stop-color="#d3ebf8"/></linearGradient>
 <pattern id="plank" width="80" height="40" patternUnits="userSpaceOnUse"><rect width="80" height="40" fill="#c9a274"/>
 <path d="M0 19.5H80M0 39.5H80M40 0V20M0 20V40M80 20V40" stroke="#b28b5f"/></pattern></defs>
 <rect y="104" width="640" height="136" fill="url(#plank)"/><rect y="100" width="640" height="4" fill="#9c7650"/>
 ${[110,320,530].map(win).join('')}
 <rect x="292" y="84" width="56" height="13" rx="2" fill="#333"/><text id="clk" x="320" y="94" text-anchor="middle" font-size="9" fill="#7CFC9A" font-family="monospace"></text>
 ${NAMES.map(desk).join('')}`;
const clk=()=>document.getElementById('clk').textContent=new Date().toTimeString().slice(0,5);clk();setInterval(clk,30000);
svg.querySelectorAll('.desk').forEach(d=>d.onclick=()=>{if(d.dataset.n!=='나'){inp.value='@'+d.dataset.n+' '+inp.value;inp.focus()}});
const bubs={},RE=new RegExp('@('+Object.keys(C).join('|')+'|모두)','g');
function bubble(n,text){const i=NAMES.indexOf(n);if(i<0)return;if(bubs[n])bubs[n].remove();
 const b=document.createElement('div');b.className='bub';b.textContent=text;b.style.left=X(i)/W*100+'%';b.style.top=((240-125*S)/240*100)+'%';b.style.maxWidth=Math.max(100/NAMES.length-1.5,14)+'%';
 office.append(b);bubs[n]=b;setTimeout(()=>{b.style.opacity=0;setTimeout(()=>b.remove(),400)},8000)}
function fly(a,b){const i=NAMES.indexOf(a),j=NAMES.indexOf(b);if(i<0||j<0)return;
 const g=document.createElementNS('http://www.w3.org/2000/svg','g');
 g.innerHTML='<rect x="-9" y="-6" width="18" height="12" rx="1" fill="#fff" stroke="#888"/><path d="M-9 -6L0 1L9 -6" fill="none" stroke="#888"/>';
 svg.append(g);const x1=X(i),x2=X(j);
 g.animate([{transform:`translate(${x1}px,150px)`},{transform:`translate(${(x1+x2)/2}px,70px) rotate(180deg)`},{transform:`translate(${x2}px,150px) rotate(360deg)`}],
  {duration:1100,easing:'ease-in-out'}).onfinish=()=>g.remove()}
let lastWho='',debating=false;function onNew(m){if(m.who==='진행'){const w=m.text.match(/^(?:위임|보고|검증): (\\S+) → (\\S+)/);if(w)fly(w[1],w[2]);if(m.text.startsWith('초대:'))setTimeout(()=>location.reload(),900);if(m.text.startsWith('토론 시작'))debating=true,lastWho='';if(/^토론 (끝|중지)/.test(m.text))debating=false;return}if(debating&&lastWho&&lastWho!==m.who)fly(lastWho,m.who);lastWho=m.who;bubble(m.who,m.text);const t=[...m.text.matchAll(RE)].map(x=>x[1]);
 (t.includes('모두')?Object.keys(C):[...new Set(t)]).filter(n=>n!==m.who).forEach((n,k)=>setTimeout(()=>fly(m.who,n),k*250))}
// ---- 채팅 ----
/*__RENDER__*/
const q=s=>encodeURIComponent(s),sel=document.getElementById('room');
async function loadRooms(pick){const rs=await (await fetch('rooms')).json();sel.innerHTML='';
 rs.forEach(r=>{const o=document.createElement('option');o.value=r.name;o.textContent=r.name;o.dataset.dir=r.dir;o.dataset.owner=r.owner;sel.append(o)});
 const want=pick||decodeURIComponent(location.hash.slice(1));sel.value=rs.some(r=>r.name===want)?want:rs[0].name;enter()}
function enter(){room=sel.value;location.hash=q(room);gen++;last=-1;first=true;log.innerHTML='';
 Object.values(bubs).forEach(b=>b.remove());document.getElementById('dir').textContent='프로젝트 폴더: '+sel.selectedOptions[0].dataset.dir;
 const ow=document.getElementById('owner');ow.innerHTML='';Object.keys(C).forEach(n=>{const o=document.createElement('option');o.value=o.textContent=n;ow.append(o)});
 ow.value=sel.selectedOptions[0].dataset.owner||''}
document.getElementById('owner').onchange=e=>post('rooms/owner',{room,owner:e.target.value});
sel.onchange=enter;
document.getElementById('new').onclick=async()=>{const name=(prompt('새 방 이름 (예: 프로젝트명)')||'').trim();if(!name)return;
 const dir=(prompt('AI들이 작업할 프로젝트 폴더 경로\\n(비워두면 자동으로 새 폴더 생성)')||'').trim();
 const r=await (await fetch('rooms',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name,dir})})).json();
 if(r.error)return alert(r.error);loadRooms(name)};
async function poll(){const g=gen;try{const j=await (await fetch('msgs?room='+q(room)+'&after='+last)).json();if(g!==gen)throw 0;
 const bottom=log.scrollHeight-log.scrollTop-log.clientHeight<120;
 j.msgs.forEach(m=>{add(m);last=m.id;if(!first)onNew(m)});first=false;if(j.msgs.length&&bottom)log.scrollTop=log.scrollHeight;
 const cb=document.getElementById('cbtn');cb.textContent='작업 카드'+(j.active||j.waiting?' ('+[j.active?j.active+' 진행':'',j.waiting?j.waiting+' 선택 대기':''].filter(Boolean).join(' · ')+')':'');cb.classList.toggle('on',!!(j.active||j.waiting));
 const bn=j.busy.map(b=>b.name),tm=s=>s<60?s+'초':Math.floor(s/60)+'분 '+s%60+'초';
 NAMES.forEach(n=>{const d=svg.querySelector(`.desk[data-n="${n}"]`);if(d)d.classList.toggle('busy',bn.includes(n))});
 document.getElementById('busy').textContent=j.busy.map(b=>`● ${b.name} 작업 중 ${tm(b.sec)}`+(b.last?` — ${b.last}`:'')).join('\\n');}catch(e){}
 setTimeout(poll,1500)}
/*__SEND__*/
inp.onkeydown=e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();document.getElementById('f').requestSubmit()}};
document.querySelectorAll('.tags span').forEach(s=>s.onclick=()=>{inp.value=s.textContent+' '+inp.value;inp.focus()});
const ag=document.getElementById('ag'),aglist=document.getElementById('aglist');let agChanged=false;
const post=(u,b)=>fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)}).then(r=>r.json());
const btn=(t,f,cls)=>{const b=document.createElement('button');b.type='button';b.textContent=t;b.onclick=f;if(cls)b.className=cls;return b};
let checks=[];
async function check(a,box){box.hidden=false;box.innerHTML='';box.className='res';box.textContent='점검 중… (최대 3분)';
 const r=await post('agents/test',{name:a.name});box.innerHTML='';
 const p=document.createElement('div');p.className=r.ok?'ok':'no';p.textContent=r.ok?'✓ 정상 — '+r.out.slice(0,80):'✗ '+r.hint;box.append(p);
 if(!r.ok){const o=document.createElement('pre');o.textContent=r.out;box.append(o);
  (r.fixes||[]).forEach(f=>box.append(btn(f.label,async e=>{
   if(f.action==='ui_link')return window.open(f.url,'_blank');
   if(f.action==='ui_key'){edit(a,ak);ak.placeholder='여기에 API 키를 붙여넣고 [저장]';return}
   if(f.action==='ui_model'){const s=box.parentElement.querySelector('.msel');s.focus();s.scrollIntoView({block:'center'});s.classList.add('hl');return}
   if(f.action==='ui_edit')return edit(a);
   e.target.disabled=true;const x=await post('agents/fix',{name:a.name,action:f.action});
   const m=document.createElement('div');m.className='msg';m.textContent=x.msg;box.append(m);e.target.disabled=false;
   if(f.action==='codex_model')setTimeout(()=>check(a,box),800)},'fix')));
  box.append(btn('다시 점검',()=>check(a,box)))}}
let MODELS={};const am=document.getElementById('am'),ak=document.getElementById('ak'),ap=document.getElementById('ap'),arole=document.getElementById('arole'),ml=document.getElementById('ml');
const baseOf=c=>(((c.trim().match(/^"([^"]+)"/)||[])[1])||c.trim().split(/\\s+/)[0]||'').split(/[\\\\/]/).pop().replace(/\\.(exe|cmd|bat)$/i,'').toLowerCase();
function fillModels(){ml.innerHTML='';(MODELS[baseOf(ac.value)]||[]).forEach(([id,label])=>{const o=document.createElement('option');o.value=id;o.label=label;ml.append(o)})}
function modelPick(a,box){const s=document.createElement('select');s.className='msel';
 const opts=[['','기본 모델']].concat(MODELS[baseOf(a.cmd)]||[]);
 if(a.model&&!opts.some(o=>o[0]===a.model))opts.push([a.model,a.model]);opts.push(['__custom','직접 입력…']);
 opts.forEach(([id,label])=>{const o=document.createElement('option');o.value=id;o.textContent=label+(id&&id!=='__custom'&&id!==label?'  ('+id+')':'');s.append(o)});
 s.value=a.model||'';
 s.onchange=async()=>{let m=s.value;if(m==='__custom'){m=prompt('모델 이름 (예: Opus 5.5, gpt-6.2-sol)',a.model||'');if(m===null){s.value=a.model||'';return}}
  const r=await post('agents',{name:a.name,cmd:a.cmd,model:m,key:'',perm:a.perm,role:a.role,color:a.color});
  if(r.error){alert(r.error);s.value=a.model||'';return}a.model=r.model;agChanged=true;await loadAgents();
  const i=[...aglist.querySelectorAll('.ar b')].findIndex(b=>b.textContent===a.name);if(i>=0)checks[i]()};return s}
function edit(a,focus){an.value=a.name;ac.value=a.cmd;am.value=a.model;ap.value=a.perm;arole.value=a.role;acol.value=a.color;ak.value='';fillModels();
 (focus||ac).focus();(focus||ac).scrollIntoView({block:'center'})}
async function loadAgents(){const j=await (await fetch('agents')).json(),as=j.agents;MODELS=j.models;aglist.innerHTML='';checks=[];
 as.forEach(a=>{const d=document.createElement('div');d.className='ar';
  const h=document.createElement('b');h.textContent=a.name;h.style.color=a.color;
  const st=document.createElement('span');st.className=a.found?'ok':'no';st.textContent=a.found?'  ✓ 명령 찾음':'  ✗ 명령 없음';
  const c=document.createElement('code');c.textContent=a.cmd;const box=document.createElement('div');box.hidden=true;
  const meta=document.createElement('div');meta.className='meta';
  const ml2=document.createElement('label');ml2.className='mrow';ml2.append('모델 ',modelPick(a,box));
  meta.textContent={read:'읽기 전용',edit:'파일 수정',full:'전체 권한'}[a.perm]+(a.role?' · 특기: '+a.role:'')+(a.has_key?' · API 키 설정됨':'');
  checks.push(()=>check(a,box));
  d.append(h,st,c,ml2,meta,btn('점검',()=>check(a,box)),
   btn('수정',()=>edit(a)),...(a.updatable?[btn('업데이트',async()=>alert((await post('agents/update',{name:a.name})).msg))]:[]),
   btn('삭제',async()=>{if(confirm(a.name+' 삭제할까요?')){await post('agents/delete',{name:a.name});agChanged=true;loadAgents()}}),box);
  aglist.append(d)})}
const fd=document.getElementById('fd'),flist=document.getElementById('flist'),tlist=document.getElementById('tlist');
const sz=n=>n<1024?n+'B':n<1048576?(n/1024).toFixed(0)+'KB':(n/1048576).toFixed(1)+'MB';
async function loadFiles(){const sps=await (await fetch('files?room='+q(room))).json();flist.innerHTML='';
 sps.forEach(sp=>{const d=document.createElement('div');d.className='sp';const h=document.createElement('h4');
  const t=document.createElement('span');t.textContent=sp.label+' ('+sp.files.length+')';t.style.color=C[sp.key]||'#333';
  const up=document.createElement('label');up.className='up';up.textContent='파일 올리기';const inp=document.createElement('input');inp.type='file';inp.multiple=true;inp.hidden=true;
  inp.onchange=async()=>{for(const f of inp.files)await fetch('upload?room='+q(room)+'&sp='+q(sp.key)+'&name='+q(f.name),{method:'POST',body:f});loadFiles()};up.append(inp);
  const ob=document.createElement('button');ob.type='button';ob.textContent='PC에서 폴더 열기';ob.onclick=async()=>alert((await post('open',{room,key:sp.key})).msg);
  const g=document.createElement('span');g.append(up,' ',ob);h.append(t,g);
  const dir=document.createElement('div');dir.className='dir';dir.textContent=sp.dir;d.append(h,dir);
  sp.files.forEach(f=>{const a=document.createElement('a');a.href='file?room='+q(room)+'&sp='+q(sp.key)+'&path='+q(f.path);a.target='_blank';
   const n=document.createElement('span');n.textContent=f.path;const m=document.createElement('span');
   m.textContent=sz(f.size)+' · '+new Date(f.mtime*1000).toLocaleString('ko-KR',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'});a.append(n,m);d.append(a)});
  if(!sp.files.length){const e=document.createElement('div');e.className='hint';e.textContent='아직 파일 없음';d.append(e)}
  flist.append(d)})}
async function loadTools(){tlist.textContent='점검 중…';const ts=await (await fetch('tools')).json();tlist.innerHTML='';
 ts.forEach(t=>{const r=document.createElement('div');r.className='tr';const n=document.createElement('span');
  n.innerHTML='';n.textContent=(t.ok?'✓ ':'✗ ')+t.name+(t.detail?' — '+t.detail:'');n.className=t.ok?'ok':'no';r.append(n);
  if(!t.ok&&t.id!=='hwp')r.append(btn('설치',async e=>{e.target.disabled=true;alert((await post('tools/install',{id:t.id})).msg);e.target.disabled=false},'fix'));
  tlist.append(r)})}
const cd=document.getElementById('cd'),clist=document.getElementById('clist');
/*__CARDS__*/
/*__EXT__*/
document.getElementById('cbtn').onclick=()=>{loadCards();cd.showModal()};
document.getElementById('cclose').onclick=()=>cd.close();
document.getElementById('fbtn').onclick=()=>{loadFiles();fd.showModal()};
document.getElementById('fclose').onclick=()=>fd.close();
document.getElementById('tchk').onclick=loadTools;
document.getElementById('updall').onclick=async()=>alert((await post('agents/update',{})).msg);
document.getElementById('chkall').onclick=()=>checks.forEach(f=>f());
const an=document.getElementById('an'),ac=document.getElementById('ac'),acol=document.getElementById('acol');
document.getElementById('mng').onclick=async()=>{loadAgents();ag.showModal();document.getElementById('lan').checked=!!(await (await fetch('settings')).json()).allow_lan};
document.getElementById('lan').onchange=async e=>{const s=await post('settings',{allow_lan:e.target.checked});e.target.checked=!!s.allow_lan;
 if(e.target.checked!==s.allow_lan)alert('이 설정은 PC에서 직접 열었을 때만 바꿀 수 있습니다')};
document.getElementById('agclose').onclick=()=>ag.close();
ag.onclose=()=>{if(agChanged)location.reload()};
ac.oninput=fillModels;
document.getElementById('agf').onsubmit=async e=>{e.preventDefault();
 const r=await post('agents',{name:an.value.trim(),cmd:ac.value.trim(),model:am.value.trim(),key:ak.value.trim(),perm:ap.value,role:arole.value.trim(),color:acol.value});
 if(r.error)return alert(r.error);if(r.note)alert(r.note.trim());agChanged=true;
 const saved=an.value.trim();an.value='';ac.value='';am.value='';ak.value='';ap.value='read';arole.value='';await loadAgents();
 const i=[...aglist.querySelectorAll('.ar b')].findIndex(b=>b.textContent===saved);if(i>=0)checks[i]()};
loadRooms().then(poll);
</script></body></html>"""



# ---- 화면 스크립트 (정규식이 많아 raw 문자열로 따로 둔다) ----
RENDER_JS = r"""
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const unesc=s=>s.replace(/&lt;/g,'<').replace(/&gt;/g,'>').replace(/&quot;/g,'"').replace(/&amp;/g,'&');
const EXT='docx?|pptx?|xlsx?|hwpx?|pdf|png|jpe?g|gif|svg|webp|md|txt|csv|json|py|js|ts|tex|log|zip|html?|ya?ml|toml|ipynb|mp4|wav|mp3|bat|ps1|c|cpp|h|java|kt|dart|ipynb|bib';
const FILE_RE=new RegExp('((?:[A-Za-z]:[\\\\/])?(?:[\\w가-힣.\\-]+[\\\\/])*[\\w가-힣.\\-]+\\.(?:'+EXT+'))(?![\\w가-힣])','g');
const FILE_FULL=new RegExp('^(?:[A-Za-z]:[\\\\/])?(?:[\\w가-힣.\\- ]+[\\\\/])*[\\w가-힣.\\- ]+\\.(?:'+EXT+')$');
const IMG=/\.(png|jpe?g|gif|svg|webp)$/i;
function fileLink(path,who){const raw=unesc(path);return `<a class="fl" target="_blank" href="fileref?room=${q(room)}&who=${q(who)}&path=${q(raw)}">${esc(raw)}</a>`}
function linkBare(html,who){let skip=0;return html.split(/(<[^>]+>)/).map(p=>{
  if(p.startsWith('<')){if(/^<(a|code|pre)\b/.test(p))skip++;else if(/^<\/(a|code|pre)>/.test(p))skip--;return p}
  return skip?p:p.replace(FILE_RE,m=>fileLink(m,who))}).join('')}
function md(src,who){
 const blocks=[];src=src.replace(/```[^\n]*\n?([\s\S]*?)```/g,(_,c)=>{blocks.push(c);return '\u0000'+(blocks.length-1)+'\u0000'});
 const inline=s=>s.replace(/`([^`]+)`/g,(_,c)=>FILE_FULL.test(unesc(c))?fileLink(c,who):'<code>'+c+'</code>')
   .replace(/\*\*([^*]+)\*\*/g,'<b>$1</b>')
   .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g,'<a target="_blank" rel="noopener" href="$2">$1</a>');
 let out=[],tbl=[];
 const flushT=()=>{if(!tbl.length)return;const rows=tbl.filter(r=>!/^\|?\s*:?-{2,}/.test(r)).map(r=>r.replace(/^\||\|$/g,'').split('|'));
  out.push('<table>'+rows.map((r,i)=>'<tr>'+r.map(c=>i?'<td>'+inline(c.trim())+'</td>':'<th>'+inline(c.trim())+'</th>').join('')+'</tr>').join('')+'</table>');tbl=[]};
 for(const l of esc(src).split('\n')){
  if(/^\s*\|.*\|\s*$/.test(l)){tbl.push(l.trim());continue}flushT();
  let h=l.match(/^(#{1,4})\s+(.*)/);if(h){out.push('<div class="h'+h[1].length+'">'+inline(h[2])+'</div>');continue}
  let li=l.match(/^(\s*)[-*•■]\s+(.*)/);if(li){out.push('<div class="li" style="padding-left:'+(li[1].length*6+12)+'px">• '+inline(li[2])+'</div>');continue}
  let ol=l.match(/^(\s*)(\d+)[.)]\s+(.*)/);if(ol){out.push('<div class="li" style="padding-left:'+(ol[1].length*6+12)+'px">'+ol[2]+'. '+inline(ol[3])+'</div>');continue}
  out.push(l.trim()?'<div>'+inline(l)+'</div>':'<div class="gap"></div>')}
 flushT();
 return linkBare(out.join(''),who).replace(/\u0000(\d+)\u0000/g,(_,i)=>'<pre class="code">'+esc(blocks[i])+'</pre>')}
const projUrl=f=>'file?room='+q(room)+'&sp=_project&path='+q(f);
function attachView(files){const box=document.createElement('div');box.className='att';
 files.slice(0,8).forEach(f=>{const a=document.createElement('a');a.href=projUrl(f);a.target='_blank';
  if(IMG.test(f)){const im=document.createElement('img');im.src=projUrl(f);im.loading='lazy';a.append(im)}
  else{a.className='chip';a.textContent='📎 '+f.split('/').slice(2).join('/')}box.append(a)});
 if(files.length>8){const s=document.createElement('span');s.className='chip';s.textContent='외 '+(files.length-8)+'개';box.append(s)}return box}
function add(m){if(m.who==='진행'){const n=document.createElement('div');n.className='sys';n.textContent=m.text;log.append(n);return}
 const d=document.createElement('div');d.className='m'+(m.who==='나'?' me':'');
 if(m.who!=='나'){const w=document.createElement('div');w.className='who';w.textContent=m.who;w.style.color=C[m.who]||'#333';d.append(w)}
 if(m.text){const b=document.createElement('div');b.className='b md';b.innerHTML=md(m.text,m.who);d.append(b)}
 if(m.files&&m.files.length)d.append(attachView(m.files));
 const t=document.createElement('div');t.className='t';t.textContent=m.t;d.append(t);log.append(d)}
"""

SEND_JS = r"""
let pend=[];const pl=document.getElementById('pend'),fi=document.getElementById('fpick'),di=document.getElementById('dpick');
const SKIP=/(^|\/)(\.git|node_modules|__pycache__|\.venv|venv)(\/|$)/;
function addPend(file,rel){rel=(rel||file.name).replace(/^\/+/,'');if(SKIP.test(rel))return;if(pend.length>=500)return;pend.push({file,rel})}
function showPend(){pl.innerHTML='';pl.hidden=!pend.length;if(!pend.length)return;
 const tops=[...new Set(pend.map(p=>p.rel.split('/')[0]))];const size=pend.reduce((s,p)=>s+p.file.size,0);
 tops.slice(0,6).forEach(t=>{const n=pend.filter(p=>p.rel.split('/')[0]===t).length;const c=document.createElement('span');c.className='chip';
  c.textContent=(n>1?'📁 '+t+' ('+n+'개)':'📎 '+t)+' ✕';c.onclick=()=>{pend=pend.filter(p=>p.rel.split('/')[0]!==t);showPend()};pl.append(c)});
 if(tops.length>6){const c=document.createElement('span');c.className='chip';c.textContent='외 '+(tops.length-6)+'개';pl.append(c)}
 const s=document.createElement('span');s.className='hint';s.textContent=' 총 '+pend.length+'개 · '+sz(size)+(pend.length>=500?' (500개까지)':'');pl.append(s)}
document.getElementById('clip').onclick=e=>{e.preventDefault();e.stopPropagation();const mnu=document.getElementById('amenu');mnu.hidden=!mnu.hidden};
document.addEventListener('click',e=>{if(!e.target.closest('.clipw'))document.getElementById('amenu').hidden=true});
document.getElementById('apf').onclick=()=>{document.getElementById('amenu').hidden=true;fi.click()};
document.getElementById('apd').onclick=()=>{document.getElementById('amenu').hidden=true;di.click()};
fi.onchange=()=>{[...fi.files].forEach(f=>addPend(f));fi.value='';showPend()};
di.onchange=()=>{[...di.files].forEach(f=>addPend(f,f.webkitRelativePath));di.value='';showPend()};
async function walk(entry,path){if(entry.isFile){await new Promise(r=>entry.file(f=>{addPend(f,path+f.name);r()},r))}
 else if(entry.isDirectory&&!SKIP.test(path+entry.name)){const rd=entry.createReader();let ents=[];
  for(;;){const b=await new Promise(r=>rd.readEntries(r,()=>r([])));if(!b.length)break;ents=ents.concat(b)}
  for(const e of ents)await walk(e,path+entry.name+'/')}}
const dz=document.getElementById('drop');
document.addEventListener('dragover',e=>{if([...e.dataTransfer.types].includes('Files')){e.preventDefault();dz.hidden=false}});
dz.addEventListener('dragleave',e=>{if(e.target===dz)dz.hidden=true});
dz.addEventListener('drop',async e=>{e.preventDefault();dz.hidden=true;const items=[...e.dataTransfer.items].map(i=>i.webkitGetAsEntry&&i.webkitGetAsEntry());
 if(items.some(Boolean)){for(const it of items)if(it)await walk(it,'')}else[...e.dataTransfer.files].forEach(f=>addPend(f));showPend()});
inp.addEventListener('paste',e=>{const fs=[...(e.clipboardData||{}).files||[]];if(fs.length){e.preventDefault();
 fs.forEach((f,i)=>addPend(f,f.name&&f.name!=='image.png'?f.name:'붙여넣은_이미지_'+Date.now()+'_'+i+'.png'));showPend()}});
async function uploadAll(){const st=document.getElementById('busy'),stamp=new Date().toISOString().slice(0,19).replace(/[-:]/g,'').replace('T','_'),out=[];
 for(let i=0;i<pend.length;i++){st.textContent='첨부 올리는 중 '+(i+1)+'/'+pend.length+' — '+pend[i].rel;
  try{const r=await fetch('upload?room='+q(room)+'&sp=_project&name='+q('첨부/'+stamp+'/'+pend[i].rel),{method:'POST',body:pend[i].file});
   const j=await r.json();if(j.path)out.push(j.path)}catch(e){}}return out}
let sending=false;
document.getElementById('f').onsubmit=async e=>{e.preventDefault();const text=inp.value.trim();if((!text&&!pend.length)||sending)return;
 sending=true;inp.value='';const files=pend.length?await uploadAll():[];pend=[];showPend();
 await fetch('send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({room,text,files})});
 sending=false;setTimeout(()=>log.scrollTop=log.scrollHeight,300)};
"""

CARDS_JS = r"""
async function loadCards(){const j=await (await fetch('cards?room='+q(room))).json();clist.innerHTML='';
 const cs=j.cards||[],ps=j.pending||[];
 const waiting=ps.filter(p=>p.status==='대기'),held=ps.filter(p=>p.status==='보류');
 const sec=(title,items,fn)=>{if(!items.length)return;const h=document.createElement('div');h.className='h3';h.textContent=title;clist.append(h);items.forEach(fn)};
 const pendRow=p=>{const d=document.createElement('div');d.className='card s-대기';const t=document.createElement('div');t.textContent=p.text;
  const m=document.createElement('div');m.className='hint';m.textContent=p.status==='대기'?"카드 번호를 고르면 그 카드로 갑니다 — 채팅에 '#번호'로 답하세요":'보류함 (원문 그대로 보관)';
  d.append(t,m,btn('입력창으로',()=>{inp.value=p.text;cd.close();inp.focus()}),btn('삭제',async()=>{await post('hold/drop',{room,id:p.id});loadCards()}));clist.append(d)};
 sec('카드 선택 대기',waiting,pendRow);
 sec('작업 카드',cs,c=>{const d=document.createElement('div');d.className='card s-'+c.status.replace(/ /g,'');
  const st=document.createElement('span');st.className='st';st.textContent=c.status+' · v'+(c.version||1);
  const h=document.createElement('b');h.textContent='#'+c.id+' '+c.who;h.style.color=C[c.who]||'#333';
  const t=document.createElement('span');t.textContent=c.request||c.title||'';
  const crit=document.createElement('div');crit.className='hint';crit.textContent='완료 조건: '+(c.criteria||'-');
  const m=document.createElement('div');m.className='hint';m.textContent=(c.verifier?'검증: '+c.verifier+' · ':'')+c.t+(c.verdict?' · '+c.verdict:'');
  d.append(st,h,t,crit);
  if((c.revisions||[]).length){const r=document.createElement('div');r.className='hint';r.textContent='수정 이력: '+c.revisions.map(x=>'v'+x.v+' '+x.text).join(' / ');d.append(r)}
  if((c.files||[]).length){const f=document.createElement('div');f.className='att';c.files.slice(0,10).forEach(p=>{const a=document.createElement('a');a.className='chip';
   a.href=projUrl(p);a.target='_blank';a.textContent='📎 '+p.split('/').pop();f.append(a)});d.append(f)}
  d.append(m);if(c.result){const r=document.createElement('pre');r.textContent=c.result;d.append(r)}
  d.append(btn('수정 지시',()=>{inp.value='#'+c.id+' ';cd.close();inp.focus()}));clist.append(d)});
 sec('보류함',held,pendRow);
 if(!cs.length&&!ps.length)clist.innerHTML='<p class="hint">아직 카드가 없습니다. @작업 으로 일을 맡겨 보세요.</p>'}
"""
PAGE = PAGE.replace("/*__RENDER__*/", RENDER_JS).replace("/*__SEND__*/", SEND_JS).replace("/*__CARDS__*/", CARDS_JS)
EXT_JS = r"""
const xd=document.getElementById('xd'),xmsg=document.getElementById('xmsg');
const say=r=>{xmsg.textContent=r.error||r.msg||'';xmsg.style.color=r.error?'#c22':'#225'};
function agChips(kind,it,all){const w=document.createElement('div');w.className='ags';
 const on=n=>it.agents==='all'||(it.agents||[]).includes(n);
 const a=document.createElement('span');a.textContent='모든 AI';a.className=it.agents==='all'?'on':'';
 a.onclick=async()=>{await post('ext/agents',{kind,name:it.name,agents:'all'});loadExt()};w.append(a);
 all.forEach(n=>{const c=document.createElement('span');c.textContent=n;c.className=on(n)&&it.agents!=='all'?'on':'';
  c.onclick=async()=>{let cur=it.agents==='all'?[]:[...it.agents];cur=cur.includes(n)?cur.filter(x=>x!==n):cur.concat(n);
   await post('ext/agents',{kind,name:it.name,agents:cur.length?cur:'all'});loadExt()};w.append(c)});return w}
function xItem(kind,it,all,title,desc){const d=document.createElement('div');d.className='xi';
 d.append(btn('삭제',async()=>{if(confirm(it.name+' 삭제할까요?')){say(await post('ext/delete',{kind,name:it.name}));loadExt()}}));
 const b=document.createElement('b');b.textContent=title;d.append(b);
 if(it.plugin){const p=document.createElement('span');p.className='chip';p.textContent='플러그인: '+it.plugin;d.append(p)}
 const dd=document.createElement('div');dd.className='d';dd.textContent=desc;d.append(dd);
 if(all)d.append(agChips(kind,it,all));return d}
async function loadExt(){const j=await (await fetch('ext')).json();
 const xm=document.getElementById('xmcp'),xs=document.getElementById('xsk'),xp=document.getElementById('xpl');xm.innerHTML=xs.innerHTML=xp.innerHTML='';
 j.mcp.forEach(m=>xm.append(xItem('mcp',m,j.agents,m.name+(m.type==='http'?' (URL)':''),m.what+(m.env.length?'  · 설정값: '+m.env.join(', '):''))));
 j.skills.forEach(k=>xs.append(xItem('skills',k,j.agents,k.name,k.description||'(설명 없음)')));
 j.plugins.forEach(p=>xp.append(xItem('plugins',p,null,p.name,p.source+' · 스킬 '+p.skills+'개 · MCP '+p.mcp+'개')));
 if(!j.mcp.length)xm.innerHTML='<p class="hint">없음 — [추천 확장 설치]나 [MCP 추가]로 등록하세요</p>';
 if(!j.skills.length)xs.innerHTML='<p class="hint">없음</p>';if(!j.plugins.length)xp.innerHTML='<p class="hint">없음</p>'}
async function stageUp(files,relOf){const batch='b'+Date.now();for(const f of files)
 await fetch('ext/upload?batch='+batch+'&name='+q(relOf(f)),{method:'POST',body:f});return batch}
async function busyDo(el,fn){el.disabled=true;xmsg.textContent='처리 중…';xmsg.style.color='#225';try{say(await fn())}finally{el.disabled=false;loadExt()}}
document.getElementById('xbtn').onclick=()=>{loadExt();xmsg.textContent='';xd.showModal()};
document.getElementById('xclose').onclick=()=>xd.close();
document.getElementById('xpre').onclick=e=>busyDo(e.target,()=>post('ext/presets',{}));
document.getElementById('xloc').onclick=e=>busyDo(e.target,()=>post('ext/local',{}));
document.getElementById('madd').onclick=e=>busyDo(e.target,()=>post('ext/mcp',{name:document.getElementById('mn').value.trim(),
 line:document.getElementById('ml2').value.trim(),env:document.getElementById('menv').value,agents:'all'}));
document.getElementById('mjs').onclick=e=>busyDo(e.target,()=>post('ext/mcp_json',{json:document.getElementById('mjson').value}));
document.getElementById('skadd').onclick=e=>busyDo(e.target,()=>post('ext/skill',{name:document.getElementById('skn').value.trim(),
 description:document.getElementById('skdesc').value.trim(),body:document.getElementById('skb').value,agents:'all'}));
const skd=document.getElementById('skd'),skz=document.getElementById('skz'),pld=document.getElementById('pld'),plz=document.getElementById('plz');
skd.onchange=()=>busyDo(skd,async()=>post('ext/install',{kind:'skill',batch:await stageUp([...skd.files],f=>f.webkitRelativePath)}));
skz.onchange=()=>busyDo(skz,async()=>post('ext/install',{kind:'skill',batch:await stageUp([...skz.files],f=>f.name)}));
pld.onchange=()=>busyDo(pld,async()=>post('ext/install',{kind:'plugin',batch:await stageUp([...pld.files],f=>f.webkitRelativePath)}));
plz.onchange=()=>busyDo(plz,async()=>post('ext/install',{kind:'plugin',name:(plz.files[0]||{}).name.replace(/\.zip$/i,''),batch:await stageUp([...plz.files],f=>f.name)}));
document.getElementById('pladd').onclick=e=>busyDo(e.target,()=>post('ext/install',{kind:'plugin',url:document.getElementById('plu').value.trim()}));
const memd=document.getElementById('memd');
document.getElementById('membtn').onclick=async()=>{const j=await (await fetch('memory?room='+q(room))).json();
 ['project','knowhow','global'].forEach(k=>document.getElementById('mem_'+k).value=j[k]);memd.showModal()};
document.getElementById('memclose').onclick=()=>memd.close();
document.getElementById('memsave').onclick=async e=>{e.target.disabled=true;
 for(const k of ['project','knowhow','global'])await post('memory',{room,which:k,text:document.getElementById('mem_'+k).value});
 e.target.disabled=false;e.target.textContent='저장됨 ✓';setTimeout(()=>e.target.textContent='저장',1500)};
"""
PAGE = PAGE.replace("/*__EXT__*/", EXT_JS)


TAILSCALE = [ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48")]


def ip_allowed(addr):
    """이 PC와 Tailscale에서만 접속 허용 (설정에서 같은 와이파이 허용 가능)"""
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or any(ip in n for n in TAILSCALE) or (SETTINGS.get("allow_lan") and ip.is_private)


def resolve_ref(room, who, path):
    """채팅에 나온 파일 이름을 실제 파일로: 말한 AI의 작업 공간 → 프로젝트 폴더 → 다른 AI 작업 공간 순"""
    if room not in rooms or not path:
        return None
    proj = os.path.realpath(rooms[room]["dir"])
    path = path.strip().strip("`'\"").replace("\\", "/")
    cands = [path] if os.path.isabs(path) else []
    if who in AGENTS:
        cands.append(os.path.join(proj, "agents", who, path))
    cands.append(os.path.join(proj, path))
    adir = os.path.join(proj, "agents")
    if os.path.isdir(adir):
        cands += [os.path.join(adir, d, path) for d in sorted(os.listdir(adir))]
    for c in cands:
        full = os.path.realpath(c)
        if os.path.isfile(full) and os.path.commonpath([full, proj]) == proj:
            return full
    if not os.path.isabs(path) and "/" not in path:      # 이름만 있으면 프로젝트 폴더에서 찾기
        for f in list_files(proj, limit=3000):
            if f["path"].split("/")[-1] == path:
                return os.path.join(proj, f["path"])
    return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def serve_file(self, full):
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if full.lower().endswith((".md", ".py", ".tex", ".log", ".csv", ".json", ".txt", ".bat", ".ps1", ".js", ".ts", ".yaml", ".yml", ".toml")):
            ctype = "text/plain; charset=utf-8"
        data = open(full, "rb").read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        disp = "inline" if ctype.startswith(("image/", "text/")) or ctype == "application/pdf" else "attachment"
        self.send_header("Content-Disposition", f"{disp}; filename*=UTF-8''{quote(os.path.basename(full))}")
        self.end_headers()
        self.wfile.write(data)

    def authed(self):
        q = parse_qs(urlparse(self.path).query).get("key", [""])[0]
        cookies = [c.strip() for c in self.headers.get("Cookie", "").split(";")]
        return secrets.compare_digest(q, KEY) or f"k={KEY}" in cookies

    def reply(self, code, body, ctype="application/json", cookie=False):
        data = (body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if cookie:
            self.send_header("Set-Cookie", f"k={KEY}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not ip_allowed(self.client_address[0]):
            return self.reply(403, "이 주소에서는 접속할 수 없습니다. 이 PC 또는 Tailscale로 접속하세요. "
                                   "(같은 와이파이에서 쓰려면 PC에서 열고 [AI 관리] 아래 '같은 와이파이 허용'을 켜세요)", "text/plain")
        if not self.authed():
            return self.reply(403, "접속 키가 필요합니다", "text/plain")
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/":
            tags = "".join(f"<span>@{n}</span>" for n in AGENTS) + "<span>@모두</span><span>@토론</span><span>@작업</span><span>@작업 버그</span><span>@작업 기능</span><span>@작업 문서</span><span>@작업 조사</span><span>@그만</span>"
            colors = json.dumps({n: a["color"] for n, a in AGENTS.items()}, ensure_ascii=False)
            return self.reply(200, PAGE.replace("__TAGS__", tags).replace("__COLORS__", colors),
                              "text/html", cookie=True)
        if u.path == "/agents":
            return self.reply(200, {"models": {b: k["models"] for b, k in KNOWN.items()}, "agents": [
                {"name": n, "cmd": a["cmd"], "model": a.get("model", ""), "color": a["color"], "perm": perm_of(a), "role": a.get("role", ""),
                 "has_key": bool(a.get("env")), "updatable": base_name(a["cmd"]) in KNOWN, "found": bool(find_exe(a["cmd"]))} for n, a in AGENTS.items()]})
        if u.path == "/cards":
            room = q.get("room", [""])[0]
            if room not in rooms:
                return self.reply(404, {"error": "방 없음"})
            return self.reply(200, {"cards": list(reversed(cards_of(room))),
                                    "pending": [p for p in pending_of(room) if p["status"] != "처리"]})
        if u.path == "/settings":
            return self.reply(200, SETTINGS)
        if u.path == "/ext":
            return self.reply(200, {"agents": list(AGENTS),
                "mcp": [{"name": n, "type": v["type"], "what": v.get("url") or " ".join([v.get("command", "")] + v.get("args", [])),
                         "env": list(v.get("env", {})) + list(v.get("headers", {})), "agents": v.get("agents", "all"), "plugin": v.get("plugin", "")}
                        for n, v in EXT["mcp"].items()],
                "skills": [{"name": n, "description": v["description"], "path": v["path"], "agents": v.get("agents", "all"),
                            "plugin": v.get("plugin", "")} for n, v in EXT["skills"].items()],
                "plugins": [{"name": n, "source": v["source"], "skills": len(v["skills"]), "mcp": len(v["mcp"])} for n, v in EXT["plugins"].items()]})
        if u.path == "/memory":
            room = q.get("room", [""])[0]
            if room not in rooms:
                return self.reply(404, {})
            mem, know = mem_paths(room)
            return self.reply(200, {"project": tail(mem, 10 ** 7), "knowhow": tail(know, 10 ** 7), "global": tail(GLOBAL_MEM, 10 ** 7),
                                    "paths": [mem, know, GLOBAL_MEM]})
        if u.path == "/fileref":
            full = resolve_ref(q.get("room", [""])[0], q.get("who", [""])[0], q.get("path", [""])[0])
            return self.serve_file(full) if full else self.reply(404, "파일을 찾지 못했습니다", "text/plain")
        if u.path == "/tools":
            return self.reply(200, check_tools())
        if u.path == "/files":
            room = q.get("room", [""])[0]
            if room not in rooms:
                return self.reply(404, {"error": "방 없음"})
            spaces = [{"key": "_project", "label": "프로젝트 폴더 (공용)", "dir": rooms[room]["dir"]}] + [
                {"key": n, "label": n, "dir": os.path.join(rooms[room]["dir"], "agents", n)} for n in AGENTS]
            return self.reply(200, [{**sp, "files": list_files(sp["dir"], skip_top={"agents"} if sp["key"] == "_project" else ())
                                     if os.path.isdir(sp["dir"]) else []} for sp in spaces])
        if u.path == "/file":
            root = space_root(q.get("room", [""])[0], q.get("sp", [""])[0])
            full = safe_path(root, q.get("path", [""])[0]) if root else None
            if not full or not os.path.isfile(full):
                return self.reply(404, "파일 없음", "text/plain")
            return self.serve_file(full)
        if u.path == "/rooms":
            with lock:
                return self.reply(200, [{"name": n, "dir": r["dir"], "owner": owner_of(n)} for n, r in rooms.items()])
        if u.path == "/msgs":
            room = q.get("room", [""])[0]
            if room not in rooms:
                return self.reply(404, {"error": "방 없음"})
            after = int(q.get("after", ["-1"])[0])
            with lock:
                new = rooms[room]["msgs"][after + 1:]
            t = time.time()
            active = sum(c["status"] not in CARD_DONE for c in cards_of(room))
            waiting = sum(p["status"] == "대기" for p in pending_of(room))
            return self.reply(200, {"msgs": new, "active": active, "waiting": waiting, "busy": [{"name": n, "sec": int(t - v["t0"]), "last": v["last"]}
                                                           for (r, n), v in list(busy.items()) if r == room]})
        self.reply(404, {})

    def do_POST(self):
        if not ip_allowed(self.client_address[0]) or not self.authed():
            return self.reply(403, {})
        u = urlparse(self.path)
        path, q = u.path, parse_qs(u.query)
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if path == "/upload":
            root = space_root(q.get("room", [""])[0], q.get("sp", [""])[0])
            parts = [x for x in q.get("name", [""])[0].replace("\\", "/").split("/") if x not in ("", ".")]
            bad = not parts or any(x == ".." or ":" in x or BAD_NAME.search(x) for x in parts)
            full = safe_path(root, os.path.join(*parts)) if root and not bad else None
            if not full:
                return self.reply(400, {"error": "올릴 수 없는 위치입니다"})
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as f:
                f.write(raw)
            return self.reply(200, {"path": os.path.relpath(full, root).replace("\\", "/")})
        if path == "/ext/upload":
            batch = re.sub(r"[^0-9A-Za-z_]", "", q.get("batch", [""])[0])[:40]
            parts = [x for x in q.get("name", [""])[0].replace("\\", "/").split("/") if x not in ("", ".")]
            if not batch or not parts or any(x == ".." or ":" in x for x in parts):
                return self.reply(400, {"error": "잘못된 경로"})
            full = os.path.join(STAGE_DIR, batch, *parts)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            open(full, "wb").write(raw)
            return self.reply(200, {})
        body = json.loads(raw or b"{}")
        if path == "/rooms":
            err = new_room(body.get("name", "").strip(), body.get("dir", "").strip())
            return self.reply(200, {"error": err} if err else {})
        if path == "/agents":
            name, cmd, color = body.get("name", "").strip(), body.get("cmd", "").strip(), body.get("color", "#888888")
            if not re.fullmatch(r"[^\s@\\\[\]]{1,12}", name) or name in RESERVED:
                return self.reply(200, {"error": "이름은 공백·@ 없이 12자 이내 (나·모두·토론·작업·그만·진행 제외)"})
            if not cmd:
                return self.reply(200, {"error": "명령을 입력하세요"})
            model, key = normalize_model(cmd, body.get("model", "")), body.get("key", "").strip()
            if not re.fullmatch(r"[\w.\-:/\[\]]{0,80}", model):
                return self.reply(200, {"error": "모델 이름에 쓸 수 없는 글자가 있습니다"})
            old = AGENTS.get(name, {})
            agent = {"cmd": cmd, "model": model, "perm": body.get("perm") if body.get("perm") in PERMS else "read",
                     "role": str(body.get("role", "")).strip()[:100], "env": dict(old.get("env", {})),
                     "color": color if re.fullmatch(r"#[0-9a-fA-F]{6}", color) else "#888888"}
            note = ""
            if key == "-":
                agent["env"] = {}
            elif key:
                env_name = known(agent)["key"]
                if not env_name:
                    return self.reply(200, {"error": "이 CLI는 API 키를 넣는 방법을 모릅니다 (claude·codex·gemini만 지원)"})
                agent["env"] = {env_name: key}
                if base_name(cmd) == "gemini":
                    note = gemini_use_key()
            AGENTS[name] = agent
            HEALTH.pop(name, None)
            save_agents()
            return self.reply(200, {"note": note, "model": model})
        if path == "/agents/delete":
            AGENTS.pop(body.get("name", ""), None)
            save_agents()
            return self.reply(200, {})
        if path == "/agents/test":
            a = AGENTS.get(body.get("name", ""))
            if not a:
                return self.reply(200, {"out": "(없는 AI)", "ok": False, "hint": "없는 AI", "fixes": []})
            out, ok = run_cli(a, "'연결 확인'이라고만 답해.", BASE, timeout=180)
            HEALTH[body.get("name", "")] = (now(), ok, "" if ok else classify(out)[1])
            return self.reply(200, {"out": out, "ok": ok, **({} if ok else diagnose(a, out))})
        if path == "/tools/install":
            return self.reply(200, {"msg": install_tool(body.get("id", ""))})
        if path == "/open":
            root = space_root(body.get("room", ""), body.get("key", ""))
            if not root or os.name != "nt":
                return self.reply(200, {"msg": "Windows PC에서만 폴더를 열 수 있습니다"})
            os.makedirs(root, exist_ok=True)
            os.startfile(root)
            return self.reply(200, {"msg": "PC에서 폴더를 열었습니다"})
        if path == "/agents/update":
            name = body.get("name", "")
            return self.reply(200, {"msg": update_clis([name] if name else list(AGENTS))})
        if path == "/agents/fix":
            return self.reply(200, {"msg": apply_fix(body.get("name", ""), body.get("action", ""))})
        if path == "/rooms/owner":
            room, owner = body.get("room", ""), body.get("owner", "")
            if room in rooms and owner in AGENTS:
                rooms[room]["owner"] = owner
                save_json(os.path.join(ROOMS, room, "room.json"), {"dir": rooms[room]["dir"], "owner": owner})
            return self.reply(200, {})
        if path == "/settings":
            SETTINGS["allow_lan"] = bool(body.get("allow_lan")) and ipaddress.ip_address(self.client_address[0]).is_loopback
            save_json(SETTINGS_FILE, SETTINGS)
            return self.reply(200, SETTINGS)
        if path.startswith("/ext/") or path == "/memory":
            return self.reply(200, ext_post(path, body))
        if path == "/hold/drop":
            room = body.get("room", "")
            if room in rooms:
                for p in pending_of(room):
                    if p["id"] == body.get("id"):
                        p["status"] = "처리"
                save_pending(room)
            return self.reply(200, {})
        if path == "/send":
            room, text = body.get("room", ""), body.get("text", "").strip()
            proj = os.path.realpath(rooms[room]["dir"]) if room in rooms else ""
            files = [f for f in body.get("files", []) if isinstance(f, str) and proj and
                     os.path.isfile(os.path.join(proj, f)) and safe_path(proj, f)][:500]
            if room in rooms and (text or files):
                add(room, "나", text, files)
                if text:
                    handle_user(room, text, files)
            return self.reply(200, {})
        self.reply(404, {})


if __name__ == "__main__":
    PORT = int(os.environ.get("AI_ROOM_PORT", PORT))   # 별도 포트로 시험 실행: set AI_ROOM_PORT=8788
    os.makedirs(ROOMS, exist_ok=True)
    SETTINGS.update(load_json(SETTINGS_FILE, {}))
    EXT.update(load_json(EXT_FILE, {}))
    AGENTS.update(load_json(AGENTS_FILE, None) or DEFAULT_AGENTS)
    save_agents()
    if os.path.exists(KEYFILE):
        KEY = open(KEYFILE, encoding="utf-8").read().strip()
    else:
        KEY = secrets.token_urlsafe(12)
        open(KEYFILE, "w", encoding="utf-8").write(KEY)
    for n in sorted(os.listdir(ROOMS)):
        if os.path.isdir(os.path.join(ROOMS, n)):
            open_room(n)
    if not rooms:
        open_room("기본")
    print(f"PC 접속:  http://localhost:{PORT}/?key={KEY}")
    print(f"원격 접속: http://<PC의 Tailscale IP>:{PORT}/?key={KEY}")
    print("종료: 이 창을 닫거나 Ctrl+C")
    threading.Thread(target=ticker, daemon=True).start()
    if not os.environ.get("AI_ROOM_NO_BROWSER"):
        threading.Timer(1, lambda: webbrowser.open(f"http://localhost:{PORT}/?key={KEY}")).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
