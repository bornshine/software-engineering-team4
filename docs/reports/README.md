# 测试报告与阶段审计归档（`docs/reports/`）

> 以后所有 **真实 API 测试报告、全链诊断日志、阶段审计与修复复核记录** 统一归档到本目录，**禁止散落在仓库根目录**。

## 真实 API 测试报告（按时间倒序）

| 日期 | 文件 | 对应基线 | 结论 |
|---|---|---|---|
| 2026-12-21 | `12_21_API测试报告_8814cdf.md` | `new-SE@8814cdf` | HTML `xiyou-nverguo` 真实 API + Edge 浏览器点击 `playing→won` **RELEASED**（62 calls / $1.13），成品已归档至 `release/html5/` |
| 2026-12-20 | `12_20_API测试报告_f124f02.md` | `new-SE@f124f02` | 6/6 组真生产合流，打到 QA-FINAL 暴露 F1–F19（含真实入口 DOM 契约缺口） |
| 2026-12-19 | `12_19检验成果.md` | `new-SE`（12-19） | 421 次 API 调用日志分层诊断（L2-1~L2-6、L3-1~L3-11） |
| 2026-12-13 | `全链路诊断问题清单_2026-12-13.md` | 早期全链基线 | 首次真实模型诊断（`neon-forest`）与三处结构性缺口（附 `测试元数据_debug_20261213_160450.txt`） |

## 阶段审计、门禁与专项修复记录

- `12_23_formal_gate_repair.md` — formal 全量门禁 18 个失败模块归因与修复复核
- `12_22_verification_rule_semantics_repair_spec.md` — 检验规则语义统一与接缝治理 T1–T5 规格
- `12_21_item53_structural_repair_report.md` / `12_21_item53_task4_5_report.md` — item 53 契约执行与回放对齐报告
- `12_21_replay_semantics_alignment.md` — Python / Node / Godot 三端回放语义对齐说明
- `12_20_repair_list_for_codex.md` — Godot 168 轮真跑实证待修复清单
- `12_20_l2_l3_remaining_audit.md` / `12_20_l2_l3_audit_remediation.md` — L2/L3 审计与整改记录
- `v6.4_remaining_issues.md` / `v6.5_remediation_and_joint_verification.md` / `v6.6_l2_remediation_and_joint_verification.md` — v6.4–v6.6 阶段联调记录
