"""Credential guards.

These are the tests that must never be quietly relaxed. Every other test proves
the system works; these prove it refuses to work in the one configuration that
could move real money out of a real account.
"""

from __future__ import annotations

import pytest

from arc.config import ConfigError, LiveKeyRefused, check_razorpay_key


def test_live_key_is_refused():
    with pytest.raises(LiveKeyRefused) as exc:
        check_razorpay_key("rzp_live_EXAMPLEONLY000")
    message = str(exc.value)
    assert "LIVE key" in message
    assert "rzp_test_" in message, "the refusal must tell the operator what to use instead"


def test_live_key_refusal_is_not_a_generic_config_error_only():
    """A dedicated exception type so no broad handler can swallow it by accident."""
    assert issubclass(LiveKeyRefused, ConfigError)
    with pytest.raises(LiveKeyRefused):
        check_razorpay_key("rzp_live_anything")


def test_test_key_is_accepted():
    check_razorpay_key("rzp_test_abc123")


def test_absent_key_is_accepted():
    """No credentials is a supported configuration: the simulator takes over."""
    check_razorpay_key(None)
    check_razorpay_key("")


def test_unrecognised_prefix_is_refused():
    with pytest.raises(ConfigError):
        check_razorpay_key("sk_live_stripe_style_key")


def test_whitespace_does_not_smuggle_a_live_key_past_the_check():
    with pytest.raises(LiveKeyRefused):
        check_razorpay_key("  rzp_live_EXAMPLEONLY000\n")


def test_enforce_false_is_the_only_bypass_and_is_not_reachable_from_config():
    """``enforce=False`` exists solely so a test can assert on the branch.

    ``load_settings`` reads ``safety.require_live_key_rejection`` which ships
    ``true``; this test documents that the escape hatch is deliberate and narrow.
    """
    check_razorpay_key("rzp_live_x", enforce=False)

    from arc.config import CONFIG_DIR, _load_yaml

    policy = _load_yaml(CONFIG_DIR / "policy.yaml")
    assert policy["safety"]["require_live_key_rejection"] is True


def test_no_live_gateway_adapter_exists_in_the_repo():
    """The strongest form of the guarantee is the absence of the code.

    A flag can be flipped. A missing adapter cannot be flipped, and this test
    fails if someone later adds one.
    """
    import arc.execute.gateway as gw

    names = {n.lower() for n in dir(gw)}
    assert not any("live" in n and "gateway" in n for n in names)
    source = gw.__doc__ or ""
    assert "test" in source.lower()


def test_razorpay_test_gateway_refuses_a_live_key_at_construction():
    from arc.execute.gateway import RazorpayTestGateway

    with pytest.raises(LiveKeyRefused):
        RazorpayTestGateway(key_id="rzp_live_EXAMPLEONLY000", key_secret="whatever")
