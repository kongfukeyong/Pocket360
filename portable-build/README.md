# Windows x64 启动包构建

Python 3.12。将 build_portable.py 的 VENDORS 指定的三个原版档案（Python embed、Osmo Client、Pannellum）下载到缓存目录，核对固定 SHA-256。不要用运行过或修改过的相机目录。

在项目根目录运行：

    py -3.12 .\portable-build\build_portable.py --source . --cache D:\Pocket360-build-cache --out D:\Pocket360-v0.2.0-windows-x64-bootstrap.zip
    py -3.12 .\portable-build\smoke_portable.py D:\Pocket360-v0.2.0-windows-x64-bootstrap.zip --workspace D:\Pocket360-qa

第二条命令要求工作目录已存在。从干净中文路径运行离线预览，核验文件哈希、内嵌 Python、HTTP 及静态资源，不连接相机。可追加 --dependency-cache 指向完整且经过哈希核验的首启依赖缓存，测试安装、导入和工具帮助。ZIP 不包含依赖 wheel、Hugin MSI、个人数据或已经安装的依赖。

依赖来源、SHA-256 与许可见 dependencies.json。分发前核对 THIRD-PARTY-NOTICES.txt 与上游许可。
