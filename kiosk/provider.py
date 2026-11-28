"""退费办理方的合成回执。

办理方只接受“动作 + 内容 + 当前确认”都已确定的请求，并用参考号保持幂等：

* ``received`` 是受理，``settled`` 是到账，两者不能互相替代；
* 撤回可能停在 ``awaiting_origin``，等待原业务台确认；
* 已受理或去向未知时，换账户重新准备会冲突，同一内容重新确认也不会
  自动生成第二笔；
* 只有办理方明确报出 ``absent``，同一参考号才可以接续。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

from .model import ProviderReceipt

# 办理方状态
UNKNOWN = 'unknown'
ABSENT = 'absent'
RECEIVED = 'received'
SETTLED = 'settled'
AWAITING_ORIGIN = 'awaiting_origin'


class ProviderError(RuntimeError):
    """办理方拒绝请求。"""


@dataclass
class ProviderRequest:
    ref: str
    action: str
    draft: str | None
    draft_rev: int
    content_fingerprint: str | None
    type: str
    state: str
    executed: int | None
    receipts: list[ProviderReceipt] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return self.state in {UNKNOWN, RECEIVED, SETTLED, AWAITING_ORIGIN}

    @property
    def may_have_executed(self) -> bool:
        return self.state in {UNKNOWN, RECEIVED, SETTLED, AWAITING_ORIGIN}


class SyntheticProvider:
    """按来源回执初始化、可继续记录合成回执的办理方。"""

    def __init__(
        self,
        requests: Iterable[ProviderRequest] = (),
        next_seq: int = 1000,
        ref_prefix: str = 'req',
    ):
        self._requests: dict[str, ProviderRequest] = {}
        for request in requests:
            self._requests[request.ref] = request
        self._next_seq = next_seq
        self._ref_counter = 0
        self._ref_prefix = ref_prefix

    # ------------------------------------------------------------- 查询
    def request(self, ref: str) -> ProviderRequest:
        try:
            return self._requests[ref]
        except KeyError as error:
            raise ProviderError(f'未知办理参考号 {ref}') from error

    def find(self, action: str, draft: str | None) -> tuple[ProviderRequest, ...]:
        return tuple(
            item
            for item in self._requests.values()
            if item.action == action and (draft is None or item.draft == draft)
        )

    def receipts(self) -> tuple[ProviderReceipt, ...]:
        rows = [receipt for item in self._requests.values() for receipt in item.receipts]
        return tuple(sorted(rows, key=lambda item: item.seq))

    def _record(
        self,
        request: ProviderRequest,
        state: str,
        at: int | None,
        origin: str = 'synthetic',
    ) -> ProviderReceipt:
        receipt = ProviderReceipt(
            seq=self._next_seq,
            ref=request.ref,
            action=request.action,
            draft_rev=request.draft_rev,
            state=state,
            executed=at if state in {RECEIVED, SETTLED, AWAITING_ORIGIN} else None,
            origin=origin,
        )
        self._next_seq += 1
        request.receipts.append(receipt)
        request.state = state
        if state in {RECEIVED, SETTLED, AWAITING_ORIGIN}:
            request.executed = at
        return receipt

    # ------------------------------------------------------------- 发起
    def submit(
        self,
        action: str,
        draft: str,
        draft_rev: int,
        content_fingerprint: str,
        action_type: str,
        at: int,
    ) -> ProviderReceipt:
        """为一项已确认的动作准备办理请求。

        同一动作若已有受理、到账或去向未知的请求，绝不新建第二笔：
        内容相同会提示使用原参考号查询，内容不同会拒绝转向新账户。
        """
        existing = [item for item in self.find(action, draft) if item.active]
        if existing:
            request = existing[0]
            raise ProviderError(
                f'动作 {action} 已有参考号 {request.ref}（{request.state}），'
                '不能重复发起或转到新内容'
            )
        absent = [item for item in self.find(action, draft) if item.state == ABSENT]
        if absent and absent[0].content_fingerprint == content_fingerprint:
            return self.resume(absent[0].ref, at, action_type)
        self._ref_counter += 1
        ref = f'{self._ref_prefix}-{draft}-{self._ref_counter}'
        request = ProviderRequest(
            ref=ref,
            action=action,
            draft=draft,
            draft_rev=draft_rev,
            content_fingerprint=content_fingerprint,
            type=action_type,
            state=RECEIVED,
            executed=None,
        )
        self._requests[ref] = request
        initial = AWAITING_ORIGIN if action_type == 'withdraw' else RECEIVED
        return self._record(request, initial, at)

    def resume(self, ref: str, at: int, action_type: str | None = None) -> ProviderReceipt:
        """在办理方确认没有执行后，接续同一参考号。"""
        request = self.request(ref)
        if request.state != ABSENT:
            raise ProviderError(f'参考号 {ref} 当前为 {request.state}，不能接续')
        initial = AWAITING_ORIGIN if (action_type or request.type) == 'withdraw' else RECEIVED
        return self._record(request, initial, at)

    # ------------------------------------------------------------- 推进
    def advance(self, ref: str, state: str, at: int | None = None) -> ProviderReceipt:
        """合成演练中推进办理方状态（例如到账）。

        已受理或已到账是既成事实，不能被之后的 ``unknown`` / ``absent`` 抹掉；
        复核发现矛盾时应保留原受理并人工查清，而不是改写历史。
        """
        request = self.request(ref)
        if state not in {UNKNOWN, ABSENT, RECEIVED, SETTLED, AWAITING_ORIGIN}:
            raise ProviderError(f'未知办理方状态 {state}')
        if request.state in {RECEIVED, SETTLED} and state in {UNKNOWN, ABSENT, AWAITING_ORIGIN}:
            raise ProviderError(
                f'参考号 {ref} 已{request.state}，不能改写成 {state}；原受理结果必须保留'
            )
        return self._record(request, state, at, origin='synthetic')

    def report_unknown(self, ref: str) -> ProviderReceipt:
        """暂时不可查询；不改变此前已记录的真实受理或到账。"""
        request = self.request(ref)
        if request.state in {RECEIVED, SETTLED}:
            raise ProviderError('已受理或已到账的结果不能被暂时不可查询覆盖')
        return self._record(request, UNKNOWN, None)

    def inquire(self, ref: str) -> ProviderRequest:
        return self.request(ref)
