"""Hosted tenant fixtures (per-method isolated and class-shared CKB/FNN/channel reuse)."""

import json
from pathlib import Path
import time

from framework.basic import CkbTest
from framework.basic_fiber import FiberTest
from test_cases.fiber.devnet.lsp._delayed_payment_base import _DelayedPaymentBase
from test_cases.fiber.devnet.lsp._lsp_test import (
    ChannelSigningTestBase,
    _start_lsp_node_pair,
)
from test_cases.fiber.devnet.watch_tower._hosted_wallet import (
    prepare_hosted_commitment_contract,
)


class HostedTenantFixture(_DelayedPaymentBase):
    """Per-method isolated CKB/FNN and A/B tenant channels with ready P–T link."""

    tenant_labels = ("A",)
    preparation_budget = 240
    business_budget = 420
    row_budget = 480

    @classmethod
    def _setup_ckb(cls):
        super()._setup_ckb()
        prepare_hosted_commitment_contract(cls)

    def _start_case_evidence(self, method):
        self.preparation_started = time.monotonic()
        self.preparation_until = self.preparation_started + self.preparation_budget
        self.business_until = self.preparation_started + self.business_budget
        self.row_until = self.preparation_started + self.row_budget
        self._init_method_scratch(method)
        self.result = "incomplete"
        self.offline = False
        self.payments = {}
        self._record("environment_start")

    def setup_method(self, method):
        self._start_case_evidence(method)
        try:
            with self._budget(self.preparation_until, self.preparation_budget):
                ChannelSigningTestBase.setup_method(self, method)
        except BaseException:
            self.doCleanups()
            raise

    def setUp(self):
        super().setUp()
        for tenant in self.tenants:
            tenant["gate"].release()
        self._record(
            "hosted_fixture_ready",
            tenant_ids={
                t["label"]: json.loads(t["status_file"].read_text())["tenant_id"]
                for t in self.tenants
            },
        )

    def _prepare_invoice(self, tenant, amount):
        # Hosted suites create their own invoices explicitly per test method.
        pass

    def teardown_method(self, method):
        self.business_until = float("inf")
        self.cleanup_until = min(self.row_until, time.monotonic() + 60)
        return super().teardown_method(method)


class SharedHostedTenantFixture(HostedTenantFixture):
    """Class-shared CKB + Public T + P + A/B/P channels; fresh invoices/payments per method."""

    shared_max_active_tenants = 8

    @classmethod
    def setup_class(cls):
        FiberTest.setup_class.__func__(cls)
        _start_lsp_node_pair(
            cls,
            fiber_config_extra=cls.fiber_config_extra,
            lsp_config_extra=cls.lsp_config_extra,
            default_max_tenants=cls.shared_max_active_tenants,
        )
        cls._shared_owner = None

    def _ensure_shared_topology(self, method):
        cls = type(self)
        if cls._shared_owner is not None:
            owner = cls._shared_owner
            self.public_key = owner.public_key
            self.tenants = owner.tenants
            self.tenant = owner.tenant
            self.client = owner.client
            self.channel_id = owner.channel_id
            self.gate = owner.gate
            self.subscription_proxy = owner.subscription_proxy
            self.public_channel = owner.public_channel
            self.log_path = owner.log_path
            self.log_offset = owner.log_path.stat().st_size
            self.node_log_offsets = [
                (
                    Path(fiber.tmp_path) / "node.log",
                    (Path(fiber.tmp_path) / "node.log").stat().st_size,
                )
                for fiber in self.fibers
            ]
            self.actual_ckb_pid = owner.actual_ckb_pid
            self.ckb_process_identity = owner.ckb_process_identity
            self.old_streams = owner.old_streams
            self.allowed_streams = owner.allowed_streams
            self.forwarded_before = owner.forwarded_before
            self.baseline = self._views(self.business_until)
            for tenant in self.tenants:
                tenant["gate"].release()
            return

        # Build the shared tenant/channel topology once on a dedicated owner holder
        # whose cleanups stay alive until teardown_class.
        owner = cls(methodName=method.__name__)
        owner.lsp_driver_assets = self.lsp_driver_assets
        owner.node = cls.node
        owner.fibers = cls.fibers
        owner.new_fibers = cls.new_fibers
        owner.fiber1 = cls.fiber1
        owner.fiber2 = cls.fiber2
        owner.ws_url = cls.ws_url
        owner.udtContract = cls.udtContract
        owner.beginNum = cls.beginNum
        owner._start_case_evidence(method)
        try:
            HostedTenantFixture.setUp(owner)
        except BaseException:
            owner.doCleanups()
            raise
        cls._shared_owner = owner
        self._ensure_shared_topology(method)

    def setup_method(self, method):
        CkbTest.setup_method(self, method)
        self._start_case_evidence(method)
        self._pending_method = method

    def setUp(self):
        self._ensure_shared_topology(self._pending_method)

    def teardown_method(self, method):
        self.business_until = float("inf")
        CkbTest.teardown_method(self, method)

    @classmethod
    def teardown_class(cls):
        owner = getattr(cls, "_shared_owner", None)
        cls._shared_owner = None
        try:
            if owner is not None:
                owner.doCleanups()
        finally:
            for fiber in reversed(getattr(cls, "fibers", [])):
                try:
                    if getattr(fiber, "process", None) is not None:
                        fiber.force_stop()
                finally:
                    fiber.clean()
            FiberTest.teardown_class.__func__(cls)
