# RepoFix

RepoFix 是面向小型 Python 仓库的 **Coding Agent Harness**。它从固定 Git 快照复现缺陷，给模型提供相关源码和受控工具，在有限预算内生成、应用、验证补丁。开发者得到可审查的 `patch.diff` 和 `run.json`，并可在另一份干净快照上独立验证修改。

```mermaid
flowchart LR
    Intake["任务卡与固定 Git 快照"] --> CLI["CLI 或本机 FastAPI"]
    CLI --> Harness["Agent Harness<br/>基线、上下文、循环与预算"]
    Harness <-->|Function Calling| Model["Qwen 模型"]
    Harness <-->|结构化调用与观察| Gateway["工具网关"]
    Gateway --> Tree["临时源码工作区<br/>受限读取与 Git 补丁"]
    Gateway --> Docker["固定镜像 Docker<br/>可见测试"]
    Tree --> Artifacts["patch.diff 与 run.json"]
    Docker --> Artifacts
    Artifacts --> Verify["独立评测<br/>干净快照、独立目标、回归与范围"]
```

控制器先确认基线确实失败，再结合 issue、公开复现、traceback、AST 定义和本地导入选择源码。模型按策略查找符号、读取源码、提交补丁、获取测试反馈。补丁通过路径、前置文件摘要及 Git 检查后才应用。B2 自动运行补丁后的可见测试，并在预算内允许修订。控制器导出候选结果后，独立评测重放它并作出最终判定。 [架构与运行流程](docs/architecture.md)

## 快速开始

需要 Linux、Python 3.14、Git 和本机 Docker。以下命令从 RepoFix 仓库根目录执行。可直接访问 Docker 的账户可以省去 `sudo` 和 `--sudo`。

```bash
git clone https://github.com/NirvanaQJ/repofix.git
cd repofix
python3 -m venv .venv
git clone https://github.com/more-itertools/more-itertools.git upstream/more-itertools
sudo docker pull python@sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f

.venv/bin/python -m repofix baseline \
  examples/chunked_even/task.json --repo upstream/more-itertools --sudo
.venv/bin/python -m examples.chunked_even.verify \
  --repo upstream/more-itertools --sudo
```

公开示例使用标准库和上游参考修复。预期看到 `baseline_reproduced` 和 `resolved: true`。独立验证覆盖 `chunked_even` 的目标行为、八项旧版回归和修改范围。模型修复和本机 API 另需依赖与本机模型配置。 [公开复现、任务接入与 API](docs/demo.md)

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

## 案例与评测

- **自主修复示例**。Click 在缺失标准流时，输出和进度条会失败。归档的模型运行先读取源码，第一份编辑被拒绝后提交修订，随后通过可见测试、独立目标和回归。 [开发案例轨迹摘要](docs/demo.md#自主修复案例)
- **跨文件封存示例**。Click 默认值补全的模型补丁修改两个文件。分别省去任一文件，在同一基线上重放后独立目标均失败。 [封存结果与省略验证](docs/evaluation.md#封存-v3)
- **新缺陷接入**。维护者提供固定基线、公开复现、允许路径和镜像摘要。用 `prepare-task` 生成公开任务卡，再用 `admit` 检查基线目标确实失败、原回归通过、参考源码补丁后全部通过。 [接入命令](docs/demo.md#新缺陷接入)

| 实验证据 | 独立结果 |
| --- | --- |
| 原始正式对照，20 题 × 3 策略 × 3 次 | B0 0/60，B1 2/60，B2 3/60 |
| B2 验证集配对 | 默认 5/8，候选 7/8 |
| 增量封存 v2 | 默认 5/8，候选 6/8。两组各通过五个相同的历史缺陷 |
| 增量封存 v3，标签 `holdout-v3-validated` | 固定候选通过 3/5 个历史缺陷，其中一个有两文件必要性 |

各组使用不同任务集或配置。v3 是小样本历史封存结果，发布候选版本验证覆盖产品测试和公开复现。完整配置、停止原因、缺失用量和失败记录见报告。 [最终评测报告](docs/evaluation.md) · [发布说明](docs/release/v0.2.0.md)

## 工程设计与使用范围

- **上下文与模型**。Python AST、源码片段与关键词检索配合 OpenAI Python SDK 的 Qwen Function Calling。固定快照使源码行号、补丁前置版本和后续重放可对应。 [上下文及取舍](docs/adr/001-source-context.md)
- **反馈与预算**。显式循环限制请求、Token、时间和补丁提议，分开记录停止原因、可见测试和独立判定。结构化编辑使用精确旧文本，并复用统一 diff 的版本检查。 [反馈及取舍](docs/adr/002-bounded-test-feedback.md)
- **隔离与观测**。宿主网关只允许登记操作。非 root 测试容器禁网、只读挂载源码，限制 CPU、内存、PID、临时盘和输出。CLI 保存每次运行的补丁和结构化轨迹。FastAPI、SSE 和 SQLite 提供本机单 worker 的任务状态、幂等提交、取消和事件重放。 [受控执行及取舍](docs/adr/003-controlled-execution.md) · [模块索引](docs/architecture.md#模块与产物)

项目范围是单机、受信任任务定义和固定的 Python 测试环境。公开仓库历史可能在模型训练数据中。有限上下文会漏掉动态依赖，模型会遇到无补丁、截断或网络超时。进程重启保留已记录的状态，并将未结束任务标记为中断。大型项目、任意依赖安装、开放多租户、多 worker 和断点续跑属于后续扩展。 [已知限制](docs/architecture.md#已知限制)
