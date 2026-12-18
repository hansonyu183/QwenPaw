# Issue tracker

本 fork 的规格和工单发布到 `hansonyu183/QwenPaw` 的公开 GitHub Issues。
按根目录 `AGENTS.md` 核对默认仓库和上游权限。

## Conventions

- 发布规格或工单用 `gh issue create --title "..." --body-file -`，从标准输入传入正文。
- 读取工单用 `gh issue view <n> --comments`，查询列表用 `gh issue list --state open --label <label>`。
- 评论用 `gh issue comment <n> --body-file -`。
- 更新标签用 `gh issue edit <n> --add-label <new> --remove-label <old>`。
- 关闭用 `gh issue close <n> --comment "..."`。

**PRs as a request surface: no.**

## Wayfinding operations

- 地图工单使用 `wayfinder:map`，记录笔记、已有决定和待解问题。
- 每个问题建一个子工单，按类型标记 `wayfinder:<type>`，类型为 research、prototype、grilling 或 task。
- 用 GitHub 子工单和原生依赖记录层级与阻塞关系。调用 `gh api` 时使用仓库路径和工单数据库 ID 建立关联。
- 按地图顺序选择第一个未关闭、无未关闭阻塞项且无人认领的子工单。
- 开始前用 `gh issue edit <n> --add-assignee @me` 认领。
- 解决后评论答案、关闭子工单，并把结论摘要和链接写回地图。
