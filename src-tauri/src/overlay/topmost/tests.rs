use super::*;

#[test]
fn only_overlapping_windows_can_cover_danmaku() {
    let screen = RECT {
        left: -1920,
        top: 0,
        right: 0,
        bottom: 1080,
    };
    let other = RECT {
        left: 0,
        top: 50,
        right: 300,
        bottom: 150,
    };
    assert!(!overlaps(screen, other));
    assert!(overlaps(screen, RECT { left: -1, ..other }));
    assert!(!overlaps(
        screen,
        RECT {
            top: 1080,
            bottom: 1200,
            ..screen
        }
    ));
    assert!(!overlaps(
        screen,
        RECT {
            left: -100,
            right: -100,
            ..other
        }
    ));
}

// 在屏幕外创建不激活、不接收鼠标的测试窗口，不操作用户已有的窗口。
fn popup() -> HWND {
    use std::ptr::{null, null_mut};
    use windows_sys::Win32::UI::WindowsAndMessaging::*;
    let hwnd = unsafe {
        CreateWindowExW(
            WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_TRANSPARENT,
            windows_sys::core::w!("STATIC"),
            null(),
            WS_POPUP,
            -30000,
            -30000,
            120,
            48,
            null_mut(),
            null_mut(),
            null_mut(),
            null(),
        )
    };
    assert!(!hwnd.is_null());
    hwnd
}

#[test]
#[ignore = "requires a Windows desktop"]
fn repairs_native_z_order_without_activation() {
    use std::process::{Command, Stdio};
    use std::time::{Duration, Instant};
    use windows_sys::Win32::UI::WindowsAndMessaging::*;
    unsafe {
        let set_order = |hwnd, position| {
            ShowWindow(hwnd, SW_SHOWNOACTIVATE);
            assert_ne!(
                SetWindowPos(
                    hwnd,
                    position,
                    0,
                    0,
                    0,
                    0,
                    SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE | SWP_NOOWNERZORDER
                ),
                0
            );
        };
        // 在独立测试进程模拟抢占置顶的应用，管道关闭即退出。
        const CHILD: &str = "BILIMAKU_TEST_TOPMOST_CHILD";
        if std::env::var_os(CHILD).is_some() {
            let other = popup();
            set_order(other, HWND_TOPMOST);
            assert_ne!(GetWindowLongW(other, GWL_EXSTYLE) as u32 & WS_EX_TOPMOST, 0);
            std::io::stdin().read_line(&mut String::new()).unwrap();
            DestroyWindow(other);
            return;
        }

        let overlay = popup();
        let style = || GetWindowLongW(overlay, GWL_EXSTYLE) as u32;
        let tick = || {
            let deadline = Instant::now() + Duration::from_secs(3);
            let mut msg = MSG::default();
            while PeekMessageW(&mut msg, overlay, WM_TIMER, WM_TIMER, PM_REMOVE) == 0 {
                assert!(Instant::now() < deadline, "置顶定时器没有触发");
                std::thread::sleep(Duration::from_millis(10));
            }
            DispatchMessageW(&msg);
        };
        restore_if_needed(overlay);
        assert_eq!(IsWindowVisible(overlay), 0);
        set_order(overlay, HWND_NOTOPMOST);
        install(overlay).unwrap();
        assert_ne!(style() & WS_EX_TOPMOST, 0);

        let sidebar = popup();
        set_order(sidebar, HWND_TOPMOST);
        assert_ne!(
            GetWindowLongW(sidebar, GWL_EXSTYLE) as u32 & WS_EX_TOPMOST,
            0
        );
        assert!(!covered_by_other_app(overlay));
        DestroyWindow(sidebar);

        install(overlay).unwrap();
        set_order(overlay, HWND_NOTOPMOST);
        assert_eq!(style() & WS_EX_TOPMOST, 0);
        tick();
        assert_ne!(style() & WS_EX_TOPMOST, 0);

        let mut child = Command::new(std::env::current_exe().unwrap())
            .args([
                "--ignored",
                "--nocapture",
                "--exact",
                "overlay::topmost::tests::repairs_native_z_order_without_activation",
            ])
            .env(CHILD, "1")
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .spawn()
            .unwrap();
        let deadline = Instant::now() + Duration::from_secs(3);
        while !covered_by_other_app(overlay) {
            assert!(child.try_wait().unwrap().is_none(), "child exited");
            assert!(Instant::now() < deadline, "未检测到置顶窗口遮挡");
            std::thread::sleep(Duration::from_millis(10));
        }
        assert_ne!(style() & WS_EX_TOPMOST, 0);
        tick();
        assert!(!covered_by_other_app(overlay));
        assert!(child.try_wait().unwrap().is_none());
        assert!(child.wait().unwrap().success());
        assert_ne!(style() & WS_EX_TRANSPARENT, 0);
        assert_ne!(GetForegroundWindow(), overlay);
        assert_ne!(DestroyWindow(overlay), 0);
    }
}
