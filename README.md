# 火花助手（macOS 适配版）

基于 [halfwaystudent/douyin-sparkflow](https://github.com/halfwaystudent/douyin-sparkflow) 的非商业个人适配分支。**原作者声明见 [ATTRIBUTION.md](ATTRIBUTION.md)，许可证见 [LICENSE](LICENSE)，上游贡献者声明见 [NOTICE](NOTICE)。**

> 本项目为非官方第三方项目，与抖音及其关联方无隶属、授权或合作关系。仅供个人非商业使用。

## 这是什么

一个跑在 macOS 本机上的抖音自动化助手，网页控制台地址默认为 `http://127.0.0.1:8787`，菜单栏壳只负责托管进程，不提供原生窗口。

功能：

1. **续火花**：每天按配置给指定好友发私信，维持连续聊天天数。
2. **群聊保活**：按账号配置群聊和周期，定期发一条消息，防止群沉寂。
3. **AI 智能回复**：通过 LLM 自动生成回复，支持静默时段和次数上限。

## 相对上游的主要差异

- 多账号独立配置：发送内容、间隔、时段、群保活设置都按账号覆盖，不再共用一份全局配置。
- 账号主键使用 `account_ref`，抖音号改名不会丢配置与发送记录。
- 群聊保活状态按账号分桶，兼容旧扁平数据迁移。
- 新增 AI 自动回复、进度页、发送设置页、头像代理缓存、系统通知、日志轮转。
- 适配抖音创作者中心新版 DOM：身份卡文本识别、新筛选标签、新会话行结构。
- 浏览器反自动化处理 + 随机化发送节奏 + 强发送确认 + 失败冷却。
- macOS 原生菜单栏壳 + launchd 调度，脱离 Docker / 服务器部署。

## 仓库内容

```text
.
├── ATTRIBUTION.md             原作者与改动声明
├── LICENSE                    PolyForm Noncommercial 1.0.0
├── NOTICE                     上游贡献者声明
├── README.md
├── installer/
│   └── 火花助手.app.zip       macOS 菜单栏壳安装包
└── source/
    ├── app/                   Python 主程序（core / webui / tests / utils / scripts）
    ├── bin/                   调度、群保活、账号浏览器、智能回复等独立脚本
    ├── native/                Swift 菜单栏壳源码
    └── shell/                 遗留 Shell 脚本
```

**不含任何个人数据**：没有 cookies、真实账号、好友/群聊、发送记录、日志、浏览器档案、密钥或 token。源码里的账号名与群名都是占位测试值。

## 运行方式（概要）

1. 解压 `installer/火花助手.app.zip`，把 App 放到 `/Applications` 或 `~/Applications`。
2. 把 `source/` 下的 `app`、`bin`、`native`、`shell` 放到：
   `~/Library/Application Support/DouYinSparkFlow/`
3. 用该目录内的 `venv` 安装 `requirements*.txt` 依赖，并确认 `ms-playwright` 浏览器路径。
4. 打开 App，菜单栏图标会拉起本机网页控制台、扫码登录服务和定时调度器。

## 安全与合规

- 只允许操作你自己拥有或已获明确授权的账号。
- 本项目沿用上游非商业许可，不得商用。
- 自动化操作存在平台风控风险，请自行评估并遵守平台规则。
