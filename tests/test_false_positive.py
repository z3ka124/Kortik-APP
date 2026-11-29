import asyncio
import json
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

from app.config import Settings
from app.core.false_positive import FalsePositiveCollector
from app.core.listener_core import ListenerAction
from app.core.listener_service import ListenerService


class CollectorTests(unittest.TestCase):
    def test_save_freezes_audio_at_detection_and_writes_metadata_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'samples'
            clock = lambda: 10.0
            collector = FalsePositiveCollector(root, sample_rate=4, seconds=1, clock=clock)
            collector.feed(b'00001111')
            collector.feed(b'2222')
            collector.wake('hey_kortik', 0.91, 0.7)
            collector.feed(b'33333333')
            self.assertFalse(root.exists())
            path = collector.save_last()
            with wave.open(str(path), 'rb') as audio:
                self.assertEqual((audio.getframerate(), audio.getnchannels(), audio.getsampwidth()), (4, 1, 2))
                self.assertEqual(audio.readframes(4), b'11112222')
            metadata = json.loads(path.with_suffix('.json').read_text(encoding='utf-8'))
            self.assertEqual((metadata['label'], metadata['keyword'], metadata['score']), ('false_positive', 'hey_kortik', 0.91))
            self.assertIsNone(collector.save_last())
            self.assertEqual(len(list(root.glob('*.wav'))), 1)

    def test_expired_and_cleared_candidates_are_not_saved(self):
        with tempfile.TemporaryDirectory() as directory:
            now = [0.0]
            collector = FalsePositiveCollector(Path(directory), clock=lambda: now[0])
            collector.feed(b'aaaa')
            collector.wake('hey_kortik')
            now[0] = 31
            self.assertIsNone(collector.save_last())
            collector.feed(b'bbbb')
            collector.wake('hey_kortik')
            collector.clear()
            self.assertIsNone(collector.save_last())
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_default_is_off(self):
        self.assertFalse(Settings().false_positive_enabled)


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_actual_kws_wake_is_snapshotted(self):
        with tempfile.TemporaryDirectory() as directory:
            collector = FalsePositiveCollector(Path(directory))
            class Core:
                kws = SimpleNamespace(last_score=0.83, threshold=0.7)
                is_armed = False
                def process_chunk(self, chunk):
                    return ListenerAction(kind='wake', keyword='hey_kortik') if chunk == b'ww' else None
            service = ListenerService(Core(), object(), false_positive_collector=collector)
            await service._handle_chunk(b'aa')
            self.assertIsNone(collector.save_last())
            await service._handle_chunk(b'ww')
            await service._handle_chunk(b'zz')
            path = collector.save_last()
            with wave.open(str(path), 'rb') as audio:
                self.assertEqual(audio.readframes(3), b'aaww')
            self.assertEqual(json.loads(path.with_suffix('.json').read_text())['score'], 0.83)


if __name__ == '__main__':
    unittest.main()
