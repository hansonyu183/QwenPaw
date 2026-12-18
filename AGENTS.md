## GitHub 仓库与上游权限

- 本项目的默认仓库是个人 fork `hansonyu183/QwenPaw`（`origin`）。新检出先运行 `gh repo set-default hansonyu183/QwenPaw`，用 `gh repo set-default --view` 核对。日常推送、PR、Issue 和评论均指向个人 fork。
- 上游 `agentscope-ai/QwenPaw`（`upstream`）仅允许读取和从上游同步到本地或个人 fork。未经用户明确授权，禁止向上游推送、提交 PR、创建 Issue、发表评论或执行其他写操作。
- 常规提交、推送、合并和自动交付指令只适用于个人 fork。向上游写入必须获得用户对该上游操作的明确授权。执行前核对实际目标仓库，尤其是跨仓库 PR 的目标分支所属仓库。
