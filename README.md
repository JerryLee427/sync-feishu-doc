# feishu-sync · Codex 与飞书文档同步

这是基于[飞书官方 CLI（larksuite/cli）](https://github.com/larksuite/cli)二次开发的第三方 Codex Skill。官方 `lark-cli` 负责登录、授权和飞书 API 调用。本项目负责把 Codex Pages 或本地 Markdown 转成飞书文档，分批写入并回读核对，后续可提交局部修改或把审阅过的飞书改动带回源稿。无需浏览器插件。

## 让 AI Agent 从零安装

把下面这段话连同本仓库的 GitHub 链接发给能在本机执行命令的 Agent。

> 请按这个仓库 README 的安装指引为我安装 `feishu-sync`。先检查已有环境，保留同名技能和飞书配置。安装完整仓库，注册 Codex Skill，用合成 Markdown 做离线自检。配置飞书时由我完成网页授权，安装期间不要创建、读取或修改任何云文档。最后告诉我安装位置、自检结果、飞书登录状态和仍需完成的步骤。

以下步骤供 Agent 逐项执行，命令适用于 macOS / Linux 的 Bash 或 Zsh。任一步失败先查明原因，别在错误的目录继续执行。只需离线转换 Markdown 时，完成前三步即可。

### 1. 检查环境，获取完整仓库

检查 `git --version`、`uv --version`、`node --version` 和 `npm --version`。缺少工具时按系统选择 [Git](https://git-scm.com/downloads)、[uv](https://docs.astral.sh/uv/getting-started/installation/) 和 [Node.js LTS（含 npm）](https://nodejs.org/en/download) 的安装方式。例如已有 Homebrew 的 Mac 可用 `brew install git uv node`，只安装缺失项。Python 需要 3.11 或更高版本，可由 uv 管理。Node.js 用于安装飞书 CLI 和运行 JS 测试。

若已在本仓库内，直接进入根目录。否则把 `REPO_URL` 设为用户给出的本仓库 Git 克隆地址，执行下列命令。目录已存在时先核对来源，避免覆盖。**保留完整仓库**，技能会从自身的真实路径向上两级查找 `feishu_sync/`、`pyproject.toml` 和 `uv.lock`。

```bash
git clone "${REPO_URL:?请先设置本仓库的克隆地址}" "$HOME/sync-feishu-doc"
cd "$HOME/sync-feishu-doc"
```

### 2. 安装依赖，注册到 Codex

从仓库根目录运行。没有合适的 Python 时可先运行 `uv python install 3.13`。首次安装通常需要联网下载依赖。沙盒无法访问默认缓存时，可在各条 uv 命令中加 `--no-cache`，例如 `uv --no-cache sync --locked`。

```bash
uv sync --locked
uv run --locked --offline python -m feishu_sync --help
```

按 [Codex 的用户级技能目录约定](https://developers.openai.com/codex/skills/)建立符号链接。先检查 `~/.agents/skills/feishu-sync` 和已有的 `~/.codex/skills/feishu-sync`。若已有同名项，核对其真实路径，指向本仓库就复用，指向别处或链接已失效则保留原项并报告冲突。仅在两处都没有同名项时执行以下命令。

```bash
mkdir -p "$HOME/.agents/skills"
ln -s "$(pwd -P)/skills/feishu-sync" "$HOME/.agents/skills/feishu-sync"
test -r "$HOME/.agents/skills/feishu-sync/SKILL.md"
```

在 Codex 技能列表中检查 `$feishu-sync`。若未显示，重启 Codex 后再试。也可在当前会话直接引用[技能入口](skills/feishu-sync/SKILL.md)。

### 3. 离线自检

在仓库根目录用临时目录测试转换。这一步无需飞书登录，也不会启动浏览器。

```bash
SAMPLE_DIR="$(mktemp -d)"
printf '# 安装自检\n\n这是一段合成正文。\n' > "$SAMPLE_DIR/sample.md"
uv run --locked --offline python -m feishu_sync prepare "$SAMPLE_DIR/sample.md" --out "$SAMPLE_DIR/preview"
test -s "$SAMPLE_DIR/preview/manifest.json" && grep -F '合成正文' "$SAMPLE_DIR/preview/document.md"
```

最后一条命令应输出包含“合成正文”的一行。此时本地转换可用，飞书访问和 Pages 导出需分别确认。

### 4. 配置飞书并交给用户授权

先运行 `lark-cli --version`。若缺失，执行 `npm install --global @larksuite/cli` 后再检查版本。本项目已验证的版本为 `1.0.102`。用 `lark-cli auth status` 检查已有登录，必要时用 `lark-cli config show` 在本机核对配置。已有可用登录就复用，已有应用但未登录则跳过初始化。遇到配置读取错误时先排查，勿覆盖原配置。

仅在尚无应用且用户同意新建飞书应用时执行以下命令。保留命令进程，把 CLI 给出的验证链接交给用户在浏览器中完成配置，等命令成功后再继续。

```bash
lark-cli config init --new --brand feishu
```

需要登录或补充云文档权限时运行第一条命令，让用户在飞书页面确认权限。登录完成后用第二条命令联网验证登录态。

```bash
lark-cli auth login --domain docs
lark-cli auth status --verify
```

只报告登录是否有效及缺少的权限，不在对话或仓库中记录密钥、令牌或完整配置。若用户尚未授权，明确报告“本地安装完成，飞书待授权”。登录成功后仍需核对用户对目标文档的访问或编辑权限。评论和电子表格等额外权限按实际任务申请。

### 5. 按需启用 Pages 和交互图

Pages 导出依赖当前 Codex 会话的 Pages 读取和附件访问工具。若不可用，可先用本地 Markdown。只有在需要把交互图转成静态 PNG 时，才在仓库根目录运行 `uv run --locked playwright install --only-shell chromium`。截图使用独立的 Chromium Headless Shell 离线渲染。在 macOS Codex 沙盒内不要启动渲染，需在获授权的本机环境运行。启动失败后先排查，不要反复重试或切换到系统 Chrome。

## 直接让 Codex 同步或协编

同步时提供源 Pages 链接或 Markdown 路径，以及目标飞书 `/docx/` 链接。首次使用建议选择空白测试文档。

> 用 `$feishu-sync` 把这篇 Pages 导入指定的飞书文档。先预览并核对目标，再按我的授权写入。完成后告诉我哪些格式发生了变化。

> 用 `$feishu-sync` 看这份飞书文档的目录、版本和未解决评论，按章节列出需要核对的地方。

协编可查目录、指定版本和未解决评论，并按明确授权新建空白文档。也可读取工作簿指定范围的原始值、数字格式、公式和修订号，用来核对报告里的数字和口径。电子表格核对只读，云文档写入授权仅覆盖指定云文档。[飞书协编与审阅](skills/feishu-sync/references/review.md) · [电子表格核对](skills/feishu-sync/references/sheets.md)

## 命令行用法

在仓库根目录执行。`SOURCE` 可指向 Markdown 文件，也可替换为 Codex 导出的 `page.json`。Markdown 的图片路径相对于源文件。Pages 快照请与其 `assets/` 目录一并保留。若首次导出失败且没有 `page.json`，修复目录或导出工具后换一个新目录重试。

```bash
SOURCE=./report.md
FEISHU_DOC='https://<租户>.feishu.cn/docx/<文档ID>'
SYNC_WORK=.feishu-sync/report-sync

uv run --locked python -m feishu_sync prepare "$SOURCE" --out .feishu-sync/report-preview
uv run --locked python -m feishu_sync push "$SOURCE" --doc "$FEISHU_DOC" --work "$SYNC_WORK"
```

`prepare` 可独立离线运行，在新目录生成 `document.md`、`manifest.json` 和用到的图片。`push` 默认从飞书只读预览，并在私有工作目录保存目标版本和导入计划。核对文档标题、批次和格式警告后，给同一条命令加 `--apply` 执行。若源稿或目标版本自预览后发生变化，重新预览再执行。目标已有正文时，预览和执行都需加 `--append`，从文末追加并保留原文。飞书文档名由你在飞书中设置，源稿正文标题层级随正文导入。

请保留 `--work` 指定的私有目录。交互图 PNG 保存在其中的 `assets/`，提交和续传复用已审阅的文件。首推中断后，沿用原来源、目标和工作目录，去掉 `--apply` 先预览。若飞书版本和全文仍与写入前一致，且导入计划相同，核对恢复的预览后再提交。已完整落盘的批次可回读确认。部分落盘或出现其他偏差时，暂停写入并核对。

回读时，本地 Markdown 用最新文件，Pages 用重新导出的快照。沿用首推的目标和工作目录，将 `FRESH_SOURCE` 设为最新源稿路径。

```bash
uv run --locked python -m feishu_sync pull "$FRESH_SOURCE" --doc "$FEISHU_DOC" --work "$SYNC_WORK"
```

`pull` 生成 `changes.json` 供 Codex 审阅。已确认且源文件与保存状态均未变化的交互图无需再截图。仅飞书文档名变化时，`pull` 确认新名称并保留源标题。回填到 Pages 时，Codex 会重新核对原页的块 ID、内容和哈希。回填后再导出最新快照并运行 `pull`。工具确认相同改动已在两端对齐后，会更新本地同步基线。

### 向飞书提交增量修改

首推全部回读确认后，`update` 可原位修改同一份文档的纯文本正文标题、段落和普通表格单元格。先用最新源稿运行 `pull`，确认只有源稿有改动。然后沿用原目标和工作目录生成预览。

```bash
uv run --locked python -m feishu_sync update "$FRESH_SOURCE" --doc "$FEISHU_DOC" --work "$SYNC_WORK"
```

在私有工作目录的 `update.json` 核对位置、旧值和新值，获准后给同一条命令加 `--apply`。工具重检预览版本，通过官方飞书 CLI 调用 API 原位写入，回读确认后才更新基线。结果待确认时先 `pull`，飞书版本、全文和计划均未变化才可重新预览并提交。两端冲突、结构或图片变化、富文本修改都需人工审阅。[同步操作细节](skills/feishu-sync/references/sync.md)

### 按需开启前台定时同步

定时同步默认关闭。首次导入确认后，只有用户明确要求定期检查或同步，才在当前会话启动。开始前核对文档、方向和结束时间。

> 用 `$feishu-sync` 接下来一小时每五分钟把这个 Markdown 的局部改动同步到已绑定的飞书文档。现在先检查一轮，遇到冲突就停下告诉我。

本地 Markdown 沿用首推的工作目录，可用以下命令。默认模式 `check` 只检查差异，`--mode both` 按明确授权双向同步，`--once` 只跑一轮。

```bash
uv run --locked python -m feishu_sync watch "$SOURCE" --doc "$FEISHU_DOC" --work "$SYNC_WORK" \
  --mode push --interval 300 --duration 3600
```

自动推送可修改原有纯文本段落、小标题和可定位的纯文本表格单元格。双向模式还能回填简单纯文本段落、小标题或每张简单表格的一格。Markdown 可包含简单表头，Pages 自动回填表格时仅处理表体，并核对实时块 ID、原文和版本。

Pages 由有权限的 Codex 活动会话逐轮读取。任务全程在前台，到期停止开启新一轮。可在同一会话说「停止同步」，或在终端按 `Ctrl+C`。电脑睡眠可能延后检查。遇到冲突、图片或复杂结构变化、授权或校验失败时，工具会停止并报告。

写入回执不明确时先回读核对，明确后再决定是否重启。确认写入后，摘要显示最新已确认的飞书版本。正向写入的 `changes.json` 可能保留写入前的差异。[定时同步操作细节](skills/feishu-sync/references/watch.md)

## 验收与限制

导入完成后，在飞书检查正文顺序、标题层级、外链、可编辑表格和图片。交互图按可用的保存状态或默认状态生成静态 PNG，图中的选项仍在 Pages 里操作。依赖外部脚本的图可在源稿中改用静态图片。内部链接和公式等格式可能降级，以预览所列警告为准。

依赖安装后，可离线运行 `uv run --locked --offline python -m unittest discover -v` 和 `node --test tests/*.test.cjs`。测试使用合成数据和模拟飞书响应，默认跳过浏览器渲染。安装 Headless Shell 后，可用 `FEISHU_SYNC_RENDER_TESTS=1 uv run --locked --offline python -m unittest tests.test_assets -v` 单独启用渲染测试。将真实快照、同步记录和凭据留在本地，勿提交到仓库。
