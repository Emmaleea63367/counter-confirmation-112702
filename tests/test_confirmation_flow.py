"""本人确认与办理接续的行为测试。

使用项目自带的合成来源，覆盖：

* 通行密钥停用与确认有效期；
* 确认只绑定认证时展示的业务内容，不把登录成功当作同意；
* 一项确认只兑现一项动作，换终端不改内容、也不留下可复用会话；
* 办理方 unknown / absent / received / settled 的区分与幂等；
* 柜员视图不出现认证材料，也不能替居民确认。
"""
from __future__ import annotations

import unittest

from kiosk.authority import AuthorityError, ChallengeRegistry
from kiosk.model import read_all
from kiosk.provider import ProviderError
from kiosk.service import KioskService, SessionError
from kiosk.views import load_workflow, resident_report, staff_caseload, staff_report
from kiosk.workflow import (
    ACCEPTED,
    AWAITING,
    COMPLETED,
    CONFIRM_CREDENTIAL_INACTIVE,
    CONFIRM_STALE_REQUIREMENTS,
    CONFIRM_EXPIRED,
    CONFIRM_REFUSED,
    CONFIRM_STALE_CONTENT,
    EVIDENCE_AWAITING_ORIGIN,
    EVIDENCE_RECEIVED,
    EVIDENCE_SETTLED,
    EVIDENCE_UNKNOWN,
    NEEDS_CONFIRMATION,
    PAUSED_CONFLICT,
    READY,
    REFUSED,
    RESOLVED_ORIGINAL,
)


class SourceStateTest(unittest.TestCase):
    def test_confirmation_from_disabled_credential_is_inactive(self):
        from kiosk.model import ConfirmationReceipt
        from kiosk.workflow import Workflow

        # 同一条确认若在凭据停用之后才作出，就不能用于办理；这条合成回执
        # 刻意放在停用时刻 11 之后。
        late = ConfirmationReceipt(
            seq=500, challenge='late-old-device', resident='r77', credential='pc-old',
            action='act-A', draft_rev=2, result='confirmed', confirmed_at=12, expires=30,
        )
        workflow = Workflow(read_all(), confirmations=[late], now=13)
        view = workflow.action_view('dr-1', 'act-A')
        assert view is not None
        self.assertFalse(view.valid_confirmation)
        self.assertEqual(view.confirmation.disposition, CONFIRM_CREDENTIAL_INACTIVE)

    def test_old_device_confirmation_stops_at_revised_content(self):
        workflow = load_workflow(now=16)
        view = workflow.action_view('dr-1', 'act-A')
        assert view is not None
        dispositions = {
            item.receipt.challenge: item.disposition for item in view.confirmation_history
        }
        self.assertEqual(dispositions['challenge-a'], CONFIRM_STALE_CONTENT)
        self.assertEqual(dispositions['challenge-a2'], CONFIRM_STALE_CONTENT)
        # 只有针对 rev2 的 challenge-a3 能作数。
        self.assertTrue(view.valid_confirmation)
        self.assertEqual(view.confirmation.receipt.challenge, 'challenge-a3')

    def test_confirmation_binds_to_content_not_to_desk(self):
        workflow = load_workflow(now=16)
        view = workflow.action_view('dr-1', 'act-A')
        assert view is not None
        # 新确认绑定的是 rev2 的 ref-52，不是旧账户。
        self.assertEqual(view.confirmation.receipt.challenge, 'challenge-a3')
        self.assertEqual(view.confirmation.bound_content['account'], 'ref-52')
        self.assertEqual(view.current_content['account'], 'ref-52')
        self.assertIn('desk-n3', view.desks)
        self.assertEqual(view.handovers, ('h1',))

    def test_unknown_is_not_absent_and_settled_is_not_received(self):
        early = load_workflow(now=7, through=12).action_view('dr-1', 'act-A')
        assert early is not None
        self.assertEqual(early.evidence, EVIDENCE_UNKNOWN)
        # 暂时不可查询时只能等待，不能当作没执行后重新发起。
        self.assertEqual(early.status, AWAITING)
        self.assertFalse(early.can_execute)
        self.assertFalse(early.needs_reconfirmation)

        accepted = load_workflow(now=12, through=16).action_view('dr-1', 'act-A')
        assert accepted is not None
        self.assertEqual(accepted.evidence, EVIDENCE_RECEIVED)
        self.assertEqual(accepted.status, PAUSED_CONFLICT)

        done = load_workflow(now=20).action_view('dr-1', 'act-A')
        assert done is not None
        self.assertEqual(done.evidence, EVIDENCE_SETTLED)
        self.assertEqual(done.status, RESOLVED_ORIGINAL)
        self.assertFalse(done.can_execute)
        self.assertEqual(done.inquiry_refs, ('pay-1',))

    def test_refusal_survives_later_expiry(self):
        workflow = load_workflow(now=32)
        view = workflow.action_view('dr-2', 'act-B')
        assert view is not None
        self.assertEqual(view.status, REFUSED)
        self.assertEqual(view.confirmation.disposition, CONFIRM_REFUSED)
        dispositions = {item.receipt.challenge: item.disposition for item in view.confirmation_history}
        self.assertEqual(dispositions['challenge-b2'], CONFIRM_REFUSED)

    def test_absent_with_current_confirmation_can_resume(self):
        workflow = load_workflow(now=10)
        view = workflow.action_view('dr-2', 'act-B')
        assert view is not None
        self.assertEqual(view.evidence, 'absent')
        self.assertEqual(view.status, READY)
        self.assertTrue(view.can_execute)
        self.assertEqual(view.resume_ref, 'wd-1')

    def test_requirements_change_forces_reconfirmation(self):
        from kiosk.model import SourceData
        from kiosk.workflow import Workflow

        data = read_all()
        original = next(row for row in data.drafts if row['draft'] == 'dr-2')
        revised = dict(original)
        revised.update({'seq': 80, 'rev': 2, 'requirements': {'origin_desk': 'required'}})
        shifted = SourceData(
            drafts=[*data.drafts, revised],
            credentials=data.credentials,
            confirmations=data.confirmations,
            provider=data.provider,
        )
        workflow = Workflow(shifted, now=10)
        view = workflow.action_view('dr-2', 'act-B')
        # 动作内容没变，但办理要求变了：旧确认不能直接兑现。
        self.assertEqual(view.current_content, {'type': 'withdraw', 'request': 'svc-015'})
        self.assertFalse(view.valid_confirmation)
        self.assertTrue(view.needs_reconfirmation)
        self.assertEqual(view.status, NEEDS_CONFIRMATION)
        history = {item.receipt.challenge: item.disposition for item in view.confirmation_history}
        self.assertEqual(history['challenge-b'], CONFIRM_STALE_REQUIREMENTS)

    def test_expired_confirmation_cannot_execute(self):
        workflow = load_workflow(now=32)
        view = workflow.action_view('dr-3', 'act-C')
        assert view is not None
        self.assertEqual(view.status, COMPLETED)
        self.assertFalse(view.valid_confirmation)
        self.assertEqual(view.confirmation.disposition, CONFIRM_EXPIRED)

    def test_view_before_confirmation_time(self):
        workflow = load_workflow(now=9, through=16)
        view = workflow.action_view('dr-1', 'act-A')
        assert view is not None
        self.assertIsNone(view.confirmation)
        self.assertEqual(view.status, PAUSED_CONFLICT)

    def test_completed_result_keeps_received_evidence_when_later_unknown(self):
        data = read_all()
        from kiosk.model import ProviderReceipt

        later_unknown = ProviderReceipt(
            seq=99, ref='pay-1', action='act-A', draft_rev=1, state='unknown',
            executed=None, origin='synthetic',
        )
        from kiosk.workflow import Workflow

        workflow = Workflow(data, provider_receipts=[later_unknown], now=40)
        self.assertEqual(workflow.action_view('dr-1', 'act-A').evidence, EVIDENCE_SETTLED)
        self.assertEqual(workflow.action_view('dr-1', 'act-A').status, RESOLVED_ORIGINAL)


class ConfirmationBindingTest(unittest.TestCase):
    def setUp(self):
        self.service = KioskService(read_all(), now=18)

    def test_session_reveals_only_content_and_can_refuse(self):
        session = self.service.open_confirmation('dr-3', 'act-C', at=18)
        self.assertIn('content', session.revealed)
        self.assertTrue(session.revealed['can_refuse'])
        self.assertNotIn('credential', session.revealed)
        self.assertNotIn('resident_credential', session.revealed)
        self.assertEqual(session.revealed['content']['account'], 'ref-81')

    def test_login_receipt_not_bound_without_matching_challenge(self):
        from kiosk.model import ConfirmationReceipt

        view = self.service.action('dr-3', 'act-C')
        self.service.open_confirmation('dr-3', 'act-C', at=18)
        stray = ConfirmationReceipt(
            seq=9001, challenge='not-issued', resident='r81', credential='pc-other',
            action='act-C', draft_rev=1, result='confirmed', confirmed_at=18, expires=23,
        )
        with self.assertRaises(AuthorityError):
            self.service.authority.authorize(view, stray, 18)

    def test_refusal_closes_session_and_blocks_execution(self):
        session = self.service.open_confirmation('dr-3', 'act-C', at=18)
        self.service.refuse(session.challenge.challenge, 'pc-other', at=18)
        with self.assertRaises(SessionError):
            self.service.resident_decide(session.challenge.challenge, 'confirmed', 'pc-other', at=18)
        with self.assertRaises(AuthorityError):
            self.service.execute('dr-3', 'act-C', at=18)

    def test_expired_challenge_cannot_be_confirmed(self):
        session = self.service.open_confirmation('dr-3', 'act-C', at=18, ttl=2)
        with self.assertRaises(SessionError):
            self.service.resident_decide(session.challenge.challenge, 'confirmed', 'pc-other', at=21)

    def test_one_confirmation_executes_once(self):
        session = self.service.open_confirmation('dr-3', 'act-C', at=18)
        self.service.resident_decide(session.challenge.challenge, 'confirmed', 'pc-other', at=18)
        self.service.execute('dr-3', 'act-C', at=18)
        self.assertEqual(self.service.action('dr-3', 'act-C').status, ACCEPTED)
        with self.assertRaises(AuthorityError):
            self.service.execute('dr-3', 'act-C', at=18)

    def test_confirming_one_action_does_not_open_another(self):
        session = self.service.open_confirmation('dr-3', 'act-C', at=18)
        self.service.resident_decide(session.challenge.challenge, 'confirmed', 'pc-other', at=18)
        other = self.service.action('dr-2', 'act-B')
        self.assertFalse(other.can_execute)
        # r77 的另一件事仍是本人拒绝，不因 r81 的确认而改变。
        self.assertEqual(other.status, REFUSED)

    def test_leftover_challenges_revoked_after_execution(self):
        first = self.service.open_confirmation('dr-3', 'act-C', at=18)
        self.service.resident_decide(first.challenge.challenge, 'confirmed', 'pc-other', at=18)
        self.service.execute('dr-3', 'act-C', at=18)
        self.assertFalse(
            any(item.open for item in self.service.authority.registry.challenges_for('r81'))
        )

    def test_desk_cannot_confirm_for_resident(self):
        # 窗口端只有只读报表，没有任何提交确认回执的入口。
        report = staff_report(self.service.workflow, 'h3')
        self.assertIsNotNone(report)
        text = repr(report)
        self.assertNotIn('challenge', text)
        self.assertNotIn('credential', text)
        self.assertNotIn('confirmed_at', text)
        self.assertFalse(hasattr(self.service, 'staff_confirm'))

    def test_resent_draft_content_change_requires_fresh_confirmation(self):
        """确认之后草稿送来换了账户的新修订，旧确认不能兑现新内容。"""
        from dataclasses import replace

        from kiosk.model import DraftRevision, SourceData
        from kiosk.workflow import Workflow

        data = read_all()
        changed = next(row for row in data.drafts if row['draft'] == 'dr-1' and row['rev'] == 1)
        later = dict(changed)
        later.update({
            'seq': 60,
            'rev': 3,
            'desk': 'desk-n3',
            'intents': [{'id': 'act-A', 'type': 'refund', 'account': 'ref-99', 'amount': 3800}],
        })
        shifted = SourceData(
            drafts=[*data.drafts, later],
            credentials=data.credentials,
            confirmations=data.confirmations,
            provider=data.provider,
        )
        workflow = Workflow(shifted, now=13)
        view = workflow.action_view('dr-1', 'act-A')
        self.assertIsNotNone(view)
        self.assertEqual(view.current_content['account'], 'ref-99')
        self.assertFalse(view.valid_confirmation)
        # 针对旧账户的确认被识别为内容已变化。
        self.assertEqual(view.confirmation, None)
        history = {item.receipt.challenge: item.disposition for item in view.confirmation_history}
        self.assertEqual(history['challenge-a2'], CONFIRM_STALE_CONTENT)


class ProviderFlowTest(unittest.TestCase):
    def test_provider_cannot_erase_received_with_later_unknown(self):
        from kiosk.provider import ProviderError, SyntheticProvider

        provider = SyntheticProvider()
        receipt = provider.submit(
            action='act-C', draft='dr-3', draft_rev=1,
            content_fingerprint='fp', action_type='refund', at=18,
        )
        with self.assertRaises(ProviderError):
            provider.advance(receipt.ref, 'unknown')
        self.assertEqual(provider.request(receipt.ref).state, 'received')

    def test_conflicting_receipts_pause_without_retry(self):
        from kiosk.model import ProviderReceipt
        from kiosk.workflow import EVIDENCE_CONFLICT, Workflow

        extra = ProviderReceipt(
            seq=70, ref='pay-9', action='act-C', draft_rev=1,
            state='received', executed=22, origin='synthetic',
        )
        workflow = Workflow(read_all(), provider_receipts=[extra], now=25)
        view = workflow.action_view('dr-3', 'act-C')
        self.assertEqual(view.evidence, EVIDENCE_CONFLICT)
        self.assertEqual(view.status, PAUSED_CONFLICT)
        self.assertFalse(view.can_execute)

    def test_absent_resume_uses_same_reference(self):
        service = KioskService(read_all(), now=10)
        result = service.execute('dr-2', 'act-B', at=10)
        self.assertEqual(result['provider']['ref'], 'wd-1')
        self.assertEqual(result['provider']['state'], EVIDENCE_AWAITING_ORIGIN)
        service.refresh(11)
        self.assertEqual(service.action('dr-2', 'act-B').status, AWAITING)
        with self.assertRaises(AuthorityError):
            service.execute('dr-2', 'act-B', at=11)

    def test_accepted_blocks_second_request_even_with_new_confirmation(self):
        service = KioskService(read_all(), now=18)
        session = service.open_confirmation('dr-3', 'act-C', at=18)
        service.resident_decide(session.challenge.challenge, 'confirmed', 'pc-other', at=18)
        service.execute('dr-3', 'act-C', at=18)
        with self.assertRaises(ProviderError):
            service.provider.submit(
                action='act-C', draft='dr-3', draft_rev=1,
                content_fingerprint='other-content', action_type='refund', at=18,
            )
        with self.assertRaises(AuthorityError):
            service.open_confirmation('dr-3', 'act-C', at=18)

    def test_lost_device_does_not_erase_accepted_result(self):
        service = KioskService(read_all(), now=18)
        session = service.open_confirmation('dr-3', 'act-C', at=18)
        service.resident_decide(session.challenge.challenge, 'confirmed', 'pc-other', at=18)
        service.execute('dr-3', 'act-C', at=18)
        service.lost_device('pc-other', 'r81', at=19)
        view = service.action('dr-3', 'act-C')
        self.assertEqual(view.status, ACCEPTED)
        self.assertEqual(view.evidence, EVIDENCE_RECEIVED)

    def test_lost_device_closes_open_sessions_without_erasing_confirmation(self):
        service = KioskService(read_all(), now=18)
        session = service.open_confirmation('dr-3', 'act-C', at=18)
        service.lost_device('pc-other', 'r81', at=19)
        self.assertTrue(session.closed)
        with self.assertRaises(SessionError):
            service.resident_decide(session.challenge.challenge, 'confirmed', 'pc-other', at=19)
        # 报失前已经确认、尚未兑现的事实不会因为报失被抹掉。
        self.assertTrue(service.action('dr-3', 'act-C').valid_confirmation)

    def test_no_second_refund_for_changed_account(self):
        service = KioskService(read_all(), now=20)
        # pay-1 已到账的是 rev1 的 ref-04，rev2 的 ref-52 没有执行
        view = service.action('dr-1', 'act-A')
        self.assertEqual(view.status, RESOLVED_ORIGINAL)
        self.assertFalse(view.can_execute)
        self.assertEqual([item.state for item in view.requests], [EVIDENCE_SETTLED])
        with self.assertRaises(AuthorityError):
            service.open_confirmation('dr-1', 'act-A', at=20)

    def test_checking_status_later_keeps_inquiry_entry(self):
        service = KioskService(read_all(), now=20)
        view = service.action('dr-1', 'act-A')
        self.assertEqual(service.inquire('pay-1')['state'], EVIDENCE_SETTLED)
        self.assertEqual(view.inquiry_refs, ('pay-1',))


class StaffViewTest(unittest.TestCase):
    def test_staff_handover_only_exposes_progress(self):
        workflow = load_workflow(now=18)
        report = staff_report(workflow, 'h2')
        self.assertIsNotNone(report)
        action = report['actions'][0]
        for forbidden in ('credential', 'challenge', 'confirmed_at', 'bound_content'):
            self.assertNotIn(forbidden, action)
        self.assertIn('progress', action)
        self.assertIn('provider_refs', action)

    def test_resident_sees_content_result_and_reconfirmation(self):
        workflow = load_workflow(now=32)
        report = resident_report(workflow, 'r77')
        actions = {item['action']: item for item in report['actions']}
        self.assertEqual(actions['act-A']['content'], {'type': 'refund', 'account': 'ref-52', 'amount': 3800})
        self.assertEqual(actions['act-A']['status'], RESOLVED_ORIGINAL)
        self.assertTrue(actions['act-B']['needs_reconfirmation'])
        self.assertEqual(actions['act-B']['status'], REFUSED)

    def test_handover_caseload_separates_residents(self):
        workflow = load_workflow(now=23)
        report = staff_caseload(workflow)
        handovers = {item['handover']: item for item in report['handovers']}
        self.assertEqual(handovers['h1']['residents'], ['r77'])
        self.assertEqual(handovers['h3']['residents'], ['r81'])
        self.assertEqual(handovers['h3']['actions'][0]['progress'], '已受理，等待到账')


    def test_needs_confirmation_message_is_explicit(self):
        workflow = load_workflow(now=7)
        view = workflow.action_view('dr-3', 'act-C')
        self.assertEqual(view.status, NEEDS_CONFIRMATION)
        self.assertTrue(view.needs_reconfirmation)
        self.assertIn('确认', view.message)


if __name__ == '__main__':
    unittest.main()
