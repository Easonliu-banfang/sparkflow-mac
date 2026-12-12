<p align="center">
  <img src="docs/images/banner.svg" alt="火花助手 macOS 适配版" width="900">
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-PolyForm%20NC-ff69b4" alt="License"></a>
  <img src="https://img.shields.io/badge/platform-macOS-blue" alt="Platform">
  <img src="https://img.shields.io/badge/python-3.10%2B-yellow" alt="Python">
  <a href="https://github.com/halfwaystudent/douyin-sparkflow"><img src="https://img.shields.io/badge/upstream-halfwaystudent-purple" alt="Upstream"></a>
</p>

# 火花助手（macOS 适配版）

基于 [halfwaystudent/douyin-sparkflow](https://github.com/halfwaystudent/douyin-sparkflow) 的**非商业个人适配分支**。

> **原作者声明**：本项目源自 halfwaystudent 的 DouYinSparkFlow，沿用 PolyForm Noncommercial License 1.0.0。详见 [ATTRIBUTION.md](ATTRIBUTION.md)、[LICENSE](LICENSE) 和 [NOTICE](NOTICE)。本项目无上游作者授权或背书，也不代表上游项目立场。

这是一个跑在 macOS 本机上的抖音自动化助手：菜单栏壳只负责托管进程，真正的操作界面是 `http://127.0.0.1:8787` 的网页控制台。

---

## 为什么做这个分支

上游是面向服务器 / SaaS 部署的项目；这个分支把它改成了**单用户、多抖音账号、本机无人值守运行**的桌面工具。

| 能力 | 上游 | 本适配版 |
| --- | --- | --- |
| 部署形态 | Docker / Server | macOS 菜单栏 App + launchd + 本地网页控制台 |
| 配置粒度 | 全局一份 | 按账号独立覆盖 |
| 账号主键 | `unique_id` 会随改名变化 | `account_ref` 稳定主键 |
| 群聊保活 | 无 | 有，按账号分桶状态 |
| AI 自动回复 | 无 | 有，带静默时段和次数上限 |
| 浏览器反自动化 | 无内置 stealth | 有 `navigator.webdriver` 修正、桌面 UA、自动化参数处理 |
| 抖音新版 DOM | 未跟 | 已适配身份卡文本识别、新版筛选标签与会话行 |
| 发送确认 | 以回执为主 | 页面强确认：输入框清空 + 自己消息出现 + 无失败标记 |
| 个人数据 | 模板示例 | 本仓库不含任何真实 cookies / 账号 / 群聊 / 日志 |

---

## 核心能力

<p align="center">
  <img src="docs/images/channels.svg" alt="三条按账号独立的业务通道" width="900">
</p>

### 1. 好友续火花

- 每账号独立设置发送对象、消息变体、间隔、时段。
- 支持文字与表情混排，`[表情名]` 语法直接发原生表情。
- 目标顺序随机、发送间隔随机，账号启动错峰。
- 好友 uid 绑定与改名对账，改名不丢账本。
- 发送后必须拿到页面强确认才记为成功。

### 2. 群聊保活

- 按账号扫描群列表，状态写入独立的 `state/group-ping.json` 分桶。
- 旧扁平结构首次读取时自动迁移到第一个启用账号。
- `intervalDays`、消息变体、发送窗口都按账号覆盖。
- 失败后有冷却期，避免误判导致同一句话反复发送。
- 兼容旧版「群消息」标签和新版「群聊」筛选标签。

### 3. AI 智能回复

- 只处理最后一条来自对方的会话，已回复的不重复回。
- 可限定好友 / 群聊 / 两者，按账号或昵称指定目标。
- LLM 生成一到两句口语回复，带静默时段与每日次数上限。
- 默认关闭，必须显式开启；`--dry-run` 只生成不发送。
- 借钱、转账、验证码、隐私、约见等关键词拦截。

---

## 运行架构

<p align="center">
  <img src="docs/images/architecture.svg" alt="运行架构图" width="900">
</p>

- `火花助手.app`：Swift 菜单栏壳，无窗口，只负责拉起与保活后台进程。
- `app/main.py --web`：FastAPI 网页控制台，默认 `8787`。
- `app/login_desktop_server.py`：扫码登录服务，默认 `18090`。
- `bin/scheduler.py`：由 launchd 每 300 秒唤醒，判断发送窗口、间隔和巡查时间。
- `core/`：业务核心，包括浏览器、好友、群聊、登录、巡查、发送状态与通知。
- `bin/`：可独立运行的调度、群保活、账号浏览器、智能回复脚本。
- `state/`：运行时状态、浏览器档案、头像缓存。本仓库不包含这些内容。

---

## 界面预览

以下为**上游项目演示截图**，不是本机账号数据；亮/暗主题均来自上游示例资源。

<table>
  <tr>
    <td align="center"><b>亮色主题</b><br><img src="docs/images/demo-light.png" alt="亮色主题演示" width="480"></td>
    <td align="center"><b>暗色主题</b><br><img src="docs/images/demo-dark.png" alt="暗色主题演示" width="480"></td>
  </tr>
</table>

---

## 仓库结构

```text
.
├── ATTRIBUTION.md              原作者、许可证与本分支改动声明
├── LICENSE                     PolyForm Noncommercial License 1.0.0
├── NOTICE                      上游贡献者声明
├── README.md
├── docs/
│   └── images/                 架构图、通道图、演示截图
├── installer/
│   └── 火花助手.app.zip        macOS 菜单栏壳安装包
└── source/
    ├── app/                    Python 主程序：core / webui / tests / utils / scripts
    ├── bin/                    调度、群保活、账号浏览器、智能回复
    ├── native/                 Swift 菜单栏壳源码
    └── shell/                  遗留 Shell 脚本
```

**不包含任何个人数据**：没有 cookies、真实账号、好友、群聊、发送记录、日志、浏览器档案、密钥或 token。源码中的账号名与群名均为占位测试值。

---

## 快速开始

1. 解压 `installer/火花助手.app.zip`，把 `火花助手.app` 放到 `/Applications` 或 `~/Applications`。
2. 把 `source/` 下的 `app`、`bin`、`native`、`shell` 放到：
   `~/Library/Application Support/DouYinSparkFlow/`
3. 在该目录准备 Python 虚拟环境并安装 `app/requirements*.txt` 依赖。
4. 确认 `ms-playwright` 浏览器路径；脚本启动时会用到 `PLAYWRIGHT_BROWSERS_PATH`。
5. 打开 App，菜单栏出现火焰图标后，浏览器访问 `http://127.0.0.1:8787`。
6. 在网页控制台扫码登录账号，再去「发送设置」按账号配置续火花和群保活。

---

## 配置要点

配置运行时写在 `~/Library/Application Support/DouYinSparkFlow/app/config.json`，本仓库只提供安全的 `config.example.json`。

| 配置节 | 作用 |
| --- | --- |
| `sendStrategy` | 全局续火花默认：消息变体、间隔、打乱顺序、账号错峰 |
| `accountSettings` | 按账号覆盖；只存覆盖值，没写的键回落全局默认 |
| `groupPing` | 群保活全局默认与旧版兼容段 |
| `dailySendWindow` | 每日发送窗口与调度间隔 |
| `autoReply` | LLM 回复：模型、提示词、静默时段、次数上限、关键词 |
| `notifications` | Telegram / 钉钉 / 企微 / 通用 Webhook |

两条重要约定：

- **空列表 = 显式清空**。用户把内容全删掉就是想用默认模板，`messageVariants: []` 会覆盖全局值。
- **账号键 = `account_ref`**。抖音号会改名，不能拿 `unique_id` 当持久化键。

---

## 安全与合规

- 只允许操作你自己拥有或已获得明确授权的账号。
- 本项目为非官方第三方项目，与抖音及其关联方不存在隶属、授权、赞助或合作关系。
- 自动化操作存在平台风控风险，请自行评估并遵守平台规则与适用法律。
- 本项目沿用上游的 **PolyForm Noncommercial License 1.0.0**，不得用于收费服务、商业运营、商业账号管理、营销推广或客户代运营。
- 源码不携带任何登录凭证；首次运行会在本机自行创建所需数据文件，请自行保管并不要提交到 Git。

---

## 与原项目的关系

- 上游：<https://github.com/halfwaystudent/douyin-sparkflow>
- 原作者：[halfwaystudent](https://github.com/halfwaystudent)
- 上游贡献者声明：[NOTICE](NOTICE)
- 本分支基于上游 2026-10-23 前后的代码，后续改动见 [ATTRIBUTION.md](ATTRIBUTION.md)。

感谢上游作者把项目开源。这个分支只是把它改成更适合个人 macOS 日常使用的样子。
