# Fanfic Assistant Backend

Django REST API for [Fanfic Assistant](https://github.com/YennieP/Fanfic-Assistant). It provides authentication, character and relationship data, multi-provider generation, consistency evaluation, the example-library pipeline, and operational logging.

中文说明为主；endpoint 名称和命令保留英文，避免与代码产生第二套翻译协议。

## 文档入口

- [后端文档职责](./docs/README.md)
- [Phase 1 实验报告](./EXPERIMENT.md)
- [仓库开发约束](./AGENTS.md)
- [隔离大纲实验：合成 runner 与 Gemini transport](./docs/outline-experiments.md)
- [跨系统设计、实现状态、待办与审计](https://github.com/YennieP/Fanfic-Assistant/tree/main/docs)

跨系统状态只在前端仓库的 `docs/IMPLEMENTATION.md` 维护，本 README 不再复制一份“已完成能力”清单。

## 技术栈

- Python 3.12, Django 6, Django REST Framework
- SimpleJWT, django-cors-headers, django-rest-framework-camel-case
- PostgreSQL + pgvector（生产与完整风格检索）；SQLite（基础本地开发与测试）
- Gemini、Groq 当前启用；Anthropic、Cerebras、OpenRouter 集成与已保存 Key 保留，但当前由 catalog 暂时下线
- Gunicorn + WhiteNoise，部署于 Railway
- pytest, pytest-django, factory-boy, pytest-cov

## 本地开发

仓库自带隔离的 uv `0.12.23` 和 Python 3.12 启动脚本。uv、Python、虚拟环境、缓存和临时文件都只写入本仓库的 `.runtime/` / `.venv/`，不会修改系统 Python、全局 `PATH`、shell profile 或其他仓库。删除这两个目录即可完整回滚本地运行环境。

Apple Silicon macOS：

```bash
./scripts/bootstrap-macos.sh
./scripts/python-project.sh manage.py migrate
./scripts/python-project.sh manage.py runserver 127.0.0.1:8000
```

64 位 x86 Windows PowerShell：

```powershell
.\scripts\bootstrap-windows.ps1
.\scripts\python-project.ps1 manage.py migrate
.\scripts\python-project.ps1 manage.py runserver 127.0.0.1:8000
```

两个 bootstrap 脚本都会校验固定版本 uv 的下载文件，安装仓库内的 Python 3.12，并严格按 `uv.lock` 创建 `.venv/`。若 `.env` 不存在，脚本还会生成仅供本地开发使用的新密钥；已有 `.env` 永不覆盖。本地数据库默认使用 SQLite，禁止复制 Railway 的数据库 URL、密钥或生产数据到本地。

## 统一验证

macOS：

```bash
./scripts/python-project.sh scripts/verify.py
```

Windows：

```powershell
.\scripts\python-project.ps1 scripts\verify.py
```

该命令与 GitHub Actions 一致，依次执行：

1. Markdown 本地链接、文件名大小写和 whitespace 检查
2. Python 版本及 `requirements*.txt` / `pyproject.toml` / `uv.lock` 直接依赖一致性检查
3. `manage.py check`
4. `manage.py makemigrations --check --dry-run`
5. 全部 pytest 测试与 coverage 报告

脚本只在子进程中为缺失的 `SECRET_KEY` / `ENCRYPTION_KEY` 提供固定的非生产验证值，使干净 CI 无需保存 secrets；已有环境变量不会被覆盖。任何真实 schema 变更仍须单独审查 migration，并遵守跨系统 `ToDo.md` 中的生产数据库核验边界。

## API 总览

除健康检查、注册和 JWT 获取/刷新外，API 默认要求 Bearer token。JSON 通过 camel-case parser/renderer 与前端交互。

| 领域 | 路径 | 说明 |
|---|---|---|
| Health | `/health/`, `/health/live/` | 数据库就绪检查与不访问外部依赖的进程存活检查；无需鉴权 |
| Auth | `/api/auth/register/`, `/api/auth/me/` | 注册与当前用户；`me` 带只读的注册时间 `dateJoined`（首页算“第 N 日”） |
| JWT | `/api/token/`, `/api/token/refresh/` | 获取与刷新 token |
| LLM config | `/api/auth/llm-config/`, `/api/auth/llm-config/verify/` | 候选 Key 真实验证后保存、已存 Key 显式验证与当前 provider；响应包含 catalog `enabled` / `disabledReason`，不返回明文 Key |
| Characters | `/api/characters/` | BaseCard CRUD |
| Character suggestions | `/api/characters/suggest-completions/` | 仅返回可审阅的补全建议，不写入 BaseCard；缺少角色名返回 400 `missing_required_fields`，空生成结果返回 500 `suggestion_result_invalid` |
| Material extraction | `/api/characters/extract-from-material/` | 从粘贴的观察（`material.kind=text`）或选中的素材条目（`kind=entries`，每条带编号（与素材文件相同，只能用字母、数字、`_`、`-`，最多 64 个）、类型 `line` / `caption` / `observation`、可空的时间、相对这张卡的说话人 `self` / `other` / `unknown` 与名字、原文 / 译文）提取可审阅的角色卡建议，不写入 BaseCard、不保存素材；响应与补全建议同形状，另带 `evidence`（只保留请求里出现过的条目编号，粘贴文字时为空）与 `lowConfidence`。一次最多 400 条、选中文字合计 15,000 字；缺少角色名返回 400 `missing_required_fields`，素材为空、超限、格式不对分别返回 400 `material_empty`、`material_too_large`、`material_invalid`（均在解析 provider 前；请求体不是对象时按缺少角色名处理）；名字与文字里的换行和控制字符在提示词里压成一行，空生成结果返回 500 `suggestion_result_invalid`；LlmCallLog feature 为 `character_extract`，不记素材原文 |
| AU Mods | `/api/characters/{character_id}/mods/` | 角色下的 AU Mod CRUD |
| Translation | `/api/characters/{canonical_id}/translate/`, `/versions/` | 翻译预览与多语言版本查询；列表条目的 `id` 与来源 `source` 不发给模型，译完按位置原样放回（模型写出的不采用）；源版本不存在返回 404 `character_not_found`，空或非对象翻译结果返回 500 `translation_result_invalid` |
| Relationships | `/api/relationships/` | 关系实体与 nested memberships；membership PATCH 支持标签、红线、称呼及 `inheritExclude` |
| Taxonomy | `/api/taxonomy/`, `/api/label-history/` | 双语标签体系与历史 |
| Activity | `/api/activity/recent/?tz=<IANA 时区>&limit=<1–20>` | 首页起居注（UX-007 H0b）：只读，只返回当前用户的活动记录。`tz` 必填，按它分日，缺少或无法识别返回 400 `invalid_timezone`；`limit` 默认 4，越界返回 400 `invalid_limit`。同一天、同一对象、同一动作合成一行（`latestAt` 取最近一次，`objectName` 取最近一次记下的名字，入库 `count` 相加），按 `latestAt` 倒序；每行带 `date`（该时区的日期）、`action`、`objectType`、`objectId`、`objectExists`（对象现在是否还在）。记录在角色卡与关系的新建 / 修订 / 删除（AU 设定的改动记为修订所属角色卡，参与者改动记为修订关系）、上传文章、入库成功后写入；写记录失败只记日志，不影响原操作 |
| Generation | `/api/generate/stream/` | SSE 流式生成；可选 `providerOverride` 仅覆盖本次请求 |
| Evaluation | `/api/evaluation/score/`, `/score/{id}/rate/`, `/score/{id}/overall-rating/`, `/score/{id}/feedback/` | 逐条核对评估（EVAL-007）、人工评分、作者整体分与“判对 / 判错”；显式失败响应使用 `code` / `detail` |
| Articles | `/api/examples/articles/` | 文章 CRUD、segment，列表 GET 每项带只读 `excerpt`（正文压缩空白后的前 120 字，超出以 `…` 结尾；列表查询只取正文开头 513 字、不取长度，开头空白占满时才为该篇补读全文，不返回 `content`），以及只算正文片段（不含跳过的段）的 `story_count` / `pending_count`（待入库；重新切割后冲突未解决时，未入库的冲突新版也算待入库，与文章页把它单独标为冲突的显示不同），各项计数用关联子查询在同一次查询里算出、文章查询不分组，以及只处理显式片段 ID 的 confirm-selected；创建时缺少角色或正文返回 400 `missing_required_fields` 且不写入。segment 可选 `providerOverride`，会在解析 provider 前忽略纯空白缺口，再先完成、验证全部实质缺口结果并用单个短事务替换旧草稿；任一待替换草稿存在子片段时返回 409 `fragment_state_conflict` 且整次零写入。空正文、无效结果、保存失败分别返回 `article_content_empty`、`segmentation_result_invalid`、`segmentation_save_failed`。confirm-selected 的选择范围、片段状态、标签和 Gemini Key 显式失败分别返回 `fragment_selection_invalid`、`fragment_state_conflict`、`fragment_tags_invalid`、`no_api_key`；embedding 返回后仅在片段未变化时确认，并发冲突计入既有部分失败汇总 |
| Fragments | `/api/examples/fragments/` | 片段列表（仅 GET）；同路径 POST 创建已于 API-001 移除并返回 405 `method_not_allowed`；详情、infer-tags、confirm 继续支持。详情 PATCH 必须同时提供 `updatedAt` 和至少一个 `text` / `tags` 字段，用字段级条件更新避免覆盖并发状态或在删除后复活片段；详情 DELETE 也必须提供 `updatedAt`，并在短事务中锁定目标、核对版本后删除，陈旧版本或存在子片段均返回 409 `fragment_state_conflict` 且零删除。两种写入缺少或无效版本时均返回 400。infer-tags 在 LLM 返回后仅在片段输入、状态和版本未变化时写入标签，并发冲突返回相同 409，不会覆盖并发编辑、撤销并发确认或复活已删除片段。confirm 的 skip 状态、缺少或无有效值标签、缺 Gemini Key 显式失败均保持 400，分别返回 `fragment_state_conflict`、`fragment_tags_invalid`、`no_api_key`；embedding 返回后仅在片段未变化时确认，并发冲突返回 409 `fragment_state_conflict` |
| Fragment merge | `/api/examples/fragments/merge/` | 带版本校验地原子更新保留片段并删除另一片段；跨文章选择返回 400 `fragment_selection_invalid`，任一片段版本冲突或待删片段存在子片段时返回 409 `fragment_state_conflict`，且冲突时零写入 |
| Conflict resolution | `/api/examples/fragments/resolve-conflict/`, `/resolve-conflicts/` | 单组与批量处理均要求双方版本；两种路径的跨文章选择均返回 400 `fragment_selection_invalid`，确认状态、任一片段版本冲突或任一待删片段存在子片段时返回 409 `fragment_state_conflict`；批量接口在一个事务中采用全部新版，任一冲突无效则整体不写入 |

路由细节以各 app 的 `urls.py` 与 serializer 为准。新增或修改 endpoint 时，应同步本表和跨系统实现稿。

> **移除记录（API-001）**：`POST /api/examples/fragments/` 自 2026-10-16 起进入弃用观察期，2026-11-02 复查确认可用生产日志窗口内该 collection 路径没有任何调用，随后仅移除 `FragmentListView.post()`；认证用户调用返回 405 `method_not_allowed` 且不写入。同路径 GET 及 fragment detail、infer-tags、confirm、merge、resolve-conflict、resolve-conflicts 不受影响。单组冲突残余片段由原子 `POST /api/examples/fragments/resolve-conflict/` 创建，批量采用新版由 `POST /api/examples/fragments/resolve-conflicts/` 处理，自动切割使用 article segment endpoint。

## 关键运行边界

- `POST /api/generate/stream/` 返回 `text/event-stream`，事件类型包括 `chunk`、`done` 和 `error`；错误事件使用机器可读 `code`。
- `done` 事件带 `receipt`（EVAL-007）：后端签名的回执字符串，记录这次生成实际用到的角色、AU、关系、规范化后的场景、输出语言、服务商与模型、要求清单指纹和正文指纹，供评估时核对。签名 salt 固定为 `evaluation-receipt`，有效期 7 天，只防篡改、不加密，不写数据库。签发失败时 `receipt` 为 `null`，生成照常结束。客户端原样保存、原样回传，不需要解析。
- Anthropic 写作流式输出上限为 4000 token（与 Gemini、Groq、Cerebras 一致）。正文发完后读取 `stop_reason`：`max_tokens` 以 SSE `error` 的 `generation_truncated` 结束，`refusal` 以 `generation_failed` 结束，两者都不发 `done`、不重试，已发出的 chunk 保留，`LlmCallLog` 记为 error；缺失的结束原因按未知放行。Groq、Cerebras、OpenRouter 的流式生成目前还不读 `finish_reason`，截断时仍会照常发 `done`，后续跟进见跨系统 ToDo。
- `POST /api/generate/stream/` 与 `POST /api/examples/articles/{article_id}/segment/` 接受可选 `providerOverride`。未提供时继续使用当前 active provider；提供时只使用当前用户为该 catalog-enabled provider 保存的 Key，且只对本次请求生效，不读取其他用户的 Key、不修改 active provider。未知、已下线或未保存 Key 的 provider 会在外部调用前 fail closed。
- 代码 catalog 固定配置 Gemini `gemini-3.5-flash-lite` 与 Groq `openai/gpt-oss-120b`。2026-10-15 的旧 Gemini 2.5/Groq 验证记录是历史证据，不代表新固定型号、当前凭据或项目额度已验收；本轮模型策略仍须独立复审、合入和生产验收。Anthropic `claude-sonnet-4-6` 因尚无有效 Key、Cerebras `gpt-oss-120b` 因当前账户没有可用额度，暂时由 provider catalog 禁用；OpenRouter `google/gemma-4-31b-it:free` 继续因免费上游连续跨日 429 保持禁用。三个 provider 的集成、模型定义、已保存 Key 与验证历史均保留，恢复前分别需要新的真实验证与标准切割证据；不会动态路由到未披露模型或自动改用付费模型。独立的 `openrouter-model-monitor` 定时/手动 workflow 仍使用无 Key 公开目录检查该模型存在、文本价格为零且支持 `response_format`，为后续恢复提供信号；它不在普通 push/PR 上运行。
- 保存候选 provider Key 和切换已有 provider 都会先执行一次低输出预算的真实 text completion；验证失败不会覆盖旧 Key或改变 active provider。`POST /api/auth/llm-config/verify/` 可显式复查已存 Key，GET 和页面加载不会自动调用 provider 或消耗额度。响应只返回是否已存 Key、catalog 模型、`enabled` / `disabledReason`、最近一次安全验证状态/时间及请求和实际模型，不返回明文 Key。catalog 中禁用的 provider 会在 Key 解密和外部网络调用前以 `provider_disabled` 拒绝保存、验证、切换和实际 LLM 调用；已有 Key 与验证历史原样保留，不需要 migration。
- GPT-OSS 同步 JSON 调用使用低 reasoning 强度，避免推理 token 挤占结构化输出预算；provider 的 401、402、404、429、其他状态、timeout 和 connection error 会转换为安全错误码，vendor 原始响应不会写入 API/SSE 响应或 `LlmCallLog.error_message`。Cerebras 402 单独表示账户没有可用额度或计费权限，不得误报为 Key 无效或短暂服务故障。
- 对 SSE，`RestApiLog.status_code=200` 只表示流式响应已建立，`latency_ms` 只记录响应准备耗时；完整 provider 流耗时与最终成功/失败记录在同一 request ID 的 `LlmCallLog`。客户端提前断开按 error 记录，错误信息为 `stream interrupted before completion`。
- 生成请求支持 `characterId`、`auModId`、`activeRelationshipIds`、结构化 `sceneInput`、`outputLanguage` 和可选 `forcedFragmentId`。当前网页还会传入 `resolvedRelationshipIds`：它是用户从自动激活集合中明确仲裁出的有序子集；评估请求必须复用生成快照中的这两个列表。
- 评估 score/rate 的显式业务失败统一返回 `{"code": "...", "detail": "..."}`，机器码为 `missing_required_fields`（400）、`invalid_generation_id`（400）、`receipt_invalid`（400）、`receipt_mismatch`（409）、`generation_not_found`（404）、`character_not_found`（404）、`legacy_evaluation_unavailable`（422）、`nothing_to_evaluate`（422）、`rate_limited`（429）、`evaluation_truncated`（500）、`evaluation_result_invalid`（500）、`generation_failed`（500）、`missing_user_rating`、`invalid_user_rating`、`missing_overall_user_rating`（400）、`invalid_overall_user_rating`（400）、`invalid_feedback`（400）、`feedback_target_not_found`（400）、`legacy_evaluation_record`（409）与 `evaluation_not_found`（404）。该批次不涉及 SSE，provider 失败继续沿用既有安全错误码。
- 评估（EVAL-007）：
  - 请求：`generationId`、`generatedText` 必填。新前端带 `receipt`（生成 `done` 事件里的回执，原样回传）和 `clientContract: 1`，过渡期内同时附带旧字段 `characterId`、`auModId`、`activeRelationshipIds`、`resolvedRelationshipIds`、`sceneInput`、`outputLanguage`。可选 `noteLanguage`（`zh` / `en`，评估当时的界面语言）：评分模型写的说明（逐条 `note`、不确定项原因）用这种语言，提示词里每一处要模型写文字的地方都写明语言；缺省或其他取值按 `zh`，不报错（UX-012）。
  - 有回执时验签，并核对 `generationId` 与正文指纹；角色、AU、关系（按回执顺序）、场景和语言一律从回执读取，用同一个要求清单函数重建生成时的清单，逐条与回执指纹比对。生成后改过、新增的条目不计分，删除的条目单独列出；某个分项的条目在生成后被全部删除时，该分项为未评估（`deleted_after_generation`），不是不适用。没有回执、`receipt: null` 或回执版本不认识时走旧路径：沿用请求字段，结果标为未校验（`verified: false`、`legacyPath`），并排除在校准数据之外。过渡期内回执只防意外、不防故意：客户端删掉回执就会走旧路径。
  - 生成记录只认当前用户、`feature=character_generate`、`status=success` 的记录。同一次生成可以评估多次。
  - 一次评分模型调用逐条作答：符合 / 偏离 / 未完成 / 本场景未触发 / 无法判断；红线为违反 / 未违反 / 无法判断。偏离、未完成、违反须附原文引文，后端按 NFKC 与引号、省略号、空白的宽松规范化在原文中定位，返回按码点计的 `[start, end)`，找不到的标为未核实、不计分；红线引文未核实时为“可能违反”，不封顶。`max_tokens` 按条目数推算，上限 4000；`finish_reason` 为截断时返回 `evaluation_truncated`。
  - 打分：分项只计符合、偏离、未完成三种状态，分项分 = 10 × 符合 / k，四舍五入为整数；总分 = 角色言行 × 0.5 + 关系、场景、情节中已评几项的平均 × 0.5，只有角色言行已评时等于它，四舍五入保留一位；角色言行未评时没有总分；有核实过的红线违反时总分不超过 3。篇幅按前端口径程序计数（中文数非空白字符、英文数单词），档位边界放宽 20% 判定，不计入总分。这些口径都未经验证。
  - 响应：`evaluationId`、`schemaVersion`、`verified`、`legacyPath`、`score`（角色言行分项，供旧前端过渡期使用）、`reasoning`（服务端按分项结论拼接，偏离、未完成和违反的条目写出编号、条目文字（超过 40 字截断）和模型说明）、`totalScore`、`dimensions`、`itemResults`、`redLines`、`lengthCheck`、`uncertainties`、`basis`、`references`、`warnings`、`noteLanguage`（本次说明实际用的语言，也记在 `reference_status`）。`itemResults` 与 `redLines` 的每一条带 `field`、`text`（中文模板，与生成提示词相同）和 `values`（这条要求实际读取的原始取值，键名同样渲染为 camelCase），客户端可按界面语言自己写标签。动态数据一律用对象列表。
  - 不带 `clientContract` 的旧前端请求，如果角色言行不适用或未评估，返回 `legacy_evaluation_unavailable`，不返回 0 分。
  - 评估接口限流每用户每 60 秒 10 次，与生成接口同一套机制，计数各自独立；已知缺陷同生成接口：按进程计数、不是原子操作。
  - 作者整体分：`PATCH /api/evaluation/score/{id}/overall-rating/`，请求 `overallUserRating`（0–10 整数；也接受整数值的浮点数和纯数字字符串），写入 `overall_user_rating`，可重复修改。响应 `evaluationId`、`overallUserRating`、`overallUserRatedAt`、`totalScore`、`finalScore`。`finalScore` = 整体分 × 0.7 + 总分 × 0.3，四舍五入保留一位；没有总分时为 `null`。作者评分不改写模型的分数与封顶。只接受 EVAL-007 新记录，旧记录返回 409 `legacy_evaluation_record`，继续用 `rate/`；过渡期旧前端仍可用 `rate/` 给新记录打分，写入 `user_rating`。
  - 判对 / 判错：`PUT /api/evaluation/score/{id}/feedback/`，请求 `dimension`、`verdict`（`correct` / `incorrect`）和可选 `req`。`dimension` 必须是这条评估 `dimensions` 里的分项（含 `red_lines`，不含篇幅）；`req` 省略、为空或 `null` 表示整个分项，否则必须是该分项下交给评分模型判定过的要求编号，不符合时返回 400 `feedback_target_not_found`。同一（评估、分项、要求）只有一条，用数据库 upsert 写入，后写入的判定生效。`GET` 同一路径读取当前反馈；两个方法都返回 `evaluationId` 和全部 `feedback`（`dimension`、`req`、`verdict`、`updatedAt`）。反馈挂在那一次评估上，重新评估得到的新评估没有反馈；作者判定不改写模型分数与封顶。旧记录返回 409 `legacy_evaluation_record`。
  - 整体分与反馈接口都只处理当前用户自己的评估，别人的评估与不存在一样返回 404 `evaluation_not_found`。
- LLM 配置的保存、切换与显式验证入口中，不支持的 provider 和缺少 API Key 的显式失败统一返回 `{"code": "...", "detail": "..."}`，机器码分别为 `unsupported_provider` 与 `no_api_key`；原 400 状态和中文 `detail` 语义保持不变。成功响应、Key 加密与写入时机、active provider 切换条件及既有 `ProviderError` 安全错误码均未改变。
- 标签历史 POST 缺少 `fieldType` 或非空 `label` 时返回 400 `{"code": "missing_required_fields", "detail": "fieldType and label are required"}`。合法请求仍按当前用户、字段和标准化标签执行 upsert 并刷新 `usedAt`；GET 的用户/字段隔离、最近使用倒序和最多 100 条行为不变。
- 生成与评估会先把 BaseCard、可选 AU Mod 和当前角色实际参与的 active relationships 解析为同一个 `EffectiveCharacterContext`。AU/relationship 的 `inheritExclude` 即使没有追加项也生效；空白或损坏列表项会被忽略；更高特异性来源按 ID 或规范化内容去重。未提供 `resolvedRelationshipIds` 的旧客户端继续按参与人数升序、同人数按创建时间和 UUID 稳定排序；提供该字段时只采用同时属于自动激活集合、当前用户且当前角色实际参与的关系，显式空列表也有效。跨特异性仍以参与人数更少者优先，用户顺序只在同一参与人数内生效；当采用多个关系时，generation/evaluation prompt 都明确声明靠前关系在无法同时满足时优先。两条调用路径由同一份要求清单（`generation/requirements.py`）渲染：generation 保持原有创作模板，逐字不变；evaluation 逐条列出交给评分模型的条目，关系参与者姓名只作识别信息。
- BaseCard、AU Mod 和 relationship membership 的 `quickLabels` / `forbiddenBehaviors` 写入值必须是数组，且每个数组元素必须是 JSON object；顶层类型或元素类型错误时 serializer 返回 400，不再把字符串等旧格式写入 JSONField。该边界只固定容器与元素类型；`EffectiveCharacterContext` 仍负责忽略缺少有效 `content` 的对象。
- 文章自动切割要求 provider 复制输入中标注的绝对行号，`start` / `end` 均为 inclusive；每个非空行必须恰好覆盖一次，空白行可以并入相邻片段或省略，但纯空白片段、重叠和越出当前 gap 的范围均会被拒绝。已确认片段之间若只剩纯空白行，会在解析 provider 前按已完成状态忽略；过滤后没有实质缺口时返回既有 200、空片段列表和“无需重新切割”提示，不调用 LLM 或改写 Fragment。编号后文本按包含换行符的 3000 字符或 100 行上限分块，以先达到者为准；接近硬上限时优先退回最近 20 行内的空白行边界，避免人为切断相邻情节。单个超长原文行不会从行内拆开，以免破坏绝对行号协议。当前不猜测性修正 EOF 多一行等越界结果。
- 文章自动切割当前使用 4000 输出 token 上限；生产容量验收确认 2000 会在接近 chunk 上限的高行密度输入上耗尽并截断 JSON。该值是调用上限，不代表每次固定消耗 4000 token。
- Gemini 同步调用会向应用控制台日志记录容量指标（model、finish reason、prompt/completion/total/unattributed token 和输出预算），不记录 prompt、模型正文或 API Key；`unattributed` 只表示 SDK 未分类的 token，不直接等同于 thinking token。
- `confirm-selected` 只处理请求中显式列出的、属于当前文章、状态仍可确认且包含可向量化有效标签的片段 ID；选择范围无效、片段状态变化、标签无效和缺少 Gemini Key 会在调用 embedding 前分别返回 `fragment_selection_invalid`、`fragment_state_conflict`、`fragment_tags_invalid`、`no_api_key`，原 HTTP 状态和中文 `detail` 语义保持不变。批量和单片段 confirm 都不会在等待外部 embedding 时持有数据库锁；embedding 返回后，只在正文、标签、类型、确认状态和版本均未变化且片段仍存在时条件写入 embedding 与确认状态，因此不会覆盖并发编辑、覆盖另一确认结果或复活已删除片段。条件不满足时，批量路径把该 ID 计入既有 200 部分失败汇总并继续处理后续选择，单片段路径返回 409 `fragment_state_conflict`。逐片段向量化异常仍使用既有失败语义。旧 `confirm-all` 已在前端切换完成后退役，避免绕过显式范围约束。
- `PATCH /api/examples/fragments/{id}/` 继续只识别 `text` 与 `tags`，并强制要求客户端同时提交 `updatedAt` 和至少一个上述可变字段；任一可变字段存在都会撤销确认并清空 embedding，成功响应仍返回推进版本后的完整 Fragment。缺少或格式无效的 `updatedAt`、空 PATCH 及仅版本 PATCH 均返回 400 且不写入；版本不匹配或读取后片段被删除返回 409 `fragment_state_conflict`，不会写入任何字段或复活记录。请求开始前已不存在及越权仍保持 404，GET 行为不变。
- `DELETE /api/examples/fragments/{id}/` 强制要求客户端提交 `updatedAt`。后端在短事务中用 `select_for_update()` 锁定属于当前用户的目标，并在锁内核对版本和子片段关系；版本不匹配或存在 `child_fragments` 时返回 409 `fragment_state_conflict` 且不删除任何记录，当前版本且无子片段时返回 204。缺少或格式无效的版本返回 400；请求开始前已不存在、越权及重复删除保持 404。普通 DELETE 不级联删除子片段。
- 单组冲突处理必须同时提交旧、新片段的 `updated_at` 版本；版本缺失或与当前记录不一致时不会执行写入。
- `POST /api/examples/fragments/{id}/infer-tags/` 在条件更新前验证模型输出：必须是完整 JSON 对象（兼容完整 JSON 代码块），仅含片段标签字段，类型与值符合所选语言的 TAXONOMY；重复 JSON 成员、非有限数、无效结构/标签、空正文和已知非正常结束均返回 500 `generation_failed`，不改变 Fragment 的标签、版本、确认状态或 embedding。不会提取解释中的 JSON 子串、修复截断对象或自动重试模型。明确的 JSON 空对象、标签字段的 null/空情绪对象或数组及既有字符串 `"null"` 可表示合法无标签结果（根值 `null` 仍无效）；成功推断仍经现有 CAS 保存并撤销确认/清空 embedding，陈旧结果仍为 409。手动 PATCH 的自定义标签规则不变。
- 同步 `CompleteResult` 增加可选的内部 `finish_reason`，由各 SDK 的结束字段传递；标签推断拒绝已报告的截断、拒答或其他非成功结束。缺失元数据保留为未知并仍严格检查 JSON/标签，不假定为正常结束；各功能的 parser、API 字段、token 预算和既有 usage 字段含义保持；固定模型的共同可用性边界见下述响应规则。
- 标签推断与 judge 解析失败日志只记录固定状态、异常类型、响应字符数及标签字段数，模型原文、标签值、prompt 和 Key 不进入这些诊断；judge parser 的失败异常文本也不带响应片段。Gemini capacity 继续保留 token/预算与已知 finish 标签，未识别值记为 `UNKNOWN`，日志规范化不改写 SDK 原字段，可用性判定另见下述固定模型响应规则。Django 启动时使用标准 Python warning 日志路由；console filter 只将 `google/genai/_common.py` 的未识别枚举 warning 改为固定 `unknown_enum_value`，保留 warning 级别与其他 warning，不在请求期间修改 warning filters。业务保存和返回的正文/评分 reasoning 不在本批脱敏或删除；当前记录与内容日志的分工见跨系统 OBS-004。
- `resolve-conflict` 在短数据库事务内锁定双方片段，校验版本、状态及待删片段的子关系后，才完成保留片段更新、残余片段创建和舍弃片段删除。`resolve-conflicts` 同样必须提供每一组冲突及双方版本，并在一个事务中采用全部新版；任一待删片段存在直接子片段时整批返回 409 且零写入。外部 LLM 调用不在这些事务中。
- `fragments/merge` 按 UUID 顺序锁定同一用户、同一文章的两个片段，校验双方 `updated_at` 和待删片段的子关系后，在一个短事务内更新保留片段并删除另一片段；重复、过期或父子选择不会部分写入。
- article segment 会在全部 LLM 调用和结果验证结束后进入短事务，先锁定 Article，再按 UUID 顺序锁定实际待替换草稿；任一待删草稿存在直接子片段（包括父子同时位于替换集合）时返回 409 `fragment_state_conflict`，保留全部旧草稿且不创建新片段。
- `FragmentSerializer.parent_fragment` 在 Phase 3 建立正式父子写入契约前保持只读；当前 API 不接受客户端创建或改写父子关系。
- Gemini SDK 固定为 `google-genai==3.5.0`；生成与 embedding 共用显式 Developer API / `v1beta`、SDK `attempts=1` 和 120,000 ms HTTP I/O timeout。应用层仍仅对 503 与网络故障重试：complete 最多 5 次、stream 收到任意首个 chunk 前最多 7 次；429 和首个 chunk 后的故障不重试。SDK 自动 continuation 已关闭，避免在应用重试上界之外续写；固定模型为 `gemini-3.5-flash-lite`，跨 provider 的 None/low hint 映射 MINIMAL，medium/high 分别映射 MEDIUM/HIGH，写作 stream 首发也明确 MINIMAL。各调用方 prompt/输出预算与业务 parser 保持；MINIMAL 不保证零 thinking 或硬费用上限，真实可用性/容量/额度另由 PROV-009/M3 验收。
- Gemini 固定模型响应规则：空/纯空白可见正文、已报告的拒答/截断/其他非正常结束（包括 CONTINUATION）以安全 500 `generation_failed` 拒绝，不送入业务 parser，也不自动重试/修复/续写。stream 的中间 `FINISH_REASON_UNSPECIFIED` 仅为未结束占位，不提前拒绝；它不覆盖已报告 STOP，流末仍明确报告该未结束占位时失败。缺失结束字段保持未知并保留原完整正文/feature parser 规则，不假定为 STOP。已报告非固定型号家族、非法版本或同一 stream 的明确版本变化返回安全 503 `provider_model_unavailable`；已发出正文后只结束为 SSE error，不 replay、不发 done。所有原 HTTP 错误、退避和资源清理保持，未知模型/结束字符串不会原样进入错误描述或诊断。
- `CompleteResult.model` 与 `UsageInfo.model` 继续表示请求型号；新增可选 `metadata` 独立保留 reported modelVersion/finish 与 prompt/candidate/thoughts/total 计数。缺失或无效计数为 None，零为零，stream 按字段采用最新已报告的累计计数，不相加；原 LlmCallLog 整数计数仍用既有兼容规则，不新增 DB 字段或回填旧数据。安全 stdout 另外记录精确 metadata；原 `unattributed_tokens` 含义仍是 total-prompt-candidate，不全当作 thinking；只有全部相关计数可用时才计算精确剩余，未知费用不写成零。JSON/Key/stream 的预算和 SDK 依赖不变，没有发送 temperature/top_p/top_k/candidate_count/旧 thinkingBudget 或 prefilled model turn。
- Gemini 显式 Key 保存/切换/验证成功后，既有 `verificationModel` 记录本次 catalog 请求型号，`verificationResolvedModel` 只来自本次 reported version，缺失为 None；其他 provider 维持原语义。GET 不重验或修改旧验证历史，也不因为 catalog 改名就把旧 2.5 检查改记为新型号成功。当前 reported version 仅接受固定家族与数字 revision 后缀（最长64字符），其他值明确失败，避免反射任意上游值。
- Gemini client、SDK iterator 与底层 HTTP response 在正常、异常、空流及取消路径显式释放；失败的流在退避前释放，Django 响应关闭向内传播。清理失败仅记录异常类型，不覆盖原结果/业务错误。120 秒是每次 HTTP I/O 的限制，外层重试会延长总耗时，不能作为端到端硬 deadline；Gunicorn 的 180 秒 timeout 也不等于 `gthread` 单个请求的墙钟上限。
- Embedding 固定使用 Gemini `gemini-embedding-001`、768 维，与文本生成 provider 分离；仅复用 SDK transport / 资源策略，不重算存量向量。合成 MockTransport 验证不证明真实模型可用性或向量数值兼容，生产迁移及验收见跨系统 [ToDo](https://github.com/YennieP/Fanfic-Assistant/blob/main/docs/ToDo.md) 的 PROV-009。
- `/health/live/` 只验证 Django 进程能够响应；`/health/` 额外执行 `SELECT 1` 验证主数据库可用，失败时返回不含连接细节的 HTTP 503。健康检查不写入业务日志表；Railway 固定使用的 `healthcheck.railway.app` Host 已显式加入允许列表，其他部署域名仍由 `ALLOWED_HOSTS` 环境变量控制。

## 部署

Railway 当前使用 Railpack。仓库同时保留 `requirements.txt` 和 uv 文件时，Railpack 优先执行 `pip install -r requirements.txt`；`.python-version` 将生产 Python 固定为 3.12。`requirements.txt` 必须始终包含 Gunicorn，不能依赖 uv 的可选依赖组。

Railway 服务级 Custom Start Command 已移除，生产当前读取 [Procfile](./Procfile)。deployment `16878416-6ea5-4407-a4ce-e03fd46d7eb1` 的启动日志确认 Gunicorn 使用 `gthread`，并启动 2 个 worker；仓库参数为每个 worker 4 个线程、timeout 180 秒。平台配置仍可能覆盖仓库文件，因此后续部署验收必须继续以实际 deployment 命令和启动日志为准。

### 加密逻辑备份任务

独立的 [Dockerfile.backup](./Dockerfile.backup) 用于 Railway cron service，不替代 web service 的 Railpack / Procfile 部署。容器固定使用 PostgreSQL 18 client，将 `pg_dump --format=custom` 的 stdout 直接送入 age X25519 公钥加密；临时目录只出现密文，上传后清除。每天写入 `daily`，UTC 周日额外写入 `weekly`，UTC 每月 1 日额外写入 `monthly`。任何 dump、加密或上传步骤失败都会以非零状态退出，不把部分执行报告为成功；pg_dump 即使退出码为 0，只要输出不是以 `PGDMP` 开头的 custom 归档（包括空输出），也会在上传前以 65 退出；pg_dump 自身失败（如连库、认证失败，此时输出为空）时保留它自己的退出码与报错。

数据库角色通过 [scripts/db_001_backup_reader.sql](./scripts/db_001_backup_reader.sql) 单独创建或轮换。脚本从执行进程的 `BACKUP_READER_PASSWORD` 读取密码，不包含固定凭据；角色固定为 `backup_reader`，继承 PostgreSQL `pg_read_all_data`，但保持 `NOSUPERUSER`、`NOCREATEDB`、`NOCREATEROLE`、`NOREPLICATION`、`NOBYPASSRLS`，并默认使用只读事务。production 执行必须通过 Railway 私网进入 Postgres，不能为备份重开 public TCP proxy。

cron service 只配置以下变量，值不得写入仓库、日志或 PR：

- `PGHOST`：必须以 `.railway.internal` 结尾
- `PGPORT`、`PGDATABASE`、`PGPASSWORD`，以及固定值 `PGUSER=backup_reader`
- `BACKUP_AGE_RECIPIENT`：由 Railway 外离线保存的 age identity 推导出的 X25519 公钥；cron service 永远不持有私钥
- `BACKUP_S3_BUCKET`、`BACKUP_S3_PREFIX`、`AWS_REGION`
- `AWS_ACCESS_KEY_ID`、`AWS_SECRET_ACCESS_KEY`；如使用短期凭据，可同时提供 `AWS_SESSION_TOKEN`
- 非 AWS 的 S3-compatible provider 可选配 HTTPS `BACKUP_S3_ENDPOINT_URL`

对象存储写入身份只允许目标 bucket 的指定 `daily` / `weekly` / `monthly` prefix 执行 `PutObject`，不授予 `GetObject`、`ListBucket` 或任何 delete 权限。AWS 最小权限示例见 [ops/backup/aws-writer-policy.example.json](./ops/backup/aws-writer-policy.example.json)。bucket owner 负责开启 versioning，并通过 [ops/backup/aws-lifecycle.example.json](./ops/backup/aws-lifecycle.example.json) 分别执行 14 天 daily、56 天 weekly、183 天 monthly 保留；日常 cron 凭据不能修改 lifecycle 或清理对象。若使用不同 prefix，应用模板前必须同步修改三条 resource/filter，不能直接保留示例占位符。

当前使用 Backblaze B2：B2 的写入能力（`writeFiles`）无法与“隐藏文件”分开，只写 Key 仍能隐藏名字已知的对象，而生命周期规则会在隐藏后永久删除它。因此对象名为 `fanfic-postgres-<UTC 时间戳>-<32 位十六进制随机后缀>.dump.age`（每次运行重新生成，同次的 daily / weekly / monthly 三份同名），随机后缀不写进任何日志：`backup_uploaded` 行与 aws 的错误输出里都显示为 `<random>`；后缀无法生成时在 `pg_dump` 之前以 70 退出。B2 的 Application Key 须用 b2 命令行创建为只含 `writeFiles`、限定 bucket 与 prefix；控制台的 “Write Only” 类型会附带 `deleteFiles` 与修改生命周期等权限，不能使用。

部署时应创建独立 Railway service，设置 `RAILWAY_DOCKERFILE_PATH=Dockerfile.backup`、每日 UTC cron schedule 和 `restartPolicyType=NEVER`。首次手动 trigger 只验证安全日志中的 object key（随机后缀已遮掩，在对象存储控制台按日期目录与时间戳找到对象）、密文字节数、密文 SHA-256 与成功状态；不能下载或解密 production 备份。真实恢复只能在另行授权的隔离环境中使用 Railway 外的私钥执行。

任何部署相关改动都必须独立审核以下内容：

- 实际 builder、Python 版本和 package manager
- `requirements.txt`、lockfile 与 Gunicorn 安装路径
- 仓库 Procfile 与平台 Custom Start Command 是否一致
- migration 是否向后兼容
- 环境变量只核对名称与存在性，不把值写入仓库、日志或 PR

生产验收优先使用不写数据的路由、状态码和部署状态检查。涉及真实用户数据的 smoke test 必须另行获得明确授权。

## License / Author

Author: Yanxi Pan.

Copyright (c) 2026 Yanxi Pan. All rights reserved. See [LICENSE](./LICENSE).

本仓库采用版权保留声明，不采用开源许可证。
除适用法律或 GitHub 平台条款允许的范围外，将原创代码或文档用于其他项目、修改或再分发须事先获得作者书面许可；商业和非商业复用均不自动获得授权。
GitHub 平台内的查看与 fork 权限，以及第三方依赖和素材各自的许可证，仍然有效。

Public availability does not grant a general reuse license.
GitHub platform permissions and third-party licenses remain
in effect. The full notice and permission contact are in [LICENSE](./LICENSE).
