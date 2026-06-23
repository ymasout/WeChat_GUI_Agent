import time
import logging
import sys
import os
import json

# 压制 PaddleOCR 的 WARNING 日志
logging.getLogger('ppocr').setLevel(logging.ERROR)
logging.getLogger('paddle').setLevel(logging.ERROR)
os.environ['GLOG_minloglevel'] = '2'

from .window_manager import WindowManager
from .vision import VisionEngine
from .ocr_parser import OCRParser
from .agent import AgentBrain
from .action import ActionExecutor
from .wgc_capture import WGCCapturer

logging.basicConfig(level=logging.INFO, format='%(asctime)s - [%(levelname)s] %(message)s')

import queue

log_queue = queue.Queue()

def log(msg):
    """用 print 强制输出日志，不被第三方库吞没，同时输送到界面队列"""
    from datetime import datetime
    ts = datetime.now().strftime('%H:%M:%S')
    log_line = f"[{ts}] {msg}"
    print(log_line, flush=True)
    log_queue.put(log_line)

class WeChatEngine:
    def __init__(self, config_path="data/config.yaml"):
        self.config_path = config_path
        self.wm = WindowManager()
        self.vision = VisionEngine(config_path=self.config_path)
        self.parser = OCRParser(confidence_threshold=0.7)
        self.brain = AgentBrain(config_path=self.config_path)
        self.action = ActionExecutor()
        self.is_running = False
        self.action.set_running_checker(lambda: self.is_running)

        # P1 阶段新增：防鞭尸机制 - 存储每个联系人的最后回复消息哈希
        self.last_replied_hash = {}  # 格式: {contact_name: hash_value}
        self._hash_cache_file_path = "data/reply_hash_cache.json"  # 使用简单字符串，避免 Path 初始化问题
        self._hash_cache_loaded = False  # 标记缓存是否已加载（延迟加载）

        # 读取工作模式配置
        import yaml
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                config = yaml.safe_load(f)
                self.work_mode = config.get('work_mode', 'auto')  # 默认自动模式
                log(f"[工作模式] {'自动' if self.work_mode == 'auto' else '辅助'}")

                # 隐身模式：空闲扫描时不抢占焦点（不激活/不最小化），仅在需要点击时短暂置顶
                self.stealth_mode = bool(config.get('stealth_mode', True))
                # 用户干预等待上限（秒），注入 action 层，避免无限卡死
                max_user_wait = config.get('max_user_wait_seconds', 30)
                self.action.set_max_user_wait(max_user_wait)
                # 不回复的联系人黑名单（官方/系统账号），与配置合并
                self.blocked_contacts = self._init_blocked_contacts(config)
        except Exception as e:
            log(f"[警告] 读取工作模式配置失败，使用默认自动模式: {e}")
            self.work_mode = 'auto'
            self.stealth_mode = True
            self.blocked_contacts = self._init_blocked_contacts({})

        # PrintWindow 后台抓图是否可用（隐身模式下首次扫描会自检，黑图则回退 mss）
        self._use_printwindow = True
        # WGC 后台采集器（隐身模式优先，可抓被遮挡/角落的 GPU 渲染窗口）
        self._wgc = None

    def stop(self):
        """通知引擎准备挂起（在本次循环结束后停止）"""
        self.is_running = False
        log("🔴 引擎收到暂停指令，当前巡逻周期结束后将待机...")
        # P1 阶段新增：停止时保存哈希缓存
        self._save_hash_cache()
        # 停止 WGC 后台采集线程
        if self._wgc is not None:
            self._wgc.stop()
            self._wgc = None

    def _calculate_messages_hash(self, messages: list) -> str:
        """
        计算"对方消息"的内容签名（V1.5）。只取 sender=="them" 文本拼接，不含自己的消息。
        :param messages: parse_chat_image 返回的当前屏幕全部可见消息
        :return: 对方消息拼接后的归一化文本；无对方消息时返回空串
        """
        try:
            them_texts = [m['text'] for m in messages if m.get('sender') == 'them']
            if not them_texts:
                return ""
            # 归一化：去掉空白，降低 OCR 在空格/换行上的抖动影响
            content = "|".join(them_texts)
            return "".join(content.split())
        except Exception as e:
            logging.error(f"❌ 安全防线：计算消息签名失败 - {e}")
            return ""

    def _texts_similar(self, a: str, b: str, threshold: float = 0.9) -> bool:
        """
        判断两段对方消息文本是否"足够相似"（容忍 OCR 抖动）。
        OCR 对同一条消息每次可能差一两个字/标点/emoji，导致精确哈希对不上、
        进而重复回复。改用相似度比对：≥threshold 视为同一批消息。
        """
        if a == b:
            return True
        if not a or not b:
            return False
        try:
            import difflib
            ratio = difflib.SequenceMatcher(None, a, b).ratio()
            return ratio >= threshold
        except Exception:
            return False

    def _check_duplicate_reply(self, contact_name: str, messages: list) -> bool:
        """
        检查是否为重复触发（防鞭尸）。基于对方消息文本**相似度**，容忍 OCR 抖动。
        :return: True 表示重复，应跳过；False 表示新消息，应回复
        """
        try:
            if not contact_name or not messages:
                return False

            # 延迟加载缓存（首次使用时才加载）
            if not self._hash_cache_loaded:
                self._load_hash_cache()

            current = self._calculate_messages_hash(messages)
            if not current:
                return False  # 没有对方消息，不阻止

            last = self.last_replied_hash.get(contact_name)
            if last and self._texts_similar(last, current):
                logging.warning(f"🚨 安全防线：检测到重复触发（防鞭尸，相似度达标），跳过对「{contact_name}」的回复")
                return True

            return False

        except Exception as e:
            logging.error(f"❌ 安全防线：重复检测失败 - {e}")
            return False  # 出错时不阻止

    def _record_reply_hash(self, contact_name: str, messages: list):
        """记录已回复的对方消息文本签名（供下次相似度比对）"""
        try:
            if not contact_name or not messages:
                return

            current = self._calculate_messages_hash(messages)
            if current:
                self.last_replied_hash[contact_name] = current
                logging.debug(f"💾 安全防线：已记录「{contact_name}」的回复签名（{len(current)} 字）")

        except Exception as e:
            logging.error(f"❌ 安全防线：记录签名失败 - {e}")

    def _load_hash_cache(self):
        """P1 阶段新增：从文件加载哈希缓存（延迟加载，避免初始化时递归）"""
        try:
            # 避免重复加载
            if self._hash_cache_loaded:
                return

            # 使用简单的字符串路径，完全避免 Path 对象
            cache_file_path = self._hash_cache_file_path

            # 检查文件是否存在
            try:
                if os.path.exists(cache_file_path):
                    with open(cache_file_path, 'r', encoding='utf-8') as f:
                        self.last_replied_hash = json.load(f)
                    log(f"💾 安全防线：已加载哈希缓存，包含 {len(self.last_replied_hash)} 个联系人记录")
                else:
                    log("💾 安全防线：哈希缓存文件不存在，将创建新缓存")
            except Exception as file_error:
                logging.debug(f"缓存文件检查失败: {file_error}")

            self._hash_cache_loaded = True

        except Exception as e:
            logging.error(f"❌ 安全防线：加载哈希缓存失败 - {e}")
            self.last_replied_hash = {}
            self._hash_cache_loaded = True  # 即使失败也标记为已加载，避免重复尝试

    def _save_hash_cache(self):
        """P1 阶段新增：保存哈希缓存到文件"""
        try:
            # 使用简单的字符串路径，完全避免 Path 对象
            cache_file_path = self._hash_cache_file_path

            # 提取目录部分并确保存在
            cache_dir = os.path.dirname(cache_file_path)
            if cache_dir and not os.path.exists(cache_dir):
                os.makedirs(cache_dir, exist_ok=True)

            # 写入文件
            with open(cache_file_path, 'w', encoding='utf-8') as f:
                json.dump(self.last_replied_hash, f, ensure_ascii=False, indent=2)

            log(f"💾 安全防线：已保存哈希缓存，包含 {len(self.last_replied_hash)} 个联系人记录")
        except Exception as e:
            # 避免在异常处理中触发递归
            try:
                logging.error(f"❌ 安全防线：保存哈希缓存失败 - {str(e)}")
            except Exception:
                pass  # 如果连日志都失败了，就静默处理

    def _interruptible_sleep(self, seconds):
        """可被 stop() 中断的休眠：每秒检查一次 is_running"""
        for _ in range(int(seconds)):
            if not self.is_running:
                return
            time.sleep(1)

    def _init_blocked_contacts(self, config):
        """
        初始化"不回复"联系人黑名单：微信官方/系统账号、各类服务通知号等。
        这些账号发来的是推送通知而非真人对话，自动回复既无意义又可能暴露机器人身份。
        默认内置常见官方号，并与 config.yaml 的 blocked_contacts 合并（用户可扩展）。
        """
        defaults = [
            "微信支付", "微信运动", "微信团队", "微信游戏", "微信公众平台",
            "微信支付有奖发票", "微信收款助手", "微信安全中心", "微信钱包",
            "QQ邮箱提醒", "QQ邮箱", "腾讯新闻", "腾讯视频", "服务通知",
            "订阅号消息", "订阅号", "公众号", "系统消息", "游戏中心",
            "购物订单", "支付宝", "城市服务", "微信运动",
        ]
        try:
            user_blocked = config.get("blocked_contacts", []) or []
            if isinstance(user_blocked, str):
                user_blocked = [s.strip() for s in user_blocked.split(',') if s.strip()]
        except Exception:
            user_blocked = []
        # 去重保序
        merged = list(dict.fromkeys(defaults + list(user_blocked)))
        return merged

    def _is_blocked_contact(self, contact_name):
        """
        判断联系人是否在黑名单中（不回复）。采用包含匹配，兼容 OCR 截断/多余字符，
        例如标题栏识别成"微信支付(2)"也能命中"微信支付"。
        """
        if not contact_name:
            return False
        clean = contact_name.replace('...', '').replace('…', '').strip()
        for blocked in self.blocked_contacts:
            if blocked and (blocked in clean or clean in blocked):
                return True
        return False

    def _close_chat(self, current_contact, session_rect):
        """
        在会话列表中找到该联系人并点击，关闭当前聊天回到列表（防止下轮误判）。
        从原 start() 第 5 步抽出，供正常流程与黑名单跳过流程复用。
        """
        abs_rect = self.wm.get_window_rect()
        if abs_rect and current_contact:
            log(f"🔍 正在会话列表中搜索「{current_contact}」的位置...")
            session_img = self._grab_region(abs_rect, session_rect)
            list_items = self.parser.find_contact_in_list(session_img) if session_img is not None else []

            found = False
            clean_target = current_contact.replace('...', '').replace('…', '').strip()
            for text, cx, cy in list_items:
                clean_text = text.replace('...', '').replace('…', '').strip()
                if (clean_text and clean_text in clean_target) or \
                   (clean_target and clean_target in clean_text) or \
                   (len(clean_target) >= 3 and clean_text.startswith(clean_target[:3])):
                    close_x = session_rect[0] + cx
                    close_y = session_rect[1] + cy
                    log(f"✅ 找到「{current_contact}」在列表中的位置，点击关闭聊天...")
                    self.wm.activate_window()
                    time.sleep(0.2)
                    self.action.click_target(abs_rect['left'], abs_rect['top'], close_x, close_y)
                    found = True
                    break

            if not found:
                log(f"⚠️ 未在列表中找到「{current_contact}」。")
                if not self.stealth_mode:
                    self.wm.minimize_window()
        elif abs_rect:
            log("⚠️ 未识别到联系人名字。")
            if not self.stealth_mode:
                self.wm.minimize_window()

        time.sleep(0.5)

    def _ensure_wgc(self, abs_rect):
        """隐身模式下惰性启动 WGC 后台采集器。返回 True 表示 WGC 可用且已出帧。"""
        if not WGCCapturer.available():
            return False
        if self._wgc is not None:
            return True
        try:
            hwnd = self.wm.window._hWnd if self.wm.window else None
            if not hwnd:
                return False
            target = (abs_rect["width"], abs_rect["height"]) if abs_rect else None
            cap = WGCCapturer(hwnd=hwnd, target_size=target)
            if not cap.start():
                return False
            if not cap.wait_first_frame(timeout=3.0):
                log("⚠️ 隐身抓图：WGC 启动后 3 秒未出帧，尝试其他方式。")
                cap.stop()
                return False
            self._wgc = cap
            log("📸 隐身抓图：WGC 后台采集已就绪（窗口可被遮挡/丢角落，但勿最小化）。")
            return True
        except Exception as e:
            log(f"⚠️ 隐身抓图：WGC 初始化失败 - {e}")
            return False

    def _grab_full(self, abs_rect):
        """
        抓取整个微信窗口的图像。隐身模式抓图优先级：WGC → PrintWindow → mss。
        - WGC：可抓被遮挡/角落的 GPU 渲染窗口（仅不能最小化），不抢焦点。
        - PrintWindow：传统后台抓图，新版微信常返回黑图。
        - mss：截屏幕像素，要求窗口可见、不被遮挡、未最小化。
        :return: 整窗 BGRA numpy 图，失败返回 None
        """
        if self.stealth_mode:
            # 1) WGC 优先
            if self._ensure_wgc(abs_rect):
                img = self._wgc.get_latest()
                if img is not None and not self.wm.is_image_blank(img):
                    return img

            # 2) PrintWindow 兜底
            if self._use_printwindow:
                img = self.wm.capture_window_image()
                if img is not None and not self.wm.is_image_blank(img):
                    return img
                self._use_printwindow = False
                log("⚠️ 隐身抓图：PrintWindow 返回黑图/失败，回退到 mss 截图（请保持微信窗口可见、不被遮挡、不要最小化）。")

        if not abs_rect:
            return None
        # 3) mss 兜底：截取整个窗口区域（依赖屏幕像素，窗口需可见）
        return self.vision.capture_region(abs_rect, [0, 0, abs_rect["width"], abs_rect["height"]])

    def _grab_region(self, abs_rect, offset_rect, full_img=None):
        """
        获取窗口内某区域的图像。隐身模式从整窗图裁剪，否则用 mss 直接截该区域。
        :param full_img: 可选，已抓好的整窗图（避免重复抓图）
        """
        if self.stealth_mode:
            if full_img is None:
                full_img = self._grab_full(abs_rect)
            return self.vision.crop_region(full_img, offset_rect)
        return self.vision.capture_region(abs_rect, offset_rect)

    def _process_messages(self, new_msgs, current_contact, abs_rect):
        """
        共享的「读取 → 判断 → 回复」逻辑。
        首次扫描与蹲守循环复用此方法，避免两段近乎重复的代码。
        :return: 状态码字符串
            'no_them'   - 没有对方发来的新消息（空包弹）
            'duplicate' - 防鞭尸命中，重复消息
            'no_reply'  - 用户持续干预放弃 / 大模型判断无需回复
            'sent'      - 已自动发送
            'assist'    - 辅助模式，草稿已就绪待用户手动发送
        """
        their_msgs = [m for m in new_msgs if m['sender'] == 'them']
        if not their_msgs:
            return 'no_them'

        # P1：防鞭尸检查
        if self._check_duplicate_reply(current_contact, new_msgs):
            return 'duplicate'

        # P1：LLM 生成回复前的用户干预检查（带超时上限，不再无限卡死）
        try:
            if self.action._check_mouse_hijack():
                log("🚨 安全防线：检测到用户干预，等待用户操作完成...")
                if not self.action._wait_for_user_idle(check_interval=1.0, retry_interval=5.0):
                    log("⏱️ 用户持续操作，跳过本次回复，下一轮再试。")
                    return 'no_reply'
                log("✅ 安全防线：用户操作已完成，继续生成回复...")
        except KeyboardInterrupt:
            raise
        except Exception as e:
            log(f"⚠️ 安全防线：LLM 前检查失败，继续执行 - {e}")

        log("🧠 连线大模型...")
        reply_text = self.brain.think_and_reply(new_msgs, current_contact)

        if not (reply_text and "..." not in reply_text[:3]):
            log("🧠 大模型判断无需回复。")
            return 'no_reply'

        log(f"🗣️ 回复：「{reply_text}」")
        auto_send = (self.work_mode == 'auto')
        fallback_center = self.vision.config["window"].get("input_box_center") if self.vision and self.vision.config else None

        # 隐身模式平时不抢焦点，但发送这一刻必须把微信置于前台才能输入。
        # activate_window 返回是否成功置顶；没成功就别发，否则会点到/打到外部窗口（如本 CLI）。
        if not self.wm.activate_window():
            log("⚠️ 微信未能置于前台，跳过本次发送（避免误操作外部窗口），下一轮再试。")
            return 'no_reply'
        time.sleep(0.3)
        abs_rect = self.wm.get_window_rect() or abs_rect

        sent_ok = self.action.send_message(
            text=reply_text,
            auto_send=auto_send,
            vision_engine=self.vision,
            window_rect=abs_rect,
            fallback_center=fallback_center
        )

        # 【关键】只有真正发送/粘贴成功，才记录签名并报告成功；
        # 否则（焦点丢失、用户干预、定位失败等）不记哈希——避免"没发成功却被当成已回复"，
        # 导致后续真消息被防鞭尸误判跳过。
        if not sent_ok:
            log("⚠️ 本次发送未成功（焦点/定位/干预中断），不记录签名，下一轮重试。")
            return 'no_reply'

        # P1：记录已回复的"对方消息签名"。下次扫描时只要对方没发新内容，
        # 签名不变即跳过——不再需要"全量截图标记已读"的副作用 hack（parser 已无状态）。
        self._record_reply_hash(current_contact, new_msgs)

        if auto_send:
            log("✅ 已发送，冷却 3 秒...")
            time.sleep(3)
        else:
            log("✨ 辅助模式：草稿已备好，等待您检阅补充并手动发送...")

        return 'assist' if not auto_send else 'sent'
        
    def start(self):
        mode_banner = "隐身模式（后台扫描，不抢焦点）" if self.stealth_mode else "传统模式（每轮唤醒+最小化）"
        print(f"""
        ========================================================
         微信纯视觉 AI 自动回复助手 (V3核心引擎)
        ========================================================
        [运行须知] 当前：{mode_banner}
        - 隐身模式：请保持微信窗口打开、不要最小化（PrintWindow 失败时还需不被遮挡）
        - 程序每 60 秒扫描一次红点；空闲时不会抢占你的鼠标和窗口焦点
        - 回复后蹲守 15 秒，超时后自动关闭聊天窗口
        - 按 Ctrl+C 随时安全退出
        """)

        session_rect = self.vision.config["window"].get("session_list_rect")
        nav_icon_rect = self.vision.config["window"].get("nav_chat_icon_rect")
        chat_rect = self.vision.config["window"].get("chat_content_rect")
        title_rect = self.vision.config["window"].get("chat_title_rect")

        if not session_rect or not chat_rect or session_rect == [0, 0, 0, 0]:
            log("致命错误：坐标未校准！请先运行 python vision.py 进行画框校准。")
            sys.exit(1)

        log("✅ 所有组件加载完毕，进入主巡逻循环...")

        SCAN_INTERVAL = 60      # 巡逻间隔（秒）
        FOLLOW_UP_TIMEOUT = 15  # 蹲守超时（秒）
        FOLLOW_UP_INTERVAL = 3  # 蹲守内每次 OCR 间隔（秒）
        scan_count = 0
        self.is_running = True

        try:
            while self.is_running:
                # 1. 定位微信窗口（隐身模式下不激活、不抢焦点，仅获取坐标用于截图/裁剪）
                abs_rect = self.wm.get_window_rect()
                if not abs_rect:
                    log("⚠️ 微信窗口未找到，60 秒后重试...")
                    self._interruptible_sleep(SCAN_INTERVAL)
                    continue

                if not self.stealth_mode:
                    # 传统模式：保留旧的强制唤醒行为
                    if not self.wm.activate_window():
                        log("⚠️ 微信窗口未找到，60 秒后重试...")
                        self._interruptible_sleep(SCAN_INTERVAL)
                        continue
                    time.sleep(0.3)
                    abs_rect = self.wm.get_window_rect()
                else:
                    # 隐身模式：窗口若被最小化则无法采集（WGC/PrintWindow/mss 都拿不到），
                    # 先无焦点恢复，再重新取坐标（否则 abs_rect 是 199x34 的最小化残尺寸）。
                    if self.wm.window and self.wm.window.isMinimized:
                        if self.wm.restore_without_activating():
                            abs_rect = self.wm.get_window_rect() or abs_rect
                            log("📂 微信原为最小化，已隐身恢复以便后台抓图（未抢焦点）。")
                            # 窗口刚恢复，旧的 WGC 会话基于残尺寸已失效，重置以重建
                            if self._wgc is not None:
                                self._wgc.stop()
                                self._wgc = None
                        else:
                            log("⚠️ 微信被最小化且恢复失败，本轮跳过，60 秒后重试。")
                            self._interruptible_sleep(SCAN_INTERVAL)
                            continue

                # 2. 扫描红点（隐身模式：一次整窗抓图后裁剪复用；传统模式：分区域截图）
                full_img = self._grab_full(abs_rect) if self.stealth_mode else None
                session_img = self._grab_region(abs_rect, session_rect, full_img=full_img)
                red_dots = self.vision.detect_unread_red_dots(session_img)

                scan_count += 1

                if not red_dots:
                    # 列表区域没看到红点，检查左侧导航栏图标是否有提示
                    if nav_icon_rect:
                        nav_img = self._grab_region(abs_rect, nav_icon_rect, full_img=full_img)
                        nav_red_dots = self.vision.detect_unread_red_dots(nav_img)
                        if nav_red_dots:
                            log("👀 发现侧边栏聊天图标有未读信息（隐藏在下方），执行双击滚动...")
                            nav_cx, nav_cy = nav_red_dots[0]
                            nav_click_x = nav_icon_rect[0] + nav_cx
                            nav_click_y = nav_icon_rect[1] + nav_cy
                            # 双击需要操作物理鼠标，先把微信置于前台
                            self.wm.activate_window()
                            time.sleep(0.3)
                            self.action.double_click_target(abs_rect['left'], abs_rect['top'], nav_click_x, nav_click_y)
                            time.sleep(1) # 等待列表自动滚动完成
                            continue # 直接重新跑一次外循环扫描！

                    if self.stealth_mode:
                        log("🟢 无未读信息。隐身待机 60 秒（不打扰你）。")
                    else:
                        log("🟢 无未读信息。最小化微信，60 秒后再来。")
                        self.wm.minimize_window()
                    self._interruptible_sleep(SCAN_INTERVAL)
                    continue

                # 3. 发现红点！记住点击坐标（后面关闭聊天要用）
                log(f"🎯 发现 {len(red_dots)} 个未读信息！")
                target_cx, target_cy = red_dots[0]
                click_rel_x = session_rect[0] + target_cx
                click_rel_y = session_rect[1] + target_cy

                # 单击打开聊天（需要物理点击，此刻才把微信置于前台）
                self.wm.activate_window()
                time.sleep(0.3)
                abs_rect = self.wm.get_window_rect() or abs_rect
                self.action.click_target(abs_rect['left'], abs_rect['top'], click_rel_x, click_rel_y)
                time.sleep(1.2)

                # 3.5 识别当前聊天的联系人名字（用于后续关闭聊天窗口）
                current_contact = None
                if title_rect:
                    abs_rect = self.wm.get_window_rect()
                    title_img = self._grab_region(abs_rect, title_rect)
                    current_contact = self.parser.read_contact_name(title_img)
                    if current_contact:
                        log(f"👤 识别到当前联系人：「{current_contact}」")
                    else:
                        log("⚠️ 未能识别联系人名字，关闭聊天时将使用原始坐标。")

                # 3.6 黑名单跳过：官方/系统账号（微信支付、QQ邮箱提醒等）不回复，直接关闭聊天
                if self._is_blocked_contact(current_contact):
                    log(f"🚫 「{current_contact}」属于官方/系统账号，跳过回复，直接关闭聊天。")
                    self._close_chat(current_contact, session_rect)
                    log("✅ 聊天窗口已关闭，恢复未读信息扫描。")
                    continue

                # 4. 进入跟踪模式：截图 → 识别 → 回复 → 蹲守
                log("🔁 进入跟踪模式，蹲守 %d 秒..." % FOLLOW_UP_TIMEOUT)
                follow_up_start = time.time()
                assist_mode_triggered = False

                # 第一次扫描聊天内容（复用共享方法处理）
                abs_rect = self.wm.get_window_rect()
                if abs_rect:
                    chat_img = self._grab_region(abs_rect, chat_rect)
                    new_msgs = self.parser.parse_chat_image(chat_img) if chat_img is not None else []

                    try:
                        result = self._process_messages(new_msgs, current_contact, abs_rect)
                    except KeyboardInterrupt:
                        log("⚠️ 用户中断操作，跳过本次回复...")
                        time.sleep(3)
                        continue

                    if result == 'duplicate':
                        log("🔄 检测到重复消息，跳过本次回复，等待新消息...")
                        time.sleep(3)
                        continue
                    elif result == 'no_them':
                        log("⚠️ 空包弹：未提取到对方的新消息。")
                    elif result == 'assist':
                        assist_mode_triggered = True
                        log("⏳ 辅助模式将为您预留 15 秒检查时间，随后自动关闭当前聊天框。")
                        self._interruptible_sleep(15)
                    elif result == 'sent':
                        follow_up_start = time.time()

                # 蹲守循环：每 3 秒扫一次，发现新消息就回复，否则超时退出
                while not assist_mode_triggered:
                    if not self.is_running:
                        break

                    elapsed = time.time() - follow_up_start
                    if elapsed > FOLLOW_UP_TIMEOUT:
                        log(f"⏰ 蹲守超时（{int(elapsed)} 秒），准备关闭聊天窗口。")
                        break

                    remaining = max(0, int(FOLLOW_UP_TIMEOUT - elapsed))
                    log(f"👀 蹲守中... 剩余 {remaining} 秒")
                    time.sleep(FOLLOW_UP_INTERVAL)

                    abs_rect = self.wm.get_window_rect()
                    if not abs_rect:
                        break

                    chat_img = self._grab_region(abs_rect, chat_rect)
                    new_msgs = self.parser.parse_chat_image(chat_img) if chat_img is not None else []

                    try:
                        result = self._process_messages(new_msgs, current_contact, abs_rect)
                    except KeyboardInterrupt:
                        log("⚠️ 用户中断操作，跳过本次回复...")
                        time.sleep(FOLLOW_UP_INTERVAL)
                        continue

                    if result == 'no_them':
                        continue
                    elif result == 'duplicate':
                        log("🔄 蹲守模式：检测到重复消息，跳过本次回复...")
                        time.sleep(FOLLOW_UP_INTERVAL)
                        continue
                    elif result == 'assist':
                        assist_mode_triggered = True
                        log("⏳ 辅助模式将为您预留 15 秒检查时间，随后自动关闭当前聊天框。")
                        self._interruptible_sleep(15)
                        break
                    elif result == 'sent':
                        follow_up_start = time.time()

                # 5. 蹲守结束，在会话列表中找到该联系人并点击关闭聊天
                # （辅助模式现在也将执行关闭聊天，以防随后扫描红点时因未失焦而误关闭）
                self._close_chat(current_contact, session_rect)
                log("✅ 聊天窗口已关闭，恢复未读信息扫描。")

        except KeyboardInterrupt:
            print("\n\n👋 安全退出。")
            if self._wgc is not None:
                self._wgc.stop()
                self._wgc = None
            sys.exit(0)

    # 去除 __main__ 块，交由根目录 main.py 调用
