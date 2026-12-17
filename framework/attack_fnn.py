"""Shared markers and paths for tests that need an instrumented FNN."""

import os

import pytest

from framework.util import get_project_root

# p2p-tap debug RPCs adapted onto fix/commitment-lock-full-payment-hash
# (8b95af3). This is the single instrumented FNN used by attack regressions: it
# understands the V1 commitment layout and can emulate a Legacy counterparty.
ATTACK_FULL_HASH_FNN = os.path.join(
    get_project_root(), "download/fiber/attack-full-payment-hash/fnn"
)

# V2-only p2p-tap debug RPCs built on the v0.11.0 / develop baseline
# (supports TxUpdate / TxAbort capture & raw injection without altering the
# v0.10.0 full-payment-hash attack binary).
ATTACK_P2P_V011_FNN = os.path.join(
    get_project_root(), "download/fiber/attack-p2p-v0.11.0/fnn"
)

# Counterparty switches read by that build at start / settlement time.
DISABLE_FULL_HASH_FEATURE_ENV = "FIBER_TEST_DISABLE_FULL_HASH_FEATURE"
ALLOW_FULL_HASH_MISMATCH_ENV = "FIBER_TEST_ALLOW_FULL_HASH_MISMATCH"
# FBR-2026-0060: when set (e.g. "sha256"), the node writes this algorithm into
# the inner trampoline hop payload while the outer payment session keeps its
# own, letting a malicious sender desynchronize the two TLC hash algorithms.
TRAMPOLINE_INNER_HASH_ALGORITHM_ENV = "FIBER_TEST_TRAMPOLINE_INNER_HASH_ALGORITHM"

LEGACY_COUNTERPARTY_ENV = {DISABLE_FULL_HASH_FEATURE_ENV: "1"}
V1_PREFIX_CLAIM_ENV = {ALLOW_FULL_HASH_MISMATCH_ENV: "1"}
TRAMPOLINE_INNER_SHA256_ENV = {TRAMPOLINE_INNER_HASH_ALGORITHM_ENV: "sha256"}


def requires_attack_fnn(test_item):
    """Select attack-FNN CI tests and skip when the full-hash build is absent."""
    test_item = pytest.mark.requires_attack_fnn(test_item)
    return pytest.mark.skipif(
        not (
            os.path.isfile(ATTACK_FULL_HASH_FNN)
            and os.access(ATTACK_FULL_HASH_FNN, os.X_OK)
        ),
        reason=f"executable full-hash attack fnn not found at {ATTACK_FULL_HASH_FNN}",
    )(test_item)


def requires_attack_fnn_v011(test_item):
    """Select v0.11.0 V2 attack-FNN CI tests and skip when the V2 build is absent."""
    test_item = pytest.mark.requires_attack_fnn_v011(test_item)
    return pytest.mark.skipif(
        not (
            os.path.isfile(ATTACK_P2P_V011_FNN)
            and os.access(ATTACK_P2P_V011_FNN, os.X_OK)
        ),
        reason=f"executable v0.11.0 p2p-tap attack fnn not found at {ATTACK_P2P_V011_FNN}",
    )(test_item)
