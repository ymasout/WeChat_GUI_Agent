import time
import random
import logging
from pynput.keyboard import Controller as KeyboardController, Key
from pynput.mouse import Controller as MouseController, Button
import pyperclip

# P1 阶段新增：Windows API 用于焦点窗口校验（物理级防冲突中断）
try:
    import win32gui
    import win32process
    WIN32_AVAILABLE = True
except ImportError:
    WIN32_AVAILABLE = False
    logging.warning("⚠️ pywin32 未安装，焦点窗口校验功能将被禁用。请运行: pip install pywin32")

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

class ActionExecutor:
    """
    终端物理执行器模块 (Action)
    负责将大模型生成的回复文本，以近乎人类操作电脑的方式安全地「注入」到微信输入框并发送。
    因为我们走的纯粹是系统顶层的硬件中断截获模拟，所以绝不会触碰微信底层的内存协议，安全性极高。
    """
    def __init__(self):
        self.keyboard = KeyboardController()
        # 扩展物理鼠标接口，强力防阻风控
        self.mouse = MouseController()

        # P1 阶段新增：物理级防冲突中断机制
        self.wechat_hwnd = None  # 微信窗口句柄缓存
        self.last_mouse_position = None  # 上一次鼠标位置（用于检测用户抢夺）
        self.mouse_jump_threshold = 50  # 降低阈值：50px 足以检测真实用户干预（原100px）
        self._handle_initialized = False  # 标记窗口句柄是否已初始化（延迟初始化）
        self.is_running_checker = None

        # 用户干预等待上限（秒）：超过此时长仍未静止，则放弃本次操作而非无限卡死。
        # 0 或负数表示无上限（旧行为）。可通过 set_max_user_wait() 从配置注入。
        self.max_user_wait = 30

    def set_running_checker(self, checker_func):
        """设定引擎中断状态校验函数"""
        self.is_running_checker = checker_func

    def set_max_user_wait(self, seconds):
        """设定用户干预等待上限（秒）。<=0 表示无上限。"""
        try:
            self.max_user_wait = float(seconds)
        except (TypeError, ValueError):
            logging.warning(f"⚠️ 无效的 max_user_wait 配置: {seconds}，保持默认 {self.max_user_wait}s")

    def _refresh_wechat_handle(self):
        """刷新微信窗口句柄缓存"""
        try:
            def enum_windows_callback(hwnd, _):
                """枚举窗口回调函数，查找微信窗口"""
                try:
                    title = win32gui.GetWindowText(hwnd)
                    # 匹配微信窗口标题（包含 "微信"）
                    if title and "微信" in title:
                        self.wechat_hwnd = hwnd
                        return False  # 找到后停止枚举
                except Exception as e:
                    logging.debug(f"枚举窗口时出错: {e}")
                return True  # 继续枚举

            win32gui.EnumWindows(enum_windows_callback, None)
            if self.wechat_hwnd:
                logging.debug(f"🔒 安全防线：已获取微信窗口句柄 {self.wechat_hwnd}")
            else:
                logging.warning("⚠️ 安全防线：未找到微信窗口句柄，焦点校验功能将降级")
        except Exception as e:
            logging.error(f"❌ 安全防线：获取微信窗口句柄失败 - {e}")

    def _verify_foreground_window(self) -> bool:
        """
        P1 阶段新增：验证当前前台窗口是否为微信
        :return: True 表示微信仍在前台，False 表示焦点已丢失
        """
        if not WIN32_AVAILABLE:
            return True  # 降级模式：假设一切正常

        try:
            # 延迟初始化窗口句柄（首次使用时才获取）
            if not self._handle_initialized:
                self._refresh_wechat_handle()
                self._handle_initialized = True

            foreground_hwnd = win32gui.GetForegroundWindow()
            if foreground_hwnd == self.wechat_hwnd:
                return True

            # 如果缓存的句柄失效，尝试重新获取
            if not self.wechat_hwnd:
                self._refresh_wechat_handle()
                return foreground_hwnd == self.wechat_hwnd

            # 检查是否是微信的其他子窗口（如聊天窗口）
            try:
                foreground_title = win32gui.GetWindowText(foreground_hwnd)
                if foreground_title and "微信" in foreground_title:
                    # 更新缓存的句柄为当前前台窗口
                    self.wechat_hwnd = foreground_hwnd
                    logging.debug(f"🔄 安全防线：更新微信窗口句柄为 {foreground_hwnd}")
                    return True
            except Exception:
                pass

            logging.warning(f"🚨 安全防线：焦点已丢失！当前前台窗口不是微信（句柄: {foreground_hwnd}）")
            return False

        except Exception as e:
            logging.error(f"❌ 安全防线：验证前台窗口失败 - {e}")
            return True  # 出错时降级，避免误杀

    def _check_mouse_hijack(self) -> bool:
        """
        P1 阶段新增：检测鼠标是否被用户抢夺
        :return: True 表示检测到抢夺，应中断执行
        """
        try:
            current_position = self.mouse.position

            # 首次记录位置
            if self.last_mouse_position is None:
                self.last_mouse_position = current_position
                return False

            # 计算鼠标移动距离
            dx = abs(current_position[0] - self.last_mouse_position[0])
            dy = abs(current_position[1] - self.last_mouse_position[1])
            distance = (dx ** 2 + dy ** 2) ** 0.5

            # 更新上次位置
            self.last_mouse_position = current_position

            # 检测大幅跳跃（用户正在抢夺鼠标）
            if distance > self.mouse_jump_threshold:
                logging.warning(f"🚨 安全防线：检测到鼠标大幅跳跃 {distance:.1f}px，用户可能在抢夺控制权！")
                return True

            return False

        except Exception as e:
            logging.error(f"❌ 安全防线：鼠标抢夺检测失败 - {e}")
            return False

    def _wait_for_user_idle(self, check_interval: float = 1.0, retry_interval: float = 5.0) -> bool:
        """
        等待用户操作完成（鼠标静止）。带有超时上限，避免无限卡死导致消息永远发不出去。
        :param check_interval: 检查间隔（秒），每次检查的间隔时间
        :param retry_interval: 重试间隔（秒），每检查一轮后的提示间隔
        :return: True 表示用户已停止操作，可继续；
                 False 表示等待超过 self.max_user_wait 上限仍未静止，调用方应放弃本次操作。
        """
        try:
            wait_round = 0
            elapsed = 0.0
            has_cap = self.max_user_wait and self.max_user_wait > 0
            while True:
                if self.is_running_checker and not self.is_running_checker():
                    raise RuntimeError("EngineStopped")

                # 超时上限检查：用户持续操作超过上限则放弃本次，等下一轮巡逻再试
                if has_cap and elapsed >= self.max_user_wait:
                    logging.warning(f"⏱️ 安全防线：用户持续操作超过 {self.max_user_wait:.0f} 秒，放弃本次操作，等待下一轮。")
                    return False

                wait_round += 1

                # 记录当前位置
                start_position = self.mouse.position
                time.sleep(check_interval)
                elapsed += check_interval

                # 检查鼠标是否移动
                current_position = self.mouse.position
                dx = abs(current_position[0] - start_position[0])
                dy = abs(current_position[1] - start_position[1])
                distance = (dx ** 2 + dy ** 2) ** 0.5

                if distance < 10:  # 10px 以内认为静止
                    total_wait_time = (wait_round - 1) * check_interval
                    logging.info(f"✅ 安全防线：用户操作已完成，等待时间 {total_wait_time:.1f} 秒")
                    self._record_mouse_position()  # 重新记录基准位置
                    return True
                else:
                    # 用户仍在操作，每5秒提示一次
                    if wait_round % int(retry_interval / check_interval) == 0:
                        remain = f"，最多再等 {max(0, self.max_user_wait - elapsed):.0f}s" if has_cap else ""
                        logging.info(f"⏳ 安全防线：用户仍在操作（鼠标移动 {distance:.1f}px）{remain}...")

        except KeyboardInterrupt:
            # 用户主动中断（Ctrl+C）
            logging.warning("⚠️ 安全防线：用户中断等待操作")
            raise
        except RuntimeError:
            raise
        except Exception as e:
            logging.error(f"❌ 安全防线：等待用户空闲失败 - {e}")
            return True  # 出错时假设用户已停止操作

    def _record_mouse_position(self):
        """记录当前鼠标位置（用于后续抢夺检测）"""
        try:
            self.last_mouse_position = self.mouse.position
        except Exception as e:
            logging.debug(f"记录鼠标位置失败: {e}")

    def _type_text(self, text: str) -> bool:
        """
        将整句文本一次性粘贴到输入框。

        相比早先的"逐字粘贴 + 随机错别字"方案，本实现：
        - 一次性粘贴整句，速度快、行为自然（真人也多是想好一句再发，而非一个字一个字蹦）；
        - 备份并在结束后恢复系统剪贴板，不再反复覆盖用户复制的内容；
        - 粘贴前后各做一次防线校验（鼠标抢夺 / 焦点窗口），不再逐字轮询。

        :param text: 要输出的文本
        :return: True 表示成功，False 表示中断（安全防线触发或出错）
        """
        if not text:
            return True

        logging.info(f"⌨️ 输出回复：一次性粘贴整句，共 {len(text)} 字...")

        # 引擎已停止则直接放弃
        if self.is_running_checker and not self.is_running_checker():
            logging.warning("🔴 拦截：引擎已停止，取消粘贴。")
            return False

        # 粘贴前最后一次焦点校验，避免粘到别的窗口
        if not self._verify_foreground_window():
            logging.error("🚨 安全防线：粘贴前焦点已丢失，中断操作！")
            return False

        # 备份系统剪贴板，结束后恢复，避免覆盖用户复制的内容
        clipboard_backup = None
        try:
            clipboard_backup = pyperclip.paste()
        except Exception as e:
            logging.debug(f"读取剪贴板备份失败（忽略）: {e}")

        try:
            pyperclip.copy(text)
            # 模拟人类看完聊天、把手移到输入框的短暂停顿
            time.sleep(random.uniform(0.2, 0.5))

            with self.keyboard.pressed(Key.ctrl):
                self.keyboard.press('v')
                self.keyboard.release('v')

            # 等待粘贴在输入框内渲染完成
            time.sleep(random.uniform(0.15, 0.35))
            logging.info(f"✅ 输出回复：整句粘贴完成（{len(text)} 字）。")
            return True

        except KeyboardInterrupt:
            logging.warning("⚠️ 用户中断粘贴操作")
            return False
        except Exception as e:
            logging.error(f"❌ 粘贴失败: {e}")
            return False
        finally:
            # 恢复剪贴板（短暂延迟，确保 Ctrl+V 已读取完我们写入的内容）
            if clipboard_backup is not None:
                try:
                    time.sleep(0.1)
                    pyperclip.copy(clipboard_backup)
                except Exception as e:
                    logging.debug(f"恢复剪贴板失败（忽略）: {e}")

    def click_target(self, abs_window_x, abs_window_y, relative_x, relative_y):
        """
        强行接管你的物理鼠标，把指针瞬间甩到红点上点爆它！
        P1 阶段增强：添加用户干预检测，防止点击到错误位置
        """
        target_x = int(abs_window_x + relative_x)
        target_y = int(abs_window_y + relative_y)

        logging.info(f"👆 物理执行层：鼠标指针正瞬移至屏幕 [{target_x}, {target_y}] 进行确认击杀...")

        # P1 阶段增强：在移动鼠标前先等待一小段时间，确保鼠标静止
        try:
            # 记录当前位置作为基准，然后等待一小段时间
            self._record_mouse_position()
            time.sleep(0.2)  # 等待 200ms，确保鼠标静止

            # 再次检查是否有用户干预
            if self._check_mouse_hijack():
                logging.warning("🚨 安全防线：点击前检测到用户干预，等待用户操作完成...")
                if not self._wait_for_user_idle(check_interval=1.0, retry_interval=5.0):
                    logging.warning("⏱️ 安全防线：用户持续操作，取消本次点击。")
                    return
                logging.info("✅ 安全防线：用户操作已完成，继续点击...")
        except KeyboardInterrupt:
            logging.warning("⚠️ 用户中断操作，取消点击...")
            return
        except RuntimeError as e:
            if str(e) == "EngineStopped": return
        except Exception as e:
            logging.warning(f"⚠️ 安全防线：点击前检查失败，继续执行 - {e}")

        # 现在移动鼠标
        self.mouse.position = (target_x, target_y)
        time.sleep(0.15) # 人类的延迟

        # P1 阶段增强：点击后再次检查（防止在移动过程中用户干预）
        # 注意：这里需要重新记录基准位置为移动后的位置
        self._record_mouse_position()
        time.sleep(0.1)  # 等待一小段时间

        try:
            if self._check_mouse_hijack():
                logging.warning("🚨 安全防线：点击后检测到用户干预，取消本次点击...")
                return
        except Exception as e:
            logging.warning(f"⚠️ 安全防线：点击后检查失败，继续执行 - {e}")

        self.mouse.click(Button.left)

    def double_click_target(self, abs_window_x, abs_window_y, relative_x, relative_y):
        """
        双击指定位置。用于双击左侧导航栏的聊天图标以自动滚动未读消息。
        P1 阶段增强：添加用户干预检测，防止误操作
        """
        target_x = int(abs_window_x + relative_x)
        target_y = int(abs_window_y + relative_y)

        logging.info(f"✌️ 物理执行层：鼠标指针正瞬移至 [{target_x}, {target_y}] 进行双击...")

        # P1 阶段增强：在移动鼠标前先等待一小段时间，确保鼠标静止
        try:
            # 记录当前位置作为基准，然后等待一小段时间
            self._record_mouse_position()
            time.sleep(0.2)  # 等待 200ms，确保鼠标静止

            # 再次检查是否有用户干预
            if self._check_mouse_hijack():
                logging.warning("🚨 安全防线：双击前检测到用户干预，等待用户操作完成...")
                if not self._wait_for_user_idle(check_interval=1.0, retry_interval=5.0):
                    logging.warning("⏱️ 安全防线：用户持续操作，取消本次双击。")
                    return
                logging.info("✅ 安全防线：用户操作已完成，继续双击...")
        except KeyboardInterrupt:
            logging.warning("⚠️ 用户中断操作，取消双击...")
            return
        except RuntimeError as e:
            if str(e) == "EngineStopped": return
        except Exception as e:
            logging.warning(f"⚠️ 安全防线：双击前检查失败，继续执行 - {e}")

        # 现在移动鼠标
        self.mouse.position = (target_x, target_y)
        time.sleep(0.15)

        # P1 阶段增强：双击动作前再次检查
        # 注意：这里需要重新记录基准位置为移动后的位置
        self._record_mouse_position()
        time.sleep(0.1)  # 等待一小段时间

        try:
            if self._check_mouse_hijack():
                logging.warning("🚨 安全防线：双击动作前检测到用户干预，取消本次双击...")
                return
        except Exception as e:
            logging.warning(f"⚠️ 安全防线：双击前检查失败，继续执行 - {e}")

        self.mouse.click(Button.left, 2)
        
    def send_message(self, text: str, auto_send: bool = True, vision_engine=None, window_rect=None, fallback_center=None):
        """
        向微信输入框拟人化地输出回答。
        链路设计：视觉锚点强制定位输入框 -> 重新聚焦点击 -> 整句粘贴（带防线校验）-> Enter 回车
        输出特点：
        - 一次性粘贴整句（速度快、行为自然，并自动备份/恢复系统剪贴板）
        - 关键节点防线校验（鼠标抢夺检测、焦点窗口验证）
        - 随机停顿模拟人类节奏

        :param text: 要发送的消息文本
        :param auto_send: 是否自动发送，True 为自动发送，False 为只粘贴不发送（辅助模式）
        :param vision_engine: (P3引入) 视觉引擎实例，用于特征图锚点匹配
        :param window_rect: (P3引入) 当前微信绝对坐标rect，用于结合相对坐标或者用于截图
        :param fallback_center: (P3引入) 当视觉匹配失败时，兜底用的静态config配置 [x, y]
        :return: True 表示已成功发送（或辅助模式已成功粘贴）；False 表示任一环节中断/失败。
                 调用方必须据此判断，不能假定一定成功。
        """
        if not text:
            return False

        mode_desc = "自动发送" if auto_send else "辅助模式（仅粘贴）"
        logging.info(f"[物理执行层] 接到任务！准备进行整句粘贴 [{mode_desc}]...")

        # 安全护栏：计算"输入框点击坐标的合法 X 下限"。
        # 输入框必定在右侧聊天区，绝不能落到左侧联系人列表（否则会切换会话、把回复发给错的人！）。
        # 取聊天内容区左边缘作为下限；拿不到配置时用窗口中线兜底。
        min_input_x = None
        try:
            if vision_engine and vision_engine.config:
                chat_rect = vision_engine.config.get("window", {}).get("chat_content_rect")
                if chat_rect and len(chat_rect) >= 1:
                    min_input_x = int(chat_rect[0])
        except Exception:
            min_input_x = None
        if min_input_x is None and window_rect:
            min_input_x = int(window_rect["width"] * 0.45)  # 兜底：窗口中线偏左一点

        def _x_in_chat_area(rel_x):
            """相对窗口的 X 是否落在右侧聊天区（而非左侧联系人列表）"""
            return min_input_x is None or rel_x >= min_input_x

        def _clamp_into_window(rel_x, rel_y):
            """
            把相对窗口的点击坐标钳制到窗口可视范围内（留 8px 余量）。
            校准坐标可能因窗口缩放/版本差异越界（如 y=709 > 窗口高 707），
            一旦落到窗口外就会点到下方/旁边的其他窗口，导致微信失焦、发送失败。
            """
            if not window_rect:
                return rel_x, rel_y
            margin = 8
            w = window_rect["width"]
            h = window_rect["height"]
            cx = max(margin, min(int(rel_x), w - margin))
            cy = max(margin, min(int(rel_y), h - margin))
            if (cx, cy) != (int(rel_x), int(rel_y)):
                logging.warning(f"⚠️ 输入框点击坐标 ({int(rel_x)},{int(rel_y)}) 越出窗口({w}x{h})，已钳制到 ({cx},{cy})。")
            return cx, cy

        # 【关键前台校验】点击输入框是点"屏幕绝对坐标"。隐身模式下微信可能被遮挡，
        # 若此刻微信不在前台，这个坐标处可能是别的窗口（如本 CLI），点下去会误点外部窗口、
        # 把它提到最前，且粘贴/发送也会打到错误窗口。所以点击前必须确认微信确实在前台。
        if not self._verify_foreground_window():
            logging.error("🚨 安全防线：点击输入框前微信不在前台，中止发送以防误点外部窗口！")
            return False

        # ================= P3 阶段：视觉锚点定位进化 =================
        # 在准备输入前，强制通过特征找图找准真实、动态的输入框并点击聚焦
        input_clicked = False
        if vision_engine and window_rect:
            try:
                import mss
                import numpy as np
                with mss.mss() as sct:
                    # 抓取当前整个微信窗口的图像，用于在其中寻找特征图案（表情图标等）
                    monitor = {
                        "left": window_rect["left"],
                        "top": window_rect["top"],
                        "width": window_rect["width"],
                        "height": window_rect["height"]
                    }
                    img_bgra = np.array(sct.grab(monitor))

                # 开始寻找核心锚点
                anchor_x, anchor_y = vision_engine.find_anchor_position(img_bgra, template_path='data/templates/input_anchor.png')

                # 动态计算输入框坐标！
                # 根据微信 UI 固定的相对距离推算，比如: 输入框中心点 = 表情图标中心点 X 轴向左偏移 100px，Y 轴向下偏移 30px
                # 为了后续便于调优，尝试从配置读取，如果没有则用默认经验值
                offset_x = vision_engine.config.get("anchor_to_input_offset_x", -100)
                offset_y = vision_engine.config.get("anchor_to_input_offset_y", 30)

                real_input_x = anchor_x + offset_x
                real_input_y = anchor_y + offset_y

                # 【关键护栏】P3 算出的坐标若落到左侧联系人列表，坚决丢弃，回退静态坐标，
                # 否则会点到联系人导致切换会话、回复发错人！
                if not _x_in_chat_area(real_input_x):
                    logging.warning(
                        f"🚨 P3 锚点定位结果 X={real_input_x} 落在聊天区左边缘({min_input_x})以左（疑似联系人列表），"
                        f"丢弃该结果，回退静态坐标以防发错人。"
                    )
                else:
                    logging.info(f"📍 P3 视觉锚点定位成功：锚点({anchor_x},{anchor_y}) -> 动态输入框({real_input_x},{real_input_y})")
                    # 开始执行点击输入框的动作重新夺回/确保焦点（钳制进窗口内）
                    cx, cy = _clamp_into_window(real_input_x, real_input_y)
                    self.click_target(window_rect["left"], window_rect["top"], cx, cy)
                    input_clicked = True

            except Exception as e:
                logging.warning(f"⚠️ P3 视觉特征匹配兜底：匹配失败 ({e})，将回退使用静态坐标！")

        # 兜底旧逻辑
        if not input_clicked and fallback_center:
            # 兜底坐标同样要过护栏：万一校准坐标本身有问题，宁可不发也不发错
            if not _x_in_chat_area(fallback_center[0]):
                logging.error(
                    f"🚨 安全防线：静态输入框坐标 X={fallback_center[0]} 也落在联系人列表区（<{min_input_x}），"
                    f"为防止把回复发给错误联系人，中止本次发送！请重新校准输入框坐标。"
                )
                return False
            logging.info(f"📍 使用静态 config 坐标强制点击输入框：{fallback_center}")
            cx, cy = _clamp_into_window(fallback_center[0], fallback_center[1])
            self.click_target(window_rect["left"], window_rect["top"], cx, cy)
            input_clicked = True
        elif not input_clicked:
            logging.error("🚨 安全防线：无法定位输入框（视觉匹配失败且无兜底坐标），中止发送以防盲点错位！")
            return False
        # ==========================================================
        # P1 阶段新增：重新记录鼠标位置作为基准（避免之前 click_target 的移动被误判）
        self._record_mouse_position()

        # 留白时间 0.3 秒，模拟人类目光正在从聊天记录往下看输入框的眼动空隙
        time.sleep(0.3)

        # P1 阶段新增：执行前安全检查 - 检测用户是否在抢夺鼠标
        # （这里只检测用户干预，程序自身的移动会在 click_target 后重置基准）
        try:
            if self._check_mouse_hijack():
                logging.warning("🚨 安全防线：检测到用户干预，等待用户操作完成...")
                if not self._wait_for_user_idle(check_interval=1.0, retry_interval=5.0):
                    logging.warning("⏱️ 安全防线：用户持续操作，取消本次发送。")
                    return False
                logging.info("✅ 安全防线：用户操作已完成，继续发送...")
        except KeyboardInterrupt:
            logging.warning("⚠️ 用户中断操作，取消发送...")
            return False
        except RuntimeError as e:
            if str(e) == "EngineStopped": return False
        except Exception as e:
            logging.warning(f"⚠️ 安全防线：鼠标抢夺检查失败，继续执行 - {e}")

        # P1 阶段新增：执行前安全检查 - 验证焦点窗口
        if not self._verify_foreground_window():
            logging.error("🚨 安全防线：焦点已丢失，中断粘贴操作！")
            return False

        # 核心：整句粘贴（自动备份/恢复剪贴板）
        stream_success = self._type_text(text)
        if not stream_success:
            logging.error("❌ 粘贴失败或中断，取消发送操作")
            return False

        # 如果是辅助模式，只粘贴不发送
        if not auto_send:
            logging.info(f"[物理执行层] 辅助模式 - 内容已粘贴到输入框，等待用户手动发送。字数统计：{len(text)}")
            return True

        # 留白时间 0.4 秒，模拟人类打完字大脑核对内容有没有病句的短暂停顿（强行防风控）
        time.sleep(0.4)

        # P1 阶段新增：发送前最后安全检查 - 验证焦点和鼠标
        try:
            if self._check_mouse_hijack():
                logging.warning("🚨 安全防线：发送前检测到用户干预，等待用户操作完成...")
                if not self._wait_for_user_idle(check_interval=1.0, retry_interval=5.0):
                    logging.warning("⏱️ 安全防线：用户持续操作，取消本次 Enter 发送。")
                    return False
                logging.info("✅ 安全防线：用户操作已完成，继续发送...")
        except KeyboardInterrupt:
            logging.warning("⚠️ 用户中断操作，取消发送...")
            return False
        except RuntimeError as e:
            if str(e) == "EngineStopped": return False
        except Exception as e:
            logging.warning(f"⚠️ 安全防线：鼠标抢夺检查失败，继续执行 - {e}")

        if not self._verify_foreground_window():
            logging.error("🚨 安全防线：焦点已丢失，中断 Enter 发送操作！")
            return False

        # 3. 敲下回车键，让这一切物理发生！
        try:
            self.keyboard.press(Key.enter)
            self.keyboard.release(Key.enter)
        except Exception as e:
            logging.error(f"❌ 回车键操作失败: {e}")
            return False

        logging.info(f"[物理执行层] 整句粘贴 + Enter 发送已完成！字数统计：{len(text)}")
        return True

    def press_escape(self):
        """
        按下 Esc 键，用于从当前聊天界面撤退回到主会话列表。
        """
        self.keyboard.press(Key.esc)
        self.keyboard.release(Key.esc)
        logging.info("👊 物理执行层：已按下 Esc 键，正在撤退回主列表...")

if __name__ == "__main__":
    # 极度危险的独立验证环节（请小心，一旦启动，你的手需要立刻切到你想测试的输入框上！）
    # 它盲打是不看你是谁的哈哈！
    executor = ActionExecutor()
    print("⚠️【极度危险】倒计时 3 秒后程序将强制接管键盘粘贴并敲下回车，请迅速将你的 Windows 窗口切到记事本或某个人的聊天界面上！")
    time.sleep(3)
    executor.send_message("你看得出来这是我编写的机器人强行写入的测试文字吗？[旺柴]")
    print("\n✅ 回车敲击成功，程序安全退出。")
