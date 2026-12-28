@echo off
rem  Versanda'yi acar.
rem  Program acilmiyorsa hata yazilarini gormek icin "Versanda.bat /hata" diye
rem  calistirin (Windows tusu + R, sonra: C:\Versanda\Versanda.bat /hata).
rem  Bu dosyada parantezli "if ( ... )" blogu yoktur (bkz. kur.bat).
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" goto :kurulmamis
if /i "%~1"=="/hata" goto :hata
start "" ".venv\Scripts\pythonw.exe" -m oyun_cevirmeni
exit /b 0

:hata
title Versanda - hata ayiklama
echo Program konsol penceresiyle aciliyor. Hata olursa yazilari burada gorunur.
echo.
".venv\Scripts\python.exe" -m oyun_cevirmeni
echo.
echo Program kapandi. Sorun varsa bu penceredeki yazilari ve oyun_cevirmeni.log dosyasini paylasin.
pause
exit /b 0

:kurulmamis
echo Once kur.bat dosyasini calistirin.
pause
exit /b 1
