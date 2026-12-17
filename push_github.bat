@echo off
chcp 65001 >nul
cd /d "%~dp0"
where git >nul 2>&1 || (echo Git이 없습니다. https://git-scm.com 에서 설치한 뒤 다시 실행하세요. & pause & exit /b 1)
set REPO=https://github.com/junseokShim/agent-group-chat.git
if exist _repo rmdir /s /q _repo
echo [1/3] 저장소 받는 중...
git clone %REPO% _repo || (pause & exit /b 1)
for %%f in (ai_room.py build_exe.bat push_github.bat README.md .gitignore) do copy /y "%%f" _repo\ >nul
cd _repo
git config user.name >nul || git config user.name "junseokShim"
git config user.email >nul || git config user.email "junseokShim@users.noreply.github.com"
echo [2/3] 커밋 중...
git add -A
git commit -m "AI 단톡방: 오류 격리, 회의록 저장, 조기 종료, 작업 카드·검증, 공용 폴더 담당" || echo 바뀐 내용이 없습니다.
echo [3/3] GitHub에 올리는 중... (처음이면 로그인 창이 뜹니다)
git push origin HEAD:main || (cd .. & pause & exit /b 1)
cd ..
rmdir /s /q _repo
echo.
echo 완료: https://github.com/junseokShim/agent-group-chat
pause
