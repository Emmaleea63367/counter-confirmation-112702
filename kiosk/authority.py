"""居民本人确认与动作范围的权威判断。

两类事实严格分开：

* :class:`ChallengeRegistry` 登记“服务端准备让居民确认的具体内容”，认证回执
  只有与挑战登记的内容、居民和动作全部一致时才被绑定；一条登录成功本身不
  构成对任何业务内容的同意。
* :class:`ActionAuthority` 把确认收窄到单项动作：兑现一次即消耗，并清掉同一
  居民在本服务端留下的其它未兑现挑战，不会顺带放开另一件事，也不会给下一位
  居民留下可用会话。
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from typing import Any, Mapping

from .model import ConfirmationReceipt, canonical
from .workflow import CONFIRM_APPLICABLE, ActionView


class AuthorityError(RuntimeError):
    """调用方试图越过确认范围。"""


# 认证回执相对挑战登记的绑定结果
BIND_APPLICABLE = 'applicable'
BIND_REFUSED = 'refused'
BIND_EXPIRED = 'expired'
BIND_SCOPE_MISMATCH = 'scope_mismatch'
BIND_CONTENT_MISMATCH = 'content_mismatch'
BIND_REPLAYED = 'replayed'
BIND_UNKNOWN_CHALLENGE = 'unknown_challenge'


@dataclass
class Challenge:
    """一次待确认的具体业务内容。

    挑战只在服务端登记；居民设备只拿到挑战号和展示内容，不需要也不应拿到
    柜员的会话或替本人确认的能力。
    """

    challenge: str
    resident: str
    draft: str
    action: str
    draft_rev: int
    content: Mapping[str, Any]
    content_fingerprint: str
    requirements_fingerprint: str
    issued_at: int
    expires_at: int
    handover: str | None = None
    desk: str | None = None
    used_at: int | None = None
    used_by: int | None = None
    refused_at: int | None = None
    revoked_at: int | None = None

    @property
    def open(self) -> bool:
        return (
            self.used_at is None
            and self.refused_at is None
            and self.revoked_at is None
        )


class ChallengeRegistry:
    """服务端登记的确认挑战；内容在登记时固定。"""

    def __init__(self) -> None:
        self._challenges: dict[str, Challenge] = {}

    def issue(
        self,
        view: ActionView,
        issued_at: int,
        ttl: int = 5,
        handover: str | None = None,
        desk: str | None = None,
    ) -> Challenge:
        """为当前内容签发挑战；每次签发都生成新的随机挑战号。"""
        if view.current_content_fingerprint is None or view.current_content is None:
            raise AuthorityError('该动作没有当前内容，不能发起确认')
        if view.current_requirements_fingerprint is None:
            raise AuthorityError('该动作没有可比较的办理要求')
        challenge = Challenge(
            challenge=secrets.token_hex(8),
            resident=view.resident,
            draft=view.draft,
            action=view.action,
            draft_rev=view.current_rev,
            content=dict(view.current_content),
            content_fingerprint=view.current_content_fingerprint,
            requirements_fingerprint=view.current_requirements_fingerprint,
            issued_at=issued_at,
            expires_at=issued_at + ttl,
            handover=handover if handover is not None else view.handover,
            desk=desk,
        )
        self._challenges[challenge.challenge] = challenge
        return challenge

    def get(self, challenge: str) -> Challenge:
        try:
            return self._challenges[challenge]
        except KeyError as error:
            raise AuthorityError('未知确认挑战') from error

    def challenges_for(self, resident: str) -> tuple[Challenge, ...]:
        return tuple(
            item for item in self._challenges.values() if item.resident == resident
        )

    def bind(self, receipt: ConfirmationReceipt, view: ActionView, now: int) -> str:
        """把认证回执绑定到挑战登记的内容，不产生副作用。"""
        challenge = self._challenges.get(receipt.challenge)
        if challenge is None:
            return BIND_UNKNOWN_CHALLENGE
        if challenge.used_at is not None or challenge.revoked_at is not None:
            return BIND_REPLAYED
        if receipt.resident != challenge.resident or receipt.resident != view.resident:
            return BIND_SCOPE_MISMATCH
        if receipt.action != challenge.action or receipt.action != view.action:
            return BIND_SCOPE_MISMATCH
        if receipt.draft_rev != challenge.draft_rev:
            return BIND_CONTENT_MISMATCH
        if receipt.confirmed_at < challenge.issued_at:
            return BIND_CONTENT_MISMATCH
        if receipt.confirmed_at > challenge.expires_at or now > challenge.expires_at:
            return BIND_EXPIRED
        if receipt.result == 'refused':
            return BIND_REFUSED
        if receipt.result != 'confirmed':
            return BIND_CONTENT_MISMATCH
        if (
            view.current_content_fingerprint != challenge.content_fingerprint
            or view.current_requirements_fingerprint != challenge.requirements_fingerprint
            or canonical(view.current_content) != canonical(challenge.content)
        ):
            return BIND_CONTENT_MISMATCH
        return BIND_APPLICABLE

    def consume(self, receipt: ConfirmationReceipt) -> None:
        challenge = self.get(receipt.challenge)
        challenge.used_at = receipt.confirmed_at
        challenge.used_by = receipt.seq

    def record_refusal(self, receipt: ConfirmationReceipt) -> None:
        try:
            challenge = self.get(receipt.challenge)
        except AuthorityError:
            return
        challenge.refused_at = receipt.confirmed_at

    def revoke_open(self, resident: str, at: int, keep: str | None = None) -> tuple[str, ...]:
        """作废居民尚未兑现的挑战（可保留本次已兑现的那一个）。"""
        revoked: list[str] = []
        for challenge in self._challenges.values():
            if challenge.resident != resident or not challenge.open:
                continue
            if keep is not None and challenge.challenge == keep:
                continue
            challenge.revoked_at = at
            revoked.append(challenge.challenge)
        return tuple(revoked)


@dataclass
class ActionAuthority:
    """把一次确认兑现为且仅为一项动作。"""

    registry: ChallengeRegistry = field(default_factory=ChallengeRegistry)
    consumed: dict[tuple[str, str, str], int] = field(default_factory=dict)

    def authorize(self, view: ActionView, receipt: ConfirmationReceipt, now: int) -> str:
        """校验一次确认可以兑现；返回 ``authorized``。

        调用方应先确认办理方可以接续，再调用本方法；兑现完成后由
        :meth:`consume` 消耗。来源回执没有对应的服务端挑战，因此这里只核对
        回执与当前生效确认的一致性，挑战绑定在签发时已经完成。
        """
        if not view.can_execute:
            raise AuthorityError(f'{view.draft}/{view.action} 当前不可执行：{view.message}')
        if receipt.result != 'confirmed':
            raise AuthorityError('认证回执不是已核实的确认结果')
        if view.confirmation is None or view.confirmation.disposition != CONFIRM_APPLICABLE:
            raise AuthorityError('该动作没有对当前内容有效的确认')
        if view.confirmation.receipt.challenge != receipt.challenge:
            raise AuthorityError('回执与当前生效的确认不一致')
        scope = view.scope_key
        if scope in self.consumed:
            raise AuthorityError('该确认已用于兑现一次动作，不能再次使用')
        if receipt.challenge in self.registry._challenges:  # noqa: SLF001
            outcome = self.registry.bind(receipt, view, now)
            if outcome != BIND_APPLICABLE:
                raise AuthorityError(f'确认不能兑现：{outcome}')
        return 'authorized'

    def consume(self, view: ActionView, receipt: ConfirmationReceipt) -> None:
        """标记确认已被兑现，且仅用于这一项动作。"""
        scope = view.scope_key
        self.consumed[scope] = receipt.seq
        if receipt.challenge in self.registry._challenges:  # noqa: SLF001
            self.registry.consume(receipt)

    def revoke_sessions(self, resident: str, at: int, keep: str | None = None) -> tuple[str, ...]:
        """清掉居民在本服务端的未兑现挑战，避免下一位居民复用。"""
        return self.registry.revoke_open(resident, at, keep=keep)
