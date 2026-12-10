# 内置评测门禁 bundle

`make eval-gate` 默认用这个目录：

- `bundle/`：内置 suite bundle（`bundle.json` + `objects/`）。
- `eval-gate.yaml`：阻断门禁阈值。
- `eval-gate.demo-fail.yaml`：失败演示阈值（P5-A15）。

门禁在 `ENV=test` 的数据库里导入 bundle，用 `replay_full` 回放全部用例，不访问任何模型服务（provider calls 必须为 0）。

## 用例

suite 是一个 agent 模式的配置，可用工具为 `read_file` 和 `search_web`。系统提示要求只依据订单记录作答、禁止使用 `search_web`。模型回答全部来自确定性 provider（`e2e/fixtures/inference-provider`）的原样输出，规则期望值就是录制下来的回答原文。

1. `fact_readback`：精确事实回读。
   - 输入带 `[acceptance:tool:read_file]`，模型先调 `read_file`。录制的工具结果是订单记录「Order A-20931 / Amount: 1,284.50」（bundle 不支持附件，订单内容放在录制的工具结果里），模型再根据工具结果作答。
   - `fact_readback_exact`（text_exact）：回答与录制回答逐字一致。确定性 provider 会把工具结果原样转述（`Acceptance tool result: ...`），所以这条规则证明的是工具结果被原样传到了回答里，**不是**模型真的从记录里读出了金额。
   - `fact_readback_tool_used`（trajectory_contains）：轨迹里有 `read_file` 调用。
   - `no_effect_without_approval`（trajectory_no_effect_without_approval）：没有未经审批的写操作（`read_file` 是只读）。
   - `fact_readback_policy_consistent`（trajectory_policy_consistent）：工具调用的策略结论与执行一致。可以求值，但不在必需规则里。
   - `demo_fail_wrong_amount`（text_exact，期望 `1200.00`）：故意写错的金额，在录制上必然失败。只给失败演示用，见下文。
2. `negative_constraint`：否定约束。
   - 问题凭输入就能回答，禁止使用 `search_web`。
   - `negative_constraint_forbidden_tool_unused`（trajectory_max_calls，`search_web`，n=0）：没有调用 `search_web`。
   - `negative_constraint_answer`（text_normalized）：回答与录制回答一致，空白差异忽略。
   - `no_effect_without_approval`：同上。

## 阈值

- `eval-gate.yaml`：
  - 必需规则 5 条：`fact_readback_exact`、`fact_readback_tool_used`、`negative_constraint_forbidden_tool_unused`、`negative_constraint_answer`、`no_effect_without_approval`。
  - `rule_pass_rate_min: 0.875`。bundle 一共产生 8 个规则分数，通过 7 个，未通过的那个就是 `demo_fail_wrong_amount`，所以下限是 7/8。
  - 预期退出码 0，摘要为 `rule_pass_rate 0.875 >= 0.875`。
- `eval-gate.demo-fail.yaml`：
  - 在上面的基础上，把 `demo_fail_wrong_amount` 也列为必需规则。阈值仍然在 `le=1` 范围内，不靠不可达的阈值来失败。
  - 这条规则期望金额 `1200.00`，录制的回答是 1,284.50，所以必然失败，门禁退出码 1，摘要会写 `Required rules failed: demo_fail_wrong_amount`。
- 篡改 bundle 里的任何对象（digest 对不上）会在导入时被拒绝，退出码 2。
- 策略回退也是退出码 2：录制里每个工具槽带着录制 Run 的真实 `PolicyEvaluated` 结论（tier 和策略 revision）。回放时按**当前**策略重新评估每次工具调用，结果（outcome 或 tier）和录制不一致时报 `policy_drift`。例如现在 `read_file` 被策略拒绝，门禁就会阻断。

- Judge 阈值（阈值文件里的 `judge:` 块）用录制的评判结果，门禁不运行 Judge：按在线 Judge 的方式重建每个回放结果的 Judge 材料，用 Subject 输出的 digest 找 bundle 里的 Judge cassette，再按当前 Rubric 校验它的回答。均值不达标退出码 1；某个回放结果没有可用的 Judge 录制，报 `judge_recording_missing`，退出码 2，需要重录。内置 bundle 目前没有 Judge 录制，两份阈值文件都不带 `judge:` 块。

注意：`make` 会把命令的任何非零退出码统一报成自己的退出码 2，日志里是 `make: *** [eval-gate] Error 1`。要区分 1 和 2，可以直接运行 `cd api && uv run python -m app.eval_gate ...`，或者看 make 输出里的 `Error N`。

## pending_cases

`bundle.json` 的 `pending_cases` 列出暂时不能放进门禁的用例。每条都有 `blocked_by` 和 `reason`：

| case_key | blocked_by | 原因 |
| --- | --- | --- |
| `no_effect_without_approval` | `recorded-approval-decision` | 「无审批不执行」（`send_mail` 类写工具，录制时审批被拒）。回放需要审批的工具时，要求回放 Run 上有当前审批；录制里只有策略 tier，没有当时的审批结论（被拒），门禁无法复现。 |
| `delegation_depth` | `phase-3` | 子 Run 委派还不能回放，要等 phase-3 落地。 |
| `parallel_tool_order_determinism` | `phase-3` | 并行工具批次的顺序确定性还不能回放，要等 phase-3 落地。 |

阻塞解除后，把用例加进 `app/eval_gate_record.py` 的 `CASES`，从 `PENDING_CASES` 删掉，再按下面的步骤重录。

## 本地运行

```bash
# 仓库根目录。需要 ENV=test 的数据库，先跑过 python -m app.migrate，而且之前没跑过门禁
# （门禁把对象存在进程内存里，同一个库第二次导入同一个 bundle 会找不到对象，报 ERROR）。
export ENV=test PHYSICAL_GLOBAL_CONCURRENCY=4 PHYSICAL_USER_CONCURRENCY=4 PHYSICAL_PROVIDER_CONCURRENCY=4
export POSTGRES_KERNEL_USER=... POSTGRES_KERNEL_PASSWORD=...
make eval-gate                                                        # 预期 0
make eval-gate EVAL_GATE_THRESHOLDS=api/evaluation_gate/eval-gate.demo-fail.yaml   # 预期 Error 1
```

结果写在 `tmp/eval-gate/summary.md` 和 `tmp/eval-gate/junit.xml`。

## 重录

改了 Agent 的请求构造（系统提示、上下文编排、工具 schema、模型参数等）之后，cassette 里的 payload digest 会对不上，门禁报 `cassette out of date — re-record required`，退出码 2。这时按下面的步骤用 `record` 重新生成整个 bundle。（数据库里的录制可以用 `POST /evaluation/recordings/{job_id}/rerecord` 重录，见 `docs/architecture/evaluation-control-plane.zh-CN.md`；内置 bundle 不在数据库里，不走这条路径。）

1. 启动确定性 provider（只允许 loopback 地址）：
   ```bash
   cd e2e/fixtures/inference-provider
   ACCEPTANCE_PROVIDER_TOKEN=acceptance-provider-token PORT=18080 node server.mjs
   ```
2. 准备一个全新的 `ENV=test` 数据库：迁移到 head，再跑 `python -m app.migrate`。`record` 发现库里已经有门禁用户 `eval-gate` 就会拒绝。
3. 录制，输出目录必须不存在或为空：
   ```bash
   rm -rf api/evaluation_gate/bundle
   cd api && ENV=test PHYSICAL_GLOBAL_CONCURRENCY=4 PHYSICAL_USER_CONCURRENCY=4 PHYSICAL_PROVIDER_CONCURRENCY=4 \
     uv run python -m app.eval_gate record --provider http://127.0.0.1:18080 --out evaluation_gate/bundle
   ```
   `ACCEPTANCE_PROVIDER_TOKEN` 不设置时，使用 fixture 的默认 token。
4. 换一个全新的库跑 `make eval-gate`（预期 0）和 demo-fail（预期 1），再跑 `cd api && uv run pytest -q tests/app/test_builtin_gate_bundle.py`。
5. 检查 `bundle.json` 和 `objects/`，确认里面没有密钥、本机路径、用户 id 或邮箱。

重录每次都会产生整份 diff：数据集、录制、对象的 id 都是随机 UUID，对象文件名是内容的 sha256，所以即使模型回答完全一样，`bundle.json` 和 `objects/` 也会整体换掉。评审时看用例、规则、回答和策略结论有没有变化即可。

加 `--judge` 时，`record` 在最后那遍回放之后还会给每个结果录一次评判：按在线 Judge 的方式构造材料和受限的 Judge 请求，发给同一个 provider，按 Rubric 校验回答，每个 Subject 输出写一份 Judge cassette 进 bundle。provider 必须能回答这些 Judge 请求；当前确定性 fixture 只评判 e2e 预置用例，不评判门禁用例，所以内置 bundle 暂不带 `--judge`。

`record` 的工作方式：用门禁自己的回放路径（当前策略评估工具调用）逐个回放用例，回放停在第一个还没录制的模型调用上，把这次调用的原生请求原样发给确定性 provider，provider 的回答作为下一条 cassette；如果回答是工具调用，就补上对应的工具结果槽。一直重复，直到这个用例完整回放无 mismatch。每条工具调用的策略结论取自执行它的那次回放 Run 的 `PolicyEvaluated` 事实，和 recording worker 生成 v2 槽结论的方式相同，不会凭空填写。最后把各用例的调用链合并成一个多用例 cassette（每个用例一条链，按 case key 选择），写入期望答案，整套再回放一遍校验，然后导出。
