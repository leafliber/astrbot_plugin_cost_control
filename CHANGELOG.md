# Changelog

本文件记录成本控制插件(`astrbot_plugin_cost_control`)的版本变更。

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/),版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [0.5.0] - 2026-12-26

### AstrBot 兼容性

- 修复 AstrBot 4.30 加载管理面板时的元数据校验错误。面板采用新版 `views` 声明和 Bridge SDK，同时保留旧版 `pages` 入口。最低支持版本仍为 AstrBot 4.25.5。
- 预算、报表、趋势和清理操作兼容新版请求记录与旧版历史表。没有实际用量的失败或中止请求不计按次费用。
- 在 AstrBot 4.30 上按实际使用的提供商和模型核算多步工具调用及回退请求，避免把同会话的后台插件调用算入当前用户的请求。

### 管理面板与诊断

- 总览增加插件成本与缓存命中率排行，明细支持按插件聚合。旧版无插件标识的记录单列为「旧版未归属」。`/cost` 仍只显示当前会话。
- 缓存诊断按适配器生成工具签名，长提示词优先显示实际变更，缩短新增的工具快照。历史记录保持原样。
- 设置中可调整图片归因估值，默认每张 85 Token，仅影响归因展示。
- 优化 SQLite 连接池和近期记录查询，沿用旧库时间格式。修复 37 个 mypy 类型错误，补充跨版本回归测试。

## [0.4.1] - 2026-09-12

**全面审查修复版本**：修复覆盖入口钩子、计费、预算、存储、报表、Web API 与前端面板的 51 项一致性缺陷，完整问题清单及验证边界见 [AUDIT.md](AUDIT.md)；同版本包含峰谷分时定价层，安装要求统一为 AstrBot >=4.25.5。

### 全面代码审查修复（2026-09-06）

- 修复总开关/平台范围失效、同会话归因串用和响应模型归集错误。
- 修复缓存用量划分、跨货币价格继承、非线性定价跨调用汇总、免费服务档及非法动态成本；强化表达式资源限制。
- 修复全局备用 Provider 不生效、降级重复调用与统计漏记、用户预算时间窗口及历史成本口径。
- 修复并发通知、数据库初始化/旧表迁移、夏令时边界和报表样本截断。
- 修复自动保存与刷新竞争、设置字段绑定、部分配置覆盖、清空操作协议及汇率保存失败误报；对无效价格严格拒绝写入。
- 修复 AI 诊断预算币种/局部花费与输出结构、命令部分失败、缓存诊断结构漏检及价格源同步隔离。
- 增加真实 SQLite、并发、入口钩子、ReactDOM 生命周期与界面回归；重建插件面板静态产物。
- 补齐工具循环请求的累计 Token 采集兼容路径，并在卸载时撤销本实例 Cron、关闭数据库连接池；明确宿主逐轮数据缺失的统计边界。
- 统一安装声明为 AstrBot >=4.25.5；完整问题清单及验证边界见 [AUDIT.md](AUDIT.md)。

### 新增

- 新增独立 `pricing_schedules` 峰谷分时定价层：支持 IANA 时区、星期、跨午夜、全日时段，以及基础价倍率或完整计费规则替换。
- 定价页新增分时策略编辑器；明细页展示每次调用命中的计价时段。

### 改进

- 成本聚合对启用分时策略的 Provider 保留 UTC 分钟粒度，预算、总览、趋势、日报和 `/cost` 命令均按历史调用时刻选择价格。
- 补充记录新增 `pricing_period_id` / `pricing_period_name` 审计字段及幂等 SQLite 迁移。
- `pricing_multipliers` 聚类倍率支持下限改为 0：0 表示该 AstrBot Provider Source 分组计零成本（免费分组）。全链路生效于成本估算、预算比较、聊天命令与日报；同时修复计费内部 `or 1.0` 兜底会把 0 倍率吞回 1 倍的缺陷。
- `pricing_schedules` 分时倍率支持下限改为 0：0 表示该时段计零成本（免费时段），可与聚类倍率任意叠加。

### 修复

- **数据安全**：`delete_provider_data` 改为 fail-closed——provider 枚举失败/配置结构异常时直接拒绝删除（此前降级为空列表会让活跃性校验形同虚设，活跃 Provider 数据可被不可恢复清空）；同时补删 `price_selections[provider_id]` 残留。
- **沙箱**：计费表达式防字符串重复爆炸——`has(("a"*1000)*1000*100, ...)` 此前可通过全部校验并在每次 LLM 请求热路径分配百 MB～GB 级内存；字符串字面量现以 `_SafeStr` 代理注入，重复/拼接结果超过 10k 字符即抛错，保存前校验与求值两层拦截。
- **AI 诊断**：归因取样方向修正——`query_supplements` 为最新优先，旧的 `sups[-20:]` 取到的是最旧 20 条，改为 `sups[:20]`。
- **AI 诊断**：预算维度不再上报假数据——局部维度（每会话/每用户/每模型·每日）token 用量恒 0 的问题改为上报当日最大主体用量（用户维度经补充表按 user_id 聚合）；cost 限额补齐 `cost_used` / `cost_ratio` 用量与 `currency` 货币口径。
- **缓存诊断**：`/cache` API 的 token 总量改为窗口 SQL 全量聚合（此前只是最近 `limit` 条样本的截断值却按窗口总量展示，响应新增 `sampled_supplements` 标明样本数）；`/cache` 命令「显示最新 5」实际取的是最旧 5 条，已修正。
- **命令**：`/report weekly|monthly` 参数恢复生效——AstrBot 不改写 `event.message_str`（仍含命令名），旧的整串比较永远不命中、静默回退 daily；改为从 handler 签名参数（AstrBot `parsed_params` 注入 kwargs）读取时间窗。
- **计费**：Anthropic 1h 缓存写（2× 价）恢复识别——AstrBot 4.25.5 的 `ProviderRequest` 没有 `extra_body`/`headers` 字段，旧的请求侧提取链路是永不触发的死代码（`cache_ttl_1h` 恒为 False）；已删除，改从响应侧 `usage.cache_creation.ephemeral_1h_input_tokens` 细分判定并贯通 `cc1h` 变量计价。
- **计费**：DeepSeek `prompt_cache_miss_tokens` 不再被当作 `cache_creation` 双重计费——miss token 已在 `input_other` 里，此前再按缓存写收一遍 ≈ 2 倍；DeepSeek 缓存本无写入费。`cache_read` 仍取 `prompt_cache_hit_tokens`。
- **预算**：`per_model_daily` 不再拿当前会话用量冒充模型用量——常见路径 `req.model` 为 None（AstrBot 用 provider 默认模型），此前配置了该限额的用户会被会话用量误拦截；现在解析 `provider.get_model()`（与 `ProviderStat.provider_model` 同源）后按真实模型用量评估，彻底解析不到时按 0 计。
- **性能**：面板「立即同步」汇率不再卡住整个 bot——`sync_rates` 的阻塞 urllib 请求下沉线程；价格目录同步的 `load_catalog` / `save`（数 MB JSON）同样下沉线程。
- **性能**：定价相关端点不再每请求全量同步解析数 MB 价格目录——`_load_catalog` 按 `(mtime_ns, size, inode)` 缓存已解析实例，`PriceCatalog.save` 的原子替换（新 inode）落盘即自动失效。
- **计费**：显式 `cache_creation: 0` 不再被 `or input_price` 兜底吞成 input 价（`per_token` / `per_tier` 两处）——0 是合法单价（显式免费，如 New API `create_cache_ratio: 0`），缓存写免费场景此前被多计费；未配置（缺字段）时仍按 input 价计，行为不变。
- **汇率**：`convert` 对未知货币（不在内置表且从未同步，如 VND/CAD）不再隐式按 USD（rate=1）换算，改为返回原值——此前非内置货币定价的成本会被再乘目标汇率、虚增数个数量级。
- **迁移**：`fix_mislabeled_cost_currency` 改为经 `migrations` 标记只执行一次——此前每次启动按「当前」定价重标历史 USD 行的货币符号（金额不动），用户事后加非 USD 定价会造成记录页口径错乱。
- **报表**：一条坏记录不再让整份报表静默变空——会话成本与 `cost_by_model` 逐行计算失败（如 `tiered_expr` 运行时除零）按 0 跳过并告警；日报推送的成本聚合同样逐行容错（此前整体归零）。
- **报表口径**：会话成本优先用固化的 `cost_amount` + `currency_symbol` 按当前汇率换算（与明细页一致，不再按当前定价重算历史）；`per_request` 模式按 distinct `(provider, request_id)` 精确计一次，不再恒显示 0。

## [0.4.0] - 2026-08-30

**定价体系大版本**：新增多源价格目录与 `per_tier` / `tiered_expr` 动态计费，供应商倍率落地为 AstrBot Provider Source 聚类维度并提供已下线 Provider 数据清理；同时集中修复多货币金额口径（P0）、SQLite 并发稳定性与 Mixin 命令绑定问题。

### 新增

#### 多源价格目录

- **公共价格源同步**（#10）：可同步 models.dev、LiteLLM、OpenRouter 三个公共目录；每个已配置的 New API Provider 按 URL 去重后作为独立价格源。
- **候选比价**：定价页按模型比较多源候选价格，用户确认后才覆盖自动匹配结果；选择走乐观更新，响应携带生效价格摘要。
- **定时同步**：价格同步可手动触发，也可按配置的 Cron 自动执行（`price_sync`，默认 `0 4 * * *`，自动开关默认关闭）；单个源失败保留上次有效目录，整体同步串行、原子。
- **源状态可视化**：定价页新增源状态栏（`SourceStatusBar`），展示各价格源的启用与同步状态。

#### 动态计费模式

- **`per_tier`**（#10）：按上下文长度 / 服务层级（如 batch）匹配不同费率档，配套层级编辑器。
- **`tiered_expr`**（#10）：New API 兼容的动态表达式计费；表达式经安全校验（白名单算子、无副作用）后才执行。
- **性能**：候选匹配记忆化 + 自动匹配预算落表，计费热路径不再全量模糊扫描。
- 新增配置项：`price_sources`（源开关与 `newapi:<provider_id>` 绑定）、`price_selections`（用户确认的目录价格选择）、`price_sync`（定时同步开关与 Cron）。

#### 供应商倍率

- **`pricing_multipliers`**：按 AstrBot Provider Source 聚类对内置模型表 / 自定义单价统一乘以倍率（0.01–100，缺省 1 倍），影响成本估算、预算比较、聊天命令与日报全链路。
- **定价目录侧栏**：定价页新增供应商目录（`PricingCatalog`），可浏览每个聚类下的模型列表与当前倍率并就地编辑。

#### 已下线 Provider 数据清理

- 定价页「已删除供应商残留」卡片：支持永久删除对应 Provider 的原生用量记录、插件补充记录与旧定价。
- 新增 `POST /actions/delete_provider_data`；数据层新增 `delete_usage_by_provider` / `delete_supplements_by_provider`；时间序列化统一带 UTC 偏移。

#### 内置定价与设置页

- 内置默认定价增补 aion-3.0 / aion-3.0-mini、claude-opus-5 / claude-opus-5-fast 等新模型，为 claude 系列补 `:batch` 半价档；移除 aion-1.0*、claude-3.5-haiku 等过时条目。
- 设置页新增「每日日报」独立面板（`SettingField.group` 配置分组），字段帮助文本说明 `/sid` 获取目标会话 UMO 的方式。

### 变更

- **定价聚类维度重构**：废弃按模型名前缀推断供应商的内置白名单，改由 AstrBot Provider Source + provider 的 `provider_source_id` 推导聚类，倍率作用点从模型家族收敛到具体 provider。
- **AstrBot 4.25+ source 架构兼容**：provider 无顶层 `api_base` 时从 `provider_sources` 回填并统一剥离 `/v1` 后缀。
- 新建定价草稿默认跟随主货币。
- Provider 定价卡移除模型名与 Provider ID 的双 ID 冗余显示；卡片展开/收起状态在刷新后保持记忆。
- dashboard 静态资源 cache-bust 改用内容 hash。

### 修复

- **多货币换算审计修复**（#9，5 处 P0 金额口径错误）：
  - `backfill_cost_amounts` 固化原始计费货币而非一律误标 USD，并新增迁移修正旧版误标的历史行（不动已固化金额）。
  - `query_user_cost_total` 改为按主货币口径返回，消除预算比较、`check_budget`、`/budgets` API 三处调用方的双重换算。
  - `/cost` 命令逐行换算到主货币后求和，不再混合货币直接相加。
  - `/budgets` API 全局 5 维与 override 限额先换算到主货币再比较，消除 ratio / exceeded 错判；新增 `limits_cost_main` 字段，前端预算页展示统一主货币口径。
  - override 超限消息与明细回退路径统一主货币口径。
- **日报推送金额按主货币换算**并使用对应货币符号（#8）。
- **`/budget` 命令报错 `'Main' object has no attribute 'get_budget_overrides'`**（#12）：mixin 属性继承不可达，改用直接函数调用。
- **Mixin 模式命令权限 404 / 绑定失效**：新增 `_command` 装饰器统一改写命令处理函数的 `__module__` 为主模块路径。
- **SQLite 并发稳定性**：启用 WAL、busy timeout、NORMAL 同步与连接池限制，降低并发下的 "database is locked"；store 静默异常改为告警日志，提升可诊断性。
- **OpenAI Responses API 缓存读取 token 解析**：`_extract_cache` 新增 `input_tokens_details.cached_tokens` 兜底；同时修复 AI 诊断默认 Provider 推断的循环导入。

### 工程

- 新增 `.gitattributes` 规范化构建产物换行（`eol=lf` + linguist-generated），消除幽灵 diff。
- 新增 / 扩充测试：价格源同步、价格目录、表达式求值、成本与预算回归、定时日报、供应商残留清理、ISO 时间、AI 诊断、补充采集（Responses API）、聚类倍率。

## [0.3.0] - 2026-07-13

**AI 成本诊断**与 **定价页面交互** 的集中打磨版本。补齐诊断免责声明、修复嵌入式 webview 下按钮失效的兼容性 bug,并统一定价匹配徽章的视觉风格。

### 新增

#### AI 成本诊断

- **「仅供参考」免责声明**：诊断面板在空闲态描述下方与结果页脚均加上「诊断说明仅供参考」提示,提醒用户 LLM 输出不应作为自动处理依据,仅用于辅助判断。

#### 定价页面

- **统一定价匹配徽章**：「未定价 / 内置匹配 / 自定义」三种状态统一为圆角徽章形式 (`pricing-badge`),配色按严重度区分:
  - **未定价** — 浅红底 (`--bad` 12% 底),保持现有「有/无用量」两种背景色变体。
  - **内置匹配** — 灰色徽章 (`--text-dim` 12% 底)。
  - **自定义** — 蓝色徽章 (`--accent` 12% 底)。
- **三态视觉对齐**:徽章位置、间距、内边距在三种状态间保持一致,方便用户扫视比对。

### 变更

#### 定价页面

- **自定义定价默认折叠**:拥有自定义定价的 Provider 卡片默认收起,仅展示汇总 (输入/输出 单价 + 货币),与「内置匹配」卡片一致;只有「未定价」卡片默认展开,提示用户需要补价。仅修改初始态,用户点击展开后行为不变。

#### AI 成本诊断

- 描述文字内的免责声明独占一行排版,避免与正文挤在一起造成视觉噪音。

### 修复

- **设置页「清除选中模块」按钮无反应**:嵌入式 webview 中 `window.confirm()` 被拦截或静默返回 `false`,导致 `doPurge` 直接 return。改为**两段式点击确认**(页内交互,不依赖原生弹窗):首次点击按钮文案变为「⚠ 确认清空」并显示 4 秒倒计时提示,4 秒内再次点击执行,超时自动放弃。
- **定价页「重置全部」按钮无反应**:同上根因,一并改造为两段式确认,armed 时按钮切换为红色 `danger` 变体,提升警示性。
- 移除旧的 `.pricing-match` / `.pm-ov` 徽章样式,避免残留类名残留导致新样式被覆盖。

### 工程

- 前端 `npx tsc --noEmit` 与 `vite build` 均通过。

## [0.2.1] - 2026-07-09

增量迭代版本。聚焦 **上下文归因维度细化**、**缓存诊断体验优化** 与 **前端交互打磨**。

### 新增

#### 上下文归因

- **`extra` 维度拆分**：将 `extra_user_content_parts`（插件注入的额外内容块）从 `user` 维度中拆出，单独作为 `extra` 维度统计。`user` 现仅含当前轮 `prompt` 文本 + 图片/音频等媒体块，`extra` 独立估算所有注入块（含文本与图片/音频等非文本块），二者不再合并。
- **非文本块估算覆盖**：新增 `_content_part_tokens()`，覆盖 `text` / `think` / `image_url`（≈85 token）/ `audio_url`（≈200 token）全部块类型；`total` 改为五维之和（system + tools + history + user + extra）。
- **注入差追踪 `extra`**：`pop_injection` 的 `injected` 从 3 维扩展到 4 维，插件注入到 `extra_user_content_parts` 的内容也被捕获。
- **组件占比悬浮提示**：鼠标悬停在图例项上显示各维度（system / tools / history / user / extra）的简介与可能来源说明。
- **计算说明**：上下文归因与缓存诊断各自新增估算说明（标注算法口径并声明基于样本数据估算），展示在占比图表正下方。

#### 缓存诊断

- **优化潜力「优秀」档**：新增命中率 ≥80% 的「优秀」等级（绿色加粗），优秀时不显示排查建议。

#### 设置页

- **汇率折叠栏**：汇率展示改为默认收起的下拉栏，点击「查看 N 个汇率」展开。
- **「高级」面板**：「生效平台」从「总开关与全局」移至独立的「高级」面板，标题旁带「高级」徽标。

### 变更

- **优化潜力分档口径**：从基于 `potentialPct`（成本降低比例）改为基于平均缓存命中率直接判定：≥80% 优秀 / 60–80% 低 / 40–60% 中 / <40% 高。
- **主货币切换全局刷新**：切换主货币后自动重新拉取 config 更新货币代码，并刷新所有页面数据，确保费用显示同步更新（此前其他页面不会更新）。
- **README 安装方式**：新增「通过插件市场安装」并标记为推荐，置于三种安装方式之首。

### 修复

- **切换 tab 页面晃动**：不同页面内容高度差异导致垂直滚动条出现/消失，引起横向布局偏移。通过 `scrollbar-gutter: stable` 为滚动条槽预留固定空间解决。
- **缓存破坏事件变更内容溢出**：变更摘要行 grid 列从 `auto` 改为 `minmax(0,1fr)` 并加 `overflow-wrap: anywhere`；diff 详情文本 `white-space` 从 `pre` 改为 `pre-wrap`，长内容自动换行不再超出对话框。

## [0.2.0] - 2026-07-05

第二个稳定版本。本版本围绕 **多货币结算** 重构了成本计算链路，新增 **首页成本趋势图** 与多币种预算 / 定价 UI，确保最终结算与显示始终对齐到用户选定的主货币。

### 新增

#### 多货币支持（核心）

- **主货币切换**：设置页新增「主货币」下拉，内置 USD / CNY / EUR / GBP / JPY / KRW / INR / HKD / SGD / TWD / RUB / BRL 共 12 种货币。所有费用（预算比较、告警文案、命令输出、UI 显示）统一换算到主货币口径。
- **汇率同步**：从免费 API（`open.er-api.com`，无 key）一键拉取最新汇率并持久化到 `config.json`；默认静态汇率兜底（含 USD）。同步失败不阻断使用，回退到内置表。
- **汇率展示**：设置页新增「汇率同步」面板，展示各币种相对 USD 的当前汇率与最近同步时间；后端返回的 `currency_symbol` / `exchange_rates` / `exchange_rates_updated_at` 字段同步进前端全局状态。
- **预算独立货币**：5 维全局预算（global_daily / global_monthly / session_daily / session_monthly / user_daily）中每一维度的 cost 限额可独立选择货币（`budgets_cost_currency`），存于主货币口径前自动按汇率换算；未设置则跟随主货币。
- **override 独立货币**：每条 override（umo / provider / user）可独立指定 cost 限额货币，比较前换算到主货币；UI 状态条同步显示该条规则的消费与限额。
- **定价条目独立货币**：每个 Provider 的自定义定价条目支持指定货币（per_token / per_turn / per_request），保存到 `price.currency` 字段。
- **记录原始金额固化**：`CostSupplement` 表新增 `cost_amount` + `currency_symbol` 列，记录保存时的原始金额与货币符号；明细行展示按记录原始货币，聚合展示按主货币。新字段 `cost_original` 由后端返给前端。
- **统一金额存储模型**：内置定价统一以 USD 为基准，跨币种运算一律经过汇率换算，不依赖货币符号切换。

#### 首页可视化

- 新增「成本趋势（近 N 天）」面积图，与「用量趋势」并排显示：Y 轴标签使用当前主货币符号，Tooltip 显示 4 位小数精确成本。后端 `api_timeline` 增加 `cost_series` 字段（按 (bucket, model) 粒度核算后聚合到桶）。

#### 后端 API

- `POST /actions/sync_rates`：手动触发汇率同步，立即返回最新汇率表与同步时间。
- 所有成本相关响应（`/overview`、`/budgets`、`/records`、`/records/aggregate`、`/compare`、`/timeline`、`/pricing`、`/alerts`、`/config`）统一主货币口径，响应增加 `currency_symbol` 字段。

### 变更

- **存储列增加 + 幂等迁移**：`cost_supplements` 表新增 `cost_amount` 和 `currency_symbol` 两列；启动时自动 `ALTER TABLE ADD COLUMN`（旧库无脑覆盖，安全；多次启动无副作用）。
- **历史数据回填**：启动时一次性为 `cost_amount IS NULL` 的存量记录补算（按当前 USD 口径定价 + 汇率换算），失败行保持 NULL，由展示层回退重算。
- **`fmtCost` 接口扩展**：前端 `fmtCost(n, symbolOrCode?)` 支持传入货币代码或符号字面量；缺省回退到全局主货币。
- **预算比较全路径换算**：全局 cost 限额、override 限额、`query_user_cost_total` 用户成本，全部先按 `budgets_cost_currency` / `cost_currency` / 主货币 → 主货币换算再比较。

### 修复

- 修正 override cost 限额比较 bug：旧实现以原始货币金额直接与（已换算的）used 比较；现统一在主货币口径下比较。
- 修正 `get_main_currency` 历史 `$` 值兼容：自动归一化为 `USD`。
- 移除首页硬编码 `USD · xxx` 文案。

### 兼容性

- 配置文件通过 `deep_merge(CONFIG_DEFAULTS, ...)` 向后兼容：旧库仅 `enabled` / `refresh_time` 等字段也能正常加载；新增 `currency_symbol` / `exchange_rates` / `budgets_cost_currency` 自动按默认值生效。
- 数据库迁移幂等：已存在列不会被重复添加；`extend_existing` 保证热重载安全。
- 公共 API 字段类型不变（仅为 cost 类型响应增加可选 `currency_symbol` 字段，不影响原有调用方）。

## [0.1.0] - 2026-06-23

首个完整版本。覆盖从数据采集、预算拦截、高级分析到可视化的完整链路。

### 新增

#### 数据采集

- 基于 AstrBot 原生 `ProviderStat` 表的四维 token 用量聚合(会话 / 用户 / 模型 / 全局)。
- `on_llm_response` 钩子补充采集 `TokenUsage` 与 `raw_completion` 中的缓存字段(`cache_read` / `cache_creation`),写入自有补充表 `CostSupplement`。
- 内置 1000+ 模型定价表(OpenRouter 全量同步),支持 `per_token` / `per_turn` / `per_request` 三种计费模式;用户自定义定价可按 provider 覆盖。

#### 预算控制

- **5 维全局预算**:单会话每日 / 单用户每日 / 单模型每日 / 全局每日 / 全局每月,token 与美元双限额。
- **局部阈值(override)**:按 `umo` / `provider` / `user` 三类目标单独限流,优先级高于全局,命中即短路。
- **三种超限处理动作**:
  - `stop` —— 硬拦截(`stop_event` + 文案)。
  - `fallback` —— 自动切换备用 Provider(钩子内直接调用、复用 prompt、可截断历史、usage 归因),全失败降级拦截。
  - `warn` —— 仅发警告,不中断请求。
- **备用 Provider 库**:面板配置,与 `fallback` 动作共享。
- **per_user 跨会话聚合**:从补充表按 `user_id` 聚合真实用户用量(原生表无此字段)。
- 可配置每日刷新时刻 `refresh_time`(本地时区,遵循 AstrBot 主配置时区)。

#### 缓存破坏诊断

- 自动识别四类导致 prompt cache 失效的原因:上下文重置、system prompt 变更、工具定义变更、消息顺序漂移。
- 记录 system / tools 差异 diff,命中率低于阈值时告警。

#### 上下文归因

- 在 `on_llm_request` head / tail 双钩子快照上下文,估算 system / tools / history / user 各部分 token 占比。
- 可配置采样率。

#### 提示词优化

- system prompt 静态分析:长度、token 估算、冗余度、可缓存性评分与建议。
- `/optimize rewrite` 经配置的 Provider 改写并返回精简版。

#### 可视化面板(Plugin Page)

- AstrBot WebUI 内嵌 React 仪表盘,7 个页面:总览 / 明细 / 预算 / 缓存 / 上下文 / 定价 / 设置。
- 预算、定价、备用库所见即所得编辑,自动保存、热生效(无需重载)。
- 跟随 AstrBot 深色模式;bridge 握手轮询兜底;标准 `{success, data}` 信封。

#### 告警与报表

- 主动推送超限告警,带冷却去重。
- 定时日报(`CronJob`,可配置时间与推送目标)。
- 历史数据保留期可配置(默认 90 天)。

#### 聊天命令

- `/cost`、`/budget`、`/optimize [rewrite]`、`/cache`、`/report [daily|weekly|monthly]`、`/attribution`。

#### REST API

- 暴露 `overview` / `records` / `budgets` / `cache` / `attribution` / `pricing` / `config` / `actions` 等端点(需 dashboard JWT),供面板调用。

### 工程

- Mixin 架构:主类组合 `cost_control/` 下 12 个子域 Mixin,职责单一。
- 热重载安全:`CostSupplement` 配置 `extend_existing`;`register_web_api` 幂等;惰性状态字典。
- 全链路异常降级:钩子、命令、API 均捕获异常,绝不拖垮 AstrBot。
- 前端源码 `frontend/`(Vite + React + TypeScript + recharts),构建产物提交 git 以支持零构建部署。
- 开发工具链:`uv` + `ruff` + `pytest` + `mypy`。

[0.1.0]: https://github.com/leafliber/astrbot_plugin_cost_control/releases/tag/v0.1.0
[0.2.0]: https://github.com/leafliber/astrbot_plugin_cost_control/releases/tag/0.2.0
[0.2.1]: https://github.com/leafliber/astrbot_plugin_cost_control/releases/tag/v0.2.1
[0.3.0]: https://github.com/leafliber/astrbot_plugin_cost_control/releases/tag/0.3.0
[0.4.0]: https://github.com/leafliber/astrbot_plugin_cost_control/releases/tag/0.4.0
[0.4.1]: https://github.com/leafliber/astrbot_plugin_cost_control/commit/2b53332e691fd22d959d680833bc93b1785c62f7
[0.5.0]: https://github.com/leafliber/astrbot_plugin_cost_control/releases/tag/0.5.0
