# 用飞书电子表格核对报告

用户提供工作簿链接且有查看权限时，用本机 `lark-cli` 读取。下例适用于 1.0.102。先读 `lark-cli skills read lark-shared` 和 `lark-cli skills read lark-sheets`，再按用途查看对应的 `lark-sheets` 内嵌参考（workbook、sheet-structure、read-data、history、changeset、write-cells）及命令帮助。

云文档同步授权仅覆盖指定云文档。此流程只读工作簿，范围由用户指明。需要实际更改工作簿时，另行核实具体工作簿、子表、单元格和写入授权。

## 定位并读取

将 `SHEET_URL` 设为已核实的工作簿链接。用第一条命令返回的 `sheets[].title` 和 `sheet_id` 选择子表，将 `SHEET_ID` 设为对应 ID。相似名称有歧义时先明确目标。只读取待核对字段、表头、口径及相关公式的 A1 范围。

```sh
lark-cli sheets +workbook-info --as user --url "$SHEET_URL"
lark-cli sheets +sheet-info --as user --url "$SHEET_URL" --sheet-id "$SHEET_ID" \
  --range A1:F20 --include merges,hidden_rows,hidden_cols
lark-cli sheets +cells-get --as user --url "$SHEET_URL" --sheet-id "$SHEET_ID" \
  --range A1:F20 --include value,formula,style
```

用响应的 `row_indices`、`col_indices` 对齐真实格址。核对读取范围与完整性，输出截断时按 A1 范围分段。阅读原始值、公式和数字格式，尤其区分空值、零和错误值。标识符 `001` 保留前导零，百分比按数值和格式解释，例如 `0.125` 显示为 `12.5%`。引用公式结果前核对区间、分母和单位，保留公式原文备查。

## 核对版本和报告

```sh
lark-cli sheets +revision-get --as user --url "$SHEET_URL"
lark-cli sheets +history-list --as user --url "$SHEET_URL"
lark-cli sheets +changeset-get --as user --url "$SHEET_URL" \
  --start-revision 120 --end-revision 125
```

在读取前后核对 `revision`，期间有变化时重新读取相关区域。把示例中的版本号替换为同一工作簿的实际修订号，每次最多查 20 个版本（`end - start + 1 <= 20`）。`history_version_id` 是历史条目标识，changeset 用数字 revision。用返回的原始操作定位受影响范围，再用 `+cells-get` 确认当前内容和公式。

按报告章节或表格列出待审阅差异，附子表名、格址、修订号、报告值、表格原始值及显示值、期间、单位和口径。区分百分比和百分点，只有能核实换算、舍入和来源的数字才进入拟修改清单。文档更新回到 [同步流程](sync.md)，读取飞书文档最新版本后再定位和核对改动。

## 预览单元格改动

仅在讨论具体改法时生成精确范围的 `--dry-run` 预览。以下合成例演示在两格保留文本编号和百分比公式，`--allow-overwrite=false` 用于拟补空格的请求。

```sh
lark-cli sheets +cells-set --as user --url "$SHEET_URL" --sheet-id "$SHEET_ID" \
  --range B2:C2 --allow-overwrite=false --dry-run \
  --cells '[[{"value":"001","cell_styles":{"number_format":"@"}},{"formula":"=D2/E2","cell_styles":{"number_format":"0.0%"}}]]'
```

预览只生成请求模板。向用户展示拟改格址、旧值和新值或公式，实际写入另行取得明确授权。
