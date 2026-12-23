# Pocket360 · 从零开始部署（Windows 10/11，64位）

这是一个独立的本地全景实验工具：在电脑上看自己的 DJI Pocket 4 实时画面、手动小幅四向运动/回正、拍摄多张照片、用 Hugin 本地拼接，再用 Pannellum 拖动观看。不代表 DJI 官方软件，也不保证所有型号/固件兼容。

**v0.1.0 私有测试版（源码安装包），无正式开源许可证。** 相机连接、控制、拼接和查看均仅本地；不上传照片，不自动连接相机，不需要第三方账号、密钥或特定设备ID。

## 快速安装（先解压）

1. 在 Releases 下载 `Pocket360-v0.1.0-windows-source.zip`，完整解压到任意自己选择的文件夹，再打开解压后的 `Pocket360-v0.1.0` 文件夹。
2. 确认该文件夹中同时有 `Install-Python-Dependencies.bat`、`requirements.txt`、`Start-Pocket360.bat`。安装 Python 后，**直接双击 `Install-Python-Dependencies.bat`**，按提示输入 `INSTALL`；无需自己在 `C:\Users` 等其他目录执行 `pip -r requirements.txt`。如选择手动命令，先在资源管理器项目文件夹地址栏输入 `powershell` 回车。
3. 按下文准备上游 Osmo Client、Hugin 和 Pannellum（需各自官方下载，ZIP 不包含它们）；准备完毕双击启动脚本。

当前 Windows x64 主力机已验证核心工作流，ARM64 Windows（例如 MateBook E Go）及其第三方工具的真实安装与运行尚未验收。不要把源码包当作完整安装器或通用平台支持承诺。

## 1. 准备项目和软件

1. 把项目解压到自己容易找到的位置，例如 D:\Pocket360。任何磁盘都可以，不需要作者的路径，不建议解压到系统目录。
2. 在文件资源管理器中进入该文件夹，地址栏键入 powershell 后回车。下文均在这个 PowerShell 中运行。. 表示当前目录。
3. 组件分别下载和安装，不是将全部第三方软件捆绑在一起的安装包。

| 软件 | 官方下载地址 / 测试版本 | 用途 |
|---|---|---|
| Python | [3.12.10 Windows installer (64-bit)](https://www.python.org/downloads/release/python-31210/)（测试版本；其它版本兼容性未验证） | 运行脚本 |
| Pillow | [PyPI 13.0.0](https://pypi.org/project/pillow/13.0.0/)（下方命令安装） | 验证、生成图像 |
| Pannellum | [官方下载 2.5.7](https://pannellum.org/download/) / [发布页](https://github.com/mpetroff/pannellum/releases/tag/2.5.7) | 浏览全景 |
| Hugin | [官方下载](https://hugin.sourceforge.io/download/)；选Windows 64位2026.0.0 | 拼接照片 |
| Osmo Client | [原作者1.7.0正式发布](https://github.com/luisreysan/osmo-client/releases/tag/v1.7.0) | 正常蓝牙/Wi-Fi连接自己的相机与预览 |

**本教程供实际拥有兼容 Pocket 相机的用户使用；不提供虚拟相机或样例成品。**

## 2. 安装 Python 和 Pillow

- 从上面 Python 官方页面选 Windows installer (64-bit)，运行安装器，建议勾选 Add python.exe to PATH，普通用户安装即可。
- 安装完关闭原 PowerShell，在项目目录打开新的 PowerShell，输入：

      py -3.12 --version

  应显示 Python 3.12.x。若 py 找不到，检查 Python Launcher 是否安装。不要关闭安全防护。
- 双击 Install-Python-Dependencies.bat，阅读提示并键入 INSTALL。它只在本项目创建 .venv 并从官方 PyPI 安装指定 Pillow，不会开相机或安装其他组件。或手动运行：

      py -3.12 -m venv .venv
      .\.venv\Scripts\python.exe -m pip install --index-url https://pypi.org/simple -r requirements.txt

  .venv 是独立环境，不影响系统其它 Python 包。PyPI 不通时检查网络或稍后重试，勿使用来源不明的脚本。

## 3. 安装本地 Pannellum

- 打开 [Pannellum 官方下载页](https://pannellum.org/download/)，点 Download Pannellum 2.5.7（选编译好的版本，不仅是未编译源码）。
- 解压，在本项目下建立 Panorama-viewer 文件夹，放入 pannellum.js、pannellum.css 及原许可 COPYING。如果精简包没有 COPYING，从 [2.5.7 上游发布源码](https://github.com/mpetroff/pannellum/releases/tag/2.5.7)找到并保留原文。目录应该为：

      Pocket360/
        Start-Pocket360.bat
        Pocket360-Control/
          dashboard.py
          index.html
          manual.py
        Panorama-workflow/
          stitch.py
          stitch_exposure_lock.py
        Panorama-viewer/         <- 自己创建、放入三个文件
          pannellum.js
          pannellum.css
          COPYING
        .venv/                  <- 先前安装生成

- 已经在别处下载？不必复制，在当前 PowerShell 设置自己的路径：

      $env:POCKET360_PANNELLUM_DIR='D:\Downloads\pannellum\build'

  COPYING 可位于 build 或上一级。环境变量仅对当前 PowerShell 与它启动的程序有效。

## 4. 检查 GUI 依赖

      .\.venv\Scripts\python.exe -X utf8 check_setup.py

检查只读取本地文件及 Python 包，不联网、不动相机。GUI core dependencies 显示 PASS 即核心依赖齐全，Hugin/Osmo Client 的缺失项请按下面继续安装。

全部组件完成后双击 **Start-Pocket360.bat**（也可从当前 PowerShell 运行 .\.venv\Scripts\python.exe -X utf8 Pocket360-Control\dashboard.py）。浏览器打开 http://127.0.0.1:8100/。未连接相机时显示真实离线状态、操作按钮禁用；没有真实合成时成品栏为空。不自动创建虚拟图像/相机，不自行启动连接。第一次采集前继续完成后续步骤。

空闲时可在原终端 Ctrl+C 正常退出；有任务时不要强关。

## 5. 安装 Hugin（真正拼接前）

- 从 [官网](https://hugin.sourceforge.io/download/) 选择 Hugin 2026.0.0 Windows 64位安装包，正常运行官方安装器，保留完整工具和许可。不要只复制 hugin.exe。
- 在资源管理器寻找安装的 bin 目录（可搜索 pto_gen.exe），例如 C:\Program Files\Hugin\bin；在当前项目 PowerShell 设置实际路径：

      $env:POCKET360_HUGIN_BIN='C:\Program Files\Hugin\bin'
      .\.venv\Scripts\python.exe -X utf8 check_setup.py

- 未设置变量则找项目下 Hugin/bin。需要 pto_gen、pto_var、cpfind、cpclean、autooptimiser、checkpto、pano_modify、hugin_executor、nona、Enblend、ExifTool。
- 若 ExifTool 缺失，按 [上游Windows安装说明](https://exiftool.org/) 独立安装完整工具及伴随文件/许可，使 Hugin bin 中有可用 ExifTool；不要搬动单个 EXE 混用 DLL。所有所需工具齐全再拼接。

## 6. 安装 Osmo Client（只在需要相机时）

1. 打开[1.7.0 正式发布](https://github.com/luisreysan/osmo-client/releases/tag/v1.7.0)，下载上游 ZIP 或此 tag 的完整源码，解压至项目下 osmo-client-1.7.0 文件夹。打开确认里面有 osmo_client.py、requirements.txt、LICENSE、NOTICE.md，不是再套一层同名目录。
2. 在项目根目录创建和 GUI 分开的专用 Python 环境，按上游文件明确安装依赖：

      py -3.12 -m venv .osmo-venv
      .\.osmo-venv\Scripts\python.exe -m pip install --index-url https://pypi.org/simple -r .\osmo-client-1.7.0\requirements.txt

   上游另需 Bleak、PyAV、Pillow 等。不需要虚拟摄像头插件，不需要管理员。
3. 双击 **Start-Osmo-Client.bat**。它启用上游 --off、--no-delete、--downloads 本项目Photos：启动不自动连接、保留相机原图、下载写入本项目 Photos/。手动打开 http://127.0.0.1:8091/，不需要本项目读取密码。

完整目录示意：

      Pocket360/
        Start-Pocket360.bat
        Start-Osmo-Client.bat
        .venv/
        .osmo-venv/
        osmo-client-1.7.0/
          osmo_client.py
          LICENSE
          NOTICE.md
        Photos/                <- 私人照片，不提交
        Panorama-viewer/
        Pocket360-Control/
        Panorama-workflow/

已有独立 Osmo Client 可直接使用，但需先确认启动参数 --off --no-delete --downloads 当前项目Photos绝对路径。否则本程序会拒绝核对无关目录。避免两个进程同时使用8091，不编辑上游协议。

## 7. 正常配对、首次校准和四向控制

1. 电脑须有蓝牙 BLE 和 Wi-Fi；Pocket 4 用蓝牙发现/配对，Wi-Fi 负责实时预览和下载。单网卡加入相机网络可能暂时失去互联网；如需上网可以使用有线/USB共享等另一个网络，不要强改路由或关闭安全防护。
2. 开启自己的相机，确保云台无遮挡。在 Osmo Client 网页 Cameras / Nearby 点自己的设备 Link，在相机上手动批准“OSMO”。若不出现或拒绝，查看上游兼容性和常规连接说明，不做绕过或连接他人设备。
3. 先确认 Osmo Client 有正常预览，再启动正式 Pocket360。控制台在可见页面独立订阅上游正常本机 MJPEG 连续预览（最多24帧/s；显示速率取决于相机、网络与浏览器），由原生图片控件接收，失败时自动切换普通JPEG快照（最多10次/s），与原客户端标签页的页面刷新解耦；控制台切至后台时自动暂停预览，返回后恢复。断线或帧陈旧时显示等待，不自动连接/拍摄。原客户端切后台后真实相机持续更新仍需实机验收。相机设为普通 Photo（拍照）、1×、镜头朝前、Follow或Direction Lock、非自拍、JPEG。
4. 温度、电量、姿态均正常且本人在场时，在自动采集区选择计划并点击开始采集。缺失、过期或与相机不匹配的校准会在同一任务中自动执行一次（无快门、无原生速度改变），成功并重新预检后才拍摄；失败即停止。有效校准45分钟内复用。
5. 可直接点中间回正、上下俯仰及左右水平键：每次一次低速短脉冲，实际角度随相机响应，不承诺固定5°。普通四向轻推、回正无需速度校准，但仍须本人在场、云台无遮挡、相机在线、状态鲜活、任务空闲、电量与温度预检。普通四向与原客户端同义方向，不做角度定位或读回匹配；单次仅0.15秒短按并明确归零，由原客户端看门狗兜底。自动回正和全景仍保留姿态与范围检查。自动全景仍需45分钟内有效速度校准，缺失时只在用户点击开始采集后自动完成。任务执行时禁止手动动作，不要同时在原 Osmo Client 操作。各操作直接点击启动，错误和进度显示在按钮旁，不重复弹窗；系统正常配对确认仍由用户完成。
6. 实体动作启动电量至少30%、温度≤50℃且状态可信；执行中电量<20%、温度≥55℃、遥测异常/失联/姿态超界即停止。试验阈值不是厂商额定极限。不要在无人值守、底座不稳或云台无遮挡无法确认时操作。

### 建议统一曝光（非硬性要求）

在 Osmo Client 或相机正常设置里选择 Manual 手动曝光，按现场光线选择 ISO、快门、固定白平衡。先看预览、拍少量照片验证 EXIF 和亮暗，不照搬别人的房间参数。实际样本已验证 ISO200、1/160、5000K 下连续25张曝光、手动WB一致，仅适合当时环境。

GUI 默认25张采集沿用相机当前设置，不会自行锁曝光；首版普通清单由脚本自动生成，只有人工独立确认曝光/WB确实固定的清单才能使用固定曝光拼接方案。

## 8. 采集、拼接、查看

1. 固定底座，不移动电脑/拍摄对象。按需要设置行列、水平与俯仰半角、速度目标，查看行内计划后直接点击开始采集。默认5×5蛇形运动、逐张停稳后按一次快门，不强行接近机械极限。
   - 默认 5×5（25张）已经实机验证。行/列可各设1–9，总数2–49；>25张是模拟测试范围，尚未实机验证，请在相机旁、云台无遮挡时尝试。
   - 水平/俯仰填写中心两侧的半角（上限±45°/±40°），单列/单行对应角度设0。相邻水平6–35°、俯仰12–25°，保留重叠。请求速度4–60°/s只是校准选择目标，实际取现有标定所允许的档位，接近目标时会减速，不承诺达到请求速度。温度、电量、姿态、超时和停稳保护仍有效。
   - 页面给出估算张数、实际存储/耗时参考；真正覆盖范围和图像尺寸以拼接报告为准。49张合成需求更多磁盘空间；若达到温度、反馈或资源保护阈值则停止，不强行继续。
2. 查看实际张数和日志。只有达到本次计划的确切JPEG数量并下载核对长度后，才会在 Pocket360-Control/Runs/ 写入本地清单 JSON。照片保存到 Photos/，不删除原图。
3. 拼接面板选择清单，点击开始本地拼接。Hugin 按匹配控制点、几何优化、投影融合、成品检查依次执行，在 Panorama-workflow/Results/ 生成新目录不覆盖旧结果。完成后选择新版本拖动查看；失败保留日志和原图。
4. 普通拼接可能调整亮度。若已独立验证一组照片确实锁曝光，使用固定曝光脚本：

      .\.venv\Scripts\python.exe Panorama-workflow\stitch_exposure_lock.py ".\Pocket360-Control\Runs\你的清单文件.json" --fine-seam --viewer

   从资源管理器复制真实清单名、保留引号。不要伪造姿态/设备ID或修改EXIF。普通版本用 stitch.py 执行同样命令。快档、光流和多频带候选仍为实验，**首版源码不包含这些优化，不承诺快档效果或速度**。
5. 输出 Pocket360-panorama.jpg、panorama.pto、report.json 和可选 viewer.html。全景是真实部分球面，不冒充完整360°。viewer.html 内嵌 JPEG 及 Pannellum 许可，**其中整张图可能是私人照片，不要上传。**

## 9. 常见问题

| 现象 | 解决办法 |
|---|---|
| Python/pip找不到 | 新开PowerShell运行 py -3.12 --version，确认官方安装完成。 |
| Pannellum未安装 | 检查 Panorama-viewer 下 JS、CSS、COPYING，勿仅放 ZIP。 |
| 相机离线 | 打开8091，确认Osmo Client正常配对，GUI不自动连。 |
| 控制与采集按钮灰色 | 相机鲜活朝前、Photo 1×、温度电量姿态符合预检，没有正在运行任务，自动采集需要速度校准（启动时自动完成）；普通手动和回正在安全范围无需校准。 |
| 相机过热/预览卡/显示−179°等 | 停止，不重试或绕过阈值，自然冷却，等真实姿态恢复；必要时用相机物理控制回正。 |
| Photos有图但没清单 | 可能只拍部分或下载未验证；勿把所有照片强当本次采集，先看日志。 |
| Hugin命令缺失 | 运行 check_setup.py，确认完整bin，不复制未知DLL。 |
| 拼接失败、重影、接缝 | 固定相机、增加重叠、统一曝光，避免近距离物体；错误大/匹配断开宁可停止。 |
| 8100已占用 | 先确认是否旧控制台，别关不明进程；可用 .\.venv\Scripts\python.exe Pocket360-Control\dashboard.py --port 8105。 |
| WebGL加载失败 | 用正常Edge/Chrome和硬件加速，检查浏览器设置，或直接查看本地JPEG。 |

## 10. 测试与隐私

- 上游 Osmo Client 1.7.0 README 将 Pocket 4/4P 标记为 experimental。我们在一台本机实际验证了自己的 Pocket 4 校准、25张采集、统一曝光EXIF和Hugin拼接；不能代表上游全面兼容，也未逐一验证其它相机、固件和新电脑。新增四向微调当前仅模拟/离线验证，尚未实体相机验收。
- 干净源码在独立测试路径完成真实浏览器加载、Hugin自生成测试图拼接和模拟安全回归；测试数据不随源码发布。首次下载、安装网络和其它系统的设备配对仍取决于用户环境。
- 开发者离线回归（非用户部署步骤，不访问相机）：

      .\.venv\Scripts\python.exe Pocket360-Sweep-MVP-v8-continuous-thermal.py --self-test
      .\.venv\Scripts\python.exe Pocket360-Control\manual.py --self-test
      .\.venv\Scripts\python.exe Panorama-workflow\stitch.py --self-test

- 私人照片、内嵌图片的HTML、实际清单、日志、校准配置、设备信息、上游软件/venv/二进制均不应进入Git。上游 Windows 配置 %LOCALAPPDATA%\osmo-pc\cameras.json 保存相机标识及 Wi-Fi/共享网络密码，邻近缓存可能有缩略图和文件列表。绝不可上传整个 osmo-pc 目录或其中任何缓存/配置；本项目无需访问该目录。gitignore是第二道防线，提交前仍需审计文件清单。
- 依赖许可见 THIRD_PARTY.md；正式公开前由所有人批准 LICENSE。LICENSE-PROPOSAL.md 是建议，未授予版权许可。
