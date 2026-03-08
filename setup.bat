@echo off
echo ===================================
echo  התקנת כלים - חיפוש דירה
echo ===================================
echo.

echo [1/2] מתקין ספריות Python...
pip install -r requirements.txt
if %errorlevel% neq 0 (
    echo [!] שגיאה בהתקנת ספריות. ודא ש-Python מותקן.
    pause
    exit /b 1
)

echo.
echo [2/2] מתקין דפדפן Chromium...
playwright install chromium
if %errorlevel% neq 0 (
    echo [!] שגיאה בהתקנת Chromium.
    pause
    exit /b 1
)

echo.
echo ===================================
echo  התקנה הושלמה בהצלחה!
echo  עכשיו ערוך את config.json
echo  ואז הרץ run.bat
echo ===================================
pause
