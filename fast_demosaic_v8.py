#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fast_demosaic v8 — UnityPy 去码扫描/修补（白名单候选 + 同对象批量写 + 安全事务日志版）。

用法：
  python fast_demosaic_v8.py scan  GAME_DIR [--out OUT]
  python fast_demosaic_v8.py apply GAME_DIR --scan scan.json --dry-run
  python fast_demosaic_v8.py apply GAME_DIR --scan scan.json --ids "<候选id>;..."
  python fast_demosaic_v8.py apply GAME_DIR --scan scan.json --all-auto
  python fast_demosaic_v8.py rollback --patch patch_log.json [--force]

v8 相比 v7（按 v7 审计报告修复）：
  1. [P0] 替换原文件前不再覆盖 patch_log.json：pending 只写独立 journal；
     只有 os.replace 成功并留下有效修补后，才把批次日志与 latest 指针原子更新。
     替换前失败记为 failed_before_replace、applied 只统计 status=applied，旧 latest 保持不变。
  2. [P1] 不再复制整份 247MB 到输出目录 tmp_work_*：直接从内存 BytesIO 读取原文件，
     保存到目标旁临时文件后原子替换；操作结束后输出目录不留工作副本。
  3. [P1] 批次日志记录 output_root；rollback 兼容 patch_logs/<批次>.json 与 patch_log.json，
     相对备份路径按输出根解析；同时兼容旧版绝对路径日志。
  4. [P1/P2] 材质白名单要求马赛克上下文：_BlockRatio/_CellSize/_BlockSize 等弱名属性
     只有材质名或 Shader 名含 mosaic/censor 等上下文时才自动，否则降级手动。
  5. [P2] Shader 专项修补后重扫文案显示“已是目标值”，不再显示“结构不符”；
     GUI 按屏幕可用工作区自适应窗口大小（由 launcher v8 处理）。
  6. v7 已有：同对象多属性一次读写；按候选 id 精确选择；白名单与 Shader 专项；
     跳过/拒绝/回滚失败返回退出码 2。
"""
import argparse
import datetime
import gc
import hashlib
import io
import json
import math
import os
import random
import re
import shutil
import stat
import struct
import sys
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_OUT = os.environ.get("DEMOSAIC_OUT", os.path.join(os.path.expanduser("~"), "demosaic-output"))
VERSION = "8.0"
EXTS = (".assets", ".unity3d", ".dat", ".bundle")
MAX_BYTES = 800 * 1024 * 1024
SKIP_DIRS = {"bepinex", "monobleedingedge", "autotranslator", "reipatcher"}
KW = re.compile(r"(mosaic|moza|mozic|mozik|mazic|mozaiku|mozaik|censor|demosaic|pixelate|モザイク)", re.I)
STRONG_FLOAT_KW = re.compile(r"(mosaic|censor|pixelate|demosaic|moza)", re.I)
# 只匹配 _CellSize / _BlockSize / _CellDensity 这类属性，避免 _UseClippingCanceller 被 cell 子串误命中
WEAK_FLOAT_KW = re.compile(r"^_?(?:cell|block)(?:size|density|width|height|scale)?$", re.I)
BENIGN = {"pixelsnap", "_stencilcomp", "_stencilop", "_stencilreadmask", "_stencilwritemask"}
# 即使属性名含 mosaic/censor，只要带这些语义片段就绝不自动改（模板/颜色/开关/遮罩/显示尺寸等）
RISK_PROP_RE = re.compile(r"(stencil|ref$|ref_|color|colour|mode|enable|keyword|opacity|offset|mask|longside|displayscale)", re.I)
V15 = struct.pack("<f", 15.0)
ZERO4 = struct.pack("<f", 0.0)

# ---------------------------------------------------------------------------
# v8 自动修补白名单：键为属性名小写；只有登记在表里的属性才允许自动修改
# ---------------------------------------------------------------------------
MATERIAL_AUTO_RULES = {
    "_blockratio": dict(prop="_BlockRatio", target=0.0001, require_context=True,
                        desc="马赛克块比例 / 密度下限（需材质/Shader 含 mosaic/censor 上下文）"),
    "_mosaicsize": dict(prop="_MosaicSize", target=0.001, require_context=True,
                        desc="马赛克尺寸（近似归零；属性名自带 mosaic 上下文）"),
    "_cellsize": dict(prop="_CellSize", target=0.001, require_context=True,
                      desc="马赛克格子尺寸（近似归零；需材质/Shader 含 mosaic/censor 上下文）"),
    "_blocksize": dict(prop="_BlockSize", target=0.001, require_context=True,
                       desc="马赛克块尺寸（近似归零；需材质/Shader 含 mosaic/censor 上下文）"),
}

# Shader 专项规则白名单：Shader 名精确匹配才启用
SHADER_BLOCKRATIO_RULES = {
    "Custom/MosaicCensorSimple": dict(
        prop="_BlockRatio", def_new=0.0001, clamp_old=0.01, clamp_new=0.0001,
        desc="Custom/MosaicCensorSimple：改 _BlockRatio 默认值，并解压 LZ4 字节码把 0.01 下限改 0.0001"),
}

AUTO_ACTIONS = ("material_float", "material_int", "shader_colmask", "shader_blockratio")


def _canon_id(text):
    return (text or "").strip().replace("\\", "/")


def _make_id(rel, path_id, action, key):
    return "%s#%s#%s#%s" % (_canon_id(rel), path_id, action, key)


def _fmt_num(v):
    try:
        f = float(v)
        if f != 0 and abs(f) < 1e-3:
            return "%.6g" % f
        return ("%.6f" % f).rstrip("0").rstrip(".") if f != int(f) else str(int(f))
    except Exception:
        return str(v)


def _material_context_ok(material_name, shader_name, prop):
    """弱名属性必须有马赛克上下文，避免在其它游戏误改 UI/布局材质。"""
    text = " ".join(x or "" for x in (material_name, shader_name, prop))
    return bool(KW.search(text))


def _material_rule_for(item):
    """校验一个 material_* 候选是否属于 v8 白名单规则；返回规则 dict 或 None。"""
    if not isinstance(item, dict):
        return None
    if item.get("action") not in ("material_float", "material_int"):
        return None
    rule = MATERIAL_AUTO_RULES.get(str(item.get("prop", "")).lower())
    if not rule:
        return None
    if str(item.get("prop")) != rule["prop"]:
        return None
    if rule.get("require_context"):
        if not _material_context_ok(item.get("material_name"), item.get("shader_name"), item.get("prop")):
            return None
    try:
        if abs(float(item.get("target")) - float(rule["target"])) > 1e-9:
            return None
    except Exception:
        return None
    if item.get("action") == "material_int" and not item.get("is_int"):
        return None
    if item.get("action") == "material_float" and item.get("is_int"):
        return None
    return rule


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def find_assets(root):
    out = []
    for dp, dn, fn in os.walk(root):
        dn[:] = [d for d in dn if d.lower() not in SKIP_DIRS]
        for f in fn:
            if f.lower().endswith(EXTS):
                p = os.path.join(dp, f)
                try:
                    sz = os.path.getsize(p)
                except OSError:
                    continue
                if 256 <= sz <= MAX_BYTES:
                    out.append((p, sz))
    out.sort(key=lambda x: x[1])
    return out


def _iter_pairs(arr):
    """兼容 typetree 中 pair 的 dict/list 两种结构。"""
    for i, it in enumerate(arr or []):
        if isinstance(it, dict):
            yield i, it.get("first"), it.get("second"), it
        else:
            try:
                yield i, it[0], it[1], it
            except Exception:
                continue


def _set_pair_value(container, index, raw, value):
    if isinstance(raw, dict):
        raw["second"] = value
    else:
        container[index] = (raw[0], value)


def _get_shader_name(obj):
    try:
        tree = obj.read_typetree()
        pf = tree.get("m_ParsedForm") or {}
        nm = pf.get("m_Name") or tree.get("m_Name") or ""
        if nm:
            return nm
    except Exception:
        pass
    try:
        return obj.peek_name() or ""
    except Exception:
        return ""


def _pptr_path_id(ref):
    if isinstance(ref, dict):
        return ref.get("m_PathID", ref.get("m_PathId", ref.get("path_id")))
    if isinstance(ref, (list, tuple)) and len(ref) >= 2:
        return ref[1]
    return None


def _shader_name_cached(shader_id, objs_by_id, cache):
    if shader_id is None:
        return ""
    if shader_id in cache:
        return cache[shader_id]
    obj = objs_by_id.get(shader_id)
    nm = _get_shader_name(obj) if obj is not None and obj.type.name == "Shader" else ""
    cache[shader_id] = nm
    return nm


def _float_positions(data, value):
    pat = struct.pack("<f", float(value))
    out = []
    start = 0
    while True:
        idx = data.find(pat, start)
        if idx < 0:
            break
        out.append(idx)
        start = idx + 4
    return out


def _shader_blockratio_probe(obj, rule):
    """只读探测白名单 Shader：_BlockRatio 默认值 + 解压后字节码里的 0.01 字面量。"""
    try:
        import lz4.block
        tree = obj.read_typetree()
        props = tree["m_ParsedForm"]["m_PropInfo"]["m_Props"]
        bp = None
        for p in props:
            if p.get("m_Name") == rule["prop"]:
                bp = p
                break
        if bp is None:
            return dict(ok=False, reason="缺少属性 %s" % rule["prop"])
        def_old = float(bp["m_DefValue[0]"])
        blob = bytes(tree.get("compressedBlob") or [])
        if not blob:
            return dict(ok=False, reason="缺少 compressedBlob")
        comp_len = int(tree["compressedLengths"][0][0])
        decomp_len = int(tree["decompressedLengths"][0][0])
        dec = lz4.block.decompress(blob[:comp_len], uncompressed_size=decomp_len)
        positions = _float_positions(dec, rule["clamp_old"])
        if not positions:
            already = math.isclose(def_old, float(rule["def_new"]), rel_tol=1e-4, abs_tol=1e-7)
            return dict(ok=False, def_old=def_old, already_done=already,
                        reason="解压字节码里未找到 float %s 下限" % rule["clamp_old"])
        return dict(ok=True, def_old=def_old, positions=positions, count=len(positions))
    except Exception as e:
        return dict(ok=False, reason="解析失败: %s" % e)


def _apply_shader_blockratio_tree(tree, rule):
    """在已读出的 Shader typetree 上改默认值与 LZ4 字节码（调用方负责保存一次）。"""
    import lz4.block
    props = tree["m_ParsedForm"]["m_PropInfo"]["m_Props"]
    bp = None
    for p in props:
        if p.get("m_Name") == rule["prop"]:
            bp = p
            break
    if bp is None:
        raise RuntimeError("缺少属性 %s" % rule["prop"])
    old_def = float(bp["m_DefValue[0]"])
    blob = bytes(tree["compressedBlob"])
    comp_len = int(tree["compressedLengths"][0][0])
    decomp_len = int(tree["decompressedLengths"][0][0])
    dec = bytearray(lz4.block.decompress(blob[:comp_len], uncompressed_size=decomp_len))
    old_pat = struct.pack("<f", float(rule["clamp_old"]))
    new_pat = struct.pack("<f", float(rule["clamp_new"]))
    positions = _float_positions(dec, rule["clamp_old"])
    if not positions:
        raise RuntimeError("解压字节码里未找到 float %s 下限" % rule["clamp_old"])
    for idx in positions:
        dec[idx:idx + 4] = new_pat
    new_blob = lz4.block.compress(bytes(dec), store_size=False)
    bp["m_DefValue[0]"] = float(rule["def_new"])
    tree["compressedBlob"] = list(new_blob)
    tree["compressedLengths"][0][0] = len(new_blob)
    tree["decompressedLengths"][0][0] = len(dec)
    return old_def, positions, len(new_blob)


def scan_one(path, rel):
    import UnityPy
    items = []
    try:
        env = UnityPy.load(path)
    except Exception as e:
        return items, "load_failed: %s" % e
    objs = list(env.objects)
    objs_by_id = {o.path_id: o for o in objs}
    shader_name_cache = {}
    for obj in objs:
        tn = obj.type.name
        if tn not in ("Material", "Shader", "Mesh", "Texture2D"):
            continue
        if tn == "Material":
            tree = None
            name = ""
            try:
                tree = obj.read_typetree()
                name = tree.get("m_Name", "") or ""
            except Exception:
                try:
                    name = obj.peek_name() or ""
                except Exception:
                    name = ""
            shader_id = _pptr_path_id(tree.get("m_Shader")) if tree else None
            shader_name = _shader_name_cached(shader_id, objs_by_id, shader_name_cache)
            context_name = (name or "") + " " + (shader_name or "")
            if (name and KW.search(name)) or (shader_name and KW.search(shader_name)):
                items.append(dict(id=_make_id(rel, obj.path_id, "manual", "material"),
                                  file=rel, type=tn, path_id=obj.path_id, name=name,
                                  shader_name=shader_name, shader_path_id=shader_id,
                                  evidence="名称命中关键词", action="manual", score=55))
            if tree:
                sp = tree.get("m_SavedProperties", {}) or {}
                for attr, is_int in (("m_Floats", False), ("m_Ints", True)):
                    for i, k, v, raw in _iter_pairs(sp.get(attr)):
                        ks = str(k)
                        if ks.lower() in BENIGN:
                            continue
                        if not (KW.search(ks) or WEAK_FLOAT_KW.search(ks) or ks.lower() in MATERIAL_AUTO_RULES):
                            continue
                        try:
                            fv = float(v)
                        except Exception:
                            fv = None
                        rule = MATERIAL_AUTO_RULES.get(ks.lower())
                        context_ok = True
                        if rule and rule.get("require_context"):
                            context_ok = _material_context_ok(name, shader_name, ks)
                        if rule and fv is not None and not is_int and context_ok:
                            tgt = float(rule["target"])
                            if fv != 0 and not math.isclose(fv, tgt, rel_tol=1e-3, abs_tol=1e-7):
                                act = "material_float"
                                items.append(dict(
                                    id=_make_id(rel, obj.path_id, act, ks),
                                    file=rel, type="MaterialFloat", path_id=obj.path_id,
                                    name="%s / %s = %s" % (name or "?", ks, fv),
                                    prop=ks, material_name=name, shader_name=shader_name,
                                    shader_path_id=shader_id, value=fv, is_int=False,
                                    target=tgt, new=tgt, rule="whitelist",
                                    evidence="白名单属性 %s（%s）：%s → %s" % (
                                        ks, rule["desc"], _fmt_num(fv), _fmt_num(tgt)),
                                    action=act, score=98))
                                continue
                        # 其余一律只作手动参考，不自动修改
                        if RISK_PROP_RE.search(ks):
                            why = "含模板/引用/颜色/开关/尺度等风险语义，禁止自动"
                        elif rule and not context_ok:
                            why = "属性在白名单，但材质/Shader 上下文不含 mosaic/censor（材质=%r，Shader=%r），跨游戏保护降级手动" % (
                                name or "", shader_name or "")
                        elif rule:
                            why = "已是目标值或值为 0，无需自动修改"
                        else:
                            why = "不在自动白名单，需人工确认"
                        items.append(dict(
                            id=_make_id(rel, obj.path_id, "manual", "float_" + ks),
                            file=rel, type=("MaterialInt" if is_int else "MaterialFloat"), path_id=obj.path_id,
                            name="%s / %s = %s" % (name or "?", ks, fv), prop=ks,
                            material_name=name, shader_name=shader_name,
                            shader_path_id=shader_id, value=fv, is_int=is_int,
                            evidence="Material 属性名命中关键词（%s）" % why,
                            action="manual",
                            score=60 if (fv is not None and fv != 0) else 40))
            continue
        if tn == "Shader":
            try:
                raw = obj.get_raw_data()
            except Exception:
                continue
            sname = _get_shader_name(obj)
            # v8：白名单 Shader 专项规则（结构解析 + LZ4 字节码下限）
            if sname in SHADER_BLOCKRATIO_RULES:
                rule = SHADER_BLOCKRATIO_RULES[sname]
                probe = _shader_blockratio_probe(obj, rule)
                if probe.get("ok"):
                    act = "shader_blockratio"
                    items.append(dict(
                        id=_make_id(rel, obj.path_id, act, sname), file=rel, type="Shader",
                        path_id=obj.path_id, name=sname, shader_name=sname,
                        action=act, rule="shader_blockratio", score=100,
                        def_old=probe["def_old"], def_new=rule["def_new"],
                        clamp_old=rule["clamp_old"], clamp_new=rule["clamp_new"],
                        literal_positions=probe["positions"], literal_count=probe["count"],
                        evidence="白名单 Shader [%s]：%s；_BlockRatio 默认值 %s → %s；压缩字节码 0.01 ×%d → 0.0001" % (
                            sname, rule["desc"], _fmt_num(probe["def_old"]), _fmt_num(rule["def_new"]),
                            probe["count"])))
                else:
                    if probe.get("already_done"):
                        ev = "白名单 Shader [%s] 已是目标值（_BlockRatio=%s，字节码无 0.01 下限），无需修改" % (
                            sname, _fmt_num(probe.get("def_old", rule["def_new"])))
                        sc = 35
                    else:
                        ev = "白名单 Shader [%s] 结构不符：%s（需人工确认）" % (
                            sname, probe.get("reason", "未知"))
                        sc = 80
                    items.append(dict(
                        id=_make_id(rel, obj.path_id, "manual", "shader_" + sname), file=rel,
                        type="Shader", path_id=obj.path_id, name=sname, shader_name=sname,
                        evidence=ev, action="manual", score=sc))
                continue
            offs = []
            for m in re.finditer(rb"colMask", raw):
                idx = m.start()
                pos = raw[idx:idx + 64].find(V15)
                if pos >= 0:
                    offs.append(idx + pos)
            if offs:
                items.append(dict(id=_make_id(rel, obj.path_id, "shader_colmask", "colMask"),
                                  file=rel, type=tn, path_id=obj.path_id, name=sname,
                                  shader_name=sname, evidence="colMask 后 float 15 x%d" % len(offs),
                                  action="shader_colmask", score=100,
                                  count=len(offs), offsets=offs))
            else:
                strings = [s.decode("latin1", "ignore")
                           for s in re.findall(rb"[ -~]{4,}", raw[:min(len(raw), 2_000_000)])]
                hits = sorted({s for s in strings if KW.search(s)})[:8]
                if hits:
                    items.append(dict(id=_make_id(rel, obj.path_id, "manual", "shader_text"), file=rel,
                                      type=tn, path_id=obj.path_id, name=sname,
                                      shader_name=sname,
                                      evidence="Shader 文本命中（无 colMask 自动特征）: " + ", ".join(hits),
                                      action="manual", score=80, props=hits))
            continue
        try:
            name = obj.peek_name() or ""
        except Exception:
            try:
                name = obj.read().m_Name or ""
            except Exception:
                name = ""
        if name and KW.search(name) and not (name.startswith("Hidden") and "Subpixel" in name):
            act = "mesh_manual" if tn == "Mesh" else "manual"
            items.append(dict(id=_make_id(rel, obj.path_id, act, tn), file=rel, type=tn,
                              path_id=obj.path_id, name=name, evidence="名称命中关键词",
                              action=act, score=70 if tn == "Mesh" else 50))
    return items, None


def cmd_scan(args):
    root = os.path.abspath(args.game_dir)
    if os.path.isfile(root):
        root = os.path.dirname(root)
    if not os.path.isdir(root):
        print("路径不存在:", root)
        sys.exit(2)
    out = args.out or os.path.join(DEFAULT_OUT, os.path.basename(root.rstrip("\\/")), "scan")
    os.makedirs(out, exist_ok=True)
    files = find_assets(root)
    t0 = time.time()
    all_items, errors, file_info = [], [], {}
    for i, (p, sz) in enumerate(files, 1):
        rel = os.path.relpath(p, root)
        st = os.stat(p)
        file_info[rel] = {"size": sz, "mtime_ns": st.st_mtime_ns}
        items, err = scan_one(p, rel)
        if err:
            errors.append((rel, err))
        all_items.extend(items)
        if items or i % 10 == 0 or i == len(files):
            print("[%d/%d] %s (%d items)" % (i, len(files), rel, len(items)))
    all_items.sort(key=lambda x: (-x["score"], x["file"], x["path_id"]))
    result = dict(scanner_version=VERSION, game_dir=root,
                  scanned_at=datetime.datetime.now().isoformat(timespec="seconds"),
                  files_scanned=len(files), elapsed_s=round(time.time() - t0, 1),
                  file_info=file_info, items=all_items, errors=errors)
    with open(os.path.join(out, "scan.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    auto = [x for x in all_items if x["action"] in AUTO_ACTIONS]
    manual = [x for x in all_items if x["action"] not in AUTO_ACTIONS]
    lines = ["# UnityPy fast_demosaic v%s scan" % VERSION, "",
             "- 目录: %s" % root,
             "- 扫描文件: %d，耗时 %.1fs，候选 %d 条" % (len(files), result["elapsed_s"], len(all_items)),
             "- 可自动修补: %d 条；手动/参考: %d 条；读取失败: %d 条" % (len(auto), len(manual), len(errors)),
             "", "## 可自动修补（白名单）", ""]
    for x in auto:
        lines.append("- %s | %s | PathID=%s | action=%s | %s | %s" % (
            x["file"], x["type"], x["path_id"], x["action"], x["evidence"], x.get("name", "")))
    lines += ["", "## 需人工确认 / manual", ""]
    for x in manual:
        lines.append("- %s | %s | PathID=%s | %s | %s | action=%s" % (
            x["file"], x["type"], x["path_id"], x.get("name", ""), x["evidence"], x["action"]))
    lines += ["", "## 读取失败", ""]
    for rel, e in errors[:50]:
        lines.append("- %s | %s" % (rel, e))
    with open(os.path.join(out, "scan.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("\n候选: %d（可自动修补 %d，manual %d，失败 %d）。报告: %s" % (
        len(all_items), len(auto), len(manual), len(errors), os.path.join(out, "scan.md")))
    print("下一步: python fast_demosaic_v8.py apply \"%s\" --scan \"%s\" --dry-run" % (
        root, os.path.join(out, "scan.json")))


def patch_colmask(raw, keep_first=False):
    """旧式全量扫描（保留给合成测试/兼容调用）。返回 (新数据, 数量, 变更列表)。"""
    b = bytearray(raw)
    count = 0
    skipped = False
    changed = []
    for m in re.finditer(rb"colMask", bytes(b)):
        idx = m.start()
        pos = b[idx:idx + 64].find(V15)
        if pos < 0:
            continue
        if keep_first and not skipped:
            skipped = True
            continue
        at = idx + pos
        old = bytes(b[at:at + 4])
        b[at:at + 4] = ZERO4
        changed.append(dict(offset=at, old=old.hex(), new=b[at:at + 4].hex()))
        count += 1
    return bytes(b), count, changed


def patch_colmask_offsets(raw, offsets, keep_first=False):
    """按 scan 记录的 offsets 精确修改，不重新全量扫描。"""
    b = bytearray(raw)
    changed = []
    skipped = False
    seen = set()
    for at in offsets or []:
        if not isinstance(at, int) or at in seen:
            continue
        seen.add(at)
        if keep_first and not skipped:
            skipped = True
            continue
        if at < 0 or at + 4 > len(b):
            continue
        old = bytes(b[at:at + 4])
        if old != V15:
            continue
        b[at:at + 4] = ZERO4
        changed.append(dict(offset=at, old=old.hex(), new=b[at:at + 4].hex()))
    return bytes(b), len(changed), changed


def _rmtree_force(path):
    """删除目录树；Windows 上 copy2 可能带入只读属性，先清只读再删。"""
    if not path or not os.path.isdir(path):
        return

    def onerror(func, p, exc_info):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except Exception:
            pass

    shutil.rmtree(path, onerror=onerror)


def _close_env(env):
    """释放 UnityPy 内存环境持有的流引用（配合 BytesIO 加载，避免句柄泄漏）。"""
    if env is None:
        return
    seen = set()

    def walk(node):
        if node is None or id(node) in seen:
            return
        seen.add(id(node))
        for attr in ("files", "cabs"):
            d = getattr(node, attr, None)
            if isinstance(d, dict):
                for x in d.values():
                    walk(x)
        stream = getattr(getattr(node, "reader", None), "stream", None)
        if stream is not None and hasattr(stream, "close"):
            try:
                stream.close()
            except Exception:
                pass

    try:
        walk(env)
    except Exception:
        pass


def _verify_changes(path, entries):
    """重新加载已写入的文件，逐条回读校验。返回 True/False。"""
    import UnityPy
    try:
        env = UnityPy.load(path)
        objs = {o.path_id: o for o in env.objects}
    except Exception as e:
        print("  !! 回读加载失败:", path, e)
        return False
    ok_all = True
    for e in entries:
        pid = e["path_id"]
        o = objs.get(pid)
        if o is None:
            print("  !! 回读对象缺失:", pid)
            ok_all = False
            continue
        if e["type"] in ("MaterialFloat", "MaterialInt"):
            try:
                tree = o.read_typetree()
                sp = tree.get("m_SavedProperties", {}) or {}
                attr = "m_Ints" if (e.get("is_int") or e["type"] == "MaterialInt") else "m_Floats"
                found = None
                for i, k, v, raw in _iter_pairs(sp.get(attr)):
                    if str(k) == e["prop"]:
                        found = float(v)
                        break
                if found is not None and math.isclose(found, float(e["new"]), rel_tol=1e-4, abs_tol=1e-6):
                    print("  OK 回读 %s PID=%s %s=%s" % (os.path.basename(path), pid, e["prop"], found))
                else:
                    print("  !! 回读值不符 %s PID=%s %s=%s (期望 %s)" % (
                        os.path.basename(path), pid, e["prop"], found, e["new"]))
                    ok_all = False
            except Exception as ex:
                print("  !! 回读失败 Material", pid, ex)
                ok_all = False
        elif e["type"] == "ShaderColMask":
            try:
                raw = o.get_raw_data()
                bad = [c["offset"] for c in e.get("offsets", [])
                       if not (0 <= c["offset"] <= len(raw) - 4 and raw[c["offset"]:c["offset"] + 4] == ZERO4)]
                if not bad:
                    print("  OK 回读 %s PID=%s colMask 0 偏移=%d" % (
                        os.path.basename(path), pid, len(e.get("offsets", []))))
                else:
                    print("  !! 回读字节不符 %s PID=%s offsets=%s" % (os.path.basename(path), pid, bad))
                    ok_all = False
            except Exception as ex:
                print("  !! 回读失败 Shader", pid, ex)
                ok_all = False
        elif e["type"] == "ShaderBlockRatio":
            try:
                import lz4.block
                tree = o.read_typetree()
                props = tree["m_ParsedForm"]["m_PropInfo"]["m_Props"]
                found = None
                for p in props:
                    if p.get("m_Name") == "_BlockRatio":
                        found = float(p["m_DefValue[0]"])
                        break
                blob = bytes(tree.get("compressedBlob") or [])
                comp_len = int(tree["compressedLengths"][0][0])
                decomp_len = int(tree["decompressedLengths"][0][0])
                dec = lz4.block.decompress(blob[:comp_len], uncompressed_size=decomp_len)
                old_count = _float_positions(dec, e["clamp_old"])
                new_count = len(_float_positions(dec, e["clamp_new"]))
                ok = (found is not None
                      and math.isclose(found, float(e["def_new"]), rel_tol=1e-4, abs_tol=1e-7)
                      and len(old_count) == 0
                      and new_count >= int(e.get("literal_count", 1))
                      and comp_len == len(blob))
                if ok:
                    print("  OK 回读 %s PID=%s Shader _BlockRatio 默认值=%s，字节码 0.01 残留=0，0.0001 命中=%d" % (
                        os.path.basename(path), pid, found, new_count))
                else:
                    print("  !! 回读不符 %s PID=%s Shader: 默认值=%s (期望 %s)，0.01 残留=%d，0.0001 命中=%d (至少 %s)" % (
                        os.path.basename(path), pid, found, e["def_new"], len(old_count), new_count,
                        e.get("literal_count")))
                    ok_all = False
            except Exception as ex:
                print("  !! 回读失败 ShaderBlockRatio", pid, ex)
                ok_all = False
        else:
            print("  !! 回读未知变更类型:", e.get("type"))
            ok_all = False
    return ok_all


def _norm_rel(text):
    return (text or "").replace("\\", "/").lower()


def _split_selector_tokens(text):
    return [t.strip() for t in re.split(r"[;,]+", text or "") if t.strip()]


def _ensure_candidate_id(c):
    cid = c.get("id")
    if not cid:
        act = c.get("action")
        if act in ("material_float", "material_int"):
            key = c.get("prop") or ""
        elif act == "shader_colmask":
            key = "colMask"
        elif act == "shader_blockratio":
            key = c.get("shader_name") or c.get("name") or ""
        else:
            key = "%s_%s" % (c.get("type") or "manual", c.get("prop") or c.get("name") or "")
        cid = _make_id(c.get("file", ""), c.get("path_id"), act or "manual", key)
        c["id"] = cid
    return cid


def _resolve_selectors(text, candidates, file_substr=None):
    """把 --ids 解析为候选列表。

    v8 首选：scan.json 中每条候选的 `id` 字段（文件#PathID#动作#属性），逐行精确匹配。
    兼容旧式：文件#PathID（会展开为该对象全部自动候选并打印提示）或裸 PathID（需配合 --file-substr）。
    返回 (selected, missing, legacy_notes)。
    """
    tokens = _split_selector_tokens(text)
    by_id = {_canon_id(_ensure_candidate_id(c)): c for c in candidates}
    auto = [c for c in candidates if c.get("action") in AUTO_ACTIONS]
    out, missing, legacy_notes, seen = [], [], [], set()

    def take(c):
        key = _canon_id(_ensure_candidate_id(c))
        if key not in seen:
            seen.add(key)
            out.append(c)

    for tok in tokens:
        c = by_id.get(_canon_id(tok))
        if c is not None:
            take(c)
            continue
        raw = tok.strip()
        fpart, pid = None, None
        try:
            if "#" in raw:
                fpart, pid_s = raw.rsplit("#", 1)
                fpart = _norm_rel(fpart)
                pid = int(pid_s.strip(), 0)
            else:
                pid = int(raw, 0)
        except Exception:
            missing.append(tok)
            continue
        if fpart:
            hits = [x for x in auto if x["path_id"] == pid and _norm_rel(x.get("file")) == fpart]
        elif file_substr:
            fsub = _norm_rel(file_substr)
            hits = [x for x in auto if x["path_id"] == pid and fsub in _norm_rel(x.get("file"))]
        else:
            print("拒绝：--ids 使用裸 PathID 时必须同时给 --file-substr，或使用候选 id（文件#PathID#动作#属性）。")
            sys.exit(2)
        if not hits:
            missing.append(tok)
            continue
        legacy_notes.append((tok, [x.get("id") or _ensure_candidate_id(x) for x in hits]))
        for x in hits:
            take(x)
    return out, missing, legacy_notes


def _candidate_spec_error(c):
    """校验候选是否属于 v8 白名单规则；返回错误说明或 None。"""
    act = c.get("action")
    if act == "material_float":
        if not _material_rule_for(c):
            return "属性 %r 不在 v8 自动白名单或目标值不符（请重新扫描生成新版 scan.json）" % c.get("prop")
        try:
            float(c.get("value"))
            float(c.get("target"))
        except Exception:
            return "候选缺少可用的数值/目标值"
        return None
    if act == "material_int":
        return "v8 仅自动修改白名单内的浮点属性，整数属性需人工确认"
    if act == "shader_blockratio":
        sname = c.get("shader_name") or c.get("name")
        rule = SHADER_BLOCKRATIO_RULES.get(sname)
        if not rule:
            return "Shader %r 不在 v8 专项白名单" % sname
        try:
            if abs(float(c.get("def_new")) - float(rule["def_new"])) > 1e-9:
                return "Shader 默认值目标与白名单不符"
            if abs(float(c.get("clamp_old")) - float(rule["clamp_old"])) > 1e-9:
                return "Shader 字节码旧值目标与白名单不符"
            if abs(float(c.get("clamp_new")) - float(rule["clamp_new"])) > 1e-9:
                return "Shader 字节码新值目标与白名单不符"
        except Exception:
            return "Shader 候选缺少目标值字段"
        if not c.get("literal_count"):
            return "Shader 候选缺少字节码下限字面量计数"
        return None
    if act == "shader_colmask":
        offs = c.get("offsets")
        if not offs or not all(isinstance(x, int) for x in offs):
            return "colMask 候选缺少 offsets（请重新扫描）"
        return None
    return "未知自动动作: %r" % act


def _write_json_atomic(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def cmd_apply(args):
    import UnityPy
    scan = json.load(open(args.scan, encoding="utf-8"))
    root = os.path.abspath(args.game_dir or scan["game_dir"])
    out = os.path.dirname(os.path.abspath(args.scan))
    finfo_raw = scan.get("file_info", {})
    finfo = {_norm_rel(k): v for k, v in finfo_raw.items()}
    candidates = [it for it in scan.get("items", []) if it.get("action") in AUTO_ACTIONS]
    for c in candidates:
        _ensure_candidate_id(c)

    selectors_given = args.ids is not None and str(args.ids).strip() != ""
    file_substr = _norm_rel(args.file_substr) if args.file_substr else None
    if selectors_given:
        selected, missing, legacy_notes = _resolve_selectors(args.ids, candidates, args.file_substr)
        if missing:
            print("拒绝：以下 --ids 未匹配任何自动候选:", missing)
            print("提示：请重新 scan 后复制 scan.json 中候选的 id 字段。")
            sys.exit(2)
        for tok, ids in legacy_notes:
            print("提示：旧式选择器 %s 会命中该对象的 %d 条自动候选：%s" % (tok, len(ids), "; ".join(ids)))
    elif args.all_auto:
        selected = list(candidates)
        if not selected:
            print("没有可自动修补的候选。")
            sys.exit(2)
    elif file_substr:
        selected = [c for c in candidates if file_substr in _norm_rel(c.get("file"))]
        if not selected:
            print("没有符合条件的可自动修补候选（--file-substr=%s）。" % args.file_substr)
            sys.exit(2)
    else:
        if not args.dry_run:
            print("拒绝实际 apply：请用 --ids 指定候选 id（scan.json 的 id），或显式加 --all-auto / --file-substr。")
            sys.exit(2)
        selected = list(candidates)
        if not selected:
            print("没有可自动修补的候选。")
            return

    bad = [(c, _candidate_spec_error(c)) for c in selected]
    bad = [(c, e) for c, e in bad if e]
    if bad:
        print("拒绝：以下 %d 条候选未通过 v8 白名单校验（旧版 scan.json？请重新扫描）：" % len(bad))
        for c, e in bad:
            print("  - %s | %s" % (c.get("id"), e))
        sys.exit(2)

    by_file = {}
    for it in selected:
        rel = it["file"]
        by_file.setdefault(rel, []).append(it)

    # 唯一批次标识（避免多开/同秒冲突）
    now = datetime.datetime.now()
    batch_id = "%s_%03d_%d" % (now.strftime("%Y%m%d_%H%M%S"), now.microsecond // 1000, os.getpid())
    backup_dir_rel = "backup/" + batch_id
    backup_dir = os.path.join(out, "backup", batch_id)
    logs_dir = os.path.join(out, "patch_logs")
    latest_pj = os.path.join(out, "patch_log.json")
    batch_pj = os.path.join(logs_dir, batch_id + ".json")
    journal_pj = os.path.join(logs_dir, ".journal_%s.json" % batch_id)
    keep_first = bool(getattr(args, "keep_first", False))
    dry_run = bool(args.dry_run)

    # 先清理上次异常中断可能残留的未完成 journal：只提示，不自动覆盖任何文件
    try:
        if os.path.isdir(logs_dir):
            stale = sorted(f for f in os.listdir(logs_dir)
                           if f.startswith(".journal_") and f.endswith(".json"))
            if stale:
                print("警告：发现未完成事务日志（可能上次异常中断）：%s" % ", ".join(stale))
                print("      未自动改动文件；如游戏异常请对照 patch_logs 最近成功日志与 backup 核对恢复。")
    except Exception:
        pass

    log = []
    skipped = []
    verify_all = True
    any_write = False
    attempted_any = False
    journal_entries = []

    report = dict(
        app_version=VERSION,
        batch_id=batch_id,
        time=now.isoformat(timespec="seconds"),
        game_dir=root,
        output_root=out,
        dry_run=dry_run,
        keep_first=keep_first,
        ids=args.ids,
        all_auto=bool(args.all_auto),
        requested=len(selected),
        applied=0,
        skipped_count=0,
        pending_count=0,
        verify_ok=None,
        backup_dir=None,
        changes=log,
        skipped_items=skipped,
    )

    def effective_changes():
        # 真正留下补丁效果的条目：applied / 替换后失败未恢复 / 回读失败未恢复
        return [e for e in log if e.get("status") in ("applied", "failed_after_replace", "verify_failed")]

    def save_report(final=False, update_latest=True):
        applied_entries = [e for e in log if e.get("status") == "applied"]
        non_applied_in_log = [e for e in log if e.get("status") != "applied"]
        pending_n = sum(1 for e in log if e.get("status") == "pending")
        report["applied"] = len(applied_entries)
        report["skipped_count"] = len(skipped) + len(non_applied_in_log)
        report["pending_count"] = pending_n
        if pending_n:
            report["verify_ok"] = None
        elif final:
            report["verify_ok"] = bool(
                verify_all and len(skipped) == 0 and len(non_applied_in_log) == 0
                and len(applied_entries) == len(selected) and len(applied_entries) > 0)
        else:
            report["verify_ok"] = bool(verify_all and applied_entries and not non_applied_in_log) if log else None
        os.makedirs(logs_dir, exist_ok=True)
        _write_json_atomic(batch_pj, report)
        if update_latest:
            _write_json_atomic(latest_pj, report)

    def sync_journal():
        try:
            if journal_entries:
                os.makedirs(logs_dir, exist_ok=True)
                _write_json_atomic(journal_pj, dict(
                    app_version=VERSION, batch_id=batch_id, game_dir=root, output_root=out,
                    backup_dir=backup_dir_rel, entries=journal_entries))
            elif os.path.exists(journal_pj):
                os.remove(journal_pj)
        except Exception as je:
            print("  !! 写/清事务 journal 失败（不影响已提交文件）:", je)

    def add_skip(c, rel, reason, status="skipped"):
        rec = dict(candidate_id=c.get("id"), file=rel, path_id=c.get("path_id"),
                   action=c.get("action"), prop=c.get("prop"), name=c.get("name"),
                   reason=reason, status=status)
        skipped.append(rec)
        print("  [%s] %s PID=%s %s: %s" % (
            "跳过" if status == "skipped" else "失败", os.path.basename(rel), c.get("path_id"),
            c.get("prop") or c.get("shader_name") or c.get("name") or "", reason))

    try:
        for rel, its in by_file.items():
            path = os.path.join(root, rel)
            if not os.path.exists(path):
                for c in its:
                    add_skip(c, rel, "目标文件不存在")
                continue
            meta = finfo.get(_norm_rel(rel))
            if meta:
                st = os.stat(path)
                if st.st_size != meta.get("size"):
                    for c in its:
                        add_skip(c, rel, "文件大小已变（%s != 扫描时 %s），请重新扫描" % (st.st_size, meta.get("size")))
                    continue
                if meta.get("mtime_ns") and st.st_mtime_ns != meta.get("mtime_ns"):
                    for c in its:
                        add_skip(c, rel, "mtime 已变（文件在上次扫描后被修改过），请重新扫描")
                    continue

            # 从内存 BytesIO 读取，不在输出目录生成 247MB 级 tmp_work_* 工作副本
            env = None
            try:
                with open(path, "rb") as f:
                    raw_bytes = f.read()
                bio = io.BytesIO(raw_bytes)
                del raw_bytes
                env = UnityPy.load(bio)
            except Exception as e:
                try:
                    _close_env(env)
                except Exception:
                    pass
                for c in its:
                    add_skip(c, rel, "加载失败: %s" % e)
                continue

            local_log = []
            try:
                objs = {o.path_id: o for o in env.objects}
                groups = {}
                for c in its:
                    groups.setdefault(c["path_id"], []).append(c)

                for pid, gitems in groups.items():
                    o = objs.get(pid)
                    if o is None:
                        for c in gitems:
                            add_skip(c, rel, "对象 PathID=%s 不存在" % pid)
                        continue
                    actions = {c.get("action") for c in gitems}

                    if actions <= {"material_float"}:
                        # ---------- Material：同一对象只读一次树、改完所有选中属性、保存一次 ----------
                        if o.type.name != "Material":
                            for c in gitems:
                                add_skip(c, rel, "对象类型不符: %s != Material" % o.type.name)
                            continue
                        try:
                            tree = o.read_typetree()
                        except Exception as e:
                            for c in gitems:
                                add_skip(c, rel, "读取 Material typetree 失败: %s" % e, status="failed")
                            continue
                        actual_name = tree.get("m_Name", "") or ""
                        sp = tree.get("m_SavedProperties", {}) or {}
                        actual_shader_id = _pptr_path_id(tree.get("m_Shader"))
                        shader_cache_local = {}
                        actual_shader_name = _shader_name_cached(actual_shader_id, objs, shader_cache_local)
                        staged = []
                        err = None
                        for c in gitems:
                            want_name = c.get("material_name")
                            if want_name and actual_name != want_name:
                                err = "Material 名称不符: 文件里 %r != 扫描时 %r" % (actual_name, want_name)
                                break
                            rule = MATERIAL_AUTO_RULES.get(str(c.get("prop", "")).lower())
                            if not rule or str(c.get("prop")) != rule["prop"]:
                                err = "属性 %r 不在白名单" % c.get("prop")
                                break
                            if rule.get("require_context") and not _material_context_ok(
                                    actual_name, actual_shader_name, c.get("prop")):
                                err = "材质/Shader 上下文不含 mosaic/censor（%r / %r），不在自动范围" % (
                                    actual_name, actual_shader_name)
                                break
                            attr = "m_Floats"
                            arr = sp.get(attr) or []
                            hit = None
                            for i, k, v, raw in _iter_pairs(arr):
                                if str(k) == c["prop"]:
                                    hit = (i, k, v, raw, arr)
                                    break
                            if hit is None:
                                err = "未找到属性 %s" % c["prop"]
                                break
                            i, k, v, raw, arr = hit
                            try:
                                cur = float(v)
                                old = float(c.get("value"))
                                newv = float(rule["target"])
                            except Exception:
                                err = "属性 %s 不是可比较的浮点数" % c["prop"]
                                break
                            if not math.isclose(cur, old, rel_tol=1e-4, abs_tol=1e-4):
                                err = "当前值已变（文件里 %s，扫描时为 %s），请重新扫描" % (cur, old)
                                break
                            staged.append((c, arr, i, k, raw, cur, newv))
                        if err:
                            for c in gitems:
                                add_skip(c, rel, err)
                            continue
                        try:
                            for c, arr, i, k, raw, cur, newv in staged:
                                _set_pair_value(arr, i, raw, newv)
                            o.save_typetree(tree)
                        except Exception as e:
                            for c in gitems:
                                add_skip(c, rel, "写入 Material 失败: %s" % e, status="failed")
                            continue
                        for c, arr, i, k, raw, cur, newv in staged:
                            local_log.append(dict(
                                candidate_id=c.get("id"), type="MaterialFloat", path_id=pid,
                                prop=c["prop"], old=c.get("value"), new=newv, is_int=False,
                                file=rel, material_name=actual_name))

                    elif actions == {"shader_blockratio"}:
                        # ---------- Shader 专项：同一对象只读一次树、一次保存 ----------
                        c = gitems[0]
                        if o.type.name != "Shader":
                            add_skip(c, rel, "对象类型不符: %s != Shader" % o.type.name)
                            continue
                        try:
                            tree = o.read_typetree()
                            actual_sname = ((tree.get("m_ParsedForm") or {}).get("m_Name") or tree.get("m_Name") or "")
                        except Exception as e:
                            add_skip(c, rel, "读取 Shader typetree 失败: %s" % e, status="failed")
                            continue
                        want_sname = c.get("shader_name") or c.get("name")
                        rule = SHADER_BLOCKRATIO_RULES.get(want_sname)
                        if not rule or actual_sname != want_sname:
                            add_skip(c, rel, "Shader 名称不符: 文件里 %r != 扫描时 %r" % (actual_sname, want_sname))
                            continue
                        try:
                            probe = _shader_blockratio_probe(o, rule)
                            if not probe.get("ok"):
                                raise RuntimeError("当前结构探测失败: %s" % probe.get("reason"))
                            if c.get("def_old") is not None and not math.isclose(
                                    float(probe["def_old"]), float(c["def_old"]), rel_tol=1e-3, abs_tol=1e-6):
                                raise RuntimeError("Shader _BlockRatio 当前默认值已变（%s，扫描时 %s），请重新扫描" % (
                                    probe["def_old"], c.get("def_old")))
                            old_def, positions, new_blob_len = _apply_shader_blockratio_tree(tree, rule)
                            o.save_typetree(tree)
                        except Exception as e:
                            add_skip(c, rel, "修改 Shader 失败: %s" % e, status="failed")
                            continue
                        local_log.append(dict(
                            candidate_id=c.get("id"), type="ShaderBlockRatio", path_id=pid,
                            shader_name=actual_sname, def_old=old_def, def_new=rule["def_new"],
                            clamp_old=rule["clamp_old"], clamp_new=rule["clamp_new"],
                            literal_count=len(positions), original_positions=positions,
                            new_blob_len=new_blob_len, file=rel))

                    elif actions == {"shader_colmask"}:
                        c = gitems[0]
                        if o.type.name != "Shader":
                            add_skip(c, rel, "对象类型不符: %s != Shader" % o.type.name)
                            continue
                        actual_sname = _get_shader_name(o)
                        want_sname = c.get("shader_name") or c.get("name")
                        if want_sname and actual_sname and actual_sname != want_sname:
                            add_skip(c, rel, "Shader 名称不符: 文件里 %r != 扫描时 %r" % (actual_sname, want_sname))
                            continue
                        offs = list(c.get("offsets") or [])
                        try:
                            raw = o.get_raw_data()
                            new, n, changed = patch_colmask_offsets(raw, offs, keep_first)
                            expected = len([x for x in offs if isinstance(x, int)])
                            if keep_first and expected > 0:
                                expected -= 1
                            if n <= 0 or n != expected:
                                add_skip(c, rel, "colMask 目标偏移已不是 15.0 或数量不符（命中 %d / 预期 %d），请重新扫描" % (n, expected))
                                continue
                            o.set_raw_data(new)
                        except Exception as e:
                            add_skip(c, rel, "修改 Shader colMask 失败: %s" % e, status="failed")
                            continue
                        local_log.append(dict(
                            candidate_id=c.get("id"), type="ShaderColMask", path_id=pid,
                            shader_name=actual_sname, replaced=n, offsets=changed,
                            keep_first=keep_first, file=rel))

                    else:
                        for c in gitems:
                            add_skip(c, rel, "同一对象混选了不支持的候选类型: %s" % sorted(actions))
            finally:
                # 清理对象引用；随后由 _close_env 关闭内存流
                try:
                    del objs
                except Exception:
                    pass
                try:
                    del o
                except Exception:
                    pass
                try:
                    del tree
                except Exception:
                    pass

            if not local_log:
                _close_env(env)
                env = None
                gc.collect()
                continue

            if dry_run:
                _close_env(env)
                env = None
                gc.collect()
                print("[dry-run] %s 将写入 %d 条：" % (rel, len(local_log)))
                for e in local_log:
                    if e["type"] == "MaterialFloat":
                        print("  - %s PID=%s %s: %s → %s" % (e["type"], e["path_id"], e["prop"], e["old"], e["new"]))
                    elif e["type"] == "ShaderBlockRatio":
                        print("  - %s PID=%s %s: 默认值 %s → %s；字节码 %s ×%d → %s" % (
                            e["type"], e["path_id"], e["shader_name"], e["def_old"], e["def_new"],
                            e["clamp_old"], e["literal_count"], e["clamp_new"]))
                    elif e["type"] == "ShaderColMask":
                        print("  - %s PID=%s %s: colMask %d 处 15.0 → 0.0" % (
                            e["type"], e["path_id"], e["shader_name"], e["replaced"]))
                continue

            # ---------- 真实写入：备份 → 生成新文件 → journal → 原子替换 → 回读 → 再更新日志 ----------
            bpath = os.path.join(backup_dir, rel)
            tmp = path + ".demosaic_tmp_%d" % os.getpid()
            replaced = False
            log_added = False
            before = None
            after = None
            try:
                attempted_any = True
                os.makedirs(os.path.dirname(bpath), exist_ok=True)
                shutil.copy2(path, bpath)
                before = sha256_file(path)
                data = env.file.save(packer="original")
                with open(tmp, "wb") as f:
                    f.write(data)
                del data
                _close_env(env)
                env = None
                gc.collect()

                backup_rel = "backup/%s/%s" % (batch_id, rel.replace("\\", "/"))
                for e in local_log:
                    e.update(sha256_before=before, sha256_after=None, backup=backup_rel,
                             status="pending", verify_ok=None)
                report["backup_dir"] = backup_dir_rel
                # 覆盖原文件前只写独立 journal，绝不更新 patch_log.json / latest 指针
                journal_entries.extend(local_log)
                sync_journal()

                os.replace(tmp, path)
                replaced = True
                any_write = True
                after = sha256_file(path)
                for e in local_log:
                    e.update(sha256_after=after)
                log.extend(local_log)
                log_added = True
                print("已修改: %s entries=%d" % (rel, len(local_log)))
                vok = _verify_changes(path, local_log)
                for e in local_log:
                    e["verify_ok"] = bool(vok)
                if not vok:
                    print("  !! 回读校验未通过，自动用备份恢复 ...")
                    restored_ok = False
                    try:
                        shutil.copy2(bpath, path)
                        restored_ok = (sha256_file(path) == before)
                    except Exception as re_err:
                        print("  !! 自动恢复失败:", re_err)
                    for e in local_log:
                        e["auto_restored"] = bool(restored_ok)
                        e["status"] = "auto_restored" if restored_ok else "verify_failed"
                    print("  已自动恢复" if restored_ok else "  !! 自动恢复后哈希仍不符")
                    verify_all = False
                else:
                    for e in local_log:
                        e["status"] = "applied"
                sync_journal()
            except Exception as e:
                _close_env(env)
                env = None
                gc.collect()
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                verify_all = False
                if not replaced:
                    # 原文件未动：这些条目绝不进入 changes / 不更新 latest；记为 failed_before_replace
                    dead_ids = {id(x) for x in local_log}
                    journal_entries[:] = [x for x in journal_entries if id(x) not in dead_ids]
                    sync_journal()
                    for x in local_log:
                        skipped.append(dict(
                            candidate_id=x.get("candidate_id"), file=x.get("file"),
                            path_id=x.get("path_id"), prop=x.get("prop"),
                            action=("material_float" if x.get("type") == "MaterialFloat" else x.get("type")),
                            name=x.get("shader_name") or x.get("prop"),
                            reason="替换原文件前失败（原文件未动）: %s" % e,
                            status="failed_before_replace"))
                    print("  !! 替换前失败（原文件未动）: %s %s" % (rel, e))
                else:
                    if not log_added:
                        log.extend(local_log)
                        log_added = True
                    restored_ok = False
                    print("写入后处理异常，尝试自动用备份恢复 ...")
                    try:
                        shutil.copy2(bpath, path)
                        restored_ok = (sha256_file(path) == before)
                    except Exception as re_err:
                        print("  !! 自动恢复失败:", re_err)
                    cur_after = None
                    if not restored_ok:
                        try:
                            cur_after = sha256_file(path)
                        except Exception:
                            cur_after = None
                    for pe in local_log:
                        if pe.get("status") == "pending":
                            pe["auto_restored"] = bool(restored_ok)
                            pe["status"] = "auto_restored" if restored_ok else "failed_after_replace"
                        pe["verify_ok"] = False
                        if pe.get("sha256_after") is None:
                            pe["sha256_after"] = cur_after
                    sync_journal()
                    print("  已自动恢复；处理异常: %s %s" % (rel, e) if restored_ok else "  自动恢复失败，请立即手动 rollback: %s %s" % (rel, e))
    finally:
        try:
            if not any_write and os.path.isdir(backup_dir):
                _rmtree_force(backup_dir)
        except Exception:
            pass

    if dry_run:
        print("")
        if skipped:
            print("!! 预演：%d 条候选会被跳过/失败（见上方 [跳过]/[失败]），实际修补不会整体成功，exit 2" % len(skipped))
            sys.exit(2)
        print("预演通过：%d 条候选均可写入（未修改任何文件）。" % len(selected))
        return

    if not any_write:
        print("")
        if attempted_any:
            # 替换前失败：只写失败批次日志，绝不更新 patch_log.json（保留上次成功批次指针）
            try:
                save_report(final=True, update_latest=False)
                print("失败批次日志:", batch_pj, "（未更新 patch_log.json）")
            except Exception as se:
                print("!! 写失败批次日志失败:", se)
        journal_entries.clear()
        sync_journal()
        print("!! 所选 %d 条候选全部被跳过或失败：没有写入任何文件，已有 patch_log.json 保持不变，exit 2" % len(selected))
        sys.exit(2)

    eff = effective_changes()
    update_latest = bool(eff)
    save_report(final=True, update_latest=update_latest)
    journal_entries.clear()
    sync_journal()
    all_ok = bool(report.get("verify_ok"))
    print("")
    print("批次日志:", batch_pj)
    print("最新日志:", latest_pj if update_latest else "（未更新，保留上次成功批次）", " 备份目录:", backup_dir)
    print("结果: 请求 %d 条，已应用 %d 条，跳过/失败 %d 条，回读 %s" % (
        len(selected), report.get("applied", 0), report.get("skipped_count", 0),
        "OK" if all_ok else "FAIL"))
    if not all_ok:
        print("!! 部分或全部所选候选未应用/回读失败（已尝试自动恢复），exit 2")
        sys.exit(2)
    print("完成：%d 条候选全部写入并通过回读校验。回滚: rollback --patch \"%s\"" % (
        report.get("applied", 0), latest_pj))


def _resolve_backup_path(patch_path, rep, backup):
    """按 patch_log 位置与 output_root 解析相对备份路径（兼容 latest、patch_logs/<批次>.json 与旧日志）。"""
    if os.path.isabs(backup):
        return backup
    bnorm = backup.replace("/", os.sep)
    pabs = os.path.abspath(patch_path)
    base = os.path.dirname(pabs)
    cands = []
    out_root = rep.get("output_root")
    if out_root:
        cands.append(os.path.join(out_root, bnorm))
    cands.append(os.path.join(base, bnorm))
    if os.path.basename(base).lower() == "patch_logs":
        cands.append(os.path.join(os.path.dirname(base), bnorm))
    for c in cands:
        if os.path.exists(c):
            return c
    return cands[0] if cands else os.path.join(base, bnorm)


def cmd_rollback(args):
    rep = json.load(open(args.patch, encoding="utf-8"))
    base = os.path.dirname(os.path.abspath(args.patch))
    root = rep.get("game_dir")
    if not root:
        print("patch_log 缺少 game_dir，无法回滚")
        sys.exit(2)
    if os.path.isdir(os.path.join(base, "patch_logs")):
        try:
            stale = sorted(f for f in os.listdir(os.path.join(base, "patch_logs"))
                           if f.startswith(".journal_") and f.endswith(".json"))
            if stale:
                print("提示：输出目录存在未完成事务日志:", ", ".join(stale))
        except Exception:
            pass
    raw_changes = rep.get("changes", []) or []
    actionable_status = (None, "", "applied", "failed_after_replace", "verify_failed")
    changes = [e for e in raw_changes
               if isinstance(e, dict) and e.get("status") in actionable_status]
    if not changes:
        if raw_changes:
            print("patch_log 中只有未写入/已恢复/跳过条目，没有可回滚的实际变更，未做任何修改。exit 2")
        else:
            print("patch_log 的 changes 为空：没有可回滚的变更，未做任何修改。exit 2")
        sys.exit(2)
    files = {}
    for e in changes:
        b = e.get("backup")
        rel = e.get("file")
        if not b or not rel:
            continue
        bpath = _resolve_backup_path(args.patch, rep, b)
        slot = files.setdefault(rel, {"backup": bpath, "before": None, "after": None})
        slot["backup"] = bpath
        if e.get("sha256_before"):
            slot["before"] = e["sha256_before"]
        if e.get("sha256_after"):
            slot["after"] = e["sha256_after"]

    restored, already = 0, 0
    refused, failed = [], []
    for rel, info in files.items():
        dst = os.path.join(root, rel)
        bpath = info["backup"]
        if not os.path.exists(bpath):
            msg = "备份文件不存在: %s" % bpath
            print("拒绝回滚（%s）: %s" % (msg, rel))
            refused.append((rel, msg))
            continue
        bsha = sha256_file(bpath)
        if info["before"] and bsha != info["before"]:
            msg = "备份文件哈希与 sha256_before 不符"
            print("拒绝回滚（%s）: %s" % (msg, rel))
            refused.append((rel, msg))
            continue
        cur = sha256_file(dst) if os.path.exists(dst) else None
        if info["before"] and cur == info["before"]:
            already += 1
            print("已是原件，无需还原:", dst)
            continue
        if info["after"] and cur != info["after"] and not args.force:
            msg = "当前文件 sha256 与补丁后不一致（可能已被更新）；确认要覆盖请加 --force"
            print("拒绝回滚（%s）: %s" % (msg, rel))
            refused.append((rel, msg))
            continue
        try:
            shutil.copy2(bpath, dst)
        except Exception as e:
            msg = "复制备份失败: %s" % e
            print("回滚失败（%s）: %s" % (msg, rel))
            failed.append((rel, msg))
            continue
        got = sha256_file(dst)
        if info["before"] and got != info["before"]:
            msg = "回滚后哈希不符: %s != %s" % (got, info["before"])
            print("回滚失败（%s）: %s" % (msg, rel))
            failed.append((rel, msg))
            continue
        restored += 1
        print("已还原:", dst)

    print("回滚结果：请求 %d 个文件，已还原 %d，原本已是原件 %d，拒绝 %d，失败 %d" % (
        len(files), restored, already, len(refused), len(failed)))
    if refused or failed or (restored + already) == 0:
        sys.exit(2)


def main():
    ap = argparse.ArgumentParser(description="UnityPy 快速去码扫描/修补 v%s" % VERSION)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="只读扫描候选（白名单）")
    s.add_argument("game_dir")
    s.add_argument("--out", default=None)
    s.set_defaults(func=cmd_scan)
    a = sub.add_parser("apply", help="按 scan.json 白名单候选修补（先备份，同对象批量写）")
    a.add_argument("game_dir", nargs="?", default=None)
    a.add_argument("--scan", required=True)
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--ids", default=None,
                   help="候选 id 白名单（scan.json 的 id 字段，分号分隔）；兼容旧式 文件#PathID（会展开为该对象全部自动候选）")
    a.add_argument("--file-substr", default=None, help="只处理路径包含该子串的候选")
    a.add_argument("--all-auto", action="store_true", help="显式允许处理全部白名单自动候选")
    a.add_argument("--keep-first", action="store_true", help="colMask 保留第一个 15，其余改 0")
    a.set_defaults(func=cmd_apply)
    r = sub.add_parser("rollback", help="按 patch_log.json 还原备份")
    r.add_argument("--patch", required=True)
    r.add_argument("--force", action="store_true", help="跳过补丁后哈希保护，强制覆盖")
    r.set_defaults(func=cmd_rollback)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
