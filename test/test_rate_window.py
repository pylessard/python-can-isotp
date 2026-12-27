import unittest

from isotp.protocol import RateLimiter


class TestBitrateUpdate(unittest.TestCase):
    def test_rate_change_retains_sent_bytes(self):
        limiter = RateLimiter(mean_bitrate=800, window_size_sec=1)
        limiter.inform_byte_sent(25)
        self.assertEqual(limiter.allowed_bytes(), 75)
        limiter.set_bitrate(1600)
        self.assertEqual(limiter.allowed_bytes(), 175)
        limiter.set_bitrate(80)
        self.assertEqual(limiter.allowed_bytes(), 0)
