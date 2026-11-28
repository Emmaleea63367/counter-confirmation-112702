"""命令行演示与只读查询。

    python3 kiosk_cli.py resident r77
    python3 kiosk_cli.py staff h1
    python3 kiosk_cli.py staff
    python3 kiosk_cli.py actions --at 12

只读取来源与合成回执，不提供任何替居民确认的入口。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from kiosk.model import SOURCES
from kiosk.views import load_workflow, resident_report, staff_caseload, staff_report


def _print(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='本人确认与办理接续查询')
    parser.add_argument('--sources', type=Path, default=SOURCES, help='来源目录')
    parser.add_argument('--through', type=int, help='仅使用截至此到达序号的记录')
    parser.add_argument('--at', type=int, dest='now', help='观察时刻（演练分钟）')
    sub = parser.add_subparsers(dest='command', required=True)
    resident = sub.add_parser('resident', help='居民查看自己确认的内容与结果')
    resident.add_argument('resident')
    staff = sub.add_parser('staff', help='柜员查看交接和办理进度')
    staff.add_argument('handover', nargs='?')
    actions = sub.add_parser('actions', help='列出全部动作状态（排查用）')
    args = parser.parse_args(argv)

    workflow = load_workflow(args.sources, through=args.through, now=args.now)
    if args.command == 'resident':
        _print(resident_report(workflow, args.resident))
    elif args.command == 'staff':
        if args.handover:
            report = staff_report(workflow, args.handover)
            if report is None:
                print(f'没有交接编号 {args.handover}')
                return 2
            _print(report)
        else:
            _print(staff_caseload(workflow))
    else:
        _print({
            'at': workflow.now,
            'actions': [view.as_dict() for view in workflow.actions],
        })
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
