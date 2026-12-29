# 导入与增量同步

从实际的 `skills/feishu-sync/` 目录向上两级定位仓库根目录。需要时执行 `uv sync --locked`。飞书使用已登录的官方 `lark-cli` 用户身份，目标为已核实的 HTTPS `/docx/` 链接。若写入已经获授权，核对范围和预览后即可执行。联调仅写指定飞书测试文档和专用 Pages。

为每个飞书目标保留同一个私有工作目录，例如仓库内的 `.feishu-sync/targets/<租户域名>/<文档ID>/`。这样改名后仍可找到首推记录，后续各命令都沿用该目录。

## 取得源稿

本地 Markdown 直接用作输入，图片路径相对于源文件。导出 Pages 时，在可读取原页及其资产的 Codex 会话中用 `functions.exec` 加载仓库内的 [export.js](../export.js)。每次快照指定新的私有目录，工具只输出摘要。

```js
const projectDir = "/absolute/path/to/sync-feishu-doc";
const script = await tools.exec_command({
  cmd: "cat skills/feishu-sync/export.js",
  workdir: projectDir,
  max_output_tokens: 7000,
});
if (script.exit_code !== 0) throw Error("无法读取 Pages 导出脚本");
const exportPage = Function(script.output)();
text(await exportPage({
  tools,
  projectDir,
  pageId: "page_...",
  outDir: "/private/tmp/feishu-pages-new-snapshot",
}));
```

使用返回的 `source` 路径和同目录的资产。首次导出失败且没有 `page.json` 时，修复目录或导出工具后，换一个新的私有目录再试。交互图用独立的 Playwright Chromium Headless Shell 离线渲染为 PNG，无需启动系统 Chrome。缺少运行环境时执行 `uv run --locked playwright install --only-shell chromium`。在使用 macOS Seatbelt 的 Codex 会话中，涉及渲染的命令需要经授权在本机执行。依赖外部脚本的图可能需要先提供静态图片。

## 首次导入

在仓库根目录运行以下命令。设置 `SOURCE` 为源文件或快照的绝对路径，`FEISHU_DOC` 为目标文档链接，`SYNC_WORK` 为已确定的私有工作目录。`prepare` 可选，在独立目录输出 `document.md` 和 `assets/`。

```bash
uv run --locked python -m feishu_sync prepare "$SOURCE" --out "$PREPARED_DIR"
uv run --locked python -m feishu_sync push "$SOURCE" --doc "$FEISHU_DOC" --work "$SYNC_WORK"
```

`push` 默认预览并保存基线和飞书版本。渲染的交互图 PNG 保存在私有工作目录的 `assets/`，提交和续传复用同一份已审图片。目标已有正文且用户授权追加时，预览和写入均使用 `--append`。核对目标、源稿、批次、格式警告和 PNG 后，用同一命令和工作目录加 `--apply`。源稿或飞书版本变化时重新预览。验收核对标题层级、正文次序、链接、可编辑表格和图片，并报告已知降级。

首推中断后沿用原参数和工作目录，去掉 `--apply` 先预览。若请求未落盘，回读确认飞书版本和全文未变、导入计划仍相同后，可核对恢复的预览再提交。已完整落盘的批次可回读确认。只有部分内容落盘或出现其他偏差时，暂停写入，保留同步记录并核对飞书实际内容。

## 回读和局部回填

重新导出原 Pages，或用原 Markdown 文件的最新内容，设置 `FRESH_SOURCE`。沿用原飞书目标和工作目录。

```bash
uv run --locked python -m feishu_sync pull "$FRESH_SOURCE" --doc "$FEISHU_DOC" --work "$SYNC_WORK"
```

`changes.json` 提供待审阅差异。已确认且源文件与保存状态均未变化的交互图无需再截图。仅飞书文档名变化时，`pull` 接受新名称并保留源标题。发现两端冲突、图片、复杂格式或结构变化时，按[审阅说明](review.md)处理。获准回填到 Pages 时，重新核对目标、块 ID、旧内容和哈希，使用新鲜的 `expected_hash`，有相应序列时使用 `base_sequence`。只更新匹配的局部。回填后重新导出，再用新快照运行 `pull`，核对已处理的差异及 `baseline_advanced`。

## 向飞书提交增量修改

适用于已完成首推的同一份源稿，且仅在原位修改了纯文本正文标题、段落或普通表格单元格。先用最新源稿 `pull`，确认只有源稿改变且飞书没有未处理的变化或冲突。然后生成局部预览。

```bash
uv run --locked python -m feishu_sync update "$FRESH_SOURCE" --doc "$FEISHU_DOC" --work "$SYNC_WORK"
```

审阅工作目录中的 `update.json`，核对修改的位置、旧值和新值。范围匹配且用户授权写入时，用相同参数加 `--apply`。工具回读核实全部修改后才更新基线。预览后版本变更时重新回读和预览。若记录仍为 `pending`，沿用原工作目录运行 `pull`。确认飞书版本和全文均未变化时，可用不带 `--apply` 的 `update` 恢复相同计划，核对后再提交。出现部分落盘或其他偏差时，暂停写入并核对。
