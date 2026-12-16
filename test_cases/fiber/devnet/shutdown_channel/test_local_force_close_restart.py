"""Local force-close confirmation after the initiator restarts.

Covers nervosnetwork/fiber#1846 (fixes #1845): after the local node starts a
force-close and then restarts, it must re-confirm its own commitment and move
the channel out of ShuttingDown / WAITING_COMMITMENT_CONFIRMATION.
"""

import socket
import time

from framework.basic_fiber import FiberTest
from framework.helper.miner import miner_with_version
from framework.test_fiber import wait_for_port


class TestLocalForceCloseRestart(FiberTest):
    # Faster periodic shutdown checks so offline confirmation is noticed promptly.
    start_fiber_config = {"fiber_watchtower_check_interval_seconds": 5}

    def _channel_by_id(self, client, channel_id, include_closed=True):
        channels = client.list_channels({"include_closed": include_closed})["channels"]
        for channel in channels:
            if channel["channel_id"] == channel_id:
                return channel
        return None

    def _wait_channel_predicate(self, client, channel_id, predicate, timeout=120):
        last = None
        for _ in range(timeout):
            last = self._channel_by_id(client, channel_id, include_closed=True)
            if last is not None and predicate(last):
                return last
            time.sleep(1)
        raise TimeoutError(
            f"channel {channel_id} did not satisfy predicate within {timeout}s; "
            f"last={last}"
        )

    def _wait_local_port_bindable(self, port, timeout=120):
        """Wait until a fresh bind on 127.0.0.1:port succeeds.

        ``wait_for_port(..., open=False)`` only checks that nothing is
        LISTENing. After SIGTERM the P2P port can still sit in TIME_WAIT and
        Fiber's tentacle listen (no SO_REUSEADDR) then panics with AddrInUse.
        """
        port = int(port)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind(("127.0.0.1", port))
                return
            except OSError:
                time.sleep(0.5)
            finally:
                sock.close()
        raise TimeoutError(f"port {port} not bindable within {timeout}s")

    def test_local_force_close_reconciles_after_restart(self):
        # TEST-MAP: LFCR-01
        """
        Repro of fiber#1845 / fix fiber#1846.

        1. Open a ready channel.
        2. fiber2 force-closes and reaches WAITING_COMMITMENT_CONFIRMATION.
        3. Capture the commitment tx while it is still in the CKB pool, then
           clean-stop fiber2 before it is confirmed.
        4. Mine the commitment and enough follow-up blocks for the tracing
           confirmation target while fiber2 is offline.
        5. Restart fiber2: the channel must become Closed with
           UNCOOPERATIVE_LOCAL, and shutdown_transaction_hash must be fiber2's
           own commitment (not null, not the peer revocation).
        6. Independently, fiber1 must report Closed with UNCOOPERATIVE_REMOTE.
        """
        self.open_channel(self.fiber1, self.fiber2, 1000 * 100000000, 1000 * 100000000)
        channel_id = self.fiber2.get_client().list_channels(
            {"pubkey": self.fiber1.get_pubkey()}
        )["channels"][0]["channel_id"]

        self.fiber2.get_client().shutdown_channel(
            {"channel_id": channel_id, "force": True}
        )

        # Commitment must land in the pool before we stop the initiator.
        commitment_tx = self.wait_and_check_tx_pool_fee(1000, False, 120)

        before_stop = self._wait_channel_predicate(
            self.fiber2.get_client(),
            channel_id,
            lambda ch: ch["state"]["state_name"] == "ShuttingDown"
            and "WAITING_COMMITMENT_CONFIRMATION"
            in (ch["state"].get("state_flags") or ""),
            timeout=60,
        )
        assert before_stop.get("shutdown_transaction_hash") in (
            None,
            "0x" + "0" * 64,
            "",
        )

        # Clean stop while the commitment is still unconfirmed (issue #1845).
        tip_before_offline = int(self.node.getClient().get_tip_header()["number"], 16)
        self.fiber2.stop()
        wait_for_port(self.fiber2_p2p_port, timeout=60, open=False)

        self.Miner.miner_until_tx_committed(self.node, commitment_tx)
        # CKB_TX_TRACING_CONFIRMATIONS is 4; mine a few extra blocks past commit.
        for _ in range(6):
            miner_with_version(self.node, "0x0")
        tip_after_offline = int(self.node.getClient().get_tip_header()["number"], 16)
        assert tip_after_offline - tip_before_offline >= 4, (
            f"need enough blocks while offline for confirmation tracing; "
            f"before={tip_before_offline} after={tip_after_offline}"
        )

        tx_status = self.node.getClient().get_transaction(commitment_tx)["tx_status"][
            "status"
        ]
        assert tx_status == "committed", f"commitment not committed: {tx_status}"

        # Ensure tentacle can bind before restarting (TIME_WAIT after stop).
        self._wait_local_port_bindable(self.fiber2_p2p_port, timeout=120)
        self.fiber2.start()

        closed = self._wait_channel_predicate(
            self.fiber2.get_client(),
            channel_id,
            lambda ch: ch["state"]["state_name"] == "Closed"
            and "UNCOOPERATIVE_LOCAL" in (ch["state"].get("state_flags") or ""),
            timeout=180,
        )
        shutdown_hash = closed.get("shutdown_transaction_hash")
        assert shutdown_hash == commitment_tx, (
            f"initiator shutdown_transaction_hash must be its own commitment; "
            f"expected={commitment_tx} got={shutdown_hash} state={closed['state']}"
        )

        # Peer view: fiber1 notices the remote force-close via
        # CheckChannelsShutdown (hard-coded 300s interval in fiber), not via the
        # watchtower PeriodicCheck that only tracks settlement readiness.
        peer_closed = self._wait_channel_predicate(
            self.fiber1.get_client(),
            channel_id,
            lambda ch: ch["state"]["state_name"] == "Closed"
            and "UNCOOPERATIVE_REMOTE" in (ch["state"].get("state_flags") or ""),
            timeout=420,
        )
        assert peer_closed["state"]["state_name"] == "Closed"
