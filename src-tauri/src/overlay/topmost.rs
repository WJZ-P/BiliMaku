//! Windows 全屏弹幕：Tao 缓存的是置顶意图，不能用它判断当前的原生 Z 序。
use tauri::WebviewWindow;
use windows_sys::Win32::{
    Foundation::{HWND, RECT},
    Graphics::Dwm::{DwmGetWindowAttribute, DWMWA_CLOAKED},
    UI::WindowsAndMessaging::{
        GetWindow, GetWindowLongW, GetWindowRect, GetWindowThreadProcessId, IsIconic,
        IsWindowVisible, SetTimer, SetWindowPos, GWL_EXSTYLE, GW_HWNDPREV, HWND_TOPMOST,
        SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOOWNERZORDER, SWP_NOSIZE, WS_EX_TOPMOST,
    },
};

const TIMER_ID: usize = 0x424D444D; // BMDM
const CHECK_INTERVAL_MS: u32 = 500;

pub(super) fn watch(window: &WebviewWindow) -> Result<(), String> {
    let overlay = window.clone();
    window
        .run_on_main_thread(move || {
            let Ok(hwnd) = overlay.hwnd() else { return };
            if let Err(error) = install(hwnd.0) {
                eprintln!("弹幕置顶定时器启动失败：{error}");
            }
        })
        .map_err(|error| format!("调度弹幕置顶检查失败：{error}"))
}

// 在 HWND 所属线程注册。同一窗口再次显示只重置原定时器，DestroyWindow 自动销毁它。
fn install(hwnd: HWND) -> std::io::Result<()> {
    restore_if_needed(hwnd);
    if unsafe { SetTimer(hwnd, TIMER_ID, CHECK_INTERVAL_MS, Some(check_timer)) } == 0 {
        return Err(std::io::Error::last_os_error());
    }
    Ok(())
}

unsafe extern "system" fn check_timer(hwnd: HWND, _: u32, _: usize, _: u32) {
    restore_if_needed(hwnd);
}

fn visible(hwnd: HWND) -> bool {
    // 虚拟桌面上的隐藏窗口仍可能带有 WS_VISIBLE。
    unsafe {
        if IsWindowVisible(hwnd) == 0 || IsIconic(hwnd) != 0 {
            return false;
        }
        let mut cloaked = 0u32;
        DwmGetWindowAttribute(
            hwnd,
            DWMWA_CLOAKED as u32,
            (&mut cloaked as *mut u32).cast(),
            std::mem::size_of::<u32>() as u32,
        ) < 0
            || cloaked == 0
    }
}

fn overlaps(a: RECT, b: RECT) -> bool {
    a.left.max(b.left) < a.right.min(b.right) && a.top.max(b.top) < a.bottom.min(b.bottom)
}

fn covered_by_other_app(hwnd: HWND) -> bool {
    let mut bounds = RECT::default();
    if unsafe { GetWindowRect(hwnd, &mut bounds) } == 0 {
        return false;
    }
    // 只看排在弹幕前面的窗口。跨进程 Z 序可能在遍历中变化，限制步数避免循环。
    let mut above = hwnd;
    for _ in 0..128 {
        above = unsafe { GetWindow(above, GW_HWNDPREV) };
        if above.is_null() {
            break;
        }
        let mut pid = 0;
        let mut rect = RECT::default();
        // 不与本应用的事件侧边栏争夺层级，也不干扰其他显示器上的窗口。
        if unsafe { GetWindowThreadProcessId(above, &mut pid) } != 0
            && pid != std::process::id()
            && unsafe { GetWindowRect(above, &mut rect) } != 0
            && overlaps(bounds, rect)
            && visible(above)
        {
            return true;
        }
    }
    false
}

fn restore_if_needed(hwnd: HWND) {
    if !visible(hwnd) {
        return;
    }
    let style = unsafe { GetWindowLongW(hwnd, GWL_EXSTYLE) } as u32;
    // 同样带 TOPMOST 的其他窗口也可能排在弹幕前；重复设置 Tao 的 true 不会刷新 Z 序。
    if style & WS_EX_TOPMOST == 0 || covered_by_other_app(hwnd) {
        unsafe {
            SetWindowPos(
                hwnd,
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE | SWP_NOOWNERZORDER,
            );
        }
    }
}

#[cfg(test)]
mod tests;
