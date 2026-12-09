import unittest
from unittest.mock import AsyncMock

from src.core.config import config
from src.core.credits import (
    DEFAULT_MIN_GENERATION_CREDITS,
    get_minimum_generation_credits,
    quota_exhausted_message,
)
from src.core.models import Token
from src.services.load_balancer import LoadBalancer
from src.services.browser_captcha_native_cdp import _proxy_egress_key


def make_token(token_id: int, credits: int, proxy_url: str = None) -> Token:
    return Token(
        id=token_id,
        st=f"st-{token_id}",
        at=f"at-{token_id}",
        email=f"user{token_id}@example.com",
        credits=credits,
        image_enabled=True,
        video_enabled=True,
        captcha_proxy_url=proxy_url,
        google_cookies='[{"name":"SID","value":"test-root","domain":".google.com"},{"name":"OSID","value":"test-flow","domain":"flow.google.com"}]',
    )


class FakeTokenManager:
    def __init__(self, tokens):
        self.tokens = tokens
        self.ensure_calls = []

    async def get_active_tokens(self):
        return list(self.tokens)

    def needs_at_refresh(self, token):
        return False

    async def ensure_valid_token(self, token):
        self.ensure_calls.append(token.id)
        return token


class LoadBalancerCreditsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original_minimum_credits = config.minimum_generation_credits
        self.original_captcha_method = config.captcha_method
        self.original_call_logic_mode = config.call_logic_mode
        config.set_minimum_generation_credits(DEFAULT_MIN_GENERATION_CREDITS)

    async def asyncTearDown(self):
        config.set_minimum_generation_credits(self.original_minimum_credits)
        config.set_captcha_method(self.original_captcha_method)
        config.set_call_logic_mode(self.original_call_logic_mode)

    async def test_default_minimum_generation_credits_is_fifteen(self):
        self.assertEqual(DEFAULT_MIN_GENERATION_CREDITS, 15)
        self.assertEqual(get_minimum_generation_credits(), 15)

    async def test_nano_banana_uses_flow_session_and_skips_cooled_exit(self):
        config.set_captcha_method("native_cdp")
        accounts = [make_token(i, 100) for i in (1, 2, 3)]
        accounts[1].auth_mode = accounts[2].auth_mode = "flow"
        manager = FakeTokenManager(accounts)
        balancer = LoadBalancer(manager)
        async def proxy_state(token):
            return {"available": token.id != 2, "cooldown_remaining_seconds": 30}
        balancer._get_native_video_proxy_state = proxy_state
        selected = await balancer.select_token(for_image_generation=True, model="nano-banana-3-landscape")
        self.assertEqual(selected.id, 3)
        self.assertEqual(manager.ensure_calls, [3])

    async def test_refreshed_insufficient_balance_is_not_selected_or_reserved(self):
        config.set_captcha_method("personal")
        for track_pending in (False, True):
            with self.subTest(track_pending=track_pending):
                original = make_token(1, 30)
                manager = FakeTokenManager([original])
                manager.ensure_valid_token = AsyncMock(return_value=original.model_copy(update={"credits": 6}))
                balancer = LoadBalancer(manager)
                self.assertIsNone(await balancer.select_token(for_video_generation=True,
                    model="abra_r2v_10s", minimum_credits=15, track_pending=track_pending))
                self.assertEqual(balancer._video_pending, {})
                self.assertEqual(balancer._pending_credits, {})

    async def test_interactive_login_pause_is_filtered_even_for_queue_probe(self):
        manager = FakeTokenManager([make_token(1, 30)])
        balancer = LoadBalancer(manager)
        self.assertTrue(await balancer.pause_for_login(1))
        self.assertIsNone(await balancer.select_token(for_video_generation=True, minimum_credits=15))
        self.assertEqual(manager.ensure_calls, [])

    async def test_login_pause_during_verification_cannot_be_selected(self):
        config.set_captcha_method("personal")
        manager = FakeTokenManager([make_token(1, 30)])
        balancer = LoadBalancer(manager)
        async def verify(token):
            await balancer.pause_for_login(token.id)
            return token
        manager.ensure_valid_token = verify
        self.assertIsNone(await balancer.select_token(for_video_generation=True, minimum_credits=15))

    async def test_disabled_account_after_verification_cannot_be_reserved(self):
        config.set_captcha_method("personal")
        for changed in ({"is_active": False}, {"video_enabled": False}):
            with self.subTest(changed=changed):
                original = make_token(1, 30)
                manager = FakeTokenManager([original])
                manager.ensure_valid_token = AsyncMock(return_value=original.model_copy(update=changed))
                balancer = LoadBalancer(manager)
                self.assertIsNone(await balancer.select_token(for_video_generation=True,
                    minimum_credits=15, track_pending=True))
                self.assertEqual(balancer._video_pending, {})

    async def test_quota_message_accepts_exact_model_credit_cost(self):
        self.assertIn("6", quota_exhausted_message(6))

    async def test_select_token_skips_accounts_below_minimum_credits(self):
        threshold = get_minimum_generation_credits()
        low = make_token(1, threshold - 1)
        enough = make_token(2, threshold)
        token_manager = FakeTokenManager([low, enough])
        balancer = LoadBalancer(token_manager)

        selected = await balancer.select_token(for_video_generation=True)

        self.assertIsNotNone(selected)
        self.assertEqual(selected.id, enough.id)
        self.assertEqual(token_manager.ensure_calls, [enough.id])

    async def test_select_token_returns_none_when_all_accounts_are_below_minimum_credits(self):
        token_manager = FakeTokenManager([
            make_token(1, 0),
            make_token(2, get_minimum_generation_credits() - 1),
        ])
        balancer = LoadBalancer(token_manager)

        selected = await balancer.select_token(for_video_generation=True)
        reason = await balancer.get_unavailable_reason(for_video_generation=True)

        self.assertIsNone(selected)
        self.assertEqual(token_manager.ensure_calls, [])
        self.assertIn(str(get_minimum_generation_credits()), reason)

    async def test_runtime_configuration_changes_selection_threshold(self):
        config.set_minimum_generation_credits(8)
        below = make_token(1, 7)
        enough = make_token(2, 8)
        token_manager = FakeTokenManager([below, enough])
        balancer = LoadBalancer(token_manager)

        selected = await balancer.select_token(for_video_generation=True)

        self.assertIsNotNone(selected)
        self.assertEqual(selected.id, enough.id)
        self.assertEqual(token_manager.ensure_calls, [enough.id])

    async def test_exact_model_credit_cost_overrides_fallback_threshold(self):
        below = make_token(1, 5)
        enough = make_token(2, 6)
        token_manager = FakeTokenManager([below, enough])
        balancer = LoadBalancer(token_manager)

        selected = await balancer.select_token(
            for_video_generation=True,
            model="abra_r2v_8s_360p",
            minimum_credits=6,
        )

        self.assertIsNotNone(selected)
        self.assertEqual(selected.id, enough.id)
        self.assertEqual(token_manager.ensure_calls, [enough.id])

    async def test_exact_model_credit_cost_blocks_insufficient_account(self):
        token_manager = FakeTokenManager([make_token(1, 15)])
        balancer = LoadBalancer(token_manager)

        selected = await balancer.select_token(
            for_video_generation=True,
            model="abra_edit",
            minimum_credits=20,
        )
        reason = await balancer.get_unavailable_reason(
            for_video_generation=True,
            model="abra_edit",
            minimum_credits=20,
        )

        self.assertIsNone(selected)
        self.assertEqual(token_manager.ensure_calls, [])
        self.assertIn("20", reason)

    async def test_pending_exact_cost_blocks_credit_overcommit_until_release(self):
        token_manager = FakeTokenManager([make_token(1, 6)])
        balancer = LoadBalancer(token_manager)

        first = await balancer.select_token(
            for_video_generation=True,
            model="abra_r2v_8s_360p",
            minimum_credits=6,
            track_pending=True,
        )
        second = await balancer.select_token(
            for_video_generation=True,
            model="abra_r2v_8s_360p",
            minimum_credits=6,
            track_pending=True,
        )
        reason = await balancer.get_unavailable_reason(
            for_video_generation=True,
            model="abra_r2v_8s_360p",
            minimum_credits=6,
        )

        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertIn("6", reason)

        await balancer.release_pending(
            first.id,
            for_video_generation=True,
            credit_cost=6,
        )
        third = await balancer.select_token(
            for_video_generation=True,
            model="abra_r2v_8s_360p",
            minimum_credits=6,
            track_pending=True,
        )
        self.assertEqual(third.id, first.id)

    async def test_pending_exact_cost_distributes_equal_balance_accounts(self):
        token_manager = FakeTokenManager([make_token(1, 6), make_token(2, 6)])
        balancer = LoadBalancer(token_manager)

        first = await balancer.select_token(
            for_video_generation=True,
            model="abra_r2v_8s_360p",
            minimum_credits=6,
            track_pending=True,
        )
        second = await balancer.select_token(
            for_video_generation=True,
            model="abra_r2v_8s_360p",
            minimum_credits=6,
            track_pending=True,
        )

        self.assertEqual({first.id, second.id}, {1, 2})

    async def test_availability_probe_does_not_advance_polling_cursor(self):
        config.set_call_logic_mode("polling")
        token_manager = FakeTokenManager([make_token(1, 30), make_token(2, 30)])
        balancer = LoadBalancer(token_manager)

        probe = await balancer.select_token(
            for_video_generation=True,
            advance_polling_state=False,
        )
        first_submission = await balancer.select_token(for_video_generation=True)
        second_submission = await balancer.select_token(for_video_generation=True)

        self.assertEqual(probe.id, 1)
        self.assertEqual(first_submission.id, 1)
        self.assertEqual(second_submission.id, 2)

    async def test_native_video_pending_is_serialized_by_proxy_egress(self):
        config.set_captcha_method("native_cdp")
        first_account = make_token(
            1,
            30,
            "http://user:one@127.0.0.1:18080",
        )
        second_account = make_token(
            2,
            30,
            "socks5://user:two@host.docker.internal:18080",
        )
        token_manager = FakeTokenManager([first_account, second_account])
        balancer = LoadBalancer(token_manager)

        async def proxy_state(token):
            proxy_key = _proxy_egress_key(token.captcha_proxy_url)
            return {
                "proxy_key": proxy_key,
                "proxy_fingerprint": proxy_key[:12],
                "available": True,
                "failure_streak": 0,
                "cooldown_remaining_seconds": 0,
            }

        balancer._get_native_video_proxy_state = proxy_state

        first = await balancer.select_token(
            for_video_generation=True,
            minimum_credits=6,
            track_pending=True,
        )
        blocked = await balancer.select_token(
            for_video_generation=True,
            minimum_credits=6,
            track_pending=True,
        )

        self.assertIsNotNone(first)
        self.assertIsNone(blocked)

        await balancer.release_pending(
            first.id,
            for_video_generation=True,
            credit_cost=6,
        )
        available_again = await balancer.select_token(
            for_video_generation=True,
            minimum_credits=6,
            track_pending=True,
        )
        self.assertIsNotNone(available_again)

    async def test_native_image_skips_cooling_proxy_but_ignores_video_pending(self):
        config.set_captcha_method("native_cdp")
        cooled = make_token(1, 30, "http://127.0.0.1:18080")
        healthy = make_token(2, 30, "http://127.0.0.1:18081")
        balancer = LoadBalancer(FakeTokenManager([cooled, healthy]))
        balancer._get_native_video_proxy_state = AsyncMock(side_effect=lambda token: {
            "available": token.id == 2,
            "proxy_key": str(token.id),
            "proxy_fingerprint": str(token.id),
            "cooldown_remaining_seconds": 120 if token.id == 1 else 0,
        })
        balancer._video_proxy_pending["2"] = 1

        selected = await balancer.select_token(
            for_image_generation=True, minimum_credits=15,
        )
        self.assertEqual(selected.id, 2)

    async def test_native_image_reports_proxy_cooldown_when_all_exits_blocked(self):
        config.set_captcha_method("native_cdp")
        balancer = LoadBalancer(FakeTokenManager([
            make_token(1, 30, "http://127.0.0.1:18080"),
        ]))
        balancer._get_native_video_proxy_state = AsyncMock(return_value={
            "available": False,
            "proxy_key": "cooled",
            "cooldown_remaining_seconds": 120,
        })

        self.assertIsNone(await balancer.select_token(
            for_image_generation=True, minimum_credits=15,
        ))
        reason = await balancer.get_unavailable_reason(
            for_image_generation=True, minimum_credits=15,
        )
        self.assertIn("120", reason)

    async def test_select_token_excludes_accounts_already_tried_by_request(self):
        first = make_token(1, get_minimum_generation_credits())
        second = make_token(2, get_minimum_generation_credits())
        token_manager = FakeTokenManager([first, second])
        balancer = LoadBalancer(token_manager)

        selected = await balancer.select_token(
            for_video_generation=True,
            exclude_token_ids={first.id},
        )

        self.assertIsNotNone(selected)
        self.assertEqual(selected.id, second.id)
        self.assertEqual(token_manager.ensure_calls, [second.id])


if __name__ == "__main__":
    unittest.main()
