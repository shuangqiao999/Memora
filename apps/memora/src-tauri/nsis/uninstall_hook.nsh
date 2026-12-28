; Memora 卸载钩子（v0.17.2 修复「卸载数据清理在交互式路径下失效」）：
;
; 历史问题——$DeleteAppDataCheckboxState 只能由 /DELETEAPPDATA 命令行参数
; 置位（Tauri 模板在 un.onInit 解析），交互式卸载没有任何 UI 能置位它，
; 清理钩子成为死代码：用户正常卸载后，聊天记录库、加密密钥、日志全部
; 静默残留在 %LOCALAPPDATA%\Memora。
;
; 修复——交互式卸载在删除开始前弹窗询问是否删除运行期数据：
; - 选「是」→ 置位 $DeleteAppDataCheckboxState，自定义钩子（下方）与
;   Tauri 内置清理都会删除数据；
; - 选「否」/ 关闭窗口 → 维持原语义：保留数据；
; - 静默（/S）与被动（/PASSIVE）模式不弹窗（无人可答），维持
;   /DELETEAPPDATA 显式指定才清理的原语义。
!macro NSIS_HOOK_PREUNINSTALL
  ${IfNot} ${Silent}
    ${If} $PassiveMode != 1
      MessageBox MB_YESNO|MB_ICONQUESTION \
        "是否删除 Memora 的运行期数据（聊天记录、设置、密钥、日志）？$\n$\n选择「是」将彻底删除 %LOCALAPPDATA%\Memora，且不可恢复。" \
        /SD IDNO IDYES MemoraHookDeleteData IDNO MemoraHookKeepData IDCANCEL MemoraHookKeepData
      Goto MemoraHookKeepData
      MemoraHookDeleteData:
        StrCpy $DeleteAppDataCheckboxState 1
      MemoraHookKeepData:
    ${EndIf}
  ${EndIf}
!macroend

!macro NSIS_HOOK_POSTUNINSTALL
  ${If} $DeleteAppDataCheckboxState = 1
    DetailPrint "清理 Memora 运行期数据..."
    RMDir /r "$LOCALAPPDATA\Memora"
    DetailPrint "Memora 运行期数据已清理"
  ${EndIf}
!macroend