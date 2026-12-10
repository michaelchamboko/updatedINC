@echo off
setlocal

rem Launch the NexQ Native UI from this folder with the Sidecar bundled in the zip.
rem Python 3.12 with PySide6 is required on the machine (see ui/README.md).
cd /d %~dp0
set "NEXQ_SIDECAR=%~dp0nexq-core.exe"
python -m nexq_ui %*
