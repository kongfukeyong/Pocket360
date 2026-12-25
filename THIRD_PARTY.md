# 第三方依赖 / 再分发边界

本项目默认仅发布自研源码，不包含下列第三方软件；用户自行获取、安装和接受各许可证。版本为原本机测试版本（并非宣称其他版本兼容）。

| 依赖 | 测试版本 / 来源 | 许可和义务 |
|---|---|---|
| Osmo Client | 1.7.0；https://github.com/luisreysan/osmo-client | 本机 LICENSE 为 MIT，NOTICE.md 另记录 prior work（osmosis MIT、dji-vcam MIT、OpenPocketCine/OpenCine Apache-2.0 等）。若复制或改写上游源码需保留原版权许可及适用 NOTICE，不能误称全部自研。首版仅调用上游正常 localhost HTTP 接口。 |
| Hugin / libpano | Hugin 2026.0.0；https://hugin.sourceforge.io/ | 本机 doc/hugin/COPYING.txt 与 doc/panotools/COPYING 为 GPLv2 文本。各组件精确 SPDX 及版本依其上游发布档案。这里只通过单独进程调用命令行，不打包/链接。若发布 GPL 二进制须按具体组件许可证提供相应源码和通知；不能只复制 MSI/EXE。 |
| Enblend | 4.3-318f560fc17c；https://sourceforge.net/projects/enblend/ | 本机 --version 报 GPL v2 或以后版本；再分发须满足 GPL 相应源码等条款。Hugin 安装自带，独立依赖。 |
| ExifTool | Hugin 所附版本；https://exiftool.org/ | 上游 Perl 工具与 Windows 包内分发组件须各自核对；本机组件 LICENSE 为 GPLv3 文本，并有独立 Strawberry Perl 许可压缩包。未单独确认具体 exe 版本，不把该文件概括为一个许可证。默认不分发。 |
| Pannellum | 2.5.7；https://github.com/mpetroff/pannellum | MIT，Matthew Petroff 的 COPYING。可再分发其 JS/CSS，但必须保留完整版权/许可声明；首版不附这两文件，仅让用户独立安装。有本地 viewer 输出含 Pannellum 完整库时，请保留其 COPYING。 |
| Python | 3.12.10；https://docs.python.org/3/license.html | PSF License 2，解释器及附带组件单独安装。 |
| Pillow | 13.0.0；https://github.com/python-pillow/Pillow | 本机包元数据 MIT-CMU，wheel 内第三方组件许可证也适用。自研拼接/演示依赖，pip 安装。 |
| Bleak | 3.1.0；https://github.com/hbldh/bleak | MIT；Osmo Client 的独立依赖，非本 GUI 的直接依赖。 |
| PyAV | 19.1.0；https://github.com/PyAV-Org/PyAV | BSD-3-Clause；wheel 含 FFmpeg 组件，其 LGPL/GPL 等许可按实际构建配置核对。独立安装，不把整套 wheel 或捆绑运行时放仓库/安装包。 |
| typing_extensions | 4.16.0；https://github.com/python/typing_extensions | PSF-2.0，Osmo Client 传递依赖。 |
| PyWinRT 包 | winrt-runtime 4.2.1 和相应 Windows API 4!10.0.28000.3231；https://github.com/pywinrt/pywinrt | 本机 runtime 元数据 MIT。Bleak Windows 传递依赖；各包按自身许可。 |
| OpenCV（本地圆周拼接） | opencv-python-headless 5.1.0.95；https://github.com/opencv/opencv-python | 元数据 Apache 2.0，wheel 附属第三方许可证另计。 |
| NumPy（本地圆周拼接） | 2.5.5；https://github.com/numpy/numpy | 本机元数据 BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0，完整组件清单在 wheel。 |

说明：MIT、BSD 等允许符合条件再分发，不等于没有义务；GPL 软件也允许再分发，但需要遵循其 copyleft、源码及安装信息等适用要求。当前只调用独立程序/正常本地 API，并未把 Hugin、Osmo Client 或 FFmpeg 集成至自研可执行文件；这不是法律意见，若将来捆绑二进制、静态/动态链接或修改上游，请另行审计。不要上传官方游戏/相机固件、第三方图标、照片或专有 SDK。

DJI、Osmo 是各自权利人的商标；本项目非官方，仅用于描述兼容设备。

## v0.2.0 启动包

启动 ZIP 按 SHA-256 取原版 CPython embeddable x64（PSF 许可与通知）、Osmo Client v1.7.0（MIT 与 NOTICE.md）、Pannellum 2.5.7（MIT COPYING），附 THIRD-PARTY-NOTICES.txt。Hugin/Enblend/ExifTool 与所有 PyPI wheels 不随包分发，首次启动从锁定官方来源下载，保留上游许可证。源码仓库不含第三方二进制。自研代码采用 MIT（见 LICENSE）；该许可不覆盖第三方依赖。
