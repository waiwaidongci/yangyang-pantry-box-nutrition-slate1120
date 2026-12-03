# 食物救助站临期食材操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `publish-pantry-box` | revision, changed |
| 2 | `publish-pantry-box` | revision |
| 3 | `publish-meal-needs` | revision, status |
| 4 | `recommend-pantry-box` | item_ids, exclusions |
| 5 | `inspect-lot-safety` | eligible_lots |
| 6 | `hold-pickup` | error |
| 7 | `hold-pickup` | state, request_revision, item_revision |
| 8 | `publish-pantry-box` | error |
| 9 | `confirm-pickup` | state, item_id |
| 10 | `report-collection` | changed, item_revision |
| 11 | `box-performance` | samples, codes |
| 12 | `decision-drift` | request_changed, stale_items, expired |
| 13 | `set-pantry-status` | status, revision |
| 14 | `recommend-pantry-box` | item_ids, exclusions |
| 15 | `recommend-pantry-box` | error |
| 16 | `recommend-meal-set` | feasible, meals, exclusions |
| 17 | `hold-meal-set` | state, occupancy, family_count |
| 18 | `confirm-meal-set` | state, changed, meal_states |
| 19 | `meal-set-ticket` | meals, occupancy, family_count |
