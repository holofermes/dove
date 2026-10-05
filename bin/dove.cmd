@echo off
rem Windows shells without bash: run dove with the py launcher, else python
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 "%~dp0..\src\dove\__init__.py" %*
  exit /b
)
python "%~dp0..\src\dove\__init__.py" %*
