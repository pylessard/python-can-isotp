import isotp
import threading
import time
from . import unittest_logging
import queue
from functools import partial
import unittest
Message = isotp.CanMessage
from typing import List


def spawn_reader(layer, timeout, thread_box=None):
    """Call layer.recv() in a daemon thread and capture either its result or its exception."""
    result = {}

    def run():
        try:
            result["data"] = layer.recv(block=True, timeout=timeout)
        except BaseException as exc:  # re-raised on the test thread
            result["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    if thread_box is not None:
        thread_box["thread"] = thread
    thread.start()
    return thread, result


class PausingQueue(queue.Queue):
    """Queue whose dequeue can be paused after removing the item, for interleaving tests."""

    after_get = None

    def get(self, *args, **kwargs):
        item = super().get(*args, **kwargs)
        if self.after_get is not None:
            self.after_get()
        return item

    def get_nowait(self):
        item = super().get_nowait()
        if self.after_get is not None:
            self.after_get()
        return item


class SpliceableQueue(queue.Queue):
    _rx_splices: List[queue.Queue]
    _tx_splices: List[queue.Queue]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._tx_splices = []
        self._rx_splices = []

    def add_tx_splice(self, q: queue.Queue):
        self._tx_splices.append(q)

    def add_rx_splice(self, q: queue.Queue):
        self._rx_splices.append(q)

    def put(self, *args, **kwargs):
        super().put(*args, **kwargs)
        for splice in self._tx_splices:
            splice.put(*args, **kwargs)

    def get(self, *args, **kwargs):
        v = super().get(*args, **kwargs)
        for splice in self._rx_splices:
            splice.put(v)
        return v


# Check the behavior of the transport layer. Sequenece of CAN frames, timings, etc.
class TestTransportLayerStackAgainstStack(unittest.TestCase):
    TXID = 0x120
    RXID = 0x121

    STACK_PARAMS = {
        'stmin': 2,
        'blocksize': 8,
        'override_receiver_stmin': None,
        'rx_flowcontrol_timeout': 1000,
        'rx_consecutive_frame_timeout': 1000,
        'wftmax': 0,
        'tx_data_length': 8,
        'tx_padding': None,
        'rx_flowcontrol_timeout': 1000,
        'rx_consecutive_frame_timeout': 1000,
        'can_fd': False,
        'max_frame_size': 65536,
        'bitrate_switch': False,
        'rate_limit_enable': False,
        'listen_mode': False,
        'blocking_send': False
    }

    def setUp(self):
        self.error_triggered = {}
        self.queue1to2 = SpliceableQueue()
        self.queue2to1 = SpliceableQueue()

        params1 = self.STACK_PARAMS.copy()
        params1.update(dict(logger_name='layer1'))

        params2 = self.STACK_PARAMS.copy()
        params2.update(dict(logger_name='layer2'))

        self.address1 = isotp.Address(isotp.AddressingMode.Normal_11bits, txid=self.TXID, rxid=self.RXID)
        self.address2 = isotp.Address(isotp.AddressingMode.Normal_11bits, txid=self.RXID, rxid=self.TXID)
        self.layer1 = isotp.TransportLayer(
            txfn=partial(self.send_queue, self.queue1to2),
            rxfn=partial(self.read_queue_blocking, self.queue2to1),
            address=self.address1,
            error_handler=self.error_handler,
            params=params1
        )

        self.layer2 = isotp.TransportLayer(
            txfn=partial(self.send_queue, self.queue2to1),
            rxfn=partial(self.read_queue_blocking, self.queue1to2),
            address=self.address2,
            error_handler=self.error_handler,
            params=params2
        )

        unittest_logging.configure_transport_layer(self.layer1)
        unittest_logging.configure_transport_layer(self.layer2)

        self.layer1.start()
        self.layer2.start()

    def tearDown(self) -> None:
        self.layer1.stop()
        self.layer2.stop()

    def error_handler(self, error):
        if error.__class__ not in self.error_triggered:
            self.error_triggered[error.__class__] = []
        unittest_logging.logger.debug("Error reported:%s" % error)
        self.error_triggered[error.__class__].append(error)

    def assert_no_error_reported(self):
        self.assertEqual(len(self.error_triggered), 0, "Errors were reported and shouldn't have")

    def read_queue_blocking(self, q: queue.Queue, timeout: float):
        try:
            return q.get(block=True, timeout=timeout)
        except queue.Empty:
            return None

    def send_queue(self, q: queue.Queue, val: isotp.CanMessage, timeout: float = 1):
        q.put(val, block=False, timeout=timeout)

    def test_multiframe(self):
        payload = bytearray([x & 0xFF for x in range(100)])
        self.layer1.send(payload)
        data = self.layer2.recv(block=True, timeout=3)
        self.assertEqual(data, payload)
        self.assert_no_error_reported()

    def test_single_frame(self):
        payload = bytearray([x & 0xFF for x in range(5)])
        self.layer1.send(payload)
        data = self.layer2.recv(block=True, timeout=3)
        self.assertEqual(data, payload)
        self.assert_no_error_reported()

    def test_recv_blocking_timeout_when_idle(self):
        data = self.layer2.recv(block=True, timeout=0.05)
        self.assertIsNone(data)
        self.assert_no_error_reported()

    def _wait_rx_active(self, layer, timeout=2.0):
        deadline = time.monotonic() + timeout
        while not layer.is_rx_active() and time.monotonic() < deadline:
            time.sleep(0.002)
        self.assertTrue(layer.is_rx_active(), "Reception did not start in time")

    def _slow_down_receiver(self):
        self.layer2.params.stmin = 50
        self.layer2.params.blocksize = 0
        self.layer2.load_params()

    def test_recv_timeout_does_not_abort_ongoing_reception(self):
        self._slow_down_receiver()
        payload = bytearray([x & 0xFF for x in range(100)])
        self.layer1.send(payload)
        self._wait_rx_active(self.layer2)

        reader, result = spawn_reader(self.layer2, 0.05)
        reader.join(5.0)
        if reader.is_alive():
            self.layer2.stop()
            self.fail("recv() did not return after the reception completed")
        self.assertNotIn("error", result)
        self.assertIn("data", result)
        self.assertEqual(result["data"], payload)
        self.assert_no_error_reported()

    def test_recv_timeout_returns_none_when_reception_aborted(self):
        self._slow_down_receiver()
        payload = bytearray([x & 0xFF for x in range(100)])
        self.layer1.send(payload)
        self._wait_rx_active(self.layer2)

        reader, result = spawn_reader(self.layer2, 0.05)
        time.sleep(0.15)  # Timeout expired; recv() is now waiting for the ongoing reception
        self.assertTrue(reader.is_alive())
        self.layer2.stop_receiving()
        reader.join(2.0)
        self.assertFalse(reader.is_alive(), "recv() did not return after the reception was aborted")
        self.assertNotIn("error", result)
        self.assertIn("data", result)
        self.assertIsNone(result["data"])

    def test_send_4095(self):
        payload = bytearray([x & 0xFF for x in range(4095)])
        self.layer1.send(payload)
        data = self.layer2.recv(block=True, timeout=10)
        self.assertEqual(data, payload)
        self.assert_no_error_reported()

    def test_send_10000(self):
        payload = bytearray([x & 0xFF for x in range(10000)])
        self.layer1.send(payload)

        data = self.layer2.recv(block=True, timeout=20)
        self.assertEqual(data, payload)
        self.assert_no_error_reported()

    def test_blocking_send_timeout(self):
        self.layer1.params.blocking_send = True
        self.layer1.load_params()
        self.layer2.stop()

        with self.assertRaises(isotp.BlockingSendFailure):
            # Will fail because no receiver to send the flow control
            # Timeout will trigger before any other error
            self.layer1.send(bytes([1] * 10), send_timeout=0.5)

    def test_blocking_send_error(self):
        self.layer1.params.blocking_send = True
        self.layer1.load_params()
        self.layer2.stop()

        with self.assertRaises(isotp.BlockingSendFailure):
            # Will fail because no receiver to send the flow control
            # Transmission will fail because no flow control
            self.layer1.send(bytes([1] * 10), send_timeout=10)

    def test_blocking_send_multiframe(self):
        self.layer1.params.blocking_send = True
        self.layer1.load_params()
        # layer2 has a thread to handle reception
        self.layer1.send(bytes([1] * 100), send_timeout=5)
        self.assert_no_error_reported()

    def test_blocking_send_single_frame(self):
        self.layer1.params.blocking_send = True
        self.layer1.load_params()
        # layer2 has a thread to handle reception
        self.layer1.send(bytes([1] * 4), send_timeout=5)
        self.assert_no_error_reported()

    def test_listen_mode_receiver(self):
        # listen mode enabled. Address is the receiver address
        self.layer2.params.blocksize=5
        self.layer2.params.stmin=10
        self.layer2.load_params()
        layer3_rx_queue = queue.Queue()
        layer3_tx_queue = queue.Queue()

        self.queue1to2.add_tx_splice(layer3_rx_queue)
        self.queue2to1.add_tx_splice(layer3_rx_queue)

        params3 = self.STACK_PARAMS.copy()
        params3.update(dict(logger_name='layer3', listen_mode=True))

        # Layer 3 should receive the same thing as layer 2 even though it receives all messages
        layer3 = isotp.TransportLayer(
            txfn=partial(self.send_queue, layer3_tx_queue),
            rxfn=partial(self.read_queue_blocking, layer3_rx_queue),
            address=self.address2,
            error_handler=self.error_handler,
            params=params3
        )

        unittest_logging.configure_transport_layer(layer3)
        layer3.start()
        try:
            payload = bytes([x % 255 for x in range(100)])
            self.layer1.send(payload)
            payload2 = self.layer2.recv(block=True, timeout=5)
            self.assertEqual(payload, payload2)

            payload3 = layer3.recv(block=True, timeout=1)
            self.assertEqual(payload, payload3)

            self.assert_no_error_reported()
            self.assertTrue(layer3_tx_queue.empty())    # layer3 cannot send
        finally:
            layer3.stop()

    def test_listen_mode_transmitter(self):
        # listen mode enabled. Address is the transmitter address
        # Expect no errors
        self.layer2.params.blocksize=5
        self.layer2.params.stmin=10
        self.layer2.load_params()
        layer3_rx_queue = queue.Queue()
        layer3_tx_queue = queue.Queue()

        self.queue1to2.add_tx_splice(layer3_rx_queue)
        self.queue2to1.add_tx_splice(layer3_rx_queue)

        params3 = self.STACK_PARAMS.copy()
        params3.update(dict(logger_name='layer3', listen_mode=True))

        # Layer 3 should receive the same thing as layer 2 even though it receives all messages
        layer3 = isotp.TransportLayer(
            txfn=partial(self.send_queue, layer3_tx_queue),
            rxfn=partial(self.read_queue_blocking, layer3_rx_queue),
            address=self.address1,
            error_handler=self.error_handler,
            params=params3
        )

        unittest_logging.configure_transport_layer(layer3)
        layer3.start()
        try:
            payload = bytes([x % 255 for x in range(100)])
            self.layer1.send(payload)
            payload2 = self.layer2.recv(block=True, timeout=5)
            self.assertEqual(payload, payload2)

            self.assertFalse(layer3.available())    # Address does not match receiver address
            
            self.assert_no_error_reported()
            self.assertTrue(layer3_tx_queue.empty())    # layer3 cannot send
        finally:
            layer3.stop()

    def test_listen_mode_cannot_transmit(self):
        params3 = self.STACK_PARAMS.copy()
        params3.update(dict(logger_name='layer3', listen_mode=True))

        layer3_tx_queue = queue.Queue()
        layer3_rx_queue = queue.Queue()
        # Layer 3 should receive the same thing as layer 2 even though it receives all messages
        layer3 = isotp.TransportLayer(
            txfn=partial(self.send_queue, layer3_tx_queue),
            rxfn=partial(self.read_queue_blocking, layer3_rx_queue),
            address=self.address1,
            error_handler=self.error_handler,
            params=params3
        )

        with self.assertRaises(Exception):
            layer3.send(bytes([1,2,3,4,5]))


    def test_no_call_to_process_after_start(self):
        # Make sure we maintain backward compatibility without introducing weird race conditions into old application
        with self.assertRaises(RuntimeError):
            self.layer1.process()   # layer is running, Cannot call process

        self.layer1.stop()
        self.layer1.process()   # OK to call backwrd compatible process() when not running


class TestTransportLayerStackAgainstStackAsymetricAddress(unittest.TestCase):
    STACK_PARAMS = {
        'stmin': 2,
        'blocksize': 8,
        'override_receiver_stmin': None,
        'rx_flowcontrol_timeout': 1000,
        'rx_consecutive_frame_timeout': 1000,
        'wftmax': 0,
        'tx_data_length': 8,
        'tx_padding': None,
        'rx_flowcontrol_timeout': 1000,
        'rx_consecutive_frame_timeout': 1000,
        'can_fd': False,
        'max_frame_size': 65536,
        'bitrate_switch': False,
        'rate_limit_enable': False,
        'listen_mode': False,
        'blocking_send': False
    }

    def setUp(self):
        self.error_triggered = {}
        self.queue1to2 = SpliceableQueue()
        self.queue2to1 = SpliceableQueue()

        params1 = self.STACK_PARAMS.copy()
        params1.update(dict(logger_name='layer1'))

        params2 = self.STACK_PARAMS.copy()
        params2.update(dict(logger_name='layer2'))

        self.address1 = isotp.AsymmetricAddress(
            tx_addr=isotp.Address(isotp.AddressingMode.Mixed_11bits, txid=0x123, address_extension=0xAA, tx_only=True),
            rx_addr=isotp.Address(isotp.AddressingMode.Mixed_29bits, source_address=0x88, target_address=0x99, address_extension=0xBB, rx_only=True)
        )
        self.address2 = isotp.AsymmetricAddress(
            tx_addr=isotp.Address(isotp.AddressingMode.Mixed_29bits, source_address=0x99, target_address=0x88, address_extension=0xBB, tx_only=True),
            rx_addr=isotp.Address(isotp.AddressingMode.Mixed_11bits, rxid=0x123, address_extension=0xAA, rx_only=True)
        )
        self.layer1 = isotp.TransportLayer(
            txfn=partial(self.send_queue, self.queue1to2),
            rxfn=partial(self.read_queue_blocking, self.queue2to1),
            address=self.address1,
            error_handler=self.error_handler,
            params=params1
        )

        self.layer2 = isotp.TransportLayer(
            txfn=partial(self.send_queue, self.queue2to1),
            rxfn=partial(self.read_queue_blocking, self.queue1to2),
            address=self.address2,
            error_handler=self.error_handler,
            params=params2
        )

        unittest_logging.configure_transport_layer(self.layer1)
        unittest_logging.configure_transport_layer(self.layer2)

        self.layer1.start()
        self.layer2.start()

    def tearDown(self) -> None:
        self.layer1.stop()
        self.layer2.stop()

    def error_handler(self, error):
        if error.__class__ not in self.error_triggered:
            self.error_triggered[error.__class__] = []
        unittest_logging.logger.debug("Error reported:%s" % error)
        self.error_triggered[error.__class__].append(error)

    def assert_no_error_reported(self):
        self.assertEqual(len(self.error_triggered), 0, "Errors were reported and shouldn't have")

    def read_queue_blocking(self, q: queue.Queue, timeout: float):
        try:
            return q.get(block=True, timeout=timeout)
        except queue.Empty:
            return None

    def send_queue(self, q: queue.Queue, val: isotp.CanMessage, timeout: float = 1):
        q.put(val, block=False, timeout=timeout)

    def test_layer1_2_layer2(self):
        payload = bytearray([x & 0xFF for x in range(100)])
        self.layer1.send(payload)
        data = self.layer2.recv(block=True, timeout=3)
        self.assertEqual(data, payload)
        self.assert_no_error_reported()

    def test_layer2_2_layer1(self):
        payload = bytearray([x & 0xFF for x in range(100)])
        self.layer2.send(payload)
        data = self.layer1.recv(block=True, timeout=3)
        self.assertEqual(data, payload)
        self.assert_no_error_reported()


class TestRecvTimeoutSingleLayer(unittest.TestCase):
    """Drive one layer directly to test timeout handling without a second stack."""

    TXID = 0x120
    RXID = 0x121
    PARAMS = {
        'stmin': 0,
        'blocksize': 0,
        'override_receiver_stmin': None,
        'rx_flowcontrol_timeout': 1000,
        'rx_consecutive_frame_timeout': 2000,
        'wftmax': 0,
        'tx_data_length': 8,
        'tx_padding': None,
        'can_fd': False,
        'max_frame_size': 4095,
        'bitrate_switch': False,
        'rate_limit_enable': False,
        'listen_mode': False,
        'blocking_send': False,
    }

    @staticmethod
    def _read(q, timeout):
        try:
            return q.get(block=True, timeout=timeout)
        except queue.Empty:
            return None

    def _make_address(self):
        return isotp.Address(isotp.AddressingMode.Normal_11bits, txid=self.TXID, rxid=self.RXID)

    def _make_frames(self, payload):
        frames = [isotp.CanMessage(
            arbitration_id=self.RXID,
            data=bytearray([0x10 | ((len(payload) >> 8) & 0x0F), len(payload) & 0xFF]) + bytearray(payload[:6]),
            extended_id=False)]
        seq = 1
        offset = 6
        while offset < len(payload):
            data = bytearray([0x20 | (seq & 0x0F)]) + bytearray(payload[offset:offset + 7])
            data += bytearray(8 - len(data))
            frames.append(isotp.CanMessage(arbitration_id=self.RXID, data=data, extended_id=False))
            offset += 7
            seq += 1
        return frames

    def _wait_active(self, layer, timeout=2.0):
        deadline = time.monotonic() + timeout
        while not layer.is_rx_active() and time.monotonic() < deadline:
            time.sleep(0.002)
        self.assertTrue(layer.is_rx_active(), "Reception did not start in time")

    def _make_running_layer(self):
        rx_queue = queue.Queue()
        errors = []
        layer = isotp.TransportLayer(
            rxfn=lambda timeout: self._read(rx_queue, timeout),
            txfn=lambda msg: None,
            address=self._make_address(),
            error_handler=lambda error: errors.append(error),
            params=dict(self.PARAMS),
            read_timeout=0.01,
        )
        layer.start()
        self.addCleanup(layer.stop)
        return layer, rx_queue, errors

    def _assert_reader_result(self, reader, result, bound=2.0):
        reader.join(bound)
        self.assertFalse(reader.is_alive(), "recv() did not return in time")
        if "error" in result:
            raise result["error"]
        self.assertIn("data", result)
        return result["data"]

    def test_recv_timeout_in_manual_mode_stays_finite(self):
        for layer_class in (isotp.TransportLayerLogic, isotp.TransportLayer):
            with self.subTest(layer=layer_class.__name__):
                rx_queue = queue.Queue()
                layer = layer_class(
                    rxfn=lambda timeout: self._read(rx_queue, timeout),
                    txfn=lambda msg: None,
                    address=self._make_address(),
                    params=dict(self.PARAMS),
                )
                rx_queue.put(self._make_frames(bytearray(range(100)))[0])
                layer.process()
                self.assertTrue(layer.is_rx_active())
                for timeout in (0.0, 0.01):
                    reader, result = spawn_reader(layer, timeout)
                    reader.join(0.5)
                    if reader.is_alive():
                        self.fail("recv() blocked in manual mode with timeout=%s" % timeout)
                    self.assertNotIn("error", result)
                    self.assertIn("data", result)
                    self.assertIsNone(result["data"])
                self.assertTrue(layer.is_rx_active())

    def test_recv_timeout_does_not_follow_replacement_transfer(self):
        layer, rx_queue, errors = self._make_running_layer()
        payload_a = bytearray(range(100))
        payload_b = bytearray((x + 1) % 256 for x in range(100))
        rx_queue.put(self._make_frames(payload_a)[0])
        self._wait_active(layer)

        reader, result = spawn_reader(layer, 0.05)
        time.sleep(0.15)  # Timeout expired; recv() waits for reception A
        self.assertTrue(reader.is_alive())

        for frame in self._make_frames(payload_b):
            rx_queue.put(frame)
            time.sleep(0.005)

        self.assertIsNone(self._assert_reader_result(reader, result))
        self.assertTrue(any(isinstance(e, isotp.ReceptionInterruptedWithFirstFrameError) for e in errors))

        # The replacement message is still available to the next read.
        self.assertEqual(layer.recv(block=True, timeout=1.0), payload_b)

    def test_back_to_back_completions_return_both_messages(self):
        layer, rx_queue, errors = self._make_running_layer()
        payload_a = bytearray(range(20))
        payload_b = bytearray((x + 1) % 256 for x in range(20))
        frames_a = self._make_frames(payload_a)
        frames_b = self._make_frames(payload_b)

        for frame in frames_a[:-1]:
            rx_queue.put(frame)
        self._wait_active(layer)

        reader, result = spawn_reader(layer, 0.05)
        time.sleep(0.08)  # Timeout expired; recv() waits for reception A
        self.assertTrue(reader.is_alive())

        # Complete A and start B back-to-back so B follows A with no idle gap.
        rx_queue.put(frames_a[-1])
        rx_queue.put(frames_b[0])
        self.assertEqual(self._assert_reader_result(reader, result), payload_a)
        # B's First Frame may still be in transit through the relay; wait for its start.
        self._wait_active(layer)

        for frame in frames_b[1:]:
            rx_queue.put(frame)
        self.assertEqual(layer.recv(block=True, timeout=1.0), payload_b)
        self.assertFalse(errors)

    def test_clear_during_dequeue_is_serialized(self):
        """A concurrent clear or stop must not observe a half-removed payload/tag pair."""
        layer, rx_queue, errors = self._make_running_layer()
        pausing = PausingQueue()
        layer.rx_queue = pausing
        entered = threading.Event()
        resume = threading.Event()

        def after_get():
            entered.set()
            resume.wait(2.0)

        pausing.after_get = after_get
        rx_queue.put(isotp.CanMessage(arbitration_id=self.RXID, data=bytearray([0x02, 0x11, 0x22]), extended_id=False))
        deadline = time.monotonic() + 2
        while not layer.available() and time.monotonic() < deadline:
            time.sleep(0.002)
        self.assertTrue(layer.available())

        reader, result = spawn_reader(layer, 1.0)
        self.assertTrue(entered.wait(2.0), "reader did not reach the dequeue point")

        clear_done = threading.Event()

        def clear():
            layer.clear_rx_queue()
            clear_done.set()

        clearer = threading.Thread(target=clear, daemon=True)
        clearer.start()
        time.sleep(0.05)
        # The clearing thread must wait for the reader instead of emptying the tag deque in between.
        self.assertFalse(clear_done.is_set())
        resume.set()
        self.assertEqual(self._assert_reader_result(reader, result), bytearray([0x11, 0x22]))
        self.assertTrue(clear_done.wait(2.0))
        self.assertFalse(errors)
        self.assertFalse(layer.available())

    def test_two_readers_do_not_deliver_a_later_payload_to_the_expired_reader(self):
        """If another reader takes completed A first, the expired reader for A gets None and B stays queued."""
        layer, rx_queue, errors = self._make_running_layer()
        payload_a = bytearray(range(13))
        payload_b = bytearray((x + 1) % 256 for x in range(13))
        frames_a = self._make_frames(payload_a)

        rx_queue.put(frames_a[0])
        self._wait_active(layer)
        reception_a = layer.rx_reception_count

        reader_a, result_a = spawn_reader(layer, 0.05)
        time.sleep(0.08)  # Timeout expired; reader_a waits for reception A
        self.assertTrue(reader_a.is_alive())

        # Stage: A completes, B starts and completes, another reader takes A, all before reader_a rechecks.
        with layer._rx_cond:
            layer._enqueue_rx_frame(payload_a, reception_a)
            layer.rx_reception_count = reception_a + 1
            layer._enqueue_rx_frame(payload_b, reception_a + 1)
            layer.rx_state = layer.RxState.IDLE
            layer._rx_cond.notify_all()
            first = layer.recv(block=False)

        self.assertEqual(first, payload_a)
        self.assertIsNone(self._assert_reader_result(reader_a, result_a))
        self.assertEqual(layer.recv(block=True, timeout=1.0), payload_b)
        self.assertFalse(errors)

    def test_timeout_decision_and_reception_id_are_atomic(self):
        """A replacement that arrives right after the active check must not be adopted by the expired read."""
        layer, rx_queue, errors = self._make_running_layer()
        payload_a = bytearray(range(13))
        payload_b = bytearray((x + 1) % 256 for x in range(13))
        frames_a = self._make_frames(payload_a)
        frames_b = self._make_frames(payload_b)

        rx_queue.put(frames_a[0])
        self._wait_active(layer)

        original_is_rx_active = layer.is_rx_active
        thread_box = {}
        paused = threading.Event()
        resume = threading.Event()
        hook_fired = threading.Event()

        def hooked_is_rx_active():
            if thread_box.get("thread") is threading.current_thread() and not hook_fired.is_set():
                hook_fired.set()
                paused.set()
                resume.wait(5.0)
            return original_is_rx_active()

        layer.is_rx_active = hooked_is_rx_active
        reader, result = spawn_reader(layer, 0.05, thread_box=thread_box)
        self.assertTrue(paused.wait(2.0), "reader did not reach the timeout decision")

        # A replacement transfer B starts while the reader is paused right after the active check.
        rx_queue.put(frames_b[0])
        time.sleep(0.05)
        resume.set()
        for frame in frames_b[1:]:
            rx_queue.put(frame)

        self.assertIsNone(self._assert_reader_result(reader, result))
        self.assertEqual(layer.recv(block=True, timeout=1.0), payload_b)
        self.assertTrue(any(isinstance(e, isotp.ReceptionInterruptedWithFirstFrameError) for e in errors))
        layer.is_rx_active = original_is_rx_active

    def test_recv_from_error_handler_does_not_deadlock(self):
        """A finite recv() called from the transport's own error callback must not wait on itself."""
        holder = {}
        errors = []
        callback_done = threading.Event()
        callback_results = []

        def error_handler(error):
            errors.append(error)
            if isinstance(error, isotp.ConsecutiveFrameTimeoutError):
                callback_results.append(holder["layer"].recv(block=True, timeout=0.01))
                callback_done.set()

        params = dict(self.PARAMS)
        params["rx_consecutive_frame_timeout"] = 40
        rx_queue = queue.Queue()
        layer = isotp.TransportLayer(
            rxfn=lambda timeout: self._read(rx_queue, timeout),
            txfn=lambda msg: None,
            address=self._make_address(),
            error_handler=error_handler,
            params=params,
            read_timeout=0.01,
        )
        holder["layer"] = layer
        layer.start()
        self.addCleanup(layer.stop)

        payload_a = bytearray(range(13))
        payload_b = bytearray((x + 1) % 256 for x in range(13))
        rx_queue.put(self._make_frames(payload_a)[0])  # First frame only; no CF follows.

        self.assertTrue(callback_done.wait(2.0), "error handler's recv() blocked the processing thread")
        self.assertEqual(callback_results, [None])
        self.assertTrue(any(isinstance(e, isotp.ConsecutiveFrameTimeoutError) for e in errors))

        # The processing thread must keep running and deliver the next complete message.
        for frame in self._make_frames(payload_b):
            rx_queue.put(frame)
        self.assertEqual(layer.recv(block=True, timeout=1.0), payload_b)

    def test_negative_blocking_timeout_raises_and_keeps_queued_frame(self):
        layer, rx_queue, errors = self._make_running_layer()
        with self.assertRaises(ValueError):
            layer.recv(block=True, timeout=-0.1)

        rx_queue.put(isotp.CanMessage(arbitration_id=self.RXID, data=bytearray([0x02, 0x11, 0x22]), extended_id=False))
        deadline = time.monotonic() + 2
        while not layer.available() and time.monotonic() < deadline:
            time.sleep(0.002)
        self.assertTrue(layer.available())

        with self.assertRaises(ValueError):
            layer.recv(block=True, timeout=-0.1)
        self.assertEqual(layer.recv(block=False), bytearray([0x11, 0x22]))
        self.assertIsNone(layer.recv(block=True, timeout=0))
        self.assertFalse(errors)

    def test_two_expired_readers_share_one_completed_message(self):
        layer, rx_queue, errors = self._make_running_layer()
        payload_a = bytearray(range(13))
        payload_b = bytearray((x + 1) % 256 for x in range(13))
        frames_a = self._make_frames(payload_a)
        frames_b = self._make_frames(payload_b)

        rx_queue.put(frames_a[0])
        self._wait_active(layer)

        reader_1, result_1 = spawn_reader(layer, 0.05)
        reader_2, result_2 = spawn_reader(layer, 0.05)
        time.sleep(0.08)
        self.assertTrue(reader_1.is_alive())
        self.assertTrue(reader_2.is_alive())

        for frame in frames_a[1:]:
            rx_queue.put(frame)
        for frame in frames_b:
            rx_queue.put(frame)

        first = self._assert_reader_result(reader_1, result_1)
        second = self._assert_reader_result(reader_2, result_2)
        results = [first, second]
        self.assertEqual(sum(r is None for r in results), 1, results)
        self.assertEqual(first if first is not None else second, payload_a)
        self.assertEqual(layer.recv(block=True, timeout=1.0), payload_b)
        self.assertFalse(errors)

    def test_interrupting_single_frame_is_left_for_next_read(self):
        layer, rx_queue, errors = self._make_running_layer()
        payload_a = bytearray(range(20))
        payload_single = bytearray([0xAA, 0xBB, 0xCC])
        frames_a = self._make_frames(payload_a)

        for frame in frames_a[:-1]:
            rx_queue.put(frame)
        self._wait_active(layer)

        reader, result = spawn_reader(layer, 0.05)
        time.sleep(0.08)  # Timeout expired; recv() waits for reception A
        self.assertTrue(reader.is_alive())

        rx_queue.put(isotp.CanMessage(
            arbitration_id=self.RXID,
            data=bytearray([len(payload_single)]) + payload_single,
            extended_id=False))

        self.assertIsNone(self._assert_reader_result(reader, result))
        self.assertTrue(any(isinstance(e, isotp.ReceptionInterruptedWithSingleFrameError) for e in errors))

        # The interrupting single frame is still available to the next read.
        self.assertEqual(layer.recv(block=True, timeout=1.0), payload_single)
