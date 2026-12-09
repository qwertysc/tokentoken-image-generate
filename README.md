# TokenToken 生图

通过 TokenToken 的同步 Images API 生成或编辑图片，支持 Codex、DeepSeek Harness（dsh）和 Claude Code。生成的图片保存在当前会话的工作目录，Home 下只保存配置。

- 项目仓库与最新版本：[qwertysc/tokentoken-image-generate](https://github.com/qwertysc/tokentoken-image-generate)
- 默认 Base URL：`https://edge.1token-store.com`
- 默认模型：`gpt-image-2.6`
- Python 3.9+，仅使用标准库，无需 pip 依赖
- Codex 和支持的 DeepSeek Harness 桌面端可直接使用自带运行时；其他宿主检测已有 Python

## 普通用户使用流程

把技能文件夹提供给当前 Agent，然后说：

> 帮我安装这个技能。

Agent 会选择自己的技能目录并检查运行环境。已配置过的密钥可以继续使用；同一系统用户下的这些 Agent 默认共享本技能的配置文件。

首次配置只需：

1. 按 [TokenToken 使用文档](https://doc.1token-store.com/guide/token-token) 中的「创建密钥」步骤申请 API Key。
2. 复制完整密钥，直接粘贴到当前对话框发送。Agent 会帮你完成配置。

如果你想自己输入密钥，也可以请 Agent 给你 PowerShell 配置命令（macOS 或 Linux 使用终端）。按提示输入密钥后，回到对话回复“已配置”即可。

如果你已经提出生图或改图要求，Agent 会保留原请求，等你完成配置。检查通过后，它会直接用 TokenToken 完成那次请求，无需重发提示词或参考图。只有你明确选择其他工具时，Agent 才会切换。

Agent 会自动保存配置并执行本地检查，不会在回复中复述密钥，也不会为了检查而生成测试图片。首次保存或修改 Home 配置时，宿主可能要求一次文件写入授权；日常生图只读取配置，产物直接写入当前会话目录。

配置完成后，直接提出需求：

> 生成一张雨后的上海街道，电影感摄影，横版。

> 用这张参考图，把背景改成雪山，保持人物和构图不变。

> 使用 gpt-image-2.6-flare 生成一张海边日落。

图片编辑通过宿主正常的审批流程提交。如果审批因为上传照片到 TokenToken 而拒绝，Agent 会说明原因并询问是否同意上传这张照片；同意后重试原定编辑，未同意时停止。生成成功后直接展示和交付图片，除非用户要求分析或后续编辑需要，否则不额外调用图片理解模型。

## 文件保存位置

```text
~/tokentoken-image-generate/
└── config.json                    # API Key、接口地址、用户配置

<当前会话工作目录>/tokentoken-image-generate/
└── outputs/                       # 生成或编辑后的图片
```

下载图片采用原子写入，临时文件位于 `outputs/` 中并在完成后清理；不会借此向 Home 写入运行文件。只有显式执行 `configure` 才写配置。`doctor` 只读取配置并报告路径，不创建目录、不试写，也不调用 API；生图提交前才检查运行目录是否可写。

Agent 会从当前会话上下文取得工作目录，并明确传入运行目录，防止执行脚本前切换目录导致文件落错位置。多个聊天如果使用同一个工作目录，就共享其产物目录。

如果宿主要求中间文件放在 `work/`，运行目录改为 `<当前会话>/work/tokentoken-image-generate/`；宿主要求交付文件放在独立 `outputs/` 时，完成后复制到该目录交付。Python 调用统一使用 `-B`，包括诊断脚本，避免在技能安装目录产生 `__pycache__`。

运行目录不能位于配置目录或技能代码目录内。如果当前项目就是本技能的源码，使用会话工作区内另一个产物位置。配置路径和运行路径都在脚本返回值中明确显示。

## 模型选择

可用模型列表：

| 模型 | 默认行为 |
|---|---|
| `gpt-image-2.6` | 默认模型 |
| `gpt-image-2.6-flare` | 按用户指定使用 |
| `gpt-image-2.6-sunburst` | 按用户指定使用 |
| `gpt-image-2.5` | 按用户指定使用 |
| `gpt-image-2.5-flare` | 按用户指定使用 |
| `gpt-image-2.5-sunburst` | 按用户指定使用 |
| `gpt-image-2` | 按用户指定使用，也可在失败后选择尝试 |

模型优先级是：**本次请求的 `--model` → 配置中固定的模型 → 内置默认 `gpt-image-2.6`**。模型后缀不代表本技能对速度、质量或价格作出承诺。

新配置默认跟随内置模型，不会自动把默认模型固定写入 `config.json`。旧配置中已有的 `model` 会保留，包括旧版自动保存的 `gpt-image-2.5`，因为无法判断其是否为用户主动选择。

如果希望旧配置也跟随当前默认模型，可以直接对 Agent 说：

> 把这个技能的模型设置改为跟随默认模型，保留现有密钥和其他配置。

`--model` 仍接受列表之外、服务商支持的模型 ID。发生错误时会返回原始原因；脚本不会自动换模型重新提交付费请求。如果多图请求只保存了一部分，Agent 会交付已保存的图片并说明原因。

## 安装与运行环境

需要更新技能时，可以把下面这句话发给当前 Agent：

> 请从 [qwertysc/tokentoken-image-generate 仓库](https://github.com/qwertysc/tokentoken-image-generate) 获取最新版本，更新我当前已安装的 tokentoken-image-generate 技能，保留现有 API Key、接口地址、模型设置和已有图片。

Agent 会获取最新技能文件并在原安装目录更新。更新后刷新宿主的技能列表；未显示新版本时再重启。已配置过的密钥无需重新提供。

安装说明和宿主差异见 [references/agent-hosts.md](references/agent-hosts.md)。普通用户无需阅读下面的命令；由 Agent 执行即可。

| 宿主 | 用户级目录 | 项目级目录 |
|---|---|---|
| Codex | 新安装优先 `~/.agents/skills/`；已有 `~/.codex/skills/` 安装原位更新 | `<项目>/.agents/skills/` |
| DeepSeek Harness | `~/.dsh/skills/`；也支持共享的 `~/.agents/skills/` | `<项目>/.dsh/skills/` |
| Claude Code 本地会话 | `~/.claude/skills/` | `<项目>/.claude/skills/` |

共用标准 `SKILL.md` 和 Python 脚本。`agents/openai.yaml` 是 Codex 的可选界面元数据，运行核心不依赖它。Claude Code 的本地 Code 会话与 Cowork、云端会话有不同的安装及文件环境，不能用本机安装路径替代云端安装。

安装器的调用方式如下，`RUNTIME_PYTHON` 表示已确认可用的解释器，脚本使用绝对路径：

```text
RUNTIME_PYTHON -B <技能目录>/scripts/install_skill.py --agent codex
RUNTIME_PYTHON -B <技能目录>/scripts/install_skill.py --agent dsh
RUNTIME_PYTHON -B <技能目录>/scripts/install_skill.py --agent claude
RUNTIME_PYTHON -B <技能目录>/scripts/install_skill.py --agent claude --scope project --project-dir <项目根目录>
RUNTIME_PYTHON -B <技能目录>/scripts/install_skill.py --agent generic --skills-root <宿主支持的技能父目录>
```

更新已有安装加 `--force`。`--skills-root` 优先于自动选择的目录。安装器会识别现有 Codex/dsh 安装；发现多个同名安装时要求明确目标，避免更新错位置。保留已有的无关文件，不复制仓库元数据、测试或用户密钥。安装后刷新宿主技能列表；未显示时再重启。

## 开发者命令与路径优先级

所有命令使用同一个已确认的 Python 3.9+。路径含中文或空格时，按当前 shell 规则引用整个参数。配置和运行目录独立解析：

| 用途 | 从高到低的优先级 |
|---|---|
| 配置 | `--config-dir` → `TOKENTOKEN_IMAGE_CONFIG_DIR` → 旧 `TOKENTOKEN_IMAGE_HOME` → `~/tokentoken-image-generate` |
| 图片 | `--data-dir` → `TOKENTOKEN_IMAGE_DATA_DIR` → 当前工作目录下的 `tokentoken-image-generate` |

`--data-dir` 是完整产物目录，不会在指定路径后再自动添加目录名。Agent 应显式传入当前会话下的绝对路径。配置根目录以执行环境的当前用户 Home 为准；远程、WSL、容器需要使用各自环境的路径。

内部命令（前面加解释器、`-B` 和主脚本绝对路径）：

```text
configure --from-stdin --json
configure --keep-key --use-default-model --json
configure --keep-key --model gpt-image-2.6-flare --json
doctor --data-dir <绝对产物目录> --json
generate --prompt <描述> --data-dir <绝对产物目录> --json
edit --image <参考图片> --prompt <修改要求> --data-dir <绝对产物目录> --json
```

`configure --from-stdin` 通过非 TTY 标准输入接收一行密钥。`--keep-key` 使用已经保存的密钥更新其他配置。保留对既有 `TOKENTOKEN_IMAGE_API_KEY` 和手动 `--from-env` 的兼容支持，但 Agent 的对话配置流程采用标准输入，不把新密钥写进命令或环境变量。

## 图片请求

`generate` 和 `edit` 一次提交，直接等待图片。默认请求超时为 600 秒，由配置项 `sync_timeout_seconds` 控制。返回 Base64 时直接解码保存；返回链接时只对图片下载做有限重试。连接超时后结果可能未确认，此时可先核对服务商使用记录，避免重复扣费。

成功结果的 `outputs` 包含本地图片绝对路径。批量返回的图片逐张保存，后续图片失败时也会返回之前已保存的路径。接口字段和下载策略见 [同步接口说明](references/api-contract.md)。

如需复用其他安装的密钥和模型，可通过 `--config-dir` 或 `TOKENTOKEN_IMAGE_CONFIG_DIR` 指向已有 `config.json` 所在的目录。

## 没有可用 Python 时

先检查宿主提供的运行时，再检查系统已有 Python 3.9+。Codex / DeepSeek Harness 的工具不可用时也可以使用已有系统 Python；不能要求其他 Agent 调用不存在的 Codex 工具。

确实没有兼容解释器时，由 Agent 根据操作系统引导一次性配置：Windows/macOS 可使用 [Python 官方下载](https://www.python.org/downloads/)；Linux 可使用系统软件源安装 Python 3。不要执行来源不明的一键脚本。本技能不需要 `requests` 或任何 pip 包。

## 验证

在仓库根目录使用选定解释器执行：

```text
RUNTIME_PYTHON -B -m unittest discover -s tests -v
```

测试使用临时目录、测试密钥和本地模拟 API，覆盖同步生成、参考图编辑、批量结果、下载、请求失败、配置兼容和各宿主安装。
