# L3 首轮发布硬门

首轮使用执行服务启动配置中的 `total_release_contracts`。该配置由运营审批，以项目和规格为键，每个键只能配置一次。API 请求体无法提供或覆盖这些字段。后续由 L2 的版本化发布契约提供同等信息。

```yaml
total_release_contracts:
  - project_id: example-project
    spec_version: v1
    approval_id: release-review-001
    plan_sha256: "<当前 L3 计划的 graph_sha256>"
    required_groups: [TG-BOOTSTRAP-TECH, TG-INTEG-RUNTIME]
    optional_groups: []
    group_required_files:
      TG-INTEG-RUNTIME: [game/src/main.js, game/index.html]
    engine: html5-web
    scenario_files:
      game/tests/scenarios/sys-001/index.yaml: "<已批准文件的规范 SHA-256>"
    scenario_sha256: "<用 se_contracts.hashing.stable_json_sha256 计算的 scenario_files 摘要>"
    html_cases:
      - id: outcome
        steps:
          - id: finish
            click: "#finish"
            selector: "#result"
            before: playing
            after: won
            outcome: win
```

计划摘要和两类组的并集必须与当前执行计划一致。场景文件使用产品已有的 UTF-8/LF 规范摘要。QA-FINAL 检查发布树中实际场景文件的集合和摘要。批准场景发生变化后，须在新审批下重新验收。无场景的项目可明确批准空映射及其摘要。

浏览器由本机 Chrome、Chromium 或 Edge 提供。可用运营配置中的 `browser_executable` 指定路径。测试在临时浏览器配置与本机回环 HTTP 服务中从 `game/index.html` 进入，使用真实指针点击，检查点击前后的 DOM 文本或配置的 `attribute` 值。每个玩法用例独立导航到入口，审批配置至少含一个终局断言。配置、浏览器或受支持的真实入口能力缺失会阻止正式发布。Godot 主场景验收留待引擎适配轮次。

跨组覆盖现有产物时，生产者在文件条目内附带 `base_sha256`。L3 在候选文件清单内保留该值，并核对历史最后写入与候选的父树。合流后独立回执记录候选提交、产物清单、授权、场景和计划审批，以及每个变更路径的前后摘要。正式发布检查完整的首父提交链及最终树，并在验证当前 `main` 的同一 Git 引用事务内新建标签。

旧候选的审计回填需在相同的运营审批中以 `audit_backfill` 声明 `候选提交 SHA: 审计编号`。源码提交及原授权均能独立核验时，L3 按当前批准场景复验并标记回填来源。授权不可核验、路径变更不可归因或复验失败时须重建候选。失败可选组仅在可证明回退安全时撤除，撤除提交也记录独立回执，随后重跑终检。存在后续共享写入或已有合流依赖方时拒绝自动撤除。
