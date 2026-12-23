@echo off
rem Build the C2 application
cl /EHsc /I src src/main.cpp /link ws2_32.lib
echo Build complete.
pause