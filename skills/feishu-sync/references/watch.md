# 前台定时同步

解析技能目录的符号链接后向上两级就是项目根，从这里按 `.feishu-sync/targets/<租户域名>/<文档ID>/state.json` 找首推绑定记录，使用过自定义目录时沿用原路径。核对记录中的源稿和目标文档 ID，确认首推已完整回读。绑定缺失或不匹配时停下核对，禁止猜测或自动首推。

只在用户明确要求定期检查或同步时启动。开始前告知用户源稿、目标、方向、间隔和时限。同一目标只启动一个前台任务。用户要求开启同步但未指定方向时，建议仅从源稿推到飞书。只有用户明确要求双向同步时才启用双向模式。

工具在当前会话前台按期限运行。默认间隔 300 秒，持续 3600 秒，首轮立即执行，后续从上一轮完成后开始计时。到期停止发起新一轮，已发起的写入仍需回读核对。电脑睡眠或会话断开时，定点执行没有保证。此流程不创建系统任务、后台服务或 ChatGPT 自动化，也不自动处理评论或同步电子表格。

## 本地 Markdown

在项目根目录执行。`SOURCE` 为首推绑定的 Markdown 绝对路径，`FEISHU_DOC` 为已核对的飞书文档链接，`SYNC_WORK` 为包含绑定记录的原工作目录。Codex 通过 `exec_command` 启动时设置 `tty: true` 和较短的 `yield_time_ms`（例如 1000），保留返回的 `session_id` 以便在同一会话停止任务。

```bash
uv run --locked python -m feishu_sync watch "$SOURCE" --doc "$FEISHU_DOC" --work "$SYNC_WORK" \
  --mode push --interval 300 --duration 3600
```

默认模式 `check` 只检查差异，发现变化时生成报告并停止。`--mode push` 可原位修改飞书的纯文本正文段落、一至六级小标题，以及可定位的纯文本表格单元格。`--mode both` 增加反向回填，只处理能对应到原来单个正文块的普通纯文本段落、小标题或简单 Markdown 管道表格的一格。Markdown 的普通表头单元格符合条件时也可回填。`--once` 执行一轮所选模式及相应的回读核对。间隔和持续时间均使用正整数秒。

## Codex Pages

使用能访问原页及附件的 Codex 活动会话。启动前阅读 `pages:write-page` 的编辑指南和当前 Pages 工具 schema，核对完整的活页 ID。每轮重新读取活页及其版本。静态 `page.json` 可用于一次性导入，不能作为定时同步的活稿。

在前台的 `functions.exec` 中加载项目内的 `watch.js`。`projectDir` 和 `work` 为绝对路径，`pageId` 取 Pages 工具实读的 ID，`doc` 为已绑定的目标链接。以下示例须已有双向授权。

```js
// @exec: {"yield_time_ms": 1000}
const script = await tools.exec_command({
  cmd: "cat skills/feishu-sync/watch.js",
  workdir: projectDir,
  max_output_tokens: 12000,
});
if (script.exit_code !== 0) throw Error("无法读取前台同步脚本");
const watch = Function(script.output)();
text(await watch({
  tools, projectDir, doc, work, pageId,
  mode: "both", interval: 300, duration: 3600, once: false,
  onEvent: notify,
}));
```

Pages 回填前会核对实时块 ID、预期哈希和旧值，写入后回读确认。一般只写一处纯文本段落、小标题或一个普通表体单元格。两处段落或小标题只有各自匹配原文、哈希，并能按同一版本一次提交时才会回填。表头、同时修改表格和其他块，以及其他复杂改动转人工审阅。

## 停止和复核

任一端发生冲突、结构或图片变化、登录失败或校验异常，停止并报告位置与状态。部分写入或回执不明时，保留私有工作目录，先回读核对。结果不明确前不要重启定时任务或重试写入。

提交并回读确认后，摘要的版本号反映最新已确认的飞书版本。正向写入时，`changes.json` 可能保留触发这一轮写入的差异。需要查看当前状态时重新运行 `pull`。

用户在当前会话要求停止时，Markdown 任务在终端按 `Ctrl+C`，或由 Codex 用 `write_stdin` 向已记录的进程会话发送 `Ctrl+C`。Pages 任务对当前 `functions.exec` 返回的对应 cell 调用 `functions.wait`，设置 `terminate: true`。随后回读文档和工作目录，说明最后一轮是否已完整落盘。
