# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 整套三餐

`recommend-meal-set`（可重放）按原始膳食要求在 `meal_needs` 的 `criteria` 上逐餐选箱，
可加 `minimum_families` 要求整套至少跨若干食材类别。`hold-meal-set` 占足三餐容量后
`confirm-meal-set` 确认整组或指定 `role` 单餐；`replan-meal-set` 在供给减量后保留已确认
餐的配料并重配未确认餐，凑不齐则把未确认餐置为 `suspended`。`meal-set-ticket` 与
`meal-set-board` 返回每餐的配料、类别与占用，`expire-meal-sets` 清理到期整套保留。
