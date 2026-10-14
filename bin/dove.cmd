@echo off
rem Windows shells without bash: run dove with the py launcher, else python, if 3.11 or newer
set "ok=import sys, sqlite3; sqlite3.connect(':memory:').execute('create virtual table t using fts5(x)'); sys.exit(sys.version_info < (3, 11))"
where py >nul 2>nul && py -3 -c "%ok%" >nul 2>nul && (
  py -3 "%~dp0..\src\dove\__init__.py" %*
  exit /b
)
python -c "%ok%" >nul 2>nul && (
  python "%~dp0..\src\dove\__init__.py" %*
  exit /b
)
echo dove: needs Python 3.11 or newer 1>&2
exit /b 1
