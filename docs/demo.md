# 演示与公开复现

## 五分钟演示

| 时间 | 演示 |
| --- | --- |
| 0:00–0:45 | 读任务卡，说明 issue、固定提交、镜像摘要、修改范围 |
| 0:45–2:00 | 运行公开旧版基线和独立验证，展示公开失败、目标及回归退出码 |
| 2:00–3:15 | 看真实 Click 开发运行的读取、补丁拒绝、修订和独立判定 |
| 3:15–4:05 | 看封存两文件的逐文件省略结果，以及超时回收与空补丁 |
| 4:05–5:00 | 看新任务接入的六个检查、API 状态与证据入口 |

## 公开案例

按 [README 快速开始](../README.md#快速开始) 获取 Git 仓库与镜像。以下命令从 RepoFix 根目录执行，Docker 已授权时可省略 `--sudo`。全程使用公开输入和上游历史对象，无需模型凭据。

```bash
.venv/bin/python -m repofix baseline \
  examples/chunked_even/task.json --repo upstream/more-itertools --sudo
.venv/bin/python -m examples.chunked_even.verify \
  --repo upstream/more-itertools --sudo
```

基线 `4aeb4338ae1407d8da9723e86da99efeb446f719` 的问题是 `chunked_even` 对零和负数尺寸处理错误。任务要求零返回空结果，负数抛出 `ValueError`，两个分支都保持输入迭代器未消耗。第一条命令成功复现时返回 0，JSON 保留内部测试实际退出码 1。第二条命令在新快照应用公开参考提交的源码改动，输出 `resolved: true`。独立目标与八项回归的基线退出码分别为 1、0，参考修复后均为 0。 [任务卡](../examples/chunked_even/task.json) · [评分器](../examples/chunked_even/verify.py)

## 新缺陷接入

以下以同一个公开缺陷演示接入。真实新任务可复制同结构的草稿，填写完整 base commit、缺陷说明、允许源码、镜像摘要和相对路径 `test_profile.python_script`。可省略 `repo_snapshot_hash` 让工具计算。已填写的摘要会被核对。独立目标和回归由维护者编写。输出目录须尚未存在。

```bash
.venv/bin/python -m repofix prepare-task examples/chunked_even/task.json \
  --repo upstream/more-itertools --output-dir workspaces/chunked-even-prepared
.venv/bin/python -m repofix admit workspaces/chunked-even-prepared/task.json \
  --repo upstream/more-itertools \
  --reference fbd55137fe47b44f55190c3714c75f1b21bf834d \
  --target examples/chunked_even/target.py \
  --regression examples/chunked_even/regression.py --sudo
```

`prepare-task` 导出任务卡和公开复现。参考提交第一父提交要等于基线。独立目标在基线应以退出码 1 并带预期错误标记结束，可用 `--target-failure` 指定稳定标记。成功接入为 `status: admitted`，记录六项检查、补丁摘要和修改路径。行为检查拒绝返回 1，输入或执行设置错误返回 2，超时返回 124。该判定确认任务可评测。 [接入实现](../repofix/intake.py) · [Click 历史接入摘要](evaluation.md#新缺陷接入)

## 自主修复案例

真实开发任务在 Click 基线 `9a536eebd958558c2cd24c17fb66fac112f1ac91` 模拟缺失标准输出和标准错误。公开行为要求缺流时安全返回，同时保留显式输出目标的行为。

1. Qwen4-Max 的第一、二轮用 `read_file` 补充相关源码。任务卡提示和读取信息涉及标准流包装、输出函数和进度条。
2. 第三轮提出的结构化编辑参数不完整，被网关拒绝。第四轮重新提交完整编辑，修改范围为 `src/click/_compat.py`、`src/click/_termui_impl.py` 和 `src/click/utils.py`。
3. 第五轮调用登记的可见测试，通过后导出补丁。独立验证从同一基线重放，确认范围、可见测试、独立目标和回归通过。
4. 后来在同一开发题从干净快照自主运行，另获一份三文件补丁。省去任何一个文件后，公开或独立目标至少一项失败。这个宿主验证属于开发证据。 [证据索引](evaluation.md#证据索引)

### 跨文件封存案例

封存 v3 的 Click 默认值补全修复通过全部独立检查。两处源码分别处理补全上下文和参数默认值检查。完整补丁通过，单独省略 `src/click/core.py` 或 `src/click/shell_completion.py` 后独立目标均失败。此处公开通过条件和归因摘要。封存快照 ID、原始输入、模型补丁及可信用例留在原实验档案。 [封存证据](evaluation.md#封存-v3)

### 超时与恢复

真实 Docker 演示中，可见测试已启动，随后超过 5 秒限时。CLI 返回 124，保留部分输出与清理确认，容器和附着客户端退出，导出的补丁为空。测试可从干净检出执行，覆盖该路径及停止标记。输出截断采用有界恢复，真实续跑证据见评测报告。

```bash
.venv/bin/python -m pytest -q tests -k 'timeout or truncated'
```

[资源隔离与超时设计](adr/003-controlled-execution.md) · [真实模型续跑结果](evaluation.md#可靠性验证)

## 模型与本机 API

只跑模型 CLI 时安装 SDK。`base_url` 使用模型供应商提供的纯 HTTPS 接口地址。将 `base_url`、`model`、`api_key` 写入仓库根目录的本机 `.repofix.local.toml`，并设为 `chmod 600 .repofix.local.toml`。也可使用各字段优先的环境变量 `REPOFIX_QWEN_BASE_URL`、`REPOFIX_QWEN_MODEL` 和 `DASHSCOPE_API_KEY`。使用 `--direct` 时只对模型 SDK 忽略代理环境设置。

```bash
.venv/bin/python -m pip install 'openai==3.60.0'
.venv/bin/python -m repofix repair examples/chunked_even/task.json \
  --repo upstream/more-itertools --strategy b2 --patch-format edits --sudo
```

把下面的补丁路径换成实际运行的 `evidence` 目录。

```bash
.venv/bin/python -m examples.chunked_even.verify \
  --repo upstream/more-itertools --patch workspaces/repair-EXAMPLE/patch.diff --sudo
```

本机 API 使用相同的模型配置，且只绑定 `127.0.0.1`。使用 sudo 时先在启动服务的终端运行 `sudo -v`。没有模型凭据时，可用仓库测试复现 API 语义，下面的 POST 会实际启动修复。

```bash
.venv/bin/python -m pip install 'openai==3.60.0' -r requirements-api.txt
sudo -v
.venv/bin/python -m repofix.api --task examples/chunked_even/task.json \
  --repo upstream/more-itertools --sudo
```

在另一终端提交、查看、订阅及取消。请将 `RUN_ID` 替换为 POST 返回的 `run_id`。SSE 断流后可提交 `Last-Event-ID` 继续观察。重复相同请求会复用同一 ID，变更请求并复用幂等键返回 409。

```bash
curl -sS http://127.0.0.1:8000/runs \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: repofix-demo-1' \
  -d '{"task_id":"more-itertools-chunked-even-public-example","strategy":"b2"}'
curl -sS http://127.0.0.1:8000/runs/RUN_ID
curl -N http://127.0.0.1:8000/runs/RUN_ID/events
curl -sS -X POST http://127.0.0.1:8000/runs/RUN_ID/cancel
```

[API 测试](../tests/test_api.py) · [模块与日志](architecture.md#模块与产物)
