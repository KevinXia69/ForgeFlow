# ForgeFlow

**从采购或生产异常，到经过核验的 ERP 变更。**

ForgeFlow 将 AI 问答、资料检索、约束规划、人工审批和执行回读连接到同一个工作台。
你可以调查供应商取消或生产中断，审阅具体恢复方案，批准明确的动作，再检查 ERP 中
实际发生的变更。安装包在本机启动 Odoo 20、数据库、知识服务和后台任务。

[打开公网工作台](https://forgeflowagent.com/app/) ·
[本地安装](#本地安装) ·
[基准结果](#基准结果) ·
[一个恢复案例](#一个恢复案例) ·
[架构](#架构) ·
[源码安装](#源码安装) ·
[English](README.md)

![ForgeFlow 工作台首页](docs/images/local-workbench-home.png)

*公网和本地共用同一套工作台界面。*

## 公网还是本地

公网和本地都可以直接进入工作台，无需账号、密码或邀请码。公网按浏览器配置文件分开保存案例，多个访客共用演示公司，请只使用合成数据。本机的浏览器共用这台电脑的操作员工作区。

| 形态 | 适合 | 数据与模型 |
| --- | --- | --- |
| **公网工作台** | 不安装 Docker，直接评审产品 | 独立的案例历史、共享演示公司和预配置模型 |
| **本地安装** | 在自己的电脑上运行 | 本机 Odoo 20、PostgreSQL、Qdrant 数据；用户自己的服务 Key |

公网审批后的 ERP 变更可能影响其他访客看到的业务数据。清除浏览器 Cookie 或重置演示环境后，可能无法继续访问先前的案例。本地安装的数据与公网分开保存。

可以先试用[三个示例](docs/en/workbench-guide.md)，了解采购制度、产品参数和历史采购恢复案例。

## ForgeFlow 交付什么

| 能力 | 业务结果 |
| --- | --- |
| **证据驱动的调查** | 把异常与受影响订单、现有供给、库存和相关业务规则关联起来。 |
| **约束驱动的恢复规划** | 使用 OR-Tools CP-SAT，在选定场景的数量、时间、资源和经济约束下计算采购与生产方案。 |
| **绑定批准的受控执行** | 把具体方案绑定到一次授权决策，然后执行方案中记录的业务动作。 |
| **独立的 ERP 验证** | 从 ERP 回读执行后的记录，并保持方案、执行日志和验证结果之间的关联。 |

## 基准结果

**两项选定的 ERP-Bench 恢复任务均为 100/100。**

| 恢复任务 | 原始 verifier 得分 | 通过的适用规则 |
| --- | ---: | ---: |
| 供应商取消 — 任务 `2280` | **100 / 100** | **51 / 51** |
| 工作中心停机 — 任务 `2299` | **100 / 100** | **95 / 95** |

*已记录的产品审批工作流验收 · Odoo 19 合成场景 ·
2026 年 10 月 · 被评估源码 `bf880f2` · 原始 ERP-Bench verifier。*

[供应商取消报告][a-report] ·
[供应商取消原始得分][a-score] ·
[工作中心停机报告][b-report] ·
[工作中心停机原始得分][b-score]

这些基准记录保存在一个固定的公开提交中。当前源码树包含的是 Odoo 20 集成；表中标识的是这些历史结果所使用的环境。

## 一个恢复案例

某供应商取消了一笔 **3 件**的采购，该采购关联到一张 **13 件**的销售订单。恢复方案需要协调 **5 张销售订单、共 50 件**的需求。

ForgeFlow 替换失效采购，同时保留仍然有效的供给安排：

![供应商恢复案例：3 件失效供给、13 件直接关联需求，以及 5 张销售订单共 50 件的规划范围。计划覆盖由 7 件库存、40 件保留制造和 3 件替代采购组成。](assets/readme/forgeflow-recovery-case-en.png)

**计划供给：** 成品库存 **7 件** + 保留制造 **40 件** + 替代采购 **3 件** = **50 件**。

对于直接关联的订单，方案用组合后的成品库存、保留制造和替代供给覆盖全部 **13 件**。

批准后的恢复产生 **2 个采购单据动作** 和 **7 个已验证执行步骤**，随后得到 **51/51** 的原始 verifier 结果。

[已记录案例与方案][case-record] · [执行回执][a-execution]

## 架构

ForgeFlow 把模型驱动的调查、数值规划和业务执行分开。控制层持久化任务进度，并校验从一个阶段进入下一个阶段的权限。

![ForgeFlow 恢复架构：业务输入进入 Router、调查 Worker、CP-SAT 规划器、人工批准、Executor、Verifier 和受跟踪的结果；共享 Control Engine 保存上下文、任务、持久动作和授权。](assets/readme/forgeflow-architecture-en.png)

工作台助手通过只读工具解释受业务范围约束的证据。调查运行时可以生成结构化的方案请求。CP-SAT 求解数值约束，受控执行路径应用已批准的动作。

人工上报和后台扫描发现同一次采购取消时，共用一张工单。如果调查在收到补答后中断，新的执行者会重新核对原业务对象、补答内容和当前权限。ERP 写入结果不明时，系统先核对原操作，避免重复执行。

[任务恢复](src/forgeflow/superagent/engine.py) ·
[Router 与 Worker](src/forgeflow/superagent/workers.py) ·
[方案准备、执行与验证](src/forgeflow/superagent/plan_effects.py) ·
[API 与工作台操作](src/forgeflow/api/app.py)

## 知识与业务事实

文档知识和 ERP 记录承担互补的职责。文档提供政策与产品背景；结构化 ERP 查询确定恢复决策所需的标识、数量、日期和状态。

源码包含文档处理和语义检索模块。语义回答适配器在检索前应用服务端解析的租户、文档代次和访问控制范围，并支持配置的 embedding 与 reranking 服务。

[受范围约束的语义回答](src/forgeflow/knowledge/semantic_answer.py)

## 本地安装

启动支持 Linux 容器和 Compose v2 的 Docker。Windows 和 macOS 可用 Docker Desktop，
Linux 可用 Docker Engine。[下载并解压当前源码](https://github.com/KevinXia69/ForgeFlow/archive/refs/heads/main.zip)
或克隆仓库，打开目录中的启动器。主机无需另装 Python 或 Node.js。

| 系统 | 启动或重新打开 |
| --- | --- |
| Windows | 双击 [Start-ForgeFlow.cmd](installer/Start-ForgeFlow.cmd) |
| macOS | 打开 [Start-ForgeFlow.command](installer/Start-ForgeFlow.command) |
| Linux | 在仓库根目录运行 `bash installer/start.sh` |

首次启动会联网构建应用和 Odoo 镜像，打开一次性配置页。填入自己的服务 Key 并完成连接测试后，
打开[本地工作台](http://127.0.0.1:17800/app/) 即可使用。启动器会自动沿用原安装的工作区和数据。

[旧版 v3.11.0 下载包](https://github.com/KevinXia69/ForgeFlow/releases/tag/v3.11.0)
发布时仍使用邀请码。要体验当前免登录版本，请使用上方源码启动器。
测试平台和范围见[安装验收](docs/LOCAL_INSTALL.md#installation-acceptance)。

## 公网即用，本地填写自己的 Key

[公网工作台](https://forgeflowagent.com/app/) 提供默认模型，直接使用即可。
可选的个人模型密钥只在当前页面内存中保留，刷新即清除。本地安装按使用的服务配置密钥。

| 服务 | Key | 用途 |
| --- | --- | --- |
| 对话与调查 | 选择支持的服务商或本地 Ollama | 模型推理、工具调用和声明的图片能力 |
| 联网搜索 | DeepSeek | 官方搜索工具的辅助模型；官方 DeepSeek 对话可复用同一个 Key |
| 文档处理 | DashScope | DocumentMind 企业资料解析 |
| 语义检索 | SiliconFlow | 向量化与重排序 |

官方 DeepSeek 对话共需三种 Key；其他云端对话服务还需独立的 DeepSeek 搜索 Key，
合计四种。Ollama 本地模型无需对话服务 Key，但搜索、文档和语义检索仍需要。
每次联网搜索也会产生 DeepSeek 辅助模型用量。

本地支持 DeepSeek、Nebius、OpenAI、Anthropic、Google/Gemini、OpenRouter、
DashScope/Qwen、SiliconFlow、Ollama 和自定义端点，提供四类协议路径。
具体兼容组合和图片/工具能力限制见[安装指南](docs/LOCAL_INSTALL.md#provider-and-protocol-matrix)。

保存配置前必须通过真实的对话连接与工具调用测试，该测试可能产生模型用量。
它不代表独立的文档解析、语义检索或联网搜索账号也已通过验证。

Qdrant、PostgreSQL 和 Odoo 在本机运行，内部密码由安装器生成。模型和文档服务会
使用你自己的 API 账号并产生相应费用；本地部署不等于所有推理离线运行。

## 本地能力

- **带证据的问答：** 流式回答、临时文件/图片附件、可打开原文版本的引用。
- **企业知识库：** 上传资料、查看解析状态与原文块、检索已发布且有权访问的资料。
- **三条示例入口：** 采购制度参考、明确标注的资料参数对照、历史合成恢复示例。
- **ERP 与恢复规划：** 查询采购、销售、库存、BOM 和生产事实，处理受支持的多产品采购、
  多层 BOM 和多个制造订单恢复。
- **人工审批和执行：** 审批绑定具体版本与动作，执行后保留逐操作回执和独立回读结果。
- **持续任务：** 来源轮询、调查调度、任务状态和异常结果持久保存。

聊天不能审批或执行。安装后的演示业务数据是合成数据，经过审批的动作会实际写入本地
Odoo；标注为历史示例的页面保持只读。自动物料替代、任意 ERP 即插即用和全工厂排程
不属于已支持范围。[详细能力边界](docs/en/current-capabilities.md)。

首次安装后，可以查询已取消的采购单 `FF-LOCAL-PO-001`。订单需要 12 件成品，仓库中有
20 件组件，没有成品库存，恢复计划可以演示如何重新采购全部 12 件。已有安装重启后会保留原库存。

## 停止、改 Key 和升级

Windows 使用 `installer/Stop-ForgeFlow.cmd`，macOS/Linux 使用 `bash installer/stop.sh`。
停止脚本等待正在进行的工作安全结束，保留所有 Docker 命名卷。再次启动沿用原数据。

更新 Key 使用 `installer/Start-ForgeFlow.cmd -Configure` 或 `bash installer/start.sh --configure`。
留空会保留已有 Key；切换模型服务商时需要填写对应 Key。

升级前等旧版后台任务结束，停止服务并备份命名卷，保留原操作员绑定和会话密钥。
新版启动时执行[控制库迁移 027](migrations/control/027_worker_binding.sql)，避免新旧执行进程混跑。数据库不会自动回滚。
不要通过删除卷或运行 `down -v` 来修复启动问题。配置、数据库、资料和本地任务均属于
需要保留的安装状态。

## 隐私和证据

凭据保存在权限受限的本地 Docker 配置卷中，**并非静态加密**。提示词、相关证据和
上传资料可能发送给相应 API 服务。不要公开配置链接、配置卷、业务备份或带
敏感内容的截图。发行包不包含生产数据库、真实上传资料或服务 Key。

历史 Odoo 19 合成实验在两个选定 ERP-Bench 任务上记录了 100/100、51/51 与 95/95
原始核验规则通过。它们是特定版本的历史研究证据，不代替本安装包的 Odoo 20 验收，
也不证明客户生产可用性或实际节省金额。[历史记录与来源](#基准结果)。

## 源码安装

完整安装请使用[本地启动器](#本地安装)。开发环境需要 Python 3.12–3.14、uv、Node.js 和 npm。
进入仓库后执行 `uv sync --frozen --extra planning --extra dsh-sdk`，再进入 `web/`
执行 `npm ci` 和 `npm run build`。这一步只构建前端。API 启动和测试方法见
[开发指南](README.md#source-setup)。

## 开源许可

ForgeFlow 原创代码采用 [Apache License 2.0](LICENSE)。第三方项目和资料保留各自许可，
见 [NOTICE](NOTICE)、[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 及参考包说明。

[a-report]: https://github.com/KevinXia69/ForgeFlow/blob/9c673c8d479b238a18c489fab0dbac057fb72977/docs/evidence/2026-10-28-next-phase/A-final/report.json
[a-score]: https://github.com/KevinXia69/ForgeFlow/blob/9c673c8d479b238a18c489fab0dbac057fb72977/docs/evidence/2026-10-28-next-phase/A-final/original-reward.raw.json
[b-report]: https://github.com/KevinXia69/ForgeFlow/blob/9c673c8d479b238a18c489fab0dbac057fb72977/docs/evidence/2026-10-28-next-phase/B-final/report.json
[b-score]: https://github.com/KevinXia69/ForgeFlow/blob/9c673c8d479b238a18c489fab0dbac057fb72977/docs/evidence/2026-10-28-next-phase/B-final/original-reward.raw.json
[case-record]: https://github.com/KevinXia69/ForgeFlow/blob/9c673c8d479b238a18c489fab0dbac057fb72977/README.md#one-case-from-disruption-to-verified-result
[a-execution]: https://github.com/KevinXia69/ForgeFlow/blob/9c673c8d479b238a18c489fab0dbac057fb72977/docs/evidence/2026-10-28-next-phase/A-final/executed.json
