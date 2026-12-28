# 游戏去码工具 v6（galgame-demosaic 便携版 · 可执行版）

把 `galgame-demosaic-portable.zip` 里的两个 Python 脚本（`triage.py`、`fast_demosaic_v6.py`）和 UnityPy 依赖一起打包成了 **单个 Windows exe**。目标电脑不需要装 Python，双击就能用；同时保留原来的命令行参数，方便脚本调用。

- 文件：`galgame-demosaic.exe`（约 52.6 MB，Windows 64 位）
- SHA-256：`A7980121EABDE2B3CA024992BC8F448307B0D0EA179DAE157AC822BDE43C5ABA`
- 界面：PySide6 图形界面 + 原有命令行透传
- 原压缩包和原 skill 的任何文件都没有被修改

## 一、直接使用

1. 把 `galgame-demosaic.exe` 放到任意文件夹（路径尽量全英文、无空格更稳妥），双击运行。
   - 首次启动需要解压运行库，大约 **5～10 秒**才出窗口，属正常现象。
2. 选择 **游戏根目录**（含游戏 `.exe` 和 `*_Data` 的文件夹），输出根目录可留空。
   - 留空时，默认写到 `C:\Users\<你的用户名>\demosaic-output\<游戏名>\`。
3. 按窗口里的编号顺序操作即可（见下）。

> 如果弹出 Windows SmartScreen“已保护你的电脑”：点“更多信息 → 仍要运行”。这是无签名 PyInstaller 单文件程序的常见提示。个别杀软可能误报，添加信任即可。

## 二、图形界面操作顺序

| 按钮 | 做什么 | 是否改游戏 |
|---|---|---|
| ① 只读体检 | 判断引擎（Unity/Unreal）、Mono/IL2CPP、位数、BepInEx 状态、关键词线索 | 否 |
| ② 扫描候选 | 用 UnityPy 只读扫描 `*_Data`，列出候选并生成 `scan.md` / `scan.json` | 否 |
| 候选列表 → “选”列 | 点击勾选要修补的条目（**默认全不选**）；灰色“手动”候选脚本不会自动改 | — |
| ④ 预演（不改文件） | 只打印将要修改的内容，不动游戏文件 | 否 |
| ⑤ 修补选中（先备份） | 自动备份后修改，改完回读校验；失败自动用备份恢复 | 是 |
| ⑥ 回滚上次修补 | 按 `patch_log.json` 还原为修改前的文件并校验哈希 | 是（还原） |

推荐流程：选目录 → ① 只读体检 → ② 扫描候选 → 勾选候选 → ④ 预演 → ⑤ 修补 → 进游戏确认画面；效果不满意或破图就点 ⑥ 回滚。

### 输出目录里有什么

```
<输出根目录>\<游戏名>\
├─ triage.md / triage.json     ① 体检报告
├─ scan.md / scan.json         ② 扫描报告（scan.json 是修补依据）
├─ backup\<时间戳>\             ⑤ 修改前的原文件备份
└─ patch_log.json              ⑥ 回滚用的补丁日志（含 sha256）
```

## 三、命令行用法（与原脚本一致）

```powershell
# 体检
.\galgame-demosaic.exe triage "D:\Games\SomeGame" --out "D:\demosaic-out"

# 只读扫描
.\galgame-demosaic.exe scan "D:\Games\SomeGame" --out "D:\demosaic-out\SomeGame"

# 预演（不改文件）
.\galgame-demosaic.exe apply "D:\Games\SomeGame" --scan "D:\demosaic-out\SomeGame\scan.json" --dry-run

# 按白名单修补（完整相对路径#PathID）
.\galgame-demosaic.exe apply "D:\Games\SomeGame" --scan "D:\demosaic-out\SomeGame\scan.json" --ids "SomeGame_Data\sharedassets1.assets#127"

# 回滚
.\galgame-demosaic.exe rollback --patch "D:\demosaic-out\SomeGame\patch_log.json"
```

`.\galgame-demosaic.exe --help` 可查看全部参数。实际 apply 必须给 `--ids` 或显式 `--all-auto`，否则拒绝并退出码 2。

## 四、安全机制（沿用原脚本，未改动核心逻辑）

- scan / triage 只读，不修改游戏；
- 实际修补必须勾选具体候选（白名单），脚本不会偷偷全改；
- 修改前先写备份与 pending 日志；修改后重新加载文件回读校验；
- 回读失败或保存异常会自动用备份恢复，退出码 2；
- rollback 前校验备份和当前文件哈希，不匹配就拒绝还原；
- 只自动处理 `MaterialFloat`（材质数值）与 `Shader colMask` 两类候选；删 Mesh、清贴图等“手动”候选仍需按说明走 UABEA / 3Dmigoto / BepInEx。

## 五、实测记录（2026-12-28）

在一份真实游戏资产副本上（《孕育摇篮之卵》的 `sharedassets2`，仅复制到临时目录测试，未改动原游戏）：

- 扫描命中 3 条候选，其中可自动修补 1 条：`MosaicShader / _MosaicSize = 200.0`；
- dry-run：打印 `_MosaicSize 200.0 → 0.001`，文件 SHA-256 不变；
- apply：修改成功，回读显示 `_MosaicSize=0.001`，生成 `backup\` 与 `patch_log.json`；
- rollback：还原后文件 SHA-256 与原始文件完全一致；
- 同一流程分别用命令行和图形界面各跑通一遍；另外验证了不带 `--ids` 的 apply 会被拒绝（退出码 2）；
- 图形界面双击启动（父进程 explorer）时控制台窗口会自动隐藏，只留工具窗口。

**验证边界**：只验证了文件层面的改值、回读与回滚，没有启动游戏看画面；Shader colMask 分支仍未在真实游戏命中（只有原版的合成字节测试）。

## 六、常见问题

- **能不能去码？** 只对“运行时码”（Material 数值 / Shader colMask，或按说明走 UABEA 等）有效；贴着皮肤不动、贴图本身画死的烘焙码拿不回原画面。
- **点了没反应/找不到候选？** 看输出目录里的 `scan.md`：没有自动候选时，看“需人工确认 / manual”段按说明手动处理。
- **修补后游戏崩溃或破图？** 用 ⑥ 回滚，或按 `patch_log.json` 跑 `rollback`。
- **“colMask 保留第一个 15”是什么？** 对应原脚本 `--keep-first`：全部 15→0 后细节丢失时，再试着保留第一个 15。
- **杀毒报毒？** PyInstaller 单文件包偶尔被误报，可自行用 `源码` 里的 `build.bat` 重新构建。

## 七、源码与重新构建

`galgame-demosaic-源码.zip` 内含：

- `launcher.py`：图形界面 + 命令行入口（PySide6）
- `fast_demosaic_v6.py`、`triage.py`：原便携版脚本，未改动
- `app.ico`、`requirements.txt`、`build.bat`

需要 Python 3.9+（含 pip）和 Windows；在 Windows 上双击 `build.bat` 或在源码目录执行：

```powershell
python -m pip install -r requirements.txt
pyinstaller --noconfirm --clean --onefile --console --name galgame-demosaic --icon app.ico --paths . --add-data "app.ico;." --collect-all UnityPy --collect-all lz4 --collect-all brotli --collect-all etcpak --collect-all texture2ddecoder --collect-all astc_encoder --collect-all fmod_toolkit --hidden-import _brotli --exclude-module PySide6.QtWebEngineCore --exclude-module PySide6.QtWebEngineWidgets --exclude-module PySide6.QtQml --exclude-module PySide6.QtQuick --exclude-module PySide6.Qt3DCore --exclude-module PySide6.QtMultimedia --exclude-module PySide6.QtPdf launcher.py
```