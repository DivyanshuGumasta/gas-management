; Agni Gas Agency Windows installer
; Per-user install: no administrator rights required.
; App files are installed below %LOCALAPPDATA%.
; Agency database/backups in %APPDATA%\AgniGas are never touched.

Unicode true
!include "MUI2.nsh"
!include "LogicLib.nsh"

; Use the Agni Gas brand icon for setup.exe and the uninstaller.
; Paths are relative to the project root; build_setup.bat invokes NSIS with /NOCD.
!define MUI_ICON "branding\agni.ico"
!define MUI_UNICON "branding\agni.ico"

!define PRODUCT_NAME "Agni Gas Agency"
!define PRODUCT_EXE "AgniGas.exe"
!define PRODUCT_VERSION "0.9.2"
!define PRODUCT_VERSION4 "0.9.2.0"
!define PRODUCT_PUBLISHER "Agni Gas Agency"
!define APP_REG_KEY "Software\Agni Gas Agency"
!define UNINST_REG_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\Agni Gas Agency"
!define WEBVIEW2_GUID "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"

Name "${PRODUCT_NAME} ${PRODUCT_VERSION}"
OutFile "dist_setup\AgniGasSetup.exe"
InstallDir "$LOCALAPPDATA\Programs\Agni Gas Agency"
InstallDirRegKey HKCU "${APP_REG_KEY}" "InstallDir"
RequestExecutionLevel user

SetCompressor /SOLID lzma
SetCompressorDictSize 32
SetDateSave on
ShowInstDetails show
ShowUninstDetails show
BrandingText "Agni Gas Agency Setup"

; Run Agni Gas after setup (user can untick this on the finish page).
!define MUI_FINISHPAGE_RUN "$INSTDIR\${PRODUCT_EXE}"
!define MUI_FINISHPAGE_RUN_TEXT "Launch Agni Gas Agency"
!define MUI_ABORTWARNING

Var WebView2Found

; WebView2's documented Evergreen Runtime registration uses the pv value
; under this client GUID. Check both machine and current-user registrations.
Function DetectWebView2
    StrCpy $WebView2Found "0"

    ; 64-bit machine registration and current-user registration.
    SetRegView 64
    ClearErrors
    ReadRegStr $0 HKLM "SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\${WEBVIEW2_GUID}" "pv"
    ${If} $0 != ""
    ${AndIf} $0 != "0.0.0.0"
        StrCpy $WebView2Found "1"
    ${EndIf}

    ${If} $WebView2Found == "0"
        ClearErrors
        ReadRegStr $0 HKCU "Software\Microsoft\EdgeUpdate\Clients\${WEBVIEW2_GUID}" "pv"
        ${If} $0 != ""
        ${AndIf} $0 != "0.0.0.0"
            StrCpy $WebView2Found "1"
        ${EndIf}
    ${EndIf}

    ; Also check the 32-bit machine registry view for unusual deployments.
    ${If} $WebView2Found == "0"
        SetRegView 32
        ClearErrors
        ReadRegStr $0 HKLM "SOFTWARE\Microsoft\EdgeUpdate\Clients\${WEBVIEW2_GUID}" "pv"
        ${If} $0 != ""
        ${AndIf} $0 != "0.0.0.0"
            StrCpy $WebView2Found "1"
        ${EndIf}
    ${EndIf}

    ${If} $WebView2Found == "0"
        ClearErrors
        ReadRegStr $0 HKCU "Software\Microsoft\EdgeUpdate\Clients\${WEBVIEW2_GUID}" "pv"
        ${If} $0 != ""
        ${AndIf} $0 != "0.0.0.0"
            StrCpy $WebView2Found "1"
        ${EndIf}
    ${EndIf}

    ; Restore the native registry view for this 64-bit application installer.
    SetRegView 64
FunctionEnd

Function .onInit
    SetShellVarContext current
    Call DetectWebView2
FunctionEnd

Function un.onInit
    SetShellVarContext current
    SetRegView 64
FunctionEnd

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_COMPONENTS
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_UNPAGE_FINISH

!insertmacro MUI_LANGUAGE "English"

; This hidden section runs first. If WebView2 is missing, install the official
; Microsoft Evergreen Bootstrapper included in the setup package.
Section "-Ensure Microsoft Edge WebView2 Runtime" SEC_WEBVIEW2
    Call DetectWebView2

    ${If} $WebView2Found == "0"
        DetailPrint "Microsoft Edge WebView2 Runtime was not detected. Installing it..."
        SetOutPath "$PLUGINSDIR"
        File /oname=MicrosoftEdgeWebview2Setup.exe "installer\redist\MicrosoftEdgeWebview2Setup.exe"

        ; Without elevation, Microsoft's bootstrapper performs a per-user install.
        ExecWait '"$PLUGINSDIR\MicrosoftEdgeWebview2Setup.exe" /silent /install' $0

        ${If} $0 != 0
            MessageBox MB_ICONSTOP|MB_OK "The Microsoft Edge WebView2 Runtime installer returned exit code $0.$\r$\nAgni Gas cannot run without WebView2. Setup will stop."
            Abort
        ${EndIf}

        Sleep 1500
        Call DetectWebView2
        ${If} $WebView2Found == "0"
            MessageBox MB_ICONSTOP|MB_OK "WebView2 Runtime could not be detected after installation.$\r$\nPlease install it from Microsoft's WebView2 download page and run this setup again."
            Abort
        ${EndIf}
    ${Else}
        DetailPrint "Microsoft Edge WebView2 Runtime is already installed."
    ${EndIf}
SectionEnd

Section "Agni Gas Agency (required)" SEC_MAIN
    SectionIn RO

    ; Replace only the previous application bundle. This folder contains no
    ; agency database; user data is stored separately under %APPDATA%\AgniGas.
    SetOutPath "$INSTDIR"
    Delete "$INSTDIR\${PRODUCT_EXE}"
    RMDir /r "$INSTDIR\_internal"

    SetOutPath "$INSTDIR"
    File "dist_release\AgniGas\${PRODUCT_EXE}"

    SetOutPath "$INSTDIR\_internal"
    File /r "dist_release\AgniGas\_internal\*.*"

    WriteUninstaller "$INSTDIR\Uninstall.exe"

    ; Per-user installation and uninstall registration.
    WriteRegStr HKCU "${APP_REG_KEY}" "InstallDir" "$INSTDIR"
    WriteRegStr HKCU "${UNINST_REG_KEY}" "DisplayName" "${PRODUCT_NAME}"
    WriteRegStr HKCU "${UNINST_REG_KEY}" "DisplayVersion" "${PRODUCT_VERSION}"
    WriteRegStr HKCU "${UNINST_REG_KEY}" "Publisher" "${PRODUCT_PUBLISHER}"
    WriteRegStr HKCU "${UNINST_REG_KEY}" "InstallLocation" "$INSTDIR"
    WriteRegStr HKCU "${UNINST_REG_KEY}" "DisplayIcon" "$INSTDIR\${PRODUCT_EXE}"
    WriteRegStr HKCU "${UNINST_REG_KEY}" "UninstallString" "$\"$INSTDIR\Uninstall.exe$\""
    WriteRegStr HKCU "${UNINST_REG_KEY}" "QuietUninstallString" "$\"$INSTDIR\Uninstall.exe$\" /S"
    WriteRegDWORD HKCU "${UNINST_REG_KEY}" "NoModify" 1
    WriteRegDWORD HKCU "${UNINST_REG_KEY}" "NoRepair" 1

    ; Start Menu shortcuts are always created for the current Windows user.
    CreateDirectory "$SMPROGRAMS\Agni Gas Agency"
    CreateShortCut "$SMPROGRAMS\Agni Gas Agency\Agni Gas Agency.lnk" "$INSTDIR\${PRODUCT_EXE}" "" "$INSTDIR\${PRODUCT_EXE}" 0
    CreateShortCut "$SMPROGRAMS\Agni Gas Agency\Uninstall Agni Gas Agency.lnk" "$INSTDIR\Uninstall.exe"
SectionEnd

Section /o "Create a desktop shortcut" SEC_DESKTOP
    CreateShortCut "$DESKTOP\Agni Gas Agency.lnk" "$INSTDIR\${PRODUCT_EXE}" "" "$INSTDIR\${PRODUCT_EXE}" 0
SectionEnd

Section "Uninstall"
    SetShellVarContext current
    SetRegView 64

    Delete "$DESKTOP\Agni Gas Agency.lnk"
    Delete "$SMPROGRAMS\Agni Gas Agency\Agni Gas Agency.lnk"
    Delete "$SMPROGRAMS\Agni Gas Agency\Uninstall Agni Gas Agency.lnk"
    RMDir "$SMPROGRAMS\Agni Gas Agency"

    Delete "$INSTDIR\${PRODUCT_EXE}"
    RMDir /r "$INSTDIR\_internal"
    Delete "$INSTDIR\Uninstall.exe"
    RMDir "$INSTDIR"

    DeleteRegKey HKCU "${UNINST_REG_KEY}"
    DeleteRegKey HKCU "${APP_REG_KEY}"

    ; Deliberately do NOT delete %APPDATA%\AgniGas, agni.db, or backups.
    MessageBox MB_ICONINFORMATION|MB_OK "Agni Gas Agency has been uninstalled. Your agency database and backups have been preserved in:$\r$\n$APPDATA\AgniGas"
SectionEnd
