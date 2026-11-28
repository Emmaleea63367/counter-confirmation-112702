"""根据来源事实计算每项动作的确认、受理与到账状态。

本模块不保存任何额外事实，只做推断：

* 确认只对“认证时绑定的内容”有效，内容或办理要求变化后必须重做；
* 终端与交接编号属于路由信息，不进入内容指纹；
* ``unknown`` 表示暂时不可查询，不能当作没有执行；
* 已受理或已兑现的办理结果不会因之后设备报失而消失；
* 同一动作已进入办理方后，重新确认不会自动产生第二笔请求。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from .model import (
    ConfirmationReceipt,
    CredentialRevision,
    DraftRevision,
    Intent,
    ProviderReceipt,
    SourceData,
    SourceFormatError,
    canonical,
)

# 动作的下一步状态
READY = 'ready'
AWAITING = 'awaiting_provider'
ACCEPTED = 'accepted'
COMPLETED = 'completed'
RESOLVED_ORIGINAL = 'resolved_original'
PAUSED_CONFLICT = 'paused_conflict'
NEEDS_CONFIRMATION = 'needs_confirmation'
REFUSED = 'refused'
REMOVED = 'removed'
CONTENT_CONFLICT = 'content_conflict'

# 办理方证据
EVIDENCE_NONE = 'none'
EVIDENCE_UNKNOWN = 'unknown'
EVIDENCE_ABSENT = 'absent'
EVIDENCE_AWAITING_ORIGIN = 'awaiting_origin'
EVIDENCE_RECEIVED = 'received'
EVIDENCE_SETTLED = 'settled'
EVIDENCE_CONFLICT = 'conflict'

# 确认回执的处置
CONFIRM_APPLICABLE = 'applicable'
CONFIRM_REFUSED = 'refused'
CONFIRM_EXPIRED = 'expired'
CONFIRM_STALE_CONTENT = 'stale_content'
CONFIRM_STALE_REQUIREMENTS = 'stale_requirements'
CONFIRM_CREDENTIAL_INACTIVE = 'credential_inactive'
CONFIRM_UNBOUND = 'unbound'
CONFIRM_WRONG_RESIDENT = 'wrong_resident'
CONFIRM_NOT_YET = 'not_yet'
CONFIRM_UNKNOWN_RESULT = 'unknown_result'

_CONTENT_FIELDS = ('type', 'account', 'amount', 'request', 'currency', 'note')


def key_content(intent: Intent) -> dict[str, Any]:
    """展示给居民的关键业务内容；不含内部动作号。"""
    shown = {name: intent.raw[name] for name in _CONTENT_FIELDS if name in intent.raw}
    for name, value in intent.raw.items():
        if name not in shown and name not in {'id', 'requirements'}:
            shown[name] = value
    return shown


def content_summary(intent: Intent) -> str:
    """用一行中文说明要办理的事情。"""
    names = {'refund': '退费', 'withdraw': '撤回'}
    label = names.get(intent.type, intent.type)
    parts: list[str] = []
    if intent.account is not None:
        parts.append(f'账户 {intent.account}')
    if intent.amount is not None:
        parts.append(f'金额 {intent.amount}')
    if intent.request is not None:
        parts.append(f'业务参考 {intent.request}')
    return f'{label}：' + '，'.join(parts) if parts else label


def _delivery_signature(revision: DraftRevision) -> str:
    """同一 draft/rev 两次交付的内容签名；终端与交接编号不参与。"""
    payload = {
        'resident': revision.resident,
        'draft': revision.draft,
        'requirements': revision.raw.get('requirements', {}),
        'intents': sorted(
            (
                intent.id,
                intent.type,
                canonical(intent.content_payload(revision.resident, revision.draft)),
                canonical(intent.raw.get('requirements', {})),
            )
            for intent in revision.intents
        ),
    }
    return canonical(payload)


class DraftBook:
    """一个草稿的所有已知修订与交付。"""

    def __init__(self, draft: str):
        self.draft = draft
        self.deliveries: list[DraftRevision] = []
        self._revisions: dict[int, DraftRevision] = {}
        self._signatures: dict[int, set[str]] = {}
        self.conflicted_revisions: set[int] = set()
        self.resident: str | None = None

    def add(self, revision: DraftRevision) -> None:
        self.deliveries.append(revision)
        if self.resident is None:
            self.resident = revision.resident
        elif self.resident != revision.resident:
            raise SourceFormatError(
                f'草稿 {self.draft} 被不同居民 {self.resident} 与 {revision.resident} 使用'
            )
        self._revisions.setdefault(revision.rev, revision)
        signatures = self._signatures.setdefault(revision.rev, set())
        signatures.add(_delivery_signature(revision))
        if len(signatures) > 1:
            self.conflicted_revisions.add(revision.rev)

    @property
    def current_rev(self) -> int:
        return max(self._revisions)

    @property
    def current(self) -> DraftRevision:
        return self._revisions[self.current_rev]

    def revision(self, rev: int) -> DraftRevision | None:
        return self._revisions.get(rev)

    def has_revision(self, rev: int) -> bool:
        return rev in self._revisions

    def delivery_at(self, seq: int) -> DraftRevision | None:
        candidates = [item for item in self.deliveries if item.seq <= seq]
        return candidates[-1] if candidates else None

    @property
    def handovers(self) -> tuple[str, ...]:
        return tuple(sorted({item.handover for item in self.deliveries}))

    @property
    def desks(self) -> tuple[str, ...]:
        return tuple(sorted({item.desk for item in self.deliveries}))

    def action_ids(self) -> tuple[str, ...]:
        found: list[str] = []
        for revision in sorted(self._revisions.values(), key=lambda item: item.rev):
            for intent in revision.intents:
                if intent.id not in found:
                    found.append(intent.id)
        return tuple(found)

    def revisions_containing(self, action: str) -> tuple[DraftRevision, ...]:
        return tuple(
            revision
            for _, revision in sorted(self._revisions.items())
            if revision.intent(action) is not None
        )

    def handovers_containing(self, action: str) -> tuple[str, ...]:
        return tuple(sorted({revision.handover for revision in self.revisions_containing(action)}))

    def desks_containing(self, action: str) -> tuple[str, ...]:
        return tuple(sorted({revision.desk for revision in self.revisions_containing(action)}))


@dataclass(frozen=True)
class ConfirmationCheck:
    """一条认证回执相对当前内容是否还能作数。"""

    receipt: ConfirmationReceipt
    disposition: str
    detail: str
    bound_revision: int | None = None
    bound_content: Mapping[str, Any] | None = None
    bound_content_fingerprint: str | None = None
    bound_requirements_fingerprint: str | None = None

    @property
    def applies(self) -> bool:
        return self.disposition == CONFIRM_APPLICABLE

    @property
    def refused(self) -> bool:
        return self.disposition == CONFIRM_REFUSED


@dataclass(frozen=True)
class RequestView:
    """一个办理方参考号的合并状态。"""

    ref: str
    state: str
    bound_draft: str | None
    bound_revision: int | None
    bound_content_fingerprint: str | None
    matches_current_content: bool
    accepted_at: int | None
    settled_at: int | None
    receipts: tuple[ProviderReceipt, ...]
    inconsistent: bool = False
    awaiting_origin_at: int | None = None

    @property
    def may_have_executed(self) -> bool:
        return self.state in {
            EVIDENCE_UNKNOWN,
            EVIDENCE_AWAITING_ORIGIN,
            EVIDENCE_RECEIVED,
            EVIDENCE_SETTLED,
        }

    @property
    def definitely_not_executed(self) -> bool:
        return self.state == EVIDENCE_ABSENT

    def as_dict(self) -> dict[str, Any]:
        return {
            'ref': self.ref,
            'state': self.state,
            'bound_revision': self.bound_revision,
            'matches_current_content': self.matches_current_content,
            'accepted_at': self.accepted_at,
            'settled_at': self.settled_at,
            'inconsistent': self.inconsistent,
        }


@dataclass(frozen=True)
class ActionView:
    """一项动作在当前时点的完整业务判断。"""

    resident: str
    draft: str
    action: str
    type: str | None
    current_rev: int
    current_content: Mapping[str, Any] | None
    current_summary: str | None
    current_content_fingerprint: str | None
    current_requirements_fingerprint: str | None
    handover: str | None
    handovers: tuple[str, ...]
    desks: tuple[str, ...]
    status: str
    evidence: str
    needs_reconfirmation: bool
    can_execute: bool
    confirmation: ConfirmationCheck | None
    confirmation_history: tuple[ConfirmationCheck, ...]
    requests: tuple[RequestView, ...]
    inquiry_refs: tuple[str, ...]
    resume_ref: str | None
    reason: str
    message: str
    current_revision_conflicted: bool = False

    @property
    def valid_confirmation(self) -> bool:
        return self.confirmation is not None and self.confirmation.applies

    @property
    def scope_key(self) -> tuple[str, str, str]:
        return (self.resident, self.draft, self.action)

    def as_dict(self) -> dict[str, Any]:
        return {
            'resident': self.resident,
            'draft': self.draft,
            'action': self.action,
            'type': self.type,
            'current_rev': self.current_rev,
            'current_content': dict(self.current_content) if self.current_content else None,
            'current_summary': self.current_summary,
            'current_requirements_fingerprint': self.current_requirements_fingerprint,
            'handover': self.handover,
            'handovers': list(self.handovers),
            'desks': list(self.desks),
            'status': self.status,
            'evidence': self.evidence,
            'needs_reconfirmation': self.needs_reconfirmation,
            'can_execute': self.can_execute,
            'confirmation': _confirmation_dict(self.confirmation),
            'confirmation_history': [
                _confirmation_dict(item) for item in self.confirmation_history
            ],
            'requests': [item.as_dict() for item in self.requests],
            'inquiry_refs': list(self.inquiry_refs),
            'resume_ref': self.resume_ref,
            'reason': self.reason,
            'message': self.message,
        }


def _confirmation_dict(check: ConfirmationCheck | None) -> dict[str, Any] | None:
    if check is None:
        return None
    receipt = check.receipt
    return {
        'challenge': receipt.challenge,
        'result': receipt.result,
        'confirmed_at': receipt.confirmed_at,
        'expires': receipt.expires,
        'draft_rev': receipt.draft_rev,
        'bound_content': dict(check.bound_content) if check.bound_content else None,
        'bound_content_fingerprint': check.bound_content_fingerprint,
        'disposition': check.disposition,
        'detail': check.detail,
        'applies': check.applies,
    }


@dataclass(frozen=True)
class HandoverView:
    handover: str
    drafts: tuple[str, ...]
    desks: tuple[str, ...]
    residents: tuple[str, ...]
    actions: tuple[ActionView, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            'handover': self.handover,
            'drafts': list(self.drafts),
            'desks': list(self.desks),
            'residents': list(self.residents),
            'actions': [item.as_dict() for item in self.actions],
        }


class Workflow:
    """读取来源并计算所有动作状态。"""

    def __init__(
        self,
        data: SourceData,
        confirmations: Iterable[ConfirmationReceipt] | None = None,
        provider_receipts: Iterable[ProviderReceipt] | None = None,
        credentials: Iterable[CredentialRevision] | None = None,
        through: int | None = None,
        now: int | None = None,
    ):
        self._data = data
        self.through = through
        self._extra_confirmations = list(confirmations or [])
        self._extra_provider = list(provider_receipts or [])
        self._extra_credentials = list(credentials or [])
        self.now = self._infer_now() if now is None else now
        self._load()

    # ------------------------------------------------------------------ 载入
    def _included(self, row: Mapping[str, Any]) -> bool:
        return self.through is None or row['seq'] <= self.through

    def _load(self) -> None:
        self.books: dict[str, DraftBook] = {}
        for row in self._data.drafts:
            if not self._included(row):
                continue
            revision = DraftRevision.from_record(row)
            self.books.setdefault(revision.draft, DraftBook(revision.draft)).add(revision)

        self.credentials: list[CredentialRevision] = [
            CredentialRevision.from_record(row)
            for row in self._data.credentials
            if self._included(row)
        ]
        self.credentials.extend(self._extra_credentials)
        self.credentials.sort(key=lambda item: (item.effective, item.rev, item.seq))

        self.source_confirmations: list[ConfirmationReceipt] = [
            ConfirmationReceipt.from_record(row)
            for row in self._data.confirmations
            if self._included(row)
        ]
        # 已到达但尚未发生的确认时刻不能提前当作同意使用。
        self.confirmations: list[ConfirmationReceipt] = sorted(
            [
                item
                for item in [*self.source_confirmations, *self._extra_confirmations]
                if item.confirmed_at <= self.now
            ],
            key=lambda item: (item.confirmed_at, item.seq),
        )

        self.provider_receipts: list[ProviderReceipt] = []
        for row in self._data.provider:
            if not self._included(row):
                continue
            receipt = ProviderReceipt.from_record(row)
            # 已发生时刻晚于观察时刻的回执还不能作为事实使用。
            if receipt.executed is not None and receipt.executed > self.now:
                continue
            self.provider_receipts.append(receipt)
        self.provider_receipts.extend(
            item
            for item in self._extra_provider
            if item.executed is None or item.executed <= self.now
        )
        # 同一回执可能同时来自来源与合成办理方索引，按内容去重。
        unique: dict[tuple, ProviderReceipt] = {}
        for receipt in self.provider_receipts:
            unique.setdefault(
                (receipt.seq, receipt.ref, receipt.state, receipt.executed), receipt
            )
        self.provider_receipts = sorted(unique.values(), key=lambda item: item.seq)

        self._provider_book = self._group_provider(self.provider_receipts)
        self._build_views()

    def _infer_now(self) -> int:
        """未显式给出观察时刻时，取全部已到达事实的最晚时刻。"""
        moments = [0]
        for row in self._data.confirmations:
            if not self._included(row):
                continue
            receipt = ConfirmationReceipt.from_record(row)
            moments.extend((receipt.confirmed_at, receipt.expires))
        moments.extend(item.confirmed_at for item in self._extra_confirmations)
        moments.extend(item.expires for item in self._extra_confirmations)
        for row in self._data.credentials:
            if self._included(row):
                moments.append(CredentialRevision.from_record(row).effective)
        for row in self._data.provider:
            if self._included(row):
                executed = row.get('executed')
                if type(executed) is int:
                    moments.append(executed)
        moments.extend(
            item.executed
            for item in self._extra_provider
            if item.executed is not None
        )
        return max(moments)

    # ------------------------------------------------------- 办理方参考号合并
    def _draft_for_request(self, action: str, draft_rev: int) -> str | None:
        matches = [
            book.draft
            for book in self.books.values()
            if book.has_revision(draft_rev)
            and book.revision(draft_rev) is not None
            and book.revision(draft_rev).intent(action) is not None
        ]
        if len(matches) == 1:
            return matches[0]
        return None

    def _group_provider(
        self, receipts: Sequence[ProviderReceipt]
    ) -> dict[str, dict[str, Any]]:
        grouped: dict[str, list[ProviderReceipt]] = {}
        for receipt in receipts:
            grouped.setdefault(receipt.ref, []).append(receipt)

        book: dict[str, dict[str, Any]] = {}
        for ref, rows in grouped.items():
            rows = sorted(rows, key=lambda item: (item.seq, item.origin))
            bindings = {(item.action, item.draft_rev) for item in rows}
            inconsistent = len(bindings) > 1
            action, draft_rev = rows[0].action, rows[0].draft_rev
            draft = self._draft_for_request(action, draft_rev)
            state = self._resolve_provider_state(rows)
            accepted_at = next(
                (
                    item.executed
                    for item in rows
                    if item.state in {EVIDENCE_RECEIVED, EVIDENCE_SETTLED}
                    and item.executed is not None
                ),
                None,
            )
            settled_at = next(
                (
                    item.executed
                    for item in rows
                    if item.state == EVIDENCE_SETTLED and item.executed is not None
                ),
                None,
            )
            awaiting_origin_at = next(
                (
                    item.executed
                    for item in rows
                    if item.state == EVIDENCE_AWAITING_ORIGIN and item.executed is not None
                ),
                None,
            )
            book[ref] = {
                'ref': ref,
                'draft': draft,
                'action': action,
                'draft_rev': draft_rev,
                'state': state,
                'accepted_at': accepted_at,
                'settled_at': settled_at,
                'awaiting_origin_at': awaiting_origin_at,
                'receipts': tuple(rows),
                'inconsistent': inconsistent,
            }
        return book

    @staticmethod
    def _resolve_provider_state(rows: Sequence[ProviderReceipt]) -> str:
        """合并同一参考号的历史回执。

        一经受理或到账，之后即使出现 "暂时不可查询"，也不能把真实办理结果
        抹掉；只有此前从未受理时，才退回到 unknown / absent。
        """
        states = {item.state for item in rows}
        # 已受理/到账/等待原业务台是最强的既成事实，按到账 > 受理 > 等待排序。
        for candidate in (EVIDENCE_SETTLED, EVIDENCE_RECEIVED, EVIDENCE_AWAITING_ORIGIN):
            if candidate in states:
                return candidate
        if EVIDENCE_ABSENT in states and EVIDENCE_UNKNOWN in states:
            # 同一参考号既有 "确认没有执行" 又有 "暂时不可查询"：以后到的为准。
            last = max(
                (item for item in rows if item.state in {EVIDENCE_ABSENT, EVIDENCE_UNKNOWN}),
                key=lambda item: item.seq,
            )
            return last.state
        if EVIDENCE_ABSENT in states:
            return EVIDENCE_ABSENT
        if EVIDENCE_UNKNOWN in states:
            return EVIDENCE_UNKNOWN
        return EVIDENCE_CONFLICT

    # ------------------------------------------------------------- 确认核对
    def _credential_state_at(self, credential: str, resident: str, at: int) -> str | None:
        candidates = [
            item
            for item in self.credentials
            if item.credential == credential
            and item.resident == resident
            and item.effective <= at
        ]
        if not candidates:
            return None
        latest = max(candidates, key=lambda item: (item.effective, item.rev, item.seq))
        return latest.state

    def _check_confirmation(
        self, book: DraftBook, action: str, receipt: ConfirmationReceipt
    ) -> ConfirmationCheck:
        current = book.current
        current_intent = current.intent(action)

        if receipt.resident != book.resident:
            return ConfirmationCheck(
                receipt=receipt,
                disposition=CONFIRM_WRONG_RESIDENT,
                detail='确认回执的居民与草稿不符',
            )
        if receipt.result not in {'confirmed', 'refused'}:
            return ConfirmationCheck(
                receipt=receipt,
                disposition=CONFIRM_UNKNOWN_RESULT,
                detail='认证端回执不是已核实的确认或拒绝结果',
            )
        if receipt.draft_rev in book.conflicted_revisions:
            return ConfirmationCheck(
                receipt=receipt,
                disposition=CONFIRM_UNBOUND,
                detail='同一草稿修订出现不同内容，回执无法绑定到确定内容',
            )
        bound = book.revision(receipt.draft_rev)
        if bound is None:
            return ConfirmationCheck(
                receipt=receipt,
                disposition=CONFIRM_UNBOUND,
                detail='回执所指的草稿修订尚未到达或不存在',
            )
        bound_intent = bound.intent(action)
        if bound_intent is None:
            return ConfirmationCheck(
                receipt=receipt,
                disposition=CONFIRM_UNBOUND,
                detail='回执所指修订中没有该动作',
            )
        bound_fp = bound.content_fingerprint(action)
        bound_req = bound.requirements_fingerprint(action)
        bound_content = key_content(bound_intent)
        check = lambda disposition, detail: ConfirmationCheck(  # noqa: E731
            receipt=receipt,
            disposition=disposition,
            detail=detail,
            bound_revision=bound.rev,
            bound_content=bound_content,
            bound_content_fingerprint=bound_fp,
            bound_requirements_fingerprint=bound_req,
        )

        if current_intent is None:
            return check(CONFIRM_STALE_CONTENT, '当前修订已没有该动作')
        if bound_fp != current.content_fingerprint(action):
            return check(CONFIRM_STALE_CONTENT, '认证后业务内容已变化，不能代表对当前内容的同意')
        if bound_req != current.requirements_fingerprint(action):
            return check(CONFIRM_STALE_REQUIREMENTS, '认证后办理要求已变化，需按当前要求重做')

        if receipt.result == 'refused':
            # 拒绝不构成同意，也不会因为凭据随后失效或确认过期而变成可执行；
            # 只要针对的是当前内容，就保留这项明确表态。
            return check(CONFIRM_REFUSED, '居民已拒绝该内容')
        credential_state = self._credential_state_at(
            receipt.credential, receipt.resident, receipt.confirmed_at
        )
        if credential_state != 'active':
            return check(
                CONFIRM_CREDENTIAL_INACTIVE,
                '认证时该通行密钥登记已不是 active，确认不能用于办理',
            )
        if self.now > receipt.expires:
            return check(CONFIRM_EXPIRED, '确认已过期')
        return check(CONFIRM_APPLICABLE, '确认有效，且与当前业务内容一致')

    def _checks_for(self, book: DraftBook, action: str) -> tuple[ConfirmationCheck, ...]:
        return tuple(
            self._check_confirmation(book, action, receipt)
            for receipt in self.confirmations
            if receipt.resident == book.resident and receipt.action == action
        )

    def _decision(
        self, checks: Sequence[ConfirmationCheck]
    ) -> ConfirmationCheck | None:
        """从绑定当前内容的回执中选出当前决定。

        内容已变化的旧回执不参与当前内容的决定。只有“有效确认”和“明确拒绝”
        能表达当事人当前意愿；过期或凭据失效的回执既不构成同意，也抹不掉
        更早的拒绝。若没有这两种表态，则返回最近一条相关回执用于展示。
        """
        current_content = [
            item
            for item in checks
            if item.disposition
            in {
                CONFIRM_APPLICABLE,
                CONFIRM_REFUSED,
                CONFIRM_EXPIRED,
                CONFIRM_CREDENTIAL_INACTIVE,
            }
        ]
        if not current_content:
            return None
        current_content.sort(key=lambda item: (item.receipt.confirmed_at, item.receipt.seq))
        expressive = [
            item
            for item in current_content
            if item.disposition in {CONFIRM_APPLICABLE, CONFIRM_REFUSED}
        ]
        if expressive:
            return expressive[-1]
        return current_content[-1]

    # ------------------------------------------------------------ 请求判断
    def _requests_for(self, book: DraftBook, action: str) -> tuple[RequestView, ...]:
        views: list[RequestView] = []
        for entry in self._provider_book.values():
            if entry['action'] != action:
                continue
            # 参考号只绑定已经到达的草稿事实；动作号在其他草稿中也会复用，
            # 因此不能把别家草稿的回执并进来。
            if entry['draft'] is None:
                continue
            if entry['draft'] != book.draft:
                continue
            bound_fp: str | None = None
            bound_draft = entry['draft']
            if (
                bound_draft is not None
                and book.has_revision(entry['draft_rev'])
                and entry['draft_rev'] not in book.conflicted_revisions
                and book.revision(entry['draft_rev']) is not None
                and book.revision(entry['draft_rev']).intent(action) is not None
            ):
                bound_fp = book.revision(entry['draft_rev']).content_fingerprint(action)
            current_fp = (
                book.current.content_fingerprint(action)
                if book.current.intent(action) is not None
                else None
            )
            views.append(
                RequestView(
                    ref=entry['ref'],
                    state=entry['state'] if not entry['inconsistent'] else EVIDENCE_CONFLICT,
                    bound_draft=bound_draft,
                    bound_revision=entry['draft_rev'] if bound_draft else None,
                    bound_content_fingerprint=bound_fp,
                    matches_current_content=bound_fp is not None and bound_fp == current_fp,
                    accepted_at=entry['accepted_at'],
                    settled_at=entry['settled_at'],
                    awaiting_origin_at=entry['awaiting_origin_at'],
                    receipts=entry['receipts'],
                    inconsistent=entry['inconsistent'] or bound_draft is None,
                )
            )
        return tuple(sorted(views, key=lambda item: item.ref))

    def _aggregate_evidence(
        self, requests: Sequence[RequestView]
    ) -> tuple[str, tuple[str, ...]]:
        if not requests:
            return EVIDENCE_NONE, ()
        if any(item.inconsistent for item in requests):
            return EVIDENCE_CONFLICT, tuple(item.ref for item in requests)
        if any(item.state == EVIDENCE_CONFLICT for item in requests):
            return EVIDENCE_CONFLICT, tuple(item.ref for item in requests)
        if any(item.state == EVIDENCE_RECEIVED for item in requests) and any(
            item.state == EVIDENCE_SETTLED for item in requests
        ):
            return EVIDENCE_CONFLICT, tuple(item.ref for item in requests)
        settled = [item for item in requests if item.state == EVIDENCE_SETTLED]
        if settled:
            return EVIDENCE_SETTLED, tuple(item.ref for item in settled)
        received = [item for item in requests if item.state == EVIDENCE_RECEIVED]
        if received:
            return EVIDENCE_RECEIVED, tuple(item.ref for item in received)
        awaiting = [item for item in requests if item.state == EVIDENCE_AWAITING_ORIGIN]
        if awaiting:
            return EVIDENCE_AWAITING_ORIGIN, tuple(item.ref for item in awaiting)
        unknown = [item for item in requests if item.state == EVIDENCE_UNKNOWN]
        if unknown:
            return EVIDENCE_UNKNOWN, tuple(item.ref for item in unknown)
        absent = [item for item in requests if item.state == EVIDENCE_ABSENT]
        if absent:
            return EVIDENCE_ABSENT, tuple(item.ref for item in absent)
        return EVIDENCE_CONFLICT, tuple(item.ref for item in requests)

    def _build_action(self, book: DraftBook, action: str) -> ActionView:
        checks = self._checks_for(book, action)
        decision = self._decision(checks)
        requests = self._requests_for(book, action)
        evidence, inquiry_refs = self._aggregate_evidence(requests)
        current = book.current
        intent = current.intent(action)
        conflicted = current.rev in book.conflicted_revisions

        valid = decision is not None and decision.applies
        refused = decision is not None and decision.disposition == CONFIRM_REFUSED
        if decision is None:
            confirmation_reason = '尚无针对当前内容的确认'
        else:
            confirmation_reason = decision.detail

        boundary = current.handover
        handovers = book.handovers_containing(action)
        desks = book.desks_containing(action)
        current_fp = current.content_fingerprint(action) if intent is not None else None
        current_requirements_fp = (
            current.requirements_fingerprint(action) if intent is not None else None
        )
        current_content = key_content(intent) if intent is not None else None
        current_summary = content_summary(intent) if intent is not None else None

        status = NEEDS_CONFIRMATION
        needs_reconfirmation = True
        can_execute = False
        resume_ref: str | None = None
        reason = 'missing_confirmation'
        message = '当前内容还没有有效确认，需要本人重新确认。'

        if conflicted:
            status = CONTENT_CONFLICT
            needs_reconfirmation = True
            reason = 'content_conflict'
            message = '同一草稿修订出现了不同内容，不能套用旧确认，需要按当前内容重新发起确认。'
        elif intent is None:
            status = REMOVED
            needs_reconfirmation = False
            reason = 'removed'
            message = '当前修订已不包含该动作，不再发起办理，但保留原办理参考号的查询入口。'
        elif evidence == EVIDENCE_CONFLICT:
            status = PAUSED_CONFLICT
            needs_reconfirmation = not valid
            reason = 'provider_conflict'
            message = '同一动作存在互相矛盾的办理结果，需先查清原动作去向，暂停发起新动作。'
        elif evidence == EVIDENCE_SETTLED:
            settled_current = any(
                item.state == EVIDENCE_SETTLED and item.matches_current_content
                for item in requests
            )
            if settled_current:
                status = COMPLETED
                needs_reconfirmation = False
                reason = 'settled'
                message = '办理方已兑现到账，确认对应的就是当前内容。'
            else:
                status = RESOLVED_ORIGINAL
                # 原请求虽然已经兑现，但当前内容并没有执行；如居民仍要办理
                # 新内容，必须由本人针对当前内容重新确认，窗口不能自动续办。
                needs_reconfirmation = not valid
                reason = 'settled_original_content'
                message = (
                    '原确认对应的请求已由办理方兑现；之后更改的内容没有执行，'
                    '不会自动创建第二笔。窗口可凭原办理参考号查清去向，'
                    '但不能把原动作转到新账户。'
                )
        elif evidence == EVIDENCE_RECEIVED:
            received_current = any(
                item.state == EVIDENCE_RECEIVED and item.matches_current_content
                for item in requests
            )
            if received_current:
                status = ACCEPTED
                needs_reconfirmation = False
                reason = 'accepted'
                message = '办理方已受理，正在等待到账；重新确认不会产生第二笔请求。'
            else:
                status = PAUSED_CONFLICT
                needs_reconfirmation = not valid
                reason = 'accepted_original_content'
                message = (
                    '原确认对应的请求已被受理，但不能把原动作转到新账户；'
                    '暂停发起可能冲突的新动作，保留原办理参考号查询。'
                )
        elif evidence == EVIDENCE_UNKNOWN:
            unknown_current = any(
                item.state == EVIDENCE_UNKNOWN and item.matches_current_content
                for item in requests
            )
            if unknown_current:
                status = AWAITING
                needs_reconfirmation = False
                reason = 'provider_unknown'
                message = '办理方暂时不可查询，可能仍在等待；不能当作确定没有执行，也不能重复发起。'
            else:
                status = PAUSED_CONFLICT
                needs_reconfirmation = not valid
                reason = 'unknown_original_content'
                message = (
                    '原动作在办理方的去向尚不可查询，不能转到新账户或另起一笔；'
                    '保留查询入口并暂停新动作。'
                )
        elif evidence == EVIDENCE_AWAITING_ORIGIN:
            awaiting_current = any(
                item.state == EVIDENCE_AWAITING_ORIGIN and item.matches_current_content
                for item in requests
            )
            if awaiting_current:
                status = AWAITING
                needs_reconfirmation = False
                reason = 'awaiting_origin'
                message = (
                    '撤回请求已送达，正在等待原业务台确认；受理与到账是不同状态，'
                    '在查清之前不能另起一笔。'
                )
            else:
                status = PAUSED_CONFLICT
                needs_reconfirmation = not valid
                reason = 'awaiting_origin_original_content'
                message = (
                    '撤回请求仍在等待原业务台确认，且与当前内容不一致；'
                    '不能转到新账户或重复发起，保留原参考号查询。'
                )
        elif evidence == EVIDENCE_ABSENT:
            if valid:
                status = READY
                needs_reconfirmation = False
                can_execute = True
                reason = 'resume_absent'
                absent_current = [
                    item
                    for item in requests
                    if item.state == EVIDENCE_ABSENT and item.matches_current_content
                ]
                resume_ref = absent_current[0].ref if absent_current else None
                message = (
                    '办理方确认没有执行，且原确认仍适用于当前内容，可以接续原请求。'
                    if resume_ref
                    else '办理方确认没有执行，当前确认有效，可以按当前内容重新准备请求。'
                )
            elif refused:
                status = REFUSED
                needs_reconfirmation = True
                reason = 'refused'
                message = '居民已拒绝当前内容，不能接续；如另有意愿需重新确认。'
            else:
                status = NEEDS_CONFIRMATION
                needs_reconfirmation = True
                reason = 'absent_needs_confirmation'
                message = '办理方确认没有执行，但原确认已过期或已不适用，需本人按当前内容重新确认。'
        else:  # 没有办理方请求
            if valid:
                status = READY
                needs_reconfirmation = False
                can_execute = True
                reason = 'ready'
                message = '确认有效并与当前内容一致，可以准备执行。'
            elif refused:
                status = REFUSED
                needs_reconfirmation = True
                reason = 'refused'
                message = '居民已拒绝当前内容；如另有意愿需重新确认。'
            else:
                status = NEEDS_CONFIRMATION
                needs_reconfirmation = True
                reason = 'missing_confirmation'
                message = f'{confirmation_reason}，需要本人重新确认。'

        return ActionView(
            resident=book.resident or '',
            draft=book.draft,
            action=action,
            type=intent.type if intent is not None else None,
            current_rev=current.rev,
            current_content=current_content,
            current_summary=current_summary,
            current_content_fingerprint=current_fp,
            current_requirements_fingerprint=current_requirements_fp,
            handover=boundary,
            handovers=handovers,
            desks=desks,
            status=status,
            evidence=evidence,
            needs_reconfirmation=needs_reconfirmation,
            can_execute=can_execute,
            confirmation=decision,
            confirmation_history=checks,
            requests=requests,
            inquiry_refs=inquiry_refs,
            resume_ref=resume_ref,
            reason=reason,
            message=message,
            current_revision_conflicted=conflicted,
        )

    def _build_views(self) -> None:
        self.actions: list[ActionView] = []
        for draft in sorted(self.books):
            book = self.books[draft]
            for action in book.action_ids():
                self.actions.append(self._build_action(book, action))
        self._by_scope = {item.scope_key: item for item in self.actions}

    # ------------------------------------------------------------------ 查询
    def action_view(self, draft: str, action: str) -> ActionView | None:
        book = self.books.get(draft)
        if book is None:
            return None
        return self._by_scope.get((book.resident or '', draft, action))

    def intent_exists(self, draft: str, action: str) -> bool:
        book = self.books.get(draft)
        return book is not None and action in book.action_ids()

    def resident_actions(self, resident: str) -> tuple[ActionView, ...]:
        return tuple(item for item in self.actions if item.resident == resident)

    def handover_view(self, handover: str) -> HandoverView | None:
        actions = tuple(item for item in self.actions if handover in item.handovers)
        if not actions:
            return None
        return HandoverView(
            handover=handover,
            drafts=tuple(sorted({item.draft for item in actions})),
            desks=tuple(sorted({desk for item in actions for desk in item.desks})),
            residents=tuple(sorted({item.resident for item in actions})),
            actions=actions,
        )

    def handovers(self) -> tuple[HandoverView, ...]:
        names = sorted({name for item in self.actions for name in item.handovers})
        return tuple(
            view for name in names if (view := self.handover_view(name)) is not None
        )

    def actions_for_draft(self, draft: str) -> tuple[ActionView, ...]:
        return tuple(item for item in self.actions if item.draft == draft)
