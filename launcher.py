# -*- coding: utf-8 -*-
"""galgame-demosaic 便携版 —— 图形界面 + 命令行统一入口。

双击（无参数）：打开图形界面。
带参数：直接调用原命令行接口，方便脚本化。
    galgame-demosaic.exe triage <游戏目录> [--out 输出根目录] [--tools 工具目录]
    galgame-demosaic.exe scan   <游戏目录> [--out 输出目录]
    galgame-demosaic.exe apply  <游戏目录> --scan <scan.json> [--dry-run] [--ids ...] [--file-substr ...] [--all-auto] [--keep-first]
    galgame-demosaic.exe rollback --patch <patch_log.json> [--force]
"""
import argparse
import contextlib
import ctypes
import io
import json
import os
import sys
import threading
import traceback

APP_NAME = "游戏去码工具 v6"
APP_TITLE = "游戏去码工具 v6 — galgame-demosaic 便携版"

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import fast_demosaic_v6 as core  # noqa: E402
import triage as triage_mod  # noqa: E402

AUTO_ACTIONS = ("material_float", "shader_colmask")
ACTION_LABEL = {
    "material_float": "Material 数值",
    "shader_colmask": "Shader colMask",
}

HELP_TEXT = """游戏去码工具 v6（galgame-demosaic 便携版）

不带参数直接运行：打开图形界面（推荐）。
带参数运行：命令行模式，参数与原脚本一致。

命令：
  triage   <游戏目录> [--out 输出根目录] [--tools 工具目录]
      只读体检，报告写到 <输出根目录>/<游戏名>/triage.md
  scan     <游戏目录> [--out 输出目录]
      只读扫描 Unity 资产，生成 scan.json 与 scan.md
  apply    <游戏目录> --scan <scan.json> [--dry-run] [--ids "<相对路径>#<PathID>,..."]
           [--file-substr 子串] [--all-auto] [--keep-first]
      按白名单备份后修补；实际修改必须给 --ids 或 --all-auto
  rollback --patch <patch_log.json> [--force]
      按补丁日志还原备份

示例：
  galgame-demosaic.exe triage "D:\\Games\\SomeGame"
  galgame-demosaic.exe scan   "D:\\Games\\SomeGame" --out "D:\\demosaic-out\\SomeGame"
  galgame-demosaic.exe apply  "D:\\Games\\SomeGame" --scan "D:\\demosaic-out\\SomeGame\\scan.json" --dry-run
  galgame-demosaic.exe apply  "D:\\Games\\SomeGame" --scan "D:\\demosaic-out\\SomeGame\\scan.json" --ids "SomeGame_Data/sharedassets1.assets#127"
  galgame-demosaic.exe rollback --patch "D:\\demosaic-out\\SomeGame\\patch_log.json"
"""


# --------------------------------------------------------------------------
# 命令行模式
# --------------------------------------------------------------------------
def call_triage(game_dir, out_root, tools_dir=""):
    """在当前线程内调用 triage.main（通过临时替换 sys.argv 传参）。"""
    old_argv = sys.argv
    sys.argv = ["triage", game_dir, "--out", out_root, "--tools", tools_dir or ""]
    try:
        rc = triage_mod.main()
    finally:
        sys.argv = old_argv
    return rc if isinstance(rc, int) else 0


def cli_main(argv):
    cmd = argv[1]
    if cmd in ("-h", "--help", "help", "/?"):
        print(HELP_TEXT)
        return 0
    if cmd in ("-V", "--version", "version"):
        print(APP_TITLE)
        return 0
    if cmd == "gui":
        return gui_main()
    if cmd == "triage":
        old_argv = sys.argv
        sys.argv = [old_argv[0]] + old_argv[2:]
        try:
            rc = triage_mod.main()
        finally:
            sys.argv = old_argv
        return rc if isinstance(rc, int) else 0
    if cmd in ("scan", "apply", "rollback"):
        try:
            core.main()
        except SystemExit as e:
            if e.code is None:
                return 0
            return e.code if isinstance(e.code, int) else 1
        return 0
    print("未知命令: %s\n" % cmd)
    print(HELP_TEXT)
    return 2


# --------------------------------------------------------------------------
# 图形界面辅助
# --------------------------------------------------------------------------
class QueueWriter(io.TextIOBase):
    """把 print 输出按行转发给 Qt 信号（工作线程 → 主线程）。"""

    def __init__(self, emit):
        self.emit = emit
        self.buf = ""

    def write(self, s):
        if not s:
            return 0
        self.buf += s
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            self.emit(line + "\n")
        return len(s)

    def flush(self):
        if self.buf:
            self.emit(self.buf)
            self.buf = ""

    def isatty(self):
        return False


def _parent_process_name():
    """返回第一个与自身不同名的祖先进程名（小写），失败返回空串。"""
    try:
        import ctypes.wintypes as wt
        TH32CS_SNAPPROCESS = 0x2
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        class PROCESSENTRY32(ctypes.Structure):
            _fields_ = [
                ("dwSize", wt.DWORD),
                ("cntUsage", wt.DWORD),
                ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wt.DWORD),
                ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wt.DWORD),
                ("szExeFile", wt.WCHAR * 260),
            ]

        k32 = ctypes.windll.kernel32
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return ""
        try:
            pe = PROCESSENTRY32()
            pe.dwSize = ctypes.sizeof(PROCESSENTRY32)
            procs = {}
            ok = k32.Process32FirstW(snap, ctypes.byref(pe))
            while ok:
                procs[pe.th32ProcessID] = (pe.th32ParentProcessID, pe.szExeFile)
                ok = k32.Process32NextW(snap, ctypes.byref(pe))
        finally:
            k32.CloseHandle(snap)
        me = os.path.basename(sys.executable).lower()
        pid = os.getpid()
        for _ in range(8):
            info = procs.get(pid)
            if not info:
                return ""
            ppid, name = info
            if name.lower() != me:
                return name.lower()
            pid = ppid
    except Exception:
        return ""
    return ""


def _maybe_hide_console_on_double_click():
    """双击启动（父进程是 explorer）时隐藏控制台窗口；从 cmd/PowerShell 启动则保留。"""
    try:
        parent = _parent_process_name()
        k32 = ctypes.windll.kernel32
        arr = (ctypes.c_uint * 8)()
        n = k32.GetConsoleProcessList(arr, 8)
        if parent == "explorer.exe" or (parent == "" and n <= 2):
            hwnd = k32.GetConsoleWindow()
            if hwnd:
                ctypes.windll.user32.ShowWindow(hwnd, 0)
    except Exception:
        pass


STYLE_SHEET = """
QWidget { background: #f5f7fb; color: #1f2937; font-family: "Microsoft YaHei UI", "Segoe UI"; font-size: 10pt; }
QFrame#card { background: #ffffff; border: 1px solid #e5e7eb; border-radius: 10px; }
QFrame#card QLabel, QFrame#card QCheckBox { background: transparent; border: none; }
QLabel#title { font-size: 16pt; font-weight: bold; }
QLabel#subtitle, QLabel#hint { color: #6b7280; font-size: 9pt; }
QLabel#section { font-weight: bold; }
QLineEdit { background: #ffffff; border: 1px solid #d1d5db; border-radius: 6px; padding: 6px 8px; }
QLineEdit:focus { border: 1px solid #2563eb; }
QPushButton { background: #ffffff; border: 1px solid #d1d5db; border-radius: 6px; padding: 7px 14px; }
QPushButton:hover { background: #eff6ff; border-color: #2563eb; }
QPushButton:pressed { background: #dbeafe; }
QPushButton:disabled { color: #9ca3af; background: #f3f4f6; border-color: #e5e7eb; }
QPushButton#accent { background: #2563eb; color: #ffffff; border: none; font-weight: bold; }
QPushButton#accent:hover { background: #1d4ed8; }
QPushButton#accent:disabled { background: #93c5fd; color: #eff6ff; }
QTableWidget { background: #ffffff; border: 1px solid #e5e7eb; border-radius: 6px; gridline-color: #f1f5f9; }
QHeaderView::section { background: #f8fafc; border: none; border-bottom: 1px solid #e5e7eb; padding: 6px; font-weight: bold; }
QTextEdit#log { background: #0f172a; color: #e5e7eb; border: none; border-radius: 6px; font-family: Consolas, "Courier New"; font-size: 9pt; }
"""


def gui_main():
    from PySide6 import QtCore, QtGui, QtWidgets
    from PySide6.QtCore import Qt, Signal, QObject, QThread, QUrl

    _maybe_hide_console_on_double_click()

    app = QtWidgets.QApplication(sys.argv[:1])
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE_SHEET)
    icon_path = os.path.join(getattr(sys, "_MEIPASS", _HERE), "app.ico")
    if os.path.isfile(icon_path):
        app.setWindowIcon(QtGui.QIcon(icon_path))

    win = QtWidgets.QWidget()
    win.setWindowTitle(APP_TITLE)
    win.resize(1080, 800)
    win.setMinimumSize(960, 700)

    state = {
        "busy": False,
        "items": [],
        "checked": set(),
        "out_dir": "",
        "updating": False,
    }
    action_buttons = []

    class Bridge(QObject):
        log = Signal(str)
        done = Signal(dict)

    bridge = Bridge()

    # ---------------- 中文按钮的消息框 ----------------
    def info_box(msg, title=APP_NAME, icon="info"):
        box = QtWidgets.QMessageBox(win)
        box.setWindowTitle(title)
        box.setIcon(QtWidgets.QMessageBox.Information if icon == "info" else QtWidgets.QMessageBox.Warning)
        box.setText(msg)
        box.addButton("知道了", QtWidgets.QMessageBox.AcceptRole)
        box.exec()

    def warn_box(msg, title=APP_NAME):
        info_box(msg, title, icon="warn")

    def confirm_box(msg, yes_text, no_text="取消"):
        box = QtWidgets.QMessageBox(win)
        box.setWindowTitle(APP_NAME)
        box.setIcon(QtWidgets.QMessageBox.Question)
        box.setText(msg)
        btn_yes = box.addButton(yes_text, QtWidgets.QMessageBox.AcceptRole)
        btn_no = box.addButton(no_text, QtWidgets.QMessageBox.RejectRole)
        box.setDefaultButton(btn_no)
        box.exec()
        return box.clickedButton() is btn_yes

    def default_out_root():
        return core.DEFAULT_OUT

    def game_name(game_dir):
        return os.path.basename(os.path.normpath(game_dir))

    # ---------------- 顶部标题 ----------------
    root_lay = QtWidgets.QVBoxLayout(win)
    root_lay.setContentsMargins(16, 12, 16, 12)
    root_lay.setSpacing(8)

    head = QtWidgets.QHBoxLayout()
    lbl_title = QtWidgets.QLabel("游戏去码工具 v6")
    lbl_title.setObjectName("title")
    lbl_sub = QtWidgets.QLabel("galgame-demosaic 便携版 · 只读扫描 → 白名单修补 → 自动备份 / 可回滚")
    lbl_sub.setObjectName("subtitle")
    head.addWidget(lbl_title)
    head.addWidget(lbl_sub, 0, Qt.AlignBottom)
    head.addStretch(1)
    root_lay.addLayout(head)

    # ---------------- 路径卡片 ----------------
    path_card = QtWidgets.QFrame()
    path_card.setObjectName("card")
    pc_lay = QtWidgets.QGridLayout(path_card)
    pc_lay.setContentsMargins(14, 12, 14, 10)
    pc_lay.setHorizontalSpacing(8)
    pc_lay.setVerticalSpacing(8)

    lbl_g = QtWidgets.QLabel("游戏目录")
    lbl_g.setFixedWidth(76)
    ent_game = QtWidgets.QLineEdit()
    ent_game.setPlaceholderText("选择含游戏 exe / *_Data 的根目录，例如 D:\\Games\\SomeGame")
    btn_game = QtWidgets.QPushButton("浏览…")
    pc_lay.addWidget(lbl_g, 0, 0)
    pc_lay.addWidget(ent_game, 0, 1)
    pc_lay.addWidget(btn_game, 0, 2)

    lbl_o = QtWidgets.QLabel("输出根目录")
    lbl_o.setFixedWidth(76)
    ent_out = QtWidgets.QLineEdit()
    ent_out.setPlaceholderText("可留空，默认使用：" + default_out_root())
    btn_out = QtWidgets.QPushButton("浏览…")
    pc_lay.addWidget(lbl_o, 1, 0)
    pc_lay.addWidget(ent_out, 1, 1)
    pc_lay.addWidget(btn_out, 1, 2)

    lbl_out_hint = QtWidgets.QLabel("")
    lbl_out_hint.setObjectName("hint")
    pc_lay.addWidget(lbl_out_hint, 2, 0, 1, 3)
    root_lay.addWidget(path_card)

    def out_root_of():
        base = ent_out.text().strip()
        if not base:
            base = default_out_root()
        else:
            base = os.path.expanduser(base)
            if not os.path.isabs(base):
                base = os.path.join(os.path.expanduser("~"), base)
        return os.path.abspath(base)

    def game_out_dir():
        g = ent_game.text().strip()
        if not g:
            return ""
        return os.path.join(out_root_of(), game_name(g))

    def refresh_out_hint(*_):
        g = ent_game.text().strip()
        if g:
            lbl_out_hint.setText("本次输出将保存到：" + game_out_dir())
        else:
            lbl_out_hint.setText("留空则使用默认输出根目录：" + default_out_root())

    def browse_game():
        start = ent_game.text().strip() or os.path.expanduser("~")
        d = QtWidgets.QFileDialog.getExistingDirectory(win, "选择游戏根目录（含游戏 exe / *_Data 的文件夹）", start)
        if d:
            ent_game.setText(os.path.normpath(d))
            refresh_out_hint()

    def browse_out():
        start = ent_out.text().strip() or os.path.expanduser("~")
        d = QtWidgets.QFileDialog.getExistingDirectory(win, "选择输出根目录（报告、备份、补丁日志放在这里的 <游戏名> 子文件夹）", start)
        if d:
            ent_out.setText(os.path.normpath(d))
            refresh_out_hint()

    ent_game.textChanged.connect(refresh_out_hint)
    ent_out.textChanged.connect(refresh_out_hint)
    btn_game.clicked.connect(browse_game)
    btn_out.clicked.connect(browse_out)
    refresh_out_hint()

    # ---------------- 步骤按钮 ----------------
    step_card = QtWidgets.QFrame()
    step_card.setObjectName("card")
    sc_lay = QtWidgets.QHBoxLayout(step_card)
    sc_lay.setContentsMargins(14, 10, 14, 10)
    sc_lay.setSpacing(8)

    def make_btn(text, cmd, accent=False):
        b = QtWidgets.QPushButton(text)
        if accent:
            b.setObjectName("accent")
        b.clicked.connect(cmd)
        action_buttons.append(b)
        return b

    sc_lay.addWidget(make_btn("① 只读体检", lambda: on_triage()))
    sc_lay.addWidget(make_btn("② 扫描候选", lambda: on_scan()))
    sc_lay.addWidget(make_btn("打开输出文件夹", lambda: open_output_dir()))
    sc_lay.addStretch(1)
    sc_lay.addWidget(make_btn("使用说明", lambda: show_help()))
    root_lay.addWidget(step_card)

    # ---------------- 候选列表 ----------------
    cand_card = QtWidgets.QFrame()
    cand_card.setObjectName("card")
    cc_lay = QtWidgets.QVBoxLayout(cand_card)
    cc_lay.setContentsMargins(14, 10, 14, 10)
    cc_lay.setSpacing(8)

    cand_head = QtWidgets.QHBoxLayout()
    lbl_cand = QtWidgets.QLabel("③ 候选列表（先点“② 扫描候选”；勾选“选”列里要修补的条目，默认全不选）")
    lbl_cand.setObjectName("section")
    cand_head.addWidget(lbl_cand)
    cand_head.addStretch(1)
    btn_clear = QtWidgets.QPushButton("清空勾选")
    btn_selall = QtWidgets.QPushButton("全选自动候选")
    btn_clear.clicked.connect(lambda: select_all_auto(False))
    btn_selall.clicked.connect(lambda: select_all_auto(True))
    cand_head.addWidget(btn_clear)
    cand_head.addWidget(btn_selall)
    cc_lay.addLayout(cand_head)

    table = QtWidgets.QTableWidget(0, 6)
    table.setHorizontalHeaderLabels(["选", "类型 / 动作", "相对路径", "PathID", "依据", "名称 / 属性"])
    table.verticalHeader().setVisible(False)
    table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
    table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
    table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
    table.setAlternatingRowColors(False)
    table.setShowGrid(True)
    hh = table.horizontalHeader()
    hh.setSectionResizeMode(0, QtWidgets.QHeaderView.Fixed)
    hh.setSectionResizeMode(1, QtWidgets.QHeaderView.Fixed)
    hh.setSectionResizeMode(2, QtWidgets.QHeaderView.Interactive)
    hh.setSectionResizeMode(3, QtWidgets.QHeaderView.Fixed)
    hh.setSectionResizeMode(4, QtWidgets.QHeaderView.Interactive)
    hh.setSectionResizeMode(5, QtWidgets.QHeaderView.Stretch)
    table.setColumnWidth(0, 44)
    table.setColumnWidth(1, 118)
    table.setColumnWidth(2, 210)
    table.setColumnWidth(3, 90)
    table.setColumnWidth(4, 210)
    table.verticalHeader().setDefaultSectionSize(28)
    cc_lay.addWidget(table, 1)
    root_lay.addWidget(cand_card, 1)

    # ---------------- 执行区 ----------------
    act_card = QtWidgets.QFrame()
    act_card.setObjectName("card")
    ac_lay = QtWidgets.QHBoxLayout(act_card)
    ac_lay.setContentsMargins(14, 10, 14, 10)
    ac_lay.setSpacing(8)

    chk_keep = QtWidgets.QCheckBox("colMask 保留第一个 15（keep-first）")
    ac_lay.addWidget(make_btn("④ 预演（不改文件）", lambda: on_apply(True)))
    ac_lay.addWidget(make_btn("⑤ 修补选中（先备份）", lambda: on_apply(False), accent=True))
    ac_lay.addWidget(make_btn("⑥ 回滚上次修补", lambda: on_rollback()))
    ac_lay.addWidget(chk_keep)
    ac_lay.addStretch(1)
    lbl_status = QtWidgets.QLabel("就绪")
    lbl_status.setObjectName("hint")
    ac_lay.addWidget(lbl_status)
    root_lay.addWidget(act_card)

    # ---------------- 日志 ----------------
    log_card = QtWidgets.QFrame()
    log_card.setObjectName("card")
    lc_lay = QtWidgets.QVBoxLayout(log_card)
    lc_lay.setContentsMargins(14, 10, 14, 10)
    lc_lay.setSpacing(6)
    lbl_log = QtWidgets.QLabel("运行日志")
    lbl_log.setObjectName("section")
    lc_lay.addWidget(lbl_log)
    log_box = QtWidgets.QTextEdit()
    log_box.setObjectName("log")
    log_box.setReadOnly(True)
    log_box.setMinimumHeight(150)
    log_box.setMaximumHeight(190)
    lc_lay.addWidget(log_box)
    root_lay.addWidget(log_card)

    # ---------------- 日志与线程 ----------------
    def append_log(text, kind="normal"):
        import html
        esc = html.escape(text).replace("\n", "<br>")
        if kind == "ok":
            color = "#86efac"
        elif kind == "err":
            color = "#fca5a5"
        elif kind == "info":
            color = "#93c5fd"
        else:
            color = "#e5e7eb"
        log_box.append('<span style="color:%s; white-space:pre-wrap;">%s</span>' % (color, esc))
        sb = log_box.verticalScrollBar()
        sb.setValue(sb.maximum())

    def set_busy(busy, status_text=""):
        state["busy"] = busy
        for b in action_buttons:
            b.setEnabled(not busy)
        lbl_status.setText(status_text or ("处理中…" if busy else "就绪"))

    def run_task(label, fn, tag=None):
        if state["busy"]:
            info_box("当前有任务正在运行，请稍候。")
            return
        set_busy(True, label + "…")
        append_log("\n▶ " + label + "\n", "info")

        def work():
            rc = 0
            writer = QueueWriter(bridge.log.emit)
            try:
                with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                    r = fn()
                if isinstance(r, int):
                    rc = r
            except SystemExit as e:
                rc = 0 if e.code is None else (e.code if isinstance(e.code, int) else 1)
            except Exception:
                rc = 1
                bridge.log.emit(traceback.format_exc())
            finally:
                writer.flush()
            bridge.done.emit({"label": label, "rc": rc, "tag": tag})

        threading.Thread(target=work, daemon=True).start()

    def on_bridge_log(text):
        append_log(text)

    def finish_task(info):
        label, rc, tag = info.get("label", ""), info.get("rc", 0), info.get("tag")
        set_busy(False, "就绪")
        if rc == 0:
            append_log("✔ %s 完成\n" % label, "ok")
        else:
            append_log("✘ %s 结束，退出码 %s（请查看上方日志）\n" % (label, rc), "err")
        if tag == "scan" and rc == 0:
            load_scan()
        elif tag == "triage" and rc == 0:
            append_log("体检报告：" + os.path.join(game_out_dir(), "triage.md") + "\n", "info")
        elif tag == "apply" and rc == 0:
            append_log("补丁日志：" + os.path.join(game_out_dir(), "patch_log.json") + "\n", "info")
        elif rc != 0 and tag == "apply":
            warn_box("修补未成功或回读校验失败（退出码 %s）。\n如已改动，脚本会自动用备份恢复；详情见日志。" % rc)

    bridge.log.connect(on_bridge_log)
    bridge.done.connect(finish_task, Qt.QueuedConnection)

    # ---------------- 动作实现 ----------------
    def require_game():
        g = ent_game.text().strip()
        if not g:
            warn_box("请先选择游戏根目录。")
            return None
        g = os.path.abspath(os.path.expanduser(g))
        if not os.path.isdir(g):
            warn_box("游戏目录不存在：\n" + g)
            return None
        if ent_game.text().strip() != g:
            ent_game.setText(g)
        return g

    def on_triage():
        g = require_game()
        if not g:
            return
        root_dir = out_root_of()
        os.makedirs(root_dir, exist_ok=True)
        run_task("只读体检", lambda: call_triage(g, root_dir), tag="triage")

    def on_scan():
        g = require_game()
        if not g:
            return
        out_dir = game_out_dir()
        os.makedirs(out_dir, exist_ok=True)
        state["out_dir"] = out_dir
        ns = argparse.Namespace(game_dir=g, out=out_dir)
        run_task("扫描候选", lambda: core.cmd_scan(ns), tag="scan")

    def load_scan():
        out_dir = game_out_dir()
        scan_path = os.path.join(out_dir, "scan.json")
        state["out_dir"] = out_dir
        if not os.path.isfile(scan_path):
            append_log("未找到 scan.json：" + scan_path + "\n", "err")
            return
        try:
            with open(scan_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            append_log("读取 scan.json 失败：%s\n" % e, "err")
            return
        state["items"] = data.get("items", [])
        state["checked"] = set()
        state["updating"] = True
        try:
            table.setRowCount(len(state["items"]))
            for idx, it in enumerate(state["items"]):
                auto = it.get("action") in AUTO_ACTIONS
                label = ACTION_LABEL.get(it.get("action"), str(it.get("type", "")) + "（手动）")
                vals = ["" if auto else "—", label, it.get("file", ""), str(it.get("path_id", "")),
                        it.get("evidence", ""), it.get("name", "")]
                for col, v in enumerate(vals):
                    item = QtWidgets.QTableWidgetItem(v)
                    item.setToolTip(v)
                    if col == 0 and auto:
                        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
                        item.setCheckState(Qt.Unchecked)
                    else:
                        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    if not auto:
                        item.setForeground(QtGui.QBrush(QtGui.QColor("#9ca3af")))
                    table.setItem(idx, col, item)
                if not auto:
                    for col in range(6):
                        table.item(idx, col).setForeground(QtGui.QBrush(QtGui.QColor("#9ca3af")))
        finally:
            state["updating"] = False
        auto_n = sum(1 for it in state["items"] if it.get("action") in AUTO_ACTIONS)
        manual_n = len(state["items"]) - auto_n
        append_log("已载入候选：可自动修补 %d 条，手动/参考 %d 条。\n" % (auto_n, manual_n), "info")
        if auto_n == 0:
            append_log("提示：没有可直接自动修补的候选。可打开输出目录里的 scan.md，按使用说明走 UABEA / 3Dmigoto / BepInEx 兜底路线。\n", "info")

    def on_item_changed(item):
        if state["updating"] or item.column() != 0:
            return
        idx = item.row()
        if idx < 0 or idx >= len(state["items"]):
            return
        it = state["items"][idx]
        if it.get("action") not in AUTO_ACTIONS:
            return
        if item.checkState() == Qt.Checked:
            state["checked"].add(idx)
        else:
            state["checked"].discard(idx)

    table.itemChanged.connect(on_item_changed)

    def select_all_auto(flag):
        state["updating"] = True
        try:
            state["checked"] = set()
            for idx, it in enumerate(state["items"]):
                if it.get("action") in AUTO_ACTIONS:
                    if flag:
                        state["checked"].add(idx)
                    table.item(idx, 0).setCheckState(Qt.Checked if flag else Qt.Unchecked)
        finally:
            state["updating"] = False

    def on_apply(dry):
        g = require_game()
        if not g:
            return
        out_dir = game_out_dir()
        scan_path = os.path.join(out_dir, "scan.json")
        if not os.path.isfile(scan_path):
            warn_box("还没有扫描结果，请先点“② 扫描候选”。")
            return
        if not state["checked"]:
            warn_box("请先在候选列表里勾选至少一条要修补的候选。")
            return
        idxs = sorted(state["checked"])
        ids = ",".join("%s#%s" % (state["items"][i]["file"], state["items"][i]["path_id"]) for i in idxs)
        if not dry:
            files = sorted({state["items"][i]["file"] for i in idxs})
            msg = ("即将修改 %d 处候选，涉及 %d 个文件：\n\n%s\n\n"
                   "修改前会自动备份到输出目录的 backup 文件夹，并在 patch_log.json 记录哈希，可一键回滚。\n"
                   "游戏正在运行的话请先退出。是否继续？") % (
                       len(idxs), len(files), "\n".join(files[:12]) + ("\n…" if len(files) > 12 else ""))
            if not confirm_box(msg, "继续修补", "取消"):
                return
        ns = argparse.Namespace(game_dir=g, scan=scan_path, dry_run=bool(dry), ids=ids,
                                file_substr=None, all_auto=False, keep_first=bool(chk_keep.isChecked()))
        run_task("预演（不改文件）" if dry else "修补选中候选", lambda: core.cmd_apply(ns), tag="dryrun" if dry else "apply")

    def on_rollback():
        out_dir = game_out_dir()
        patch = os.path.join(out_dir, "patch_log.json")
        if not os.path.isfile(patch):
            patch, _ = QtWidgets.QFileDialog.getOpenFileName(win, "选择 patch_log.json", out_dir, "patch_log (*.json);;所有文件 (*)")
            if not patch:
                return
        if not confirm_box("将按以下补丁日志把游戏文件还原为修改前的备份：\n%s\n\n是否继续？" % patch, "确认回滚", "取消"):
            return
        ns = argparse.Namespace(patch=patch, force=False)
        run_task("回滚上次修补", lambda: core.cmd_rollback(ns), tag="rollback")

    def open_output_dir():
        g = ent_game.text().strip()
        d = game_out_dir() if g else out_root_of()
        try:
            os.makedirs(d, exist_ok=True)
            QtGui.QDesktopServices.openUrl(QUrl.fromLocalFile(d))
        except Exception as e:
            warn_box("打开失败：%s" % e)

    def show_help():
        info_box(
            "推荐流程：\n\n"
            "1. 选择游戏根目录（含游戏 exe 和 *_Data 的文件夹）。\n"
            "2. 点“① 只读体检”：判断引擎、位数、BepInEx 状态，不会改游戏。\n"
            "3. 点“② 扫描候选”：只读扫描 Unity 资产，列出可自动修补的候选。\n"
            "4. 在列表里勾选“选”列中要修补的条目（默认全不选）。\n"
            "5. 先点“④ 预演（不改文件）”确认结果，再点“⑤ 修补选中（先备份）”。\n"
            "6. 进游戏确认画面；想还原就点“⑥ 回滚上次修补”。\n\n"
            "提示：\n"
            "· 实际修补必须勾选具体候选（白名单机制），脚本不会偷偷全改。\n"
            "· 灰色“手动”候选（如删 Mesh、清贴图）脚本不会自动处理，请按使用说明用 UABEA / 3Dmigoto / BepInEx。\n"
            "· 贴图本身画死的码（烘焙码）无法用本工具还原。\n"
            "· 修改前请退出游戏；路径尽量全英文更稳妥。", "使用说明")

    win.show()
    ret = app.exec()
    return int(ret) if isinstance(ret, int) else 0


if __name__ == "__main__":
    if len(sys.argv) > 1:
        sys.exit(cli_main(sys.argv))
    sys.exit(gui_main())