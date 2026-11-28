"""面向居民与柜员的两个只读视图。

* 居民视图给出：自己确认的是哪项业务内容、当前结果、是否需要重新确认；
* 柜员视图只包含岗位所需的交接与办理进度，不含认证材料、挑战或任何可在
  窗口端替居民确认的信息。
"""
from __future__ import annotations

from typing import Any

from .model import SOURCES, SourceData, read_all
from .workflow import (
    ACCEPTED,
    AWAITING,
    COMPLETED,
    CONTENT_CONFLICT,
    NEEDS_CONFIRMATION,
    PAUSED_CONFLICT,
    READY,
    REFUSED,
    REMOVED,
    RESOLVED_ORIGINAL,
    ActionView,
    Workflow,
)

_STATUS_LABELS = {
    READY: '可以办理',
    NEEDS_CONFIRMATION: '等待本人确认',
    ACCEPTED: '已受理，等待到账',
    AWAITING: '等待办理方查询',
    COMPLETED: '已到账',
    RESOLVED_ORIGINAL: '原请求已兑现，未执行新内容',
    PAUSED_CONFLICT: '暂停发起，先查清原动作',
    CONTENT_CONFLICT: '内容冲突，需重新确认',
    REFUSED: '本人已拒绝',
    REMOVED: '当前修订不再包含',
}

# 柜员需要的进度描述；不暴露确认挑战、凭据或认证材料。
_STAFF_PROGRESS = {
    READY: '已确认，可继续办理',
    NEEDS_CONFIRMATION: '等待本人确认',
    ACCEPTED: '已受理，等待到账',
    AWAITING: '等待办理方查询',
    COMPLETED: '办理完成',
    RESOLVED_ORIGINAL: '原请求已有结果',
    PAUSED_CONFLICT: '暂停，查清原动作去向',
    CONTENT_CONFLICT: '需本人按当前内容重新确认',
    REFUSED: '本人已拒绝',
    REMOVED: '当前修订已不含该动作',
}


def _provider_state_text(state: str) -> str:
    return {
        'none': '尚未向办理方发起',
        'unknown': '办理方暂时不可查询，可能仍在处理',
        'absent': '办理方确认没有执行',
        'awaiting_origin': '已送达，等待原业务台确认（尚未到账）',
        'received': '办理方已受理，尚未确认到账',
        'settled': '办理方已确认到账',
        'conflict': '办理方回执互相矛盾',
    }.get(state, state)


def resident_action(view: ActionView) -> dict[str, Any]:
    """居民看到的完整说明。"""
    confirmation = None
    if view.confirmation is not None:
        receipt = view.confirmation.receipt
        confirmation = {
            'confirmed_at': receipt.confirmed_at,
            'expires': receipt.expires,
            'draft_rev': receipt.draft_rev,
            'bound_content': dict(view.confirmation.bound_content or {}),
            'applies': view.confirmation.applies,
            'note': view.confirmation.detail,
        }
    results = [
        {
            'ref': item.ref,
            'state': item.state,
            'state_text': _provider_state_text(item.state),
            'accepted_at': item.accepted_at,
            'settled_at': item.settled_at,
            'relates_to_current_content': item.matches_current_content,
        }
        for item in view.requests
    ]
    return {
        'draft': view.draft,
        'action': view.action,
        'handover': view.handover,
        'content': dict(view.current_content or {}),
        'content_summary': view.current_summary,
        'status': view.status,
        'status_text': _STATUS_LABELS.get(view.status, view.status),
        'message': view.message,
        'needs_reconfirmation': view.needs_reconfirmation,
        'confirmation': confirmation,
        'provider_state': view.evidence,
        'provider_state_text': _provider_state_text(view.evidence),
        'results': results,
        'inquiry_refs': list(view.inquiry_refs),
    }


def resident_report(workflow: Workflow, resident: str) -> dict[str, Any]:
    """一位居民的办理进度。"""
    return {
        'resident': resident,
        'at': workflow.now,
        'actions': [resident_action(item) for item in workflow.resident_actions(resident)],
    }


def _current_summary(view: ActionView) -> str | None:
    content = view.current_content
    if not content:
        return None
    kind = {'refund': '退费', 'withdraw': '撤回'}.get(str(view.type), str(view.type))
    parts: list[str] = []
    if 'account' in content:
        parts.append(f'账户 {content["account"]}')
    if 'amount' in content:
        parts.append(f'金额 {content["amount"]}')
    if 'request' in content:
        parts.append(f'业务参考 {content["request"]}')
    return f'{kind}：' + '，'.join(parts) if parts else kind


def staff_action(view: ActionView) -> dict[str, Any]:
    """柜员需要的状态；刻意不含居民认证材料。"""
    return {
        'action': view.action,
        'type': view.type,
        'summary': _current_summary(view),
        'status': view.status,
        'progress': _STAFF_PROGRESS.get(view.status, view.status),
        'needs_resident_confirmation': view.needs_reconfirmation,
        'can_continue_at_desk': view.can_execute,
        'provider_state': view.evidence,
        'provider_state_text': _provider_state_text(view.evidence),
        'provider_refs': list(view.inquiry_refs),
        'resume_ref': view.resume_ref,
        'desks': list(view.desks),
    }


def staff_handover(view) -> dict[str, Any]:
    """柜员交接视图。"""
    return {
        'handover': view.handover,
        'drafts': list(view.drafts),
        'desks': list(view.desks),
        'residents': list(view.residents),
        'actions': [staff_action(item) for item in view.actions],
    }


def staff_report(workflow: Workflow, handover: str) -> dict[str, Any] | None:
    view = workflow.handover_view(handover)
    if view is None:
        return None
    return staff_handover(view)


def staff_caseload(workflow: Workflow) -> dict[str, Any]:
    """按交接编号汇总的在办进度。"""
    return {
        'at': workflow.now,
        'handovers': [staff_handover(item) for item in workflow.handovers()],
    }


def load_workflow(directory=SOURCES, through: int | None = None, now: int | None = None) -> Workflow:
    data: SourceData = read_all(directory)
    return Workflow(data, through=through, now=now)
