"""Command-line entry point for Feishu document sync."""

import argparse
import json
from pathlib import Path
import sys
import time

from . import sync, watch


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="将 Pages 导出或本地 Markdown 同步到飞书云文档。")
    subcommands = parser.add_subparsers(dest="command", required=True)

    prepare = subcommands.add_parser("prepare", help="离线转换正文和资产")
    prepare.add_argument("source", type=Path, help="Pages 快照 JSON 或 Markdown 文件")
    prepare.add_argument("--out", type=Path, required=True, help="新建或空的导出目录")

    push = subcommands.add_parser("push", help="预览或写入飞书首推")
    pull = subcommands.add_parser("pull", help="回读最新飞书并生成待审阅差异")
    update = subcommands.add_parser("update", help="预览或写入飞书局部文本更新")
    monitor = subcommands.add_parser("watch", help="在前台限时检查或同步已首推的文档")
    for command in (push, pull, update, monitor):
        command.add_argument("source", type=Path, help="当前 Pages 快照 JSON 或 Markdown 文件")
        command.add_argument("--doc", required=True, help="用户指定的飞书 /docx/ 链接")
        command.add_argument("--work", type=Path, required=True, help="此文档的专用同步目录")
    push.add_argument("--append", action="store_true", help="保留飞书原文并在文末追加")
    push.add_argument("--apply", action="store_true", help="执行写入并回读确认")
    push.add_argument("--batch-size", type=int, default=sync.DEFAULT_BATCH_SIZE,
                      help="每批的最大源块数，默认 %(default)s")
    update.add_argument("--apply", action="store_true", help="按已核对的预览执行写入")
    update.add_argument("--automatic", action="store_true", help="使用定时同步的安全检查和预览记录")
    update.add_argument("--preview-token", help="本轮自动预览返回的摘要令牌，用于 --apply --automatic")
    update.add_argument("--deadline-ms", type=int, help=argparse.SUPPRESS)
    monitor.add_argument("--mode", choices=watch.MODES, default="check",
                         help="check 只检查，push 允许推送，both 允许双向同步，默认 %(default)s")
    monitor.add_argument("--interval", type=int, default=watch.DEFAULT_INTERVAL,
                         help="每轮检查后的间隔秒数，默认 %(default)s")
    monitor.add_argument("--duration", type=int, default=watch.DEFAULT_DURATION,
                         help="最长运行时长（秒），默认 %(default)s")
    monitor.add_argument("--once", action="store_true", help="只执行一轮，Pages 快照须使用此选项")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "prepare":
            result = sync.prepare(args.source, args.out)
            result["manifest"] = str((args.out / "manifest.json").resolve())
            result["markdown"] = str((args.out / "document.md").resolve())
        elif args.command == "push":
            result = sync.push(args.source, args.doc, args.work, apply=args.apply,
                               append=args.append, batch_size=args.batch_size)
        elif args.command == "update":
            automatic_apply = args.apply and args.automatic
            if automatic_apply and not args.preview_token:
                raise ValueError("自动写入须通过 --preview-token 提供本次预览令牌。")
            if not automatic_apply and args.preview_token is not None:
                raise ValueError("只有 --apply --automatic 可使用 --preview-token。")
            deadline_ms = args.deadline_ms
            if deadline_ms is not None and not automatic_apply:
                raise ValueError("只有 --apply --automatic 可使用 --deadline-ms。")
            timing = {} if deadline_ms is None else {"may_write": lambda: time.time() * 1000 < deadline_ms}
            result = sync.update(args.source, args.doc, args.work, apply=args.apply, automatic=args.automatic,
                                 preview_token=args.preview_token, **timing)
        elif args.command == "watch":
            watch.watch(args.source, args.doc, args.work, mode=args.mode, interval=args.interval,
                        duration=args.duration, once=args.once)
            return 0
        else:
            report = sync.pull(args.source, args.doc, args.work)
            local = report["source_changes"]
            result = {
                "status": report["status"],
                "revision_id": report["revision_id"],
                "changes": len(report["changes"]),
                "source_changes": len(local.get("blocks", [])) + ("title" in local) + ("order" in local),
                "outside_changes": len(report["outside_changes"]),
                "baseline_advanced": report["baseline_advanced"],
                "report": str((args.work / "changes.json").resolve()),
                "warnings": report["warnings"],
            }
    except KeyboardInterrupt:
        print("操作已中断。若已开始写入，请用原工作目录回读核对。", file=sys.stderr)
        return 130
    except (ValueError, RuntimeError, OSError) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
