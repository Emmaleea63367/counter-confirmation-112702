"""终端、认证端与办理方回执的领域模型。

本模块只负责把来源记录解析成不可变对象，并给出稳定的内容指纹。
业务判断在 :mod:`kiosk.workflow` 与 :mod:`kiosk.authority` 中完成。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Mapping

from source_records import SOURCES, read_source


class SourceFormatError(ValueError):
    """来源记录不符合约定的结构。"""


def canonical(value: Any) -> str:
    """生成跨进程稳定的 JSON 表示。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def fingerprint(value: Any) -> str:
    """对规范化内容取短摘要，用作确认与请求的绑定键。"""
    return hashlib.sha256(canonical(value).encode('utf-8')).hexdigest()[:20]


def _require(row: Mapping[str, Any], name: str, kind: type, source: str) -> Any:
    if name not in row:
        raise SourceFormatError(f'{source} 记录缺少字段 {name}')
    value = row[name]
    if kind is int and type(value) is not int:  # bool 不应被当作整数
        raise SourceFormatError(f'{source} 字段 {name} 应为整数')
    if kind is str and not isinstance(value, str):
        raise SourceFormatError(f'{source} 字段 {name} 应为字符串')
    if kind is dict and not isinstance(value, dict):
        raise SourceFormatError(f'{source} 字段 {name} 应为对象')
    if kind is list and not isinstance(value, list):
        raise SourceFormatError(f'{source} 字段 {name} 应为数组')
    return value


@dataclass(frozen=True)
class Intent:
    """草稿中一个待办理动作。"""

    id: str
    type: str
    raw: Mapping[str, Any]

    @classmethod
    def from_record(cls, row: Mapping[str, Any], source: str) -> 'Intent':
        if not isinstance(row, dict):
            raise SourceFormatError(f'{source} 的动作应为对象')
        return cls(
            id=_require(row, 'id', str, source),
            type=_require(row, 'type', str, source),
            raw=dict(row),
        )

    @property
    def account(self) -> str | None:
        value = self.raw.get('account')
        return value if isinstance(value, str) else None

    @property
    def amount(self) -> int | None:
        value = self.raw.get('amount')
        return value if type(value) is int else None

    @property
    def request(self) -> str | None:
        value = self.raw.get('request')
        return value if isinstance(value, str) else None

    def content_payload(self, resident: str, draft: str) -> dict[str, Any]:
        """绑定到本人的动作内容；不含终端、交接编号等路由信息。"""
        payload = {key: value for key, value in self.raw.items() if key != 'id'}
        payload.update({'resident': resident, 'draft': draft, 'action': self.id})
        return payload

    def content_fingerprint(self, resident: str, draft: str) -> str:
        return fingerprint(self.content_payload(resident, draft))


@dataclass(frozen=True)
class DraftRevision:
    """本地业务台交付的一版草稿。

    同一草稿可能由不同终端重复交付；终端与交接编号不进入内容指纹，
    因此换终端续办不会改变居民当时确认的内容。
    """

    draft: str
    rev: int
    resident: str
    desk: str
    handover: str
    intents: tuple[Intent, ...]
    raw: Mapping[str, Any] = field(repr=False, compare=False)
    seq: int = field(repr=False, compare=False)

    @classmethod
    def from_record(cls, row: Mapping[str, Any], source: str = 'drafts') -> 'DraftRevision':
        intents = _require(row, 'intents', list, source)
        return cls(
            draft=_require(row, 'draft', str, source),
            rev=_require(row, 'rev', int, source),
            resident=_require(row, 'resident', str, source),
            desk=_require(row, 'desk', str, source),
            handover=_require(row, 'handover', str, source),
            intents=tuple(Intent.from_record(item, source) for item in intents),
            raw=dict(row),
            seq=_require(row, 'seq', int, source),
        )

    def intent(self, action: str) -> Intent | None:
        for intent in self.intents:
            if intent.id == action:
                return intent
        return None

    def action_ids(self) -> tuple[str, ...]:
        return tuple(intent.id for intent in self.intents)

    def content_fingerprint(self, action: str) -> str:
        intent = self.intent(action)
        if intent is None:
            raise KeyError(f'{self.draft} rev{self.rev} 没有动作 {action}')
        return intent.content_fingerprint(self.resident, self.draft)

    def content_payload(self, action: str) -> dict[str, Any]:
        intent = self.intent(action)
        if intent is None:
            raise KeyError(f'{self.draft} rev{self.rev} 没有动作 {action}')
        return intent.content_payload(self.resident, self.draft)

    def requirements_fingerprint(self, action: str) -> str:
        """办理要求指纹。

        更换终端或交接编号不属于办理要求变化；草稿或动作上显式给出的
        ``requirements`` 以及确认方式才会改变该指纹。
        """
        intent = self.intent(action)
        if intent is None:
            raise KeyError(f'{self.draft} rev{self.rev} 没有动作 {action}')
        requirements = self.raw.get('requirements', {})
        action_requirements = intent.raw.get('requirements', {})
        payload = {
            'resident': self.resident,
            'draft': self.draft,
            'action': intent.id,
            'type': intent.type,
            'confirmation': 'registered_passkey',
            'requirements': requirements,
            'action_requirements': action_requirements,
        }
        return fingerprint(payload)


@dataclass(frozen=True)
class CredentialRevision:
    """认证端登记的通行密钥修订。"""

    credential: str
    resident: str
    rev: int
    state: str
    effective: int
    seq: int

    @classmethod
    def from_record(cls, row: Mapping[str, Any], source: str = 'credentials') -> 'CredentialRevision':
        return cls(
            credential=_require(row, 'credential', str, source),
            resident=_require(row, 'resident', str, source),
            rev=_require(row, 'rev', int, source),
            state=_require(row, 'state', str, source),
            effective=_require(row, 'effective', int, source),
            seq=_require(row, 'seq', int, source),
        )

    @property
    def active(self) -> bool:
        return self.state == 'active'


@dataclass(frozen=True)
class ConfirmationReceipt:
    """认证端返回的已核验确认回执。

    认证端只说明身份、凭据登记、挑战与认证时刻；业务内容由服务端在
    挑战登记时绑定，绝不能把一条登录成功当作对某个动作的同意。
    """

    seq: int
    challenge: str
    resident: str
    credential: str
    action: str
    draft_rev: int
    result: str
    confirmed_at: int
    expires: int
    origin: str = 'source'

    @classmethod
    def from_record(
        cls, row: Mapping[str, Any], source: str = 'confirmations', origin: str = 'source'
    ) -> 'ConfirmationReceipt':
        return cls(
            seq=_require(row, 'seq', int, source),
            challenge=_require(row, 'challenge', str, source),
            resident=_require(row, 'resident', str, source),
            credential=_require(row, 'credential', str, source),
            action=_require(row, 'action', str, source),
            draft_rev=_require(row, 'draft_rev', int, source),
            result=_require(row, 'result', str, source),
            confirmed_at=_require(row, 'confirmed_at', int, source),
            expires=_require(row, 'expires', int, source),
            origin=origin,
        )

    def as_record(self) -> dict[str, Any]:
        return {
            'seq': self.seq,
            'challenge': self.challenge,
            'resident': self.resident,
            'credential': self.credential,
            'action': self.action,
            'draft_rev': self.draft_rev,
            'result': self.result,
            'confirmed_at': self.confirmed_at,
            'expires': self.expires,
        }


@dataclass(frozen=True)
class ProviderReceipt:
    """办理方回执。

    ``unknown`` 表示暂时不可查询，``absent`` 表示已确认没有执行；
    ``received`` 是受理，``settled`` 是到账/兑现，两者含义不同。
    """

    seq: int
    ref: str
    action: str
    draft_rev: int
    state: str
    executed: int | None
    origin: str = 'source'

    @classmethod
    def from_record(
        cls, row: Mapping[str, Any], source: str = 'provider', origin: str = 'source'
    ) -> 'ProviderReceipt':
        executed = row.get('executed')
        if executed is not None and type(executed) is not int:
            raise SourceFormatError(f'{source} 字段 executed 应为整数或 null')
        return cls(
            seq=_require(row, 'seq', int, source),
            ref=_require(row, 'ref', str, source),
            action=_require(row, 'action', str, source),
            draft_rev=_require(row, 'draft_rev', int, source),
            state=_require(row, 'state', str, source),
            executed=executed,
            origin=origin,
        )

    def as_record(self) -> dict[str, Any]:
        return {
            'seq': self.seq,
            'ref': self.ref,
            'action': self.action,
            'draft_rev': self.draft_rev,
            'state': self.state,
            'executed': self.executed,
        }


@dataclass
class SourceData:
    """一次读入的四类原始记录。"""

    drafts: list[dict[str, Any]]
    credentials: list[dict[str, Any]]
    confirmations: list[dict[str, Any]]
    provider: list[dict[str, Any]]


def read_all(directory: Path = SOURCES) -> SourceData:
    """读取全部来源；序号必须在全局唯一。"""
    seen: dict[int, str] = {}
    rows: dict[str, list[dict[str, Any]]] = {}
    for name in ('drafts', 'credentials', 'confirmations', 'provider'):
        rows[name] = []
        for row in read_source(name, directory):
            seq = row['seq']
            if seq in seen:
                raise SourceFormatError(
                    f'到达序号 {seq} 同时出现在 {seen[seq]} 与 {name}'
                )
            seen[seq] = name
            rows[name].append(row)
    return SourceData(
        drafts=rows['drafts'],
        credentials=rows['credentials'],
        confirmations=rows['confirmations'],
        provider=rows['provider'],
    )


def iter_records(data: SourceData) -> Iterator[tuple[str, dict[str, Any]]]:
    """按来源分组产生记录，便于测试与排查。"""
    yield from (('drafts', row) for row in data.drafts)
    yield from (('credentials', row) for row in data.credentials)
    yield from (('confirmations', row) for row in data.confirmations)
    yield from (('provider', row) for row in data.provider)
