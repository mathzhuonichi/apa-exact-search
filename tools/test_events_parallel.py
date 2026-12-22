"""Parallel checkpoint, proof-storage, resume, and process-lifecycle regressions."""

from concurrent.futures import ThreadPoolExecutor
import contextlib
import copy
import gzip
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import run_events_parallel as parallel


def initial(start=1, through=4):
    return {'selection': {'start_at': start, 'through': through},
            'last_verified_no': start - 1, 'verified_no_count': 0,
            'completed_no_count': 0, 'pending_verified_no': []}


def result(n, status='NO'):
    return {'maximum': n, 'status': status, 'reason': None}


class SignalProcesses:
    def __init__(self):
        self.stopped = threading.Event()

    def stop(self):
        self.stopped.set()


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.output = Path(self.temporary.name)

    def execute(self, sequence, state, jobs, worker, processes=None):
        with contextlib.redirect_stdout(io.StringIO()):
            return parallel.execute(sequence, state, self.output, jobs, worker,
                                    processes or SignalProcesses())

    def test_out_of_order_no_cannot_skip_a_gap(self):
        state = initial()
        parallel.advance(range(1, 5), state, [result(4), result(2)])
        self.assertEqual(state['last_verified_no'], 0)
        self.assertEqual(state['pending_verified_no'], [2, 4])
        parallel.advance(range(1, 5), state, [result(1)])
        self.assertEqual(state['last_verified_no'], 2)
        parallel.advance(range(1, 5), state, [result(3)])
        self.assertEqual(state['last_verified_no'], 4)
        self.assertEqual(state['verified_no_count'], 4)
        self.assertEqual(state['pending_verified_no'], [])

    def test_non_no_never_advances(self):
        for status in ('UNKNOWN', 'YES', 'ERROR', 'INTERRUPTED'):
            state = initial()
            parallel.advance(range(1, 5), state, [result(1, status), result(2)])
            self.assertEqual(state['last_verified_no'], 0)
            self.assertEqual(state['verified_no_count'], 0)

    def test_residual_boundary_uses_selected_sequence_only(self):
        state = initial(100, 400)
        parallel.advance([101, 203, 307], state, [result(203), result(101)])
        self.assertEqual(state['last_verified_no'], 203)
        self.assertEqual(state['verified_no_count'], 2)

    def test_actual_concurrent_completion_is_checkpointed_before_gap_closes(self):
        state = initial(1, 2)
        released = threading.Event()
        snapshots = []

        def save(path, data):
            snapshots.append(copy.deepcopy(data))
            if data['pending_verified_no'] == [2]:
                released.set()

        def worker(n):
            if n == 1:
                self.assertTrue(released.wait(2))
            return result(n)

        with patch.object(parallel, 'save', side_effect=save):
            self.assertEqual(self.execute([1, 2], state, 2, worker), 0)
        self.assertTrue(any(s['last_verified_no'] == 0 and s['pending_verified_no'] == [2]
                            for s in snapshots))
        self.assertEqual(state['last_verified_no'], 2)

    def test_failure_stops_dispatch_and_resume_keeps_completed_later_cases(self):
        state = initial()
        processes = SignalProcesses()
        visited = []

        def worker(n):
            visited.append(n)
            if n == 1:
                self.assertTrue(processes.stopped.wait(2))
            return result(n, 'UNKNOWN' if n == 2 else 'NO')

        self.assertEqual(self.execute(range(1, 5), state, 3, worker, processes), 1)
        self.assertEqual(state['state'], 'ATTENTION')
        self.assertEqual(state['last_verified_no'], 1)
        self.assertEqual(state['pending_verified_no'], [3])
        self.assertNotIn(4, visited)
        retried = []

        def retry(n):
            retried.append(n)
            return result(n)

        self.assertEqual(self.execute(range(1, 5), state, 2, retry), 0)
        self.assertEqual(sorted(retried), [2, 4])
        self.assertEqual(state['last_verified_no'], 4)
        self.assertEqual(state['completed_no_count'], 4)

    def test_wrong_maximum_and_worker_exception_fail_closed(self):
        def exception(n):
            raise RuntimeError('worker failed')
        for worker in (lambda n: result(99), exception):
            state = initial(1, 1)
            self.assertEqual(self.execute([1], state, 1, worker), 1)
            self.assertEqual(state['last_verified_no'], 0)
            self.assertEqual(state['attention']['status'], 'ERROR')

    def test_interrupt_kills_workers_and_saves_paused_state(self):
        state = initial(1, 1)
        processes = SignalProcesses()

        def worker(n):
            self.assertTrue(processes.stopped.wait(2))
            return result(n, 'INTERRUPTED')

        original_wait = parallel.wait
        calls = 0

        def interrupt_once(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise KeyboardInterrupt
            return original_wait(*args, **kwargs)

        with patch.object(parallel, 'wait', side_effect=interrupt_once):
            self.assertEqual(self.execute([1], state, 1, worker, processes), 1)
        self.assertEqual(state['state'], 'PAUSED')
        self.assertEqual(state['last_verified_no'], 0)

    def test_pending_proof_is_replayed_and_identity_is_checked(self):
        state = initial(1, 2)
        state['pending_verified_no'] = [2]
        proof = parallel.artifact(self.output, 'proofs', 2, '.proof.json.gz')
        proof.parent.mkdir(parents=True)
        proof.write_bytes(gzip.compress(b'{"maximum": 2}'))

        class Checker:
            def run(self, command, **kwargs):
                return subprocess.CompletedProcess(command, 0, 'VERIFIED_NO\n', '')

        parallel.replay_pending([1, 2], state, self.output, Path('checker'), Checker())
        proof.write_bytes(gzip.compress(b'{"maximum": 3}'))
        with self.assertRaises(ValueError):
            parallel.replay_pending([1, 2], state, self.output, Path('checker'), Checker())

    def test_rejected_pending_proof_blocks_resume(self):
        state = initial(1, 2)
        state['pending_verified_no'] = [2]
        proof = parallel.artifact(self.output, 'proofs', 2, '.proof.json.gz')
        proof.parent.mkdir(parents=True)
        proof.write_bytes(gzip.compress(b'{"maximum": 2}'))

        class Checker:
            def run(self, command, **kwargs):
                return subprocess.CompletedProcess(command, 0, 'VALID_DERIVATION_WITH_EXTERNAL_LEMMAS', '')

        with self.assertRaises(ValueError):
            parallel.replay_pending([1, 2], state, self.output, Path('checker'), Checker())
        self.assertEqual(state['last_verified_no'], 0)

    def test_invalid_boundary_and_pending_entries_are_rejected(self):
        for boundary, pending, count in [(5, [], 0), (0, [1, 1], 0), (0, [3], 0), (0, [], 1)]:
            state = initial(1, 2)
            state.update(last_verified_no=boundary, pending_verified_no=pending, verified_no_count=count)
            with self.assertRaises(ValueError):
                parallel.replay_pending([1, 2], state, self.output, Path('checker'), None)

    def test_output_lock_excludes_second_writer_and_releases(self):
        with parallel.output_lock(self.output):
            with self.assertRaises(ValueError):
                with parallel.output_lock(self.output):
                    self.fail('second writer acquired the lock')
        with parallel.output_lock(self.output):
            pass

    def test_replayed_contiguous_pending_prefix_is_advanced_without_rerunning(self):
        state = initial(1, 2)
        state['pending_verified_no'] = [1, 2]
        self.assertEqual(self.execute([1, 2], state, 2,
                                     lambda n: self.fail('certified maximum was rerun')), 0)
        self.assertEqual(state['last_verified_no'], 2)
        self.assertEqual(state['verified_no_count'], 2)

    def test_old_campaign_checkpoint_is_never_overwritten(self):
        checkpoint = self.output / 'state.json'
        original = b'{"state":"PAUSED","last_verified_no":370039}'
        checkpoint.write_bytes(original)
        argv = ['parallel', '--binary', sys.executable, '--output', str(self.output),
                '--start-at', '370169', '--through', '1000000']
        with patch('sys.argv', argv), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                parallel.main()
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(checkpoint.read_bytes(), original)


class ProcessTests(unittest.TestCase):
    def test_automatic_layout_uses_all_logical_processors(self):
        self.assertEqual(parallel.worker_layout(24), (6, 4))
        for count in (1, 2, 4, 7, 8, 10, 16, 18, 24, 28, 32, 64):
            jobs, threads = parallel.worker_layout(count)
            self.assertEqual(jobs * threads, count)
            self.assertLessEqual(jobs, 6)
        self.assertEqual(parallel.worker_layout(24, jobs=3), (3, 8))
        self.assertEqual(parallel.worker_layout(24, jobs=12, threads=2), (12, 2))

    def test_timeout_reaps_process(self):
        processes = parallel.Processes()
        with self.assertRaises(subprocess.TimeoutExpired):
            processes.run([sys.executable, '-c', 'import time; time.sleep(30)'], timeout=0.1)
        self.assertEqual(processes.active, set())

    def test_cancellation_reaps_process_and_blocks_new_starts(self):
        processes = parallel.Processes()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(processes.run, [sys.executable, '-c', 'import time; time.sleep(30)'])
            deadline = time.monotonic() + 2
            while not processes.active and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(processes.active)
            processes.stop()
            with self.assertRaises(InterruptedError):
                future.result(timeout=2)
        self.assertEqual(processes.active, set())
        with self.assertRaises(InterruptedError):
            processes.run([sys.executable, '-c', 'pass'])


if __name__ == '__main__':
    unittest.main()
