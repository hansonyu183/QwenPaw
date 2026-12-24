共享工程流程用 `$coding`。

日常 GitHub 写入仅限个人 fork `hansonyu183/QwenPaw`（origin）。新检出用 `gh repo set-default hansonyu183/QwenPaw` 并以 `gh repo set-default --view` 核对。跨仓 PR 另核对目标仓和分支。

个人 fork 已授权交付的 PR，已审 SHA 未变、独立审计和适用 CI 与验收均通过，仅缺 GitHub 允许管理员豁免的一人批准时，直接用 `gh pr merge --admin --merge --match-head-commit <已审SHA>`，无需再确认。不得豁免其他门禁或更改分支保护。

上游 `agentscope-ai/QwenPaw`（upstream）只读，可同步到本地或个人 fork。向上游写入须有用户对该操作的明确授权。

按需查[工单](docs/agents/issue-tracker.md)、[分诊](docs/agents/triage-labels.md)和[领域约定](docs/agents/domain.md)。
