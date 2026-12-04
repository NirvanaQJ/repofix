# RepoFix

RepoFix 从固定的 Python 仓库版本复现一个缺陷，调用模型生成受限补丁，并保存补丁与运行轨迹。独立验收从同一基线重放补丁，检查目标行为、旧版回归和修改范围。

开发验证已经覆盖 8 个可复现任务、3 份通过独立验收的真实模型补丁，其中 Click 修复涉及 3 个源码文件。另有实际的步数耗尽和 Docker 超时回收记录。独立检出的仓库可以运行下面的公开案例。批量实验使用上一级工作区的 `learning/exercises/`。

## 版本与验证

`v0.1.0` 提供 CLI、本地 API 和仓库内的公开复跑案例。它包含封存 v3 试验后的截断恢复改动。该改动用归档的真实模型响应重放验证，模型通过率仍待实跑验证。

标签 `holdout-v3-validated` 固定封存 v3 实际使用的产品源码。2026-12-04 的 `qwen4-max` 实跑中，5 个历史缺陷有 3 个独立通过，其中 Click 默认值补全的两文件修复通过逐文件省略检查。固定镜像独立评分与宿主重放的 5 份判定一致。检出该标签后，运行 `sha256sum -c docs/holdout-v3-source.sha256` 可核对试验源码。

## 环境

使用 Linux 上的 Python 3.14、Git 和本机 Docker。`baseline`、独立补丁重放和超时演示使用 Python 标准库。实时 `repair` 另需模型 SDK，单元测试另需 pytest。已验证的开发依赖版本如下。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install 'openai==3.60.0' 'pytest==9.2.0'
.venv/bin/python -m pytest -q tests
```

公开案例需要 `more-itertools` 的 Git 历史。已有完整仓库可以通过 `--repo` 指定，工作区内的 Click 实验另需 `upstream/click`。

```bash
mkdir -p upstream
git clone https://github.com/more-itertools/more-itertools.git upstream/more-itertools
sudo docker pull python@sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f
```

若当前账户能直接调用 Docker，运行命令可省去 `sudo` 和 `--sudo`。RepoFix 只使用任务规定的已下载镜像。测试容器以非 root 运行、禁网，源码只读挂载，并限制资源和时间。

## 运行一个任务

以下命令在 `repofix/` 执行。基线报告保留任务 ID、基线提交、Git 归档摘要、镜像和测试退出码。`baseline_reproduced` 时 CLI 返回 `0`，内部旧版测试保留实际失败码。

```bash
.venv/bin/python -m repofix baseline \
  examples/chunked_even/task.json --repo upstream/more-itertools --sudo
```

用上游公开参考修复验证完整流程时，无需模型凭据。验证器从固定基线重新应用源码补丁，检查目标行为、八项旧版回归和修改范围。

```bash
.venv/bin/python -m examples.chunked_even.verify --repo upstream/more-itertools --sudo
```

实时修复可从仓库根目录本地配置 `.repofix.local.toml` 读取 `base_url`、`model` 和 `api_key`。使用 `chmod 600 .repofix.local.toml` 限制存取，并在本地填入自己的值。进程环境中的 `REPOFIX_QWEN_BASE_URL`、`REPOFIX_QWEN_MODEL`、`DASHSCOPE_API_KEY` 各自优先。`base_url` 使用服务提供的纯 HTTPS API 地址。有直连条件时，`--direct` 可让模型客户端忽略代理环境变量。

```bash
.venv/bin/python -m repofix repair \
  examples/chunked_even/task.json --repo upstream/more-itertools --sudo --direct
```

修复 CLI 在 `evidence` 指向的目录写入 `patch.diff` 和 `run.json`。实际调用至多 6 次模型，每次最多请求 1,800 个输出 token。CLI 返回 `0` 表示流程完成且可见测试通过，返回 `1` 表示未完成，返回 `2` 表示环境、配置或执行错误，返回 `124` 表示测试超时。

运行中可用 Ctrl+C（`SIGINT`）或向 CLI 发送 `SIGTERM` 取消，成功取消分别返回 `130` 和 `143`。修复轨迹记为 `cancelled`，补丁文件为空。若活跃测试容器清理失败，CLI 返回 `2`，并记录容器名与 `cleanup_confirmed: false`。下面的本机验证分别在可见测试的子进程已经启动后发送两种信号，并核对容器与 Docker 客户端退出。它不需要模型凭据。

```bash
.venv/bin/python -B ../learning/exercises/run_repofix_cancel_demo.py --sudo
```

测试容器使用本地 Docker 日志驱动，按 1 MiB 配置轮转并保留一个未压缩的日志文件。宿主控制器分别给标准输出和标准错误保留至多 64 KiB 的原始字节，超出时保留开头与结尾，让可见测试的退出标记仍可解析。在 Linux cgroup v2 上，可以用下列命令核对实际容器配置、只读与网络边界、运行时配额和输出截断。 [Docker 日志驱动](https://docs.docker.com/engine/logging/drivers/local/)

```bash
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_isolation_demo.py --sudo
```

把下面的 `workspaces/repair-EXAMPLE` 换成真实 `evidence` 路径。独立验收通过时，脚本输出 JSON 判定 `resolved: true`。

```bash
.venv/bin/python -m examples.chunked_even.verify --repo upstream/more-itertools --sudo \
  --patch workspaces/repair-EXAMPLE/patch.diff
```

## 对照策略

`repair --strategy b0|b1|b2` 使用同一任务输入、补丁网关和可见测试配置。省略 `--strategy` 时运行 MVP 路径。

| 策略 | 检索和修复方式 |
| --- | --- |
| `b0` | 按关键词取源码片段，只向模型公布补丁工具，控制器在一次模型请求后执行可见测试。 |
| `b1` | 使用相同的关键词检索，模型在有限循环里选择读取、改动和测试。 |
| `b2` | 结合可见复现的调用、基线 traceback、Python 定义及一跳本地导入选取片段。补丁应用后自动运行可见测试。最多接受三次补丁提议，重复补丁会提前结束。 |

`run.json` 记录策略、模型请求数、片段行范围和摘要，以及补丁和可见测试的运行轨迹。先使用开发任务检查三条路径，正式效果由独立验收报告记录。

`find_symbol` 在允许修改的 Python 源码内查找函数、类、`Class.method` 和模块级赋值，返回文件和起止行。模块级赋值结果标为 `module_assignment`。`read_file` 支持按行读取，每次最多 100 行、64 KiB，定位起始行最多扫描前面的 1 MiB。整文件超过读取额度时返回 `file_too_large` 并提示按行读取。

B2 会把超过 100 行的合法区间缩短。发给模型的读取结果是连续源码，`line_range` 标明实际返回的行段和末行是否完整。模型历史保留最近三份完整读取结果，较早的只保留位置摘要。`run.json` 仍保留原始工具结果。模型可以重新读取先前省略的片段，连续重复请求仍会停止。

统一 diff 缺少末尾换行时，补丁网关会补齐后再交给 Git。修改范围、前置文件版本和补丁上下文仍须通过校验。Git 拒绝时返回出错阶段、原始错误和对应的重试提示。默认修复循环和 B2 都按补齐后的补丁计算重复判定，轨迹保留模型提交的原文。默认循环成功写入后更新所改文件的摘要，重复提交返回 `duplicate_patch`，后续可以提交新的修正。B2 遇到重复补丁时结束当前运行。

`repair --strategy b2 --patch-format edits` 使用结构化编辑。模型提交 `path`、`old`、`new`。旧文本重复时，可附上从 1 起算的 `start_line`，从该行第一个字符逐字匹配 `old`。同一文件只要有一项编辑指定行号，该文件的所有编辑就以调用前的源码定位，编辑范围须互不重叠。无行号的文件仍按顺序应用精确且唯一的匹配。匹配失败会返回文件、出错的编辑序号、原因和当前文件的候选行。工具在本地读取允许修改且版本一致的源码，每文件最多 256 KiB，生成统一 diff 后走同一套应用和验证流程。运行轨迹记录补丁格式和原始提议，默认格式为 `diff`。

`repair --strategy b2 --test-mode auto-only` 由控制器统一执行基线和补丁后的可见测试。模型可以定位、读取和提交补丁。手动测试调用会被拒绝，控制器的测试反馈照常回传。默认模式 `auto-and-manual` 也向模型提供手动测试工具。

三种策略默认共用 480 秒运行时限和 64,000 token 总预算，可通过 `--run-timeout-seconds` 和 `--total-tokens` 指定。首次请求按序列化输入字节数预留，后续根据已实测的输入 token 与字节比例加余量估算。缺少用量的请求另行预留额度，`usage` 为空，`known_usage` 记录已知小计。多轮策略可以在无工具输出截断或 SDK 超时后重试一次。B2 在工具成功执行后恢复重试机会。输出截断留下的不完整工具调用计入模型轮次和预算，B2 可在剩余轮次继续提交完整工具调用。轨迹记录恢复原因。

`run.json` 的 `model_usage` 为每次请求记录客户端耗时 `duration_seconds`、响应的 `finish_reason`、`tool_call_count` 和供应商用量。收到无工具调用的响应时，`tool_call_count` 为 `0`。请求未收到响应时，仍保留耗时，响应字段和用量为 `null`。预算预留检查拒绝的请求没有记录。

对照策略可用 `--max-output-tokens` 指定单次请求的输出上限，默认 1,800。该上限仍受每次运行剩余 token 预算约束。

`--model-request-timeout-seconds` 设置模型 SDK 的请求超时，默认 20 秒。实际传给 SDK 的设置取配置值和运行剩余秒数中的较小值。运行轨迹同时记录配置值、每次请求使用的设置和实际耗时。

## 工作区内的实验

本节的实验入口使用父工作区的任务集和评分脚本。独立检出可直接运行上面的公开案例。

### 开发集联调与批量评分

从 `repofix/` 执行以下命令。在同一个固定 `bucket` 开发任务上依次运行 B0、B1、B2，各做一次实际模型修复，再从固定快照独立重放候选补丁。先准备本地模型配置和任务指定的 Docker 镜像。Docker 可直接访问时可省略 `--sudo`，模型直连时可加 `--direct`。输出路径须是新目录。

```bash
bash ../learning/exercises/run_repofix_dev_pilot.sh workspaces/repofix-dev-pilot --sudo
```

`repairs/` 保留每次修复的退出码、轨迹和补丁。`trusted/summary.json` 记录全部尝试并链接各条 `verdict-*.json`，分别保存独立可见检查、隐藏目标、旧版回归和修改范围。`resolved` 以隐藏目标、回归及范围判定。缺少独立隐藏用例的早期开发任务只保留开发检查，评分器错误保留空判定。三条策略实际使用同一模型并具备用量记录后，联调脚本才返回成功，修复失败仍由各自原始状态和判定记录。

可独立复评已有的对照运行，开发集用 `--split dev`，验证集用 `--split validation`。

```bash
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/score_repofix_batch.py \
  --split dev --sudo --output workspaces/rescore-batch \
  workspaces/repair-FIRST workspaces/repair-SECOND
```

### 输出额度对照

从 `repofix/` 执行。`prepare` 写入八次试验的冻结计划，`run` 使用本机配置发起真实模型请求。四道开发题分别使用 1,800 和 3,600 输出 token 各跑一次。两组均使用 B2、`qwen4-max`、20 秒请求限时和同一总预算。独立评分在所有修复结束后运行，汇总记录补丁调用、可应用且合规的补丁、独立通过、请求超时和用量。已有批次可从 `run` 命令恢复。

```bash
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_output_limit.py \
  prepare workspaces/output-limit-dev
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_output_limit.py \
  run workspaces/output-limit-dev --sudo --direct
```

### 读取方式对照

四道开发题各用旧版整文件读取和新版按行读取跑一次。`prepare` 从上一轮输出额度对照的源码归档取旧版，并分别保存两组源码与摘要。两组共用 B2、`qwen4-max`、1,800 输出 token、20 秒请求限时和独立评分。汇总记录读取错误、成功的按行读取、重复动作停止、补丁和独立判定。

```bash
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_read_range.py \
  prepare workspaces/read-range-pilot
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_read_range.py \
  run workspaces/read-range-pilot --sudo --direct
```

### 模型请求限时对照

四道开发题分别使用 20 秒和 40 秒的 SDK 请求超时各跑一次。两组共用新版按行读取、B2、`qwen4-max`、1,800 输出 token、480 秒运行总时限和 64,000 token 总预算。独立评分在所有修复尝试结束后执行，汇总保留超时、补丁、独立判定、耗时和已知用量。

```bash
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_request_timeout.py \
  prepare workspaces/request-timeout-pilot
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_request_timeout.py \
  run workspaces/request-timeout-pilot --sudo --direct
```

### 补丁末尾换行对照

四道开发题分别用旧网关和补齐末尾换行的新网关各跑一次。两组共用按行读取、B2、`qwen4-max`、1,800 输出 token 和 20 秒请求限时。计划分别冻结两组源码，汇总记录缺换行提议、解析和应用失败、合规补丁及独立判定。

```bash
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_patch_newline.py \
  prepare workspaces/patch-newline-pilot
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_patch_newline.py \
  run workspaces/patch-newline-pilot --sudo --direct
```

### 补丁提交格式对照

四道开发题分别用统一 diff 和结构化编辑各跑一次。两组使用相同源码、模型、检索、预算及独立评分。汇总记录解析和应用失败、结构化编辑拒绝、重复补丁停止、合规补丁与独立判定。

```bash
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_patch_format.py \
  prepare workspaces/patch-format-pilot
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_patch_format.py \
  run workspaces/patch-format-pilot --sudo --direct
```

在两条命令中加入 `--task-set cross-file` 并使用新的目录，可复用末轮提交对照的四道 Click 开发题。两组均采用普通 B2 和自动上下文，汇总额外记录实际修改多个源码文件且通过独立评分的次数。

`--task-set cross-file-v2` 用当前源码重跑这四题，并为 Click 提示标签题采用新版公开复现。新版同时检查选项提示、直接提示及布尔参数和原始默认值。正式封存集与旧批次仍使用各自的冻结输入。

`--task-set cross-file-v3` 使用明确规定 `[(标签)]` 格式的任务卡。公开复现失败时会报告测试入口、预期格式和实际提示，独立评分沿用同一任务的目标与回归检查。

### 超长读取对照

四道开发题分别使用拒绝超长读取和自动缩短范围的控制器各跑一次。两组固定统一 diff、模型、预算、路径限制和独立评分。汇总记录缩短后成功的读取、读取错误、有效补丁和独立判定。

```bash
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_read_clamp.py \
  prepare workspaces/read-range-clamp-pilot
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_read_clamp.py \
  run workspaces/read-range-clamp-pilot --sudo --direct
```

### 测试工具可见性对照

四道开发题分别用 `auto-and-manual` 和 `auto-only` 各跑一次。两组采用同一版本源码，保持自动测试、模型、读取策略、统一 diff、预算和独立评分一致。汇总记录手动测试请求、执行和拒绝次数、自动补丁测试、合规补丁与独立通过。

```bash
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_test_mode.py \
  prepare workspaces/test-mode-pilot
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_test_mode.py \
  run workspaces/test-mode-pilot --sudo --direct
```

### 思考预算开发对照

Qwen4-Max 的 `--thinking-budget` 设置每次请求的思考 token 上限。它受当前请求输出额度的一半约束，最低为 1，实际发送的上限写入轨迹中的 `model_usage`。对照组沿用供应商默认值，实验组指定 768。两组使用相同的 1,800 输出上限、总预算、模型、B2 和补丁工具。四道开发题各执行成对试次，记录独立通过数、跨文件通过数和推理用量。 [供应商参数](https://www.alibabacloud.com/help/en/model-studio/qwen-api-via-openai-chat-completions)

```bash
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_thinking_budget.py \
  prepare workspaces/thinking-budget-dev
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_thinking_budget.py \
  run workspaces/thinking-budget-dev --sudo --direct
```

准备和运行时都加 `--split validation`，可在完整的 8 道验证题上执行同样的两组对照。验证集证据写入新的输出目录。

### 跨文件定义索引对照

`repair --strategy b2 --source-index` 在初始上下文中加上允许修改文件的类和函数位置，便于直接使用 `read_file` 打开相关行。索引最多占 2,000 字符和上下文额度的五分之一，每个文件最多列出 12 个定义。索引和源码片段共用原有的上下文预算。

开发对照覆盖全部四道允许修改多个文件的 Click 任务。两组使用相同的 Qwen4-Max、B2、补丁格式和运行预算，实验组加入定义索引。主要指标为独立通过且实际修改多个文件的题数。

```bash
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_source_index.py \
  prepare workspaces/source-index-dev
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_source_index.py \
  run workspaces/source-index-dev --sudo --direct
```

### 任务卡源码片段对照

`repair --strategy b2 --use-context-hints` 从固定快照提取任务卡标注的函数和类，作为初始源码片段。自动检索组与任务卡组共用 12,000 字符的上限、模型、工具和预算。轨迹记录实际片段的行号与摘要。四道 Click 开发题各跑两组，独立比较合规补丁、修复通过和实际跨文件通过。

```bash
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_context_hints.py \
  prepare workspaces/context-hints-dev
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_context_hints.py \
  run workspaces/context-hints-dev --sudo --direct
```

### 末轮补丁提交对照

`repair --strategy b2 --reserve-patch-turn` 在第六次模型请求时检查是否已有补丁成功应用。尚未应用补丁时，模型只收到 `apply_patch` 工具，仍可结束而不提交。前五次的工具、总请求次数、补丁校验和可见测试沿用 B2。用上一节的 `prepare` 和 `run` 命令，加 `--factor last-turn` 并指定新目录，即可在相同四道开发题上比较末轮补丁调用、合规补丁与独立通过。

### 提前提交补丁对照

`repair --strategy b2 --early-patch-turn` 从第 4 次模型请求开始检查，模型已成功读取源码且尚未提交补丁时，为它安排一个只提供 `apply_patch` 的请求。这一请求安排在最后一轮之前。收到响应后，剩余请求恢复常规工具，模型可根据自动可见测试反馈继续定位或修订。截断和超时沿用现有恢复与预算。

在 `run_repofix_context_hints.py` 的 `prepare` 和 `run` 命令中加 `--factor early-patch`，两组都使用结构化编辑，Click 提示标签题采用 v3 任务卡。对照记录补丁调用、可应用补丁、独立通过和模型首次提交的请求序号。

### 末轮补丁修订

`repair --strategy b2 --reserve-revision-turn` 在补丁已应用且公开测试仍失败时，为最后一次模型请求保留 `apply_patch`。如果公开 traceback 指向允许修改的源码，测试反馈附上最多两个带行号的当前源码片段。若末轮预算无法容纳配置的完整输出，控制器先用路径和行号替换已经被补丁修改过的源码读取结果，再计算可发出的输出额度。未改动文件的源码、最新公开失败和超时请求的用量预留继续随各自记录保留。此选项可与 `--early-patch-turn` 同时启用。

### 调用依赖检索对照

`repair --strategy b2 --dependency-context` 保留允许修改文件中的初始片段，再从公开复现的 API 调用、当前源码的调用和导入关系补充相关定义。补充片段记录来源调用和行号，受 12,000 字符上限约束。对能通过简单参数类型注解解析到另一允许文件的成员调用，上下文优先附上方法定义和调用点的位置。

在 `run_repofix_context_hints.py` 的 `prepare` 和 `run` 命令中加 `--factor dependency-context`，可在采用提前提交和结构化编辑的四道开发题上比较初始上下文。汇总记录源码读取次数、可应用补丁及两种验证结果。

### 验证集试跑与消融

在 `repofix/` 中先冻结计划，再运行。`prepare` 只生成本地计划。`run` 使用已配置的模型端点和凭据，以 `qwen4-max` 串行调用。已有计划可从第二条命令直接恢复。若需要新计划，指定另一个空输出目录。

```bash
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_validation.py \
  prepare workspaces/validation-pilot
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_validation.py \
  run workspaces/validation-pilot --sudo --direct
```

8 个验证任务分别运行 B0、B1、B2、`b2-keywords` 和 `b2-no-feedback` 各一次。`b2-keywords` 使用关键词检索，控制器沿用 B2。`b2-no-feedback` 保留自动测试和原始轨迹，屏蔽传给模型的修复后测试结果。失败后继续请求本身仍可提示测试未通过。各配置共用固定镜像、预算和独立评分，封存测试留到正式对照。

`plan.json` 固定顺序、代码及输入摘要。`summary.json` 保留所有预排试次、各配置修复数、用量、耗时和对 B2 的逐任务配对计数。详细验收记录在 `trusted/`。遇到中断时，重新执行 `run` 会继续尚未启动的试次，已启动试次保留现有证据。

复查 B0 时，用 `prepare ... --b0-only` 创建新目录。计划保留原先 8 道验证题和 B0 的相对顺序，可用同一 `run` 命令复跑。

### 封存集正式对照

正式对照使用已验收的 20 道封存题。B0、B1、B2 对每题各重复 3 次，按固定种子交错串行执行。`prepare` 校验冻结数据并写入计划，`run` 使用验证集所用的直连端点和固定镜像。中断后回到同一个输出目录继续，已启动的试次保留原始证据。

```bash
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_holdout.py \
  prepare workspaces/repofix-formal
PYTHONPATH=. .venv/bin/python -B ../learning/exercises/run_repofix_holdout.py \
  run workspaces/repofix-formal --sudo --direct
```

修复进程只接收可见任务卡和固定基线。全部修复试次结束后才开始独立评分。`summary.csv` 保留全部 180 行，`summary.json` 按任务汇总三次运行，报告按任务重采样的区间、失败类型、耗时和用量。计划记录价格来源及按标准价折算的配置预算，实际账单需以账号记录核对。

## 架构决策

- [固定快照上的源码上下文](docs/adr/001-source-context.md)
- [有限测试反馈与独立评分](docs/adr/002-bounded-test-feedback.md)
- [固定快照与受控执行](docs/adr/003-controlled-execution.md)

## 在干净目录复跑 MVP

从工作区的 `repofix/` 执行。传入已有的三个模型修复目录，顺序为 `chunked_even`、`bucket`、Click。每个目录提供 `patch.diff` 和 `run.json`；下面是这次开发验证的本地目录名。

```bash
bash ../learning/exercises/replay_repofix_mvp.sh \
  workspaces/repair-dqa9x6ej workspaces/repair-3pqx7eqr workspaces/repair-2jf3wihu --sudo
```

脚本创建新的临时源码目录和虚拟环境，复用两个上游 Git 仓库及固定镜像。它复制三份补丁和四项版本字段，随后复跑八个旧版基线、三份模型补丁的独立验收、五项参考修复的可见与旧版回归，以及真实容器超时回收。该流程无需 Qwen 凭据或新模型调用。

看到 `Clean replay passed` 后，在打印的 `artifacts` 目录可查看三份基线和独立判定、五项批次汇总及超时 `proof.json`。`versions.txt` 记录运行工具版本和当前 RepoFix HEAD，`inputs.sha256` 固定实际复制的工作树源码、任务及补丁。可从临时目录执行 `sha256sum -c artifacts/inputs.sha256` 核对输入。

实习版复跑在同一流程上增加隔离、取消和 HTTP／SSE 验收。脚本用新虚拟环境安装 API 依赖，保留实际安装的 wheel 和对应运行证据。复跑使用已有补丁，无需模型凭据。

```bash
bash ../learning/exercises/replay_repofix_mvp.sh \
  workspaces/repair-dqa9x6ej workspaces/repair-3pqx7eqr workspaces/repair-2jf3wihu \
  --internship --sudo --output-dir workspaces/internship-replay
```

默认下载 API 依赖。已有完整 wheel 目录时加 `--wheelhouse PATH`，整个依赖安装可离线进行。成功后 `artifacts/internship-replay.json` 索引八个固定基线、三份历史模型补丁的独立复验，以及隔离、超时、取消和 API 报告。`api-dependencies.txt` 记录新环境实际安装的版本。源代码、任务、补丁和 wheel 都可用 `inputs.sha256` 核对。

历史步数耗尽的原始记录保存在本地 `workspaces/repair-v5mcl4zr/run.json`。可用固定模型替身重复 CLI 的限步退出测试。

```bash
.venv/bin/python -m pytest -q tests/test_cli.py -k step_limit
```

## 本地 API

从 `repofix/` 安装 API 依赖并注册一份可信任务卡。服务监听 `127.0.0.1:8000`，在同一个输出目录中只启动一个 worker。需要 sudo 访问 Docker 时先授权，再给服务加 `--sudo`。worker 使用已有的 sudo 授权，运行途中不会弹出密码提示。模型使用与 CLI 相同的本机配置。

```bash
.venv/bin/python -m pip install -r requirements-api.txt
sudo -v
.venv/bin/python -m repofix.api \
  --task examples/chunked_even/task.json \
  --repo upstream/more-itertools --sudo --direct
```

`POST /runs` 接受已注册的 `task_id` 和可选 `strategy`，默认 `b2`。同一 `Idempotency-Key` 与相同请求返回已有 `run_id`，更改策略后复用同一键返回 `409`。下面的请求会启动实际修复。

```bash
curl -sS http://127.0.0.1:8000/runs \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: repofix-demo-1' \
  -d '{"task_id":"more-itertools-chunked-even-public-example","strategy":"b2"}'
```

把 `RUN_ID` 换成提交结果中的 `run_id`。

```bash
curl -sS http://127.0.0.1:8000/runs/RUN_ID
curl -N http://127.0.0.1:8000/runs/RUN_ID/events
curl -sS -X POST http://127.0.0.1:8000/runs/RUN_ID/cancel
```

SSE 发送状态变化，通过 `Last-Event-ID` 重放之后的事件。断开流不会影响后台运行。取消排队中的任务会直接结束该任务，取消运行中的任务会向 CLI 发送 `SIGTERM`。运行状态和事件写入 `workspaces/api/runs.sqlite3`。服务重启会把未结束的运行标记为 `interrupted`。状态中的补丁和轨迹引用相对于 `workspaces/api/runs/RUN_ID/`，可见测试结果仍以 `agent_completed` 和 `visible_passed` 表示。

安装依赖后，可以用一条命令验收本机 HTTP、SSE 和 Docker。验收脚本在临时回环端口启动服务，等固定测试运行后断开 SSE，然后通过 API 取消。它会核对幂等提交、事件重放、容器退出和空补丁，并保存 `proof.json`。这个流程无需模型凭据。

```bash
.venv/bin/python -B ../learning/exercises/run_repofix_api_demo.py --sudo
```

## 5 分钟演示

以下时间为讲解分配。提前打开已有的本地证据。演示中只运行 API 取消脚本，其他阶段展示已有报告。

**0:00–0:40 · 输入与输出**

“RepoFix 是一个受控的 Python 仓库修复工具。输入是一份任务卡，里面有缺陷描述、固定 Git 提交、允许修改的源码和可见复现。CLI 先从固定快照复现失败，再给模型读取源码、提交补丁和测试的机会。最终保存补丁与轨迹，独立评分器在另一份快照重放补丁。”

屏幕展示 Click 任务卡和一份真实运行产物。 [开发任务卡](../learning/exercises/task_click_no_standard_streams.json) · [CLI 轨迹](workspaces/repair-2jf3wihu/run.json)

**0:40–1:45 · 跨文件开发案例**

“这个 Click 开发任务在标准流不可用时触发失败。真实模型运行修改了 `_compat.py`、`_termui_impl.py` 和 `utils.py`。先看 CLI 导出的补丁，再看独立判定。评分器从同一提交重建快照，核对文件范围、隐藏目标和旧版回归，记录 `resolved=true`。”

先打开补丁，随后切到独立判定中的修改范围和回归结果。 [模型补丁](workspaces/repair-2jf3wihu/patch.diff) · [独立判定](workspaces/repair-2jf3wihu/click-verification-8svmzkh6/verdict.json)

**1:45–2:35 · 失败和运行边界**

“写入前检查目标文件和源码版本，重复提交会被阻断。测试在只读挂载、无外网的 Docker 容器里运行。这里的超时实验返回 124，测试已经启动，容器随后被移除。轨迹把测试失败、超时和补丁拒绝分别留下，便于定位问题。”

屏幕展示超时退出、容器清理和实际容器配额。 [超时报告](workspaces/isolation-real-2026-12-02/timeout-demo-nbtp_cxu/proof.json) · [隔离报告](workspaces/isolation-real-2026-12-02/isolation-demo-rj5j003b/proof.json)

**2:35–4:10 · API、断线和取消**

“API 复用同一个 CLI 工作进程。相同的幂等键返回同一个运行 ID，更换请求参数返回 409。脚本先读到 `queued` 和 `running`，主动断开 SSE 后容器仍运行。发出取消请求再用最后事件 ID 重连，会收到 `cancelling` 和 `cancelled`。最后检查 CLI 退出 143、容器退出和空补丁。”

在 `repofix/` 运行下列命令，打开终端给出的新 `proof.json`。现场切换时也可打开已验收的真实报告。 [真实 API 证据](workspaces/api-http-real-2026-12-02/api-demo-dyt41_w8/proof.json)

```bash
.venv/bin/python -B ../learning/exercises/run_repofix_api_demo.py --sudo
```

**4:10–5:00 · 正式结果和完成边界**

“首轮正式实验在 20 个封存任务上做了 180 次试验，B0、B1、B2 分别独立通过 0、2、3 次。后来独立冻结的 v3 有 5 个真实缺陷，同一版本修好 3 个，其中一个补丁经逐文件省略确认需要改两个文件。”

屏幕展示版本与验证记录。 [v3 源码清单](docs/holdout-v3-source.sha256)

## 本地证据与发布

`upstream/`、`workspaces/` 和 `.repofix.local.toml` 保留在本地。可信侧的参考补丁与独立用例位于 Agent 工作快照之外。公开前单独审查凭据、原始轨迹、上游许可及补丁内容。正式实验报告、Docker 隔离报告和本机 API 验收证据保存在各自运行目录。RepoFix 可以独立运行，后续与 RunProof 通过外部 CLI 和版本化 JSON 对接。
