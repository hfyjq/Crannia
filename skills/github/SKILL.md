---
name: github
description: Query and act on GitHub through its REST API — identity, repository files, code search, issues (list/read/create/comment/update/delete), pull requests (list/read/create/review/diff/checks/merge), commits, GitHub Actions runs and logs (read/artifacts/rerun/cancel/dispatch), releases (create/list/upload assets), and repository/issue search. Use when the user asks about a GitHub repo, wants to look at code hosted on GitHub, triage an issue, open or merge a pull request, check why CI failed, or publish a release. Requires a GitHub token.
metadata:
  kind: skill
  loader: manifest.yaml
  tools: github_read, github_write, github_pr_merge, github_comment_delete
---

# GitHub

直接走 `api.github.com`，不经过任何第三方 MCP 服务。

## 凭据

环境变量 `CRANNIA_GITHUB_TOKEN`（优先）或 `GITHUB_PERSONAL_ACCESS_TOKEN`。
细粒度令牌只需要目标仓库的 **Contents 只读**；要建 issue / PR / 评论 / 改 issue
再开 `Issues` / `Pull requests` 读写；要看或触发 **Actions** 再开 `Actions` 读写
（手动触发 workflow 还需要 `Workflows` 写；**上传 Release 资产要 `Contents` 读写**）。

**没配令牌时**：工具照常出现在工具表里，调用会回一句「没有配置 GitHub 令牌」——
那不是说"功能不存在"，是"这一步需要一个令牌"。

## 能做什么

- **读**：`github_read(kind=…)` —— 身份、仓库文件/目录、代码搜索、搜提交、
  issue 列表/详情、PR 列表/详情、PR 的 diff 正文（`pr_diff`）、PR 的检查项与
  能不能合（`pr_checks`）、行内 review 评论（`review_comments`）、评论、提交、
  Actions 运行记录/一次运行的 job/日志/产物列表（`run_artifacts`）/缓存列表
  （`caches`）、workflow 列表、Release 列表、搜索仓库 / issue。
- **写**：`github_write(kind=…)` —— 建 issue/PR、发评论、改评论正文、改 issue
  （关闭/重开/标签/指派）、改 PR（标题/正文/关闭/目标分支）、把 base 合进 head、
  审 PR、重跑 / 取消 CI、触发 / 启用 / 禁用 workflow、删缓存、建 / 改 / 删标签、
  发 Release、给 Release 上传资产。
- **合并**：`github_pr_merge` —— 单独一个入口，因为它是不可逆动作，要过一次审批。
- **删评论**：`github_comment_delete` —— 同样不可逆、同样单独审批。
  `github_pr_merge` 与它都没法"按 kind 分"到写入口里（框架的 `destructive`
  是按工具声明的）。

## 什么时候用它

- 用户给的是一个 **GitHub 上**的链接 / `owner/repo` ⇒ 用它（本机的同名目录不是它）
- 要读**别人的仓库**（本机没有那份代码）⇒ 用它
- 只是读**本机**文件 ⇒ 用 `read_file`，不要绕道 GitHub

## 错误怎么读

- `401` 令牌无效或过期
- `403` 权限不足 **或** 触发限流（回执里有剩余次数与重置时间戳）
- `404` 仓库/文件/编号不对，**或者令牌看不到它**（私有仓库要选对 repository access）
