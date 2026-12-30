# -*- coding: utf-8 -*-
"""
crossreview - 크로스 레포 횡전개 코드리뷰 비교 (내부 로직 전부. 화면은 ui.html)

    python crossreview.py         실행 -> 프로그램 창이 열린다 (Edge/Chrome 앱 모드 창, 이 PC 에서만 동작)
    python crossreview.py build   실행 파일 빌드 -> dist/crossreview.exe   (빌드하는 PC 에 PyInstaller 필요)

표준 라이브러리와 git 만 사용한다.

처리 흐름
    1. 건 검색      search()          건 ID / 브랜치명 / 머지 커밋 / PR 번호 -> 후보 목록 (머지 상태 포함)
    2. 추출 방식    plan_case()       브랜치 존재 여부를 보고 (a) 브랜치 누적 diff / (b) 머지 커밋 diff 를 자동 선택
                                      (c) PR 번호는 머지 기록 -> Bitbucket API -> PR ref 순으로 (a)/(b) 로 바꾼다
    3. diff 추출    extract()         구간이 여러 개(머지 후 재커밋 등)면 임시 인덱스에서 누적해 하나의 diff 로 만든다
    4. 짝짓기       compare()         AI 에 보낼 묶음: 파일 매칭(경로 정규화) -> hunk 매칭(위치 무관 유사도). 판정은 하지 않음
    5. AI 검증      ai_review()       파일 단위로 hunk 를 묶어 사내 AI 에 판정 요청 (분할/재시도/타임아웃/로그)
                                      AI 가 끝내 실패하면 비교를 중단하고 결과를 만들지 않는다 (화면에 경고창)
    6. 저장         <output_dir>/<실행ID>/ 에 result.json, report.html, source.diff, target.diff, ai_calls.jsonl

코드 구성 (위에서부터)
    1. 설정                     settings.json (실행 파일 옆, 처음 실행 시 기본값으로 생성)
    2. AI 연동                  <- call_llm() 을 사내 AI API 호출로 바꾸면 된다
    3. git 기본
    4. 건 검색 / 추출 방식 결정
    5. diff 추출
    6. 비교 묶음 만들기 (짝짓기)
    7. AI 검증
    8. 저장 / 보고서
    9. diff 화면용 정렬
    10. 프로그램 창 (화면 서버 + 앱 창)
    11. 빌드 / 실행
"""

import datetime
import difflib
import fnmatch
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


# =============================================================================
# 1. 설정
# =============================================================================

APP_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
SETTINGS_FILE = os.path.join(APP_DIR, "settings.json")
STATE_FILE = os.path.join(APP_DIR, "state.json")          # 화면이 마지막 입력값을 기억하는 파일

DEFAULT_SETTINGS = {
    # --- 레포 / 브랜치 ---
    "repo_roots": [os.path.expanduser("~")],   # 이 폴더들 아래의 git 레포를 레포 목록에 보여준다
    "remote": "origin",
    "base_branches": ["master", "main", "develop"],   # 기준 브랜치 후보. 브랜치마다 분기점이 가장 가까운 것을 자동 선택
    "branch_pattern": "feature/*{id}*",        # 검색 결과에서 위에 보여줄 브랜치 이름 규칙
    "fetch_before_search": True,               # 검색 전에 git fetch (레포당 5분에 한 번)
    "fetch_timeout_sec": 60,

    # --- 비교 규칙 ---
    "ignore_id": True,                         # 건 ID 문자열 차이 무시 (원본 ID 와 횡전개 ID 를 같은 값으로 본다)
    "exclude": ["*.md", "test/*"],             # 비교에서 제외할 파일. 'test/*' 는 경로 중간의 test/ 아래도 해당
    "ignore_whitespace": True,                 # 공백 차이 무시
    "path_rules": [                            # 경로 정규화 규칙 (정규식). side: both | source | target
        # {"side": "source", "from": "^src/v1/", "to": "src/"},
    ],
    "content_rules": [                         # 내용 정규화 규칙 (정규식). 레포 환경 차이(패키지명 등) 흡수용
        # {"side": "both", "from": "com\\.company\\.(a|b)\\.", "to": "com.company.X."},
    ],
    "hunk_match_threshold": 0.5,               # 이 이상이면 같은 변경으로 매칭
    "identical_threshold": 0.97,               # 이 이상이면 '동일'
    "file_match_threshold": 0.6,               # 경로가 달라도 변경 내용이 이 이상 비슷하면 같은 파일로 매칭
    "cross_file_threshold": 0.75,              # 다른 파일로 옮겨간 변경 찾기
    "diff_context": 3,

    # --- AI (call_llm() 이 사용. 사내 API 형식이 다르면 call_llm() 을 고친다) ---
    "ai_url": "",                              # 예) http://ai.company.com/v1/chat/completions
    "ai_model": "",                            # 예) company-llm
    "ai_api_key_env": "AI_API_KEY",            # API 키를 담은 환경 변수 이름 (키를 이 파일에 적지 않는다)
    "max_prompt_chars": 30000,                 # 프롬프트 1회 최대 글자수 (시스템 프롬프트 포함). 넘으면 나눠서 보낸다
    "ai_timeout_sec": 180,
    "ai_retries": 2,                           # 실패 시 재시도 횟수
    "ai_retry_wait_sec": 5,

    # --- Bitbucket REST (PR 번호 조회. 로컬 머지 기록에서 못 찾을 때만 사용) ---
    "bitbucket_url": "",                       # 예) https://bitbucket.company.com  (비우면 remote 주소에서 추정)
    "bitbucket_token_env": "BITBUCKET_TOKEN",  # 토큰을 담은 환경 변수 이름 (토큰을 이 파일에 적지 않는다)

    # --- 결과 ---
    "output_dir": os.path.join(APP_DIR, "crossreview_out"),
}

SOURCE_ENCODINGS = ("utf-8", "cp949")


def load_settings():
    s = json.loads(json.dumps(DEFAULT_SETTINGS))
    try:
        with io.open(SETTINGS_FILE, encoding="utf-8") as fp:
            s.update(json.load(fp))
    except OSError:
        try:
            save_settings(s)                   # 처음 실행: 고칠 수 있게 기본값 파일을 만들어 둔다
        except OSError:
            pass
    except ValueError as e:
        raise UserError(u"settings.json 형식 오류: %s" % e)
    return s


def save_settings(s):
    _write(SETTINGS_FILE, json.dumps(s, ensure_ascii=False, indent=2))


def load_state():
    try:
        with io.open(STATE_FILE, encoding="utf-8") as fp:
            return json.load(fp)
    except (OSError, ValueError):
        return {}


def save_state(state):
    try:
        _write(STATE_FILE, json.dumps(state, ensure_ascii=False, indent=2))
    except OSError:
        pass


# =============================================================================
# 2. AI 연동
# =============================================================================

# 시스템 프롬프트 (고정). 판정 기준과 응답 형식을 정한다.
SYSTEM_PROMPT = u"""\
당신은 횡전개(같은 기능을 다른 레포/브랜치에 옮겨 적용하는 작업) 품질을 검증하는 코드 리뷰어입니다.
[원본] 은 기능을 처음 개발한 레포의 변경, [횡전개] 는 같은 내용을 다른 레포에 적용한 변경입니다.
변경은 hunk(변경 블록) 단위로 주어지며, 각 항목에는 프로그램이 어떤 원본/횡전개 hunk 를 짝지었는지(매칭 근거, 유사도)가 붙어 있습니다.

판정 기준 (항목마다 하나를 고른다)
- 정상: 동일한 로직이 레포 환경 차이(경로, 패키지/모듈명, 건 ID, 설정값, 주변 코드 차이 등)만큼만 다르게 적용됨
- 누락: 원본의 로직(또는 파일)이 횡전개에 없거나 일부만 적용됨
- 변경: 횡전개에 대응되는 변경은 있으나 로직이 다르게 바뀜 (환경 차이로 설명되지 않음)
- 추가: 횡전개에만 있는 변경. reason 에 추가된 사유를 추정해 함께 적는다

매칭은 텍스트 유사도로 짝지은 것이라 틀릴 수 있다. 매칭이 잘못됐다고 판단되면 reason 에 그렇게 적고 실제 내용으로 판정한다.
모든 항목 id 에 대해 빠짐없이 판정한다.

응답은 아래 JSON 하나만 출력한다 (코드 블록 없이).
{"items": [{"id": "P1", "verdict": "정상|누락|변경|추가", "reason": "한두 문장 근거"}],
 "summary": "이 파일의 횡전개 상태에 대한 종합 의견 (마크다운 가능)"}
"""


def call_llm(system_prompt, user_prompt):
    """★★★ 사내 AI API 호출 - 환경에 맞게 이 함수만 고치면 된다. ★★★

    받는 것 : system_prompt (판정 기준, 고정), user_prompt (파일 하나의 hunk 들)
    돌려줄 것: AI 응답 문자열 (SYSTEM_PROMPT 가 요구한 JSON 문자열)
    실패하면 : 예외를 던진다 -> 재시도(settings.json ai_retries) 후에도 실패하면 비교를 중단하고 화면에 경고창.
              타임아웃(ai_timeout_sec), 재시도, 호출 이력 로그는 바깥(ask_ai)에서 처리하므로 여기서는 호출만 한다.

    아래는 OpenAI 호환 chat/completions 형식 예시다. settings.json 의 ai_url / ai_model 과
    환경 변수(ai_api_key_env, 기본 AI_API_KEY)를 읽는다. 사내 API 형식이 다르면 요청 body 와
    응답에서 글자를 꺼내는 부분만 바꾸면 된다.
    """
    s = load_settings()
    url = (s.get("ai_url") or "").strip()
    if not url:
        raise AIConfigError(u"AI API 주소가 설정되지 않았습니다 (settings.json 의 ai_url)")
    headers = {"Content-Type": "application/json"}
    key = os.environ.get(s.get("ai_api_key_env") or "", "")
    if key:
        headers["Authorization"] = "Bearer " + key
    body = {"model": s.get("ai_model") or "",
            "messages": [{"role": "system", "content": system_prompt},
                         {"role": "user", "content": user_prompt}],
            "temperature": 0}
    req = urllib.request.Request(url, json.dumps(body).encode("utf-8"), headers)
    try:
        with urllib.request.urlopen(req, timeout=float(s.get("ai_timeout_sec", 180))) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(u"HTTP %d %s" % (e.code, e.read()[:300].decode("utf-8", "replace")))
    return data["choices"][0]["message"]["content"]


# =============================================================================
# 3. git 기본
# =============================================================================

class UserError(Exception):
    """화면에 그대로 보여줄 오류."""


class AIError(UserError):
    """AI API 가 동작하지 않음 -> 비교를 중단하고 화면에 경고창."""


class AIConfigError(NotImplementedError):
    """설정 문제라 재시도해도 소용없는 오류 (call_llm 에서 던지면 재시도하지 않는다)."""


def _decode(data):
    for enc in SOURCE_ENCODINGS:
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass
    return data.decode("utf-8", "replace")


def git(repo, *args, **kw):
    """git 명령 실행 -> stdout(bytes). 실패하면 UserError.  kw: input(bytes), env(dict), timeout(초)"""
    cmd = ["git", "-C", repo, "-c", "core.quotepath=false", "-c", "color.ui=false",
           "-c", "i18n.logOutputEncoding=utf-8"] + list(args)
    env = dict(os.environ, LC_ALL="C", GIT_OPTIONAL_LOCKS="0", GIT_PAGER="cat", GIT_TERMINAL_PROMPT="0")
    env.update(kw.get("env") or {})
    try:
        p = subprocess.run(cmd, input=kw.get("input"), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           stdin=None if kw.get("input") is not None else subprocess.DEVNULL,
                           env=env, timeout=kw.get("timeout"),
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError:
        raise UserError(u"git 을 실행할 수 없습니다. git 이 설치되어 있는지 확인하세요.")
    except subprocess.TimeoutExpired:
        raise UserError(u"git %s 시간 초과" % " ".join(args[:2]))
    if p.returncode != 0:
        raise UserError(u"git %s 실패: %s" % (" ".join(args[:2]), _decode(p.stderr).strip()[:500]))
    return p.stdout


def git_lines(repo, *args, **kw):
    out = _decode(git(repo, *args, **kw)).strip()
    return out.split("\n") if out else []


def git_ok(repo, *args):
    try:
        git(repo, *args)
        return True
    except UserError:
        return False


def rev(repo, ref):
    """ref -> 커밋 sha, 없으면 None."""
    if not ref or ref.startswith("-"):
        return None
    try:
        out = git_lines(repo, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
        return out[0] if out else None
    except UserError:
        return None


def is_ancestor(repo, a, b):
    return git_ok(repo, "merge-base", "--is-ancestor", a, b)


def empty_tree(repo):
    return git_lines(repo, "hash-object", "-t", "tree", "--stdin", input=b"")[0]


LOG_FMT = "%H%x1f%P%x1f%an%x1f%ad%x1f%s%x1f%b%x1e"


def log_entries(repo, *args):
    raw = git(repo, "log", "--date=format:%Y-%m-%d %H:%M", "--format=" + LOG_FMT, *args)
    out = []
    for rec in _decode(raw).split("\x1e"):
        f = rec.strip("\n").split("\x1f")
        if len(f) >= 5:
            out.append({"sha": f[0], "parents": f[1].split(), "author": f[2], "date": f[3],
                        "subject": f[4], "body": f[5].strip() if len(f) > 5 else ""})
    return out


def find_repos(roots, max_depth=3, max_dirs=5000):
    """roots 아래의 git 레포 목록. 레포를 찾으면 그 안으로는 더 내려가지 않는다."""
    skip = {"node_modules", "__pycache__", "venv", ".venv", "AppData", "Library",
            "Windows", "Program Files", "Program Files (x86)"}
    found, budget = [], [max_dirs]

    def walk(path, depth):
        if budget[0] <= 0:
            return
        budget[0] -= 1
        if os.path.exists(os.path.join(path, ".git")):
            found.append(path)
            return
        if depth >= max_depth:
            return
        try:
            names = sorted(os.listdir(path), key=str.lower)
        except OSError:
            return
        for name in names:
            full = os.path.join(path, name)
            if name[:1] in ".$" or name in skip or not os.path.isdir(full) or os.path.islink(full):
                continue
            walk(full, depth + 1)

    for root in roots:
        if os.path.isdir(root):
            walk(os.path.abspath(root), 0)
    return found


_fetched = {}


def fetch(repo, s):
    """원격 최신 상태 가져오기 (레포당 5분에 한 번). 실패해도 진행하고 안내문을 돌려준다."""
    if not s.get("fetch_before_search") or time.time() - _fetched.get(repo, 0) < 300:
        return None
    try:
        git(repo, "fetch", s["remote"], "--quiet", timeout=s.get("fetch_timeout_sec", 60))
        _fetched[repo] = time.time()
        return None
    except UserError as e:
        _fetched[repo] = time.time()            # 실패해도 5분 동안은 다시 시도하지 않는다
        return u"git fetch 실패 - 로컬에 있는 정보로만 검색합니다 (%s)" % e


def base_refs(repo, s):
    """기준 브랜치 후보 중 실제로 있는 것 (원격 브랜치 우선)."""
    remote, out = s["remote"], []
    for b in s["base_branches"]:
        for cand in (remote + "/" + b, b):
            if rev(repo, cand):
                out.append(cand)
                break
    if not out:
        try:
            head = git_lines(repo, "symbolic-ref", "--short", "refs/remotes/%s/HEAD" % remote)
            if head:
                out.append(head[0])
        except UserError:
            pass
    return out


def choose_base(repo, tip, bases):
    """tip 과 분기점이 가장 가까운 기준 브랜치 -> (base, merge_base). master 가 아닐 수도 있어서."""
    best = None
    for b in bases:
        mb = git_lines(repo, "merge-base", b, tip) if rev(repo, b) else []
        if not mb:
            continue
        n = int(git_lines(repo, "rev-list", "--count", mb[0] + ".." + tip)[0])
        if best is None or n < best[2]:
            best = (b, mb[0], n)
    if best is None:
        raise UserError(u"기준 브랜치(%s)와 공통 조상이 없습니다." % ", ".join(bases))
    return best[0], best[1]


# =============================================================================
# 4. 건 검색 / 추출 방식 결정
# =============================================================================

MERGE_PATTERNS = [
    re.compile(r"Merge pull request #(?P<pr>\d+) in \S+ from (?P<branch>\S+) to (?P<into>\S+)", re.I),  # Bitbucket Server
    re.compile(r"Merged in (?P<branch>\S+) \(pull request #(?P<pr>\d+)\)", re.I),                       # Bitbucket Cloud
    re.compile(r"Merge pull request #(?P<pr>\d+) from [^/\s]+/(?P<branch>\S+)", re.I),                  # GitHub 형식
    re.compile(r"Merge (?:remote-tracking )?branch '(?P<branch>[^']+)'(?: of \S+)?(?: into (?P<into>\S+))?", re.I),
]
PR_RE = re.compile(r"^(?:#|pr\s*[-#]?\s*|mr\s*[-#!]?\s*|!)?(\d+)$", re.I)
SHA_RE = re.compile(r"^[0-9a-f]{7,64}$", re.I)


def parse_merge_message(text, remote="origin"):
    """머지 커밋 메시지 -> {"branch", "pr"} (Bitbucket Server/Cloud, git 기본 형식)."""
    for pat in MERGE_PATTERNS:
        m = pat.search(text)
        if m:
            d = m.groupdict()
            branch = re.sub(r"^(refs/heads/|refs/remotes/%s/|%s/)" % (re.escape(remote), re.escape(remote)),
                            "", d.get("branch") or "")
            return {"branch": branch or None, "pr": int(d["pr"]) if d.get("pr") else None}
    pr = re.search(r"pull request #(\d+)", text, re.I)
    return {"branch": None, "pr": int(pr.group(1)) if pr else None}


def case_id_of(query, branch):
    """정규화에 쓸 건 ID. 검색어가 ID 면 그것, 아니면 브랜치명 마지막 부분 (feature/xxxx -> xxxx)."""
    q = (query or "").strip()
    if q and not PR_RE.match(q) and not SHA_RE.match(q) and "/" not in q:
        return q
    if branch:
        return branch.rstrip("/").split("/")[-1]
    return None


def search(repo, query, s=None):
    """건 검색 -> {"candidates": [...], "notes": [...]}.
    검색어 하나로 브랜치 이름 / 기준 브랜치의 머지 기록(메시지) / 커밋 sha / PR 번호를 모두 찾는다."""
    s = s or load_settings()
    q = (query or "").strip()
    if not q:
        raise UserError(u"검색어(건 ID, 브랜치명, 머지 커밋, PR 번호)를 입력하세요.")
    notes = [n for n in [fetch(repo, s)] if n]
    bases = base_refs(repo, s)
    if not bases:
        raise UserError(u"기준 브랜치(%s)를 찾을 수 없습니다. settings.json 의 base_branches 를 확인하세요."
                        % ", ".join(s["base_branches"]))
    remote = s["remote"]
    prm = PR_RE.match(q)
    pr = int(prm.group(1)) if prm else None
    id_q = None if (prm and not q.isdigit()) else q      # '#12' 는 PR 만, '12' 는 ID/PR 둘 다
    groups = {}

    def group(key, **init):
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"key": key, "name": None, "ref": None, "tip": None, "merges": [],
                               "pr": None, "date": "", "from_query": q}
        for k, v in init.items():
            if v is not None and not g.get(k):
                g[k] = v
        return g

    # 1) 브랜치 이름 (원격 브랜치 우선)
    if id_q:
        lines = git_lines(repo, "for-each-ref", "--sort=-committerdate",
                          "--format=%(refname)%09%(objectname)%09%(committerdate:format:%Y-%m-%d %H:%M)",
                          "refs/remotes/" + remote, "refs/heads")
        for line in sorted(lines, key=lambda l: 0 if l.startswith("refs/remotes/") else 1):
            full, sha, date = line.split("\t")
            if full.startswith("refs/remotes/"):
                name, ref = full[len("refs/remotes/%s/" % remote):], full[len("refs/remotes/"):]
            else:
                name = ref = full[len("refs/heads/"):]
            if name == "HEAD" or name in s["base_branches"] or id_q.lower() not in name.lower():
                continue
            g = group("branch:" + name, name=name)
            if not g["ref"]:
                g.update(ref=ref, tip=sha, date=date)

    # 2) 기준 브랜치의 머지/커밋 기록 (브랜치가 삭제됐어도 남아 있다)
    seen, greps = set(), []
    if id_q:
        greps.append(["-F", "-i", "--grep=" + id_q])
    if pr:
        greps.append(["-E", "-i", "--grep=pull request #%d([^0-9]|$)" % pr])
    for base in bases:
        for g_args in greps:
            for e in log_entries(repo, base, "--first-parent", "-n", "100", *g_args):
                if e["sha"] in seen:
                    continue
                seen.add(e["sha"])
                info = parse_merge_message(e["subject"] + "\n" + e["body"], remote)
                e.update(pr=info["pr"], into=base)
                if info["branch"]:
                    g = group("branch:" + info["branch"], name=info["branch"])
                elif len(e["parents"]) > 1:
                    g = group("merge:" + e["sha"])
                else:
                    g = group("commit:" + e["sha"])
                g["merges"].append(e)
                g["pr"] = g["pr"] or info["pr"]

    # 3) 커밋 sha 직접 입력
    if SHA_RE.match(q):
        sha = rev(repo, q)
        if sha and sha not in seen:
            e = log_entries(repo, "-1", sha)[0]
            info = parse_merge_message(e["subject"] + "\n" + e["body"], remote)
            e.update(pr=info["pr"], into=None)
            g = group(("merge:" if len(e["parents"]) > 1 else "commit:") + sha, pr=info["pr"])
            g["merges"].append(e)
            g["label_hint"] = info["branch"]

    # 4) PR 번호: 로컬 머지 기록에 없으면 Bitbucket 에서 조회
    if pr and not any(g["pr"] == pr for g in groups.values()):
        try:
            info = bitbucket_pr(repo, pr, s)
        except UserError as e:
            info = None
            notes.append(str(e))
        if info and _pr_group(repo, pr, info, group, s) is None:
            notes.append(u"PR #%d 정보는 찾았지만 해당 커밋이 로컬 레포에 없습니다 (git fetch 필요)." % pr)

    cands = [_finish_candidate(repo, g, bases) for g in groups.values()]
    pat = s.get("branch_pattern", "*").replace("{id}", id_q or "").lower()
    cands.sort(key=lambda c: c["date"], reverse=True)
    cands.sort(key=lambda c: (0 if (pr and c["pr"] == pr) else 1,
                              0 if c["name"] and fnmatch.fnmatchcase(c["name"].lower(), pat) else 1))
    if not cands:
        notes.append(u"'%s' 로 찾은 브랜치/머지 기록이 없습니다." % q)
    return {"candidates": cands[:30], "notes": notes}


def _pr_group(repo, pr, info, group, s):
    remote = s["remote"]
    if info.get("merge_commit"):
        sha = rev(repo, info["merge_commit"])
        if sha:
            e = log_entries(repo, "-1", sha)[0]
            e.update(pr=pr, into=info.get("to_branch"))
            g = group("branch:" + info["from_branch"] if info.get("from_branch") else "merge:" + sha,
                      name=info.get("from_branch"), pr=pr)
            g["merges"].append(e)
            return g
    tip, ref = rev(repo, info.get("from_commit") or ""), None
    if info.get("from_branch"):
        for cand in (remote + "/" + info["from_branch"], info["from_branch"]):
            if rev(repo, cand):
                ref, tip = cand, rev(repo, cand)
                break
    if tip:
        g = group("branch:" + (info.get("from_branch") or "pr%d" % pr), name=info.get("from_branch"), pr=pr)
        g.update(ref=g["ref"] or ref or u"PR #%d" % pr, tip=g["tip"] or tip)
        return g
    return None


def _topo(repo, commits):
    """오래된 것부터 (같은 시각이어도 조상 관계 기준으로 정렬)."""
    depth = lambda e: int(git_lines(repo, "rev-list", "--count", e["sha"])[0])
    return sorted(commits, key=lambda e: (depth(e), e["date"]))


def _finish_candidate(repo, g, bases):
    """후보에 상태(머지 여부)와 표시 이름을 붙인다."""
    true_merges = [m for m in g["merges"] if len(m["parents"]) > 1]
    squash = [m for m in g["merges"] if len(m["parents"]) == 1]
    status = u""
    if g["tip"]:
        if any(is_ancestor(repo, g["tip"], b) for b in bases):
            status = u"머지됨 · 브랜치 남아있음"
        elif true_merges:
            status = u"머지 후 추가 커밋 있음 (미머지)"
        elif squash:
            status = u"squash 머지됨 · 브랜치 남아있음"
        else:
            status = u"머지 전 · 진행 중"
    elif g["key"].startswith("commit:"):
        status = u"단일 커밋 (squash 머지/직접 커밋)"
    elif true_merges or squash:
        status = u"머지됨 · 브랜치 삭제됨" if true_merges else u"squash 머지됨 · 브랜치 삭제됨"
    if len(g["merges"]) > 1:
        status += u" · 머지 %d회" % len(g["merges"])
    dates = [m["date"] for m in g["merges"]] + ([g["date"]] if g["date"] else [])
    m0 = g["merges"][0] if g["merges"] else None
    label = g["name"] or (u"%s %s" % (m0["sha"][:10], m0["subject"][:60]) if m0 else (
        u"PR #%d" % g["pr"] if g["pr"] else g["key"]))
    if g.get("label_hint") and not g["name"]:
        label = u"%s (%s)" % (label, g["label_hint"])
    return {"key": g["key"], "label": label, "name": g["name"], "ref": g["ref"], "tip": g["tip"],
            "merges": _topo(repo, g["merges"]), "pr": g["pr"], "status": status,
            "date": max(dates) if dates else "", "query": g["from_query"],
            "id": case_id_of(g["from_query"], g["name"] or g.get("label_hint"))}


def plan_case(repo, cand, s=None):
    """후보 -> 추출 계획. 브랜치 존재 여부를 보고 (a)/(b) 방식을 자동 선택한다.
    반환: {"method", "detail", "segments": [[from, to, 설명]], "commits": [...], "warnings": [...]}"""
    s = s or load_settings()
    bases = base_refs(repo, s)
    warnings, segments = [], []
    true_merges = [m for m in cand["merges"] if len(m["parents"]) > 1]
    squash = [m for m in cand["merges"] if len(m["parents"]) == 1]
    shown = cand["ref"] or (cand["tip"] or "")[:10]

    if cand["tip"]:
        tip = cand["tip"]
        base, mb = choose_base(repo, tip, bases)
        mine = [m for m in true_merges if is_ancestor(repo, m["parents"][1], tip)]
        if len(mine) < len(true_merges):
            warnings.append(u"같은 이름의 다른 브랜치 머지 기록 %d건은 제외했습니다 (브랜치 재생성 추정)."
                            % (len(true_merges) - len(mine)))
        if mine:
            segments = [[m["parents"][0], m["sha"], u"머지 %s (%s)" % (m["sha"][:10], m["date"])] for m in mine]
            if not is_ancestor(repo, tip, base):
                segments.append([mb, tip, u"미머지 커밋 %s..%s" % (mb[:10], shown)])
            method = u"(a)+(b) 브랜치 + 머지 기록 누적"
            detail = u"머지 %d회%s 를 하나로 누적" % (len(mine), u" + 미머지 커밋" if len(segments) > len(mine) else u"")
            if len(segments) > 1:
                warnings.append(u"머지 이후 같은 브랜치에 커밋이 다시 올라온 건입니다. 구간별 변경을 누적해 비교합니다.")
        elif mb == tip:
            method = u"분기점 확인 불가"
            detail = u"브랜치가 %s 에 fast-forward 로 머지되어 분기점을 알 수 없습니다." % base
            warnings.append(u"'커밋 단위 선택' 에서 이 건의 커밋을 직접 골라 주세요 (건 ID 가 있는 커밋을 미리 선택해 둠).")
        else:
            segments = [[mb, tip, u"%s 분기점 %s → %s" % (base, mb[:10], shown)]]
            method = u"(a) 브랜치 누적 diff"
            detail = u"git diff $(git merge-base %s %s)..%s" % (base, shown, shown)
            if squash:
                detail += u"  (squash 머지 기록 있음 - 브랜치 전체 기준)"
    elif cand["merges"]:
        et = None
        for m in cand["merges"]:
            if m["parents"]:
                parent = m["parents"][0]
            else:
                et = et or empty_tree(repo)
                parent = et
            segments.append([parent, m["sha"], u"%s %s^1..%s (%s)" % (
                u"머지" if len(m["parents"]) > 1 else u"커밋", m["sha"][:10], m["sha"][:10], m["date"])])
        method = u"(b) 머지 커밋 diff" if true_merges else u"(b) squash/단일 커밋 diff"
        detail = u"git diff M^1..M" + (u"  × %d회 누적" % len(segments) if len(segments) > 1 else u"")
        if len(segments) > 1:
            warnings.append(u"같은 건이 %d번 머지되었습니다. 머지별 변경을 누적해 비교합니다." % len(segments))
    else:
        raise UserError(u"이 후보에서 diff 를 만들 수 없습니다.")
    if cand.get("pr"):
        method += u" · PR #%d" % cand["pr"]

    # 포함 커밋 (고급 모드 선택 + 다른 건 커밋 경고용)
    commits, seen = [], set()
    ranges = [[a, b] for a, b, _ in segments] or [[None, cand["tip"]]]
    et = empty_tree(repo)
    for a, b in ranges:
        if a is None:                                        # fast-forward: 최근 커밋 중에서 고른다
            args = ["--first-parent", "-n", "100", b]
        elif a == et:
            args = ["-n", "300", b]
        else:
            args = ["-n", "300", a + ".." + b]
        for e in reversed(log_entries(repo, "--no-merges", "--topo-order", *args)):   # 오래된 것부터
            if e["sha"] not in seen:
                seen.add(e["sha"])
                commits.append(e)
    cid = (cand.get("id") or "").lower()
    for e in commits:
        e["has_id"] = bool(cid) and cid in (e["subject"] + "\n" + e["body"]).lower()
        e["preselect"] = e["has_id"] if not segments else True
    if cid and segments:
        others = [e for e in commits if not e["has_id"]]
        if others:
            warnings.append(u"커밋 메시지에 건 ID('%s')가 없는 커밋 %d개가 포함되어 있습니다 (다른 개발 건이 섞였을 수 있음)."
                            % (cand["id"], len(others)))
    authors = sorted(set(e["author"] for e in commits))
    if segments and len(authors) > 1:
        warnings.append(u"작성자 %d명의 커밋이 포함됨: %s" % (len(authors), ", ".join(authors[:5])))
    return {"method": method, "detail": detail, "segments": segments, "commits": commits,
            "warnings": warnings}


# --- Bitbucket (PR 번호 -> 머지 커밋/소스 브랜치) ------------------------------------------------

def remote_info(repo, s):
    """remote URL -> (host, project/workspace, repo slug, api base)."""
    try:
        url = git_lines(repo, "config", "--get", "remote.%s.url" % s["remote"])[0]
    except (UserError, IndexError):
        raise UserError(u"remote '%s' 주소를 찾을 수 없습니다." % s["remote"])
    m = re.match(r"^[\w.-]+@([\w.-]+):(?!\d+/)(.+)$", url)          # git@host:proj/repo.git
    if m:
        host, path, api = m.group(1), m.group(2), None
    else:
        u = urllib.parse.urlparse(url)
        host, path, api = u.hostname or "", u.path, None
        if u.scheme in ("http", "https"):
            prefix = path.split("/scm/")[0] if "/scm/" in path else ""
            api = "%s://%s%s" % (u.scheme, u.netloc.split("@")[-1], prefix)
    parts = [p for p in re.sub(r"\.git$", "", path).split("/") if p and p != "scm"]
    if len(parts) < 2:
        raise UserError(u"remote 주소에서 프로젝트/레포 이름을 알 수 없습니다: %s" % url)
    return host, parts[-2], parts[-1], api


def _http_json(url, token, timeout=15):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise UserError(u"Bitbucket API 응답 %d (%s)" % (e.code, url))
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise UserError(u"Bitbucket API 호출 실패: %s" % e)


def bitbucket_pr(repo, number, s):
    """PR 번호 -> {"state", "title", "from_branch", "from_commit", "to_branch", "merge_commit"}.
    1) Bitbucket REST API GET (토큰 환경 변수가 있을 때)  2) Bitbucket Server 의 PR ref (git 만으로 가능)"""
    host, project, slug, api = remote_info(repo, s)
    token = os.environ.get(s.get("bitbucket_token_env") or "", "")
    if token:
        if host == "bitbucket.org":
            d = _http_json("https://api.bitbucket.org/2.0/repositories/%s/%s/pullrequests/%d"
                           % (project, slug, number), token)
            g = lambda *ks: _dig(d, *ks)
            return {"state": g("state"), "title": g("title"), "from_branch": g("source", "branch", "name"),
                    "from_commit": g("source", "commit", "hash"), "to_branch": g("destination", "branch", "name"),
                    "merge_commit": g("merge_commit", "hash")}
        base = (s.get("bitbucket_url") or api or "https://" + host).rstrip("/")
        d = _http_json("%s/rest/api/1.0/projects/%s/repos/%s/pull-requests/%d" % (base, project, slug, number), token)
        g = lambda *ks: _dig(d, *ks)
        return {"state": g("state"), "title": g("title"), "from_branch": g("fromRef", "displayId"),
                "from_commit": g("fromRef", "latestCommit"), "to_branch": g("toRef", "displayId"),
                "merge_commit": g("properties", "mergeCommit", "id")}
    ref = "refs/pull-requests/%d/from" % number
    try:
        lines = git_lines(repo, "ls-remote", s["remote"], ref, timeout=s.get("fetch_timeout_sec", 60))
    except UserError:
        lines = []
    if not lines:
        raise UserError(u"PR #%d 을 로컬 머지 기록에서 찾지 못했습니다 (Bitbucket API 를 쓰려면 환경 변수 %s 에 토큰 설정)."
                        % (number, s.get("bitbucket_token_env")))
    git(repo, "fetch", s["remote"], ref, "--quiet", timeout=s.get("fetch_timeout_sec", 60))
    return {"state": None, "title": None, "from_branch": None, "from_commit": lines[0].split()[0],
            "to_branch": None, "merge_commit": None}


def _dig(d, *keys):
    for k in keys:
        d = d.get(k) if isinstance(d, dict) else None
    return d


# =============================================================================
# 5. diff 추출
# =============================================================================

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$")


def _parse_file(chunk):
    """'diff --git' 하나 분량 -> 파일 dict."""
    lines = _decode(chunk).split("\n")
    m = re.match(r"^diff --git a/(.*) b/(.*)$", lines[0])
    old_path = new_path = m.group(2) if m else lines[0]
    status, binary, hunks, cur = "modified", False, [], None
    for line in lines[1:]:
        line = line.rstrip("\r")
        h = HUNK_RE.match(line)
        if h:
            cur = {"old_start": int(h.group(1)), "new_start": int(h.group(3)), "header": line, "lines": []}
            hunks.append(cur)
        elif cur is not None:
            if line[:1] in (" ", "+", "-", "\\"):
                cur["lines"].append(line)
        elif line.startswith("new file mode"):
            status = "added"
        elif line.startswith("deleted file mode"):
            status = "deleted"
        elif line.startswith("rename from "):
            old_path, status = line[12:], "renamed"
        elif line.startswith("rename to "):
            new_path = line[10:]
        elif line.startswith("--- a/"):
            old_path = line[6:]
        elif line.startswith("+++ b/"):
            new_path = line[6:]
        elif line.startswith("Binary files") or line.startswith("GIT binary patch"):
            binary = True
    if status == "deleted":
        new_path = old_path
    return {"path": new_path, "old_path": old_path if old_path != new_path else None,
            "status": status, "binary": binary, "hunks": hunks,
            "additions": sum(1 for h in hunks for l in h["lines"] if l[:1] == "+"),
            "deletions": sum(1 for h in hunks for l in h["lines"] if l[:1] == "-")}


def parse_patch(raw):
    return [_parse_file(c) for c in re.split(br"(?m)^(?=diff --git )", raw) if c.strip()]


def _diff(repo, a, b, s):
    return git(repo, "diff", "-M", "-U%d" % s.get("diff_context", 3), "--no-ext-diff", "--no-textconv",
               "--src-prefix=a/", "--dst-prefix=b/", a, b)


def _net_diff(repo, segments, s):
    """여러 구간의 변경을 임시 인덱스에 차례로 적용해 하나의 누적 diff 로 만든다 (작업 폴더/브랜치는 건드리지 않음).
    구간 사이의 기준 브랜치 변경은 섞이지 않고, 앞 구간에서 바꾼 줄을 뒤 구간에서 또 바꾼 경우 최종 결과만 남는다."""
    tmp = tempfile.mkdtemp(prefix="crossreview-")
    env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
    try:
        start = segments[0][0]
        git(repo, "read-tree", start, env=env)
        for a, b, _ in segments:
            patch = git(repo, "diff", "--binary", "--full-index", "--no-ext-diff", "--no-textconv",
                        "--src-prefix=a/", "--dst-prefix=b/", a, b)
            if not patch.strip():
                continue
            try:
                git(repo, "apply", "--cached", "--whitespace=nowarn", "-", input=patch, env=env)
            except UserError:
                git(repo, "apply", "--cached", "--3way", "--whitespace=nowarn", "-", input=patch, env=env)
        tree = git_lines(repo, "write-tree", env=env)[0]
        return _diff(repo, start, tree, s)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def extract(repo, plan, selected=None, s=None):
    """계획(+고급 모드에서 고른 커밋) -> {"files", "patch", "method", "segments", "warnings"}"""
    s = s or load_settings()
    warnings = []
    segments, method = plan["segments"], plan["method"]
    if selected is not None:
        all_shas = [c["sha"] for c in plan["commits"]]
        chosen = [c for c in plan["commits"] if c["sha"] in set(selected)]
        if not chosen:
            raise UserError(u"선택한 커밋이 없습니다.")
        if [c["sha"] for c in chosen] != all_shas or not segments:
            et, segments = None, []
            for c in chosen:
                if c["parents"]:
                    parent = c["parents"][0]
                else:
                    et = et or empty_tree(repo)
                    parent = et
                segments.append([parent, c["sha"], u"커밋 %s" % c["sha"][:10]])
            method = u"고급: 선택한 커밋 %d/%d개 누적" % (len(chosen), len(all_shas))
            warnings.append(u"커밋 단위 선택 결과입니다. 브랜치 전체 diff(기본 모드)와 결과가 다를 수 있습니다.")
    if not segments:
        raise UserError(u"추출할 구간이 없습니다. '커밋 단위 선택' 에서 커밋을 골라 주세요.")
    if len(segments) == 1:
        raw = _diff(repo, segments[0][0], segments[0][1], s)
        files = parse_patch(raw)
    else:
        try:
            raw = _net_diff(repo, segments, s)
            files = parse_patch(raw)
        except UserError as e:
            # 누적 적용이 충돌하면 구간별 diff 를 그대로 합친다 (같은 파일의 hunk 가 구간별로 나열됨)
            warnings.append(u"구간 누적 계산 실패(%s) - 구간별 diff 를 합쳐서 비교합니다." % str(e)[:120])
            raws, by_path, files = [], {}, []
            for a, b, _ in segments:
                r = _diff(repo, a, b, s)
                raws.append(r)
                for f in parse_patch(r):
                    if f["path"] in by_path:
                        by_path[f["path"]]["hunks"] += f["hunks"]
                    else:
                        by_path[f["path"]] = f
                        files.append(f)
            raw = b"\n".join(raws)
    return {"files": files, "patch": _decode(raw), "method": method,
            "segments": segments, "warnings": warnings}


# =============================================================================
# 6. 비교 묶음 만들기 (AI 호출 전, 로컬)
#    1차 파일 매칭(경로 정규화) -> 2차 hunk 매칭(위치 무관 유사도) -> 3차 내용 유사도
#    어떤 원본/횡전개 hunk 끼리 AI 에 같이 보낼지 정하는 용도. 판정(정상/누락/...)은 AI 만 한다.
# =============================================================================

def id_regex(case_id):
    """건 ID 정규식. '-', '_', 공백 차이와 대소문자를 무시한다 (ABC-101 = abc_101)."""
    parts = [re.escape(p) for p in re.split(r"[-_\s]+", (case_id or "").strip()) if p]
    if not parts or len("".join(parts)) < 2:
        return None
    return re.compile(r"(?<![A-Za-z0-9])" + r"[-_\s]?".join(parts) + r"(?![A-Za-z0-9])", re.I)


class Normalizer(object):
    def __init__(self, s, side, case_id):
        def rules(key):
            out = []
            for r in s.get(key) or []:
                if r.get("side", "both") in ("both", side) and r.get("from"):
                    try:
                        out.append((re.compile(r["from"]), r.get("to", "")))
                    except re.error as e:
                        raise UserError(u"settings.json %s 정규식 오류 '%s': %s" % (key, r["from"], e))
            return out
        self.path_rules, self.content_rules = rules("path_rules"), rules("content_rules")
        self.id_re = id_regex(case_id) if s.get("ignore_id") else None
        self.ws = s.get("ignore_whitespace", True)

    def path(self, p):
        if self.id_re:
            p = self.id_re.sub("<ID>", p)
        for rx, to in self.path_rules:
            p = rx.sub(to, p)
        return p

    def line(self, text):
        if self.id_re:
            text = self.id_re.sub("<ID>", text)
        for rx, to in self.content_rules:
            text = rx.sub(to, text)
        return " ".join(text.split()) if self.ws else text.rstrip()


def excluded(path, patterns):
    """제외 패턴에 걸리면 그 패턴. 'test/*' 는 경로 중간의 test/ 아래도 해당."""
    parts = path.lower().split("/")
    for pat in patterns:
        pat = pat.strip().lower()
        if pat and any(fnmatch.fnmatchcase("/".join(parts[i:]), pat) for i in range(len(parts))):
            return pat
    return None


def hunk_sig(h, norm):
    return u"\n".join(l[0] + norm.line(l[1:]) for l in h["lines"] if l[:1] in "+-" and l[1:].strip())


def similarity(a, b, floor=0.0):
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    if len(a) + len(b) > 40000:                        # 아주 큰 블록은 줄 단위로
        sm = difflib.SequenceMatcher(None, a.split("\n"), b.split("\n"), autojunk=False)
    else:
        sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    if sm.real_quick_ratio() < floor or sm.quick_ratio() < floor:
        return 0.0
    return round(sm.ratio(), 3)


def _greedy(scores, threshold):
    """[(score, i, j)] -> 점수 높은 순으로 1:1 매칭."""
    used_i, used_j, out = set(), set(), []
    for sc, i, j in sorted(scores, key=lambda x: -x[0]):
        if sc >= threshold and i not in used_i and j not in used_j:
            used_i.add(i)
            used_j.add(j)
            out.append((sc, i, j))
    return out


def match_files(fa, fb, na, nb, s):
    """1차 파일 매칭 -> [(src_index|None, dst_index|None, 근거)]"""
    pairs, ua, ub = [], set(range(len(fa))), set(range(len(fb)))

    def take(i, j, basis):
        ua.discard(i)
        ub.discard(j)
        pairs.append((i, j, basis))

    by_path = dict((f["path"], j) for j, f in enumerate(fb))
    for i, f in enumerate(fa):
        if f["path"] in by_path and by_path[f["path"]] in ub:
            take(i, by_path[f["path"]], u"경로 동일")
    by_norm = {}
    for j in sorted(ub):
        by_norm.setdefault(nb.path(fb[j]["path"]), []).append(j)
    for i in sorted(ua):
        js = [j for j in by_norm.get(na.path(fa[i]["path"]), []) if j in ub]
        if js:
            take(i, js[0], u"정규화 경로 일치 (%s)" % na.path(fa[i]["path"]))
    base = lambda p: p.rsplit("/", 1)[-1]
    for i in sorted(ua):
        name = base(na.path(fa[i]["path"]))
        js = [j for j in ub if base(nb.path(fb[j]["path"])) == name]
        same_src = [x for x in ua if base(na.path(fa[x]["path"])) == name]
        if len(js) == 1 and len(same_src) == 1:
            take(i, js[0], u"파일명 일치 (디렉토리 다름)")
    if ua and ub:
        sig = lambda f, n: u"\n".join(hunk_sig(h, n) for h in f["hunks"])
        sa = dict((i, sig(fa[i], na)) for i in ua)
        sb = dict((j, sig(fb[j], nb)) for j in ub)
        th = s.get("file_match_threshold", 0.6)
        scores = [(similarity(sa[i], sb[j], th), i, j) for i in ua for j in ub]
        for sc, i, j in _greedy(scores, th):
            take(i, j, u"변경 내용 유사 (%.2f)" % sc)
    pairs += [(i, None, u"원본에만 있음 (횡전개에서 대응 파일 못 찾음)") for i in sorted(ua)]
    pairs += [(None, j, u"횡전개에만 있음") for j in sorted(ub)]
    return pairs


def match_hunks(sf, tf, na, nb, s):
    """2차/3차: 같은 파일 안에서 위치(라인 번호) 무관 유사도로 hunk 를 짝짓는다 -> (항목 목록, 무시한 hunk 수)"""
    sh = sf["hunks"] if sf else []
    th = tf["hunks"] if tf else []
    ss = [hunk_sig(h, na) for h in sh]
    ts = [hunk_sig(h, nb) for h in th]
    skip_s, skip_t = set(), set()
    thr, same = s.get("hunk_match_threshold", 0.5), s.get("identical_threshold", 0.97)
    scores = [(similarity(ss[i], ts[j], thr), i, j)
              for i in range(len(sh)) if i not in skip_s for j in range(len(th)) if j not in skip_t]
    matched = dict((i, (sc, j)) for sc, i, j in _greedy(scores, thr))
    used_t = set(j for sc, j in matched.values())
    items = []
    for i in range(len(sh)):
        if i in skip_s:
            continue
        if i in matched:
            sc, j = matched[i]
            items.append({"type": "pair", "s": i, "t": j, "score": sc, "rule": u"동일" if sc >= same else u"유사"})
        else:
            items.append({"type": "source", "s": i, "t": None, "score": 0.0, "rule": u"누락"})
    for j in range(len(th)):
        if j not in used_t and j not in skip_t:
            items.append({"type": "target", "s": None, "t": j, "score": 0.0, "rule": u"추가"})
    for k, it in enumerate(items):
        it["id"] = {"pair": "P", "source": "S", "target": "T"}[it["type"]] + str(k + 1)
        it.update(ai=None, reason=u"", note=u"")
    return items, len(skip_s) + len(skip_t)


SEVERITY = [u"누락", u"변경", u"추가", u"정상"]
OVERALL = {u"누락": u"누락 있음", u"변경": u"확인 필요 (로직 변경)", u"추가": u"적용 완료 (횡전개에만 있는 변경 있음)",
           u"정상": u"적용 완료"}


def _worst(verdicts):
    vs = [v for v in verdicts if v in SEVERITY]
    return min(vs, key=SEVERITY.index) if vs else u"정상"


def finalize(result):
    """항목/파일/전체 판정 집계. 판정은 전부 AI 가 한 것만 쓴다."""
    totals = dict((k, 0) for k in SEVERITY)
    for p in result["pairs"]:
        for it in p["items"]:
            it["final"] = it["ai"]
            totals[it["final"]] += 1
        p["final"] = _worst(it["final"] for it in p["items"])
    result["pairs"].sort(key=lambda p: SEVERITY.index(p["final"]))
    worst = _worst(p["final"] for p in result["pairs"])
    result["summary"] = {"overall": OVERALL[worst] if result["pairs"] else u"비교할 변경 없음", "worst": worst,
                         "items": totals, "files": len(result["pairs"])}
    return result


def pair_name(p):
    f = p["target"] or p["source"]
    return f["path"] if f else u"?"


def _cross_file(pairs, na, nb, s):
    """다른 파일로 옮겨서 적용된 변경 찾기: 남은 원본 hunk 와 남은 횡전개 hunk 를 파일 무관하게 비교."""
    thr = s.get("cross_file_threshold", 0.75)
    S = [(pi, it) for pi, p in enumerate(pairs) for it in p["items"] if it["type"] == "source"]
    T = [(pi, it) for pi, p in enumerate(pairs) for it in p["items"] if it["type"] == "target"]
    if not S or not T or len(S) * len(T) > 40000:
        return
    sig_s = [hunk_sig(pairs[pi]["source"]["hunks"][it["s"]], na) for pi, it in S]
    sig_t = [hunk_sig(pairs[pi]["target"]["hunks"][it["t"]], nb) for pi, it in T]
    scores = [(similarity(sig_s[a], sig_t[b], thr), a, b) for a in range(len(S)) for b in range(len(T))
              if S[a][0] != T[b][0]]
    for sc, a, b in _greedy(scores, thr):
        (ps, its), (pt, itt) = S[a], T[b]
        its["note"] = u"다른 파일 %s 의 %s 와 유사 (%.2f) - 위치 이동 가능성" % (pair_name(pairs[pt]), itt["id"], sc)
        itt["note"] = u"원본 %s 의 %s 와 유사 (%.2f) - 위치 이동 가능성" % (pair_name(pairs[ps]), its["id"], sc)


def compare(src, dst, opts=None, progress=None, cancel=None):
    """src/dst = {"repo", "candidate", "plan", "selected": [sha] | None}
    opts = 화면의 상세 설정 {"ignore_id", "exclude", "extra"} (settings.json 값을 덮어씀)
    progress(msg, frac) 로 진행 상황 전달, cancel(threading.Event) 이 set 되면 중단.
    AI 호출이 하나라도 끝내 실패하면 AIError - 결과는 저장하지 않는다."""
    s = load_settings()
    s.update(dict((k, v) for k, v in (opts or {}).items() if v is not None))
    say = progress or (lambda msg, frac=None: None)
    log = []

    say(u"AI 연결 확인 중...")
    try:
        check_ai(s, log)
    except AIError:
        save_failed_log(s, log)
        raise
    say(u"원본 diff 추출 중...")
    A = extract(src["repo"], src["plan"], src.get("selected"), s)
    say(u"횡전개 diff 추출 중...")
    B = extract(dst["repo"], dst["plan"], dst.get("selected"), s)
    na = Normalizer(s, "source", src["candidate"].get("id"))
    nb = Normalizer(s, "target", dst["candidate"].get("id"))

    excl = []

    def keep(files, side):
        out = []
        for f in files:
            pat = excluded(f["path"], s.get("exclude") or [])
            if pat:
                excl.append({"side": side, "path": f["path"], "pattern": pat})
            else:
                out.append(f)
        return out
    fa, fb = keep(A["files"], "source"), keep(B["files"], "target")

    # AI 에 보낼 묶음 만들기: 어떤 원본/횡전개 파일·hunk 끼리 비교할지 짝짓는다 (판정은 하지 않음)
    say(u"비교할 파일 / hunk 짝짓는 중...")
    pairs = []
    for i, j, basis in match_files(fa, fb, na, nb, s):
        sf, tf = (fa[i] if i is not None else None), (fb[j] if j is not None else None)
        items, _ = match_hunks(sf, tf, na, nb, s)
        if not items:                                    # 바이너리, 이름/권한만 바뀐 파일도 AI 가 판정
            binary = (sf and sf["binary"]) or (tf and tf["binary"])
            items = [{"id": "F1", "type": "pair" if sf and tf else ("source" if sf else "target"),
                      "s": None, "t": None, "score": 0.0, "rule": u"-", "ai": None, "reason": u"",
                      "note": u"바이너리 파일 - 내용 비교 불가" if binary else u"내용 변경 없음 (이름/권한 변경 등)"}]
        pairs.append({"source": sf, "target": tf, "basis": basis, "items": items,
                      "ai": {"status": "pending", "summary": u"", "calls": 0}})
    _cross_file(pairs, na, nb, s)

    def side(c, x):
        sel = set(c["selected"]) if c.get("selected") is not None else None
        return {"repo": c["repo"], "label": c["candidate"]["label"], "status": c["candidate"]["status"],
                "id": c["candidate"].get("id"), "pr": c["candidate"].get("pr"),
                "method": x["method"], "segments": x["segments"],
                "warnings": c["plan"]["warnings"] + x["warnings"],
                "commits": [dict((k, e[k]) for k in ("sha", "author", "date", "subject", "has_id"))
                            for e in c["plan"]["commits"] if sel is None or e["sha"] in sel],
                "files": len(x["files"])}
    result = {"version": 3, "at": datetime.datetime.now().replace(microsecond=0).isoformat(" "),
              "source": side(src, A), "target": side(dst, B),
              "options": dict((k, s.get(k)) for k in ("ignore_id", "exclude", "extra",
                                                       "hunk_match_threshold", "identical_threshold")),
              "excluded": excl, "pairs": pairs}

    try:
        for n, p in enumerate(pairs):
            if cancel is not None and cancel.is_set():
                raise UserError(u"사용자가 중지했습니다. 결과는 저장하지 않았습니다.")
            say(u"AI 검증 중 (%d/%d) %s" % (n + 1, len(pairs), pair_name(p)), float(n) / max(1, len(pairs)))
            p["ai"] = ai_review(result, n, s.get("extra", u""), s, cancel, log)
    except UserError:
        save_failed_log(s, log)
        raise

    finalize(result)
    folder = new_run_folder(result, s)
    _write(os.path.join(folder, "source.diff"), A["patch"])
    _write(os.path.join(folder, "target.diff"), B["patch"])
    write_ai_log(folder, log)
    save_result(result)
    say(u"완료", 1.0)
    return result


# =============================================================================
# 7. AI 검증
# =============================================================================

def _hunk_block(f, idx, limit):
    if f is None or idx is None:
        return u"(내용 없음)"
    h = f["hunks"][idx]
    lines = [h["header"]] + h["lines"]
    text = u"\n".join(lines)
    if len(text) > limit:
        keep, size = [], 0
        for l in lines:
            if size + len(l) + 1 > limit:
                break
            keep.append(l)
            size += len(l) + 1
        text = u"\n".join(keep) + u"\n... (프롬프트 크기 제한으로 %d줄 생략)" % (len(lines) - len(keep))
    return text


def build_prompts(result, k, extra, s):
    """파일 하나의 hunk 들을 하나의 프롬프트로 묶는다. 크기 상한을 넘으면 항목 단위로 나눈다 -> [(프롬프트, [항목 id])]"""
    p = result["pairs"][k]
    sf, tf = p["source"], p["target"]
    src, dst = result["source"], result["target"]
    head = [u"## 파일",
            u"- 원본: %s" % (u"%s [%s]" % (sf["path"], sf["status"]) if sf else u"(없음 - 원본에는 이 파일 변경이 없음)"),
            u"- 횡전개: %s" % (u"%s [%s]" % (tf["path"], tf["status"]) if tf else u"(없음 - 횡전개에서 이 파일을 찾지 못함)"),
            u"- 파일 매칭 근거: %s" % p["basis"]]
    if result["options"].get("ignore_id") and src.get("id") and dst.get("id"):
        head.append(u"- 건 ID: 원본 '%s' ↔ 횡전개 '%s' (이 문자열 차이는 환경 차이로 본다)" % (src["id"], dst["id"]))
    head.append(u"- 원본 레포: %s (%s) / 횡전개 레포: %s (%s)" % (
        os.path.basename(src["repo"]), src["label"], os.path.basename(dst["repo"]), dst["label"]))
    head = u"\n".join(head) + u"\n\n## 항목\n"
    tail = (u"\n## 추가 요청\n" + extra.strip() + u"\n") if extra and extra.strip() else u""
    budget = max(4000, int(s.get("max_prompt_chars", 30000)) - len(SYSTEM_PROMPT) - len(head) - len(tail))
    per = budget // 2 - 300

    blocks = []
    for it in p["items"]:
        desc = {"pair": u"매칭: 유사도 %.2f" % it["score"],
                "source": u"원본에만 있음 - 횡전개 같은 파일에서 대응 hunk 를 찾지 못함",
                "target": u"횡전개에만 있음 - 원본에서 대응 hunk 를 찾지 못함"}[it["type"]]
        if it["note"]:
            desc += u" / " + it["note"]
        body = u"### %s (%s)\n" % (it["id"], desc)
        if it["type"] in ("pair", "source"):
            body += u"[원본 hunk]\n```diff\n%s\n```\n" % _hunk_block(sf, it["s"], per)
        if it["type"] in ("pair", "target"):
            body += u"[횡전개 hunk]\n```diff\n%s\n```\n" % _hunk_block(tf, it["t"], per)
        blocks.append((it["id"], body))

    chunks, cur, size = [], [], 0
    for bid, body in blocks:
        if cur and size + len(body) > budget:
            chunks.append(cur)
            cur, size = [], 0
        cur.append((bid, body))
        size += len(body)
    if cur:
        chunks.append(cur)
    out = []
    for n, chunk in enumerate(chunks):
        part = u"" if len(chunks) == 1 else u"(전체 %d개 묶음 중 %d번째. 이 묶음의 항목만 판정)\n\n" % (len(chunks), n + 1)
        out.append((part + head + u"\n".join(b for _, b in chunk) + tail, [bid for bid, _ in chunk]))
    return out


def ask_ai(system, user, meta, s, cancel=None, log=None, check=None):
    """call_llm + 타임아웃 + 재시도 + 호출 이력 로그.
    check(answer) 가 오류 문구를 돌려주면(응답 형식 오류 등) 실패로 보고 재시도한다. 끝내 실패하면 AIError."""
    retries, timeout = int(s.get("ai_retries", 2)), float(s.get("ai_timeout_sec", 180))
    last = u""
    for attempt in range(1, retries + 2):
        box = {}

        def run():
            try:
                box["answer"] = call_llm(system, user)
            except NotImplementedError as e:             # 설정 문제 (재시도 의미 없음)
                box["error"], box["fatal"] = u"%s" % e, True
            except Exception as e:                       # 사용자 구현의 어떤 예외든 실패로 처리
                box["error"] = u"%s: %s" % (type(e).__name__, e)

        t0 = time.time()
        th = threading.Thread(target=run, daemon=True)
        th.start()
        th.join(timeout)
        answer = box.get("answer")
        if th.is_alive():
            box["error"], answer = u"시간 초과 (%d초)" % timeout, None
        elif answer is not None and not isinstance(answer, str):
            box["error"], answer = u"call_llm() 이 문자열이 아닌 값을 돌려줌", None
        elif answer is not None and check is not None:
            bad = check(answer)
            if bad:
                box["error"] = bad
        ok = answer is not None and not box.get("error")
        last = box.get("error", u"")
        rec = dict(meta, at=datetime.datetime.now().isoformat(" ", "seconds"), attempt=attempt, ok=ok, error=last,
                   seconds=round(time.time() - t0, 2), prompt_chars=len(system) + len(user),
                   system=system, user=user, response=answer)
        if log is not None:
            log.append(rec)
        log_ai_history(s, rec)
        if ok:
            return answer
        if box.get("fatal") or (cancel is not None and cancel.is_set()):
            break
        if attempt <= retries:
            time.sleep(float(s.get("ai_retry_wait_sec", 5)) * attempt)
    raise AIError(last or u"알 수 없는 오류")


def check_ai(s=None, log=None):
    """AI 연결 확인 (짧은 요청 하나). 안 되면 AIError."""
    s = s or load_settings()
    ask_ai(u"연결 확인용 요청입니다.", u"OK 라고만 답하세요.", {"file": u"(연결 확인)", "part": "-", "items": []},
           dict(s, ai_retries=0), None, log)
    return True


VERDICTS = [u"누락", u"변경", u"추가", u"정상"]


def parse_ai(text):
    """AI 응답 -> {"items": {id: (verdict, reason)}, "summary": str}. JSON 이 아니면 None."""
    t = text.strip()
    a, b = t.find("{"), t.rfind("}")
    if a < 0 or b <= a:
        return None
    try:
        d = json.loads(t[a:b + 1])
    except ValueError:
        return None
    if not isinstance(d, dict):
        return None
    items = {}
    for it in d.get("items") or []:
        if not isinstance(it, dict) or not it.get("id"):
            continue
        v = next((x for x in VERDICTS if x in u"%s" % it.get("verdict", "")), None)
        if v:
            items[u"%s" % it["id"]] = (v, u"%s" % it.get("reason", ""))
    return {"items": items, "summary": u"%s" % d.get("summary", "")}


def ai_review(result, k, extra, s, cancel=None, log=None):
    """파일 하나 AI 검증 -> pair["ai"] 에 넣을 dict. 항목 판정은 result 의 항목에 기록한다.
    실패하면 AIError (result 는 바꾸지 않는다)."""
    p = result["pairs"][k]
    prompts = build_prompts(result, k, extra, s)
    verdicts, summaries, answers = {}, [], []
    for n, (user, ids) in enumerate(prompts):
        if cancel is not None and cancel.is_set():
            raise UserError(u"사용자가 중지했습니다.")

        def check(answer, ids=ids):
            parsed = parse_ai(answer)
            if parsed is None:
                return u"AI 응답이 JSON 형식이 아님: %s" % answer.strip()[:200]
            missing = [i for i in ids if i not in parsed["items"]]
            if missing:
                return u"AI 응답에 판정이 빠진 항목: %s" % ", ".join(missing)
            return None
        meta = {"file": pair_name(p), "part": "%d/%d" % (n + 1, len(prompts)), "items": ids}
        try:
            answer = ask_ai(SYSTEM_PROMPT, user, meta, s, cancel, log, check)
        except AIError as e:
            raise AIError(u"%s (파일: %s)" % (e, pair_name(p)))
        parsed = parse_ai(answer)
        answers.append(answer)
        verdicts.update(parsed["items"])
        if parsed["summary"]:
            summaries.append(parsed["summary"])
    for it in p["items"]:
        it["ai"], it["reason"] = verdicts[it["id"]]
    return {"status": "done", "summary": u"\n\n".join(summaries), "calls": len(prompts), "extra": extra or u"",
            "prompts": [u for u, _ in prompts], "answers": answers,
            "at": datetime.datetime.now().replace(microsecond=0).isoformat(" ")}


def review_again(result, k, extra, s=None, cancel=None):
    """파일 하나만 AI 다시 검증. 실패하면 AIError 이고 기존 결과는 그대로 둔다."""
    s = s or load_settings()
    work = json.loads(json.dumps(result))
    log = []
    try:
        work["pairs"][k]["ai"] = ai_review(work, k, extra, s, cancel, log)
    except UserError:
        save_failed_log(s, log)
        raise
    finalize(work)
    write_ai_log(result["folder"], log, append=True)
    result.clear()
    result.update(work)
    save_result(result)
    return result


# =============================================================================
# 8. 저장 / 보고서
#    <output_dir>/<실행ID>/result.json    전체 결과 (화면의 '이전 결과' 로 다시 열 수 있음)
#                         report.html    보고서 (브라우저로 열람/공유)
#                         source.diff    원본 누적 diff
#                         target.diff    횡전개 누적 diff
#                         ai_calls.jsonl AI 호출 이력 (프롬프트/응답/오류/소요시간, 재시도 포함)
#    <output_dir>/ai_history.log         전체 AI 호출 이력 요약 (한 줄에 한 번)
# =============================================================================

_lock = threading.RLock()


def _write(path, text):
    folder = os.path.dirname(path)
    if folder and not os.path.isdir(folder):
        os.makedirs(folder)
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8", newline="\n") as fp:
        fp.write(text)
    os.replace(tmp, path)


def _safe(name, n=30):
    return re.sub(r"[^\w\-]+", "_", name or "")[:n].strip("_") or "x"


def new_run_folder(result, s):
    name = "%s_%s_vs_%s" % (datetime.datetime.now().strftime("%Y%m%d_%H%M%S"),
                            _safe(result["source"]["id"] or os.path.basename(result["source"]["repo"])),
                            _safe(result["target"]["id"] or os.path.basename(result["target"]["repo"])))
    folder = os.path.join(s["output_dir"], name)
    n = 1
    while os.path.exists(folder):
        n += 1
        folder = os.path.join(s["output_dir"], "%s_%d" % (name, n))
    os.makedirs(folder)
    result["folder"] = folder
    return folder


def save_result(result):
    with _lock:
        _write(os.path.join(result["folder"], "result.json"), json.dumps(result, ensure_ascii=False))
        _write(os.path.join(result["folder"], "report.html"), render_report(result))


def load_result(folder):
    path = os.path.join(folder, "result.json")
    try:
        with io.open(path, encoding="utf-8") as fp:
            r = json.load(fp)
    except (OSError, ValueError):
        raise UserError(u"결과 파일을 읽을 수 없습니다: %s" % path)
    if r.get("version") != 3:
        raise UserError(u"이전 버전 결과 파일이라 열 수 없습니다: %s" % path)
    r["folder"] = folder
    return r


def list_runs(limit=100):
    out = load_settings()["output_dir"]
    if not os.path.isdir(out):
        return []
    names = [n for n in os.listdir(out) if not n.startswith("_") and os.path.isfile(os.path.join(out, n, "result.json"))]
    return [os.path.join(out, n) for n in sorted(names, reverse=True)[:limit]]


def log_ai_history(s, rec):
    """<output_dir>/ai_history.log 에 한 줄 (성공/실패 모두)."""
    with _lock:
        try:
            out = s["output_dir"]
            if not os.path.isdir(out):
                os.makedirs(out)
            with io.open(os.path.join(out, "ai_history.log"), "a", encoding="utf-8") as fp:
                fp.write(u"%s\t%s\t%s\ttry=%s\t%ss\t%d자\t%s\n" % (
                    rec["at"], rec.get("file"), rec.get("part"), rec.get("attempt"), rec.get("seconds"),
                    rec.get("prompt_chars", 0), u"OK" if rec.get("ok") else u"FAIL " + (rec.get("error") or u"")))
        except OSError:
            pass


def write_ai_log(folder, log, append=False):
    with io.open(os.path.join(folder, "ai_calls.jsonl"), "a" if append else "w", encoding="utf-8") as fp:
        for rec in log:
            fp.write(json.dumps(rec, ensure_ascii=False) + u"\n")


def save_failed_log(s, log):
    """AI 실패로 중단된 실행의 호출 기록 -> <output_dir>/_ai_failed/<시각>.jsonl (원인 확인용)."""
    if not log:
        return
    try:
        folder = os.path.join(s["output_dir"], "_ai_failed")
        if not os.path.isdir(folder):
            os.makedirs(folder)
        with io.open(os.path.join(folder, datetime.datetime.now().strftime("%Y%m%d_%H%M%S") + ".jsonl"),
                     "w", encoding="utf-8") as fp:
            for rec in log:
                fp.write(json.dumps(rec, ensure_ascii=False) + u"\n")
    except OSError:
        pass


VERDICT_COLOR = {u"누락": "#d32f2f", u"변경": "#e65100", u"추가": "#1565c0", u"정상": "#2e7d32"}


def match_text(it):
    """항목의 매칭 정보 (판정이 아니라 어떤 hunk 끼리 짝지었는지)."""
    return {"pair": u"유사도 %.2f" % it["score"], "source": u"원본에만", "target": u"횡전개에만"}[it["type"]] \
        if it["rule"] != u"-" else u"-"


def render_report(r):
    e = lambda x: html.escape(u"%s" % (x if x is not None else u""))
    sm = r["summary"]

    def chip(v, text=None, big=False):
        return u'<b class="v%s" style="background:%s">%s</b>' % (
            " big" if big else "", VERDICT_COLOR.get(v, "#777"), e(text or v))
    out = [u"""<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8"><title>횡전개 리뷰 보고서</title><style>
body{font-family:'Malgun Gothic',sans-serif;margin:24px auto;max-width:1200px;color:#222;line-height:1.5;padding:0 16px}
h1{font-size:22px}h2{font-size:16px;border-bottom:2px solid #ddd;padding-bottom:4px;margin-top:28px}
table{border-collapse:collapse;width:100%}td,th{border:1px solid #ddd;padding:4px 8px;text-align:left;vertical-align:top;font-size:13px}
th{background:#f3f3f3;white-space:nowrap}.v{color:#fff;padding:1px 8px;border-radius:9px;font-size:12px;white-space:nowrap}
.big{font-size:18px;padding:4px 14px}.warn{background:#fff4e0;border-left:4px solid #f0a020;padding:6px 10px;margin:4px 0;font-size:13px}
.noai{color:#d32f2f;font-weight:bold}pre{background:#f7f7f7;padding:6px;overflow:auto;font-size:12px;margin:2px 0}
.add{background:#dcfce0}.del{background:#ffe1e1}.sum{white-space:pre-wrap;background:#f5f8ff;padding:8px 12px;border-radius:6px}
details{margin:4px 0}summary{cursor:pointer;color:#555}</style></head><body>"""]
    out.append(u"<h1>횡전개 코드리뷰 보고서</h1><p>%s</p>" % e(r["at"]))
    out.append(u"<p>%s &nbsp; 파일 %d개 &nbsp; 항목: %s</p>" % (
        chip(sm["worst"], sm["overall"], True), sm["files"],
        u" · ".join(u"%s %d" % (k, v) for k, v in sm["items"].items() if v) or u"-"))
    out.append(u"<table><tr><th></th><th>원본</th><th>횡전개</th></tr>")
    for key, title in (("label", u"건"), ("status", u"상태"), ("method", u"추출 방식"), ("repo", u"레포"),
                       ("files", u"변경 파일 수")):
        out.append(u"<tr><th>%s</th><td>%s</td><td>%s</td></tr>" % (title, e(r["source"][key]), e(r["target"][key])))
    out.append(u"<tr><th>커밋</th>" + u"".join(
        u"<td>%s</td>" % u"<br>".join(u"%s %s (%s)%s" % (e(c["sha"][:10]), e(c["subject"]), e(c["author"]),
                                                        u"" if c["has_id"] else u" ⚠ID없음")
                                     for c in r[side]["commits"][:60]) for side in ("source", "target")) + u"</tr>")
    out.append(u"</table>")
    for side, title in (("source", u"원본"), ("target", u"횡전개")):
        for w in r[side]["warnings"]:
            out.append(u'<div class="warn">%s: %s</div>' % (title, e(w)))
    if r["excluded"]:
        out.append(u'<div class="warn">제외된 파일 %d개: %s</div>' % (
            len(r["excluded"]), e(u", ".join(x["path"] for x in r["excluded"][:30]))))
    out.append(u"<h2>파일별 판정</h2><table><tr><th>판정</th><th>파일</th><th>매칭 근거</th></tr>")
    for p in r["pairs"]:
        out.append(u"<tr><td>%s</td><td>%s</td><td>%s</td></tr>" % (chip(p["final"]), e(pair_name(p)), e(p["basis"])))
    out.append(u"</table>")
    for p in r["pairs"]:
        out.append(u"<h2>%s %s</h2><p>원본: %s<br>횡전개: %s<br>근거: %s</p>" % (
            chip(p["final"]), e(pair_name(p)), e(p["source"]["path"] if p["source"] else u"-"),
            e(p["target"]["path"] if p["target"] else u"-"), e(p["basis"])))
        if p["ai"]["summary"]:
            out.append(u'<div class="sum">%s</div>' % e(p["ai"]["summary"]))
        out.append(u"<table><tr><th>항목</th><th>판정 (AI)</th><th>매칭</th><th>근거 (AI)</th></tr>")
        for it in p["items"]:
            out.append(u"<tr><td>%s</td><td>%s</td><td>%s</td><td>%s%s</td></tr>" % (
                e(it["id"]), chip(it["final"]), e(match_text(it)), e(it["reason"]),
                (u"<br>" + e(it["note"])) if it["note"] else u""))
        out.append(u"</table>")
        for it in p["items"]:
            blocks = []
            for f, idx, t in ((p["source"], it["s"], u"원본"), (p["target"], it["t"], u"횡전개")):
                if f is not None and idx is not None:
                    h = f["hunks"][idx]
                    rows = u"\n".join(u'<span class="%s">%s</span>' % (
                        "add" if l[:1] == "+" else "del" if l[:1] == "-" else "", e(l)) for l in h["lines"])
                    blocks.append(u"<b>%s</b><pre>%s\n%s</pre>" % (t, e(h["header"]), rows))
            if blocks:
                out.append(u"<details><summary>%s diff 보기</summary>%s</details>" % (e(it["id"]), u"".join(blocks)))
    out.append(u"</body></html>")
    return u"\n".join(out)


# =============================================================================
# 9. diff 화면용 정렬 (원본/횡전개 hunk 를 줄 단위로 나란히)
# =============================================================================

def _numbered(h):
    if h is None:
        return []
    out, old, new = [], h["old_start"], h["new_start"]
    for l in h["lines"]:
        p, text = l[:1], l[1:]
        if p == "\\":
            continue
        if p == "-":
            out.append([old, p, text])
            old += 1
        elif p == "+":
            out.append([new, p, text])
            new += 1
        else:
            out.append([new, " ", text])
            old += 1
            new += 1
    return out


def _char_diff(a, b):
    """a 기준으로 b 와 다른 글자 구간 -> [[조각, 다름 여부]]"""
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if i2 > i1:
            out.append([a[i1:i2], op != "equal"])
    return out or [[a, False]]


def diff_view(result, k):
    """파일 하나의 항목별 나란히 보기 데이터.
    -> [{"id", "final", "rule", "score", "sh", "th", "rows": [{"l": [번호, 기호, 글자] | None, "r": ..., "lm", "rm", "lx", "rx"}]}]
       lm/rm: 상대편에 없는 변경(노랑), lx/rx: 달라진 글자 구간(주황)"""
    p = result["pairs"][k]
    s = dict(load_settings(), **dict((a, b) for a, b in result["options"].items() if b is not None))
    na = Normalizer(s, "source", result["source"].get("id"))
    nb = Normalizer(s, "target", result["target"].get("id"))
    out = []
    for it in p["items"]:
        sh = p["source"]["hunks"][it["s"]] if (p["source"] and it["s"] is not None) else None
        th = p["target"]["hunks"][it["t"]] if (p["target"] and it["t"] is not None) else None
        a, b = _numbered(sh), _numbered(th)
        ka = [x[1] + na.line(x[2]) for x in a]
        kb = [x[1] + nb.line(x[2]) for x in b]
        rows = []
        for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ka, kb, autojunk=False).get_opcodes():
            if op == "equal":
                rows += [(a[i1 + n], b[j1 + n], "eq") for n in range(i2 - i1)]
            elif op == "replace":
                rows += [(a[i1 + n] if i1 + n < i2 else None, b[j1 + n] if j1 + n < j2 else None, "rep")
                         for n in range(max(i2 - i1, j2 - j1))]
            elif op == "delete":
                rows += [(a[n], None, "del") for n in range(i1, i2)]
            else:
                rows += [(None, b[n], "ins") for n in range(j1, j2)]
        view = []
        for l, r, kind in rows:
            row = {"l": l, "r": r}
            for me, other, key in ((l, r, "l"), (r, l, "r")):
                if me is None:
                    continue
                row[key + "m"] = me[1] in "+-" and (kind != "eq" and (other is None or other[1] != me[1]))
                if kind == "rep" and other is not None and me[1] in "+-" and other[1] == me[1]:
                    row[key + "x"] = _char_diff(me[2], other[2])
            view.append(row)
        out.append({"id": it["id"], "final": it["final"], "match": match_text(it), "score": it["score"],
                    "type": it["type"], "sh": sh["header"] if sh else None, "th": th["header"] if th else None,
                    "rows": view})
    return out


# =============================================================================
# 10. 프로그램 창
#     이 PC 안에서만(127.0.0.1) 동작하는 작은 서버를 띄우고, 화면(ui.html)을 Edge/Chrome 의
#     '앱 모드' 창(주소창 없는 독립 창)으로 연다. 창을 닫으면 프로그램도 끝난다.
#     화면 -> 서버 호출: POST /api/<이름> (JSON). 실행할 때마다 바뀌는 토큰이 있어야 응답한다.
# =============================================================================

import secrets  # noqa: E402
import uuid  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402

TOKEN = secrets.token_urlsafe(24)
_jobs = {}
_results = {}
_last_ping = [0.0]


def _repo(path):
    path = os.path.normpath((path or u"").strip())
    if not path or not os.path.exists(os.path.join(path, ".git")):
        raise UserError(u"git 레포 폴더가 아닙니다: %s" % path)
    return path


def _merged(opts):
    s = load_settings()
    s.update(dict((k, v) for k, v in (opts or {}).items() if v is not None))
    return s


def _result(folder):
    r = _results.get(folder)
    if r is None:
        r = _results[folder] = load_result(folder)
    return r


def _run_job(fn):
    """오래 걸리는 작업(비교/AI)은 백그라운드로 돌리고 화면은 /api/job 으로 진행 상황을 본다."""
    jid = uuid.uuid4().hex
    job = _jobs[jid] = {"msg": u"시작...", "frac": 0.0, "done": False, "error": None, "error_kind": None,
                        "result": None, "cancel": threading.Event()}

    def progress(msg, frac=None):
        job["msg"] = msg
        if frac is not None:
            job["frac"] = frac

    def run():
        try:
            job["result"] = fn(progress, job["cancel"])
        except AIError as e:
            job["error"], job["error_kind"] = u"%s" % e, "ai"
        except UserError as e:
            job["error"] = u"%s" % e
        except Exception as e:                       # noqa - 화면에 그대로 보여준다
            job["error"] = u"%s: %s" % (type(e).__name__, e)
        job["done"] = True
    threading.Thread(target=run, daemon=True).start()
    return {"job": jid}


def api_init(req):
    s = load_settings()
    repos = find_repos(s["repo_roots"])
    state = load_state()
    extra = [p for p in state.get("extra_repos", []) if os.path.exists(os.path.join(p, ".git"))]
    return {"repos": list(dict.fromkeys(extra + repos)), "state": state,
            "defaults": {"ignore_id": s["ignore_id"], "exclude": s["exclude"]},
            "runs": [os.path.basename(p) for p in list_runs(30)], "output_dir": s["output_dir"],
            "settings_file": SETTINGS_FILE}


def api_search(req):
    return search(_repo(req.get("repo")), req.get("query"), _merged(req.get("options")))


def api_plan(req):
    return plan_case(_repo(req.get("repo")), req["candidate"], _merged(req.get("options")))


def api_preview(req):
    x = extract(_repo(req.get("repo")), req["plan"], req.get("selected"), _merged(req.get("options")))
    return {"method": x["method"], "patch": x["patch"]}


def api_compare(req):
    for side in ("source", "target"):
        req[side]["repo"] = _repo(req[side].get("repo"))

    def fn(progress, cancel):
        r = compare(req["source"], req["target"], req.get("options"), progress, cancel)
        _results[r["folder"]] = r
        return {"run": os.path.basename(r["folder"])}
    return _run_job(fn)


def api_review(req):
    r = _result(_run_path(req.get("run")))
    k = int(req.get("index", -1))
    if not 0 <= k < len(r["pairs"]):
        raise UserError(u"잘못된 파일 번호입니다.")
    extra = u"\n".join(x for x in ((r["options"].get("extra") or u"").strip(), (req.get("extra") or u"").strip()) if x)

    def fn(progress, cancel):
        progress(u"AI 다시 검증 중... %s" % pair_name(r["pairs"][k]))
        review_again(r, k, extra, _merged(r["options"]), cancel)
        return {"run": os.path.basename(r["folder"])}
    return _run_job(fn)


def api_ai_test(req):
    def fn(progress, cancel):
        check_ai()
        return {"ok": True}
    return _run_job(fn)


def api_job(req):
    job = _jobs.get(req.get("job"))
    if job is None:
        raise UserError(u"작업을 찾을 수 없습니다.")
    out = dict((k, job[k]) for k in ("msg", "frac", "done", "error", "error_kind", "result"))
    if job["done"]:
        _jobs.pop(req.get("job"), None)
    return out


def api_cancel(req):
    job = _jobs.get(req.get("job"))
    if job:
        job["cancel"].set()
    return {}


def _run_path(name):
    if not re.match(r"^[\w\-]+$", name or ""):
        raise UserError(u"잘못된 결과 이름입니다.")
    return os.path.join(load_settings()["output_dir"], name)


def api_result(req):
    path = _run_path(req.get("run"))
    _results.pop(path, None) if req.get("reload") else None
    r = _result(path)
    return dict((k, v) for k, v in r.items() if k != "pairs") if req.get("light") else r


def api_diffview(req):
    return {"items": diff_view(_result(_run_path(req.get("run"))), int(req.get("index", 0)))}


def api_prompts(req):
    r = _result(_run_path(req.get("run")))
    k = int(req.get("index", 0))
    ai = r["pairs"][k]["ai"]
    return {"system": SYSTEM_PROMPT, "prompts": ai.get("prompts") or [], "answers": ai.get("answers") or [],
            "sent": True}


def api_state(req):
    state = load_state()
    state.update(req.get("state") or {})
    save_state(state)
    return {}


def api_open(req):
    what = req.get("what")
    if what == "settings":
        load_settings()
        path = SETTINGS_FILE
    elif what == "report":
        path = os.path.join(_run_path(req.get("run")), "report.html")
    elif what == "run":
        path = _run_path(req.get("run"))
    else:
        path = load_settings()["output_dir"]
        if not os.path.isdir(path):
            os.makedirs(path)
    open_path(path)
    return {}


def api_pick_folder(req):
    """폴더 선택 창 (별도 프로세스의 tkinter 창). 고른 경로를 돌려준다."""
    out = os.path.join(tempfile.mkdtemp(prefix="crossreview-"), "pick.txt")
    cmd = [sys.executable] + ([] if getattr(sys, "frozen", False) else [os.path.abspath(__file__)])
    try:
        subprocess.run(cmd + ["--pick-folder", out, req.get("initial") or u""], timeout=600)
        with io.open(out, encoding="utf-8") as fp:
            path = fp.read().strip()
    except (OSError, subprocess.TimeoutExpired):
        path = u""
    finally:
        shutil.rmtree(os.path.dirname(out), ignore_errors=True)
    if path:
        state = load_state()
        extra = state.setdefault("extra_repos", [])
        path = os.path.normpath(path)
        if path not in extra:
            extra.insert(0, path)
        save_state(state)
    return {"path": path}


def api_ping(req):
    _last_ping[0] = time.time()
    return {}


API = {"init": api_init, "search": api_search, "plan": api_plan, "preview": api_preview,
       "compare": api_compare, "review": api_review, "job": api_job, "cancel": api_cancel,
       "result": api_result, "diffview": api_diffview, "prompts": api_prompts, "state": api_state,
       "open": api_open, "pick_folder": api_pick_folder, "ping": api_ping, "ai_test": api_ai_test}


def open_path(path):
    if os.name == "nt":
        os.startfile(path)                               # noqa
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", path],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def read_ui():
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    with io.open(os.path.join(base, "ui.html"), encoding="utf-8") as fp:
        return fp.read()


class Handler(BaseHTTPRequestHandler):
    server_version = "crossreview"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self):
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return host in ("127.0.0.1", "localhost")

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if not self._host_ok() or path != "/" or query != "t=" + TOKEN:
            return self._send(403, b"forbidden", "text/plain")
        try:
            page = read_ui().replace("__TOKEN__", TOKEN)
        except OSError:
            return self._send(500, u"ui.html 을 찾을 수 없습니다.".encode("utf-8"), "text/plain; charset=utf-8")
        self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")

    def do_POST(self):
        if not self._host_ok() or self.headers.get("X-Token") != TOKEN:
            return self._send(403, b"forbidden", "text/plain")
        fn = API.get(self.path[len("/api/"):]) if self.path.startswith("/api/") else None
        if fn is None:
            return self._send(404, b"not found", "text/plain")
        try:
            length = int(self.headers.get("Content-Length") or 0)
            res = fn(json.loads(self.rfile.read(length).decode("utf-8") or "{}"))
        except UserError as e:
            res = {"error": u"%s" % e}
        except Exception as e:                           # noqa
            res = {"error": u"%s: %s" % (type(e).__name__, e)}
        self._send(200, json.dumps(res, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")


def find_browser():
    """앱 모드 창을 띄울 브라우저 (Edge 우선, 없으면 Chrome)."""
    cands = []
    for env in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        root = os.environ.get(env)
        if root:
            cands += [os.path.join(root, "Microsoft", "Edge", "Application", "msedge.exe"),
                      os.path.join(root, "Google", "Chrome", "Application", "chrome.exe")]
    cands += ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
              "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
    for name in ("msedge", "microsoft-edge", "google-chrome", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            cands.append(found)
    return next((c for c in cands if os.path.isfile(c)), None)


def run_app():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)          # 빈 포트 자동 선택, 이 PC 에서만 접속 가능
    url = "http://127.0.0.1:%d/?t=%s" % (server.server_address[1], TOKEN)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    browser, proc = find_browser(), None
    if browser:
        profile = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), ".crossreview", "window")
        try:
            proc = subprocess.Popen([browser, "--app=" + url, "--user-data-dir=" + profile,
                                     "--window-size=1440,920", "--no-first-run", "--no-default-browser-check",
                                     "--disable-extensions", "--disable-sync", "--disable-features=Translate"])
        except OSError:
            proc = None
    if proc is None:
        import webbrowser
        webbrowser.open(url)

    # 창이 닫히면 종료: 브라우저 프로세스가 끝나거나, 화면의 신호(ping)가 끊기면
    started = time.time()
    while True:
        time.sleep(1)
        if any(not j["done"] for j in _jobs.values()):
            continue
        if proc is not None and proc.poll() is not None:
            if time.time() - started > 5:
                break
            proc = None                                  # 이미 떠 있던 브라우저에 넘겨짐 -> 신호로 판단
        if proc is None:
            last = _last_ping[0]
            if (last and time.time() - last > 90) or (not last and time.time() - started > 180):
                break
    server.shutdown()
    return 0


def pick_folder(out, initial):
    import tkinter
    from tkinter import filedialog
    root = tkinter.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    path = filedialog.askdirectory(parent=root, title=u"git 레포 폴더 선택", initialdir=initial or None)
    root.destroy()
    with io.open(out, "w", encoding="utf-8") as fp:
        fp.write(path or u"")
    return 0


# =============================================================================
# 11. 빌드 / 실행
# =============================================================================

def build():
    """실행 파일 빌드 -> dist/crossreview.exe (콘솔 창 없는 단일 exe). 빌드하는 PC 에만 PyInstaller 필요."""
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        import PyInstaller.__main__ as pyinstaller
    except ImportError:
        print(u"PyInstaller 가 없습니다. 빌드하는 PC 에서: pip install pyinstaller")
        return 1
    pyinstaller.run([os.path.join(here, "crossreview.py"), "--onefile", "--windowed", "--name", "crossreview",
                     "--add-data", os.path.join(here, "ui.html") + os.pathsep + ".",
                     "--hidden-import", "tkinter", "--hidden-import", "tkinter.filedialog",
                     "--distpath", os.path.join(here, "dist"),
                     "--workpath", os.path.join(here, "build"),
                     "--specpath", os.path.join(here, "build"),
                     "--noconfirm", "--clean"])
    print(u"완료: %s" % os.path.join(here, "dist", "crossreview" + (".exe" if os.name == "nt" else "")))
    return 0


def main():
    args = sys.argv[1:]
    if args == ["build"]:
        return build()
    if args[:1] == ["--pick-folder"]:
        return pick_folder(args[1], args[2] if len(args) > 2 else u"")
    return run_app()


if __name__ == "__main__":
    sys.exit(main())
