# 更新记录

## 2026-12-13 · 本机适配版同步更新

本次同步 14 个源码文件，新增 946 行、删除 30 行。没有改动本机软件与隐私数据，没有上传 cookies、账号、群聊、发送记录、日志或浏览器档案。

### 浏览器与页面适配

- `source/app/core/browser.py`
  - macOS 下启动 Chromium 时追加 `--test-type`，压掉 `--no-sandbox` 带来的“不受支持的命令行标记”黄条。
  - 会话行选择器补齐新版 DOM：普通 `li`、带昵称节点的 `[class*="semi-list-item"]`、`[role="list-item"]`（带连字符）以及兜底 `[role="list-item"]`，避免整列表匹配不上。
- `source/app/core/friends.py`
  - 新增 `_first_locator_with_rows()`：虚拟列表节点 detached 时，不再因 `is_visible` 抛错而误判“好友列表不可用”。
  - 好友列表就绪判定和读取循环都加了“有行即可”的兜底。
  - 新增 `chat_ui_version()`：识别当前是新版还是旧版私信界面。
  - 新增 `chat_emoji_available()`：探测当前界面有没有表情面板。
- `source/app/login_desktop_server.py`
  - 非 Linux 平台启动登录浏览器时追加 `--test-type`，同样是为压掉黄条。

### 巡查与登录检测

- `source/app/core/patrol.py`
  - 新增 `state/patrol-progress.json` 进度文件，以及 `write_progress()` / `progress_stage()`，逐账号、逐阶段写进度。
  - `_inspect_once()` 在每个阶段写进度：启动浏览器、打开私信页、读好友列表。
  - 巡查时顺手探测并持久化 `chat_ui_version` 和 `chat_emoji_supported`。
  - 登录确认成功后调用 `clear_login_health()`，清掉“好友列表不可用 / 页面崩溃”等连带失败，避免“已经登录却一直暂停发送”。
  - `select_accounts()` 新增 `include_disabled`；常规巡查也会检测已停用账号，避免登录状态长期停留在旧结论。
  - `run_patrol()` 写开始、逐账号完成、最终结束进度；异常不会中断其他账号。

### 发送主链路

- `source/app/core/tasks.py`
  - `locate_chat_input()` 补齐多个输入框选择器，改为 25 秒内循环重试，并新增 `attached + 鼠标点击 + focus` 兜底，解决旧版界面输入框“存在但判定不可见”的问题。
  - 新增 `click_send_button()`：某些页面吞掉 Enter 时，点击“发送”按钮兜底，再重新确认发送结果。
  - `_first_non_empty_locator()` 增加宽松匹配兜底，避免虚拟列表 detached 导致整轮失败。
  - 新增 `_click_friend_row()`：按昵称重新定位好友行，而不是直接点击可能已失效的元素；点击后确认输入框出现。
  - 新增 `_first_locator_with_rows()`，好友列表就绪判定支持宽松匹配。
  - `scroll_and_select_user()` 改用 `_click_friend_row()`，点不开就跳过，不再静默失败。
  - 临时账号失败冷却优先使用账号自己的 `retryAfterMinutes`，没配才用全局默认值。
  - 新增 `_retry_ready()`：今天失败过的目标按“上次失败 + 重试间隔”重新变为待发，而不是一直躺在队列里。
  - `_select_due_targets()`：失败目标到期后进入 due 列表。
  - `_prepare_active_users_for_run()`：“没到点就不开浏览器”的优化只对定时轮生效；手动补发/兜底轮照常预检。
  - `_append_streak_run_report()`：`message_history` 的 key 是 `targetRef`，补上按 `target_refs` 查找，避免本轮目标全被判成“没碰过”。
  - 旧版界面没有表情面板时跳过表情消息，不再等到点击阶段报错。
  - Enter 未确认时自动点“发送”按钮并重新确认。

### 网页控制台

- `source/app/webui/app.py`
  - 账号发送块暴露 `chat_emoji_supported`。
  - `next_run_label()` 改为按失败重试时间和账号 `sendAt` 计算下一步，显示“立即重试 / HH:MM 重试 / 下一轮调度（5 分钟内）”。
  - 新增 `patrol_status_snapshot()`：展示每个账号最近巡查时间、结论、登录判定。
  - 登录告警只依据最终登录判定 `logged_out`，并跳过已停用账号，避免误报“请重新登录”。
  - `retry_friend_count` 改为按每个账号分别统计，不再用总数减群数。
  - 新增 `GET /api/patrol/progress` 和 `GET /api/patrol/status`。
  - 账号浏览器状态接口返回失败原因，前端不再静默卡住。
- `source/app/webui/static/app.css`
  - 表情按钮不可用时显示说明样式。
  - 新增登录检测进度条样式：固定底部、逐阶段步骤、响应式、减少动态效果偏好支持。
- `source/app/webui/static/app.js`
  - “打开浏览器”改为轮询状态接口，最多 30 秒，显示已打开 / 被占用 / 启动失败。
  - 新增登录检测进度轮询：逐账号逐阶段显示，结束后自动刷新页面。
- `source/app/webui/task_progress.py`
  - 运行级状态显示中文标签：完成、异常结束、跳过：已有任务在运行 / 无启用账号 / 无可用账号。
  - 没有目标名的运行级记录显示“（整轮）”，不再写“未命名目标”。
- `source/app/webui/templates/accounts.html`
  - 浏览器按钮带上状态接口地址。
  - 加入登录检测进度卡片。
- `source/app/webui/templates/base.html`
  - 静态资源缓存版本号更新到 `20261213-4`。
- `source/app/webui/templates/send_settings.html`
  - 账号抖音界面不支持表情时隐藏“加表情”按钮，显示“表情不可用”。

### 独立脚本

- `source/bin/group_ping.py`
  - `intervalDays <= 1` 改为按自然日判断：昨天发过、今天还没发就算到期，避免“设了一天一次却没动”。
- `source/bin/scheduler.py`
  - 新增 `needs_task_run()`：没到发送时间、也没有待重试目标时直接跳过，不再每 5 分钟启动进程和做浏览器预检。
  - 账号级失败 `account_failure` 也纳入重试判断。
  - 失败队列按每个账号自己的重试间隔判断。
