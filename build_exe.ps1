# 打包脚本：在本目录用 PowerShell 执行 .\build_exe.ps1
# v2：改用 spec 文件，已包含 pywinauto / comtypes / pywin32 的 collect_all
#     （v1 漏打 pywinauto，导致 UIA 取词在 exe 里完全失效）
python -m PyInstaller --noconfirm --clean HoverTranslator.spec

Write-Host "完成，产物位于 dist\HoverTranslator\HoverTranslator.exe"
