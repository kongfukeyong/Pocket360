# Pocket360 · 自由标定实验预发布

在 Windows 上控制自己的 DJI Pocket 4，按球面选区自动拍摄照片，结束后统一下载，用 Hugin 在本机合成，再交互式查看全景。非大疆官方软件。

**v0.3.0-alpha.1 实验版候选（基于 v0.2.0）。** 自研代码采用 [MIT](LICENSE)；第三方组件保留原许可，详见 THIRD_PARTY.md。项目不上传照片，不自动配对，不要求账号或密钥。

## 推荐安装：便携版

1. 在仓库 Releases 下载 Pocket360-v0.3.0-alpha.1-windows-x64-calibration-bootstrap.zip，完整解压至可写的普通文件夹，例如 D:\Pocket360。不要直接从压缩包启动。
2. 初次使用让电脑联网，双击 Start-Pocket360.cmd。程序会从锁定的官方来源下载约 142 MiB 的 Python wheel 与 Hugin 安装档，核验 SHA-256 后解包至项目目录；无需配置系统 Python、pip 或 PATH。受管电脑禁用 Windows Installer 时可能无法完整准备。
3. 启动后打开本机的两个页面：8091 是原版 Osmo Client，8100 是 Pocket360。先在 Osmo Client 中手动配对相机并连接相机 Wi-Fi。连接相机时可能需要第二个网络接口来同时使用互联网。
4. 在 Pocket360 中确认实时预览与相机状态正常。选取球面区域或点击全选可拍区域，设置拍摄参数。点击拍全景自动计算路线。开拍前将相机底座固定，留足运动空间。
5. 自动执行前后扇区和顶部补拍（满足条件时），照片统一下载核验。独立显示运动机位、快门应答和原图验证；中断不会自动重试不确定的快门。
6. 在“本轮全景合成”选择 6K 预览或 15K 母版，点击“开始合成”。完成后在“合成效果”自动显示，也可选择历史版本。未拍到的黑色缺口不会补造。
7. 停止任务后在启动终端按 Ctrl+C 正常退出。如果端口占用，只关闭自己的旧程序。

初次准备后保留整个目录。可以在联网的 Windows x64 电脑先用 Prepare-Offline.cmd 下载依赖，再搬运原始 ZIP 与完整 downloads-cache 文件夹进行离线安装。仅查看控制台可双击 Offline-Preview.cmd（不连接相机，不生成虚拟照片）。

## 自由标定（实验功能）

打开控制台的“自由标定 · 实验”。连接自己的设备，然后新建本轮本机档案。通过物理摇杆或原版 Osmo Client **手动移动并停稳**，确认前向和（可选）后向各自的参考位、左/右/上/下端点。无需到机械极限，不改变相机模式和底座，每次确认跨三个真实遥测窗口，读数不稳定或断线不保存。未公布姿态读数的机型无法记录，不能用猜测值补全。

记录以型号和本轮档案为单位，不保存蓝牙地址、序列号或个人照片；可以导出/导入 JSON，导入和重启前的旧档案只读。预览显示相对各自参考位的原始最短角差及按用户间隔生成的候选网格。方向折返或轴耦合时只画已测点；独立端点不证明组合可达性。两个扇区不假定 180° 关系，不能用该档案启动自动拍摄或改变现有 Pocket 4 主路线。新机型的实际映射、运动、图像格式、接缝和覆盖仍待社区逐项确认。

## 水平控制分区

![Pocket360 水平极限分区图](docs/horizontal-sector-diagram.png)

图示记录原生回中参考下的已观测端点（包括前向左端 −48.1°、前向右侧 162.5°、后向右侧卡点 168.7° 与后向左端 −134.9°）。这些值用于分区与名义重叠规划，不代表每个姿态或极限均可靠可达。角度与相机的实际姿态和覆盖均由实拍确认，图示中的理想视野不意味着软件已实测覆盖整个球面。

## 拍摄参数

默认沿用原先规则：锁定开拍时的有效曝光和白平衡。高级拍摄设置可独立选自动曝光、手动 ISO / 快门、自动白平衡或手动色温。手动下拉读取相机公布的可选参数；开始拍摄时才应用所选设置，验证后才拍照。每张清单记录快门前的真实测光数据，结束后尝试恢复原设置。自动测光随场景变化，可能使照片间色彩与亮度更难匹配。新增自定义曝光目前尚未实机重新验收。

## 从源码安装（开发调试）

Windows 10/11 x64。以下均在项目根目录的 PowerShell 中运行。

1. 安装 [Python 3.12.10 x64](https://www.python.org/downloads/release/python-31210/)（包含 Launcher 和 pip）。创建独立虚拟环境，安装 GUI 与拼接依赖：

       py -3.12 -m venv .venv
       .\.venv\Scripts\python.exe -m pip install --index-url https://pypi.org/simple -r requirements.txt

2. 下载 [Pannellum 2.5.7](https://github.com/mpetroff/pannellum/releases/tag/2.5.7) 发行包，创建 Panorama-viewer 目录并存放 pannellum.js、pannellum.css、完整 COPYING；也可设置 POCKET360_PANNELLUM_DIR 指向对应目录。
3. 安装 [Hugin 2026.0.0](https://hugin.sourceforge.io/download/) Windows x64。保留完整工具及许可，设置真实 bin 路径，例如：

       $env:POCKET360_HUGIN_BIN = 'C:\Program Files\Hugin\bin'

   如果使用项目目录的 Hugin，工具默认位于 Hugin/bin。还需 Hugin 的相应命令行工具、Enblend 与 ExifTool，不要仅复制单个 EXE。
4. 下载 [Osmo Client v1.7.0](https://github.com/luisreysan/osmo-client/releases/tag/v1.7.0) 原版源码，完整解压到 osmo-client-1.7.0（包括 osmo_client.py、requirements.txt、LICENSE、NOTICE.md）。安装独立环境：

       py -3.12 -m venv .osmo-venv
       .\.osmo-venv\Scripts\python.exe -m pip install --index-url https://pypi.org/simple -r .\osmo-client-1.7.0\requirements.txt
       .\Start-Osmo-Client.bat

5. 执行 .\.venv\Scripts\python.exe -X utf8 check_setup.py 检查本地依赖。双击 Start-Pocket360.bat 或在当前终端运行：

       .\.venv\Scripts\python.exe -B -X utf8 .\Pocket360-Control\dashboard.py

   仅验证界面可在末尾加 --offline-test。

## 设备兼容性

| 设备 | Pocket360 当前状态 |
|---|---|
| DJI Pocket 4 | 一轮完整规划路线已实拍 26/26 张并核验、合成；不意味着整球每个方向全部覆盖。 |
| DJI Pocket 3 | 上游 Osmo Client 已有硬件测试；Pocket360 本身的路线、角度、校准、拍摄格式和覆盖未验证。 |
| DJI Pocket 4 Pro (4P) | 上游协议候选；Pocket360 尚未实机验证。 |
| DJI Pocket 1 / 2 | 不支持原版旧配件连接方式。 |

参见 [Osmo Client 上游兼容性](https://github.com/luisreysan/osmo-client#compatibility)。不把 Pocket 4 的角度范围、姿态映射或相机格式直接用于未验证设备。

## 验证范围

- 一轮真实 Pocket 4 采集完成 26/26 张，原图全部核验。6K 圆周全景合成完成，6144×3072，图像有效覆盖约 83.47%，控制点平均误差约 1.20 px；不表示完整 360°×180° 都已拍摄。
- 自动结果登记、嵌入 WebGL 查看器、历史版本与运动进度显示已经用实际成品验证。
- 默认锁定曝光流程通过实机测试；新增自定义曝光/色温模式通过代码及参数校验和前端测试，待下一轮真实拍摄核实。没有逐一验证所有设备、固件、姿态。
- 便携版是首启联网的启动包，并非完全离线安装软件。Hugin 和 Python 第三方 wheel 不随 ZIP 分发，由首次启动下载；详见 [第三方](THIRD_PARTY.md) 与构建文件中的锁定依赖。
- 本仓库无个人照片、结果、配对信息、日志、口令、临时会话或安装环境。运行产物留在本机，请勿上传运行过的文件夹。

## 开发者

[圆周合成](Pocket360-Control/stitch/README.md)、[扇区采集](Pocket360-Two-Sector/README.md)、[便携包构建](portable-build/README.md)、[反馈模板](DEVICE_TEST_TEMPLATE.md)。

实验版自由标定仅经过隔离代码、离线界面及格式测试，未使用真实相机重新测试；不会改变 v0.2.0 的实机结论。
