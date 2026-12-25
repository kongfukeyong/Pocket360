# Pocket360 本地圆周全景合成

独立命令行模块。只读本轮拍摄清单与对应 JPEG，不连接相机、不上传影像、不修改已有照片或 Osmo Client。支持正常网格、带跨 ±180° 世界偏航的前后扇区、以及清单中已实际完成的部分拍摄。未拍到的区域不会填充或拉伸。只有真实重叠控制点连接且几何误差达标的结果才交付。

## Windows 从零安装

1. 安装 Python 3.12（推荐）。到 Pocket360 工具目录，使用独立虚拟环境。已有工具包的环境可直接使用：
   - `Panorama-workflow\Flow-venv\Scripts\python.exe`
   - 或创建 `.venv`，运行 `python -m venv .venv` 后执行 `.venv\Scripts\python.exe -m pip install -r Pocket360-Control\stitch\requirements.txt`。
2. 安装 Hugin 2026.0（Windows 64 位），准备 `Hugin\bin` 中的 pto_gen、pto_var、cpfind、autooptimiser、checkpto、pano_modify、nona、enblend、exiftool。用系统安装的工具时，可用 `--tools-root` 指向相应 Pocket360 目录布局；不要拷贝单个 exe 而丢失依赖。
3. 将官方 Pannellum 2.5.7 发行包中的 `pannellum.js`、`pannellum.css` 放入工具目录的 `Panorama-viewer`。查看器由它们与本次 JPEG 数据生成单个 HTML 文件，不依赖 CDN。
4. 确保工具根目录内 `Photos` 有清单所指向的原始照片目录，且目标结果的父目录存在。清单必须来自实际拍摄，不需手工修改。

## 使用（PowerShell）

```powershell
$Root = (Get-Location).Path
$Python = "$Root\.venv\Scripts\python.exe"
$Manifest = "$Root\Pocket360-Control\Runs\<本轮编号>\capture-manifest.json"
$Out = "$Root\Panorama-workflow\Results\<新的合成编号>"
& $Python "$Root\Pocket360-Control\stitch\circular_stitch.py" --manifest $Manifest --out $Out --quality preview
```

- `preview` 默认6K（6144×3072）交互预览。
- `master` 15K（15360×7680）高清母版。
- `both` 先完成6K并产出结果事件，再生成15K。
- `--match-only` 仅检查照片和几何、真实特征连接，无最终图像；适合诊断。
- `--tools-root` 可显式设定工具根目录；`--threads 1..8` 设置匹配、渲染线程建议值。
- `--out` 必须为尚不存在的新目录，且父目录已经存在。绝不覆盖既有结果。

每档完成后可在该档目录双击 `viewer.html` 拖动查看；高清图单独保存在 `master\Pocket360-panorama.jpg`。浏览器显示的是轻量纹理，不需要直接加载15K图片。黑色表示照片没有覆盖，不是黑边补图。球面覆盖按纬度加权计算，不是简单像素占比。

## UI/进度协议

stdout 每行一个 UTF-8 JSON 对象，除 Python 输入问题外不需要解析进程中文输出：

- `{"event":"progress","stage":"features","progress":0.25,"message":"…"}`：实际处理阶段，0–1 的阶段级进度（不是预计已耗时比例）；匹配与融合可能在单一阶段较久。
- `{"event":"result","quality":"preview","image":"绝对路径","viewer":"绝对路径","report":"绝对路径","coverage":0.837,"dimensions":[6144,3072],"size":4377711,...}`：已验证、可以立即展示。报告已写入；coverage 为球面固体角覆盖比例。
- `{"event":"complete","report":"绝对路径","outputs":{...}}`：全部处理完毕，退出码 0。
- `{"event":"error","stage":"failed","message":"…","report":"绝对路径"}`：非0退出；此前成功结果不删除。报告包含失败原因或分组；不要把失败流程显示成“合成成功”。
- 若UI提供停止操作，需要终止整个此合成任务的进程树（包含 Hugin 子进程），不要只杀 Python，也不要停止相机的无关进程。

输出目录下 `report.json`（原子更新）、`progress.jsonl`、本次阶段日志、PTO 项目与每档 `Pocket360-panorama.jpg`、`viewer.html`、`stitched.tif`（透明区域保留）、`real-coverage.png`。成功后只删除该档 25 等数量的本次临时重映射图层。

## 真实性 / 质量

- 扇区清单必须含每张原始文件的大小和 SHA-256。逐张重新核对；同时验证真实 JPG 内容、姿态和无重复文件。旧普通清单没有 SHA-256 时，仅计算当前指纹，报告中不冒称已对比原清单所存摘要；明显错误的摘要一律报错。
- 以实测 yaw/pitch/roll 为种子，基于球面真实重叠找候选边，再用 Hugin 和 OpenCV SIFT 匹配；若出现弱连接，先重投影到共同视角，再对实际特征作复核。不依赖拍摄顺序拼接。
- 优化共同焦距、相机旋转和实拍特征，拒绝不连接或误差过大的项目。几何通过不保证近景视差、运动物体、灯具等拼缝全无。保留拍摄曝光色彩，不强制光流或激进颜色拟合。
- 15K是按镜头角分辨率的球面画布，不等于每处细节都为15K，未覆盖处仍为空。
- 停在计划26实际25时，只使用清单的25张。未采集的天顶不自动补画；已完成但没有合法姿态／摘要的文件也不会被默默纳入。
- 单测包含合成纹理的普通网格、错误摘要、已存在的输出目录和真实输出事件；不会访问相机，也不会读取其他用户照片。命令：`python test_circular_stitch.py --tools-root <工具目录>`。


