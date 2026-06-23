import logging
import sys
import cv2
from typing import List, Dict, Any
from unittest.mock import MagicMock

# [终极兼容补丁] paddlex 里面的无用废弃模块导入太多了！我们根本不用它的这些复杂 RAG 功能，只需要单纯的图像 OCR 文字提取。
# 所以干脆利落地使用 MagicMock 制作假的“海市蜃楼”模块，骗过 Python 的 import 检查，一劳永逸阻止所有 ModuleNotFoundError！
mock_obj = MagicMock()
sys.modules['langchain.docstore'] = mock_obj
sys.modules['langchain.docstore.document'] = mock_obj
sys.modules['langchain.text_splitter'] = mock_obj
sys.modules['langchain.vectorstores'] = mock_obj
sys.modules['langchain.embeddings'] = mock_obj

from paddleocr import PaddleOCR

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

class OCRParser:
    """
    OCR 文本识别与消息解析引擎（V1.5 重构：纯函数化）
    职责单一：识别聊天记录图片中的文字，判断发送方（我/对方/系统），返回当前屏幕可见消息。
    不再维护任何去重状态——去重逻辑统一收口到 engine 层（基于对方消息内容），
    避免"一个函数既读消息又偷偷标记已读"导致的重复回复/吞消息 Bug。
    """
    def __init__(self, confidence_threshold=0.7):
        # 禁用没必要的组件以求最速：不分析文字倾斜（因为微信都是正向的）
        logging.info("组件挂载：正在初始化本地 PaddleOCR 视觉大脑，首次将加载静态推理图库，请稍候...")
        # 既然我们已经回滚到了极其稳定的 2.8.1 长期支持版，我们现在可以重新把静音开关开起来了！
        # 彻底屏蔽掉底层为了汇报引擎参数而吐出的一整屏极其难看的 DEBUG 日志墙。
        self.ocr = PaddleOCR(use_angle_cls=False, lang="ch", show_log=False)
        self.confidence_threshold = confidence_threshold

        # 多模态类型（系统提示字眼），如果遇到了这几个关键词之一，说明发来的不是纯文字
        self.multimodal_keywords = ['[语音]', '[图片]', '[视频]', '[文件]', '[转账]', '[动画表情]', '[位置]']

        # P1 阶段增强：系统提示关键词（这些是微信的系统消息，不是对方发来的真实内容）
        self.system_message_keywords = [
            '会话内容将可能被对方所在的企业存档',  # 企业微信存档提示
            '撤回了一条消息',  # 撤回消息提示
            '你撤回了一条消息',  # 自己撤回消息
            '对方撤回了一条消息',  # 对方撤回消息
            '重新编辑',  # 撤回后重新编辑
            '拍了拍',  # 拍一拍功能
            '敏感词',  # 敏感词提示
            '该消息包含敏感词',  # 敏感词提示
        ]

    def read_contact_name(self, title_img):
        """
        从聊天标题栏截图中提取当前联系人的名字。
        :param title_img: 聊天标题栏区域的截图
        :return: 联系人名字字符串，识别失败返回 None
        """
        if title_img is None or title_img.size == 0:
            return None
        if len(title_img.shape) == 3 and title_img.shape[2] == 4:
            title_img = cv2.cvtColor(title_img, cv2.COLOR_BGRA2BGR)
            
        # 【关键增强】为图像四周添加 15px 的纯白留白（Padding）
        # 防止用户在校准画框时裁切得太贴近文字边缘，导致 OCR 计算文本轮廓时越界而直接放弃整行输出
        try:
            title_img = cv2.copyMakeBorder(title_img, 15, 15, 15, 15, cv2.BORDER_CONSTANT, value=[255, 255, 255])
        except Exception:
            pass
        
        results = self.ocr.ocr(title_img)
        if not results or not results[0]:
            return None
        
        # 长名字可能会被 OCR 引擎在内部切割成多块文字（比如遇到空格或标点）
        # 我们按照 X 坐标（从左到右）将它们强制拼接起来还原完整名字
        elements = results[0]
        elements.sort(key=lambda item: item[0][0][0])
        
        full_text = "".join([el[1][0].strip() for el in elements])
        
        return full_text if full_text else None

    def find_contact_in_list(self, session_img):
        """
        对左侧会话列表截图做 OCR，返回所有识别到的文本及其坐标。
        :param session_img: 左侧会话列表区域的截图
        :return: [(text, center_x, center_y), ...] 列表
        """
        if session_img is None or session_img.size == 0:
            return []
        if len(session_img.shape) == 3 and session_img.shape[2] == 4:
            session_img = cv2.cvtColor(session_img, cv2.COLOR_BGRA2BGR)
        
        results = self.ocr.ocr(session_img)
        if not results or not results[0]:
            return []
        
        items = []
        for el in results[0]:
            bbox, (text, conf) = el
            if conf < 0.6:
                continue
            # 计算该文本块的中心坐标（相对于截图区域）
            cx = sum(p[0] for p in bbox) / 4.0
            cy = sum(p[1] for p in bbox) / 4.0
            items.append((text.strip(), int(cx), int(cy)))
        
        return items

    def _detect_green_bubble(self, bgr_image, bbox) -> bool:
        """
        检测文本所在气泡是否为微信的【绿色气泡】（=我发的）。

        微信自己发的消息是绿色气泡（约 #95EC69），对方是白/灰气泡。
        绿色信号比 X 坐标稳得多，且完全不受消息长短影响——这是区分发件人的最优信号。
        做法：取文本框周围一圈区域，统计绿色像素占比，超过阈值即判定为绿气泡。

        :param bgr_image: 整张聊天区 BGR 图
        :param bbox: 文本框四点坐标 [[x,y],...]
        :return: True=绿气泡(我), False=非绿(对方/未知，交给几何兜底)
        """
        try:
            import numpy as np
            h, w = bgr_image.shape[:2]
            xs = [int(p[0]) for p in bbox]
            ys = [int(p[1]) for p in bbox]
            # 向外扩一圈，把气泡背景纳入采样（文本本身是深色，气泡底色才是绿）
            pad = 6
            x1 = max(0, min(xs) - pad); x2 = min(w, max(xs) + pad)
            y1 = max(0, min(ys) - pad); y2 = min(h, max(ys) + pad)
            if x2 <= x1 or y2 <= y1:
                return False
            roi = bgr_image[y1:y2, x1:x2]
            if roi.size == 0:
                return False

            # 微信绿气泡 #95EC69 ≈ BGR(105, 236, 149)。用 HSV 框定"嫩绿"范围更鲁棒。
            hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
            # 绿色 H 约 35~85，S/V 需较高（排除灰白）
            lower = np.array([35, 60, 120])
            upper = np.array([85, 255, 255])
            mask = cv2.inRange(hsv, lower, upper)
            green_ratio = float(cv2.countNonZero(mask)) / float(mask.size)
            # 气泡底色占采样区相当比例才算数（文字会占掉一部分），8% 是经验阈值
            return green_ratio > 0.08
        except Exception as e:
            logging.debug(f"绿气泡检测失败（忽略，回退几何判断）: {e}")
            return False

    def parse_chat_image(self, bgr_image) -> List[Dict[str, Any]]:
        """
        对截取下来的【聊天记录大区】进行文本提取与解析（V1.5：纯函数，无副作用）。
        返回**当前屏幕上所有可见的消息**（已过滤系统提示/低置信度），按从上到下排序。
        去重交给上层 engine 基于内容判断，本方法不维护任何状态。
        :param bgr_image: 视界模块截取过来的聊天区域 numpy 图片
        :return: [{"text", "sender": "them"/"me", "is_multimodal", "bbox"}, ...]
        """
        if bgr_image is None or bgr_image.size == 0:
            return []

        # [极为关键的通道转换] `mss` 库截屏默认带出透明通道变成 4通道(BGRA)图片
        # 如果不降维成纯 3通道(BGR)，会导致 PaddleOCR/PaddleX 底层数组在进行均值正规化处理(NormalizeImage)时 index out of range 越界崩溃！
        if len(bgr_image.shape) == 3 and bgr_image.shape[2] == 4:
            bgr_image = cv2.cvtColor(bgr_image, cv2.COLOR_BGRA2BGR)

        height, width, _ = bgr_image.shape

        # 开启推理：results[0] 即为该图片的一组二维列表检测结果
        # 数据结构为: [[[[左上x,左上y], [右上x,右上y], [...], [...]], ('文本内容', 置信度分)], ...]
        # 最新版 PaddleOCR(PaddleX) 已经不再需要 cls 参数了
        results = self.ocr.ocr(bgr_image)

        if not results or not results[0]:
            return []

        raw_elements = results[0]
        # 【物理排序】：严格按照文本块的左上角顶点 Y 坐标进行从上往下的时序排列！
        raw_elements.sort(key=lambda item: item[0][0][1])

        parsed_messages = []

        for element in raw_elements:
            bbox, (text, conf) = element

            # 1. 置信度打回：OCR 对于很模糊的头像或者杂乱背景容易幻觉出意义不明的乱码
            if conf < self.confidence_threshold:
                continue

            text = text.strip()
            if not text:
                continue

            # 取矩形四个点的所有 X 坐标，找到它在这个屏幕上的最左侧起点和最右侧终点
            xs = [p[0] for p in bbox]
            min_x = min(xs)
            max_x = max(xs)
            rel_min_x = min_x / width
            rel_max_x = max_x / width

            # 【发件人判断 V1.5：颜色为主 + 几何兜底】
            # 微信自己发的是绿气泡、对方是白/灰气泡——颜色信号比 X 坐标稳得多，
            # 且完全不受消息长短影响，根治"长消息右对齐却被误判成对方"的自言自语 bug。
            left_margin = rel_min_x          # 文本左缘到屏幕左侧的距离（占比）
            right_margin = 1.0 - rel_max_x   # 文本右缘到屏幕右侧的距离（占比）

            # 居中的系统提示（时间/撤回）：两侧都不贴边，且文本较窄
            is_centered = left_margin > 0.2 and right_margin > 0.2
            if is_centered and (rel_max_x - rel_min_x) < 0.55:
                # 又没贴左、又没贴右、还不宽 → 系统时间或撤回提示，跳过
                continue

            if self._detect_green_bubble(bgr_image, bbox):
                # 检测到绿气泡 → 一定是我发的
                sender = "me"
            else:
                # 非绿（白/灰气泡，或深色主题绿色检测失效）→ 用左右边距兜底：谁贴得更紧就是谁发的
                sender = "them" if left_margin <= right_margin else "me"

            # 3. 多模态/异常富文本兜底降级防御判断
            is_multimodal = False
            for keyword in self.multimodal_keywords:
                if keyword in text:
                    is_multimodal = True
                    break

            # P1 阶段增强：系统提示过滤（跳过微信的系统消息）
            is_system_message = False
            for keyword in self.system_message_keywords:
                if keyword in text:
                    is_system_message = True
                    logging.debug(f"🚫 过滤系统提示：{text[:50]}...")
                    break

            # 如果是系统提示，直接跳过，不作为对方的消息处理
            if is_system_message:
                continue

            # 构建正规化消息数据交付给上层调用者（不做任何去重，交给 engine 层）
            parsed_messages.append({
                "text": text,
                "sender": sender,
                "is_multimodal": is_multimodal,
                "bbox": bbox
            })

        return parsed_messages

if __name__ == "__main__":
    # 本地跑通极简独立验证环节
    from window_manager import WindowManager
    from vision import VisionEngine
    import cv2
    import os

    wm = WindowManager()
    if wm.find_window():
        rect = wm.get_window_rect()
        vision = VisionEngine()
        
        chat_rect = vision.config["window"].get("chat_content_rect")
        if not chat_rect or chat_rect == [0,0,0,0]:
            logging.info("请先执行 vision.py 进行校准画框！")
        else:
            logging.info("成功读取聊天区域坐标！正对该区域截图进行极速文本提取测试...")
            chat_img = vision.capture_region(rect, chat_rect)
            
            # 使用自带的降噪与白名单机制识别屏幕内容
            parser = OCRParser(confidence_threshold=0.8)
            new_msgs = parser.parse_chat_image(chat_img)
            
            print("\n=========== 本次截屏识别到的所有可见消息如下 ===========")
            for m in new_msgs:
                tag_color = "🟢" if m['sender'] == 'me' else "🔵"
                text_content = f"⚠️ [需要降级兜底的媒体]" if m['is_multimodal'] else m['text']
                print(f"{tag_color} [{'我' if m['sender'] == 'me' else '对方'}]: {text_content} (原始: {m['text']})")

            print("=====================================================")
            print("说明：parse_chat_image 现为纯函数，返回当前屏幕全部可见消息；去重由 engine 层基于内容判断。\n")
