#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fast_demosaic v6 — UnityPy 去码扫描/修补（异常自动回滚 + 退出码修正版）。

用法：
  python fast_demosaic_v6.py scan  GAME_DIR [--out OUT]
  python fast_demosaic_v6.py apply GAME_DIR --scan scan.json --dry-run
  python fast_demosaic_v6.py apply GAME_DIR --scan scan.json --ids "理想のおとうさん_Data\\sharedassets1.assets#127,理想のおとうさん_Data\\sharedassets1.assets#249"
  python fast_demosaic_v6.py apply GAME_DIR --scan scan.json --file-substr sharedassets1.assets --ids 127,249
  python fast_demosaic_v6.py apply GAME_DIR --scan scan.json --all-auto
  python fast_demosaic_v6.py rollback --patch patch_log.json

v6 相比 v5：
  1. os.replace 之后任何异常，都把 verify_all 置 False、patch_log 的 verify_ok 置 False，并自动用备份恢复；
  2. 最终统一返回非零退出码 2，不再出现 failed_after_replace 却 verify_ok=true/exit 0；
  3. 其余保留 v5：精确相对路径白名单、pending 日志、回读失败自动恢复、rollback 备份哈希预检。
"""
import argparse
import datetime
import hashlib
import json
import math
import os
import re
import shutil
import struct
import sys
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_OUT = os.environ.get("DEMOSAIC_OUT", os.path.join(os.path.expanduser("~"), "demosaic-output"))
EXTS = (".assets", ".unity3d", ".dat", ".bundle")
MAX_BYTES = 800 * 1024 * 1024
SKIP_DIRS = {"bepinex", "monobleedingedge", "autotranslator", "reipatcher"}
KW = re.compile(r"(mosaic|moza|mozic|mozik|mazic|mozaiku|mozaik|censor|demosaic|pixelate|モザイク)", re.I)
STRONG_FLOAT_KW = re.compile(r"(mosaic|censor|pixelate|demosaic|moza)", re.I)
# 只匹配 _CellSize / _BlockSize / _CellDensity 这类属性，避免 _UseClippingCanceller 被 cell 子串误命中
WEAK_FLOAT_KW = re.compile(r"^_?(?:cell|block)(?:size|density|width|height|scale)?$", re.I)
BENIGN = {"pixelsnap", "_stencilcomp", "_stencilop", "_stencilreadmask", "_stencilwritemask"}
V15 = struct.pack("<f", 15.0)
ZERO4 = struct.pack("<f", 0.0)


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
                items.append(dict(file=rel, type=tn, path_id=obj.path_id, name=name,
                                  shader_name=shader_name, shader_path_id=shader_id,
                                  evidence="名称命中关键词", action="manual", score=55))
            if tree:
                sp = tree.get("m_SavedProperties", {}) or {}
                for attr, is_int in (("m_Floats", False), ("m_Ints", True)):
                    for i, k, v, raw in _iter_pairs(sp.get(attr)):
                        ks = str(k)
                        if ks.lower() in BENIGN:
                            continue
                        prop_strong = bool(STRONG_FLOAT_KW.search(ks))
                        prop_weak = bool(WEAK_FLOAT_KW.search(ks))
                        if not (prop_strong or prop_weak):
                            continue
                        try:
                            fv = float(v)
                        except Exception:
                            fv = None
                        auto = (prop_strong or (prop_weak and bool(KW.search(context_name)))) and fv is not None and fv != 0
                        items.append(dict(
                            file=rel, type="MaterialFloat", path_id=obj.path_id,
                            name="%s / %s = %s" % (name or "?", ks, fv), prop=ks,
                            material_name=name, shader_name=shader_name,
                            shader_path_id=shader_id, value=fv, is_int=is_int,
                            evidence="Material 属性名命中关键词" + (
                                "（弱关键词，需人工确认）" if (prop_weak and not prop_strong and not auto) else ""),
                            action="material_float" if auto else "manual",
                            score=95 if auto else (60 if (fv is not None and fv != 0) else 40)))
            continue
        if tn == "Shader":
            try:
                raw = obj.get_raw_data()
            except Exception:
                continue
            sname = _get_shader_name(obj)
            offs = []
            for m in re.finditer(rb"colMask", raw):
                idx = m.start()
                pos = raw[idx:idx + 64].find(V15)
                if pos >= 0:
                    offs.append(idx + pos)
            if offs:
                items.append(dict(file=rel, type=tn, path_id=obj.path_id, name=sname,
                                  shader_name=sname, evidence="colMask 后 float 15 x%d" % len(offs),
                                  action="shader_colmask", score=100,
                                  count=len(offs), offsets=offs))
            else:
                strings = [s.decode("latin1", "ignore")
                           for s in re.findall(rb"[ -~]{4,}", raw[:min(len(raw), 2_000_000)])]
                hits = sorted({s for s in strings if KW.search(s)})[:8]
                if hits:
                    items.append(dict(file=rel, type=tn, path_id=obj.path_id, name=sname,
                                      shader_name=sname,
                                      evidence="Shader 文本命中: " + ", ".join(hits),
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
            items.append(dict(file=rel, type=tn, path_id=obj.path_id, name=name,
                              evidence="名称命中关键词",
                              action="mesh_manual" if tn == "Mesh" else "manual",
                              score=70 if tn == "Mesh" else 50))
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
    result = dict(game_dir=root,
                  scanned_at=datetime.datetime.now().isoformat(timespec="seconds"),
                  files_scanned=len(files), elapsed_s=round(time.time() - t0, 1),
                  file_info=file_info, items=all_items, errors=errors)
    with open(os.path.join(out, "scan.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    auto = [x for x in all_items if x["action"] in ("material_float", "shader_colmask")]
    manual = [x for x in all_items if x["action"] not in ("material_float", "shader_colmask")]
    lines = ["# UnityPy fast_demosaic v6 scan", "",
             "- 目录: %s" % root,
             "- 扫描文件: %d，耗时 %.1fs，候选 %d 条" % (len(files), result["elapsed_s"], len(all_items)),
             "- 可自动修补: %d 条；手动/参考: %d 条；读取失败: %d 条" % (len(auto), len(manual), len(errors)),
             "", "## 可自动修补", ""]
    for x in auto:
        lines.append("- %s | %s | PathID=%s | %s | %s" % (
            x["file"], x["type"], x["path_id"], x["evidence"], x.get("name", "")))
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
    print("下一步: python fast_demosaic_v6.py apply \"%s\" --scan \"%s\" --dry-run" % (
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


def _cleanup_work(work_in):
    try:
        if work_in and os.path.exists(work_in):
            os.remove(work_in)
    except OSError:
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
        if e["type"] == "MaterialFloat":
            try:
                tree = o.read_typetree()
                sp = tree.get("m_SavedProperties", {}) or {}
                attr = "m_Ints" if e.get("is_int") else "m_Floats"
                found = None
                for i, k, v, raw in _iter_pairs(sp.get(attr)):
                    if str(k) == e["prop"]:
                        found = float(v)
                        break
                if found is not None and math.isclose(found, float(e["new"]), rel_tol=1e-4, abs_tol=1e-4):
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
    return ok_all


def _norm_rel(text):
    return (text or "").replace("\\", "/").lower()


def _parse_selectors(text):
    """解析 --ids：支持 file#PathID 或裸 PathID（裸值必须配合 --file-substr）。"""
    if not text:
        return None
    out = []
    for raw in re.split(r"[;,]+", text.strip()):
        raw = raw.strip()
        if not raw:
            continue
        if "#" in raw:
            fpart, pid_s = raw.rsplit("#", 1)
            fpart = _norm_rel(fpart.strip())
            pid = int(pid_s.strip(), 0)
            out.append((fpart or None, pid))
        else:
            out.append((None, int(raw, 0)))
    return out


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
    backup_dir = os.path.join(out, "backup", datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
    finfo = scan.get("file_info", {})
    candidates = [it for it in scan.get("items", [])
                  if it.get("action") in ("material_float", "shader_colmask")]
    selectors = _parse_selectors(args.ids)
    file_substr = _norm_rel(args.file_substr) if args.file_substr else None
    if selectors is not None:
        if any(f is None for f, _ in selectors) and not file_substr:
            print("拒绝：--ids 使用裸 PathID 时必须同时给 --file-substr；或改用 文件名#PathID。")
            sys.exit(2)
        matched = []
        missing = []
        for fpart, pid in selectors:
            if fpart:
                # 文件#PathID：file 部分要求相对路径精确匹配，避免同名文件/备份副本同时命中
                key = fpart
                hits = [c for c in candidates
                        if c["path_id"] == pid and _norm_rel(c["file"]) == key]
            else:
                # 裸 PathID：必须配合 --file-substr，保留子串匹配
                hits = [c for c in candidates
                        if c["path_id"] == pid and file_substr in _norm_rel(c["file"])]
            if not hits:
                missing.append((fpart or "<file-substr>", pid))
            matched.extend(hits)
        if missing:
            print("拒绝：以下 --ids selector 未匹配任何自动候选:", missing)
            sys.exit(2)
        # 去重，防止同一候选被多个 selector 重复选中
        seen = set()
        candidates = []
        for c in matched:
            k = (c["file"], c["path_id"], c.get("prop"))
            if k not in seen:
                seen.add(k)
                candidates.append(c)
    elif file_substr:
        candidates = [c for c in candidates if file_substr in _norm_rel(c["file"])]
    if not candidates:
        print("没有符合条件的可自动修补候选（检查 --ids / --file-substr）。")
        return
    if not args.dry_run and selectors is None and not args.all_auto:
        print("拒绝实际 apply：请用 --ids 指定 PathID 白名单（文件名#PathID），或显式加 --all-auto。")
        sys.exit(2)
    by_file = {}
    for it in candidates:
        by_file.setdefault(it["file"], []).append(it)
    log = []
    verify_all = True
    changed_any = False
    pj = os.path.join(out, "patch_log.json")
    report = dict(time=datetime.datetime.now().isoformat(timespec="seconds"),
                  game_dir=root, dry_run=args.dry_run, keep_first=args.keep_first,
                  ids=args.ids, all_auto=bool(args.all_auto),
                  verify_ok=(None if args.dry_run else True),
                  backup_dir=None if args.dry_run else backup_dir, changes=log)
    if not args.dry_run:
        _write_json_atomic(pj, report)
    tmp_dir = os.path.join(out, "tmp_work")
    for rel, its in by_file.items():
        path = os.path.join(root, rel)
        if not os.path.exists(path):
            print("跳过（不存在）:", rel)
            continue
        meta = finfo.get(rel)
        if meta:
            st = os.stat(path)
            if st.st_size != meta.get("size"):
                print("跳过（文件大小已变，疑似版本更新）:", rel)
                continue
            if meta.get("mtime_ns") and st.st_mtime_ns != meta.get("mtime_ns"):
                print("跳过（mtime 已变，请重新 scan 或确认文件未被更新）:", rel)
                continue
        os.makedirs(tmp_dir, exist_ok=True)
        work_in = os.path.join(tmp_dir, os.path.basename(rel) + ".in")
        try:
            if os.path.exists(work_in):
                os.remove(work_in)
            shutil.copy2(path, work_in)
            env = UnityPy.load(work_in)
        except Exception as e:
            print("加载失败:", rel, e)
            _cleanup_work(work_in)
            continue
        objs = {o.path_id: o for o in env.objects}
        local_log = []
        touched = False
        for it in its:
            o = objs.get(it["path_id"])
            if o is None:
                continue
            expected_type = "Material" if it["action"] == "material_float" else "Shader"
            if o.type.name != expected_type:
                print("  跳过（对象类型不符）:", rel, it["path_id"], o.type.name, "!=", expected_type)
                continue
            if it["action"] == "material_float":
                try:
                    tree = o.read_typetree()
                    actual_name = tree.get("m_Name", "") or ""
                    want_name = it.get("material_name")
                    if want_name and actual_name != want_name:
                        print("  跳过（Material 名称不符）:", rel, it["path_id"], actual_name, "!=", want_name)
                        continue
                    sp = tree.get("m_SavedProperties", {}) or {}
                    attr = "m_Ints" if it.get("is_int") else "m_Floats"
                    newval = 0 if it.get("is_int") else 0.001
                    arr = sp.get(attr) or []
                    hit = False
                    for i, k, v, raw in _iter_pairs(arr):
                        if str(k) == it["prop"]:
                            try:
                                cur = float(v)
                                old = float(it.get("value"))
                                if not math.isclose(cur, old, rel_tol=1e-4, abs_tol=1e-4):
                                    print("  跳过（当前值已变）:", rel, it["path_id"], it["prop"], cur, "!=", old)
                                    break
                            except Exception:
                                pass
                            _set_pair_value(arr, i, raw, newval)
                            hit = True
                            break
                    if not hit:
                        continue
                    o.save_typetree(tree)
                    touched = True
                    local_log.append(dict(type="MaterialFloat", path_id=it["path_id"],
                                          prop=it["prop"], old=it.get("value"), new=newval,
                                          is_int=bool(it.get("is_int")), file=rel,
                                          material_name=actual_name))
                except Exception as e:
                    print("  失败 Material", rel, it["path_id"], e)
            elif it["action"] == "shader_colmask":
                try:
                    actual_sname = _get_shader_name(o)
                    want_sname = it.get("shader_name")
                    if want_sname and actual_sname and actual_sname != want_sname:
                        print("  跳过（Shader 名称不符）:", rel, it["path_id"], actual_sname, "!=", want_sname)
                        continue
                    raw = o.get_raw_data()
                    offsets = it.get("offsets")
                    if offsets:
                        new, n, changed = patch_colmask_offsets(raw, offsets, args.keep_first)
                    else:
                        new, n, changed = patch_colmask(raw, args.keep_first)
                    if n:
                        o.set_raw_data(new)
                        touched = True
                        local_log.append(dict(type="ShaderColMask", path_id=it["path_id"],
                                              replaced=n, offsets=changed,
                                              keep_first=args.keep_first, file=rel))
                except Exception as e:
                    print("  失败 Shader", rel, it["path_id"], e)
        if not touched:
            try:
                del o
            except Exception:
                pass
            del objs
            del env
            import gc
            gc.collect()
            _cleanup_work(work_in)
            continue
        if args.dry_run:
            print("[dry-run]", rel, json.dumps(local_log, ensure_ascii=False))
            log.extend(local_log)
            try:
                del o
            except Exception:
                pass
            del objs
            del env
            import gc
            gc.collect()
            _cleanup_work(work_in)
            continue
        bpath = os.path.join(backup_dir, rel)
        os.makedirs(os.path.dirname(bpath), exist_ok=True)
        shutil.copy2(path, bpath)
        before = sha256_file(path)
        tmp = path + ".demosaic_tmp"
        replaced = False
        try:
            data = env.file.save(packer="original")
            with open(tmp, "wb") as f:
                f.write(data)
            del env
            import gc
            gc.collect()
            # 覆盖原文件前先原子写入 pending 记录：
            # 即使 os.replace 后、最终日志更新前崩溃，rollback 也能凭 sha256_before + backup 恢复。
            for e in local_log:
                e.update(sha256_before=before, sha256_after=None, backup=bpath,
                         status="pending", verify_ok=None)
            log.extend(local_log)
            report["changes"] = log
            report["verify_ok"] = None
            _write_json_atomic(pj, report)
            os.replace(tmp, path)
            replaced = True
            after = sha256_file(path)
            changed_any = True
            for e in local_log:
                e.update(sha256_after=after)
            print("已修改:", rel, "entries=%d" % len(local_log))
            vok = _verify_changes(path, local_log)
            for e in local_log:
                e["verify_ok"] = bool(vok)
            if not vok:
                print("  !! 回读校验未通过，自动用备份恢复 ...")
                restored_ok = False
                try:
                    shutil.copy2(bpath, path)
                    restored_ok = (sha256_file(path) == before)
                except Exception as re:
                    print("  !! 自动恢复失败:", re)
                for e in local_log:
                    e["auto_restored"] = bool(restored_ok)
                    e["status"] = "auto_restored" if restored_ok else "verify_failed"
                print("  已自动恢复" if restored_ok else "  !! 自动恢复后哈希仍不符")
            else:
                for e in local_log:
                    e["status"] = "applied"
            verify_all = verify_all and vok
            report["changes"] = log
            report["verify_ok"] = verify_all
            _write_json_atomic(pj, report)
        except Exception as e:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            verify_all = False
            restored_ok = False
            if replaced:
                print("保存后处理失败，尝试自动用备份恢复 ...")
                try:
                    shutil.copy2(bpath, path)
                    restored_ok = (sha256_file(path) == before)
                except Exception as re:
                    print("  !! 自动恢复失败:", re)
            for pe in local_log:
                if pe.get("status") == "pending":
                    if replaced:
                        pe["auto_restored"] = bool(restored_ok)
                        pe["status"] = "auto_restored" if restored_ok else "failed_after_replace"
                    else:
                        pe["status"] = "failed_before_replace"
                if replaced:
                    pe["verify_ok"] = False
            report["changes"] = log
            report["verify_ok"] = False
            try:
                _write_json_atomic(pj, report)
            except Exception:
                pass
            if replaced:
                if restored_ok:
                    print("  已自动恢复；处理异常:", rel, e)
                else:
                    print("  自动恢复失败，请立即手动 rollback:", rel, e)
            else:
                print("保存失败（原文件未动）:", rel, e)
        finally:
            try:
                del o
            except Exception:
                pass
            try:
                del objs
            except Exception:
                pass
            import gc
            gc.collect()
            _cleanup_work(work_in)
    try:
        if os.path.isdir(tmp_dir) and not os.listdir(tmp_dir):
            os.rmdir(tmp_dir)
    except OSError:
        pass
    report["changes"] = log
    report["verify_ok"] = (None if args.dry_run else verify_all)
    if not args.dry_run:
        _write_json_atomic(pj, report)
        print("日志:", pj, "备份:", backup_dir, "回读:", "OK" if verify_all else "FAIL")
        print("回滚: python fast_demosaic_v6.py rollback --patch \"%s\"" % pj)
    if not log:
        print("没有实际变更。")
    if not args.dry_run and not verify_all:
        print("!! 存在回读校验失败或保存异常（已尝试自动恢复），exit 2")
        sys.exit(2)


def cmd_rollback(args):
    rep = json.load(open(args.patch, encoding="utf-8"))
    root = rep.get("game_dir")
    if not root:
        print("patch_log 缺少 game_dir，无法回滚")
        sys.exit(2)
    files = {}
    for e in rep.get("changes", []):
        b = e.get("backup")
        rel = e.get("file")
        if not b or not rel:
            continue
        slot = files.setdefault(rel, {"backup": b, "before": None, "after": None})
        slot["backup"] = b
        if e.get("sha256_before"):
            slot["before"] = e["sha256_before"]
        if e.get("sha256_after"):
            slot["after"] = e["sha256_after"]
    restored = 0
    for rel, info in files.items():
        dst = os.path.join(root, rel)
        if not os.path.exists(info["backup"]):
            print("拒绝回滚（备份文件不存在）:", info["backup"])
            continue
        bsha = sha256_file(info["backup"])
        if info["before"] and bsha != info["before"]:
            print("拒绝回滚（备份文件哈希与 sha256_before 不符）:", rel)
            continue
        cur = sha256_file(dst) if os.path.exists(dst) else None
        if info["after"] and cur != info["after"] and not args.force:
            print("拒绝回滚（当前文件 sha256 与补丁后不一致，可能已被更新）:", rel)
            continue
        shutil.copy2(info["backup"], dst)
        got = sha256_file(dst)
        if info["before"] and got != info["before"]:
            print("回滚后哈希不符:", rel, got, "!=", info["before"])
            continue
        restored += 1
        print("已还原:", dst)
    print("还原 %d 个文件" % restored)


def main():
    ap = argparse.ArgumentParser(description="UnityPy 快速去码扫描/修补 v6")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="只读扫描候选")
    s.add_argument("game_dir")
    s.add_argument("--out", default=None)
    s.set_defaults(func=cmd_scan)
    a = sub.add_parser("apply", help="按 scan.json 修补（先备份）")
    a.add_argument("game_dir", nargs="?", default=None)
    a.add_argument("--scan", required=True)
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--ids", default=None, help="白名单，例如 sharedassets1.assets#127,sharedassets1.assets#249；裸 PathID 必须配合 --file-substr")
    a.add_argument("--file-substr", default=None, help="只处理路径包含该子串的候选")
    a.add_argument("--all-auto", action="store_true", help="显式允许处理全部自动候选")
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

