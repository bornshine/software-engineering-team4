# 测试闸门工具 `tools/test_gate.py`

并行测试闸门：每个 `tests/test_*.py` 模块单独一个子进程（`python -m unittest tests.<module>`），
并发执行后汇总每个模块的 `Ran N / OK|FAILED`、失败详情与总耗时。仅用标准库。

## 用法

```bash
# 全量并行（默认 min(8, cpu_count) 并发）
python tools/test_gate.py full
python tools/test_gate.py full --jobs 16 --quiet

# 快速子集（排除慢的集成/端到端模块）
python tools/test_gate.py fast
python tools/test_gate.py fast --list        # 查看 fast 包含/排除的模块

# 按改动路径跑定向测试（无匹配时回退 full）
python tools/test_gate.py affected execution_plane/ai.py
python tools/test_gate.py affected orchestrator/verifier/level2_qa.py se_contracts/handoff.py
python tools/test_gate.py affected --list    # 查看路径 -> 测试模块映射规则

# 每个模块耗时（降序），用于给 fast 子集定标
python tools/test_gate.py timing
python tools/test_gate.py timing --jobs 1 --top 10
```

## 退出码

| 退出码 | 含义 |
| --- | --- |
| 0 | 所选模块全部通过 |
| 1 | 至少一个模块 FAILED / ERROR / TIMEOUT |
| 2 | 用法错误（如 `affected` 未给路径） |

`--timeout` 控制单模块超时（默认 600s，0 表示不限制），超时记为 TIMEOUT 并退出码 1。

## 实测（16 核机器，2026-12-17，jobs=8）

- 串行 `full --jobs 1`：282s
- 并行 `full`：约 47s（各模块耗时之和约 320s，加速比约 6x）
- `fast`：约 35s（26 模块 / 274 tests）
- 详细数据见 `.runtime_spool/workers/reports/test_gate_report.md`

## 并行抖动与 --retry

少数测试对并发时序敏感（实测 `test_execution_remote`、`test_autorun_parallel` 曾在并行下偶发失败，
单独运行均通过）。需要稳定的闸门时可加 `--retry 1`：失败模块重跑一次，通过则记为
`OK (flaky)` 且退出码 0；超时不重试。

## fast 子集

`FAST_EXCLUDE` 排除慢的集成/端到端模块（以 `timing` 实测为准，可随时调整）：

`test_decoupled_architecture`、`test_deliberation_v2`、`test_execution_remote`、
`test_integrated_features`、`test_mock_e2e_flow`、`test_orchestrator_v1`、
`test_studio_unified`。

## affected 映射

`AFFECTED_RULES` 是一张「仓库相对路径正则 -> 测试模块」表，按顺序匹配、多规则累加；
未命中任何规则时退化为「路径词元 与 测试模块名词元 的交集」关键字匹配；
仍然无匹配则回退执行 `full`。新增模块/测试时在该表里补一条规则即可。

## 注意

- 各模块在独立进程中运行，进程内 `os.environ` 改动互不影响；测试统一使用临时目录，
  无共享端口（`127.0.0.1:0` 动态端口），因此可安全并行。
- 工具不修改任何测试或生产代码，只读取 `tests/` 目录清单。
