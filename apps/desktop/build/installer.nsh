; vivoo installs per user, without administrator rights, so automatic updates
; can run silently on an unattended club computer.

!macro vivooStopRuntime
  ; Keep the protected-start task from relaunching an old vivoo while files are
  ; replaced. The new version registers the task again on its first start.
  nsExec::ExecToLog 'schtasks.exe /Change /TN "VivooCaptureService" /DISABLE'
  ; FFmpeg, MediaMTX and the capture agent run from the installation folder and
  ; would keep their files locked.
  nsExec::ExecToLog `powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process | Where-Object { $$_.ExecutablePath -like '*\vivoo\resources\runtime\*' } | ForEach-Object { Stop-Process -Id $$_.ProcessId -Force -ErrorAction SilentlyContinue }"`
!macroend

!macro customInit
  !insertmacro vivooStopRuntime
!macroend

!macro customUnInit
  !insertmacro vivooStopRuntime
!macroend

!macro customUnInstall
  nsExec::ExecToLog 'schtasks.exe /Delete /TN "VivooCaptureService" /F'
!macroend
