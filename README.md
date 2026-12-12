# multi-model-team

[![CI](https://github.com/Pengyf04/multi-model-team/actions/workflows/ci.yml/badge.svg)](https://github.com/Pengyf04/multi-model-team/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

让 Claude、Gemini、Codex 在同一个开发任务里分工协作的 skill（Claude Code 和 Codex 客户端都能用）和配套命令行工具。

四个角色，其中三个每次任务都可以选要不要启用、用哪个模型：

| 角色 | 做什么 | 权限 | 默认模型 |
|---|---|---|---|
| **总指挥** | 理解需求、拆解、派活、合并、验收、用人话汇报，以及没启用的角色的活 | 主会话的权限 | 当前会话的模型，Claude Code 或 Codex（固定） |
| **只读顾问** | 独立出一份方案、给界面文案和交互提意见 | 只读 | Gemini `gemini-4-neon`（high） |
| **写代码** | 在独立的 git 工作台里写接口已定的成块代码 | 只能写工作台，不能联网 | Codex `gpt-6.3-astra`（xhigh，快速） |
| **审查** | 上线前做结构化代码审查 | 只读 | Codex `gpt-6.2-sol`（high，快速） |

后三个角色都可以换成 Codex、Gemini（官方 Antigravity CLI `agy`）、Claude（终端版 `claude`）里的任意型号，并分别选推理档位（effort）；Codex 还能选速度档（标准 / 快速 / 超快）。型号列表每次实时从各家 CLI 取，新模型上线后自动出现在可选项里。**权限只由角色决定，和选哪个模型无关。**

人只在几处出现：提需求、组队、拍板。

## 前提条件

| 依赖 | 说明 |
|---|---|
| macOS 或 Linux | Windows 未测试 |
| Python 3.11+ | 只用标准库，无需安装第三方包 |
| git | 工作台、审查、推送前关卡都基于 git |
| [Claude Code](https://claude.com/claude-code) 或 Codex 客户端 | 当总指挥，运行 multi-model-team skill；两个都装也可以 |
| [Codex CLI](https://github.com/openai/codex) | 已登录（`codex login`）。默认的写代码、审查角色和推送前关卡用它 |
| Antigravity CLI `agy` | 已登录 Google 账号。默认的只读顾问用它 |
| 终端版 Claude（`claude`） | 可选。想让某个角色用 Claude 时才需要，已登录即可 |

三家 CLI 不必都装：缺哪一家，组队时那一类模型就显示为不可用，其余照常。只用推送前关卡和守卫（`review-gate`、`guard-check`）时，只需要 Codex。

## 安装

```bash
git clone https://github.com/Pengyf04/multi-model-team.git
cd multi-model-team
scripts/install.sh
```

`install.sh` 会：

- 把全部命令软链到 `~/.local/bin`（请确保它在 `PATH` 里）；
- 把 skill 软链到 `~/.claude/skills/multi-model-team`，可用 `--skills-dir <目录>` 追加其他 skills 目录；
- 加 `--codex` 时，同时软链到 Codex 的 skills 目录（`~/.codex/skills`，设置了 `CODEX_HOME` 就用它下面的 `skills`）；不加就不动 Codex；
- 检查 Python、`codex`、`agy`、`claude` 是否可用。

可重复运行；目标位置已有别人的文件时会停下，不会覆盖。

各角色的默认模型、推理档位、速度档、超时、CLI 路径都在 [`config/models.toml`](config/models.toml) 里改；这份配置也是推送前关卡用的固定配置，不跟随每次任务的选择。终端版 Claude 用哪个登录目录在 `[claude] config_dir` 里设。`codex` / `agy` / `claude` 的配置路径不存在时，会自动回退到 `PATH` 里找同名命令。也可以用环境变量 `MULTI_MODEL_TEAM_CONFIG` 指向另一份配置。

## 用法

在 Claude Code 里输入：

```
/multi-model-team 给订单服务加优惠券功能，金额按分计算
```

在 Codex 客户端里（先用 `scripts/install.sh --codex` 安装，再新开对话）输入：

```
$multi-model-team 给订单服务加优惠券功能，金额按分计算
```

两边流程相同，Codex 里有几处不同：

- **会弹窗请你批准**：Codex 的沙箱不能联网，也启动不了其他模型，所以调用各角色的命令要在沙箱外运行。请逐次批准，不要选"以后不再询问"：命令启动哪个程序由配置和脚本决定，它们被改过后，长期批准会让改过的内容不经确认就运行。不需要把整个会话切到"完全访问"。忘了申请时，命令会直接说明原因并停下。
- **用编号提问**：没有选项按钮时，回复编号或一句话即可。
- **建议把审查换成 Claude**：总指挥和写代码都是 Codex 时，换一家审查更容易发现问题。

skill 只在手动输入时运行，不会被自动触发。流程：

0. **组队**：先问启用哪些角色（默认全部启用，总指挥不可取消）。阵容和任务不匹配时总指挥会直说并请你二次确认，确认后照你的来，没启用的角色的活由总指挥承担。然后定模型和参数：可以「全部用默认」「沿用上次」，或逐个角色选类别、型号、档位、速度档。选完会实际调用一次确认都调得通。
1. **理解与分级**：小活总指挥自己做，不派。
2. **方案设计**：总指挥出一份；只读顾问只拿到用户原话和必要背景，独立出一份；总指挥合并，写明采纳与不采纳的理由。
3. 🔴 **卡点 A**：用户确认方案。
4. 🔴 **卡点 A2**：总指挥按阵容把工作拆给各角色，列表给用户确认。
5. **派活执行**：接口定死、和页面无关的模块交给写代码角色，在独立工作台里做；前端、胶水代码总指挥自己做；界面文案请只读顾问提意见。
6. **收货合并**：总指挥读 diff、自己跑测试，不信任何模型的口头汇报。
7. **审查**：审查角色审查，最多两轮；挡上线的问题必须写出触发路径。
8. 🔴 **卡点 B**：用户确认后再提交、推送。

想单独看当前有哪些模型可选，在终端运行 `team-models`；看上次的组队运行 `team-config show`。

每个任务的过程记录放在 `~/.multi-model-team/runs/<项目名>-<日期>-<任务>/`（位置可用配置里的 `runs_root` 改），不放进项目仓库。

## 命令

任务内容建议写进文件，再用 `-` 从标准输入传入。每个命令都输出结果摘要，记录目录里有 `result.json`；加 `--json` 只输出 JSON。

三个角色命令都接受 `--provider codex|gemini|claude --model 型号 [--effort 档位] [--speed standard|fast|ultrafast]`，不给就用配置里的默认；换类别时必须同时给 `--model`，速度档只有 Codex 支持。也可以用 `--team-file team.json` 直接取 `team-config` 保存的选择；该角色没指派或文件读不了时命令拒绝运行，不会退回默认模型。`agy-ask`、`codex-worker`、`codex-review` 是它们的旧名字，用法相同，继续可用。

| 命令 | 作用 |
|---|---|
| `team-models [--provider 类别] [--top N]` | 实时列出三类模型当前排在前面的型号（默认各 6 个），以及每个型号可选的档位和速度档。只查列表，不消耗额度。 |
| `team-config defaults\|save\|show\|args <角色>\|probe` | 保存、读取每个角色的选择。`save --ask/--work/--review <default\|none\|类别:型号[:档位[:速度档]]>`，加 `--reuse-last --expect-last <指纹>` 以上次的选择为底（指纹由 `show` 给出，上次的选择在确认后变了就拒绝保存），加 `--base-file <team.json>` 以某份已保存的组队为底只换写明的角色；`args` 输出该角色对应的命令参数；`probe` 用选定的模型各发一句话确认调得通（消耗极少量额度，会在各家留下一条会话记录）。 |
| `role-ask [--role plan\|copywriting\|ask] [--isolate] [--resume ID] <目录> -` | 只读顾问。禁止写入；调用前后比对目录指纹，被改动则退出码 3。`--isolate` 在临时副本里运行，并禁止顾问读原目录：Codex 只放行副本的读取权限（开工前自检，确认不了就拒绝开工），Gemini 加一条禁读原目录的规则，Claude 的文件工具只能碰工作目录。 |
| `codex-worktree create\|list\|remove <仓库> <名字>` | 给写代码角色建独立工作台：`<仓库名>.worktrees/<名字>`，分支 `codex/<名字>`。删除时若有未提交改动或被忽略的本地文件（依赖、缓存除外）会拒绝，确认不要再加 `--force`。 |
| `role-work [--resume ID] [--allow-dirty] <工作台> -` | 写代码：只能写该工作台、不能联网。交回改动文件、**实际执行过的命令及退出码**（Gemini 不提供命令清单，会明确警告）、diff，以及标注"未经核实"的模型汇报。 |
| `role-review [--uncommitted\|--base 分支\|--commit SHA\|--all] [--round N --previous 上轮result.json] [--deep] <仓库>` | 只读、结构化的代码审查。退出码：0 可上线；5 有挡上线问题；4 超过轮数交人决定；1 失败；124 超时。改动路径涉及钱、权限、对外消息时自动用深审档位（仅当审查用的是配置里那一类模型）。只有用配置里的模型、实际生效的档位不低于配置、CLI 报告的实际模型也对得上时，通过后才留下"已审"标记供推送关卡复用。Claude、Gemini 不能自己运行 git，改动由命令附在要求里，超过上限（Claude 约 400KB、Gemini 约 100KB）或含 NUL 字节的文件会直接失败并建议改用 Codex；推送关卡调用时带 `--fallback-codex`，这种情况自动改用配置里 `fallback_model` 指定的 Codex。 |
| `review-gate install\|uninstall\|status\|reset <仓库>` | 给仓库装推送前关卡（git pre-push 钩子）。 |
| `guard-check [<仓库>] [--update-baseline]` | 执行项目里的守卫规则。 |

## 推送前关卡与守卫

`review-gate install <仓库>` 后，每次 `git push` 依次检查，前一道不过就不跑后面：

1. **项目自检**：`.multi-model-team/project.toml` 里 `[checks] commands` 列出的命令（类型检查、单元测试等）。
2. **守卫检查**：`guard-check`。
3. **Codex 审查**：审这次要推送的提交范围。

- 只有挡上线问题才拦推送，建议项只打印。
- 同一份代码已审查通过、且审查范围覆盖本次推送时，不重复审。
- 有未提交改动时拒绝推送，保证检查的就是要推的代码。
- 审查者固定用 `config/models.toml` 的 `[codex_review]`。把它换成 Claude 或 Gemini 时，遇到含二进制内容或过大的改动（这两类模型看不了），关卡自动改用 `fallback_model` 指定的 Codex 审查（它的通过只对这一次推送算数，不留“已审”标记）；CLI 报告实际跑的模型和配置不一致时，这次通过不算数。
- 第二轮仍被挡、或审查本身跑不起来时，交给人决定：`MULTI_MODEL_TEAM_ALLOW_PUSH="原因" git push`，原因会记进日志。
- 状态（轮数、已审标记、放行日志）放在 `.git/multi-model-team/`，不进仓库。

**守卫规则**把"被纠正过一次的错误"变成机械检查，写在 `project.toml`：

```toml
[checks]
commands = ["python3 -m unittest discover tests"]
timeout = "10m"

[[guards]]
name = "money-no-float"
pattern = '\bparseFloat\('
files = ["src/**/*.ts"]
exclude = ["src/legacy/**"]
message = "金额一律用整数分，改用 toCents()"
```

已有违规可以记成欠账（`.multi-model-team/guard-baseline.json`），欠账只许减少；新增违规一律报错。

## 安全说明

- **权限跟角色走**。只读顾问和审查：Codex 用只读沙箱；Gemini 用 deny 规则禁止写文件和执行命令并开沙箱；Claude 只给读文件、搜索工具。只读顾问调用前后还会比对目录指纹，需要更保险时加 `--isolate`：顾问在副本里运行，并被禁止读原目录（副本里没有被 git 忽略的文件，如 `.env`）。隔离只针对原目录；Gemini 仍可能读到这台机器上的其他路径。
- **任务内容不进进程参数**：任务、待审改动一律经标准输入传给三家 CLI，同一台机器上的其他账号从进程列表里看不到。
- **隔离副本怎么保证**：Codex 的只读沙箱默认全盘可读，`--isolate` 时改用只放行副本的读取权限，并在开工前实测一次（不调用模型）；Gemini 的读文件工具不限路径，`--isolate` 时加一条禁读原目录的规则。Codex 不能同时用 `--isolate` 和 `--resume`：续接会恢复旧会话的工作目录，隔离保证不了，命令会直接拒绝，需要追问时请重新发起。
- **速度档不影响审查资格**：速度档只是服务优先级，推送关卡判断一次审查算不算数时只看模型和档位。
- **写代码受限**：只能写工作台，不能联网，不能改 `.git` 和各家工具的设置目录 `.claude`、`.codex`、`.agents`、`.gemini`（任意层级；收尾时再查一遍改动，碰了就判失败）。Codex 用 `workspace-write` 沙箱；Claude 用沙箱加按路径放行的写权限，沙箱起不来就报错而不是裸跑；Gemini 用按路径放行的写规则加沙箱。默认要求工作台干净，便于区分模型的改动。各家沙箱都允许写系统临时目录。
- **终端版 Claude 被隔离调用**：不读用户和项目的设置文件、不加载 MCP 服务，目标项目里的 `.claude/settings.json` 放宽不了它的权限；会话里的 `ANTHROPIC_*`、`CODEX_*` 等环境变量不会带过去。
- **Gemini 写代码的已知局限**：它被权限规则拦住时会悄悄中止却仍报告成功，也不提供执行过的命令清单。`role-work` 会对"没有留下任何改动"和"命令无法核对"给出警告，验收测试必须由总指挥亲自跑。
- **工作目录路径里有 `( ) [ ] { } * ? ! ,` 时**，Claude 和 Gemini 的写代码角色会拒绝开工：这些字符会让按路径放行的规则失效。
- **不信汇报**：所有模型的汇报都只作参考，以实际执行的命令、退出码、diff 和 Claude 自己跑的测试为准。
- **本地钩子可被绕过**：`git push --no-verify` 能跳过 pre-push 钩子；需要强制保证时请配合 CI 和分支保护。
- 调用各家 CLI 会消耗你自己的订阅额度；Codex 的快速、超快档更快但更耗用量。调用 Gemini 时会关闭自动扣除 AI Credits（`useG1Credits: false`）。

## 开发与测试

```bash
scripts/check.sh                            # 一次跑完下面全部检查（与 CI 一致）
python3 -m unittest discover tests          # 全部用例（假 CLI，不调用真模型）
ruff check . && ruff format --check .       # 代码规范
coverage run -m unittest discover tests && coverage combine && coverage report   # 覆盖率，低于 80% 失败
shellcheck scripts/*.sh
```

CI（GitHub Actions）在 Ubuntu 和 macOS × Python 3.11–3.14 上跑全部测试，另跑 ruff、覆盖率门槛和 shellcheck。设计说明见 [docs/design.md](docs/design.md)。

## 致谢

分工思路受数字生命卡兹克的公众号文章《我是如何让 Claude、GPT 和 Gemini 完美协同的》启发。

## 许可证

[MIT](LICENSE)
