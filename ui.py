# -*- coding: utf-8 -*-
"""
crossreview 화면 (tkinter - 파이썬 표준 라이브러리). 로직은 전부 crossreview.py 에 있다.

    python ui.py                  실행
    python crossreview.py build   dist/crossreview.exe 빌드

화면 구성
    위    ① 원본 건 / ② 횡전개 건 검색 -> 후보 선택 -> [비교 시작]
          (상세 설정, 커밋 단위 선택(고급)은 접혀 있고 안 열어도 된다)
    아래  왼쪽: 전체 판정 + 파일 목록 / 오른쪽 위: 리뷰 결과(메인) / 오른쪽 아래: 원본 ↔ 횡전개 diff
"""

import difflib
import os
import queue
import re
import subprocess
import sys
import threading
import tkinter as tk
import webbrowser
from tkinter import filedialog, font as tkfont, messagebox, ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crossreview as cr  # noqa: E402

# 판정별 색 (진한 색: 배지 / 연한 색: 목록 줄 배경)
STRONG = cr.VERDICT_COLOR
LIGHT = {u"누락": "#ffd9d9", u"변경": "#ffe2c6", u"확인 필요": "#fff1bf", u"추가": "#dce9ff", u"정상": "#e0f4e0"}
C = {"add": "#e3f9e7", "del": "#ffe7e5", "only": "#ffe873", "chg": "#ff9e4a", "pad": "#f1f1f1",
     "hdr": "#e9eef6", "gut": "#9a9a9a", "warn": "#b15c00", "muted": "#666666", "accent": "#1f5fbf"}


def open_path(path):
    """파일/폴더를 OS 기본 프로그램으로 연다."""
    try:
        if os.name == "nt":
            os.startfile(path)                            # noqa
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except OSError as e:
        messagebox.showerror(u"열기 실패", u"%s\n%s" % (path, e))


def pick_font(candidates, fallback):
    families = set(tkfont.families())
    return next((f for f in candidates if f in families), fallback)


# =============================================================================
# 마크다운(간단) -> Text 위젯
# =============================================================================

def render_markdown(text_widget, md):
    """# 제목, - 목록, ``` 코드 블록, **굵게**, `코드` 정도만 처리한다."""
    t = text_widget
    in_code = False
    for line in (md or u"").split("\n"):
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            t.insert("end", line + "\n", "code")
            continue
        m = re.match(r"^(#{1,4})\s+(.*)$", line)
        if m:
            t.insert("end", m.group(2) + "\n", "h%d" % min(3, len(m.group(1))))
            continue
        m = re.match(r"^(\s*)([-*]|\d+\.)\s+(.*)$", line)
        if m:
            t.insert("end", u"  " * (len(m.group(1)) // 2) + (u" • " if m.group(2) in "-*" else u" %s " % m.group(2)))
            line = m.group(3)
        for part in re.split(r"(\*\*[^*]+\*\*|`[^`]+`)", line):
            if part.startswith("**") and part.endswith("**") and len(part) > 4:
                t.insert("end", part[2:-2], "b")
            elif part.startswith("`") and part.endswith("`") and len(part) > 2:
                t.insert("end", part[1:-1], "icode")
            else:
                t.insert("end", part)
        t.insert("end", "\n")


# =============================================================================
# 건 선택 패널 (원본 / 횡전개 각각 하나)
# =============================================================================

class SidePanel(ttk.LabelFrame):
    def __init__(self, master, app, side, title):
        ttk.LabelFrame.__init__(self, master, text=title, padding=(8, 4))
        self.app, self.side = app, side
        self.cands, self.plan, self.plan_for = [], None, None
        self.checked = set()
        st = app.state.get(side, {})
        self.repo_var = tk.StringVar(value=st.get("repo", ""))
        self.query_var = tk.StringVar(value=st.get("query", ""))
        self.columnconfigure(1, weight=1)

        ttk.Label(self, text=u"레포").grid(row=0, column=0, sticky="w")
        self.repo_box = ttk.Combobox(self, textvariable=self.repo_var)
        self.repo_box.grid(row=0, column=1, sticky="ew", padx=4)
        self.repo_box.bind("<<ComboboxSelected>>", lambda e: self.search() if self.query_var.get().strip() else None)
        ttk.Button(self, text=u"폴더…", width=6, command=self.browse).grid(row=0, column=2)

        ttk.Label(self, text=u"검색").grid(row=1, column=0, sticky="w", pady=(4, 0))
        ent = ttk.Entry(self, textvariable=self.query_var)
        ent.grid(row=1, column=1, sticky="ew", padx=4, pady=(4, 0))
        ent.bind("<Return>", lambda e: self.search())
        self.search_btn = ttk.Button(self, text=u"검색", width=6, command=self.search)
        self.search_btn.grid(row=1, column=2, pady=(4, 0))
        ttk.Label(self, text=u"건 ID · 브랜치명 · 머지 커밋 · PR 번호(#12) 무엇이든", foreground=C["muted"]).grid(
            row=2, column=1, sticky="w", padx=4)

        box = ttk.Frame(self)
        box.grid(row=3, column=0, columnspan=3, sticky="nsew", pady=(2, 0))
        box.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(box, columns=("name", "status", "date"), show="headings", height=4,
                                 selectmode="browse")
        for col, text, w in (("name", u"건 (브랜치 / 머지)", 230), ("status", u"상태", 200), ("date", u"최근", 110)):
            self.tree.heading(col, text=text, anchor="w")
            self.tree.column(col, width=w, anchor="w", stretch=(col != "date"))
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.on_select())

        self.plan_lbl = ttk.Label(self, text=u"", wraplength=560, justify="left")
        self.plan_lbl.grid(row=4, column=0, columnspan=3, sticky="w", pady=(4, 0))
        self.warn_lbl = ttk.Label(self, text=u"", wraplength=560, justify="left", foreground=C["warn"])
        self.warn_lbl.grid(row=5, column=0, columnspan=3, sticky="w")

        bar = ttk.Frame(self)
        bar.grid(row=6, column=0, columnspan=3, sticky="w", pady=(2, 0))
        self.adv_btn = ttk.Button(bar, text=u"▸ 커밋 단위 선택 (고급)", style="Link.TButton", command=self.toggle_adv)
        self.adv_btn.pack(side="left")
        self.preview_btn = ttk.Button(bar, text=u"diff 미리보기", style="Link.TButton", command=self.preview)
        self.preview_btn.pack(side="left", padx=8)

        # 고급: 커밋 단위 선택 (기본은 접힘)
        self.adv = ttk.Frame(self)
        self.adv.columnconfigure(0, weight=1)
        ttk.Label(self.adv, wraplength=560, justify="left", foreground="#b00020", text=(
            u"⚠ 특정 커밋만 리뷰하려는 경우에만 사용하세요. 모르면 건드리지 않아도 됩니다.\n"
            u"· 전체가 아닌 일부 커밋만 고르면 diff 가 조각나 비교 결과의 신뢰성이 떨어집니다.\n"
            u"· 목록에 다른 사람/다른 건의 커밋이 섞여 있을 수 있습니다 (⚠ = 커밋 메시지에 건 ID 없음). "
            u"체크된 커밋은 그 변경도 함께 포함됩니다.\n"
            u"· 기본 모드(브랜치 전체 diff)와 결과가 다를 수 있습니다.")).grid(row=0, column=0, columnspan=2, sticky="w")
        self.ctree = ttk.Treeview(self.adv, columns=("sel", "sha", "subject", "author", "date"), show="headings",
                                  height=5, selectmode="none")
        for col, text, w in (("sel", u"", 30), ("sha", u"커밋", 80), ("subject", u"메시지", 260),
                             ("author", u"작성자", 80), ("date", u"날짜", 110)):
            self.ctree.heading(col, text=text, anchor="w")
            self.ctree.column(col, width=w, anchor="w", stretch=(col == "subject"))
        self.ctree.tag_configure("other", foreground=C["warn"])
        self.ctree.grid(row=1, column=0, sticky="nsew", pady=2)
        csb = ttk.Scrollbar(self.adv, orient="vertical", command=self.ctree.yview)
        csb.grid(row=1, column=1, sticky="ns")
        self.ctree.configure(yscrollcommand=csb.set)
        self.ctree.bind("<Button-1>", self.toggle_commit)
        cb = ttk.Frame(self.adv)
        cb.grid(row=2, column=0, sticky="w")
        ttk.Button(cb, text=u"전체 선택", command=lambda: self.set_checked(None)).pack(side="left")
        ttk.Button(cb, text=u"건 ID 있는 커밋만", command=lambda: self.set_checked("id")).pack(side="left", padx=4)
        self.sel_lbl = ttk.Label(cb, text=u"", foreground=C["warn"])
        self.sel_lbl.pack(side="left", padx=8)
        self.adv_open = False

    # --- 레포 -------------------------------------------------------------
    def browse(self):
        path = filedialog.askdirectory(title=u"git 레포 폴더 선택", initialdir=self.repo_var.get() or None)
        if not path:
            return
        if not os.path.exists(os.path.join(path, ".git")):
            messagebox.showwarning(u"레포 아님", u"git 레포 폴더가 아닙니다:\n" + path)
            return
        path = os.path.normpath(path)
        self.app.add_repo(path)
        self.repo_var.set(path)
        if self.query_var.get().strip():
            self.search()

    # --- 검색 / 후보 ------------------------------------------------------
    def search(self):
        repo, q = self.repo_var.get().strip(), self.query_var.get().strip()
        if not repo:
            return self.app.toast(u"레포를 먼저 고르세요.")
        if not q:
            return self.app.toast(u"검색어를 입력하세요.")
        if not os.path.exists(os.path.join(repo, ".git")):
            return messagebox.showwarning(u"레포 아님", u"git 레포 폴더가 아닙니다:\n" + repo)
        self.app.remember()
        self.clear()
        self.plan_lbl.configure(text=u"검색 중... (원격 최신 상태를 가져오는 중일 수 있음)", foreground=C["muted"])
        self.search_btn.state(["disabled"])
        self.app.bg(lambda: cr.search(repo, q, self.app.settings()), self.on_found,
                    lambda e: (self.search_btn.state(["!disabled"]), self.plan_lbl.configure(text=u""),
                               self.app.error(e)))

    def clear(self):
        self.cands, self.plan, self.plan_for = [], None, None
        self.tree.delete(*self.tree.get_children())
        self.ctree.delete(*self.ctree.get_children())
        self.plan_lbl.configure(text=u"")
        self.warn_lbl.configure(text=u"")
        self.app.update_start()

    def on_found(self, res):
        self.search_btn.state(["!disabled"])
        self.cands = res["candidates"]
        for i, c in enumerate(self.cands):
            self.tree.insert("", "end", iid=str(i), values=(c["label"], c["status"], c["date"]))
        self.warn_lbl.configure(text=u"\n".join(res["notes"]))
        if self.cands:
            self.tree.selection_set("0")                 # 가장 그럴듯한 후보를 자동 선택
            self.tree.focus("0")
        else:
            self.plan_lbl.configure(text=u"찾은 후보가 없습니다.", foreground=C["warn"])

    def on_select(self):
        sel = self.tree.selection()
        if not sel:
            return
        cand = self.cands[int(sel[0])]
        repo = self.repo_var.get().strip()
        self.plan, self.plan_for = None, cand["key"]
        self.plan_lbl.configure(text=u"추출 방식 확인 중...", foreground=C["muted"])
        self.warn_lbl.configure(text=u"")
        self.app.update_start()

        def done(plan, key=cand["key"]):
            if self.plan_for == key:
                self.set_plan(plan)
        self.app.bg(lambda: cr.plan_case(repo, cand, self.app.settings()), done,
                    lambda e: (self.plan_lbl.configure(text=u"오류: %s" % e, foreground="#b00020")))

    def set_plan(self, plan):
        self.plan = plan
        n = len(plan["commits"])
        text = u"추출: %s  ·  커밋 %d개\n%s" % (plan["method"], n, plan["detail"]) if plan["segments"] else \
            u"추출: %s\n%s" % (plan["method"], plan["detail"])
        self.plan_lbl.configure(text=text, foreground="#1b3d6d" if plan["segments"] else "#b00020")
        self.warn_lbl.configure(text=u"\n".join(u"⚠ " + w for w in plan["warnings"]))
        self.ctree.delete(*self.ctree.get_children())
        self.checked = set(e["sha"] for e in plan["commits"] if e.get("preselect", True))
        for e in plan["commits"]:
            self.ctree.insert("", "end", iid=e["sha"], tags=() if e["has_id"] else ("other",),
                              values=(u"", e["sha"][:8], (u"" if e["has_id"] else u"⚠ ") + e["subject"],
                                      e["author"], e["date"]))
        self.refresh_checks()
        if not plan["segments"] and not self.adv_open:
            self.toggle_adv()                            # 분기점을 모르면 커밋 선택이 필요하므로 펼친다
        self.app.update_start()

    # --- 고급: 커밋 선택 ----------------------------------------------------
    def toggle_adv(self):
        self.adv_open = not self.adv_open
        if self.adv_open:
            self.adv.grid(row=7, column=0, columnspan=3, sticky="nsew")
            self.adv_btn.configure(text=u"▾ 커밋 단위 선택 (고급)")
        else:
            self.adv.grid_forget()
            self.adv_btn.configure(text=u"▸ 커밋 단위 선택 (고급)")
        self.refresh_checks()

    def toggle_commit(self, event):
        row = self.ctree.identify_row(event.y)
        if row:
            self.checked.symmetric_difference_update([row])
            self.refresh_checks()
        return "break"

    def set_checked(self, mode):
        if self.plan:
            self.checked = set(e["sha"] for e in self.plan["commits"] if mode is None or e["has_id"])
            self.refresh_checks()

    def refresh_checks(self):
        if not self.plan:
            return
        for e in self.plan["commits"]:
            self.ctree.set(e["sha"], "sel", u"☑" if e["sha"] in self.checked else u"☐")
        total, n = len(self.plan["commits"]), len(self.checked)
        msg = u"%d / %d 선택" % (n, total)
        if self.adv_open and self.plan["segments"] and n < total:
            msg += u" - 일부만 선택: 결과 신뢰성 낮음"
        mixed = [e for e in self.plan["commits"] if e["sha"] in self.checked and not e["has_id"]]
        if self.adv_open and mixed:
            msg += u" / 건 ID 없는 커밋 %d개 포함" % len(mixed)
        self.sel_lbl.configure(text=msg)
        self.app.update_start()

    def selected(self):
        """None = 기본 모드(브랜치 전체). 고급 모드에서 일부만 고른 경우에만 커밋 목록."""
        if not self.plan:
            return None
        if not self.plan["segments"]:
            return [e["sha"] for e in self.plan["commits"] if e["sha"] in self.checked]
        if not self.adv_open or len(self.checked) == len(self.plan["commits"]):
            return None
        return [e["sha"] for e in self.plan["commits"] if e["sha"] in self.checked]

    def ready(self):
        if not self.plan:
            return False
        sel = self.selected()
        return sel is None or len(sel) > 0

    def case(self):
        cand = self.cands[int(self.tree.selection()[0])]
        return {"repo": self.repo_var.get().strip(), "candidate": cand, "plan": self.plan, "selected": self.selected()}

    def preview(self):
        if not self.ready():
            return self.app.toast(u"후보를 먼저 선택하세요.")
        case = self.case()
        self.app.bg(lambda: cr.extract(case["repo"], case["plan"], case["selected"], self.app.settings()),
                    lambda x: self.app.show_patch(u"%s diff - %s" % (self["text"], x["method"]), x["patch"]),
                    self.app.error)


# =============================================================================
# 메인 창
# =============================================================================

class App(object):
    def __init__(self, root):
        self.root = root
        self.state = cr.load_state()
        try:
            self.base_settings = cr.load_settings()
        except cr.UserError as e:
            messagebox.showerror(u"설정 오류", u"%s\n\n기본 설정으로 실행합니다." % e)
            self.base_settings = dict(cr.DEFAULT_SETTINGS)
        self.q = queue.Queue()
        self.result, self.cur, self.cancel = None, None, None
        self.item_marks = {}
        root.title(u"횡전개 코드리뷰")
        root.geometry(self.state.get("geometry") or "1440x920")
        root.minsize(1000, 700)
        self.setup_style()

        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)
        self.build_header()
        self.build_inputs()
        self.build_result()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(80, self.poll)
        self.load_repos()

    # --- 스타일 -----------------------------------------------------------
    def setup_style(self):
        ui = pick_font([u"맑은 고딕", "Malgun Gothic", "Apple SD Gothic Neo", "Noto Sans CJK KR", "NanumGothic",
                        "WenQuanYi Zen Hei"], "TkDefaultFont")
        mono = pick_font(["D2Coding", "Consolas", "NanumGothicCoding", "Menlo", "DejaVu Sans Mono",
                          "WenQuanYi Zen Hei Mono"], "TkFixedFont")
        self.f = {"ui": (ui, 10), "b": (ui, 10, "bold"), "title": (ui, 13, "bold"), "big": (ui, 16, "bold"),
                  "h1": (ui, 13, "bold"), "h2": (ui, 12, "bold"), "h3": (ui, 11, "bold"), "mono": (mono, 10),
                  "small": (ui, 9)}
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            try:
                tkfont.nametofont(name).configure(family=ui, size=10)
            except tk.TclError:
                pass
        st = ttk.Style(self.root)
        if os.name != "nt" and "clam" in st.theme_names():
            st.theme_use("clam")
        h = tkfont.Font(font=self.f["ui"]).metrics("linespace")
        st.configure("Treeview", rowheight=int(h * 1.5), font=self.f["ui"])
        st.configure("Treeview.Heading", font=self.f["b"])
        st.configure("Link.TButton", foreground=C["accent"], padding=(2, 0), relief="flat", borderwidth=0)
        st.configure("Start.TButton", font=self.f["b"], padding=(18, 6))
        st.configure("Title.TLabel", font=self.f["title"])

    # --- 헤더 -------------------------------------------------------------
    def build_header(self):
        bar = ttk.Frame(self.root, padding=(10, 6, 10, 2))
        bar.grid(row=0, column=0, sticky="ew")
        ttk.Label(bar, text=u"횡전개 코드리뷰", style="Title.TLabel").pack(side="left")
        ttk.Label(bar, text=u"  원본 개발 diff ↔ 횡전개 diff 비교", foreground=C["muted"]).pack(side="left")
        ttk.Button(bar, text=u"설정 파일", command=lambda: open_path(cr.SETTINGS_FILE)).pack(side="right")
        ttk.Button(bar, text=u"결과 폴더", command=self.open_output).pack(side="right", padx=4)
        self.runs_btn = ttk.Menubutton(bar, text=u"이전 결과 ▾")
        self.runs_menu = tk.Menu(self.runs_btn, tearoff=0, postcommand=self.fill_runs)
        self.runs_btn["menu"] = self.runs_menu
        self.runs_btn.pack(side="right")
        self.toast_lbl = ttk.Label(bar, text=u"", foreground=C["warn"])
        self.toast_lbl.pack(side="right", padx=12)

    # --- 입력 영역 ---------------------------------------------------------
    def build_inputs(self):
        self.inputs = ttk.Frame(self.root, padding=(10, 2, 10, 4))
        self.inputs.grid(row=1, column=0, sticky="ew")
        self.inputs.columnconfigure(0, weight=1, uniform="side")
        self.inputs.columnconfigure(1, weight=1, uniform="side")
        self.src = SidePanel(self.inputs, self, "source", u"① 원본 건 (기능을 처음 개발한 레포)")
        self.dst = SidePanel(self.inputs, self, "target", u"② 횡전개 건 (같은 내용을 적용한 레포)")
        self.src.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        self.dst.grid(row=0, column=1, sticky="nsew", padx=(5, 0))

        # 상세 설정 (접이식, 기본값으로 동작)
        opt = self.state.get("options", {})
        s = self.base_settings
        self.ignore_id = tk.BooleanVar(value=opt.get("ignore_id", s["ignore_id"]))
        self.use_ai = tk.BooleanVar(value=opt.get("use_ai", s["use_ai"]))
        self.exclude = tk.StringVar(value=opt.get("exclude", u", ".join(s["exclude"])))
        bar = ttk.Frame(self.inputs)
        bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        bar.columnconfigure(1, weight=1)
        self.opt_btn = ttk.Button(bar, text=u"▸ 상세 설정", style="Link.TButton", command=self.toggle_opts)
        self.opt_btn.grid(row=0, column=0, sticky="w")
        self.opt_sum = ttk.Label(bar, text=u"", foreground=C["muted"])
        self.opt_sum.grid(row=0, column=1, sticky="w", padx=6)
        right = ttk.Frame(bar)
        right.grid(row=0, column=2, rowspan=2, sticky="e")
        self.status = ttk.Label(right, text=u"", foreground=C["muted"])
        self.status.pack(side="left", padx=8)
        self.prog = ttk.Progressbar(right, length=160, mode="determinate", maximum=1.0)
        self.stop_btn = ttk.Button(right, text=u"중지", command=self.stop)
        self.start_btn = ttk.Button(right, text=u"비교 시작", style="Start.TButton", command=self.start)
        self.start_btn.pack(side="left")

        self.opts = ttk.Frame(bar, padding=(14, 4, 0, 0))
        self.opts.columnconfigure(1, weight=1)
        ttk.Checkbutton(self.opts, text=u"건 ID 문자열 차이 무시 (정규화)", variable=self.ignore_id,
                        command=self.update_opt_sum).grid(row=0, column=0, sticky="w")
        ttk.Checkbutton(self.opts, text=u"AI 검증", variable=self.use_ai,
                        command=self.update_opt_sum).grid(row=0, column=1, sticky="w", padx=12)
        ttk.Label(self.opts, text=u"파일 제외 패턴").grid(row=1, column=0, sticky="w", pady=2)
        e = ttk.Entry(self.opts, textvariable=self.exclude)
        e.grid(row=1, column=1, sticky="ew", padx=(0, 4))
        e.bind("<FocusOut>", lambda ev: self.update_opt_sum())
        ttk.Label(self.opts, text=u"AI 추가 요청 (프롬프트에 덧붙임)").grid(row=2, column=0, sticky="nw")
        self.extra = tk.Text(self.opts, height=2, width=60, font=self.f["ui"], wrap="word", relief="solid", bd=1)
        self.extra.grid(row=2, column=1, sticky="ew", padx=(0, 4))
        self.extra.insert("1.0", opt.get("extra", u""))
        ttk.Label(self.opts, foreground=C["muted"], text=(
            u"경로/내용 정규화 규칙, 유사도 기준, AI 프롬프트 크기·재시도 등은 '설정 파일'(settings.json)에서 바꿉니다.")).grid(
            row=3, column=0, columnspan=2, sticky="w")
        self.opts_open = False
        self.update_opt_sum()

        # 비교 후 입력 영역 대신 보여줄 한 줄 요약
        self.collapsed = ttk.Frame(self.root, padding=(10, 2, 10, 4))
        self.collapsed.columnconfigure(0, weight=1)
        self.case_lbl = ttk.Label(self.collapsed, text=u"", font=self.f["b"])
        self.case_lbl.grid(row=0, column=0, sticky="w")
        ttk.Button(self.collapsed, text=u"비교 대상 바꾸기 ▾", command=self.expand_inputs).grid(row=0, column=1)

    def toggle_opts(self):
        self.opts_open = not self.opts_open
        if self.opts_open:
            self.opts.grid(row=1, column=0, columnspan=2, sticky="ew")
            self.opt_btn.configure(text=u"▾ 상세 설정")
        else:
            self.opts.grid_forget()
            self.opt_btn.configure(text=u"▸ 상세 설정")

    def update_opt_sum(self):
        self.opt_sum.configure(text=u"(건 ID 차이 %s · 제외: %s · AI %s)" % (
            u"무시" if self.ignore_id.get() else u"구분", self.exclude.get().strip() or u"없음",
            u"켬" if self.use_ai.get() else u"끔"))

    def options(self):
        return {"ignore_id": self.ignore_id.get(), "use_ai": self.use_ai.get(),
                "exclude": [p.strip() for p in re.split(r"[,;\n]", self.exclude.get()) if p.strip()],
                "extra": self.extra.get("1.0", "end").strip()}

    def settings(self):
        s = dict(self.base_settings)
        try:
            s = cr.load_settings()                       # 설정 파일을 고쳤으면 다음 동작부터 반영
        except cr.UserError:
            pass
        s.update(self.options())
        return s

    def expand_inputs(self):
        self.collapsed.grid_forget()
        self.inputs.grid(row=1, column=0, sticky="ew")

    # --- 결과 영역 ---------------------------------------------------------
    def build_result(self):
        outer = ttk.PanedWindow(self.root, orient="horizontal")
        outer.grid(row=2, column=0, sticky="nsew", padx=10, pady=(0, 8))

        left = ttk.Frame(outer)
        left.rowconfigure(2, weight=1)
        left.columnconfigure(0, weight=1)
        self.banner = tk.Label(left, text=u"비교 전", font=self.f["big"], fg="white", bg="#8a8f98",
                               anchor="w", padx=12, pady=6)
        self.banner.grid(row=0, column=0, sticky="ew")
        self.banner_sub = ttk.Label(left, text=u"원본 건과 횡전개 건을 검색해 고른 뒤 [비교 시작]", wraplength=330,
                                    justify="left")
        self.banner_sub.grid(row=1, column=0, sticky="ew", pady=4)
        fbox = ttk.Frame(left)
        fbox.grid(row=2, column=0, sticky="nsew")
        fbox.rowconfigure(0, weight=1)
        fbox.columnconfigure(0, weight=1)
        self.files = ttk.Treeview(fbox, columns=("v", "file", "ai"), show="headings", selectmode="browse")
        for col, text, w in (("v", u"판정", 70), ("file", u"파일", 170), ("ai", u"AI", 70)):
            self.files.heading(col, text=text, anchor="w")
            self.files.column(col, width=w, anchor="w", stretch=(col == "file"))
        for v, color in LIGHT.items():
            self.files.tag_configure(v, background=color)
        self.files.tag_configure("report", font=self.f["b"])
        self.files.grid(row=0, column=0, sticky="nsew")
        fsb = ttk.Scrollbar(fbox, orient="vertical", command=self.files.yview)
        fsb.grid(row=0, column=1, sticky="ns")
        self.files.configure(yscrollcommand=fsb.set)
        self.files.bind("<<TreeviewSelect>>", lambda e: self.on_file())
        outer.add(left, weight=1)

        right = ttk.PanedWindow(outer, orient="vertical")
        outer.add(right, weight=4)

        # 리뷰 결과 (메인)
        rv = ttk.Frame(right)
        rv.columnconfigure(0, weight=1)
        rv.rowconfigure(3, weight=1)
        head = ttk.Frame(rv)
        head.grid(row=0, column=0, sticky="ew")
        head.columnconfigure(1, weight=1)
        self.rv_chip = tk.Label(head, text=u"", font=self.f["b"], fg="white", bg="#8a8f98", padx=10)
        self.rv_chip.grid(row=0, column=0, sticky="w")
        self.rv_title = ttk.Label(head, text=u"리뷰 결과", font=self.f["title"])
        self.rv_title.grid(row=0, column=1, sticky="w", padx=8)
        btns = ttk.Frame(head)
        btns.grid(row=0, column=2, sticky="e")
        ttk.Button(btns, text=u"보낸 프롬프트", command=self.show_prompts).pack(side="left")
        ttk.Button(btns, text=u"보고서 열기", command=self.open_report).pack(side="left", padx=4)
        self.rv_sub = ttk.Label(rv, text=u"", foreground=C["muted"], wraplength=900, justify="left")
        self.rv_sub.grid(row=1, column=0, sticky="ew", pady=(2, 4))

        self.items = ttk.Treeview(rv, columns=("id", "v", "rule", "reason"), show="headings", height=5,
                                  selectmode="browse")
        for col, text, w in (("id", u"항목", 56), ("v", u"판정", 84), ("rule", u"규칙 비교", 110),
                             ("reason", u"근거 (AI / 규칙)", 600)):
            self.items.heading(col, text=text, anchor="w")
            self.items.column(col, width=w, anchor="w", stretch=(col == "reason"))
        for v, color in LIGHT.items():
            self.items.tag_configure(v, background=color)
        self.items.grid(row=2, column=0, sticky="ew")
        self.items.bind("<<TreeviewSelect>>", lambda e: self.on_item())

        self.doc = tk.Text(rv, wrap="word", font=self.f["ui"], relief="flat", padx=12, pady=8, bg="#fbfcfe",
                           height=8, cursor="arrow")
        self.doc.grid(row=3, column=0, sticky="nsew", pady=(4, 0))
        dsb = ttk.Scrollbar(rv, orient="vertical", command=self.doc.yview)
        dsb.grid(row=3, column=1, sticky="ns", pady=(4, 0))
        self.doc.configure(yscrollcommand=dsb.set)
        for tag, kw in (("h1", {"font": self.f["h1"], "spacing1": 8, "spacing3": 4}),
                        ("h2", {"font": self.f["h2"], "spacing1": 6, "spacing3": 3}),
                        ("h3", {"font": self.f["h3"], "spacing1": 4}),
                        ("b", {"font": self.f["b"]}), ("muted", {"foreground": C["muted"]}),
                        ("code", {"font": self.f["mono"], "background": "#f0f2f5", "lmargin1": 12, "lmargin2": 12}),
                        ("icode", {"font": self.f["mono"], "background": "#eef0f3"}),
                        ("warn", {"foreground": C["warn"]}), ("err", {"foreground": "#b00020", "font": self.f["b"]})):
            self.doc.tag_configure(tag, **kw)
        for v, color in STRONG.items():
            self.doc.tag_configure("v_" + v, foreground=color, font=self.f["b"])

        again = ttk.Frame(rv)
        again.grid(row=4, column=0, sticky="ew", pady=(4, 0))
        again.columnconfigure(1, weight=1)
        ttk.Label(again, text=u"이 파일 추가 요청").grid(row=0, column=0, sticky="w")
        self.again_var = tk.StringVar()
        ttk.Entry(again, textvariable=self.again_var).grid(row=0, column=1, sticky="ew", padx=4)
        self.again_btn = ttk.Button(again, text=u"이 파일 AI 다시 검증", command=self.review_again)
        self.again_btn.grid(row=0, column=2)
        right.add(rv, weight=3)

        # diff (원본 ↔ 횡전개)
        dv = ttk.Frame(right)
        dv.columnconfigure(0, weight=1, uniform="d")
        dv.columnconfigure(1, weight=1, uniform="d")
        dv.rowconfigure(1, weight=1)
        dbar = ttk.Frame(dv)
        dbar.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(6, 2))
        ttk.Label(dbar, text=u"변경 코드", font=self.f["b"]).pack(side="left")
        for text, bg in ((u" 추가 ", C["add"]), (u" 삭제 ", C["del"]), (u" 상대편에 없는 변경 ", C["only"]),
                         (u" 달라진 글자 ", C["chg"])):
            tk.Label(dbar, text=text, bg=bg, font=self.f["small"]).pack(side="left", padx=(8, 0))
        self.diff_hint = ttk.Label(dbar, text=u"", foreground=C["muted"])
        self.diff_hint.pack(side="right")
        self.dl = self._diff_text(dv, 0)
        self.dr = self._diff_text(dv, 1)
        vs = ttk.Scrollbar(dv, orient="vertical", command=lambda *a: (self.dl.yview(*a), self.dr.yview(*a)))
        vs.grid(row=1, column=2, rowspan=2, sticky="ns")

        def ys(other):
            def f(a, b):
                vs.set(a, b)
                other.yview_moveto(a)
            return f
        self.dl.configure(yscrollcommand=ys(self.dr))
        self.dr.configure(yscrollcommand=ys(self.dl))
        for t in (self.dl, self.dr):
            t.bind("<MouseWheel>", self._wheel)
            t.bind("<Button-4>", lambda e: self._wheel(e, -1))
            t.bind("<Button-5>", lambda e: self._wheel(e, 1))
        right.add(dv, weight=2)
        self.show_welcome()

    def _diff_text(self, parent, col):
        box = ttk.Frame(parent)
        box.grid(row=1, column=col, sticky="nsew", padx=(0 if col == 0 else 3, 3 if col == 0 else 0))
        box.rowconfigure(1, weight=1)
        box.columnconfigure(0, weight=1)
        lbl = ttk.Label(box, text=u"원본" if col == 0 else u"횡전개", font=self.f["b"])
        lbl.grid(row=0, column=0, sticky="w")
        t = tk.Text(box, wrap="none", font=self.f["mono"], relief="solid", bd=1, cursor="arrow", height=10)
        t.grid(row=1, column=0, sticky="nsew")
        hs = ttk.Scrollbar(box, orient="horizontal", command=t.xview)
        hs.grid(row=2, column=0, sticky="ew")
        t.configure(xscrollcommand=hs.set)
        for tag, kw in (("add", {"background": C["add"]}), ("del", {"background": C["del"]}),
                        ("only", {"background": C["only"]}), ("chg", {"background": C["chg"]}),
                        ("pad", {"background": C["pad"]}), ("gut", {"foreground": C["gut"]}),
                        ("hdr", {"background": C["hdr"], "font": self.f["b"]}),
                        ("cur", {"background": "#bcd4ff"})):
            t.tag_configure(tag, **kw)
        t.tag_raise("chg")
        t.tag_raise("cur")
        t.title_lbl = lbl
        return t

    def _wheel(self, e, direction=None):
        step = direction if direction is not None else (-1 if e.delta > 0 else 1) * max(1, abs(e.delta) // 120)
        for t in (self.dl, self.dr):
            t.yview_scroll(step * 3, "units")
        return "break"

    # --- 공통 -------------------------------------------------------------
    def bg(self, fn, done, fail=None):
        """fn 을 백그라운드에서 실행하고 결과를 화면 스레드에서 done/fail 로 넘긴다."""
        def run():
            try:
                self.q.put((done, fn()))
            except Exception as e:                      # noqa - 화면에 보여준다
                self.q.put((fail or self.error, e))
        threading.Thread(target=run, daemon=True).start()

    def poll(self):
        try:
            while True:
                cb, val = self.q.get_nowait()
                cb(val)
        except queue.Empty:
            pass
        self.root.after(80, self.poll)

    def error(self, e):
        msg = u"%s" % e if isinstance(e, cr.UserError) else u"%s: %s" % (type(e).__name__, e)
        messagebox.showerror(u"오류", msg)

    def toast(self, msg):
        self.toast_lbl.configure(text=msg)
        self.root.after(4000, lambda: self.toast_lbl.configure(text=u""))

    def load_repos(self):
        roots = self.base_settings.get("repo_roots") or []
        extra = self.state.get("extra_repos", [])

        def done(found):
            values = list(dict.fromkeys([os.path.normpath(p) for p in extra + found]))
            for side in (self.src, self.dst):
                side.repo_box.configure(values=values)
        self.bg(lambda: cr.find_repos(roots), done, lambda e: None)

    def add_repo(self, path):
        extra = self.state.setdefault("extra_repos", [])
        if path not in extra:
            extra.insert(0, path)
        for side in (self.src, self.dst):
            values = list(side.repo_box.cget("values") or ())
            if path not in values:
                side.repo_box.configure(values=[path] + values)

    def remember(self):
        for side in (self.src, self.dst):
            self.state[side.side] = {"repo": side.repo_var.get().strip(), "query": side.query_var.get().strip()}
        o = self.options()
        self.state["options"] = {"ignore_id": o["ignore_id"], "use_ai": o["use_ai"],
                                 "exclude": self.exclude.get(), "extra": o["extra"]}
        cr.save_state(self.state)

    def on_close(self):
        self.state["geometry"] = self.root.geometry()
        self.remember()
        self.root.destroy()

    def open_output(self):
        out = self.settings()["output_dir"]
        if not os.path.isdir(out):
            os.makedirs(out)
        open_path(self.result["folder"] if self.result else out)

    def fill_runs(self):
        self.runs_menu.delete(0, "end")
        runs = cr.list_runs(20)
        if not runs:
            self.runs_menu.add_command(label=u"(저장된 결과 없음)", state="disabled")
        for path in runs:
            self.runs_menu.add_command(label=os.path.basename(path), command=lambda p=path: self.load_run(p))

    def load_run(self, path):
        try:
            self.show_result(cr.load_result(path))
        except cr.UserError as e:
            self.error(e)

    # --- 비교 실행 ---------------------------------------------------------
    def update_start(self):
        running = self.cancel is not None
        ok = self.src.ready() and self.dst.ready() and not running
        self.start_btn.state(["!disabled"] if ok else ["disabled"])

    def start(self):
        if not (self.src.ready() and self.dst.ready()):
            return self.toast(u"원본/횡전개 건을 모두 선택하세요.")
        self.remember()
        src, dst, opts = self.src.case(), self.dst.case(), self.options()
        self.cancel = threading.Event()
        cancel = self.cancel
        self.update_start()
        self.prog.configure(value=0)
        self.prog.pack(side="left", padx=4, before=self.start_btn)
        self.stop_btn.pack(side="left", padx=4, before=self.start_btn)
        self.status.configure(text=u"시작...")

        def progress(msg, frac=None):
            self.q.put((lambda v: self.on_progress(*v), (msg, frac)))

        self.bg(lambda: cr.compare(src, dst, opts, progress, cancel), self.on_done, self.on_fail)

    def on_progress(self, msg, frac):
        self.status.configure(text=msg)
        if frac is not None:
            self.prog.configure(value=frac)

    def stop(self):
        if self.cancel is not None:
            self.cancel.set()
            self.status.configure(text=u"중지하는 중... (진행 중인 AI 호출이 끝나면 멈춤)")

    def _finish_run(self):
        self.cancel = None
        self.prog.pack_forget()
        self.stop_btn.pack_forget()
        self.update_start()

    def on_done(self, result):
        self._finish_run()
        sm = result["summary"]
        self.status.configure(text=u"완료 · %s%s" % (sm["overall"], u" · AI 미수행 %d" % sm["no_ai_files"]
                                                     if sm["no_ai_files"] else u""))
        self.show_result(result)

    def on_fail(self, e):
        self._finish_run()
        self.status.configure(text=u"실패")
        self.error(e)

    # --- 결과 표시 ---------------------------------------------------------
    def show_result(self, r):
        if r is not self.result:
            self.cur = None
        self.result = r
        self.inputs.grid_forget()
        self.case_lbl.configure(text=u"원본  %s · %s · %s     ↔     횡전개  %s · %s · %s" % (
            os.path.basename(r["source"]["repo"]), r["source"]["label"], r["source"]["status"],
            os.path.basename(r["target"]["repo"]), r["target"]["label"], r["target"]["status"]))
        self.collapsed.grid(row=1, column=0, sticky="ew")
        sm = r["summary"]
        self.banner.configure(text=sm["overall"], bg=STRONG.get(sm["worst"], "#8a8f98"))
        parts = [u"%s %d" % (k, v) for k, v in sm["items"].items() if v]
        sub = u"파일 %d개 · 항목 %s" % (sm["files"], u" · ".join(parts) or u"없음")
        if sm["no_ai_files"]:
            sub += u"\n⚠ AI 검증 미수행 %d개 파일 (규칙 결과로 대체)" % sm["no_ai_files"]
        elif not r["options"].get("use_ai"):
            sub += u"\nAI 검증 꺼짐 - 규칙 비교 결과만 표시"
        self.banner_sub.configure(text=sub)
        self.files.delete(*self.files.get_children())
        self.files.insert("", "end", iid="report", values=(u"", u"📋 전체 요약", u""), tags=("report",))
        for k, p in enumerate(r["pairs"]):
            self.files.insert("", "end", iid=str(k), tags=(p["final"],),
                              values=(p["final"], cr.pair_name(p), AI_SHORT.get(p["ai"]["status"], u"")))
        sel = self.cur if (self.cur is not None and self.files.exists(self.cur)) else "report"
        self.files.selection_set(sel)
        self.files.focus(sel)
        self.on_file()

    def on_file(self):
        sel = self.files.selection()
        if not sel or not self.result:
            return
        self.cur = sel[0]
        if sel[0] == "report":
            self.show_report()
        else:
            self.show_pair(int(sel[0]))

    def _doc_reset(self):
        self.doc.configure(state="normal")
        self.doc.delete("1.0", "end")

    def show_welcome(self):
        self._doc_reset()
        render_markdown(self.doc, u"\n".join([
            u"## 사용 방법",
            u"1. **① 원본 건** 에서 레포를 고르고 건 ID(예: `ABC-101`)를 검색합니다.",
            u"2. **② 횡전개 건** 도 같은 방식으로 검색합니다.",
            u"3. 후보가 자동으로 선택되면 **[비교 시작]** 을 누릅니다.",
            u"",
            u"브랜치가 삭제됐는지, 머지 커밋이 무엇인지, 어떤 방식으로 diff 를 뽑을지는 프로그램이 판단합니다.",
            u"결과는 이 자리에 표시되고, 결과 폴더에 보고서(report.html)와 diff 파일이 저장됩니다."]))
        self.doc.configure(state="disabled")
        self.items.grid_remove()

    def show_report(self):
        r = self.result
        sm = r["summary"]
        self.items.grid_remove()
        self.rv_chip.configure(text=sm["worst"], bg=STRONG.get(sm["worst"], "#8a8f98"))
        self.rv_title.configure(text=u"전체 요약 · " + sm["overall"])
        self.rv_sub.configure(text=u"%s  ·  결과 폴더: %s" % (r["at"], r["folder"]))
        self.again_btn.state(["disabled"])
        d = self.doc
        self._doc_reset()
        for side, title in (("source", u"원본"), ("target", u"횡전개")):
            x = r[side]
            d.insert("end", u"%s  " % title, "h2")
            d.insert("end", u"%s\n" % x["label"], "b")
            d.insert("end", u"  레포 %s · %s\n  추출 %s · 변경 파일 %d개 · 커밋 %d개\n" % (
                x["repo"], x["status"], x["method"], x["files"], len(x["commits"])), "muted")
            for w in x["warnings"]:
                d.insert("end", u"  ⚠ %s\n" % w, "warn")
        if r["excluded"]:
            d.insert("end", u"\n제외된 파일 %d개: %s\n" % (len(r["excluded"]), u", ".join(
                x["path"] for x in r["excluded"][:20])), "muted")
        if r.get("whitespace_only_hunks"):
            d.insert("end", u"공백만 바뀐 변경 %d개는 비교에서 뺐습니다.\n" % r["whitespace_only_hunks"], "muted")
        d.insert("end", u"\n파일별 판정\n", "h2")
        for p in r["pairs"]:
            d.insert("end", u"  %s  " % p["final"], "v_" + p["final"])
            d.insert("end", u"%s" % cr.pair_name(p), "b")
            d.insert("end", u"   %s · %s\n" % (p["basis"], cr.AI_STATUS[p["ai"]["status"]]), "muted")
            for it in p["items"]:
                if it["final"] != u"정상":
                    d.insert("end", u"      %s %s  " % (it["id"], it["final"]), "v_" + it["final"])
                    d.insert("end", u"%s\n" % (it["reason"] or it["note"] or RULE_TEXT.get(it["rule"], it["rule"])))
        d.configure(state="disabled")
        self.diff_hint.configure(text=u"파일을 고르면 원본/횡전개 diff 가 여기에 표시됩니다")
        self._diff_clear()

    def show_pair(self, k):
        r, p = self.result, self.result["pairs"][k]
        self.again_btn.state(["!disabled"] if self.cancel is None else ["disabled"])
        self.rv_chip.configure(text=p["final"], bg=STRONG.get(p["final"], "#8a8f98"))
        self.rv_title.configure(text=cr.pair_name(p))
        src = p["source"]["path"] if p["source"] else u"(없음)"
        dst = p["target"]["path"] if p["target"] else u"(없음)"
        self.rv_sub.configure(text=u"원본 %s  →  횡전개 %s   ·   매칭 근거: %s   ·   %s" % (
            src, dst, p["basis"], cr.AI_STATUS[p["ai"]["status"]]))
        self.items.delete(*self.items.get_children())
        for n, it in enumerate(p["items"]):
            rule = u"%s %.2f" % (it["rule"], it["score"]) if it["type"] == "pair" else it["rule"]
            reason = it["reason"] or it["note"] or RULE_TEXT.get(it["rule"], u"")
            if not it["ai"] and p["ai"]["status"] not in ("skipped",):
                reason = u"[규칙] " + reason
            self.items.insert("", "end", iid=str(n), tags=(it["final"],),
                              values=(it["id"], it["final"], rule, reason.replace("\n", " ")))
        self.items.configure(height=min(8, max(2, len(p["items"]))))
        self.items.grid()
        d = self.doc
        self._doc_reset()
        ai = p["ai"]
        if ai["status"] in ("failed", "partial"):
            d.insert("end", u"⚠ %s - 규칙 기반 결과로 대체됨\n" % cr.AI_STATUS[ai["status"]], "err")
            d.insert("end", (ai["error"] or u"") + u"\n\n", "warn")
        elif ai["status"] == "off":
            d.insert("end", u"AI 검증 꺼짐 - 규칙 비교 결과만 표시합니다.\n\n", "muted")
        if ai.get("summary"):
            d.insert("end", u"AI 의견\n", "h2")
            render_markdown(d, ai["summary"])
        for it in p["items"]:
            if it["note"]:
                d.insert("end", u"\n%s: %s" % (it["id"], it["note"]), "warn")
        if ai.get("extra"):
            d.insert("end", u"\n\n추가 요청: %s" % ai["extra"], "muted")
        d.configure(state="disabled")
        self.render_diff(p)

    # --- diff 표시 ---------------------------------------------------------
    def _diff_clear(self):
        for t in (self.dl, self.dr):
            t.configure(state="normal")
            t.delete("1.0", "end")
            t.configure(state="disabled")

    def render_diff(self, p):
        r = self.result
        opts = dict(self.base_settings, **{k: v for k, v in r["options"].items() if v is not None})
        na = cr.Normalizer(opts, "source", r["source"].get("id"))
        nb = cr.Normalizer(opts, "target", r["target"].get("id"))
        L, R = self.dl, self.dr
        L.title_lbl.configure(text=u"원본   " + (p["source"]["path"] if p["source"] else u"(이 파일 변경 없음)"))
        R.title_lbl.configure(text=u"횡전개   " + (p["target"]["path"] if p["target"] else u"(이 파일 변경 없음)"))
        for t in (L, R):
            t.configure(state="normal")
            t.delete("1.0", "end")
        self.item_marks = {}
        for n, it in enumerate(p["items"]):
            label = u" %s · %s · 규칙 %s%s " % (it["id"], it["final"], it["rule"],
                                              u" %.2f" % it["score"] if it["type"] == "pair" else u"")
            self.item_marks[str(n)] = L.index("end-1c")
            sh = p["source"]["hunks"][it["s"]] if (p["source"] and it["s"] is not None) else None
            th = p["target"]["hunks"][it["t"]] if (p["target"] and it["t"] is not None) else None
            L.insert("end", label + (sh["header"] if sh else u"← 원본에 대응 변경 없음") + "\n", ("hdr", "item" + str(n)))
            R.insert("end", label + (th["header"] if th else u"← 횡전개에 대응 변경 없음") + "\n", ("hdr", "item" + str(n)))
            for left, right, kind in align(sh, th, na, nb):
                self._row(L, left, right, kind, True)
                self._row(R, right, left, kind, False)
            L.insert("end", "\n")
            R.insert("end", "\n")
        if not p["items"]:
            L.insert("end", u"(비교할 텍스트 변경 없음)\n")
        for t in (L, R):
            t.configure(state="disabled")
            t.yview_moveto(0)
        self.diff_hint.configure(text=u"항목을 누르면 해당 위치로 이동")

    def _row(self, t, me, other, kind, left):
        if me is None:
            t.insert("end", u"\n", "pad")
            return
        no, prefix, text = me
        tags = {"+": "add", "-": "del"}.get(prefix)
        only = prefix in "+-" and (kind in ("del", "ins") or other is None or other[1] != prefix)
        base = ("only",) if only else ((tags,) if tags else ())
        t.insert("end", u"%5s " % (no or u""), "gut")
        t.insert("end", prefix, base)
        if kind == "rep" and other is not None and prefix in "+-" and other[1] == prefix:
            for seg, changed in char_diff(text, other[2]):
                t.insert("end", seg, base + (("chg",) if changed else ()))
            t.insert("end", u"\n", base)
        else:
            t.insert("end", text + u"\n", base)

    def on_item(self):
        sel = self.items.selection()
        if not sel or sel[0] not in self.item_marks:
            return
        for t in (self.dl, self.dr):
            t.tag_remove("cur", "1.0", "end")
            rng = t.tag_ranges("item" + sel[0])
            if rng:
                t.tag_add("cur", rng[0], rng[1])
                t.see(rng[0])
                t.yview(rng[0])

    # --- 기타 동작 ---------------------------------------------------------
    def review_again(self):
        if not self.result or self.cur in (None, "report"):
            return
        k = int(self.cur)
        extra = self.again_var.get().strip()
        if extra:
            base_extra = self.result["options"].get("extra") or u""
            extra = (base_extra + u"\n" + extra).strip()
        else:
            extra = self.result["options"].get("extra") or u""
        result = self.result
        self.again_btn.state(["disabled"])
        self.status.configure(text=u"AI 다시 검증 중... %s" % cr.pair_name(result["pairs"][k]))
        s = self.settings()

        def done(p):
            self.status.configure(text=u"다시 검증 완료 · %s" % cr.AI_STATUS[p["ai"]["status"]])
            self.again_btn.state(["!disabled"])
            if self.result is result:
                self.show_result(result)
        self.bg(lambda: cr.review_pair_ai(result, k, extra, s), done,
                lambda e: (self.again_btn.state(["!disabled"]), self.error(e)))

    def show_prompts(self):
        if not self.result or self.cur in (None, "report"):
            return self.toast(u"파일을 먼저 고르세요.")
        p = self.result["pairs"][int(self.cur)]
        ai = p["ai"]
        prompts = ai.get("prompts") or [u for u, _ in cr.build_prompts(self.result, int(self.cur),
                                                                         self.result["options"].get("extra"),
                                                                         self.settings())]
        parts = [u"===== 시스템 프롬프트 (고정) =====\n" + cr.SYSTEM_PROMPT]
        for n, u in enumerate(prompts):
            parts.append(u"===== 요청 %d/%d =====\n%s" % (n + 1, len(prompts), u))
            if n < len(ai.get("answers") or []):
                parts.append(u"===== 응답 %d =====\n%s" % (n + 1, ai["answers"][n]))
        if not ai.get("prompts"):
            parts.append(u"(아직 AI 에 보내지 않았습니다. 위는 보낼 예정인 내용입니다.)")
        self.show_text(u"AI 프롬프트 · " + cr.pair_name(p), u"\n\n".join(parts))

    def open_report(self):
        if not self.result:
            return self.toast(u"비교 결과가 없습니다.")
        path = os.path.join(self.result["folder"], "report.html")
        webbrowser.open("file:///" + path.replace(os.sep, "/").lstrip("/"))

    def show_text(self, title, text):
        win = tk.Toplevel(self.root)
        win.title(title)
        win.geometry("1000x700")
        t = tk.Text(win, wrap="word", font=self.f["mono"])
        sb = ttk.Scrollbar(win, orient="vertical", command=t.yview)
        t.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        t.pack(fill="both", expand=True)
        t.insert("1.0", text)
        return t

    def show_patch(self, title, patch):
        t = self.show_text(title, u"")
        t.configure(wrap="none")
        for tag, bg in (("add", C["add"]), ("del", C["del"]), ("hdr", C["hdr"])):
            t.tag_configure(tag, background=bg)
        for line in (patch or u"(변경 없음)").split("\n"):
            tag = "hdr" if line.startswith(("diff --git", "@@")) else \
                ("add" if line.startswith("+") and not line.startswith("+++") else
                 ("del" if line.startswith("-") and not line.startswith("---") else ()))
            t.insert("end", line + "\n", tag)
        t.configure(state="disabled")


AI_SHORT = {"done": u"완료", "partial": u"⚠일부", "failed": u"⚠미수행", "skipped": u"생략", "off": u"끔",
            "pending": u"대기"}
RULE_TEXT = cr.RULE_TEXT


# =============================================================================
# diff 정렬 (원본/횡전개 hunk 를 줄 단위로 나란히)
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
            out.append((old, p, text))
            old += 1
        elif p == "+":
            out.append((new, p, text))
            new += 1
        else:
            out.append((new, " ", text))
            old += 1
            new += 1
    return out


def align(sh, th, na, nb):
    """-> [(왼쪽 줄|None, 오른쪽 줄|None, 종류)]  종류: eq / rep / del / ins.  정규화한 내용으로 맞춘다."""
    a, b = _numbered(sh), _numbered(th)
    ka = [p + na.line(t) for _, p, t in a]
    kb = [p + nb.line(t) for _, p, t in b]
    rows = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ka, kb, autojunk=False).get_opcodes():
        if op == "equal":
            rows += [(a[i1 + k], b[j1 + k], "eq") for k in range(i2 - i1)]
        elif op == "replace":
            n = max(i2 - i1, j2 - j1)
            for k in range(n):
                rows.append((a[i1 + k] if i1 + k < i2 else None, b[j1 + k] if j1 + k < j2 else None, "rep"))
        elif op == "delete":
            rows += [(a[k], None, "del") for k in range(i1, i2)]
        else:
            rows += [(None, b[k], "ins") for k in range(j1, j2)]
    return rows


def char_diff(a, b):
    """a 기준으로 b 와 다른 글자 구간 -> [(조각, 다름 여부)]"""
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if i2 > i1:
            out.append((a[i1:i2], op != "equal"))
    return out or [(a, False)]


def main():
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)      # 고해상도 모니터에서 글자가 흐리지 않게
        except Exception:                                      # noqa
            pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
