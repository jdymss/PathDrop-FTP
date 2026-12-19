@echo off
chcp 65001 >nul
echo 正在检查并安装依赖...
python -m pip install --upgrade pip
python -m pip install -r requirements.txt pyinstaller

echo 正在打包为 Windows 单文件可执行程序...
pyinstaller --noconfirm --onefile --windowed --icon "assets/icon.ico" --add-data "assets;assets" --name "PathDrop-FTP" main.py

echo 打包完成！输出文件位于 dist\PathDrop-FTP.exe
pause
