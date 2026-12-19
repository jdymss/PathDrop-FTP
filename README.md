# PathDrop FTP

![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![Python: 3.12+](https://img.shields.io/badge/Python-3.12%2B-green.svg)

一款基于 Python Tkinter 开发的桌面端 FTP/FTPS 文件与目录传输工具，支持指定远程上传目录、不存在目录自动递归创建、整目录批量上传/下载、可视化远程目录树浏览以及本地配置加密存储。

## 界面预览

![PathDrop FTP 界面预览](assets/preview.png)

## 核心功能

1. **指定远程上传目录与自动建目录**
   - 上传单个文件或整个文件夹时，可自由指定远程目标目录（例如 `/data/2026/upload`）。
   - 若远程目录不存在，程序会在传输前自动逐级创建目录（`MKD`）。
2. **本地文件与文件夹批量传输**
   - 支持单文件上传（可自定义远程文件名）与单文件下载。
   - 支持选择整个本地文件夹批量上传，保留完整子目录结构；也支持整个远程目录递归下载。
3. **可视化远程 FTP 目录树**
   - 点击“浏览远程目录”可弹窗查看远程目录树，支持展开子目录、在线新建远程目录、一键选定目标上传目录。
4. **常用主机配置与密码加密存储**
   - 支持保存多组常用主机（地址、端口、账号、加密密码、默认远程目录、FTPS、被动模式）。
   - 密码使用本地随机密钥种子 + `PBKDF2HMAC` + `Fernet`（AES-128-CBC + HMAC-SHA256）加密保存在 `~/.ftp_transfer_tool/config.json`，不落盘明文密码。
5. **传输控制与历史记录**
   - 支持连接测试、实时进度条、运行日志输出、随时取消传输以及查看历史传输记录。

## 目录结构

```text
ftp-transfer-tool/
├── main.py                  # 程序入口
├── requirements.txt         # Python 依赖
├── build_exe.bat            # Windows 一键打包 .exe 脚本
├── app/
│   ├── config_store.py      # 配置与密码加密存储
│   ├── ftp_client.py        # FTP/FTPS 传输与自动建目录核心
│   └── ui/
│       ├── main_window.py   # 简体中文主界面
│       └── remote_browser.py# 远程目录树浏览弹窗
└── tests/
    └── test_ftp_tool.py     # 自动化单元测试
```

## 运行与打包方式

### 1. 直接运行（Windows / 带桌面环境的 Linux）

```bash
pip install -r requirements.txt
python main.py
```

### 2. 打包为 Windows `.exe`

在 Windows 环境下直接双击运行 `build_exe.bat`，或在命令行执行：

```bat
pip install -r requirements.txt pyinstaller
pyinstaller --noconfirm --onefile --windowed --name "PathDrop-FTP" main.py
```

打包完成后可在 `dist/PathDrop-FTP.exe` 获取独立可执行程序。

### 3. GitHub Actions 自动编译与发布到 Releases

仓库已内置 `.github/workflows/release.yml` 工作流：当推送 `v*` 格式的版本标签（例如 `v1.0.0`）或在 GitHub Actions 页面手动触发时，系统会自动在 Windows 云端环境中运行单元测试、使用 PyInstaller 编译打包 `PathDrop-FTP.exe`，并自动同步发布到项目的 **Releases** 页面。

### 3. 运行单元测试

```bash
python3 -m unittest discover -s tests -v
```

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
