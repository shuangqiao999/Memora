#![cfg_attr(
    all(not(debug_assertions), target_os = "windows"),
    windows_subsystem = "windows"
)]
// Memora 桌面壳（参照 StrategyForge 架构）：
// - 拉起随包的 PyInstaller 后端（sidecar，CREATE_NO_WINDOW，无黑窗）
// - Windows Job Object：壳异常退出时 OS 自动回收后端，杜绝孤儿进程占用 8700
// - 端口健康探测：同版本后端已在运行则复用；旧版本残留自动清理
// - 单实例 + 系统托盘（关闭窗口最小化到托盘，托盘菜单退出）
// - 启动诊断日志：%LOCALAPPDATA%\Memora\logs\launcher.log

use std::process::{Child, Command};
use std::sync::Mutex;
use std::time::Duration;
use tauri::Manager;

static BACKEND_CHILD: Mutex<Option<Child>> = Mutex::new(None);

#[cfg(target_os = "windows")]
static BACKEND_JOB: Mutex<Option<isize>> = Mutex::new(None);

const BACKEND_ADDR: &str = "127.0.0.1:8700";
const HEALTH_PATH: &str = "/api/v1/health";
const BACKEND_IMAGE: &str = "memora-backend.exe";

// ── 启动器诊断日志（release 无控制台，eprintln 无处可去，一律落盘）──
fn launcher_log(line: &str) {
    eprintln!("[Memora] {}", line);
    let local = match std::env::var("LOCALAPPDATA") {
        Ok(v) if !v.is_empty() => v,
        _ => return,
    };
    let dir = std::path::PathBuf::from(local)
        .join("Memora")
        .join("logs");
    if std::fs::create_dir_all(&dir).is_err() {
        return;
    }
    use std::io::Write;
    let path = dir.join("launcher.log");
    // v0.17.5：简单轮转——超过 1MB 改名 launcher.log.1（覆盖旧备份）后
    // 重开新文件。此前只追加不封顶，长期使用可涨到数 MB 妨碍排查。
    // 改名失败（被其他实例占用等）容忍，继续追加。
    if let Ok(meta) = std::fs::metadata(&path) {
        if meta.len() > 1024 * 1024 {
            let _ = std::fs::rename(&path, dir.join("launcher.log.1"));
        }
    }
    if let Ok(mut f) = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&path)
    {
        let _ = writeln!(f, "[{}] {}", utc_stamp(), line);
    }
}

/// 托盘气泡通知（v0.17.5：启动期关键异常的用户可见化——此前只写
/// launcher.log，release 无控制台，用户无从知晓）。通知失败静默容忍。
fn notify_user(app: &tauri::AppHandle, body: &str) {
    use tauri_plugin_notification::NotificationExt;
    let _ = app
        .notification()
        .builder()
        .title("Memora · 记忆伴侣")
        .body(body)
        .show();
}

fn utc_stamp() -> String {
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0);
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let (y, m, d) = civil_from_days(days);
    format!(
        "{:04}-{:02}-{:02} {:02}:{:02}:{:02}Z",
        y, m, d, rem / 3600, (rem % 3600) / 60, rem % 60
    )
}

/// Howard Hinnant 的 civil_from_days 算法：天数 → (年, 月, 日)，UTC。
fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if m <= 2 { y + 1 } else { y }, m, d)
}

// ── 端口健康探测：8700 已有健康的 Memora 后端？──
struct HealthInfo {
    app: String,
    version: String,
    /// v0.17.6（H-1a）：后端所在 Windows 终端会话 ID；旧版后端无此字段
    /// 为 None（视为未知，向后兼容放行复用）
    session_id: Option<u32>,
}

fn probe_backend_health() -> Option<HealthInfo> {
    use std::io::{Read, Write};
    use std::net::TcpStream;

    let Ok(ip) = BACKEND_ADDR.parse::<std::net::SocketAddr>() else {
        return None;
    };
    let mut stream = TcpStream::connect_timeout(&ip, Duration::from_millis(400)).ok()?;
    let _ = stream.set_read_timeout(Some(Duration::from_millis(1000)));
    let req = format!(
        "GET {} HTTP/1.1\r\nHost: {}\r\nConnection: close\r\n\r\n",
        HEALTH_PATH, BACKEND_ADDR
    );
    if stream.write_all(req.as_bytes()).and_then(|_| stream.flush()).is_err() {
        return None;
    }
    // 响应可能分多个 TCP 片段到达（chunked 编码下头部与 body 常分离），
    // 单次 read 可能只拿到头部导致 JSON 解析失败——循环读到连接关闭/超时为止
    let mut buf: Vec<u8> = Vec::new();
    let mut tmp = [0u8; 4096];
    loop {
        match stream.read(&mut tmp) {
            Ok(0) => break,
            Ok(n) => {
                buf.extend_from_slice(&tmp[..n]);
                if buf.len() > 65_536 {
                    break;
                }
            }
            Err(_) => break, // 含读超时（对端不关闭连接时兜底）
        }
    }
    if buf.is_empty() {
        return None;
    }
    let resp = String::from_utf8_lossy(&buf).into_owned();
    if !resp.starts_with("HTTP/1.1 200") && !resp.starts_with("HTTP/1.0 200") {
        return None;
    }
    let body = resp.split_once("\r\n\r\n").map(|(_, b)| b).unwrap_or("");
    // 最小 JSON 字符串字段提取（避免为探测引入 serde_json）
    let get_str = |key: &str| -> Option<String> {
        let pat = format!("\"{}\":", key);
        let idx = body.find(&pat)?;
        let rest = body[idx + pat.len()..].trim_start();
        let rest = rest.strip_prefix('"')?;
        let end = rest.find('"')?;
        Some(rest[..end].to_string())
    };
    // v0.17.6（H-1a）：数值字段提取（session_id 为整数或 null）
    let get_num = |key: &str| -> Option<u32> {
        let pat = format!("\"{}\":", key);
        let idx = body.find(&pat)?;
        let rest = body[idx + pat.len()..].trim_start();
        let end = rest
            .find(|c: char| !c.is_ascii_digit())
            .unwrap_or(rest.len());
        if end == 0 {
            return None;
        }
        rest[..end].parse().ok()
    };
    Some(HealthInfo {
        app: get_str("app").unwrap_or_default(),
        version: get_str("version").unwrap_or_default(),
        session_id: get_num("session_id"),
    })
}

/// v0.17.6（R-L11）：版本不符时清理旧后端进程——按 PID 精确清理。
///
/// 旧实现 `taskkill /F /IM 映像名` 一把全杀：会把其他会话/其他安装位置
/// 的后端（便携版副本、其他 Windows 会话里手动启动的）一并杀掉。H-1a
/// 会话校验已挡跨会话复用，但版本不符清理路径仍会误杀他会话后端。
/// 现改为 netstat 定位 8700 监听 PID 逐个杀；找不到 PID（netstat 不可用/
/// 无监听，理论上探测成功后不应发生）回退按映像名杀（维持旧行为兜底）。
fn kill_stale_backend() -> bool {
    #[cfg(target_os = "windows")]
    {
        let pids = listeners_on_backend_port();
        if !pids.is_empty() {
            let mut all_ok = true;
            for pid in pids {
                let mut cmd = Command::new("taskkill");
                cmd.args(["/PID", &pid.to_string(), "/F"]);
                apply_no_window(&mut cmd);
                match cmd.output() {
                    Ok(out) if out.status.success() => {}
                    _ => {
                        all_ok = false;
                        launcher_log(&format!(
                            "警告: 结束 8700 监听进程 (PID {}) 失败（权限不足?）", pid));
                    }
                }
            }
            return all_ok;
        }
        launcher_log("警告: netstat 未找到 8700 监听进程，回退按映像名清理");
    }
    let mut cmd = Command::new("taskkill");
    cmd.args(["/IM", BACKEND_IMAGE, "/F"]);
    apply_no_window(&mut cmd);
    match cmd.output() {
        Ok(out) => out.status.success(),
        Err(_) => false,
    }
}

/// v0.17.6（R-L11）：定位监听 8700 端口的进程 PID（netstat -ano）。
///
/// 可能多行（IPv4/IPv6 双栈、SO_REUSE），去重后全部返回。CREATE_NO_WINDOW
/// 防闪黑色控制台；netstat 输出可能是系统 ANSI 代码页（中文 Windows 为
/// GBK），但 PID 列为纯 ASCII，lossy 解码不影响提取。
#[cfg(target_os = "windows")]
fn listeners_on_backend_port() -> Vec<u32> {
    let mut cmd = Command::new("netstat");
    cmd.args(["-ano", "-p", "TCP"]);
    apply_no_window(&mut cmd);
    let Ok(out) = cmd.output() else {
        return Vec::new();
    };
    let text = String::from_utf8_lossy(&out.stdout).into_owned();
    let mut pids: Vec<u32> = Vec::new();
    for line in text.lines() {
        // 列结构：Proto LocalAddr ForeignAddr State PID。只看 TCP LISTENING
        // 行，且本地地址列以 :8700 结尾（冒号锚定，避免误配 :18700 等）
        let cols: Vec<&str> = line.split_whitespace().collect();
        if cols.len() < 5 || cols[0] != "TCP" || cols[3] != "LISTENING" {
            continue;
        }
        if !cols[1].ends_with(":8700") {
            continue;
        }
        if let Ok(pid) = cols[4].parse::<u32>() {
            if !pids.contains(&pid) {
                pids.push(pid);
            }
        }
    }
    pids
}

#[cfg(target_os = "windows")]
fn apply_no_window(cmd: &mut Command) {
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    cmd.creation_flags(CREATE_NO_WINDOW);
}

#[cfg(not(target_os = "windows"))]
fn apply_no_window(_cmd: &mut Command) {}

/// v0.17.6（H-1a）：当前进程的 Windows 终端会话 ID。
/// 快速用户切换/RDP 多登录时，回环端口 8700 是机器级共享的，而单实例
/// 插件的互斥体（Local\ 命名空间）与 FindWindow 都只在本会话内可见——
/// 各会话都自认「唯一实例」。若 B 会话的壳复用 A 会话的健康后端，
/// A 的后端会把 A 的 token 注入给 B 的前端，B 即获得 A 全部数据的
/// 读写能力（跨用户隐私串扰）。launch_backend 据此拒绝跨会话复用。
#[cfg(target_os = "windows")]
fn current_session_id() -> Option<u32> {
    #[link(name = "kernel32")]
    extern "system" {
        fn ProcessIdToSessionId(dwProcessId: u32, pSessionId: *mut u32) -> i32;
        fn GetCurrentProcessId() -> u32;
    }
    unsafe {
        let mut sid: u32 = 0;
        if ProcessIdToSessionId(GetCurrentProcessId(), &mut sid) != 0 {
            Some(sid)
        } else {
            None
        }
    }
}

#[cfg(not(target_os = "windows"))]
fn current_session_id() -> Option<u32> {
    None
}

// ── Windows Job Object FFI（零外部依赖）：KILL_ON_JOB_CLOSE ──
// 句柄常驻 static；壳进程以任何方式退出时句柄关闭，OS 自动回收
// job 内全部进程（后端及其子进程），杜绝孤儿后端占用 8700 端口。
#[cfg(target_os = "windows")]
mod job_object {
    #![allow(dead_code)]
    use std::mem;

    const JOBOBJECT_EXTENDED_LIMIT_INFORMATION: u32 = 9;
    const JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: u32 = 0x0000_2000;
    const PROCESS_SET_QUOTA: u32 = 0x0100;
    const PROCESS_TERMINATE: u32 = 0x0001;

    #[repr(C)]
    #[derive(Default)]
    struct BasicLimitInformation {
        per_process_user_time_limit: i64,
        per_job_user_time_limit: i64,
        limit_flags: u32,
        minimum_working_set_size: usize,
        maximum_working_set_size: usize,
        active_process_limit: u32,
        affinity: usize,
        priority_class: i32,
        scheduling_class: u32,
    }

    #[repr(C)]
    #[derive(Default)]
    struct IoCounters {
        read_operation_count: u64,
        write_operation_count: u64,
        other_operation_count: u64,
        read_transfer_count: u64,
        write_transfer_count: u64,
        other_transfer_count: u64,
    }

    #[repr(C)]
    #[derive(Default)]
    struct ExtendedLimitInformation {
        basic_limit_information: BasicLimitInformation,
        io_info: IoCounters,
        process_memory_limit: usize,
        job_memory_limit: usize,
        peak_process_memory_used: usize,
        peak_job_memory_used: usize,
    }

    #[link(name = "Kernel32")]
    extern "system" {
        fn CreateJobObjectW(
            job_attributes: *const std::ffi::c_void,
            name: *const u16,
        ) -> isize;
        fn SetInformationJobObject(
            job: isize,
            job_object_information_class: u32,
            job_information: *const std::ffi::c_void,
            job_information_length: u32,
        ) -> i32;
        fn AssignProcessToJobObject(job: isize, process: isize) -> i32;
        fn OpenProcess(desired_access: u32, inherit_handle: i32, process_id: u32) -> isize;
        fn CloseHandle(handle: isize) -> i32;
    }

    pub fn create_kill_on_close_job() -> Option<isize> {
        unsafe {
            let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if job == 0 {
                return None;
            }
            let mut info = ExtendedLimitInformation::default();
            info.basic_limit_information.limit_flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let ok = SetInformationJobObject(
                job,
                JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
                &info as *const ExtendedLimitInformation as *const std::ffi::c_void,
                mem::size_of::<ExtendedLimitInformation>() as u32,
            );
            if ok == 0 {
                CloseHandle(job);
                return None;
            }
            Some(job)
        }
    }

    pub fn assign_pid(job: isize, pid: u32) -> bool {
        unsafe {
            let proc = OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, 0, pid);
            if proc == 0 {
                return false;
            }
            let ok = AssignProcessToJobObject(job, proc) != 0;
            CloseHandle(proc);
            ok
        }
    }
}

#[cfg(target_os = "windows")]
fn attach_child_to_job(child: &Child) {
    let job = {
        let mut guard = BACKEND_JOB.lock().unwrap_or_else(|e| e.into_inner());
        if guard.is_none() {
            *guard = job_object::create_kill_on_close_job();
        }
        *guard
    };
    match job {
        Some(j) => {
            if job_object::assign_pid(j, child.id()) {
                launcher_log(&format!(
                    "后端进程 (PID {}) 已绑定 Job Object：本程序异常退出时 OS 将自动回收",
                    child.id()
                ));
            } else {
                launcher_log(&format!(
                    "警告: 后端进程 (PID {}) 绑定 Job Object 失败",
                    child.id()
                ));
            }
        }
        None => launcher_log("警告: Job Object 不可用，异常退出后无法自动回收孤儿子进程"),
    }
}

#[cfg(not(target_os = "windows"))]
fn attach_child_to_job(_child: &Child) {}

fn launch_backend(app: &tauri::AppHandle) {
    let exe_dir = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|p| p.to_path_buf()))
        .unwrap_or_default();

    let backend_paths = [
        exe_dir.join("memora-backend").join(BACKEND_IMAGE),
        exe_dir.join(BACKEND_IMAGE),
    ];

    // 8700 已有健康后端 → 同版本复用；旧版本残留尽力清理后重启
    if let Some(h) = probe_backend_health() {
        if h.app == "Memora" {
            // v0.17.6（H-1a）：跨会话拒绝复用——端口是机器级共享的，
            // 复用别会话的后端等于把对方的数据（含 token 注入）交给本会话。
            // 任一侧会话 ID 未知（旧版后端/非 Windows）时放行，向后兼容。
            if let (Some(theirs), Some(mine)) = (h.session_id, current_session_id()) {
                if theirs != mine {
                    launcher_log(&format!(
                        "端口 8700 的健康后端属于另一 Windows 会话（会话 {} ≠ 本会话 {}），拒绝复用",
                        theirs, mine
                    ));
                    notify_user(app, &format!(
                        "Memora 正在另一个 Windows 会话中运行（会话 {}）。快速用户切换/远程桌面\
                         场景下各会话数据相互隔离，本会话无法启动；请切回原会话使用，\
                         或注销/结束另一会话中的 Memora 后重试。",
                        theirs
                    ));
                    std::process::exit(0);
                }
            }
            let expected = env!("CARGO_PKG_VERSION");
            if h.version == expected {
                launcher_log(&format!(
                    "端口 8700 已有同版本 (v{}) 健康后端在听，复用并跳过启动",
                    h.version
                ));
                return;
            }
            launcher_log(&format!(
                "警告: 端口 8700 被旧版本 Memora 后端占用 (v{}，当前 v{})，尝试清理",
                h.version, expected
            ));
            if kill_stale_backend() {
                launcher_log("旧后端进程已清理");
                std::thread::sleep(Duration::from_millis(800));
            } else {
                launcher_log("警告: 旧后端进程清理失败（可能被占用或权限不足）");
                // v0.17.5：清理失败时旧后端继续占用 8700，新壳导航将落在
                // 旧版页面——且守护探测不到异常（端口健康检查依旧通过），
                // 全程静默。明确告知用户本次仍在用旧版本。
                notify_user(app, &format!(
                    "旧版本 Memora 后端（v{}）仍在运行且无法结束，本次将继续使用旧版本；\
                     请重启电脑或手动结束 memora-backend 进程后重试",
                    h.version
                ));
            }
        } else {
            launcher_log(&format!(
                "警告: 端口 8700 被非 Memora 服务占用 (app={})，仍尝试启动后端",
                h.app
            ));
            // v0.17.5：非 Memora 服务占用端口 → 后端必然绑定失败进入崩溃
            // 循环，而守护通知只说「反复出错」，用户无从理解真因。直接
            // 告知端口冲突（仍尝试启动：占用方可能随即退出）。
            notify_user(app, &format!(
                "端口 8700 被其他程序占用（{}），Memora 后端可能无法启动；\
                 请关闭占用程序后重启 Memora",
                h.app
            ));
        }
    }

    let mut child_opt: Option<Child> = None;
    for path in &backend_paths {
        if path.exists() {
            let mut cmd = Command::new(path);
            // 桌面模式：后端不再打开浏览器、不打印控制台横幅
            cmd.env("MEMORA_DESKTOP", "1");
            // 固定后端工作目录，避免 cwd 漂移（数据目录固定为 %LOCALAPPDATA%\Memora）
            if let Some(backend_dir) = path.parent() {
                cmd.current_dir(backend_dir);
            }
            apply_no_window(&mut cmd);
            match cmd.spawn() {
                Ok(child) => {
                    launcher_log(&format!(
                        "后端启动成功: {} (PID {})",
                        path.display(),
                        child.id()
                    ));
                    attach_child_to_job(&child);
                    child_opt = Some(child);
                }
                Err(e) => {
                    launcher_log(&format!(
                        "后端启动失败: {} (路径: {})",
                        e,
                        path.display()
                    ));
                }
            }
            break;
        }
    }
    if child_opt.is_none() {
        launcher_log("后端 exe 未找到，已尝试以下路径:");
        for path in &backend_paths {
            launcher_log(&format!("  - {}", path.display()));
        }
    }
    // v0.17.6（R-L13）：锁毒化处理与 attach_child_to_job / restart_backend
    // 统一——毒化也继续写回子进程句柄。此前 `if let Ok` 毒化时静默丢弃
    // child：退出时 kill_backend 杀不到它，只能靠 Job Object 兜底回收。
    let mut guard = BACKEND_CHILD.lock().unwrap_or_else(|e| e.into_inner());
    *guard = child_opt;
}

fn kill_backend() {
    // v0.17.6（R-L13）：同上统一——互斥锁只保护本进程自有状态，毒化不
    // 代表数据损坏，继续操作；此前 `if let Ok` 毒化时 kill_backend 静默
    // 变成 no-op，后端只能等 Job Object 兜底。
    let mut guard = BACKEND_CHILD.lock().unwrap_or_else(|e| e.into_inner());
    if let Some(ref mut child) = *guard {
        let _ = child.kill();
        let _ = child.wait();
    }
    *guard = None;
}

/// v0.8.1：后端就绪后把主窗口导航到后端承载的页面（携带 token 注入）。
///
/// 为什么必须导航：生产构建 Tauri 加载 frontendDist 内嵌资产
/// （tauri.localhost 协议），不经过后端 "/" 路由的 index.html token 注入，
/// 前端永远拿不到 window.__MEMORA_TOKEN__，桌面版所有 /api/v1/* 请求
/// 都会 401「未授权的本地请求」（v0.8.0 回归，v0.8.1 修复）。
/// 后端 "/" 路由返回注入 token 的 index.html，静态资源同源服务；
/// 导航后前端与 API 完全同源（不再依赖 CORS）。8700 端口若为复用的
/// 既有后端（非本壳启动），导航同样能从其注入拿到正确 token。
#[cfg(not(debug_assertions))]
fn spawn_backend_page_navigator(handle: tauri::AppHandle) {
    std::thread::spawn(move || {
        // 轮询最多约 60s（PyInstaller 后端冷启动典型 1~4s；复用路径首轮即中）
        for attempt in 0..120u32 {
            std::thread::sleep(Duration::from_millis(500));
            let Some(h) = probe_backend_health() else { continue };
            if h.app != "Memora" {
                continue; // 端口被非 Memora 服务占用：不导航，保持内嵌页
            }
            let Some(window) = handle.get_webview_window("main") else {
                launcher_log("警告: 未找到主窗口，跳过导航到后端页面");
                return;
            };
            match format!("http://{}/", BACKEND_ADDR).parse::<tauri::Url>() {
                Ok(url) => match window.navigate(url) {
                    Ok(()) => launcher_log(&format!(
                        "主窗口已导航到后端承载页面（含 token 注入）: http://{}/（第 {} 次探测）",
                        BACKEND_ADDR, attempt + 1)),
                    Err(e) => launcher_log(&format!(
                        "警告: 导航到后端页面失败（继续使用内嵌页，API 将返回 401）: {}", e)),
                },
                Err(e) => launcher_log(&format!("警告: 后端 URL 解析失败: {}", e)),
            }
            return;
        }
        launcher_log("警告: 60s 内后端未就绪，停留在内嵌页面（API 可能返回 401）");
        // v0.17.2（L6）：60s 超时弹一次托盘通知——此前完全静默（只写
        // launcher.log），用户面对一个 API 全部 401 的界面无从知晓原因。
        use tauri_plugin_notification::NotificationExt;
        let _ = handle
            .notification()
            .builder()
            .title("Memora · 记忆伴侣")
            .body("后端服务未能就绪，部分功能可能不可用，请尝试重启应用")
            .show();
    });
}

/// v0.9.0：后端守护（watchdog）。
///
/// 周期健康探测：连续失败达到阈值 → 判定后端异常（崩溃或挂起）。
/// 子进程已退出则直接重启；仍存活视为挂起，先强杀再重启（释放 8700）。
/// 重启后轮询健康恢复，成功即把主窗口重新导航到后端页面（重新注入
/// token）。连续重启不设上限会陷入崩溃风暴，故设最大连续重启次数，
/// 其间需有一段「持续健康」时间才会重置计数；超限后停止重试并落日志。
///
/// 仅 release 生效：开发构建走 vite devUrl 且后端常为手动启动的
/// uvicorn，不应被壳接管重启。
#[cfg(not(debug_assertions))]
const WATCHDOG_INTERVAL: Duration = Duration::from_secs(15);
#[cfg(not(debug_assertions))]
const WATCHDOG_FAIL_THRESHOLD: u32 = 3;
#[cfg(not(debug_assertions))]
const WATCHDOG_MAX_RESTARTS: u32 = 5;
#[cfg(not(debug_assertions))]
const WATCHDOG_HEALTHY_RESET: Duration = Duration::from_secs(120);

/// 把主窗口导航到后端承载页面（含 token 注入）；成功返回 true。
#[cfg(not(debug_assertions))]
fn navigate_to_backend(handle: &tauri::AppHandle) -> bool {
    let Some(window) = handle.get_webview_window("main") else {
        launcher_log("警告: 未找到主窗口，跳过导航");
        return false;
    };
    match format!("http://{}/", BACKEND_ADDR).parse::<tauri::Url>() {
        Ok(url) => match window.navigate(url) {
            Ok(()) => {
                launcher_log("主窗口已重新导航到后端承载页面");
                true
            }
            Err(e) => {
                launcher_log(&format!("警告: 导航到后端页面失败: {}", e));
                false
            }
        },
        Err(e) => {
            launcher_log(&format!("警告: 后端 URL 解析失败: {}", e));
            false
        }
    }
}

/// 把耳语窗口重新导航到后端承载的 /whisper 页（携带新 token 注入）。
///
/// v0.17.6（R-M2）：后端每次启动生成新 token，守护重启后若不重导航耳语
/// 窗口，旧页面保留旧 token——聊天流与 /whisper/done 全 401 且无自愈路径
/// （× 按钮只隐藏、Ctrl+Alt+M 只切换显隐，全代码无 destroy 分支）。
/// 窗口不存在（用户从未打开过耳语）则跳过，不代为创建。
#[cfg(not(debug_assertions))]
fn navigate_whisper_to_backend(handle: &tauri::AppHandle) {
    let Some(window) = handle.get_webview_window("whisper") else {
        return;
    };
    match format!("http://{}/whisper", BACKEND_ADDR).parse::<tauri::Url>() {
        Ok(url) => match window.navigate(url) {
            Ok(()) => launcher_log("耳语: 窗口已重新导航到后端页面（新 token）"),
            Err(e) => launcher_log(&format!("警告: 耳语窗口重新导航失败: {}", e)),
        },
        Err(e) => launcher_log(&format!("警告: 耳语 URL 解析失败: {}", e)),
    }
}

/// GET 请求后端路径，返回响应 body（仅 200；同 probe_backend_health 的
/// 裸 TCP 实现，避免为轮询引入 HTTP 客户端依赖）。
#[cfg(not(debug_assertions))]
fn http_get_body(path: &str) -> Option<String> {
    use std::io::{Read, Write};
    use std::net::TcpStream;

    let Ok(ip) = BACKEND_ADDR.parse::<std::net::SocketAddr>() else {
        return None;
    };
    let mut stream =
        TcpStream::connect_timeout(&ip, Duration::from_millis(400)).ok()?;
    let _ = stream.set_read_timeout(Some(Duration::from_millis(2000)));
    let req = format!(
        "GET {} HTTP/1.1\r\nHost: {}\r\nConnection: close\r\n\r\n",
        path, BACKEND_ADDR
    );
    if stream.write_all(req.as_bytes()).and_then(|_| stream.flush()).is_err() {
        return None;
    }
    let mut buf: Vec<u8> = Vec::new();
    let mut tmp = [0u8; 4096];
    loop {
        match stream.read(&mut tmp) {
            Ok(0) => break,
            Ok(n) => {
                buf.extend_from_slice(&tmp[..n]);
                if buf.len() > 65_536 {
                    break;
                }
            }
            Err(_) => break,
        }
    }
    let resp = String::from_utf8_lossy(&buf).into_owned();
    if !resp.starts_with("HTTP/1.1 200") && !resp.starts_with("HTTP/1.0 200") {
        return None;
    }
    Some(resp.split_once("\r\n\r\n").map(|(_, b)| b.to_string()).unwrap_or_default())
}

/// 从 JSON body 提取字符串字段值（最小实现，同 probe_backend_health 手法）。
#[cfg(not(debug_assertions))]
fn extract_json_str(body: &str, key: &str) -> String {
    let pat = format!("\"{}\":", key);
    let Some(idx) = body.find(&pat) else { return String::new() };
    let rest = body[idx + pat.len()..].trim_start();
    let Some(rest) = rest.strip_prefix('"') else { return String::new() };
    let Some(end) = rest.find('"') else { return String::new() };
    rest[..end].to_string()
}

/// v0.11.0：主动关心托盘通知。
///
/// 每 30 秒轮询后端 /api/v1/proactive/last（只含时间戳、鉴权豁免）；
/// 时间戳变化 → 系统托盘气泡通知「小忆给你发了条消息」。启动后首次
/// 读到的旧时间戳只作基线不弹通知（避免每次启动为历史消息弹一遍）。
/// 仅 release 生效（开发构建无导航/守护需求，同理跳过）。
#[cfg(not(debug_assertions))]
fn spawn_proactive_notifier(handle: tauri::AppHandle) {
    use tauri_plugin_notification::NotificationExt;

    std::thread::spawn(move || {
        let mut last = String::new();
        loop {
            std::thread::sleep(Duration::from_secs(30));
            let Some(body) = http_get_body("/api/v1/proactive/last") else {
                continue;
            };
            let cur = extract_json_str(&body, "last_at");
            if cur.is_empty() || cur == last {
                continue;
            }
            let baseline = last.is_empty();
            last = cur;
            if baseline {
                launcher_log("主动关心通知基线已建立（不弹历史消息）");
                continue;
            }
            launcher_log("检测到新的主动关心消息，弹托盘通知");
            let _ = handle
                .notification()
                .builder()
                .title("Memora · 记忆伴侣")
                .body("小忆给你发了一条主动关心消息，点开窗口看看吧")
                .show();
        }
    });
}

/// v0.17.0：桌面宠物窗口轮询。
///
/// 每 5 秒轮询后端 /api/v1/pet/state（只含一个布尔开关、鉴权豁免）：
/// 开启且窗口不存在 → 在主显示器右下角创建透明无边框置顶小动物窗口；
/// 关闭且窗口存在 → 销毁。宠物页自身（pet.html）纯前端动画，拖动走
/// Tauri startDragging（capabilities/pet.json 仅放行该权限）。
/// 仅 release 生效（同主动关心通知：开发构建无后端承载页需求，
/// 同理跳过；dev 可在浏览器直接打开 /pet.html 预览动画）。
#[cfg(not(debug_assertions))]
fn spawn_pet_watcher(handle: tauri::AppHandle) {
    std::thread::spawn(move || {
        let mut shown = false;
        loop {
            std::thread::sleep(Duration::from_secs(5));
            let Some(body) = http_get_body("/api/v1/pet/state") else {
                continue;
            };
            // FastAPI JSONRenderer 默认无空格分隔符；两种写法都认
            let enabled = body.contains("\"enabled\":true")
                || body.contains("\"enabled\": true");
            // v0.17.2（L5/L7）：窗口实际存在性对账——宠物窗被外部销毁
            // （Alt+F4 关闭、创建瞬时失败等）时视为未显示，让下方分支
            // 重建。否则 shown 恒为 true，宠物直到用户把开关关了再开
            // 才恢复；创建瞬时失败也由此自动重试。
            if enabled && handle.get_webview_window("pet").is_none() {
                shown = false;
            }
            if enabled == shown {
                continue;
            }
            shown = enabled;
            if enabled {
                spawn_pet_window(&handle);
                launcher_log("桌面宠物: 开关已开启，宠物窗口就绪");
            } else if let Some(w) = handle.get_webview_window("pet") {
                // destroy 而非 close：全局 CloseRequested 拦截会把
                // 关闭改挂成隐藏，宠物需要彻底销毁
                let _ = w.destroy();
                launcher_log("桌面宠物: 开关已关闭，宠物窗口已销毁");
            }
        }
    });
}

/// 创建宠物窗口：主显示器右下角（底部留 80px 避开任务栏）、
/// 170×210、透明无边框置顶、不抢任务栏与焦点、禁止调整/最大化。
#[cfg(not(debug_assertions))]
fn spawn_pet_window(handle: &tauri::AppHandle) {
    use tauri::{WebviewUrl, WebviewWindowBuilder};

    if handle.get_webview_window("pet").is_some() {
        return;
    }
    // 主显示器逻辑尺寸 → 右下角定位（物理像素 ÷ 缩放因子；
    // 190 = 窗宽 170 + 右留白 20，290 = 窗高 210 + 底部留白 80 避开任务栏）
    let pos = handle.primary_monitor().ok().flatten().map(|m| {
        let s = m.size();
        let f = m.scale_factor().max(0.1);
        (
            (s.width as f64 / f - 190.0).max(0.0),
            (s.height as f64 / f - 290.0).max(0.0),
        )
    });
    let mut builder = WebviewWindowBuilder::new(
        handle,
        "pet",
        WebviewUrl::App("pet.html".into()),
    )
    .title("Memora 宠物")
    .inner_size(170.0, 210.0)
    .decorations(false)
    .transparent(true)
    .always_on_top(true)
    .skip_taskbar(true)
    .resizable(false)
    .shadow(false)
    .focused(false);
    if let Some((x, y)) = pos {
        builder = builder.position(x, y);
    }
    match builder.build() {
        Ok(w) => {
            // 禁最大化：WebView2 拖拽区双击会触发最大化，宠物窗
            // 永远不该被拉满屏幕（resizable(false) 之外的双保险）
            let _ = w.set_maximizable(false);
        }
        Err(e) => launcher_log(&format!("桌面宠物: 窗口创建失败: {}", e)),
    }
}

// ── v0.17.0：全局快捷键耳语 ─────────────────────────────────
// Ctrl+Alt+M（CommandOrControl 跨平台写法）唤起/隐藏速记小窗。
// 窗口由后端承载（GET /whisper 注入 token，与 API 同源）：页面
// 复用聊天流把消息发给最近活跃的桌面会话；发送成功后 POST
// /whisper/done 打点，轮询线程读到 sent_at > 0 即隐藏窗口。
// 快捷键注册/注销跟随设置 whisper_enabled（轮询线程处理）。
// 仅 release 生效（同其他壳级轮询；窗口操作与快捷键均在 Rust 侧，
// 页面无需 Tauri IPC）。

const WHISPER_SHORTCUT: &str = "CommandOrControl+Alt+M";

/// 耳语窗口切换（快捷键回调）：已存在 → 显隐互换；不存在 → 后端
/// 就绪时创建（加载后端承载的 /whisper 页），未就绪弹托盘提示稍后重试。
/// 关闭按钮（×）由全局 CloseRequested 拦截转为隐藏，窗口不退出。
#[cfg(not(debug_assertions))]
fn toggle_whisper_window(handle: &tauri::AppHandle) {
    use tauri::{WebviewUrl, WebviewWindowBuilder};

    if let Some(w) = handle.get_webview_window("whisper") {
        if w.is_visible().unwrap_or(false) {
            let _ = w.hide();
        } else {
            let _ = w.show();
            let _ = w.set_focus();
        }
        return;
    }
    if probe_backend_health().map(|h| h.app == "Memora").unwrap_or(false) {
        let Ok(url) = format!("http://{}/whisper", BACKEND_ADDR)
            .parse::<tauri::Url>() else { return };
        match WebviewWindowBuilder::new(
            handle, "whisper", WebviewUrl::External(url),
        )
        .title("Memora 耳语")
        .inner_size(460.0, 380.0)
        .center()
        .resizable(false)
        .build()
        {
            Ok(_) => launcher_log("耳语: 窗口已创建（再按快捷键或点 × 隐藏）"),
            Err(e) => launcher_log(&format!("耳语: 窗口创建失败: {}", e)),
        }
    } else {
        launcher_log("耳语: 后端未就绪，本次不创建耳语窗口");
        use tauri_plugin_notification::NotificationExt;
        let _ = handle
            .notification()
            .builder()
            .title("Memora · 记忆伴侣")
            .body("后端正在启动，请稍候几秒再按耳语快捷键")
            .show();
    }
}

/// 快捷键事件回调：只响应按下（Released 忽略）。
#[cfg(not(debug_assertions))]
fn whisper_handler(
    app: &tauri::AppHandle,
    _shortcut: &tauri_plugin_global_shortcut::Shortcut,
    event: tauri_plugin_global_shortcut::ShortcutEvent,
) {
    use tauri_plugin_global_shortcut::ShortcutState;
    if event.state() == ShortcutState::Pressed {
        toggle_whisper_window(app);
    }
}

/// 从 JSON body 提取数值字段（最小实现，同 extract_json_str 手法；
/// 仅耳语 watcher 使用——sent_at 为浮点时间戳）。
#[cfg(not(debug_assertions))]
fn extract_json_f64(body: &str, key: &str) -> Option<f64> {
    let pat = format!("\"{}\":", key);
    let idx = body.find(&pat)?;
    let rest = body[idx + pat.len()..].trim_start();
    let end = rest.find(|c: char| {
        !(c.is_ascii_digit() || matches!(c, '.' | '-' | '+' | 'e' | 'E'))
    }).unwrap_or(rest.len());
    rest[..end].parse::<f64>().ok()
}

/// 耳语状态轮询：每 1 秒读 /whisper/state（鉴权豁免、sent_at 读后即清）。
/// - enabled 变化 → 注册/注销快捷键（注销时顺带隐藏已开窗口）；
/// - sent_at > 0 → 耳语刚发送成功 → 隐藏窗口。
///
/// 注意：unregister 会连同回调一起移除条目，重新开启必须再走
/// on_shortcut 重绑回调（不能只 register）。
#[cfg(not(debug_assertions))]
fn spawn_whisper_watcher(handle: tauri::AppHandle) {
    use tauri_plugin_global_shortcut::GlobalShortcutExt;

    std::thread::spawn(move || {
        // 与后端 DEFAULT_SETTINGS 一致：默认开启
        let mut enabled = true;
        loop {
            std::thread::sleep(Duration::from_secs(1));
            let Some(body) = http_get_body("/api/v1/whisper/state") else {
                continue;
            };
            let cur = !body.contains("\"enabled\":false")
                && !body.contains("\"enabled\": false");
            if cur != enabled {
                enabled = cur;
                let gs = handle.global_shortcut();
                let r = if cur {
                    gs.on_shortcut(WHISPER_SHORTCUT, whisper_handler)
                } else {
                    if let Some(w) = handle.get_webview_window("whisper") {
                        let _ = w.hide();
                    }
                    gs.unregister(WHISPER_SHORTCUT)
                };
                match r {
                    Ok(()) => launcher_log(if cur {
                        "耳语: 快捷键已注册（Ctrl+Alt+M）"
                    } else {
                        "耳语: 快捷键已注销（设置已关闭）"
                    }),
                    Err(e) => launcher_log(&format!(
                        "耳语: 快捷键切换失败: {}（可能被其他程序占用）", e)),
                }
            }
            if let Some(sent) = extract_json_f64(&body, "sent_at") {
                if sent > 0.0 {
                    if let Some(w) = handle.get_webview_window("whisper") {
                        let _ = w.hide();
                        launcher_log("耳语: 发送完成，窗口已隐藏");
                    }
                }
            }
        }
    });
}

/// 重启后端：清理挂起/退出的子进程 → 复用 launch_backend 的启动逻辑
/// （路径解析、Job Object 绑定、BACKEND_CHILD 更新）→ 等健康恢复 → 导航。
#[cfg(not(debug_assertions))]
fn restart_backend(handle: &tauri::AppHandle) {
    // 1) 旧子进程处置：已退出 → 无需清理；仍存活 → 视为挂起，强杀释放端口
    let state = {
        let mut guard = BACKEND_CHILD.lock().unwrap_or_else(|e| e.into_inner());
        match guard.as_mut() {
            Some(child) => match child.try_wait() {
                Ok(Some(_)) => "已退出",
                Ok(None) => {
                    let _ = child.kill();
                    let _ = child.wait();
                    "挂起已强杀"
                }
                Err(_) => "状态未知已强杀",
            },
            None => "无子进程（复用路径或 exe 缺失）",
        }
    };
    launcher_log(&format!("守护: 旧后端状态：{}", state));

    // 2) 重新启动（launch_backend 自带路径解析 / 复用判断 / Job 绑定）
    launch_backend(handle);

    // 3) 等待健康恢复（最多 60s），成功则重新导航主窗口与耳语窗口
    for _ in 0..120u32 {
        std::thread::sleep(Duration::from_millis(500));
        if let Some(h) = probe_backend_health() {
            if h.app == "Memora" {
                launcher_log("守护: 后端已恢复健康，重新导航主窗口");
                navigate_to_backend(handle);
                // v0.17.6（R-M2）：耳语窗口若存在也需重导航拿新 token
                // （隐藏状态同样导航——再显示时即为新会话页面）
                navigate_whisper_to_backend(handle);
                return;
            }
        }
    }
    launcher_log("守护: 后端 60s 内未恢复健康，等待下一轮守护巡检");
}

#[cfg(not(debug_assertions))]
fn spawn_backend_watchdog(handle: tauri::AppHandle) {
    std::thread::spawn(move || {
        launcher_log(&format!(
            "后端守护已启动（每 {}s 探测，连续 {} 次失败触发重启，最多连续重启 {} 次）",
            WATCHDOG_INTERVAL.as_secs(), WATCHDOG_FAIL_THRESHOLD,
            WATCHDOG_MAX_RESTARTS));
        let mut fails = 0u32;
        let mut restarts = 0u32;
        let mut healthy_since = std::time::Instant::now();
        // v0.17.2（L6）：崩溃风暴超限暂停自动重启时只通知一次，避免每 15s 弹一条
        let mut storm_notified = false;
        loop {
            std::thread::sleep(WATCHDOG_INTERVAL);
            let healthy = probe_backend_health()
                .map(|h| h.app == "Memora")
                .unwrap_or(false);
            if healthy {
                if fails > 0 {
                    launcher_log("守护: 后端健康已恢复");
                }
                fails = 0;
                // 持续健康满 reset 窗口 → 重置连续重启计数
                if healthy_since.elapsed() >= WATCHDOG_HEALTHY_RESET {
                    restarts = 0;
                    storm_notified = false;  // 恢复后允许新一轮风暴再通知
                    healthy_since = std::time::Instant::now();
                }
                continue;
            }
            fails += 1;
            if fails < WATCHDOG_FAIL_THRESHOLD {
                continue;
            }
            fails = 0;
            if restarts >= WATCHDOG_MAX_RESTARTS {
                if !storm_notified {
                    storm_notified = true;
                    // v0.17.6（R-L10）：日志与通知共用同一守卫——此前日志
                    // 写在守卫外，暂停后每 15s 重复刷同一条，淹没 launcher.log
                    launcher_log("守护: 后端反复崩溃，已暂停自动重启（请手动重启应用排查）");
                    // v0.17.2（L6）：自动修复已暂停时弹一次托盘通知——
                    // 此前完全静默，用户面对全 401 的界面无从知晓原因。
                    use tauri_plugin_notification::NotificationExt;
                    let _ = handle
                        .notification()
                        .builder()
                        .title("Memora · 记忆伴侣")
                        .body("后端服务反复出错，已暂停自动修复，请重启应用或联系客服")
                        .show();
                }
                continue;
            }
            restarts += 1;
            healthy_since = std::time::Instant::now();
            launcher_log(&format!(
                "守护: 后端连续 {} 次无响应，开始第 {} 次重启",
                WATCHDOG_FAIL_THRESHOLD, restarts));
            restart_backend(&handle);
        }
    });
}

fn setup_tray(app: &tauri::App) -> Result<(), Box<dyn std::error::Error>> {
    use tauri::menu::{Menu, MenuItem};
    use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};

    let show = MenuItem::with_id(app, "show", "显示窗口", true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "quit", "退出", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&show, &quit])?;

    // 图标缺失时降级为默认图标，不中断启动
    let icon = app.default_window_icon().cloned();
    if icon.is_none() {
        launcher_log("警告: 窗口图标缺失，托盘将使用默认图标");
    }

    let mut builder = TrayIconBuilder::with_id("main_tray")
        .tooltip("Memora · 记忆伴侣（数据仅存储在本机）")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app_handle, event| match event.id.as_ref() {
            "quit" => {
                kill_backend();
                app_handle.exit(0);
            }
            "show" => {
                if let Some(w) = app_handle.get_webview_window("main") {
                    let _ = w.show();
                    let _ = w.unminimize();
                    let _ = w.set_focus();
                }
            }
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                let app = tray.app_handle();
                if let Some(w) = app.get_webview_window("main") {
                    let _ = w.show();
                    let _ = w.unminimize();
                    let _ = w.set_focus();
                }
            }
        });

    if let Some(img) = icon {
        builder = builder.icon(img);
    }
    builder.build(app)?;

    Ok(())
}

fn main() {
    launcher_log(&format!(
        "Memora 桌面壳启动 (v{})",
        env!("CARGO_PKG_VERSION")
    ));

    let app = tauri::Builder::default()
        // v0.11.0：放行 WebView 麦克风权限（语音听写）。Tauri 2 默认不放行，
        // getUserMedia 会被 WebView2 直接拒绝；此处只放行麦克风（本地离线
        // 识别，音频不出本机），其余权限维持平台默认。
        .on_permission_request(|_webview, kind| {
            use tauri::webview::{PermissionKind, PermissionResponse};
            match kind {
                PermissionKind::Microphone => {
                    launcher_log("已放行 WebView 麦克风权限请求");
                    PermissionResponse::Allow
                }
                _ => PermissionResponse::Default,
            }
        })
        // 单实例：重复启动的新实例自动关闭，并聚焦已存在的窗口
        .plugin(tauri_plugin_single_instance::init(|app_handle, _args, _cwd| {
            launcher_log("检测到重复启动：新实例已关闭，聚焦现有窗口");
            if let Some(w) = app_handle.get_webview_window("main") {
                let _ = w.show();
                let _ = w.unminimize();
                let _ = w.set_focus();
            }
        }))
        // v0.11.0：托盘气泡通知（主动关心新消息；Rust 侧直接调用）
        .plugin(tauri_plugin_notification::init())
        // v0.17.0：全局快捷键耳语（Rust 侧注册回调，无前端 ACL 需求；
        // 不带预置快捷键——注册时机与开关跟随 whisper_enabled 设置）
        .plugin(tauri_plugin_global_shortcut::Builder::new().build())
        // 点击关闭 → 最小化到托盘（托盘菜单可退出）
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                // v0.17.2（L5）：宠物窗无装饰无关闭按钮，Alt+F4 是唯一关闭
                // 途径——不做「关闭→隐藏」拦截，放行默认销毁（隐藏会留下
                // 僵尸窗口，宠物直到用户把设置开关关了再开才恢复可见）。
                // watcher 侧另有窗口不存在即重建的兜底（见 spawn_pet_watcher），
                // 「宠物窗存在性」始终向设置开关收敛。
                if window.label() == "pet" {
                    return;
                }
                api.prevent_close();
                let _ = window.hide();
            }
        })
        .setup(|app| {
            // v0.17.2（L4）：后端拉起放在插件初始化（尤其单实例）之后。此前
            // 在 main() 里最先执行——重复启动的副作用（杀旧后端/拉新后端）
            // 发生在单实例门禁之前：次实例被插件终止前仍会干扰健康后端
            // （旧版壳误开时会 taskkill 掉现行实例的后端）。移入 setup 后，
            // 次实例在单实例插件初始化阶段即退出，根本不会触碰后端。
            //
            // v0.17.7（R-L12）：再移入后台线程——launch_backend 含健康探测
            // （TCP 超时最多数秒）、旧后端清理（taskkill + 800ms 等待）等同步
            // I/O，此前阻塞 setup 回调，窗口/托盘初始化被无谓拖慢数秒。线程
            // 化安全性：AppHandle 为 Send+Sync（通知可离线程序程发出）；探测/
            // 清理/拉起均为独立 I/O；单实例门禁已在插件初始化阶段完成（次实例
            // 到不了这里）；导航器与守护线程各自轮询健康，不依赖本函数的返回
            // 时机；退出路径经 BACKEND_CHILD/Job Object 兜底，竞态窗口内后端
            // 尚未 spawn（无孤儿可留）。
            let handle = app.handle().clone();
            std::thread::spawn(move || launch_backend(&handle));
            // 托盘初始化失败只记日志，不中断应用启动
            if let Err(e) = setup_tray(app) {
                launcher_log(&format!("警告: 托盘初始化失败（不影响主功能）: {}", e));
                // v0.17.5：托盘不可用 = 没有「退出」入口（关闭按钮被拦截
                // 转隐藏），告知后果与替代退出路径——此前用户只能任务管理器
                // 强杀，或根本不知道如何退出。
                notify_user(app.handle(),
                    "系统托盘初始化失败：关闭窗口将最小化但无托盘图标可退出，\
                     如需退出请通过任务管理器结束 Memora 进程");
            }
            // v0.8.1：后端就绪后导航主窗口到后端页面（修复桌面版全部 401）。
            // 开发构建走 vite devUrl（localhost:5173），跳过导航。
            #[cfg(not(debug_assertions))]
            spawn_backend_page_navigator(app.handle().clone());
            // v0.9.0：后端守护——崩溃/挂起自动重启并重新导航（仅 release）
            #[cfg(not(debug_assertions))]
            spawn_backend_watchdog(app.handle().clone());
            // v0.11.0：主动关心托盘通知轮询（仅 release）
            #[cfg(not(debug_assertions))]
            spawn_proactive_notifier(app.handle().clone());
            // v0.17.0：桌面宠物窗口轮询（仅 release；dev 浏览器预览
            // /pet.html 看动画）
            #[cfg(not(debug_assertions))]
            spawn_pet_watcher(app.handle().clone());
            // v0.17.0：全局快捷键耳语——初始注册 Ctrl+Alt+M + 状态
            // 轮询（仅 release；开关联动在轮询线程内处理）
            #[cfg(not(debug_assertions))]
            {
                use tauri_plugin_global_shortcut::GlobalShortcutExt;
                if let Err(e) = app.global_shortcut()
                    .on_shortcut(WHISPER_SHORTCUT, whisper_handler)
                {
                    launcher_log(&format!(
                        "耳语: 快捷键注册失败（可能被其他程序占用）: {}", e));
                }
                spawn_whisper_watcher(app.handle().clone());
            }
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while running Memora");

    app.run(|_handle, event| {
        if let tauri::RunEvent::Exit = event {
            kill_backend();
        }
    });
}
