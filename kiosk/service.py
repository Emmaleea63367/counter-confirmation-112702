"""本人确认与办理接续的演练流程。

一次完整动作：

1. 终端按本地草稿 ``draft/rev`` 展示关键内容，服务端登记一个绑定该内容的
   确认挑战；窗口端不保留替居民确认的能力。
2. 居民在自己的设备上用已登记通行密钥确认；认证端只回身份、凭据登记、
   挑战与认证时刻。挑战是唯一把“登录成功”变成“对这份内容的同意”的键。
3. 服务端合并认证回执与办理方回执，判断这项确认能否兑现当前内容。
4. 兑现一次后即消耗该确认，并清掉居民在本服务端留下的其他未兑现挑战，
   不会顺带放开同一居民的另一件事。

整个模块只使用合成回执，``now`` 以演练分钟表示。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from .authority import ActionAuthority, AuthorityError, Challenge
from .model import ConfirmationReceipt, CredentialRevision, ProviderReceipt, SourceData
from .provider import ProviderError, ProviderRequest, SyntheticProvider
from .views import resident_action, staff_action
from .workflow import (
    ACCEPTED,
    COMPLETED,
    CONTENT_CONFLICT,
    PAUSED_CONFLICT,
    READY,
    RESOLVED_ORIGINAL,
    ActionView,
    Workflow,
)


class SessionError(RuntimeError):
    """终端会话已结束或不属于居民。"""


@dataclass
class ResidentSession:
    """私人设备上的居民确认会话。

    ``revealed`` 只保存服务端下发的展示内容；确认挑战本身在服务端登记。
    会话在兑现、拒绝或过期后即关闭。
    """

    resident: str
    challenge: Challenge
    revealed: dict[str, Any]
    closed: bool = False
    closed_reason: str | None = None

    def close(self, reason: str) -> None:
        self.closed = True
        self.closed_reason = reason


class KioskService:
    """把来源事实、合成办理方和确认登记串成一次可接续的办理。"""

    def __init__(
        self,
        data: SourceData,
        provider: SyntheticProvider | None = None,
        through: int | None = None,
        now: int | None = None,
        extra_confirmations: Iterable[ConfirmationReceipt] | None = None,
        extra_provider: Iterable[ProviderReceipt] | None = None,
        extra_credentials: Iterable[CredentialRevision] | None = None,
    ):
        self.data = data
        self.now = now
        self._through = through
        self._extra_confirmations = list(extra_confirmations or [])
        self._extra_provider = list(extra_provider or [])
        self._extra_credentials = list(extra_credentials or [])
        self.provider = provider or SyntheticProvider(
            self._bootstrap_requests(data, through, now)
        )
        self.authority = ActionAuthority()
        self._next_seq = 2000
        self._sessions: dict[str, ResidentSession] = {}
        self.refresh(now)
        if self.now is None:
            self.now = self.workflow.now

    # ------------------------------------------------------------- 视图
    def _bootstrap_requests(
        self, data: SourceData, through: int | None, now: int | None
    ) -> list[ProviderRequest]:
        """用来源回执建立办理方索引，便于演示接续。"""
        base = Workflow(data, through=through, now=now)
        requests: list[ProviderRequest] = []
        for entry in base._provider_book.values():  # noqa: SLF001
            request = ProviderRequest(
                ref=entry['ref'],
                action=entry['action'],
                draft=entry['draft'],
                draft_rev=entry['draft_rev'],
                content_fingerprint=None,
                type=next(
                    (
                        action.type
                        for action in base.actions
                        if action.draft == entry['draft'] and action.action == entry['action']
                    ),
                    'refund',
                ) or 'refund',
                state=entry['state'],
                executed=(
                    entry['settled_at']
                    if entry['settled_at'] is not None
                    else entry['accepted_at']
                ),
                receipts=list(entry['receipts']),
            )
            if entry['draft'] is not None and entry['state'] != 'conflict':
                book = base.books[entry['draft']]
                revisions = [
                    revision
                    for revision in book.revisions_containing(entry['action'])
                    if revision.rev == entry['draft_rev']
                ]
                if revisions:
                    request.content_fingerprint = revisions[0].content_fingerprint(
                        entry['action']
                    )
            requests.append(request)
        return requests

    def refresh(self, now: int | None = None) -> None:
        """按新的观察时刻重算全部状态。"""
        if now is not None:
            self.now = now
        self.workflow = Workflow(
            self.data,
            confirmations=self._extra_confirmations,
            provider_receipts=[*self._extra_provider, *self.provider.receipts()],
            credentials=self._extra_credentials,
            through=self._through,
            now=self.now,
        )
        if self.now is None:
            self.now = self.workflow.now

    def action(self, draft: str, action: str) -> ActionView:
        view = self.workflow.action_view(draft, action)
        if view is None:
            raise KeyError(f'未知动作 {draft}/{action}')
        return view

    def handover(self, handover: str) -> tuple[ActionView, ...]:
        """按交接编号恢复在办事项；恢复到哪台设备都不改变已确认内容。"""
        view = self.workflow.handover_view(handover)
        return () if view is None else view.actions

    # --------------------------------------------------------- 居民确认
    def open_confirmation(
        self,
        draft: str,
        action: str,
        at: int | None = None,
        ttl: int = 5,
    ) -> ResidentSession:
        """终端按当前内容发起一次待确认；窗口端拿不到可兑现的会话。"""
        moment = self.now if at is None else at
        self.refresh(moment)
        view = self.action(draft, action)
        if view.status in {COMPLETED, RESOLVED_ORIGINAL, ACCEPTED}:
            raise AuthorityError('该动作的原请求已有受理或到账结果，不能针对新内容另起一笔')
        if view.status in {PAUSED_CONFLICT, CONTENT_CONFLICT}:
            raise AuthorityError('该动作存在冲突或去向未知，先查清原动作再发起确认')
        if view.resume_ref:
            raise AuthorityError('办理方确认没有执行，原确认仍适用，可直接接续，无需重新确认')
        challenge = self.authority.registry.issue(view, moment, ttl=ttl)
        session = ResidentSession(
            resident=view.resident,
            challenge=challenge,
            revealed={
                'challenge': challenge.challenge,
                'resident': challenge.resident,
                'draft': challenge.draft,
                'action': challenge.action,
                'draft_rev': challenge.draft_rev,
                'content': dict(challenge.content),
                'summary': view.current_summary,
                'expires_at': challenge.expires_at,
                'can_refuse': True,
            },
        )
        self._sessions[challenge.challenge] = session
        return session

    def resident_decide(
        self,
        challenge: str,
        result: str,
        credential: str,
        at: int | None = None,
    ) -> ConfirmationReceipt:
        """模拟认证端回执：只返回身份、凭据登记、挑战与认证时间。"""
        if result not in {'confirmed', 'refused'}:
            raise ValueError('认证结果只能是 confirmed 或 refused')
        session = self._sessions.get(challenge)
        if session is None:
            raise SessionError('未知或已关闭的确认会话')
        if session.closed:
            raise SessionError(f'确认会话已关闭：{session.closed_reason}')
        moment = self.now if at is None else at
        if moment > session.challenge.expires_at:
            session.close('expired')
            raise SessionError('确认已过期')
        self._next_seq += 1
        receipt = ConfirmationReceipt(
            seq=self._next_seq,
            challenge=challenge,
            resident=session.resident,
            credential=credential,
            action=session.challenge.action,
            draft_rev=session.challenge.draft_rev,
            result=result,
            confirmed_at=moment,
            expires=session.challenge.expires_at,
            origin='synthetic',
        )
        self._extra_confirmations.append(receipt)
        if result == 'refused':
            self.authority.registry.record_refusal(receipt)
        else:
            # 最新确认替换同一动作的旧确认；旧挑战随之失效，不能再用。
            for other in self.authority.registry.challenges_for(session.resident):
                if other.challenge == challenge or not other.open:
                    continue
                if other.action == session.challenge.action:
                    other.revoked_at = moment
        session.close(result)
        # 确认只影响这一位居民、这一项动作；窗口端状态随之重算。
        self.refresh(moment)
        return receipt

    def refuse(self, challenge: str, credential: str, at: int | None = None) -> ConfirmationReceipt:
        return self.resident_decide(challenge, 'refused', credential, at)

    # ----------------------------------------------------------- 兑现
    def execute(self, draft: str, action: str, at: int | None = None) -> dict[str, Any]:
        """确认有效且办理方确认未执行时，兑现一次并准备办理。

        兑现后该动作的确认被消耗；同一居民的其它未兑现会话一并清掉。
        """
        moment = self.now if at is None else at
        self.refresh(moment)
        view = self.action(draft, action)
        if view.status == READY and view.confirmation is not None:
            receipt = view.confirmation.receipt
            self.authority.authorize(view, receipt, moment)
            try:
                provider_receipt = self.provider.submit(
                    action=action,
                    draft=draft,
                    draft_rev=view.current_rev,
                    content_fingerprint=view.current_content_fingerprint or '',
                    action_type=view.type or 'refund',
                    at=moment,
                )
            except ProviderError:
                # 办理方拒绝时确认未被消耗，可由窗口查清后重试。
                self.authority.consumed.pop(view.scope_key, None)
                raise
            self.authority.consume(view, receipt)
            self._close_resident_sessions(view.resident, receipt.challenge, moment)
            self.refresh(moment)
            return self._result(draft, action, provider_receipt.ref)
        raise AuthorityError(f'{draft}/{action} 当前不能兑现：{view.message}')

    def _close_resident_sessions(
        self, resident: str, keep_challenge: str | None, at: int
    ) -> None:
        """一项动作兑现后，不留下任何可复用的居民会话。"""
        self.authority.revoke_sessions(resident, at, keep=keep_challenge)
        for session in self._sessions.values():
            if session.resident == resident and not session.closed:
                session.close('consumed')

    def _result(self, draft: str, action: str, ref: str) -> dict[str, Any]:
        view = self.action(draft, action)
        return {
            'resident': resident_action(view),
            'staff': staff_action(view),
            'provider': self.provider.request(ref).__dict__ | {
                'receipts': [item.as_record() for item in self.provider.request(ref).receipts]
            },
        }

    # ------------------------------------------------------- 窗口查询与推进
    def inquire(self, ref: str) -> dict[str, Any]:
        """窗口重查同一参考号；返回办理方当前状态，不改动确认。"""
        request = self.provider.inquire(ref)
        return {
            'ref': request.ref,
            'state': request.state,
            'may_have_executed': request.may_have_executed,
            'executed': request.executed,
        }

    def mark(self, ref: str, state: str, at: int | None = None) -> ProviderReceipt:
        """合成办理方推进状态（例如到账或确认没有执行）。"""
        moment = self.now if at is None else at
        receipt = self.provider.advance(ref, state, moment)
        self.refresh(moment)
        return receipt

    def lost_device(
        self,
        credential: str,
        resident: str,
        at: int | None = None,
        rev: int | None = None,
    ) -> CredentialRevision:
        """居民报告设备遗失：登记凭据停用，只影响之后的确认。

        已经受理或到账的真实结果不会因报失而消失；停用前已作出、但尚未兑现
        且绑定当前内容的确认是否仍可用，由 :class:`Workflow` 按认证时刻的
        凭据登记判断。
        """
        moment = self.now if at is None else at
        existing = [
            item
            for item in [*self._extra_credentials, *self.workflow.credentials]
            if item.credential == credential and item.resident == resident
        ]
        next_rev = rev if rev is not None else max((item.rev for item in existing), default=0) + 1
        revision = CredentialRevision(
            credential=credential,
            resident=resident,
            rev=next_rev,
            state='lost',
            effective=moment,
            seq=self._next_credential_seq(),
        )
        self._extra_credentials.append(revision)
        for session in self._sessions.values():
            if (
                session.resident == resident
                and session.challenge.open
                and not session.closed
            ):
                session.close('credential_reported_lost')
        self.refresh(moment)
        return revision

    def _next_credential_seq(self) -> int:
        self._next_seq += 1
        return self._next_seq


    # ------------------------------------------------------------- 只读
    def resident_report(self, resident: str) -> dict[str, Any]:
        self.refresh()
        return {
            'resident': resident,
            'at': self.workflow.now,
            'actions': [
                resident_action(item) for item in self.workflow.resident_actions(resident)
            ],
        }

    def staff_report(self, handover: str | None = None) -> dict[str, Any] | None:
        self.refresh()
        if handover is None:
            return {
                'at': self.workflow.now,
                'handovers': [
                    {
                        'handover': view.handover,
                        'drafts': list(view.drafts),
                        'desks': list(view.desks),
                        'residents': list(view.residents),
                        'actions': [staff_action(item) for item in view.actions],
                    }
                    for view in self.workflow.handovers()
                ],
            }
        view = self.workflow.handover_view(handover)
        if view is None:
            return None
        return {
            'handover': view.handover,
            'drafts': list(view.drafts),
            'desks': list(view.desks),
            'residents': list(view.residents),
            'actions': [staff_action(item) for item in view.actions],
        }
