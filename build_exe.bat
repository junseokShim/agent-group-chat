@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [1/2] PyInstaller 설치 중...
python -m pip install -q --upgrade pyinstaller || (echo Python이 없습니다. python.org 에서 설치 후 다시 실행하세요. & pause & exit /b 1)
echo [2/2] ai_room.exe 빌드 중...
python -m PyInstaller --onefile --name ai_room --clean --noconfirm ai_room.py || (pause & exit /b 1)
copy /y dist\ai_room.exe . >nul
rmdir /s /q build dist >nul 2>&1
del /q ai_room.spec >nul 2>&1
echo.
echo 완료: %~dp0ai_room.exe
pause
