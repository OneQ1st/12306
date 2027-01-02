# Telegram Bot 通知

通知模块原先已包含 Telegram 发送函数，但网页缺少该渠道入口。现已接入「通知配置 → Telegram Bot」，可保存、启用、关闭和单独测试；调度器沿用已有通知事件，不改变任务触发或购票逻辑。

1. 在 Telegram 的 @BotFather 创建机器人，取得 Bot Token。
2. 私聊机器人发送 `/start`；群组通知则先将机器人加入目标群组并赋予发送消息权限。
3. 在网页填写 Bot Token、接收者 Chat ID（群组通常为负数，保留负号）。API 地址留空使用 `https://api.telegram.org`，可选自定义 HTTPS Bot API 基地址，不包含 `/botTOKEN`。
4. 打开启用开关并保存；使用「测试发送」验证接收。测试仅启用当前渠道，不保存测试配置。

配置键：`ENABLE_TELEGRAM`、`TG_BOT_TOKEN`、`TG_USER_ID`、`TG_API_HOST`。配置保存在现有数据库 notification_settings 中，按项目原有方式为全站共享配置；备份包含凭据，应妥善保管。无需在 Compose 中新增环境变量。

发送使用 HTTPS，正文放请求体；长消息自动分段。Telegram 的非成功HTTP、非JSON、API拒收和网络异常向测试接口返回失败，不再因为线程异常被吞掉而显示成功。错误日志和API错误不回传含Token的第三方异常。测试发送在工作线程执行，避免阻塞API事件循环。不自动重试，避免超时后重复通知。

运行离线回归：`python -m unittest discover -s tests -p test_telegram_notification.py -v`。离线测试模拟 Telegram；真实投递仍需填写有效 Token 与 Chat ID 并点击测试。
