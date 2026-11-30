# sf-framework

可扩展的 agent 任务评测基础框架。当前支持 **A 类步进环境**（官方 ALFWorld、WebShop）和 **B 类 Docker 工作区**。两类任务使用独立配置的评分器，并共用 ACP 和 LLM 轨迹格式。

框架可直接运行现成 Agent 作为基线，也可从已评分的轨迹维护经验 Wiki 和 Skill，用固定的 Wiki 内容做对照评测。

## 当前环境

已创建 Conda 环境 `sf-framework`，Python 3.10。当前机器已安装 Codex CLI 0.166.0，原生集成使用其 app-server JSON-RPC 接口。

```bash
cd "/home/hb/projects/general self-evolving framework"
conda activate sf-framework
sf doctor
sf auth status
```

其他机器可执行：

```bash
conda env create -f environment.yml
conda activate sf-framework
bash scripts/bootstrap.sh
# 需要 Node.js 22+ 和可用的 Java；本机验证使用 Java 21。
npm install -g @openai/codex@0.166.0
sf setup alfworld
sf setup webshop
```

`requirements/benchmarks.txt` 是 Python 3.10 的兼容依赖配置；`requirements/installed.lock.txt` 保存本机安装版本。环境源码、任务数据和奖励函数沿用官方，但依赖版本并非 2022 年 WebShop requirements 的逐项复刻，尤其 spaCy 和英文模型版本可能影响文本匹配细节。每次运行都会保存完整包版本。

## Benchmark 数据目录

| Benchmark | 数据位置 | 当前配置 |
|---|---|---|
| ALFWorld | `data/alfworld/json_2.1.1/` | TextWorld 游戏和任务元数据。`test` 读取 `valid_unseen`，筛选后 134 局。 |
| WebShop | `vendor/WebShop/data/`、`vendor/WebShop/search_engine/indexes/` | 商品、属性和人写指令 JSON，以及全文检索的 Lucene 索引。全量商品目录的 `test` 取 500 道题。 |
| Werewolf | 相邻仓库 `../self-evolving/seeh/environments/werewolf_six.py` | 根据 `configs/werewolf.codex.toml` 中的种子与角色预设生成 36 局。 |
| SkillsBench | `data/skillsbench-v1.1/tasks/` | 官方 v1.1 的 87 个任务包，含环境和评分文件。 |
| SkillFlow | `data/skillflow/test_tasks/` | 官方测试集的 20 个家族、166 个任务包。 |
| SpreadsheetBench 2 | `data/spreadsheetbench2/spreadsheetbench-v2/`、`data/spreadsheetbench2/upstream/evaluation/` | 数据目录含题目索引、输入与参考工作簿，另有官方评分代码。当前配置可跑 297 道题，另外 24 道 Visualization 题的数据也已在本地。 |

评测结果、轨迹和运行产物保存在 `runs/`。本地数据和运行结果不纳入源码版本管理。WebShop 在首次创建索引时使用临时转换文件，建好的 Lucene 索引用于后续评测。

## 账号登录与直接运行

复用 Codex 的登录能力，不自行实现 OAuth、不读取或复制账号 token。已登录时可直接运行：

```bash
sf run --config configs/alfworld.codex.toml --episodes 1 --output runs/alfworld-first
sf run --config configs/webshop.codex.toml --episodes 1 --output runs/webshop-first
```

需要登录时，浏览器或设备码方式任选一种：

```bash
sf auth login --method chatgpt
sf auth login --method chatgpt --device-auth
```

ALFWorld 的账号运行配置使用 `gpt-6-luna` 和 `high`，默认结果目录为 `runs/alfworld-codex-luna-high`。WebShop 使用 `gpt-6-luna` 和 `medium`，默认结果目录为 `runs/webshop-codex-luna-medium`。框架支持通过 `--model` 覆盖模型。省略配置中的 `agent.model` 时，跟随 Codex 用户默认模型。

长期设置推理强度，在对应 TOML 的 `[agent]` 下填写 `reasoning_effort = "medium"`。命令行 `--reasoning-effort` 优先于配置文件；省略这两处时沿用 Codex 配置。这个项目使用的字段名是 `reasoning_effort`，由适配器传给 Codex 的 `turn/start.effort`。明确指定模型、推理强度：

```bash
sf run --config configs/alfworld.codex.toml \
  --model YOUR_AVAILABLE_MODEL_ID --reasoning-effort medium \
  --episodes 10 --output runs/alfworld-model-a
```

指定的模型不会被框架静默替换。实际 model/provider、推理强度、Codex 版本和 token 使用信息写入结果。可使用 `--codex-home /path/to/separate-codex-home` 复用其他登录目录；框架不会修改全局 Codex 配置。

## API 密钥与非 GPT 模型

**Codex + OpenAI API 密钥**可以在单次运行时选择，无需退出现有 ChatGPT 账号：

```bash
# 在终端安全地设置 OPENAI_API_KEY；不要把密钥写进配置或命令参数。
read -rs OPENAI_API_KEY
export OPENAI_API_KEY
sf run --config configs/alfworld.codex.toml --auth api_key \
  --model YOUR_AVAILABLE_API_MODEL_ID --output runs/alfworld-api

# 同样适用于 WebShop
sf run --config configs/webshop.codex.toml --auth api_key \
  --model YOUR_AVAILABLE_API_MODEL_ID --output runs/webshop-api
```

也提供官方 Codex CLI 的持久化 API 登录入口：

```bash
sf auth login --method api-key --api-key-env OPENAI_API_KEY
```

这条命令会由 Codex 保存登录状态，可能改变当前 Codex 登录模式。想分别保存账号和 API 登录，可给 `sf auth login` 和 `sf run` 设置不同的 `--codex-home`。持久化 API 登录后，运行时使用 `--auth existing`。

**Codex + 第三方模型服务**需要该服务实现 Codex 兼容的 Responses 工具调用协议：

```bash
sf run --config configs/alfworld.codex.toml --auth provider \
  --base-url http://localhost:8000/v1 --api-key-env MODEL_API_KEY \
  --model YOUR_MODEL_ID --output runs/alfworld-codex-custom
```

要复用 Codex 用户配置里已有的提供方，可以复制对应 benchmark 的配置，在副本的 `[agent]` 中设定 `auth = "provider"`、`provider` 和 `model`，其中 `provider` 填已有提供方的名称。

**只支持 OpenAI Chat Completions 的第三方模型**使用单独的 `openai_chat` agent 后端：

```bash
sf run --config configs/alfworld.codex.toml --agent openai_chat \
  --base-url http://localhost:8000/v1 --api-key-env MODEL_API_KEY \
  --model YOUR_MODEL_ID --output runs/alfworld-chat-model

sf run --config configs/webshop.codex.toml --agent openai_chat \
  --base-url http://localhost:8000/v1 --api-key-env MODEL_API_KEY \
  --model YOUR_MODEL_ID --output runs/webshop-chat-model
```

该后端有完整消息历史和 function/tool 调用循环，适用于实现兼容工具调用的服务。它是另一种 agent 基线，结果中的 agent 类型与 Codex 分开记录，不把它标成 Codex 成绩。第三方服务需支持工具调用，不能仅有文本补全能力。

## 执行方式与评分

现有 ALFWorld 和 WebShop 配置默认使用以下设置。

```toml
[execution]
kind = "step"

[evaluation]
kind = "environment"
```

`step` 通过 `sf_step` 向官方环境提交动作并返回最新观察，同时记录步数和结束状态。默认的 `environment` 评分器读取环境给出的分数和成功标志。

B 类可用 [工作区示例配置](configs/workspace.codex.toml) 实跑。Docker 需要可用，配置的镜像应已在本机。示例使用 `ubuntu:24.04`。

```bash
sf run --config configs/workspace.codex.toml --output runs/workspace-demo
```

`task.kind = "workspace"` 从任务目录读取 `instruction.md`，将可选的 `input/` 拷贝到每局独立的 `workspace/`。`execution.kind = "workspace"` 用 `sf_exec({"command": "..."})` 提供容器内的 Shell。命令从 `/workspace` 开始执行，容器使用只读根文件系统、独立工作区和禁用网络。任务用时间和工具调用预算，`run.max_steps` 留空。最终工作区保存在本局尝试目录中。

执行结束且容器停止后，`evaluation.kind = "file_text"` 读取 `evaluation.options.path` 指定的交付物，以去除首尾空白后的 UTF-8 文本与 `expected` 比较。Agent 的结束状态和评分器状态分别保存在 `result.json` 的 `agent_status` 和 `evaluation` 中。执行后端、评分器和镜像 ID 都计入断点续跑校验。

自定义评分器可将 `evaluation.kind` 设为 `module:factory`。工厂接收 `EvaluationConfig`。评分器实现 `metadata(task_metadata) -> dict`（可提供 `score_range`）和 `evaluate(episode: EvaluationInput) -> Grade`。评分输入包含 agent 结果和本局输出目录，并按执行方式提供环境结果或最终工作区。评分器可以独立于 agent 和执行后端更换。

### SkillsBench 1.1

[SkillsBench 配置](configs/skillsbench.codex.toml) 使用官方 BenchFlow `TaskRuntime` 读取 `task.md`、启动任务 Docker 环境，并在 agent 退出后、容器清理前调用官方 verifier。Codex 通过 `sf_exec` 在任务容器内以 root 执行命令，从任务自己的工作目录开始，以支持题目中要求的 `/root` 等绝对路径。配置默认使用 `gpt-6-luna`、`medium`、ChatGPT 登录，以及 SkillsBench 的 `no-skill` 条件。

准备 Docker Compose、Codex 登录和 Python 3.12 或更新版本。可以在这个 Python 环境中执行 `python -m pip install -e '.[skillsbench]'`。本机已有独立的 BenchFlow 0.6.5 环境，也可直接用其 Python 运行框架，无需更换 ALFWorld 所用的 Python 环境。

```bash
# 从本地官方仓库导出固定 v1.1 的任务包
mkdir -p data/skillsbench-v1.1
git -C /home/hb/projects/skillsbench archive v1.1 tasks | tar -xf - -C data/skillsbench-v1.1

sf tasks --config configs/skillsbench.codex.toml
sf run --config configs/skillsbench.codex.toml \
  --task-id econ-detrending-correlation --task-id dialogue-parser --workers 2 \
  --output runs/skillsbench-codex-demo
```

每局保留 `acp_trajectory.jsonl`、`llm_trajectory.jsonl` 和 `result.json`。`benchflow_rollout` 指向本局的 BenchFlow 目录，内有官方 verifier 的奖励、日志和它导出的产物。官方 verifier 返回的标量奖励写入 `score`，满分 1 记为成功。评分器异常单独记入 `evaluation.status`。

### SkillFlow

[SkillFlow 配置](configs/skillflow.codex.toml) 读取官方数据集的 `test_tasks/<家族>/<任务>`，用 Harbor 启动任务的 Docker 环境并运行原版 `tests/test.sh`。任务 ID 保留家族前缀，家族内优先采用发布包里的任务排序。本配置以独立任务基线运行，每局使用新会话，采用 `gpt-6-luna`、`medium` 和 ChatGPT 登录。

Harbor 依赖 Python 3.12 或更新版本和 Docker Compose。本机的项目 `.venv` 已安装 Harbor。新环境可用 `uv venv --python 3.12 .venv` 和 `uv pip install --python .venv/bin/python -e '.[skillflow]'` 安装。

```bash
# 下载验证用的两个任务包。需要整套数据时去掉 --include 及其两个模式。
hf download zhang-ziao/SkillFlow-Task --repo-type dataset \
  --revision ecaadb0e25d5d5cfd87bd86d81e77b4abe3a00bc --local-dir data/skillflow \
  --include 'test_tasks/HWPX-Document-Automation/hwpx-event-announcement/*' \
            'test_tasks/Medical-Data-Standardization/cardio-panel-template-harmonization/*'

.venv/bin/sf tasks --config configs/skillflow.codex.toml
.venv/bin/sf run --config configs/skillflow.codex.toml \
  --task-id HWPX-Document-Automation/hwpx-event-announcement \
  --task-id Medical-Data-Standardization/cardio-panel-template-harmonization \
  --workers 2 --output runs/skillflow-codex-demo
```

本地从任务的 Dockerfile 构建镜像。若基础镜像 `skillevlove/harbor-cli-openhands:ubuntu24.04` 拉取失败，可以用 [SkillFlow 官方构建脚本](https://github.com/ZhangZi-a/SkillFlow/tree/7b49ff5a7e26cd7706e959bfa0dba4746d18440d/docker/harbor-cli-base) 本地构建，调用时把该镜像名作为第一个参数。每局在尝试目录保留两份框架轨迹和 `harbor/verifier/` 评分日志。

### SpreadsheetBench 2

[SpreadsheetBench 2 配置](configs/spreadsheetbench2.codex.toml) 接入 `Debugging`、`Financial_Model` 和 `Template`。任务 ID 采用 `类别/原版 ID`。任务容器接收官方题目和单个只读输入工作簿，通过 `sf_exec` 生成 `<id>_output.xlsx`。评分容器在任务容器关闭后运行官方 `evaluation.py`，二元准确率及改动、回归准确率写入 `result.json`。LibreOffice 用官方 `open_spreadsheet.py` 重算输入、参考答案和提交物的副本。Visualization 有独立的 Windows Excel/WPS 和视觉模型评分流程。

SpreadsheetBench 2 的执行 Agent 可以用 `sf_exec` 执行 shell，用 `view_xlsx` 列出工作表或查看指定行的值和公式，用 `submit` 结束当前题并触发评分。查看器采用固定上游提交的官方脚本，以只读挂载的方式供该 benchmark 使用。 [官方查看器](https://github.com/RUCKBReasoning/SpreadsheetBench-2/blob/a7bdc2d358e052d35a94768e1f487c0d9e9c0011/SWE-agent/tools/view_xlsx/bin/view_xlsx)

启动指令提供该题的容器内输入路径、输出路径和工作簿编辑约束。首条用户消息使用官方题库中该题的 `instruction` 原文。

`[execution.options]` 中的 `command_timeout_seconds = 60` 限制单条 `sf_exec` 命令，`max_consecutive_execution_timeouts = 3` 控制连续超时退出的阈值。前两次连续超时会终止该命令并将错误反馈给 Agent，第三次连续超时结束该题。命令在时限内退出会重置计数。启用超时重试的工作区镜像需提供 GNU `timeout`，SpreadsheetBench 2 镜像已包含它。

```bash
hf download KAKA22/SpreadsheetBench-v2 spreadsheetbench-v2-09-10.zip --repo-type dataset \
  --revision 5a2215ed4121945ab09d8723df2995602090b042 --local-dir data/spreadsheetbench2
unzip -n data/spreadsheetbench2/spreadsheetbench-v2-09-10.zip -d data/spreadsheetbench2
git clone https://github.com/RUCKBReasoning/SpreadsheetBench-2.git /tmp/spreadsheetbench2-upstream
mkdir -p data/spreadsheetbench2/upstream
git -C /tmp/spreadsheetbench2-upstream archive a7bdc2d358e052d35a94768e1f487c0d9e9c0011 evaluation \
  | tar -xf - -C data/spreadsheetbench2/upstream
docker build -t sf-spreadsheetbench2:a7bdc2d examples/spreadsheetbench2

sf tasks --config configs/spreadsheetbench2.codex.toml
sf run --config configs/spreadsheetbench2.codex.toml --task-id Template/06_05 \
  --task-id Debugging/01_02 --workers 2 --output runs/spreadsheetbench2-codex-demo
```

镜像沿用官方 Dockerfile 的 Debian Bullseye Python 基础镜像，通过 Debian 归档源安装 LibreOffice Calc 和 UNO。完成的工作簿保存在本局的 `workspace/` 目录。

## A 类任务条件

| 条件 | ALFWorld | WebShop |
|---|---|---|
| 环境 | 官方 TextWorld 游戏，ALFWorld 0.4.2 | 官方 `WebAgentTextEnv`，源码 commit `64fa2a5` |
| 默认测试集 | `valid_unseen`，实际识别 134 个任务 | 官方打乱后的目标索引 `0–499` |
| 验证集 | `valid_seen` | 索引 `500–1499` |
| 训练集 | `train` | 索引 `1500` 及以后 |
| 默认环境动作上限 | 50 | 100 |
| 观察 | 文本 | `text_rich`，不含图像特征，不显示 Attributes 页 |
| 动作信息 | 配置 `admissible` 或 `generation` | 页面公开可点击项及搜索接口 |
| 成功判定 | 环境的 `won` 标志 | 购买终止且官方 reward 为 1 |
| 分数 | 0/1 | 官方原始 reward，0–1；另提供换算到 0–100 的均分 |

ALFWorld 默认配置显式选择 `admissible`，每步给出合法动作列表。若比较使用命令生成的模型，应复制配置并改成 `action_mode = "generation"`，此时不会把合法动作列表交给 agent。

WebShop 默认使用完整数据，绝不在缺文件时自动换成 1000 商品预览版。准备工具支持显式 `--catalog small`，相应运行配置也必须写 `catalog = "small"`；这类结果必须单独报告。

WebShop 完整数据从固定 revision 的 `HongbangYuan/webshop` 镜像下载，三个文件有固定 SHA-256 校验。Lucene 文档构造字段、索引选项与官方代码一致。价格/预算生成前设定固定种子，保存数据与索引哈希，以及每局含实际目标文本的初始观察哈希和轨迹。固定种子有助于本框架内比较，不意味着与每篇历史论文的随机价格条件完全一致。

任何字符串形式的动作都会真正送入官方环境；无效动作也消耗一次环境步数。没有免费重试、自动替换动作或目标答案查询。agent 从任务消息和 `sf_step` 返回值获取环境公开的观察，不能重置游戏。每局使用独立的临时 Codex 会话，不提供文件/终端环境，关闭无关 MCP、插件、网页搜索及子 agent 能力，避免访问数据文件中的答案。

步进任务初始化后，首次用户消息直接包含原始 `observation`，环境提供可用动作列表时附带 `available_actions`。每次 `sf_step` 正常返回最新观察、环境提供的可用动作列表和 `done`。执行提示词要求用最新返回的观察选择下一步，在 `done` 为 `false` 时继续行动。环境终止或步数预算耗尽时，`done` 变为 `true`。运行结束后可从 `result.json` 查看步数、终止状态和停止原因。调用格式错误时返回 `error`。

如果 Codex 正常结束当前回合，而环境仍可继续，框架会在同一会话中发送最新观测和剩余步数，请求下一步动作。环境动作、工具调用、模型调用和超时预算按整局累计。

### 六人狼人杀

[狼人杀配置](configs/werewolf.codex.toml) 从 `task.root` 加载旧 SEEH 项目的 `SixPlayerWerewolfMatch`。原控制器负责夜间技能、白天发言、秘密投票和胜负判定。在受测席位需要决策时，框架暂停对局。首次观察随任务消息提供，包含公开事件和该席位有权知道的私有信息。`sf_step` 提交一条发言或动作，推进到该席位的下一次决策或整局结束，并返回更新后的观察。投票、验人、狼刀和女巫技能使用旧控制器的动作格式与校验，自由发言直接传文本。每次提交都计入步数，旧控制器在非法选人后仍会给一次重试机会。

配置默认使用 `gpt-6-luna` 和 `medium` 控制一席，另外五席以及发言摘要使用 SEEH 的确定性脚本。任务按种子和席位轮换，默认是 `one_wolf` 阵容，也可把 `task.options.role_preset` 设为 `two_wolves`。胜负按受测席位所属阵营计算，阵营获胜得 1 分，落败或达到六天安全上限仍无胜方得 0 分。受测席位出局后，其余席位继续推进到本局结束。结果中的 `evaluation.details` 保存席位、角色、种子、获胜阵营及存活状态。

每次尝试的 `environment_events.jsonl` 按 `seq` 记录从开局到结束的环境事件，包括被测席位出局后的发言和投票。`match_event` 行保留原控制器的 `visibility`，出局对应的事件有 `tested_player_eliminated: true`。`match_finished` 行记录胜方、被测席位和存活状态。框架提前关闭对局时记录 `match_aborted`，此前已发生的事件仍可读取。这份文件用于赛后复盘，判断模型在某次决策前知道什么应读取当时的 Agent 轨迹。

```bash
sf tasks --config configs/werewolf.codex.toml
sf run --config configs/werewolf.codex.toml --task-id one_wolf-0002 \
  --output runs/werewolf-codex-demo
```

## 批量运行与结果

先看实际任务列表：

```bash
sf tasks --config configs/alfworld.codex.toml --limit 10
sf tasks --config configs/webshop.codex.toml --limit 10
```

跑完整测试集时显式使用 `--all`，默认只跑一局，避免把接口验证误当作完整评测：

```bash
sf run --config configs/alfworld.codex.toml --all --output runs/alfworld-full
sf run --config configs/webshop.codex.toml --all --output runs/webshop-full
```

验证集和测试集的并发数默认是 `1`。可以通过 `--workers N` 或 TOML 的 `[run] workers` 设置，命令行优先。

```bash
sf run --config configs/alfworld.codex.toml --all --workers 4 \
  --output runs/alfworld-test-luna-medium-w4
sf run --config configs/webshop.codex.toml --all --workers 4 \
  --output runs/webshop-test-luna-medium-w4
```

每个任务使用独立的环境、agent 对话和输出目录。Codex 在不同进程中运行，模型请求可以重叠。ALFWorld 的共享 PDDL 解析器和 WebShop 的短环境操作由锁保护，锁外的模型调用并行执行。WebShop 仅加载一份商品库和索引，各任务使用唯一会话前缀。

交互终端原地刷新总进度和带边框的 worker 表格，显示任务状态、工具调用次数和最近一次调用。进度区显示本次启动的已用时间，并根据本轮完成任务的速度估算总时长和剩余时长。样本不足时显示 `—`。重定向标准错误时，进度退回为普通文本，每个执行完的任务输出一条结果。最终 JSON 汇总输出到标准输出，`summary.json` 由主调度器按任务列表顺序写入。并行请求共用账号额度。

配置中的 `run.task_ids` 可以指定固定任务；也可通过 `--start N --episodes K` 选择连续子集。相同模型预算和任务列表下比较不同 agent。`max_steps` 控制环境动作；`agent.max_tool_calls` 控制工具调用；`agent.max_model_calls` 控制模型请求，Codex 以 token 使用更新通知观测请求数，内部网络重试不单独计数；`timeout_seconds` 控制单局 agent 时间。

```bash
sf run --config configs/alfworld.codex.toml --all --output runs/alfworld-full --resume
# 错误/超时局保留原尝试，在独立目录重试：
sf run --config configs/alfworld.codex.toml --all --output runs/alfworld-full --resume --retry-errors
```

断点续跑校验配置、任务集合、官方数据/索引、框架/插件源码和 Python 包版本，并记录 Codex 用户配置指纹；条件变化时拒绝混入旧结果。未明确指定模型时，也会沿用已完成任务记录中的实际模型，防止默认模型变化后混合成绩。并行派发前统一确定 Codex 的默认模型；一个输出目录只允许一个调度进程。

`--resume` 时可以调整验证和测试的 `workers`。自进化训练续跑沿用原来的 `mini_batch_size` 和 `batch_size`，以保持摄入和 Dreaming 分组。每次调用的调度设置和实际耗时记录在 `invocations.jsonl`。

按 Ctrl+C 时，调度器停止派发新任务，通知正在运行的任务停止并保存部分轨迹，关闭 Codex 进程。下次 `--resume` 会自动重新运行标记为 `interrupted` 的任务，保留旧尝试目录。同步 Chat API 后端需要等当前 HTTP 请求返回或超时后响应中断。

独立评测目录结构（自进化训练目录见下节）：

```text
runs/<name>/
  manifest.json                     # 配置、来源、数据哈希、任务列表、实现指纹、依赖版本
  summary.json                      # 成功率、Wilson 区间、均分、步数、错误与停止原因
  invocations.jsonl                 # 每次启动/续跑的 worker 数、耗时和复用任务数
  episodes/00000/
    result.json                     # 当前结果
    attempt_001/
      acp_trajectory.jsonl          # 对话、工具调用及其所属模型请求
      llm_trajectory.jsonl          # 末次请求、最终回复、请求索引及需补存的工具结果
      environment_events.jsonl      # 狼人杀完整对局事件，含可见性和终局
      codex.stderr.log              # Codex 诊断日志
      result.json                    # 执行状态与独立评分结果
      workspace/                     # B 类任务的输入文件和交付物
```

两份 agent 轨迹在单局结束时写入。ACP 工具调用的 `kind` 统一为 `execute`。ACP 的 `llm_call_index` 从 1 开始，与 LLM 轨迹中 `calls[].index` 对应。相同索引表示工具来自同一次模型请求。后一条工具记录的 `reasoning_since_previous_tool` 为 `true` 时表示发现了推理证据，`false` 表示该区间可确认没有单独的推理，`null` 表示首个工具或证据不足。跨模型请求也可能没有推理条目。

Codex 使用本地原生追踪关联模型响应与工具调用，包括同一个执行单元发出的多个工具。末次请求如果使用 WebSocket 增量，会沿响应 ID 展开请求上下文。最终回复在未产生时记为 `null`，缺失的请求上下文也记为 `null`。新版实验使用新的输出目录。

每条 ACP `tool_call` 的 `tool_result_preview` 保存最多 1,200 个字符的工具结果文本。较短的结果原样保存，超出上限时保留首尾并用 `…` 标记省略的中间部分。工具未返回结果时，预览为 `null`。

`result_ref` 指向同一 attempt 的 LLM 轨迹中的完整结果。`source = "messages"` 时，`message_index` 和 `content_index` 是从 0 开始的消息和输出块索引。结果直接保存在字符串字段中时，`content_index` 为 `null`。无法在 `messages` 中唯一定位完整结果时，框架会在 `tool_results` 中补存原始结果，引用采用 `source = "tool_results"` 和 ACP 的 `tool_call_id`。工具未返回结果时，引用为 `null`。

经验提取器可以调用 `sf_framework.agents.trajectory.resolve_tool_result(acp_event, llm_record)` 取得结果对象。旧轨迹没有 `result_ref`，读取函数对这类事件返回 `None`。狼人杀终局观察的 `Public vote history` 包含每轮公开票型、票数和放逐对象。

失败和服务错误保留在结果与统计分母中，不会静默过滤。单局成功只说明该任务成功；不能据此推断完整基准成功率。

## LLM Wiki 工作区

`sf run` 支持可选的 `[learning]` 配置。`off` 运行独立任务基线。`frozen` 读取运行开始时的 Wiki 内容。`evolve` 模式下，同一组的任务并行执行并共用组初的 Wiki。整组评分后，维护者在一次会话中摄入该组的可用轨迹，框架把 Wiki 发布到共享工作区后再启动下一组。轨迹和 Wiki 存放在工作区，角色规则随框架代码发布。 [LLM Wiki 设计](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f)

`learning.mini_batch_size` 控制训练每组最多并行执行多少道题，以及每次摄入提交给维护者的轨迹数上限。默认值为 `1`，可用 `--mini-batch-size N` 覆盖。每次摄入完成后，下一组使用更新后的 Wiki。`learning.batch_size` 控制每多少道训练题对整个 Wiki 运行一次 Dreaming。例如 `mini_batch_size = 4`、`batch_size = 6` 时，先执行并摄入 4 道题，再执行并摄入 2 道题，然后运行 Dreaming。最后一批不足 `batch_size` 时也执行批末流程。`run.workers` 控制候选 Skill 验证、最终测试和基线评测的并发数。

设置 `[run] root` 或传入 `--run-root runs/<name>`，训练、最终测试和知识工作区会落在同一实验目录。训练用 `mode = "evolve"`，最终测试用 `mode = "frozen"`，两次执行指定同一个实验目录。

```text
runs/<name>/
├── train/                           # manifest、汇总、摄入和批次决策
│   └── learning/batches/<index>/
│       ├── ingestion/<group-index>/ # 本组输入、维护提案和发布结果
│       └── validation/              # 候选 Skill 的验证结果
├── test/                            # 最终冻结测试的结果和 episodes/
└── knowledge/                       # 两种运行共用的 LLM Wiki 工作区
    ├── raw/<attempt-id>/             # 训练轨迹与 result.json
    └── wiki/
        ├── index.md
        ├── keywords.md
        ├── archived-keywords.md
        ├── logs.md
        ├── experiences/<pattern>.md
        ├── evidences/<evidence>.md
        ├── skills/skill-history.md
        ├── skills/<skill-id>/SKILL.md
        └── .state.json
```

框架从包内 `src/sf_framework/schemas/` 加载规则。每组轨迹摄入使用 `maintainer/AGENTS.md`。Dreaming 与 Skill 提案各自开启会话，直接使用独立的 `dreaming/AGENTS.md`，共用 `[maintainer]` 的模型配置。执行 Agent 的工具由 `working_memory`、`experience` 和 `skills` 开关控制。`frozen` 只加载执行规则。运行清单记录规则指纹，修改规则后要用新的运行目录。

`wiki/.state.json` 是当前 Wiki 的结构化数据来源。它保存经验、标准主题词、Skill、证据引用、已导入尝试、维护历史和验证集的历史最高分。框架用它加载知识、对导入去重、判断 Skill 是否晋升，并据此生成 Markdown 页面。

对旧工作区首次运行 `evolve` 或执行历史导入时，框架从旧的 `current.json` 迁移当前知识和验证纪录，生成新的 `wiki/`。旧目录作为原始归档留存。选择工作区使用 `learning.root`，旧配置中的 `learning.snapshot` 需要移除。

在现有 benchmark 配置的副本中加入以下参数。将任务 ID 替换为该配置下的实际 ID，可用 `sf tasks` 查看。`task_ids` 用于获取经验，`validation_task_ids` 用于评估 Skill 候选，两组任务互斥。另选一组任务做最终冻结评测。旧配置中的 `regression_task_ids` 可以删掉，加载旧配置时框架会忽略该项。

```toml
[run]
root = "../runs/learning-pilot"
task_ids = ["<acquisition-task-1>", "<acquisition-task-2>"]
workers = 1

[learning]
mode = "evolve"
working_memory = true
experience = true
evidence = true
skills = true
mini_batch_size = 1
batch_size = 1
qmd_mode = "query"
validation_task_ids = ["<validation-task>"]
```

执行 Agent 用 `[agent]` 配置。可另外添加 `[maintainer]`，它支持与 `[agent]` 相同的后端、模型、认证和预算字段，按该角色的默认值补全省略的字段。省略整段时，框架用执行 Agent 的配置创建独立的维护会话。

维护会话根据 `new_raw_directories` 摄入轨迹。自动训练把一组中可摄入的目录按任务顺序交给同一次维护会话。历史导入把选中且可摄入的目录交给同一次维护会话。先用 `sf_raw_list` 和 `sf_raw_read` 读 ACP 调用轨迹，需要结果时用 `sf_raw_tool_result` 按 `tool_call_id` 从 LLM 轨迹还原该结果。用 `sf_wiki_list`、`sf_wiki_read` 查看 Wiki 草稿中的索引、日志、经验和证据。路径以共享工作区为基准，传入返回的 `next_offset` 可继续读取。

维护者用 `sf_submit` 的结构化参数提交证据和经验页面、完整索引和本轮日志摘要。框架校验 YAML frontmatter、证据来源及索引完整性后再写入 Wiki。Skill 提案使用 `sf_skill_submit`，按技能名称创建或精确修改一个 `SKILL.md`，并在 `purpose` 中说明提案依据。框架将提案依据与验证结果记入 `skills/skill-history.md`。参数和补丁格式随工具定义提供，`AGENTS.md` 说明维护流程和页面规范。

Dreaming 在批末审查整个 Wiki。经验整理和 Skill 提案都收到完整的活跃经验与 Skill ID，按需读取页面。经验整理处理未链接证据、合并重复模式和泛化适用范围。合并保留退役页和去向，存续页保留合并前的证据和反例。`decision.json` 的 `dreaming` 部分记录改动和整理前后的未链接证据。每次历史导入的目录列表构成一个批次。

`dreaming` 会话用 `sf_wiki_lint` 扫描草稿中的孤立证据、孤立经验和缺少有效支持链接的经验。发现问题时先修链接，随后再合并经验或修改已有经验的状态与范围。会话可用 `sf_raw_tool_result` 按需核对证据。`skill` 会话先读 `wiki/skills/skill-history.md`，再用 `sf_wiki_list` 和 `sf_wiki_read` 阅读 Wiki 页面，用 `sf_skill_submit` 提交候选。候选可以引用历史经验，其证据和工具需适用于当前配置的验证环境。验证结束后，框架把接受或驳回、候选改动、引用、依据、平均分和比较纪录回写到 Skill 历史。启用 Skill 自进化时，即使关闭执行 Agent 的经验检索，框架也会摄入并整理 Wiki 经验供提案使用。

```toml
[maintainer]
kind = "openai_chat"
model = "<your-maintenance-model>"
auth = "api_key"
api_key_env = "MAINTAINER_API_KEY"
```

启用经验检索时提供 qmd 可执行文件。可以用 `npm install -g @tobilu/qmd@2.8.3` 安装，或在 `[learning]` 中设置 `qmd_binary`。框架在首次查询时启动本地 `qmd mcp` 标准输入输出进程，后续 Worker 共用该进程执行 Query 模式的混合检索，需要相应的本地模型。每次运行使用独立的临时索引，只有可检索的活跃经验发生变化时，才在任务组之间增量更新索引和嵌入。运行结束后框架关闭进程并清理临时索引。超过 QMD MCP 上限的 10 行检索子查询时，通过 CLI 执行该次 Query。

`wiki/keywords.md` 只保留活跃经验引用的主题词。`wiki/archived-keywords.md` 保留退役页的原主题词和合并掉的主题词。两张表可以有相同的词，归档保留首次写入的说明。Dreaming 用 `sf_keyword_merge` 迁移活跃页上的同义词，用 `sf_experience_merge` 合并经验页，再通过 `sf_submit` 提交草稿。每个执行任务启动时，框架将同一 Wiki 修订的活跃词表放入上下文。执行者用 `vec:` 描述当前决策，有合适的主题词时再加一条 `lex:`。

执行 Agent 用 `sf_experience_search` 获取带 `path`、`applies_when`、`strategy`、`exceptions` 和 `required_tools` 的经验摘要。用 `sf_experience_read` 按 `entry_id` 读取完整 Wiki Markdown。启用证据访问并传入 `include_evidence: true` 时，结果还包含最近的支持证据页和反例页。

启用 Skills 时，框架按当前任务的作用域和可用工具筛出活跃的 Wiki Skills。Codex 后端在每次尝试的临时工作目录中注册这些 Skills，由 Codex 原生目录提供名称和描述。OpenAI Chat 后端在提示词中提供同一份目录。Agent 自主选择后，用 `sf_skill_read` 按目录中的名称读取当前 Wiki 版本的 `SKILL.md`。

```bash
# 训练和最终测试使用同一实验目录
sf run --config configs/learning-pilot.toml
# test 配置使用相同的 [run] root，设置 learning.mode = "frozen" 并选择测试任务
sf run --config configs/learning-pilot-test.toml
# 也可从已保存的历史运行提炼
sf learn --config configs/learning-pilot.toml --from-run runs/acquisition-only
# 也可以重复传入 --attempt-dir，每个值是该运行中一个尝试目录
sf learn --config configs/learning-pilot.toml --from-run runs/acquisition-only \
  --attempt-dir 'runs/acquisition-only/knowledge/raw/<attempt-a>' \
  --attempt-dir 'runs/acquisition-only/knowledge/raw/<attempt-b>'
```

- 训练尝试直接写入 `knowledge/raw/<attempt-id>/`。其中的 `result.json` 包含 run 指纹和 Raw 路径，`train/manifest.json` 记录 Raw 目录相对于训练目录的位置。旧运行可通过 `sf learn --from-run` 导入，轨迹文件按原字节归档，评分记录补充来源字段。经验页链接到证据页，证据页再链接到 Raw。缺失轨迹、评分器报错和传输失败的尝试仅归档，重复导入相同尝试只计一次证据。
- 在 `evolve` 或 `frozen` 中设置 `working_memory = true` 可为每次任务尝试启用独立的工作记忆。代理启动时用 `sf_memory_update` 记录任务的 `goal` 和当前 `subgoal`，切换子目标时提交新的 `subgoal`，需要回看时调用 `sf_memory_read`。工具调用记录在该次尝试的 `learning_events.jsonl`。
- 每组执行任务固定它开始时读到的 Wiki 内容。`wiki/logs.md` 按 UTC 记录维护历史。用 `--resume` 继续时，框架复用已评分任务、分组输入、维护提案和发布记录，并核对 Wiki 修订。
- 经验页和证据页用 `title` 概括主题。索引每行列出一条经验的标题、`active` 或 `retired` 状态、成功或失败类型、适用场景和策略。经验的触发信号和前置条件统一写入 `## Applies when`。
- 经验默认用 `scope = "source"`，匹配来源的 `task_kind`（通常是 benchmark）和已记录的 `execution_kind`。`scope = "portable"` 允许跨任务域和执行方式检索。两种范围都要求目标任务提供全部 `required_tools`，执行 Agent 再按 `Applies when` 判断能否使用。已有经验的范围在 Dreaming 阶段修改。一个混合工作流可按顺序运行各 benchmark 的配置，并让它们使用同一个 `learning.root`。不同实验条件使用各自的知识目录。
- 技能用 `experience_versions` 记录引用的经验和版本。创建或更新技能时，至少引用一条与验证范围兼容的活跃经验，且所列工具须由这类经验在验证范围内的证据支持。退役或其他范围的经验也可作为补充引用，用于追溯。
- 每个候选 Skill 在验证集上做冻结评测，全部任务有可用评分且算术平均分**严格高于历史最高平均分**时才写入 Wiki。首次使用一套验证配置时，用当时的基线建立纪录。以后只跑候选，追平或低于纪录的候选不发布。纪录按 benchmark、验证任务与评测条件区分，保存在 `wiki/.state.json`。旧版配对评测结果仍保留在各自运行目录。
- `runs/<name>/train/learning/batches/<index>/decision.json` 保存判定原因、候选逐题评分与平均分，以及判定前后的纪录。建立初始纪录时，也会保存基线逐题评分与平均分。
- 冻结评测用 `mode = "frozen"`、目标工作区的 `learning.root` 和新的运行目录。Wiki 读取、证据回查和技能可分别开关。各组保留相同的验证任务、执行器与预算。

经验用来帮助 Agent 识别当前情形、决定下一步或避开失败模式。Skill 将可以重复执行的步骤、验收和后备方案做成可调用的流程。衡量两者的贡献时，可在同一份 Wiki、相同测试任务和预算下分别跑四组冻结评测。

| 条件 | `learning.experience` | `learning.skills` |
| --- | --- | --- |
| 基线 | `false` | `false` |
| 仅经验 | `true` | `false` |
| 仅 Skill | `false` | `true` |
| 经验和 Skill | `true` | `true` |

比较「经验和 Skill」与「仅经验」可以看已有经验时 Skill 的增量，比较「经验和 Skill」与「仅 Skill」可以看已有 Skill 时检索经验的增量。

## 扩展任务和 agent

核心位于 `src/sf_framework/core.py`。A 类任务提供任务列表、环境构造方法和步数预算。环境实现 `Environment` 接口。

```python
from sf_framework.core import Observation, Transition

class MyEnvironment:
    def reset(self, task_id):
        # 用真实环境初始化指定任务；不要把答案放进观察。
        return Observation(text="...", goal="...", actions=["..."])

    def step(self, action):
        # 执行动作并用真实环境规则判定结果。
        return Transition(observation=..., reward=..., terminated=..., success=...)

    def close(self):
        ...

class MySuite:
    default_max_steps = 80

    def __init__(self, config):
        self.options = config.options

    def task_ids(self):
        return ["task-001", "task-002"]

    def make_environment(self):
        return MyEnvironment()

    def metadata(self):
        return {"name": "my-task", "version": "1", "score_range": [0, 1]}
```

将插件作为可导入模块安装，并在 TOML 中配置：

```toml
[task]
kind = "my_package.my_task:MySuite"
root = "/path/to/data"

[task.options]
difficulty = "hard"
```

任务元数据应包含数据版本/哈希，供断点续跑校验；分数不是 0–1 时设置真实 `score_range`，没有固定区间可省略。新 agent 实现 `run(session, output) -> AgentResult`，通过 `session.call()` 使用同一任务工具，然后设置 `agent.kind = "my_package.my_agent:MyAgent"`。agent 专属参数放入 `[agent.options]`。

这套边界使后续自进化策略可以替换 agent、读取历史训练轨迹、产生新的策略版本，同时保持任务定义、评分和冻结测试集不变。

## 验证与来源

最终真实验证结果、实际动作与原始文件链接见 [docs/verification.md](docs/verification.md)。

```bash
pytest -q
ruff check src tests
uv pip check --python "$(command -v python)"
```

测试覆盖预算、官方成功标志、禁止重置、任务划分、断点续跑、错误保留、原生 Codex 子进程协议，以及本地 HTTP 端点上的第三方模型工具循环。真实账号验证的结果在 `runs/verification/`；不同目录中保留了开发阶段的诊断尝试，正式结果应以各目录 manifest 和 result 为准。

参考官方代码和文档：

- [Codex App Server](https://developers.openai.com/codex/app-server)：原生 agent、动态工具、事件及使用量通知。动态工具目前属于实验接口，升级 CLI 后应重跑协议/真实任务验证。
- [Codex Authentication](https://developers.openai.com/codex/auth)：账号与 API 登录。
- [Codex Advanced Configuration](https://developers.openai.com/codex/config-advanced)：模型提供方、端点与按次配置。
- [ALFWorld 官方仓库](https://github.com/alfworld/alfworld)：文本游戏与任务筛选；数据使用官方 0.4.2 release 的编译游戏文件。
- [WebShop 官方环境与奖励](https://github.com/princeton-nlp/WebShop/tree/64fa2a5c15c7daa698b9ac93f5bb5437b634c9bd/web_agent_site)。
- [WebShop 官方测试脚本](https://github.com/princeton-nlp/WebShop/blob/64fa2a5c15c7daa698b9ac93f5bb5437b634c9bd/baseline_models/test.py)：500 个测试目标、100 步上限、分数换算。
