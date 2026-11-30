# 新电脑上手

本文写给在新电脑上刚 `git clone` 本仓库的人和 agent，只说明怎么把环境跑起来、先读什么、哪些东西不在 git 里。启动与验证命令的权威说明是 [README.md](../README.md)，开发约束是 [AGENTS.md](../AGENTS.md)，跨系统的实现状态、待办和审计只在前端仓库的 `docs/` 中维护，本文不复制这些内容。

## 按操作系统阅读（先看这里）

先确认当前系统：Claude Code 环境信息里的 Platform 为 `darwin` 是 macOS，为 `win32` 是 Windows。也可以在终端里查：macOS 运行 `uname -s` 输出 `Darwin`；PowerShell 运行 `$env:OS` 输出 `Windows_NT`。

| 系统 | 先读 | 跳过或替换 |
|:---|:---|:---|
| **macOS**（只支持 Apple Silicon） | 全文；第 2 节按“步骤（macOS）”做 | 无 |
| **Windows**（只支持 64 位 x86） | 全文；第 2 节使用 `.ps1` 版本的脚本 | `./scripts/*.sh` 换成 `.\scripts\*.ps1`，参数相同。设置环境变量 `PYTHONUTF8=1`。`.env` 模板和数据库步骤两个平台一样 |

**两个系统都要做：检查 git 提交邮箱。** 旧电脑的全局 `user.email` 是公司邮箱，换机前不少提交用的都是它（只有 job-matcher 和 douban 在仓库里单独设了 GitHub 的 noreply 邮箱，重新 clone 后这些本地设置也没了）。agent 在新电脑上第一次工作时，先运行 `git config --global user.email`：如果为空，或者还是公司邮箱，就提醒用户，并引导他们设成个人邮箱或 GitHub 的 noreply 邮箱（GitHub → Settings → Emails 页面有 `…@users.noreply.github.com` 地址，勾选 “Keep my email addresses private” 后推荐用它），设置命令是 `git config --global user.email "<用户给出的地址>"`。邮箱由用户提供，agent 不要自己猜，也不要用公司邮箱。

## 1. 仓库是什么

- 本仓库是 Fanfic Assistant 的后端：Python 3.12 + Django 6 + Django REST Framework，提供认证、角色与关系数据、多 provider 生成、一致性评估、示例库切割与向量化以及运行日志。
- 本仓库是**公开仓库**：不要提交 `.env`、本地数据库、密钥、生产数据，也不要在文档或 PR 里写个人信息、密钥值或部署域名。
- 前端仓库 `Fanfic-Assistant`（私有，同一 GitHub 账号下）是跨前后端设计、`IMPLEMENTATION.md`、`ToDo.md`、`AUDIT_LOG.md` 的唯一来源。后端行为变化如影响这些事实，要在前端仓库同步更新（见 [AGENTS.md](../AGENTS.md)）。前端仓库的 `docs/HANDOFF.md` 也有对应的「新电脑上手」一节。
- 部署：Railway。当前生产只有 web 与 Postgres 两个服务；push 到 `main` 即自动部署 web。web 由 Railpack 构建（`pip install -r requirements.txt`，`.python-version` 固定 3.12），启动命令读 [Procfile](../Procfile)：先 `migrate`、`collectstatic`，再以 gthread 方式启动 Gunicorn。加密逻辑备份用的独立 cron service（`Dockerfile.backup`）尚未在 Railway 创建，见 README「加密逻辑备份任务」。
- CI（`.github/workflows/`）：
  - `backend-tests.yml`：每次 push / PR，Ubuntu + Python 3.12 + PostgreSQL 16 service，执行 `python scripts/verify.py`。
  - `backup-image-tests.yml`：只在备份相关文件变化时构建备份镜像。
  - `openrouter-model-monitor.yml`：定时 / 手动，无 Key 检查 OpenRouter 公开目录，不在普通 push / PR 上运行。

## 2. 新电脑从零到能跑

### 工具

- git；Apple Silicon macOS 或 64 位 x86 Windows。`scripts/bootstrap-macos.sh` 只支持 Apple Silicon，Intel Mac 会直接退出。
- 不需要自己装 Python 或 uv：bootstrap 脚本会下载并校验固定版本的 uv `0.12.23`，在仓库内安装 Python 3.12，按 `uv.lock` 创建 `.venv/`。uv、Python、缓存和临时文件只写入本仓库的 `.runtime/` 与 `.venv/`，不改系统 Python、全局 `PATH` 或 shell profile。
- 可选：GitHub CLI `gh`（查 PR / CI）。

### 步骤（macOS）

```bash
git clone <本仓库 URL>
cd Fanfic-Assistant-Backend
./scripts/bootstrap-macos.sh
./scripts/python-project.sh manage.py migrate
./scripts/python-project.sh manage.py runserver 127.0.0.1:8000
```

Windows 用 `.\scripts\bootstrap-windows.ps1` 和 `.\scripts\python-project.ps1`，参数相同。

操作系统（2026-11-30 检查）：开发环境已经同时支持 macOS 和 Windows（上面两套脚本、`.gitattributes` 固定 LF）。要注意：Windows 的 `python-project.ps1` 没有设置 UTF-8 模式，有部分测试读写文件时没有显式写 `encoding`，在中文系统的默认编码下可能出错，建议在 Windows 上设置环境变量 `PYTHONUTF8=1`。`scripts/backup_postgres.sh` 和 `Dockerfile.backup` 在容器里运行，和本机系统无关。CI 只在 Linux 上跑。建议与前端仓库放在同一父目录下，方便对照。

### 本地配置 `.env`（需要自己重建，不在 git 里）

bootstrap 会在 `.env` 不存在时调用 `scripts/init-local-env.py` 生成一份**只供本地开发**的 `.env`，其中的密钥是新生成的随机值；已有 `.env` 永不覆盖。变量名（与 [.env.example](../.env.example) 和 `core/settings.py` 一致）：

| 变量 | 本地说明 |
|---|---|
| `SECRET_KEY` | 自动生成 |
| `DEBUG` | 本地为 `True` |
| `ALLOWED_HOSTS` | 本地为 `localhost,127.0.0.1` |
| `DATABASE_URL` | 本地**留空**，回退到仓库根目录的 SQLite `db.sqlite3` |
| `CORS_ALLOWED_ORIGINS` / `CSRF_TRUSTED_ORIGINS` | 本地放行前端 dev server `http://localhost:5173` |
| `ENCRYPTION_KEY` | 自动生成，用于加密用户保存的 provider API Key |
| `LOG_LEVEL` | 可选，默认 WARNING |

- 不要从 Railway 复制 `DATABASE_URL`、密钥或生产数据到本地。
- provider 的 API Key 不放在 `.env`，而是登录后在应用里保存，经 `ENCRYPTION_KEY` 加密写入数据库。

### 本地数据库

- `db.sqlite3` 是开发库，不在 git 里。新电脑上 `migrate` 会建一个空库，需要重新注册本地测试账号、重新在应用里保存测试用 provider Key。
- 如确需沿用旧电脑的 `db.sqlite3`，必须连同生成它时的 `ENCRYPTION_KEY` 一起私下迁移，否则库里保存的 Key 无法解密；两者都不得进入 git、聊天或 PR。默认建议直接用新空库。
- 本地 PostgreSQL + pgvector 尚未建立（前端 `ToDo.md` 的 ENV-003），完整风格检索只在生产 PostgreSQL 上可用。

### 门禁 / 测试

```bash
./scripts/python-project.sh scripts/verify.py
```

与 GitHub Actions 一致，依次执行：Markdown 链接 / 大小写 / whitespace 检查、Python 与依赖一致性检查、`manage.py check`、`makemigrations --check --dry-run`、全部 pytest 与 coverage。脚本只在子进程中为缺失的 `SECRET_KEY` / `ENCRYPTION_KEY` 补非生产验证值。本地没有设置 `SEC001_TEST_DATABASE_URL`（CI 用 PostgreSQL service 提供）时，少数依赖独立 PostgreSQL 的用例会跳过，属预期；其他 skip 或失败要停下排查。和 CI 对齐的文档比较可加 `DOCS_BASE_REF=origin/main`。

## 3. 给 agent 的入口

先读，按顺序：

1. [AGENTS.md](../AGENTS.md)：开发、文档同步与生产安全规则。
2. [docs/README.md](./README.md)：本仓库各文档职责。
3. [README.md](../README.md)：技术栈、运行 / 验证、部署边界、API 总览与关键运行边界。
4. 前端仓库 `docs/ToDo.md` 的「当前建议顺序」和 `docs/IMPLEMENTATION.md` 相关小节。

关键约束摘要（细节以 AGENTS.md 为准）：

- 新增或修改 endpoint，要同时更新 README 的 API 总览和前端仓库的 `IMPLEMENTATION.md`；新发现的差额写前端 `ToDo.md`。
- 影响前端 `ToDo.md` 的工作要做规划影响审核和完成影响审核；依赖生产证据的事项在证据齐全前保持开放。
- 只有低风险、纯 Markdown 的文档维护可直接推 `main`；`AGENTS.md`、`.github/**`、`scripts/**` 和任何非文档文件必须走 PR。migration、部署配置、依赖与业务行为分开提交。
- 不要为了消除模型状态漂移而生成或应用未经审查的生产 migration。
- 本地命令和测试永远不连 Railway 生产库；生产检查默认只读，写数据的 smoke test 需要明确授权。

## 4. 当前进度与在途工作（截至 `main@29fb271`）

- `PROV-009`：固定 Gemini `gemini-3.5-flash-lite` 的 M2（PR #76）已合入并自动部署；M3 真实模型验收尚为 0 次调用，等待免费项目、Key 关联、地区与额度核对。
- `ENV-002`：PR #69（修正 Windows bootstrap 的 uv 版本解析）仍 OPEN，等待在个人 Windows 新 clone 上完成“删除 `.runtime` / `.venv` 后重建”的验收；之后才启动 `CI-001` 跨平台 CI。
- `DB-001`：备份 worker 代码已在 `main`，Railway 备份服务、`backup_reader` 角色与 B2 存储尚未配置，仍是最高数据风险。
- `ARC-017`：Fragment 时间戳版本对重复时钟值的依赖，待只读调查。
- 具体状态以前端仓库 `docs/ToDo.md` 为准。

## 5. 只在旧电脑上、不随 git 走的东西

- `.env`、`db.sqlite3`、`.coverage`、`.runtime/`（以及 `.venv/`、`.pytest_cache/`、`*.log`）均被忽略。新电脑由 bootstrap 重新生成 `.runtime/`、`.venv/` 和新的本地 `.env`，`migrate` 生成新的空 `db.sqlite3`。
- 旧电脑上有 12 个 worktree，全部已推送、无未提交改动。新电脑不需要重建，按需从远端分支 checkout，例如 `git worktree add ../Fanfic-Assistant-Backend-<名称> <远端分支>`。
- 生产凭据只在 Railway 控制台里，不在任何本地文件中；新电脑不需要也不应该取回。

## 6. 新电脑首次验证清单

- [ ] `git clone` 后 `git status` 干净，`git log -1` 与远端 `main` 一致
- [ ] `./scripts/bootstrap-macos.sh` 成功，`.runtime/bin/uv --version` 为 `0.12.23`
- [ ] `.env` 已生成，`DATABASE_URL` 为空（使用本地 SQLite）
- [ ] `./scripts/python-project.sh manage.py migrate` 成功
- [ ] `./scripts/python-project.sh scripts/verify.py` 通过，skip 只来自缺少独立 PostgreSQL 的用例
- [ ] `runserver` 后访问 `http://127.0.0.1:8000/health/live/` 和 `/health/` 均为 200
- [ ] 前端 `npm run dev` 能连上本地后端，注册并登录一个本地测试账号
- [ ] 跑完以上命令后 `git status` 仍然干净（`.env`、`db.sqlite3`、`.coverage`、`.runtime/` 未被跟踪）
