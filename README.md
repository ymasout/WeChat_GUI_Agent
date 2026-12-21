# 微信 GUI Agent

在 Windows 上陪着桌面版微信工作的个人助手。它不接入微信协议，也不做内存注入：把微信窗口拉到前台，截屏找未读红点，用本地 OCR 读出文字，交给兼容 OpenAI 接口的大模型生成回复，再通过模拟键鼠把文字打进输入框。

> **WeChat GUI Agent** is a personal Windows desktop assistant. It screenshots the WeChat window, reads chats with local OCR, asks an OpenAI-compatible model for a reply, and types that reply with simulated keyboard and mouse input.

适合希望在自己的电脑上、用自己的微信客户端试用自动或半自动回复的人。它不是服务端机器人，也不能在没有图形界面的环境里运行。

---

## 功能

当前代码里已经接上的能力：

- **未读扫描。** 约每 60 秒唤醒一次微信，在会话列表里用 HSV 找红色未读圆点。列表里没有红点时，会再看最左侧导航栏的聊天图标；图标上有红点就双击，试图把藏在下方的会话滚出来。扫完没有未读就最小化微信。
- **读消息。** 用 PaddleOCR 识别聊天标题（联系人名字）和聊天内容。按文字块贴左还是贴右区分「对方 / 自己」，居中的短文本当作系统时间丢弃。低于置信度阈值的结果丢弃。
- **只回复对方的新内容。** 同一屏内容用「最近上下文 + 发送方 + 文本」做 MD5，避免把已经看过的句子再回一遍。自己发出的文字不会触发回复。
- **大模型回复。** 使用 `openai` SDK 的 Chat Completions。支持在界面里保存多套模型配置并指定当前使用的一套。可为不同联系人套用不同人设，也可用别名把多个人绑到同一条配置上。
- **两种工作模式。** `auto` 逐字粘贴后按 Enter 发送；`assist` 只把草稿粘进输入框，预留约 15 秒后关闭当前聊天，由人自己发出去。
- **本地记忆。** 按联系人名把对话写入 `data/memory.db`（SQLite）。默认取最近 20 条作为上下文，每个联系人最多保留 100 条。内容默认做 Base64 混淆，这不是加密。
- **几道安全检查。** 回复前比对上次已回复内容的哈希；模型输出里出现转账、密码、身份证、退款等高危词时，换成固定的兜底话术；粘贴和回车前检查前台窗口是否仍是微信，并在鼠标大幅跳动时等待用户停手。
- **桌面控制台。** `python main.py` 打开无边框 pywebview 窗口（默认 360×700，可缩放），标题为「WeChat.AI 控制台」。底部三个页：监控、配置、人设。

仓库里**还没有**实现、只出现在规划文档中的部分：RAG / 向量知识库、`data/contacts.yaml`、`data/knowledge/`、贝塞尔鼠标轨迹、作息时间墙、深色模式、跨平台微信客户端。`core/anti_risk.py` 目前是空类，引擎没有引用它。

## 它怎么跑一轮

1. 启动时加载 `data/config.yaml`。会话列表或聊天区域缺失，或会话列表仍是 `[0, 0, 0, 0]` 时，工作线程执行 `sys.exit(1)` 并结束自身。
2. 找到标题为「微信」的窗口（精确匹配失败时，会接受标题含「微信」且长度小于 10 的窗口），必要时用一次 Alt 键配合置前。
3. 截取会话列表，找未读红点。没有则检查导航栏图标，或最小化并休眠 60 秒。休眠每秒看一次停止标志。
4. 单击最靠上的红点，打开会话，OCR 标题栏得到联系人名。
5. OCR 聊天区。若有对方的新消息，且和该联系人上次已回复的内容哈希不同，就调用模型。
6. 自动模式发送后冷却 3 秒，再整屏 OCR 一次，把当前屏幕内容记成已读。然后进入蹲守：最多约 15 秒，每 3 秒再看一次，只处理对方的新消息。
7. 蹲守结束（或辅助模式等满 15 秒）后，在会话列表里按名字找这个联系人并点击，用来关掉聊天。找不到名字或对不上列表时，改为最小化微信。

界面上的「停止」会把 `is_running` 置为假。可中断休眠和蹲守循环会很快退出；正在进行的 OCR 或网络请求要等这次调用返回。停止时会把防重复哈希写到 `data/reply_hash_cache.json`。直接关窗口不一定会走到这段保存逻辑。

## 目录

```text
/
├── main.py                 # 控制台入口，pywebview 与 AppApi
├── calibrate.py            # 命令行坐标校准
├── requirements.txt
├── core/
│   ├── engine.py           # 主循环
│   ├── window_manager.py   # 找窗口、置前、最小化、DPI
│   ├── vision.py           # mss 截屏、红点、交互校准
│   ├── ocr_parser.py       # PaddleOCR、归属判断、去重
│   ├── agent.py            # 模型、人设、输出风控、记忆读写
│   ├── action.py           # 鼠标点击与逐字粘贴
│   ├── memory_manager.py   # SQLite 记忆
│   └── anti_risk.py        # 占位，未被引擎使用
├── data/
│   └── config.example.yaml # 配置模板（个人 config.yaml 不入库）
└── ui/
    ├── index.html
    ├── css/main.css
    └── js/app.js
```

更细的开发记录在 `ARCHITECTURE.md`、`Development Guide.md`、`README_STRUCTURE.md` 和 `CHANGELOG.md`。这几份文档写于不同阶段，其中窗口尺寸、校准步数、RAG、防风控模块的描述，有的已经和当前代码不一致。以本文件和源码为准。

## 运行环境

| 项目 | 实际情况 |
| --- | --- |
| 系统 | 面向 **Windows 桌面版微信**。窗口管理使用 `ctypes.windll` 和可选的 `pywin32`，没有 macOS / Linux 适配。 |
| 微信外观 | 校准说明和配置模板都要求客户端保持**浅色模式**。红点检测写死了一组红色 HSV 范围，深色主题下会失效。 |
| Python | 仓库没有锁定版本。`Development Guide.md` 建议 Python 3.10 及以上。 |
| 图形界面 | `pywebview`。更新日志写明使用 WebView2 渲染。仓库没有写 WebView2 的安装步骤。 |
| 屏幕 | 坐标是相对微信窗口左上角的偏移。改窗口大小、缩放或换显示器后需要重新校准。程序启动时会尝试把进程设为 Per-Monitor DPI Aware。 |

## 依赖

`requirements.txt` **没有锁定版本**，列出的包是：

`pygetwindow`、`pyautogui`、`pynput`、`opencv-python`、`mss`、`paddleocr`、`paddlepaddle`、`langchain`、`chromadb`、`openai`、`pyyaml`、`python-dotenv`，以及仅在 Windows 上的 `pywin32`。

和代码对得上、但**没有写进** `requirements.txt` 的直接依赖：

- `pywebview`：`main.py` 用来开窗口
- `pyperclip`：`core/action.py` 用来逐字粘贴

`langchain`、`chromadb` 在业务代码里没有被当作知识库使用。`core/ocr_parser.py` 用假模块挡住了 Paddle 相关导入对 `langchain.*` 的依赖。`chromadb` 在仓库中没有 import。

`core/vision.py` 还 `import numpy`。`numpy` 通常会随 `opencv-python` 装上，但没有单独列在 `requirements.txt` 里。

OCR 初始化注释写的是按 PaddleOCR 2.x 接口调用（注释中提到 2.8.1 的 `use_angle_cls`、`show_log`）。`requirements.txt` 没有把 PaddleOCR 钉在这个版本上，装到不兼容的大版本时可能会在启动引擎时失败。第一次初始化 PaddleOCR 时会加载推理模型，耗时会比较长。

## 安装

在 Windows 上，于仓库根目录执行：

```bat
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
pip install pywebview pyperclip
```

先准备配置文件，再启动界面。`main.py` 一启动就会读取 `data/config.yaml`；文件不存在时进程会在打开窗口之前失败。

```bat
python calibrate.py
python main.py
```

`calibrate.py` 发现没有 `data/config.yaml` 时，会从 `data/config.example.yaml` 复制一份，然后要求微信窗口已经打开，并弹出 OpenCV 画框。

也可以手动复制：

```bat
copy data\config.example.yaml data\config.yaml
```

手动复制后坐标仍是空的，需要再跑校准，或在控制台「配置」页点「一键校准坐标」。

## 配置

个人文件不要提交。`.gitignore` 已经忽略：

| 路径 | 内容 |
| --- | --- |
| `.env` | 旧版模型密钥的回退位置 |
| `data/config.yaml` | 坐标、模型、人设等 |
| `data/reply_hash_cache.json` | 每个联系人上次已回复内容的哈希 |
| `data/memory.db` | 本地对话记忆 |

### 坐标

交互校准一共 **4** 步，都是相对微信窗口的区域，确认键是回车或空格，按 `C` 重画：

1. 左侧会话列表 → `window.session_list_rect`
2. 右侧聊天内容 → `window.chat_content_rect`
3. 底部输入框（程序保存的是这块区域的中心点）→ `window.input_box_center`
4. 聊天标题栏 → `window.chat_title_rect`

界面文案仍写着「弹出 3 个窗口」，和 `core/vision.py` 的实际 4 步不一致。

`window.nav_chat_icon_rect` **不在**这 4 步里。模板默认值是 `[0, 50, 87, 100]`。微信布局和这个默认值对不上时，只能自己改 `config.yaml`。

`input_box_center` 会写入配置，并被界面用来判断「是否已经校准」，但发送消息的代码**不会**去点击这个点。回复是直接往当前焦点里逐字粘贴的。

### 模型

优先读 `config.yaml` 里的 `models` 和 `current_model_id`。模板里已经有一条 `deepseek_default`，因此只要这份结构还在，大脑就不会去读下面的环境变量。

界面「配置 → AI 模型」可以增删改，并在监控页切换当前模型。预设提供商和写入的默认值如下（自定义提供商才需要自己填 URL 和模型名）：

| 提供商 | 界面写入的模型名 | Base URL |
| --- | --- | --- |
| `deepseek` | `deepseek-chat` | `https://api.deepseek.com/v1` |
| `openai` | `gpt-4` | `https://api.openai.com/v1` |
| `gemini` | `gemini-pro` | `https://generativelanguage.googleapis.com/v1beta` |
| `zhipu` | `glm-4` | `https://open.bigmodel.cn/api/paas/v4` |
| `moonshot` | `moonshot-v1-8k` | `https://api.moonshot.cn/v1` |
| `custom` | 自填 | 自填，须以 `http://` 或 `https://` 开头 |

调用端只有 OpenAI SDK 这一种。某个预设地址是否真能通，取决于它是否提供兼容的 Chat Completions 接口；代码没有为 Gemini 等单独写客户端。DeepSeek 和 OpenAI 的 Key 会被要求以 `sk-` 开头。至少要留一条模型配置，不能全部删光。

只有在没有可用的 `models` + `current_model_id` 时，才会回退到旧配置，优先级是环境变量，然后是 `llm` 段：

| 变量 | 含义 |
| --- | --- |
| `LLM_API_KEY` | API Key |
| `LLM_BASE_URL` | Base URL |
| `LLM_MODEL` | 模型名，缺省 `deepseek-chat` |

`main.py` 的 `update_env` 会把这三项写进项目根目录的 `.env`。按当前模板启动时，回复走的是 `models` 里的 Key，只填 `.env` 不会生效。

模型请求参数写死在 `core/agent.py`：`temperature=0.7`，`max_tokens=1024`。调用失败时返回 `...`，引擎看到回复开头是 `...` 就不会发送。

**改完模型或人设后要完全退出再运行 `python main.py`。** 这两部分在 `AgentBrain` 初始化时读入，界面保存只会改 YAML，不会换掉已经创建的客户端。工作模式是例外，见下一节。

### 工作模式

`work_mode`：`auto`（默认）或 `assist`。监控页的开关会立刻改到正在运行的引擎上，也会写回配置文件。

### OCR 与防风控配置项

模板和界面里有这些字段，界面「保存配置」会写回 YAML：

| 字段 | 模板默认 | 引擎是否使用 |
| --- | --- | --- |
| `ocr.confidence_threshold` | `0.7` | 不读。聊天内容解析写死 `0.7`。在会话列表里搜联系人时另用 `0.6`。标题栏读名字没有置信度过滤。 |
| `anti_risk.global_typo_rate` | `0.02` | 不读。逐字输出里的手误概率写死为 `0.02`。 |
| `anti_risk.sleep_hours` | `00:00-07:00` | 不读。没有作息暂停。 |

界面校验：置信度须在 0 到 1，错别字率须在 0 到 0.2，睡眠时段须匹配 `HH:MM-HH:MM`。这些校验只决定能不能保存，不改变上面的运行行为。

### 人设

配置段是 `contacts_personas`。匹配顺序：

1. 联系人名精确命中某条配置
2. 命中某条配置的 `aliases`（逗号分隔的字符串，或字符串列表）
3. 去掉空格、连字符和下划线后，按包含关系做模糊匹配
4. 用 `default.system_prompt`，若默认人设也没有正文，则用 `core/agent.py` 里的内置提示词

条目可以写自己的 `system_prompt`，也可以用 `persona_template` 指向 `contacts_personas.templates` 里的模板。`enabled: false` 的条目会退回默认人设。

控制台「人设」页可以管理模板和联系人，并编辑默认人设。内置模板（商务专业、轻松随意、温暖关怀、客服服务、技术极客、学术专业、幽默搞笑、简洁高冷、文艺青年、热情开朗、谦虚低调、领导权威）定义在 `main.py` 的 `get_persona_templates()` 里，不在 YAML 模板文件中。用户自己添加的模板存在 `contacts_personas.templates`。

人设名称必填；不用模板时必须有 Prompt。描述最长 200 字，Prompt 最长 5000 字。不能删除名为 `default` 的人设。

### 记忆

`memory` 段**没有**写进 `config.example.yaml`。不写这个段时，代码使用：

| 键 | 默认 | 是否从配置读取 |
| --- | --- | --- |
| `memory.db_path` | `data/memory.db` | 是 |
| `memory.enable_encryption` | `true`（Base64） | 是 |
| 每联系人保留条数 | 100 | 否，写死在 `MemoryManager` |
| 送给模型的历史条数 | 20 | 否，写死在 `think_and_reply` |

记忆初始化失败时，回复仍会继续，只是没有历史。存进去的是风控替换之后的文本。

## 使用

1. 打开桌面版微信，窗口可见，使用浅色模式。不要让别的窗口挡住它；程序自己会周期性把微信拉到前台并可能把它最小化。
2. 完成坐标校准。
3. 在「配置」里添加可用的模型 Key，保存后**重启** `python main.py`。
4. 按需要在「人设」里改默认提示词或联系人。改完同样要重启进程才会进入回复链路。
5. 在「监控」确认当前模型和「自动 / 辅助」，再点「启动」。
6. 运行中尽量不要抢鼠标。相邻两次检查之间位移超过约 50 像素时，执行层会停下来，大约每秒看一次鼠标，直到约 1 秒内的位移小于 10 像素；大约每 5 秒打一行仍在等待的日志。粘贴过程中如果前台不再是微信，这次发送会中止。
7. 用监控页的「停止」结束循环。停止时会把防重复哈希写入磁盘。右上角关闭按钮只销毁窗口，没有调用引擎的 `stop()`。引擎启动时打印的说明里写了 Ctrl+C，但控制台主线程上的 Ctrl+C 没有接到这套停止逻辑上。

辅助模式适合先看草稿。自动模式会真实发出去，请只在愿意让程序代发的会话上使用。

多模态消息不会单独走一条固定回复。OCR 若认出 `[语音]`、`[图片]`、`[视频]`、`[文件]`、`[转账]`、`[动画表情]`、`[位置]`，会把这条标成媒体，并在送给模型的文本末尾加一段说明，让模型表示当前设备处理不了。内置人设也要求遇到 `[图片]`、`[语音]` 时改口要文字。

输出风控在 `core/agent.py`，命中即整段替换，不会只删掉那个词。词表包括：转账、汇款、打钱、付款、支付、密码、验证码、账号、登录、身份证、身份证号、证件号、退款、退钱、退货、赔偿、赔款、保证、担保、承诺、合同、协议、签约。

另外会丢掉含有这些字样的 OCR 行：企业会话存档提示、撤回、重新编辑、拍了拍、敏感词。

## 安全与限制

程序会移动系统鼠标、占用剪贴板并敲击键盘。逐字粘贴会不断覆盖剪贴板，**没有**备份或恢复用户原来的剪贴板内容。点击是直接改鼠标坐标，不是曲线移动。

自动发送依赖「当前前台仍是微信」以及 OCR 认对的联系人。焦点检查失败时这一次会停，但窗口标题匹配较宽（标题里带「微信」即可），不能当成绝对不会发错人。

防重复哈希只在 `stop()` 时写入磁盘。进程被强行结束、或只关窗口而没有点停止时，下次启动可能还没有这份缓存。屏幕级去重（`processed_hashes`）只活在内存里，重启后清空。

Base64 只是避免数据库里直接看到明文，任何人都可以解码。`data/memory.db` 和 `data/config.yaml` 里的 API Key 都在本机，请自己保管。

界面能配的 OCR 阈值、错别字率和睡眠时段目前不影响主循环，见上文表格。导航栏图标区域使用模板默认值。未校准就点启动时，引擎工作线程会执行 `sys.exit(1)`。这次调用发生在非主线程，结束的是该工作线程，不是一条单独写好的「关闭整个窗口」流程。日志会提示去运行 `python vision.py`，那句话已经过时，实际入口是 `python calibrate.py` 或界面里的一键校准。

这是对微信桌面界面的自动化操作，可能影响账号使用体验，也可能和平台规则冲突。仓库没有单独的合规说明。请只用于自己的客户端，并理解自动模式发出的内容会以你的身份出现在聊天里。

仓库中没有自动化测试、CI、打包脚本或容器配置。也没有 `LICENSE` 文件。

## 开发

没有测试框架。各模块文件末尾的 `if __name__ == "__main__"` 是手工探活，不是测试套件。下面的命令都假设当前目录是仓库根目录：

| 命令 | 会做什么 |
| --- | --- |
| `python core/memory_manager.py` | 在当前目录写 `test_memory.db`，跑完尝试删除 |
| `python core/window_manager.py` | 查找并激活本机微信窗口 |
| `python core/vision.py` | 校准并截一张会话列表看红点。配置路径写死为当前目录下的 `config.yaml`，不是 `data/config.yaml` |
| `python core/ocr_parser.py` | 截取聊天区并打印识别结果，依赖本机微信，同样默认去找当前目录的 `config.yaml` |
| `python -m core.agent` | 用 `data/config.yaml` 真的请求一次模型。不要用 `python core/agent.py`，文件里是包内相对导入 |
| `python core/action.py` | **会在 3 秒后接管键盘，向当前焦点粘贴文字并回车。** 不要在有未保存内容的窗口上运行 |

`core/vision.py` 和 `core/ocr_parser.py` 的 `__main__` 按同目录模块导入（`window_manager`、`vision`），和包里的相对导入不是同一条路径。直接执行这两个文件时，Python 会把 `core/` 放进模块搜索路径，因此从仓库根目录运行可以完成导入，但读不到 `data/config.yaml`。

日志同时 `print` 到启动 `main.py` 的终端，并放进队列供界面拉取。监控页在引擎运行时大约每 400 毫秒取一次日志，就绪后另有约 1 秒的轮询。

PaddleOCR 的 `ppocr` / `paddle` 日志在引擎里被压到 ERROR，并设置了 `GLOG_minloglevel=2`。
