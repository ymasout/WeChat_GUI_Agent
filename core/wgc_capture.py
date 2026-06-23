"""
Windows Graphics Capture (WGC) 后台采集器

解决新版微信（GPU/DirectComposition 渲染）无法被 PrintWindow 抓取（黑图）、
又不想用 mss（要求窗口可见、不被遮挡）的痛点。

WGC 是 Windows 10 1803+ 提供的官方窗口采集 API（OBS「窗口采集」用的就是它），
能在目标窗口被其他窗口遮挡、或挪到屏幕角落时依然抓到真实画面，且支持 GPU 渲染内容。
唯一限制：窗口不能被最小化（最小化后没有可采集的表面）。

windows-capture 2.0.0 是回调式持续采集：注册 on_frame_arrived 回调，
在独立线程持续吐帧。本模块把「最新一帧」缓存下来，供引擎随取随用（拉模式）。
"""

import threading
import logging

try:
    import cv2
    import numpy as np
    from windows_capture import WindowsCapture
    _WGC_AVAILABLE = True
except ImportError:
    _WGC_AVAILABLE = False


class WGCCapturer:
    """
    持续在后台线程采集指定窗口的最新一帧。

    用法：
        cap = WGCCapturer(hwnd=微信句柄, target_size=(窗口宽, 窗口高))
        if cap.start():
            img = cap.get_latest()   # BGRA numpy，已对齐到 target_size；无帧时返回 None
            ...
            cap.stop()
    """

    def __init__(self, hwnd=None, window_name=None, target_size=None):
        """
        :param hwnd: 目标窗口句柄（优先，比标题匹配更可靠）
        :param window_name: 窗口标题子串（hwnd 缺失时的兜底）
        :param target_size: (width, height) 期望输出尺寸。
            WGC 抓到的是窗口可见区域，尺寸通常比 pygetwindow 的窗口矩形略小
            （DWM 隐形边框差异）。统一缩放到 target_size，使图像坐标系与校准/点击坐标系一致。
        """
        self.hwnd = hwnd
        self.window_name = window_name
        self.target_size = target_size

        self._latest = None            # 最新一帧 BGRA（已 copy、已对齐尺寸）
        self._lock = threading.Lock()
        self._control = None           # CaptureControl（free-threaded）
        self._capture = None
        self._running = False
        self._frame_count = 0

    @staticmethod
    def available():
        """WGC 依赖是否就绪（windows-capture 已安装）"""
        return _WGC_AVAILABLE

    def start(self):
        """启动后台采集线程。成功返回 True。"""
        if not _WGC_AVAILABLE:
            logging.warning("⚠️ WGC：windows-capture 未安装，无法启用后台采集。")
            return False
        if self._running:
            return True

        try:
            # 不抓鼠标、不画边框（Win11 本就无黄框）
            self._capture = WindowsCapture(
                cursor_capture=False,
                draw_border=False,
                window_hwnd=self.hwnd,
                window_name=self.window_name if self.hwnd is None else None,
            )

            # 注册帧到达回调：把原生缓冲 copy 出来缓存为最新帧
            @self._capture.event
            def on_frame_arrived(frame, capture_control):
                try:
                    # frame.frame_buffer 指向原生内存，必须 copy 后才能跨线程安全持有
                    buf = frame.frame_buffer
                    if self.target_size is not None:
                        tw, th = self.target_size
                        if (buf.shape[1], buf.shape[0]) != (tw, th):
                            buf = cv2.resize(buf, (tw, th), interpolation=cv2.INTER_AREA)
                    img = buf.copy()
                    with self._lock:
                        self._latest = img
                        self._frame_count += 1
                except Exception as e:
                    logging.debug(f"WGC：帧处理失败 - {e}")

            @self._capture.event
            def on_closed():
                logging.info("WGC：采集会话已关闭。")
                self._running = False

            self._control = self._capture.start_free_threaded()
            self._running = True
            logging.info("✅ WGC：后台采集线程已启动。")
            return True

        except Exception as e:
            logging.warning(f"⚠️ WGC：启动采集失败 - {e}")
            self._running = False
            return False

    def get_latest(self):
        """取最新一帧（BGRA numpy，已对齐到 target_size）。还没有帧时返回 None。"""
        with self._lock:
            return self._latest

    def wait_first_frame(self, timeout=3.0):
        """阻塞等待第一帧到来，用于启动自检。成功返回 True。"""
        import time
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.get_latest() is not None:
                return True
            time.sleep(0.05)
        return False

    def stop(self):
        """停止后台采集线程。"""
        if not self._running and self._control is None:
            return
        try:
            if self._control is not None:
                self._control.stop()
        except Exception as e:
            logging.debug(f"WGC：停止采集时出错 - {e}")
        finally:
            self._running = False
            self._control = None
            logging.info("🛑 WGC：后台采集已停止。")


if __name__ == "__main__":
    # 独立验证：抓取微信窗口若干帧，对比 WGC 原始尺寸 vs 窗口矩形尺寸，并存图肉眼检查
    import time
    logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

    import sys, os
    # 控制台若为 GBK（中文 Windows PowerShell 默认），重配为 UTF-8 避免 emoji/中文打印崩溃
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from core.window_manager import WindowManager

    wm = WindowManager()
    if not wm.find_window():
        print("[X] 未找到微信窗口，请先打开微信（保持窗口未最小化）。")
        sys.exit(1)

    rect = wm.get_window_rect()
    hwnd = wm.window._hWnd
    print(f"窗口矩形(pygetwindow)：{rect['width']} x {rect['height']}，句柄 {hwnd}")

    cap = WGCCapturer(hwnd=hwnd, target_size=(rect["width"], rect["height"]))
    if not cap.start():
        print("[X] WGC 启动失败。")
        sys.exit(1)

    print("[..] 等待首帧...")
    if not cap.wait_first_frame(timeout=5.0):
        print("[X] 5 秒内未收到任何帧，WGC 在此环境不可用。")
        cap.stop()
        sys.exit(1)

    img = cap.get_latest()
    print(f"[OK] 收到帧！对齐后尺寸：{img.shape[1]} x {img.shape[0]}（应与窗口矩形一致）")

    out_path = "data/wgc_test_capture.png"
    cv2.imwrite(out_path, img[:, :, :3])
    print(f"[IMG] 已保存测试截图到 {out_path}，请打开肉眼确认能看到微信真实界面（非黑图）。")

    cap.stop()
