#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generic read-only triage for any local Unity/Unreal game before demosaic work.

Usage:
  python triage.py GAME_DIR [--tools TOOLS_DIR] [--out OUT_DIR] [--json]

Only reads GAME_DIR / TOOLS_DIR. Writes triage.md + triage.json to OUT_DIR.
Never modifies the game, BepInEx, or tools directories.
No game name or version is hardcoded; everything is derived from GAME_DIR.
"""
import argparse
import collections
import datetime
import json
import mmap
import os
import re
import struct
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# Local defaults for this machine; override with --tools/--out or env vars on other setups.
DEFAULT_TOOLS = os.environ.get("DEMOSAIC_TOOLS", "")
DEFAULT_OUT = os.environ.get("DEMOSAIC_OUT", os.path.join(os.path.expanduser("~"), "demosaic-output"))
MAX_SCAN_BYTES = 700 * 1024 * 1024
KEY_RE = re.compile(
    rb"(?i)demosaic|mosaic|censor|mozic|mozik|mazic|moza|" + "モザイク".encode("utf-8")
)
VIDEO_EXT = {".webm", ".mp4", ".m4v", ".avi", ".mov", ".mkv", ".ogv", ".wmv"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tga", ".psd", ".webp"}


def pe_machine(path: Path):
    try:
        with open(path, "rb") as f:
            head = f.read(64)
            if len(head) < 64 or head[:2] != b"MZ":
                return None
            off = struct.unpack_from("<I", head, 0x3C)[0]
            f.seek(off)
            sig = f.read(6)
            if len(sig) < 6 or sig[:4] != b"PE\0\0":
                return None
            return {0x8664: "x64", 0x014C: "x86", 0xAA64: "ARM64"}.get(
                struct.unpack_from("<H", sig, 4)[0], "unknown"
            )
    except OSError:
        return None


def read_text(path: Path, limit=None):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(limit) if limit else f.read()
    except OSError:
        return ""


def detect_versions(log_text: str, data_dir: Path | None):
    info = {}
    m = re.search(r"BepInEx\s+([0-9][\w.\-+]*)", log_text or "")
    info["bepinex_log_version"] = m.group(1) if m else None
    m = re.search(r"Running under Unity\s+([^\r\n]+)", log_text or "")
    info["unity"] = m.group(1).strip() if m else None
    m = re.search(r"Runtime version:\s*([^\r\n]+)", log_text or "")
    info["runtime"] = m.group(1).strip() if m else None
    if not info["unity"] and data_dir:
        for name in ("globalgamemanagers", "globalgamemanagers.assets"):
            p = data_dir / name
            if p.is_file() and p.stat().st_size <= 50 * 1024 * 1024:
                raw = p.read_bytes()
                m = re.search(rb"\b(20\d\d\.\d+\.\d+[abfp]\d+)\b", raw)
                if m:
                    info["unity"] = m.group(1).decode("ascii", "replace")
                    break
    loaded = []
    for m in re.finditer(r"Info\s*:\s*BepInEx\]\s+Loading \[([^\]]+)\]", log_text or ""):
        loaded.append(m.group(1))
    info["loaded_from_log"] = loaded
    return info


def candidate_assets(game_dir: Path, data_dir: Path | None):
    out = []
    seen = set()

    def add(p: Path, why: str):
        try:
            rp = p.resolve()
        except OSError:
            return
        key = str(rp).lower()
        if key in seen or not p.is_file():
            return
        try:
            size = p.stat().st_size
        except OSError:
            return
        if size == 0 or size > MAX_SCAN_BYTES:
            return
        seen.add(key)
        out.append({"path": p, "rel": os.path.relpath(p, game_dir), "size": size, "why": why})

    roots = []
    if data_dir:
        roots.append(data_dir)
    roots.append(game_dir)
    for root in roots:
        try:
            entries = sorted(root.iterdir())
        except OSError:
            continue
        for p in entries:
            if not p.is_file():
                continue
            n = p.name.lower()
            if n.endswith((".ress", ".resource", ".dll", ".exe", ".pdb", ".json", ".txt")):
                continue
            is_named = bool(
                re.match(r"^(globalgamemanagers(\.assets)?|level\d+|resources\.assets|sharedassets\d+\.assets)$", n)
            )
            is_container = n.endswith((".assets", ".unity3d", ".bundle", ".dat", ".bytes"))
            if is_named or is_container:
                add(p, "data")
    if data_dir:
        streaming = data_dir / "StreamingAssets"
        if streaming.is_dir():
            for dirpath, _dirs, files in os.walk(streaming):
                depth = len(Path(dirpath).relative_to(streaming).parts)
                if depth > 3:
                    continue
                for fn in files:
                    low = fn.lower()
                    if low.endswith((".unity3d", ".bundle", ".assets", ".bytes")) or (
                        low.endswith(".dat") and "shader" in low
                    ):
                        add(Path(dirpath) / fn, "streaming-container")
    return out


def scan_file(p: Path):
    counts = collections.Counter()
    contexts = []
    seen_ctx = set()
    try:
        with open(p, "rb") as f:
            mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                for m in KEY_RE.finditer(mm):
                    kw = m.group(0).decode("utf-8", "replace").lower()
                    counts[kw] += 1
                    if len(seen_ctx) < 80:
                        s = max(0, m.start() - 100)
                        e = min(len(mm), m.end() + 100)
                        raw = mm[s:e]
                        txt = re.sub(rb"[^\x20-\x7e]", b" ", raw).decode("ascii")
                        txt = re.sub(r"\s+", " ", txt).strip()
                        if txt and txt not in seen_ctx:
                            seen_ctx.add(txt)
                            contexts.append(txt)
            finally:
                mm.close()
    except (OSError, ValueError) as exc:
        return None, str(exc)
    return {"counts": dict(counts), "contexts": contexts}, None


def walk_media(base: Path):
    exts = collections.Counter()
    sizes = collections.Counter()
    video_dirs = collections.Counter()
    total = 0
    for dirpath, _dirs, files in os.walk(base):
        for fn in files:
            ext = os.path.splitext(fn)[1].lower()
            try:
                sz = (Path(dirpath) / fn).stat().st_size
            except OSError:
                continue
            exts[ext or "(none)"] += 1
            sizes[ext or "(none)"] += sz
            total += sz
            if ext in VIDEO_EXT:
                rel = Path(dirpath).relative_to(base)
                if len(rel.parts) >= 1:
                    video_dirs["/".join(rel.parts[:2])] += 1
    return {
        "total_bytes": total,
        "counts": dict(exts.most_common()),
        "bytes": dict(sizes.most_common()),
        "video_by_dir": dict(video_dirs.most_common(30)),
    }


def inspect_tools(tools: Path | None):
    if not tools or not tools.is_dir():
        return {"exists": False, "items": []}
    items = []
    try:
        entries = sorted(tools.iterdir())
    except OSError:
        entries = []
    for d in entries:
        if not d.is_dir() or d.name.startswith("."):
            continue
        try:
            files = sorted(x.name for x in d.iterdir() if x.is_file())
        except OSError:
            files = []
        exes = [x for x in files if x.lower().endswith(".exe")]
        zips = [x for x in files if x.lower().endswith(".zip")]
        docs = [x for x in files if x.lower().endswith((".doc", ".docx", ".pdf", ".md", ".txt"))]
        items.append({"dir": d.name, "exe": exes[:8], "zips": zips[:20], "docs": docs[:20], "file_count": len(files)})
    return {"exists": True, "items": items}


def detect_unreal(game_dir: Path, main_exe: Path | None):
    markers = []
    if (game_dir / "Engine").is_dir():
        markers.append("Engine/")
    for pat in ("*.pak", "*.ucas", "*.utoc"):
        if any(game_dir.glob(pat)):
            markers.append(pat)
            break
    try:
        for cd in game_dir.iterdir():
            if not cd.is_dir() or not cd.name.lower().endswith("_content"):
                continue
            paks = cd / "Paks"
            if paks.is_dir():
                markers.append(cd.name + "/Paks")
                break
    except OSError:
        pass
    if main_exe and re.search(r"-(Win64|Win32)-Shipping\.exe$", main_exe.name, re.I):
        markers.append(main_exe.name)
    return sorted(set(markers))


def fmt_size(n: int):
    v = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024 or unit == "TB":
            return f"{v:.1f}{unit}"
        v /= 1024
    return f"{n}B"


def build_report(game_dir: Path, tools_dir: Path | None, result):
    L = []
    L.append(f"# 去码体检报告：{result['game']['name']}")
    L.append("")
    L.append(f"- 生成时间：{result['generated_at']}")
    L.append(f"- 游戏目录：`{game_dir}`")
    L.append("- 性质：只读静态体检；未修改游戏或工具目录。结论是线索，需结合游戏内目视与实测。")
    L.append("")
    L.append("## 1. 引擎与框架")
    L.append("")
    g = result["game"]
    L.append(f"- 主程序：`{g['main_exe']}`（{g['pe']}）")
    L.append(f"- 引擎：**{g['engine']}**（Unreal 标记：{', '.join(g.get('unreal_markers', [])) or '无'}）")
    L.append(f"- 脚本后端：**{g['backend']}**")
    L.append(f"- Unity 版本（日志/资产推断）：{g['unity'] or '未识别'}")
    L.append(f"- 数据目录：`{g['data_dir'] or '未找到'}`")
    L.append("")
    L.append("## 2. BepInEx 状态")
    L.append("")
    b = result["bepinex"]
    L.append(f"- 已安装：**{'是' if b['installed'] else '否'}**；日志版本：{b['version'] or '未知'}；运行时：{b['runtime'] or '未知'}")
    L.append(f"- 日志里已加载插件：{', '.join(b['loaded_from_log']) or '无/未解析到'}")
    L.append(f"- plugins 下现有 DLL：{', '.join(b['dlls']) or '无'}")
    L.append(f"- `config/demosaic.cfg` 已存在：{'是' if b['demosaic_cfg'] else '否'}")
    if b.get("translation_conflicts"):
        L.append(f"- ⚠ 旧式翻译组件冲突线索：{', '.join(b['translation_conflicts'])}（ReiPatcher / 旧 XUnity 与 BepInEx 可能冲突，按 SKILL.md §5.4 处理）")
    if g.get("path_warnings"):
        for w in g["path_warnings"]:
            L.append(f"- ⚠ 路径提示：{w}")
    L.append("")
    L.append("## 3. 资产关键词命中的静态线索")
    L.append("")
    scans = result["scans"]
    hit = [s for s in scans if s.get("counts")]
    L.append(f"扫描候选文件 {len(scans)} 个，命中关键词 {len(hit)} 个。关键词：demosaic / mosaic / censor / moza / mozic / mozik / mazic / モザイク。")
    L.append("")
    if hit:
        L.append("| 文件 | 大小 | 命中次数 |")
        L.append("|---|---|---|")
        for s in hit:
            cnt = ", ".join(f"{k}×{v}" for k, v in s["counts"].items())
            L.append(f"| `{s['rel']}` | {fmt_size(s['size'])} | {cnt} |")
        L.append("")
        L.append("### 上下文样本（每文件最多列 16 条）")
        L.append("")
        for s in hit:
            L.append(f"**`{s['rel']}`**")
            L.append("```text")
            for c in s["contexts"][:16]:
                L.append(c)
            L.append("```")
            L.append("")
    else:
        L.append("候选文件中没有命中。可能：命名特殊（试 pixel/moz 等变体）、资产在未扫描的 bundle/加密容器、或码是烘焙的。")
        L.append("")
    if result["scan_errors"]:
        L.append("扫描失败/跳过：" + "；".join(f"{e['rel']} ({e['error']})" for e in result["scan_errors"]))
        L.append("")
    L.append("## 4. StreamingAssets 媒体统计")
    L.append("")
    m = result["media"]
    if m:
        L.append(f"- 总计：{fmt_size(m['total_bytes'])}")
        L.append("- 按扩展名：" + "，".join(f"{k} ×{v} ({fmt_size(m['bytes'].get(k, 0))})" for k, v in m["counts"].items()))
        if m["video_by_dir"]:
            L.append("- 视频分布（前 30）：" + "，".join(f"{k} ×{v}" for k, v in m["video_by_dir"].items()))
        L.append("- 提醒：视频/图片可能只是过场；若游戏内带码场景本身就是这些视频/图片，则属于烘焙码，运行时去码手段拿不回原始画面（只能重绘或替换，不算还原）。")
    else:
        L.append("无 StreamingAssets 目录。")
    L.append("")
    L.append("## 5. 工具箱盘点")
    L.append("")
    t = result["tools"]
    if t["exists"]:
        for it in t["items"]:
            bits = []
            if it["exe"]:
                bits.append("exe: " + ", ".join(it["exe"]))
            if it["zips"]:
                bits.append("zips: " + ", ".join(it["zips"]))
            if it["docs"]:
                bits.append("docs: " + ", ".join(it["docs"]))
            L.append(f"- `{it['dir']}` — " + ("；".join(bits) if bits else f"{it['file_count']} 个顶层文件"))
    else:
        L.append("工具目录不存在或未传入。")
    L.append("")
    L.append("## 6. 机器初判（待实测）")
    L.append("")
    for line in result["conclusion"]:
        L.append(f"- {line}")
    L.append("")
    L.append("## 7. 下一步")
    L.append("")
    for line in result["next_steps"]:
        L.append(f"- {line}")
    L.append("")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description="Generic read-only demosaic triage for any local Unity/Unreal game")
    ap.add_argument("game_dir", help="any game root directory (contains the game exe / *_Data / Engine etc.)")
    ap.add_argument("--tools", default=DEFAULT_TOOLS, help="demosaic toolbox dir (default: env DEMOSAIC_TOOLS; optional)")
    ap.add_argument("--out", default=DEFAULT_OUT, help="output root (default: env DEMOSAIC_OUT or ~/demosaic-output)")
    ap.add_argument("--json", action="store_true", help="print JSON result to stdout")
    args = ap.parse_args()

    game_dir = Path(args.game_dir).expanduser().resolve()
    if not game_dir.is_dir():
        print(f"ERROR: game dir not found: {game_dir}", file=sys.stderr)
        return 2
    tools_dir = Path(args.tools).expanduser().resolve() if args.tools else None
    out_dir = Path(args.out).expanduser().resolve() / game_dir.name
    out_dir.mkdir(parents=True, exist_ok=True)

    root_exes = sorted(
        p for p in game_dir.iterdir()
        if p.is_file() and p.suffix.lower() == ".exe"
        and not p.name.lower().startswith(("unitycrashhandler", "unityplayer", "mono", "bepinex"))
    )
    main_exe = root_exes[0] if root_exes else None
    pe = pe_machine(main_exe) if main_exe else None
    if not pe and (game_dir / "GameAssembly.dll").is_file():
        pe = pe_machine(game_dir / "GameAssembly.dll")

    data_dirs = sorted(p for p in game_dir.iterdir() if p.is_dir() and p.name.endswith("_Data"))
    data_dir = None
    if main_exe:
        want = main_exe.stem + "_Data"
        data_dir = next((p for p in data_dirs if p.name.lower() == want.lower()), None)
    if data_dir is None and data_dirs:
        data_dir = data_dirs[0]

    unreal_markers = detect_unreal(game_dir, main_exe)
    has_unity = bool(
        data_dirs
        or (game_dir / "UnityPlayer.dll").is_file()
        or (game_dir / "GameAssembly.dll").is_file()
        or (game_dir / "MonoBleedingEdge").is_dir()
    )
    if unreal_markers and not has_unity:
        engine = "Unreal"
        backend = "Unreal"
    elif (game_dir / "GameAssembly.dll").is_file() or (data_dir and (data_dir / "il2cpp_data").is_dir()):
        engine = "Unity"
        backend = "IL2CPP"
    elif (game_dir / "MonoBleedingEdge").is_dir() or (data_dir and (data_dir / "Managed" / "Assembly-CSharp.dll").is_file()):
        engine = "Unity"
        backend = "Mono"
    else:
        engine = "Unity" if data_dirs else "Unknown"
        backend = "unknown/非 Unity 或已裁切"

    path_warnings = []
    raw_path = str(game_dir)
    if any(ord(ch) > 127 for ch in raw_path):
        path_warnings.append("路径含非 ASCII 字符（中文等），BepInEx/部分工具可能异常，建议复制到全英文短路径。")
    if " " in raw_path:
        path_warnings.append("路径含空格，BepInEx/部分命令行工具可能异常，建议复制到无空格路径。")

    bep_dir = game_dir / "BepInEx"
    log_path = bep_dir / "LogOutput.log"
    log_text = read_text(log_path) if log_path.is_file() else ""
    versions = detect_versions(log_text, data_dir)
    dlls = []
    if bep_dir.is_dir():
        for dirpath, _dirs, files in os.walk(bep_dir / "plugins"):
            for fn in files:
                if fn.lower().endswith(".dll"):
                    dlls.append(os.path.relpath(os.path.join(dirpath, fn), str(bep_dir / "plugins")))
    translation_conflicts = []
    for dname in ("AutoTranslator", "ReiPatcher"):
        if (game_dir / dname).is_dir():
            translation_conflicts.append(dname + "/")
    managed = data_dir / "Managed" if data_dir else None
    if managed and managed.is_dir():
        try:
            for child in managed.iterdir():
                low = child.name.lower()
                if child.is_file() and (
                    low == "reipatcher.exe" or low.startswith("xunity.") or low in ("exini.dll", "0harmony.dll")
                ):
                    translation_conflicts.append("Managed/" + child.name)
        except OSError:
            pass
    bep = {
        "installed": bep_dir.is_dir(),
        "log_present": log_path.is_file(),
        "version": versions["bepinex_log_version"],
        "runtime": versions["runtime"],
        "loaded_from_log": versions["loaded_from_log"],
        "dlls": sorted(dlls),
        "demosaic_cfg": (bep_dir / "config" / "demosaic.cfg").is_file(),
        "translation_conflicts": sorted(set(translation_conflicts)),
    }

    scans = []
    scan_errors = []
    candidates = candidate_assets(game_dir, data_dir)
    for c in candidates:
        res, err = scan_file(c["path"])
        if err:
            scan_errors.append({"rel": c["rel"], "error": err})
            continue
        scans.append({
            "rel": c["rel"], "size": c["size"], "why": c["why"],
            "counts": res["counts"], "contexts": res["contexts"],
        })

    media = None
    if data_dir and (data_dir / "StreamingAssets").is_dir():
        media = walk_media(data_dir / "StreamingAssets")
    tools = inspect_tools(tools_dir)

    combined = " ".join(ctx for s in scans for ctx in s["contexts"])
    runtime_hints = []
    for token in ["Custom/", "Feature", "RendererFeature", "Renderer", "Shader", "Driver", "Behaviour", "MosaicSource", "MosaicDisplay", "MosaicSwitch"]:
        if token in combined:
            runtime_hints.append(token)
    conclusion = []
    next_steps = []
    if backend == "Unreal":
        conclusion.append("检测到 Unreal 引擎迹象，不是 Unity 资产结构：首选路线 B（3Dmigoto 渲染层跳过），不要套用 UABEA 改 Unity assets 的步骤。")
        next_steps.append("确认游戏以 DX11 运行（-dx11 或游戏配置），按位数安装 3Dmigoto 到主 exe 同级；小键盘 7/8、/、* 或 1/2、4/5 找纹理/Shader hash，写 TextureOverride/ShaderOverride + handling=skip。")
        next_steps.append("参考 references/unreal-3dmigoto.md 的模板；示例 hash 仅适用于对应游戏版本，不要盲抄。")
    elif runtime_hints:
        conclusion.append("发现运行时渲染线索（上下文含 " + "、".join(runtime_hints) + "）：马赛克很可能是运行时 Shader / RendererFeature / 组件绘制的。按本 skill 优先级走路线 A：用 AssetStudio/AssetRipper 定位具体资产，再用 UABEA 静态定点修改（只改目标 Shader/Material/Mesh/贴图，不注入 DLL、无常驻开销）。")
        next_steps.append("优先路线 A（静态定点修改）：备份目标 .assets/.dat；用 AssetStudio（不行换 AssetRipper）只加载 *_Data，搜 mosaic/censor/mos/moz/pixel 等，结合本报告命中的文件与上下文定位 Shader/Material/Mesh/贴图的文件名、Path ID、类型、Size。")
        next_steps.append("按 SKILL.md §3 操作：Shader 导出 dump 后把 colMask 的 val 15→0；Material 可试 _BlockSize 改 0.1；独立 Mesh/Material 可 Remove；贴图型单独处理。先小范围验证，破图或崩溃就还原备份。")
        next_steps.append("只有路线 A 无法定位/修改或改后仍有残留时，才考虑路线 B（3Dmigoto 渲染层跳过）或路线 C（BepInEx 插件最后保底）；插件会增加常驻占用且可能误杀/破图，使用前先征得用户同意并备份。")
    elif any(s.get("counts") for s in scans):
        conclusion.append("发现 Mosaic/Censor 相关资产名，但仅凭字符串无法区分运行时码、独立马赛克模型还是烘焙贴图。")
        next_steps.append("先按 SKILL.md 第 2 节日视判断（转视角马赛克是否独立/变化）；仍偏运行时则按路线 A 静态定点修改：用 AssetStudio/AssetRipper 定位后用 UABEA 改。")
    else:
        conclusion.append("候选中未命中常见关键词；可能命名特殊、资产在未扫描容器中，或码已烘焙。")
        next_steps.append("按 SKILL.md 第 2 节判断类型；用 AssetStudio/AssetRipper 扩大关键词（pixel、moz、censor 等）检查 Texture2D 与 VideoClip。")
    if media and any(k in VIDEO_EXT for k in media["counts"]):
        vids = sum(v for k, v in media["counts"].items() if k in VIDEO_EXT)
        vbytes = sum(v for k, v in media["bytes"].items() if k in VIDEO_EXT)
        conclusion.append(f"StreamingAssets 有 {vids} 个视频文件（{fmt_size(vbytes)}）：若带码场景就是播片，那部分码是烘焙的，运行时去码手段去不掉。")
        next_steps.append("对照游戏内表现：若某场景就是纯播片且画面与视频一致，把该部分标记为烘焙码，不承诺还原。")
    if backend == "IL2CPP" and bep["installed"]:
        next_steps.append("仅当确定走路线 C 保底插件时：后端是 IL2CPP 且已有 BepInEx，只用 IL2CPP net6 版 DLL，不要放 Mono 版或 pre.1 版；能用路线 A 静态修改就不要装插件。")
    if bep.get("translation_conflicts"):
        next_steps.append("发现旧式 ReiPatcher / AutoTranslator 组件：与 BepInEx 二选一，按 SKILL.md §5.4 移除或改用 XUnity.AutoTranslator 的 BepInEx 版。")
    if path_warnings:
        next_steps.append("游戏路径含中文或空格：对 BepInEx/插件/部分工具不友好，必要时复制到全英文无空格短路径再试。")

    result = {
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "game": {
            "name": game_dir.name, "path": str(game_dir),
            "main_exe": main_exe.name if main_exe else None, "pe": pe,
            "engine": engine, "unreal_markers": unreal_markers,
            "path_warnings": path_warnings,
            "backend": backend, "unity": versions["unity"],
            "data_dir": data_dir.name if data_dir else None,
        },
        "bepinex": bep, "scans": scans, "scan_errors": scan_errors,
        "media": media, "tools": tools,
        "runtime_hints": runtime_hints, "conclusion": conclusion, "next_steps": next_steps,
    }
    md = build_report(game_dir, tools_dir, result)
    md_path = out_dir / "triage.md"
    json_path = out_dir / "triage.json"
    md_path.write_text(md, encoding="utf-8")
    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"Report: {md_path}")
        print(f"JSON:   {json_path}")
        print(f"engine={engine} backend={backend} pe={pe} hits={sum(1 for s in scans if s.get('counts'))}/{len(scans)} runtime_hints={runtime_hints}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


