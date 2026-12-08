# Workflow 执行层模板与接入

讨论层冻结并交付 GDD、四张需求表和交接包。编排层校验交接、创建任务 DAG/CPM、提供技术契约和源任务写域。执行层根据部署方的版本化模板生成 E1，接管明确授权的生产节点，编排层仍负责 INTEG、技术接收、合流生效、QA-FINAL 与 G4。当前适配器与编排器同进程，SQLite 保存执行状态、命令去重和审计事件。

## 配置授权与启动

复制 [配置样板](../examples/execution/template.yaml)，用 `/api/projects/{project_id}/graph` 和原交接确认项目 ID、规格及源任务 ID。配置应由编排部署方核对后放入运行环境。下列入口会先校验交接，再校验模板与 DAG 的一致性。

```powershell
python app.py --mock --execution-template <执行模板.yaml> --handoff <交接包目录> --config <独立运行配置.yaml> --port 8000
```

`--execution-template` 可重复指定文件，或在运行配置写 `execution_templates: [path1.yaml, path2.yaml]`。命令行路径从当前目录解析，运行配置列表中的相对路径从仓库根解析。`--config` 可设置独立的 `state_root` 和 `workspace_root`。同一项目与规格只能有一个模板。显式配置过的项目升级到新规格时，必须有明确匹配的配置。原来没有模板的项目保留历史试点投影，`--execution-demo` 是读取外置西游配置的兼容捷径。

| 字段 | 校验与行为 |
| --- | --- |
| `schema_version`、`project_id`、`spec_versions` | 使用 `execution-template/v1`，精确匹配编排会话。未知字段、无效类型、重复键和重复 ID 会被拒绝。 |
| `groups[].group_id`、`checkpoint` | 组和人工生效检查点是唯一标识。每组包含 SYS，按需选 NAR、ART、AUD。当前接收适配器每 GDD 模块对应一个组和一个已有 INTEG 节点。 |
| `groups[].items`、`max_items_per_group` | 引用既有源任务，一项只归一个组。E1 分母包含源任务与派生落地，上限默认 60，可配置得更低。 |
| `landing` | 非程序件明确设为 `required` 时生成一项 `SYS-LND-<源任务 ID>`，等待源件和本组程序件批准。`none` 不计派生项。落地索引绑定源件版本、摘要和文件。 |
| 组和件的 `depends_on` | 组间声明前置组，组内声明前置源任务。保留编排器原生边，校验任务图与组/检查点等待关系。跨组只使用当前规格 `MILESTONE_ACTIVE` 的 E8 回执。 |
| `business_milestones` | 省略时继承所选工种表的里程碑，可显式选择其子集。`checkpoint` 是执行审批节点，与业务里程碑分开。 |
| `rigidity`、`sample_rates`、`sample_seed` | `AUTO` 硬检查后通过，`RIGID` 硬检查后等人审，`SAMPLE` 按项目、规格、组、任务和种子稳定抽样，比例为 `0–100`。抽中后等人审。 |
| `write_scope` | 省略时继承源任务写域。可按目录收窄，不能扩权。模板预检会列出超出收窄范围的 Mock 必需文件。程序组可只保留实现目录，Mock 会省略未授权的补充单测桩，独立验收场景仍照常执行。E2 授权、产物清单、合流和隔离导入都复核写域。 |
| `capacity`、`budget` | 项目槽位和待批深度叠加在全执行层限额上。费用、次数与每次尝试限额只可收紧编排预算。已有有效领取仍可提交，审批可继续。Mock 不发生外部调用。 |

E1 包含模板模式版本和结构摘要。规格内可用执行看板新增或移除运行期新增的依赖，并用修订号及摘要防止过期写入。已发布结构配置通过正式 Delta 变更，容量和预算通过配置重启后生效。E1 结构和任务图的差异会使当前计划转为只读。Delta 按新规格生成 E1，保留旧 E8 和审计，已批准且输入指纹匹配的产物才可复用，新候选仍须重新接收并经人工生效。

## 接口归属

| 步骤 | 负责方与当前入口 |
| --- | --- |
| E1/E2 | 编排器以 DAG 和技术契约投影执行模板。`GET /api/projects/{id}/execution` 读取计划和清单，`POST .../dispatch` 发布组授权，`POST .../claim` 签发领取世代和有效期。E2 `item_authorized` 记录来源任务、写域和反馈，产出复用编排上下文。 |
| E3/E4/E5/E6 | 执行侧 `submit` 写入不可变产物版本、字节摘要、硬检查和审批状态。`approve`、`reject`、`revoke` 校验件版本与状态修订。看板读取 E5 快照和 `part_completed` 工种进度，`GET .../events` 或 `.../events/stream` 提供审计。 |
| E7 | `candidate` 核对全部应交项的审批、写域、摘要和落地绑定。`deliver` 是人类终验后发出的任务包，绑定候选、包摘要与清单版本。 |
| E8 | 编排适配器 `receive` 隔离导入实际文件，复跑 INTEG/L1，记录集成基线、提交和证据。人类 `activate` 批准后才快进本地项目工程，成功回执驱动下一组。真实构建或冒烟未执行时显示 `NOT_RUN`。 |
| E9/E10/E12 | 现有打回、独立账本、3/5/7 告警、默认 72 小时冻结及阻塞处置继续生效。E12 `exec_status` 报告可用容量、等待深度与预算。需求调整走编排 Delta，E11 不处理需求变更。 |

## 检查注册表与生产接入

[检查与证据对接契约](execution_check_contract.md) 说明 E7、E8、QA-FINAL 的归档和 G4 的封版权限。[执行检查注册表 v1](execution_checks.v1.yaml) 记录 27 项正式检查及各项当前实现状态。三个回放调用点共用西游示例桩，当前只提供 Mock 证据。

本模板执行确定性 Mock Worker，使用仓库已支持的 L1、INTEG、文件摘要和绑定校验。[E1/E8 共享目录试点](execution_remote_pilot.md) 说明如何配置双进程授权、交付与持久消费确认。生产接入还需同编排负责人确认跨机传输协议，并接入通用检查与构建回放运行器、真实 Worker 与计费、跨进程池容量和模块拆包后的 INTEG 边界。里程碑、人类处置和阈值沿用已确认的工作流。
