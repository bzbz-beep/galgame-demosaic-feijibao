galgame-demosaic v8 源码包

文件：
- launcher.py           图形界面 + CLI 入口（v8）
- fast_demosaic_v8.py    扫描 / 修补 / 回滚核心（v8，修复 v7 审计 P0/P1/P2）
- triage.py              只读体检与报告
- app.ico                程序图标
- requirements.txt       Python 依赖
- galgame-demosaic.spec  PyInstaller 打包配置（与交付 exe 同一份配置，相对路径版）
- build.bat              Windows 下重新打包单文件 exe

直接源码运行：
  pip install -r requirements.txt
  python launcher.py scan <游戏目录> --out <输出目录>
  python launcher.py apply <游戏目录> --scan <输出目录>\<游戏名>\scan.json --dry-run --all-auto

重新打包：
  双击 build.bat（内部执行 python -m PyInstaller --noconfirm --clean galgame-demosaic.spec），产物在 dist\galgame-demosaic.exe

主要改动（详见《使用说明-v8.md》）：
- 替换前失败不再覆盖 patch_log.json，只写独立 journal；applied 只统计 status=applied
- 不再生成 247MB tmp_work_* 工作副本，改为内存 BytesIO 加载
- patch_logs/<批次>.json 可直接单独回滚（报告含 output_root）
- 弱名白名单属性要求材质/Shader 含 mosaic/censor 上下文
- GUI 自适应屏幕工作区，运行日志完整可见

本目录为独立修复版（仅修改 launcher.py 的窗口适配逻辑，核心 fast_demosaic_v8.py/triage.py 未改）：
- 显示后按 devicePixelRatio 将实际 frameGeometry 约束进可用工作区，并重新定位窗口
- 固定适配后的最大尺寸，避免加载候选/追加日志后窗口再次被 Qt sizeHint 撑高
- 小屏（可用高度逻辑值 < 700）时将日志框固定为 108 高，保持日志可见并把余下高度留给候选表（可滚动）
- 已验证环境：1707×960 物理屏幕 / 150% 缩放；最终窗口内容外框 1620×883，完全位于工作区内
- 重新打包后的 exe 位于上一级目录 galgame-demosaic-v8-fixed.exe
- SHA-256 见上一级目录《修复说明.md》
