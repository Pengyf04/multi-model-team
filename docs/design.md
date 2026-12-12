# multi-model-team 设计说明

本文说明 multi-model-team 的设计目标、架构和关键取舍。使用方法见 [README](../README.md)。

## 目标

一个独立的 skill（Claude Code 和 Codex 客户端都能用）：当前会话模型当总指挥，负责理解需求、拆解、派活、合并、验收；另有只读顾问（独立方案、文案与交互）、写代码（接口已定的成块代码）、审查（上线前把关）三个角色。这三个角色每次任务由用户决定是否启用、各用 Codex / Gemini / Claude 的哪个型号和参数；没启用的角色的活由总指挥承担。人只在提需求、组队和拍板时出现。

## 关键决定

| 事项 | 结论与理由 |
|---|---|
| 形态 | 独立 skill，只在用户手动调用（Claude Code 里 `/multi-model-team`，Codex 里 `$multi-model-team`）时运行，不写进全局 CLAUDE.md，避免影响日常会话。 |
| Gemini 接入 | 官方 Antigravity CLI `agy`，走个人订阅；单次调用关闭自动扣费（`useG1Credits: false`）。 |
| 只读保证 | 单次生效的 deny 规则（禁写文件、禁执行命令）+ 沙箱 + 调用前后目录指纹比对；可选 `--isolate` 在临时副本中运行。Codex 的只读沙箱全盘可读，隔离时改用只放行副本的权限配置（`default_permissions` + `permissions.<名字>.filesystem`），开工前用 `codex sandbox` 实测"能跑命令、读不到副本外、列不出原目录"，确认不了就不开工；隔离时不允许续接 Codex 会话（续接会恢复旧会话的工作目录，自检只测了新副本）。Gemini 的读文件工具不限路径，隔离时加 `read_file(<原目录>/**)` 的 deny 规则（agy 里 deny 优先于 allow，写不成白名单）。Claude 靠 `--restricted` 把文件工具限制在工作目录。三家都在 2026-12-06 实测过读不到原目录里被忽略的文件。 |
| 任务怎么传 | 三家都走标准输入（agy 用 `--input-format stream-json`），不放进进程参数：进程参数对同机其他账号可见，而审查时任务里带着整份改动。 |
| Codex 工作台 | 派活时自动建 git worktree（独立分支 `codex/<名字>`），Claude 先装依赖再派活，交回后由 Claude 读 diff、跑测试、合并。 |
| 审查 | 用 `codex exec`（只读沙箱）+ `--output-schema` 取结构化结果；不用 `codex exec review`，因为它不允许自定义要求与范围参数同时使用，且忽略 output schema。 |
| 记录目录 | `~/.multi-model-team/runs/<项目名>-<日期>-<任务>/`，不放项目里：避免只读顾问读到总指挥的草稿，也避免弄脏仓库。 |
| 角色与模型解耦 | 权限只由角色决定（ask 只读、work 只写工作台且不联网、review 只读加固定输出格式），`lib/multi_model_team/providers.py` 负责把"角色 + 模型 + 参数"翻译成三家 CLI 各自的调用，并把结果整理成同一种结构。模型变了、某家不可用了，换一个参数即可。 |
| 型号列表 | 每次实时取：`codex debug models`、`agy models`、终端版 Claude 的握手响应（即 `/model` 里那份）。都只查列表、不发对话。各取前 6；Gemini 同一系列的不同档位合成一项；agy 里的 Claude 型号不算。 |
| 非 Codex 的审查者 | Claude 只有读文件工具、Gemini 禁命令，都跑不了 `git diff`。改动由包装脚本取出附在要求里；超过上限、含 NUL 直接判失败，不允许"没看到改动就通过"。审查结果在本地再按 schema 逐字段校验一遍（必填字段、多余字段、类型），不合格一律算失败。 |
| 终端版 Claude 的隔离 | `--restricted --strict-mcp-config --permission-mode dontAsk`，工具按角色显式列出；写代码时开沙箱（`failIfUnavailable`）、禁联网、写权限按绝对路径放行、显式禁止 `.git`、`.claude`、`.codex`、`.agents` 和 `.gemini`；去掉 `ANTHROPIC_*` 等环境变量，用配置里指定的登录目录。 |
| 总指挥用 Codex 时 | 两边共用一份 SKILL.md，差异只写在 `references/codex.md`。Codex 沙箱里不能联网、不能嵌套沙箱，角色命令须经用户批准在沙箱外运行；命令检测到 `CODEX_SANDBOX` 就说明原因并停下。传给其他 CLI 的环境变量去掉全部 `CODEX_*`，只留 `CODEX_HOME` 和 `CODEX_CA_CERTIFICATE`；Codex 自己的登录凭据只传给 Codex。不替用户改 Codex 的权限设置，安装也要用 `--codex` 明确指定。 |
| 推送关卡的模型 | 固定用 `config/models.toml`，不跟随每次任务的组队：关卡是长期有效的保证，不应被某次任务的临时选择削弱。因此任务里的审查只有用了关卡那个模型、实际生效的档位不低于它（Gemini 的档位在型号末尾，拆开再比；关卡自己会用哪一档，和执行审查时用同一个函数算；配置没写档位时只认同样没指定的）、CLI 报告的实际模型也对得上，通过后才留"已审"标记供关卡复用；否则推送时关卡照常自己审。标记里记着是谁审的，关卡复用前按当前配置再判一次：配置后来调高了、或标记来自不记审查者的老版本，都重新审；这次推送要不要深审也按本次的基准和目标提交重新算（关键词后来增加了、或这次删掉了敏感文件而全量审查看不到它），标记是按普通档位留的就重新审。关卡自己审时如果实际模型对不上，也不放行。 |
| 关卡的备用审查者 | 关卡固定用 Claude / Gemini 时，含二进制或过大的改动它们看不了，同一次推送会一直失败。关卡调用审查时带 `--fallback-codex`：这种情况改用配置里 `fallback_model` 指定的 Codex，它的通过让这一次推送放行。只有当前审查者就是关卡那个固定审查者时才走这条路。备用审查者的通过不留“已审”标记：它算不算数取决于这次的改动范围，同一份代码换个范围推送时，固定审查者可能看得了，要重新判断。 |
| 沿用上次的组队 | 「上次的选择」是所有任务共用的一个文件。`team-config show` 给出指纹，`save --reuse-last` 必须带 `--expect-last <指纹>`：用户确认期间别的任务改了它，就拒绝保存，避免把用户没看过的阵容（以及随之而来的另一家模型服务）用到本次任务。任务中途换某个角色的模型（比如审查者看不了二进制改动，换成 Codex）用 `save --base-file <本次的 team.json>`，不经过共用文件。 |
| 角色命令取模型 | `--team-file team.json`，由命令自己读组队文件。不用 shell 拼接参数：拼接在角色没指派或文件损坏时会得到空串，命令就会悄悄改用默认模型。 |
| 关卡位置 | 本地 git pre-push 钩子；本地钩子可被 `--no-verify` 绕过，强制保证交给 CI 与分支保护。 |

## 架构

| 层 | 职责 | 实现 |
|---|---|---|
| 调度层 | 理解需求、拆解、按规则派活、合并、验收 | Claude Code 或 Codex 主会话 + `skill/multi-model-team/SKILL.md` |
| 组队层 | 列出可选模型，保存、读取、探测每个角色的选择 | `team-models`、`team-config` |
| 执行层 | 按角色安全地调用其他模型 | `role-ask`、`role-work`、`role-review`（旧名 `agy-ask`、`codex-worker`、`codex-review`）、`codex-worktree` |
| 关卡层 | 推送前把关、把纠错变成检查 | `review-gate`、`guard-check` |

```
bin/        命令入口（薄壳，调用 lib/）
lib/        multi_model_team/ 实现
prompts/    给各角色的固定要求
schemas/    review.schema.json（审查结果结构）
config/     models.toml：角色 → 模型 / 档位 / 超时 / CLI 路径
skill/      multi-model-team/：SKILL.md（分工、硬规则、流程）、references/codex.md（Codex 里的不同做法）、agents/openai.yaml（Codex 的显示与触发设置）
scripts/    install.sh
tests/      假 CLI（fake_codex / fake_agy / fake_claude）+ 单元测试
```

## 调度流程（状态机）

```
组队（选角色 → 质询与二次确认 → 定模型和参数 → 保存并探测）
       → 理解分级 → 方案设计（总指挥 + 只读顾问各自独立）→ 合并 → 🔴卡点A（人确认方案）
       → 🔴卡点A2（人确认各角色的分工）
       → 派活执行（写代码角色的工作台 / 总指挥自己 / 只读顾问提文案意见）
       → 总指挥读 diff、跑测试 → 审查角色审查（最多两轮）→ 🔴卡点B（人确认交付）
```

组队结果存在记录目录的 `team.json`，同时记为"上次的选择"（`~/.multi-model-team/last-team.json`）。之后每次调用角色命令都加 `--team-file`，不手写型号。

所有状态落在记录目录的文件里（`team.json`、`task.md`、`plan.md`、`state.md`、`dispatch/`、`review-N/` 等），用结构化结果（`result.json`、退出码）决定走向。

### 派活规则

- 几十行以内的改动、修审查问题、要和页面来回对接口的，总指挥自己做：派一次活的沟通成本可能比活本身还大。
- 接口已定死、和页面无关的独立模块交给写代码角色；总指挥定接口和验收标准。
- 大方案让只读顾问独立出一份：只给用户原话和必要背景，不给总指挥的草稿和倾向。
- 界面文案和交互由总指挥先做一版，再请只读顾问提意见，总指挥核实后采纳。
- 任何模型的汇报都"不算数"：以实际执行的命令及退出码、diff、总指挥自己跑的测试为准。
- 没启用的角色不派活：对应的工作由总指挥自己做，并在汇报里说明。

## 审查规则

- 挡上线的问题必须写出触发路径，否则自动降为建议。
- 改动文件路径命中钱、权限、对外消息等关键词时自动用深审档位。
- 最多两轮；第二轮仍有挡上线问题时交给人决定（退出码 4）。
- 审查通过会在 `.git/multi-model-team/review-pass/` 留下"已审"标记，记录被审代码的 tree 和审查起点；推送时，全量审查的标记总是有效，差异审查的标记只在审查起点和推送起点是同一个提交时有效；审查期间代码有变化就不留标记，同一份代码之后被判为挡上线，标记随即作废。关卡始终以 git 实际要推送的提交为准，检查过程中检出或工作区变了就拦住推送；日志和状态里的远端地址会去掉令牌。

## 推送前关卡

`git push` 时依次运行：项目自检 → 守卫检查 → Codex 审查，前一道不过就不跑后面。

- 只有挡上线问题才拦推送；建议项只打印。
- 有未提交改动时拒绝推送，保证检查的就是要推的代码。
- 审查跑不起来（CLI 故障、超时）时拦住推送，提示人工放行：`MULTI_MODEL_TEAM_ALLOW_PUSH="原因" git push`，原因写入日志。
- 项目已设置 `core.hooksPath`（如 husky）时不安装，提示手动接入。

## 纠错变检查

用户纠正一次、审查挡回一条，就在修它的同一次改动里拦住这一类错误，优先级：

1. 能机械判断的，写成测试或守卫规则（报错里写清楚怎么改）；
2. 能改结构让错误写法写不出来的，改结构；
3. 都做不到，才写进项目文档的文字规则，并写明原因。

守卫规则写在 `.multi-model-team/project.toml` 的 `[[guards]]`；已有违规记成欠账（`guard-baseline.json`），欠账只许减少，新增违规一律报错。欠账按正则的实际匹配次数计（同一行多一处违规也算新增）；旧版按行计的欠账文件按原口径兼容，`--update-baseline` 时换算。`--update-baseline` 只能登记新规则的欠账或下调已有欠账，不能调高。

## 测试

- `tests/` 用假的 `codex` / `agy` / `claude` CLI 覆盖参数、权限、超时、结果判定、工作台、守卫欠账、钩子安装和推送到本地模拟远程仓库的各种情形，不调用真模型。
- CI：Ubuntu / macOS × Python 3.11–3.14 跑全部用例；ruff 检查与格式；覆盖率门槛；shellcheck 检查安装脚本。
- 真模型验证在开发阶段手工进行（冒烟、真实小任务演练、本地模拟远程推送），不进 CI。

## 风险

- 各家 CLI 迭代很快，调用细节集中在 `lib/` 与 `config/models.toml`，便于跟着改。
- 跨模型调用消耗各家额度，派活门槛要守住，小活不派。

## 以后可能做

- [herdr](https://github.com/herdrdev/herdr)：需要同时盯多个 agent、远程看进度时，用作运行时。
- [T3 Code](https://github.com/pingdotgg/t3code)：需要图形界面、手机审批时再试。
