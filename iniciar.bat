@echo off
title local-music-toolkit
cd /d "%~dp0"

echo Actualizando dependencias...
python -m pip install -q -U -r requirements.txt

echo Iniciando servidor...
start "" /min cmd /c "python server.py"

REM Esperamos un par de segundos a que el servidor levante antes de abrir el navegador
timeout /t 2 /nobreak >nul

start "" http://localhost:5000

echo.
echo El servidor sigue corriendo en segundo plano.
echo Para APAGARLO, cierra la ventana minimizada de "local-music-toolkit"
echo o presiona una tecla aqui y luego cierra esta ventana.
echo.
pause >nul
