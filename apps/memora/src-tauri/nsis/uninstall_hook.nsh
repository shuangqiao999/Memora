; Memora 卸载钩子（v0.17.2 修复「卸载数据清理在交互式路径下失效」；
; v0.17.6 补 UpdateMode 守卫，与 Tauri 模板内置守卫对齐）：
;
; 历史问题——$DeleteAppDataCheckboxState 只能由 /DELETEAPPDATA 命令行参数
; 置位（Tauri 模板在 un.onInit 解析），交互式卸载没有任何 UI 能置位它，
; 清理钩子成为死代码：用户正常卸载后，聊天记录库、加密密钥、日志全部
; 静默残留在 %LOCALAPPDATA%\Memora。
;
; 修复——交互式卸载在删除开始前弹窗询问是否删除运行期数据：
; - 选「是」→ 置位 $DeleteAppDataCheckboxState，由自定义钩子（下方）
;   RMDir 删除数据。注意：Tauri 内置清理删的是 BUNDLEID 目录
;   （$LOCALAPPDATA\com.memora.desktop 等），并非应用真实数据目录
;   %LOCALAPPDATA%\Memora——钩子的 RMDir 才是用户数据的唯一有效清理；
; - 选「否」/ 关闭窗口 → 维持原语义：保留数据；
; - 静默（/S）与被动（/PASSIVE）模式不弹窗（无人可答），维持
;   /DELETEAPPDATA 显式指定才清理的原语义。
;
; v0.17.6（R-M1）UpdateMode 守卫——Tauri 模板内置数据删除带双重守卫
; `${If} $DeleteAppDataCheckboxState = 1 ${AndIf} $UpdateMode <> 1`
; （升级时不删数据，见模板 installer.nsi Section Uninstall 尾部）。
; 自定义钩子必须对齐，否则未来引入 updater 或手动传 /UPDATE 时，升级
; 流程（静默卸载旧版）会「弹框问是否删数据，用户选是 → 静默删除全部
; 用户数据」。故：
; - PREUNINSTALL：UpdateMode=1 时跳过询问弹窗（升级场景根本不该问）；
; - POSTUNINSTALL：清理条件追加 ${AndIf} $UpdateMode <> 1。
!macro NSIS_HOOK_PREUNINSTALL
  ${IfNot} ${Silent}
    ${If} $PassiveMode != 1
      ; v0.17.6（R-M1）：升级（/UPDATE 或 updater 调用）时不弹窗——与
      ; 模板内置守卫对齐（$UpdateMode 由 un.onInit 解析置位，钩子执行
      ; 时已可用；普通卸载时为 ""，<> 1 成立、照常询问）
      ${If} $UpdateMode <> 1
        ; /DELETEAPPDATA 已显式置位 → 维持原语义不再询问（否则用户选
        ; 「否」后 POSTUNINSTALL 仍会照删，语义矛盾）
        ${If} $DeleteAppDataCheckboxState != 1
          ; MessageBox 最多 8 个参数：mode + 文本 + /SD + 两对返回检查。
          ; IDCANCEL 不挂检查标签——弹窗关闭时沿下一行 Goto 走保留分支。
          MessageBox MB_YESNO|MB_ICONQUESTION \
            "是否删除 Memora 的运行期数据（聊天记录、设置、密钥、日志）？$\n$\n选择「是」将彻底删除 %LOCALAPPDATA%\Memora，且不可恢复。" \
            /SD IDNO IDYES MemoraHookDeleteData IDNO MemoraHookKeepData
          Goto MemoraHookKeepData
          MemoraHookDeleteData:
            StrCpy $DeleteAppDataCheckboxState 1
          MemoraHookKeepData:
        ${EndIf}
      ${EndIf}
    ${EndIf}
  ${EndIf}
!macroend

!macro NSIS_HOOK_POSTUNINSTALL
  ; v0.17.6（R-M1）：${AndIf} $UpdateMode <> 1 与 Tauri 模板内置数据删除
  ; 守卫一致——升级时绝不删用户数据
  ${If} $DeleteAppDataCheckboxState = 1
  ${AndIf} $UpdateMode <> 1
    ; v0.17.5：删除前先结束 Memora 进程——应用仍在运行时壳持有
    ; launcher.log、后端持有加密数据库与密钥，文件锁会让 RMDir /r
    ; 部分失败、数据静默残留。taskkill 失败（进程不在/权限不足）
    ; 一律容忍；结束后稍候让 OS 释放文件句柄。
    DetailPrint "停止 Memora 进程..."
    nsExec::ExecToLog 'taskkill /F /IM memora-backend.exe'
    nsExec::ExecToLog 'taskkill /F /IM Memora.exe'
    Sleep 800
    DetailPrint "清理 Memora 运行期数据..."
    RMDir /r "$LOCALAPPDATA\Memora"
    DetailPrint "Memora 运行期数据已清理"
  ${EndIf}
!macroend