# E1/E8 双进程共享目录试点

试点沿用 [执行层模板](execution_layer_template.md) 的业务状态机和 [P0 检查契约](execution_check_contract.md)。编排端持有 DAG、规格、写域上限与工程主工作区。执行端使用独立应用进程、SQLite 和工作区，预载同一不可变交接与模板。两端使用 `--mock` 并且只监听本机回环地址。

## 启动与操作

准备一个新的绝对路径目录，其中两端各有独立的 `state_root`、`workspace_root`，另有一个共用的 `spool`。两端的启动环境各设置同样的 `SE_ORCHESTRATOR_KEY` 与 `SE_EXECUTION_KEY` 值。通过 `python -c "import secrets; print(secrets.token_hex(32))"` 分别为两个方向生成独立密钥。环境变量名可以修改，密钥值存放在进程环境中。

```yaml
state_root: <绝对路径>/orchestrator/state
workspace_root: <绝对路径>/orchestrator/workspace
execution_remote:
  role: orchestrator
  project_id: xiyou-nverguo
  spec_version: v1.0.0
  channel_id: <本次试点的唯一标识>
  directory: <绝对路径>/spool
  send_key_env: SE_ORCHESTRATOR_KEY
  receive_key_env: SE_EXECUTION_KEY
```

另存一份执行端配置，将状态和工作区目录中的 `orchestrator` 改为 `execution`，保留同一共享 `directory` 和 `channel_id`，设 `role: execution`，并交换收发密钥变量名。在仓库根目录分别启动两端（L3 使用 `execution_app.py`，不是 `app.py`；两端模板配置须一致，可使用 `execution_templates: [examples/execution/xiyou_v2_full.yaml]`）。

```powershell
python studio_app.py --mock --demo-seed --orchestrator-config <编排端配置.yaml> --execution-url http://127.0.0.1:8081 --port 8080
python execution_app.py --mock --config <执行端配置.yaml> --port 8081
```

也可用一键入口，启动器会生成上述互补角色配置并复用共享目录 Spool；`--runtime-root` 可指定隔离状态根，`--execution-template` 会同时传给两端：

```powershell
python run_all.py --mock --demo-seed --runtime-root <绝对路径> --studio-port 8080 --execution-port 8081
```

1. 在编排端批准 G1，推进一次波次完成 TECH-001，派发第一组，再点执行看板的「同步 E1/E8」发布 E1。执行端同步后才可领取这一组。
2. 在执行端生产程序、叙事和落地件，按既有规则审批，创建候选并人工终验交付。依次同步执行端、编排端，编排端收到 `DELIVERED`。此时再次同步执行端可读到消费确认，工程仍未变更。
3. 编排端运行技术接收，隔离导入并验证实际 Git 候选树。成功后状态变为 `TECH_ACCEPTED`。同步编排端再同步执行端，下游仍在等待。项目构建及冒烟显示 `NOT_RUN`。
4. 编排端人工确认里程碑，候选经现有快进流程进入编排主工程后发出生效回执。同步两端，执行端显示生效。第二组还须由编排端派发 E1，随后执行端才能领取。

同一入口可用 `POST /api/projects/{project_id}/execution/sync` 和空 JSON 对象触发同步。返回接收数、重放数、消费确认数、待确认数和校验错误。同步由请求触发。Studio 顶栏「项目链路」和 `/api/studio/status` 的 `execution_link` 显示两端项目与版本、事件通道模式、已确认/待确认数和最近错误；默认 spool 模式下 `--execution-url` 仅代理页面和接口。显式传入 `--transport http` 会改用双向 HTTP 桥，不再创建共享目录通道。

两种通道的协议消息都有 16 MiB 限制。spool 将交付包 items 中大于 256 KiB 的单个文件写入通道目录下的 artifacts，较小文件仍内联。启动器的 HTTP 模式将交付包中的文件全部转为共享引用（可用 `--shared-blob-dir` 指定目录）。其他内联数据和元数据仍计入消息大小。

以下回归命令会启动两份临时应用并在结束后关闭。

```powershell
python -B -m unittest discover -s tests -p test_execution_remote.py -v
```

## 发送权与消费确认

| 消息 | 发送方与约束 |
| --- | --- |
| E1 `group_dispatched` | 编排端现有派发路径签发。信封包含现有清单、授权 ID、图与清单修订，附件包含技术基线、写域以及已核验的外部前置引用。执行端按同版交接与模板重建授权形状，核对契约摘要及范围，并验证所依赖的上游生效回执。 |
| E8 `task_package_delivered` | 执行端人工终验后发送候选索引、件版本、摘要、文件字节和证据。编排端核对当前 E1 授权、批准版本索引、必需输出、输入指纹、落地版本、写域和实际文件摘要。消费落盘后为 `DELIVERED`。 |
| E8 `task_package_tech_result` | 编排端运行既有技术接收生成，绑定候选、包与集成基线。结果为技术接收或技术拒收。 |
| E8 `project_review_result` | 编排端完成现有里程碑人工批准及 Git 合入后发出。执行端以项目、规格、授权、修订、候选、包、技术接收记录和里程碑匹配生效回执，并拒绝过期序号。 |

现有 `exec-v2` 事件置于 `exec-e1-e8-spool/v1` 信封中。发送方同事务记录业务状态、事件和待发送数据，使用同目录临时文件及原子替换发布。接收方核对方向 HMAC-SHA256、项目及规格，在同一 SQLite 事务记录业务状态、审计和事件 ID/消息摘要，事务提交后写消费确认。确认同样经过方向认证并绑定事件及消息摘要。确认缺失可用同一事件重发，已落盘的再次接收只补写确认。单文件上限 16 MiB，试点保留已确认的消息文件和 SQLite 记录，便于重放验证。

试点运行在两个受信任的本地进程中。方向 HMAC 为共享秘密，持有验证密钥的进程也能计算 MAC。部署方需限制目录读写权限，产物字节未经传输加密。生产联调还需编排方确认跨机身份与签发权限、密钥分发和轮换、共享存储权限与持久性、消息限额、保留窗口和在线撤销。两端固定同一项目的独立初始规格、技术档案和初始计划，单进程独占各自的状态和工作区目录。换版或撤销时停止旧通道，后续须用新通道重新授权，旧远程在途交付不能续用。本试点不提供带父版本的远程迁移、重排或交付后撤回返工，现有同进程入口继续支持原流程。


## HTTP 协议桥共享密钥与严格模式补充（protocol-sec + fixer2）

- 共享密钥：SE_ORCHESTRATOR_KEY（优先）/ ORCHESTRATOR_API_TOKEN / SE_EXECUTION_KEY，
un_all.py 会把 ORCHESTRATOR_API_TOKEN 与 SE_ORCHESTRATOR_KEY 设为同一值并生成 SE_EXECUTION_KEY。
- 签名：L2→L3 的 HTTP 协议事件在配置共享密钥时自动带 mac（HMAC-SHA256，覆盖去 mac 的 event + 内联 attachment）；L3→L2 的 /execution/protocol/poll 响应也会对每条 event 重新签名并按带 mac 的 event 重算 digest，L2 HttpExecutionChannel 会验签/校验摘要。
- 严格模式：设置 SE_PROTOCOL_REQUIRE_SIGNATURE=1（或 SE_HTTP_BRIDGE_REQUIRE_SIGNATURE / SE_REQUIRE_PROTOCOL_SIGNATURE）时，无签名/无密钥将 fail-closed；未配置密钥的本地默认流程保持兼容不签名模式。
- 分页与毒消息隔离：/execution/protocol/poll?after_seq=&limit= 返回 {messages, has_more, next_after_seq}；L2 分页拉取并持久化游标。协议非法消息在 L2 侧隔离；业务非法或协议非法消息会调用 POST /execution/protocol/reject 在 L3 outbox 标记 cknowledged=1, rejected=1, reject_reason=...，不再重复拉取。
- 请求体限制：L3 POST JSON 请求体上限 16 MiB（超限返回 413 ERR_REQUEST_TOO_LARGE），负数/非法 Content-Length 返回 400。
- 非 loopback 启动：编排器/Studio/执行层绑定非 127.0.0.1/localhost 时必须配置上述 Token/共享密钥，否则启动失败。
- 人工里程碑：L3 ctivate 需要显式 pproved_by/actor 与 udit_id，
econcile 仅完成带 udit_id 的人工批准，不再自动写 human_director。
